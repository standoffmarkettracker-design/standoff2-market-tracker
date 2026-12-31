#!/usr/bin/env python3
"""
Swing-item alert bot.

Finds items whose price keeps dipping to a similar low and bouncing back to a
similar high (like the Arcane Fragment), then on every price update:

  * alerts when a watched item drops to its usual low, or climbs into its sell zone,
  * ranks buy-zone items by how close they are to their usual low (the swing
    dashboard uses the same levels and order),
  * announces items that newly fit the pattern, and items that stop fitting,
  * once a day posts the full ranked buy list, plus your holdings' profit/loss,
  * grades every buy-zone entry (did it reach the sell line within 60 days?)
    and posts a report card every Monday,
  * watches holdings.json: alerts when something you own hits its sell target
    or falls through its stop.

Reads:   items.json, price_history_real_1.json, price_history_real_2.json,
         holdings.json (what you own: target and stop-loss alerts)
Writes:  swing_state.json  (what the bot already alerted on, so it never repeats)
         swing_log.json    (every buy-zone entry and how it turned out, for the weekly report card)
         swing_data.json   (watchlist + zones, for the site)
Posts:   SWING_WEBHOOK if set, else DISCORD_WEBHOOK. Without either it prints only.

Flags:   --dry-run        print the Discord messages instead of posting
         --asof YYYY-MM-DD  pretend today is that date (replay / testing)
         --no-state        do not write swing_state.json / swing_data.json
Stdlib only, so the workflow needs no extra installs.
"""
import argparse, datetime as dt, json, math, os, statistics as st, sys, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- settings ---
FEE = 0.20                  # market keeps 20% of the sale price
WINDOW_DAYS = 548           # look back 18 months for the swing pattern
SWING_UP = 1.35             # a low counts once price rises 35% off it
SWING_DOWN = 1 / 1.30       # a high counts once price falls ~23% off it
BUY_PAD, SELL_PAD = 1.10, 0.90   # buy line = typical low +10%, sell line = typical high -10%

# to JOIN the watchlist
MIN_SWINGS, MIN_RATIO, MAX_CV = 5, 1.50, 0.25
MAX_SPREAD, MIN_CHANGE_DAYS, MIN_COVER = 20.0, 0.85, 0.95
MIN_LOW_GOLD, MIN_FLIPS, MIN_AVG_NET = 5.0, 2, 0.15
# to STAY on it (looser, so items don't flap on and off)
KEEP_SWINGS, KEEP_RATIO, KEEP_CV, KEEP_SPREAD, KEEP_AVG_NET = 4, 1.40, 0.32, 25.0, 0.08

REALERT_HOURS = 72          # same item + same zone is not re-alerted within this
# report card: every buy-zone entry is logged and graded
GRADE_DAYS = 60             # an alert that hasn't reached its sell line in 60 days is graded at that day's price
REPORT_WEEKDAY = 0          # Monday (UTC): weekly report card, posted with the daily ranking

# holdings.json: what you own. Defaults when an entry gives no target/stop of its own
HOLD_MIN_GAIN = 0.10        # default target is at least +10% after the fee
HOLD_STOP = 0.75            # default stop: under 75% of the usual low (or 75% of what you paid, for non-swing items)
STRONG_EXIT = 1.05          # stays "at its usual low" until the price is 5% above that low
EXIT_PAD = 1.08             # leave the buy zone only above buy line x1.08 (sell zone: below sell line /1.08)
DIGEST_HOUR_UTC = 12        # the first run at/after this hour posts the daily ranking
FLOOR_BREAK = 0.75          # price under 75% of the typical low = pattern may be breaking

# What past signals really made: replay of Sep 2025 to Aug 2026, each day using only prices known by then,
# bought at the next day's price, sold at the sell line or after 120 days, 20% fee taken off (run Dec 31 2026).
REPLAY_NOTE = ("_How past signals did (Sep 2025 to Aug 2026, after the 20% fee): bought at the usual low, average +2.5% and 53% made a profit. "
               "Bought in the rest of the buy zone, average -1.1%. Random items, average -4.0%. From Feb on, all three lost gold on average._")


# ------------------------------------------------------------------ helpers ---
def load(name, default=None):
    p = ROOT / name
    if not p.exists():
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save(name, obj):
    with open(ROOT / name, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def gold(v):
    if v is None:
        return "—"
    if v >= 1000:
        return f"{v:,.0f} G"
    if v >= 100:
        return f"{v:,.0f} G"
    return f"{v:,.2f}".rstrip("0").rstrip(".") + " G"


def series_for(hist, name, start, end):
    h = hist.get(name) or {}
    out = []
    for k, v in h.items():
        try:
            d = dt.date.fromisoformat(k)
            p = float(v)
        except (TypeError, ValueError):
            continue
        if p > 0 and start <= d <= end:
            out.append((d, p))
    out.sort()
    return out


def smooth3(s):
    return [(s[i][0], st.median([p for _, p in s[max(0, i - 1):i + 2]])) for i in range(len(s))]


def zigzag(s):
    """Alternating lows (L) and highs (H) that moved at least SWING_UP / SWING_DOWN."""
    piv, mode = [], None
    lo = hi = s[0]
    for d, p in s:
        if mode is None:
            if p >= lo[1] * SWING_UP:
                piv.append(("L",) + lo); mode = "up"; hi = (d, p)
            elif p <= hi[1] * SWING_DOWN:
                piv.append(("H",) + hi); mode = "dn"; lo = (d, p)
            else:
                if p < lo[1]: lo = (d, p)
                if p > hi[1]: hi = (d, p)
        elif mode == "up":
            if p > hi[1]:
                hi = (d, p)
            elif p <= hi[1] * SWING_DOWN:
                piv.append(("H",) + hi); mode = "dn"; lo = (d, p)
        else:
            if p < lo[1]:
                lo = (d, p)
            elif p >= lo[1] * SWING_UP:
                piv.append(("L",) + lo); mode = "up"; hi = (d, p)
    return piv


def backtest(s, buy, sell):
    """Buy the first day price <= buy, sell the first day price >= sell. One at a time."""
    trades, held = [], None
    for d, p in s:
        if held is None and p <= buy:
            held = (d, p)
        elif held and p >= sell:
            trades.append(((p * (1 - FEE)) / held[1] - 1, (d - held[0]).days))
            held = None
    return trades


def days_tracked(hist, today, n=90):
    """How many of the last n days the tracker recorded any prices at all (it can miss days)."""
    start = today - dt.timedelta(days=n - 1)
    return len({k for h in hist.values() for k in h if start.isoformat() <= k <= today.isoformat()}) or n


def analyse(name, hist, today, spread, tracked=90):
    s = series_for(hist, name, today - dt.timedelta(days=WINDOW_DAYS), today)
    if len(s) < 350:
        return None
    if st.median([p for _, p in s[-30:]]) < MIN_LOW_GOLD:
        return None
    piv = zigzag(smooth3(s))
    ups = [(a, b) for a, b in zip(piv, piv[1:]) if a[0] == "L" and b[0] == "H"]
    if len(ups) < KEEP_SWINGS:
        return None
    lows = [a[2] for a, _ in ups]
    highs = [b[2] for _, b in ups]
    lo, hi = st.median(lows), st.median(highs)
    ratio = st.median([b[2] / a[2] for a, b in ups])
    cv_lo = st.pstdev(lows) / st.mean(lows)
    cv_hi = st.pstdev(highs) / st.mean(highs)
    L = [p for p in piv if p[0] == "L"]
    gaps = [(b[1] - a[1]).days for a, b in zip(L, L[1:])]
    last90 = [x for x in s if (today - x[0]).days < 90]
    cover = min(1.0, len(last90) / tracked)      # against days the tracker ran, so an outage doesn't drop every item
    changes = sum(1 for a, b in zip(last90, last90[1:]) if a[1] != b[1]) / max(1, len(last90) - 1)
    buy, sell = lo * BUY_PAD, hi * SELL_PAD
    trades = backtest(s, buy, sell)
    avg_net = st.mean([t[0] for t in trades]) if trades else None
    return {
        "item": name, "swings": len(ups), "typical_low": lo, "typical_high": hi, "ratio": ratio,
        "cv_low": cv_lo, "cv_high": cv_hi, "days_between_lows": st.median(gaps) if gaps else None,
        "cover90": cover, "change_days": changes, "spread": spread,
        "buy_below": buy, "sell_above": sell, "flips": len(trades), "avg_net": avg_net,
        "median_hold_days": st.median([t[1] for t in trades]) if trades else None,
        "series": s,
    }


def qualifies(a, keep=False):
    if a is None:
        return False
    sp = a["spread"] if a["spread"] is not None else 99
    if keep:
        return (a["swings"] >= KEEP_SWINGS and a["ratio"] >= KEEP_RATIO and a["cv_low"] <= KEEP_CV
                and a["cv_high"] <= KEEP_CV and sp <= KEEP_SPREAD and a["flips"] >= 1
                and (a["avg_net"] or -1) >= KEEP_AVG_NET)
    return (a["swings"] >= MIN_SWINGS and a["ratio"] >= MIN_RATIO and a["cv_low"] <= MAX_CV
            and a["cv_high"] <= MAX_CV and sp <= MAX_SPREAD and a["change_days"] >= MIN_CHANGE_DAYS
            and a["cover90"] >= MIN_COVER and a["typical_low"] >= MIN_LOW_GOLD
            and a["flips"] >= MIN_FLIPS and (a["avg_net"] or -1) >= MIN_AVG_NET)


def price_on_or_before(s, day):
    best = None
    for d, p in s:
        if d <= day:
            best = p
        else:
            break
    return best


def market_change(hist, today, lag):
    """Median price change of every item worth >= 10 G over the last `lag` days (the whole market's move)."""
    def near(h, day):
        for k in range(4):
            v = h.get((day - dt.timedelta(days=k)).isoformat())
            try:
                if v and float(v) > 0:
                    return float(v)
            except (TypeError, ValueError):
                pass
        return None
    ch = []
    for h in hist.values():
        a, b = near(h, today), near(h, today - dt.timedelta(days=lag))
        if a and b and b >= 10:
            ch.append(math.log(a / b))
    return math.exp(st.median(ch)) - 1 if len(ch) > 200 else None


def buy_facts(a, now, today):
    """Plain facts about an item in its buy zone, for the messages."""
    s = a["series"]
    recent = [p for d, p in s if 0 < (today - d).days <= 30]
    trend = st.median(recent) if len(recent) >= 5 else st.median([p for _, p in s[-30:]])
    return {
        "below_trend_pct": round((1 - now / trend) * 100, 1) if trend else 0.0,
        "upside_net_pct": round((a["sell_above"] * (1 - FEE) / now - 1) * 100, 1),
        "broken": now < a["typical_low"] * FLOOR_BREAK,
    }


def zone_of(a, now):
    if now <= a["typical_low"]:
        return "strong"
    if now <= a["buy_below"]:
        return "buy"
    if now >= a["sell_above"]:
        return "sell"
    return "mid"


# ----------------------------------------------------------------- discord ---
def post(lines, webhook, dry):
    """Send lines to Discord in <=1900-char messages."""
    chunks, cur = [], ""
    for ln in lines:
        if len(cur) + len(ln) + 1 > 1900:
            chunks.append(cur); cur = ""
        cur += ln + "\n"
    if cur.strip():
        chunks.append(cur)
    for c in chunks:
        if dry or not webhook:
            print("----- discord message -----\n" + c)
            continue
        req = urllib.request.Request(
            webhook, data=json.dumps({"content": c, "allowed_mentions": {"parse": []}}).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "StandoffMarketTracker-SwingBot/1.0 (+https://standoff2markettracker.com)"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                print(f"Discord: {r.status}")
        except urllib.error.HTTPError as e:
            print(f"Discord HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
            raise
    return len(chunks)


def buy_line(r):
    b = r["buy"]
    where = "At its usual low" if r["zone"] == "strong" else "Near its usual low"
    ln = (f"\U0001F7E2 **{r['item']}** · {where} · {gold(r['price_now'])} (usual low {gold(r['typical_low'])}, sell above {gold(r['sell_above'])})"
          f"\n  {trend_words(b['below_trend_pct'])} · {b['upside_net_pct']:+.0f}% after fee if it gets back to the sell line")
    if b["broken"]:
        ln += "\n  ⚠️ far under its usual low, so the pattern may be broken. Items this low rarely got back to the sell line"
    elif b["upside_net_pct"] < 5:
        ln += "\n  ⚠️ little left after the 20% fee at this price"
    return ln


def trend_words(pct):
    if abs(pct) < 1:
        return "right at its 30-day trend"
    return f"{abs(pct):.0f}% {'under' if pct > 0 else 'over'} its 30-day trend"


def sell_line(r):
    prem = r["price_now"] / r["sell_above"] - 1
    from_buy = r["price_now"] * (1 - FEE) / r["buy_below"] - 1
    return (f"\U0001F4B0 **{r['item']}** · {gold(r['price_now'])} ({prem * 100:+.0f}% over sell line {gold(r['sell_above'])})"
            f"\n  bought at the buy line = {from_buy * 100:+.0f}% after fee")


# ------------------------------------------------------ report card + holdings ---
def current_price(name, items, hist, today, asof):
    if not asof:
        v = float(items.get(name, {}).get("price") or 0)
        if v > 0:
            return v
    return price_on_or_before(series_for(hist, name, today - dt.timedelta(days=30), today), today)


def grade_log(log, items, hist, today, asof, stamp):
    """Close open alerts that reached their sell line, or that are GRADE_DAYS old."""
    closed = []
    for e in log:
        if e["status"] != "open":
            continue
        start = dt.date.fromisoformat(e["at"][:10])
        if asof:   # replay: walk the days since the alert, so a hit in between isn't missed
            path = [p for d, p in series_for(hist, e["item"], start + dt.timedelta(days=1), today)]
        else:
            now = current_price(e["item"], items, hist, today, asof)
            path = [now] if now else []
        if path and max(path) >= e["sell"]:
            e.update(status="hit", closed=stamp.isoformat(), result=round(e["sell"] * (1 - FEE) / e["price"] - 1, 4))
            closed.append(e)
        elif (today - start).days >= GRADE_DAYS:
            last = current_price(e["item"], items, hist, today, asof) or e["price"]
            e.update(status="expired", closed=stamp.isoformat(), result=round(last * (1 - FEE) / e["price"] - 1, 4))
            closed.append(e)
    return closed


LEVELS = [("strong", "usual low"), ("buy", "buy zone")]


def report_lines(log, stamp):
    week_ago = stamp - dt.timedelta(days=7)
    lines = [f"## \U0001F4CA Weekly report card · {stamp.date().isoformat()}"]
    recent = [e for e in log if e["status"] != "open" and dt.datetime.fromisoformat(e["closed"]) >= week_ago]
    posted_recent = [e for e in recent if e["posted"]]
    if posted_recent:
        lines.append(f"**Buy alerts graded this week ({len(posted_recent)}):**")
        for e in sorted(posted_recent, key=lambda e: -e["result"])[:12]:
            how = "hit sell line" if e["status"] == "hit" else f"no hit in {GRADE_DAYS} days"
            lines.append(f"{'✅' if e['result'] > 0 else '❌'} {e['item']} · bought {gold(e['price'])} on {e['at'][:10]} · {how} · **{e['result'] * 100:+.0f}%** after fee")
    else:
        lines.append("No buy alerts finished this week.")
    done = [e for e in log if e["status"] != "open"]
    if done:
        lines.append("**All graded buy-zone entries so far:**")
        for key, label in LEVELS:
            g = [e for e in done if e["level"] == key]
            if g:
                hit = sum(e["status"] == "hit" for e in g) / len(g)
                lines.append(f"`{label:>9}` {len(g):3} graded · {hit * 100:3.0f}% hit the sell line · avg **{st.mean(e['result'] for e in g) * 100:+.1f}%** after fee"
                             + ("  (alerted)" if key == "strong" else "  (ranking only)"))
    still = sum(e["status"] == "open" for e in log if e["posted"])
    lines.append(f"Open alerts still being tracked: {still}")
    return lines


def holdings_check(holdings, analysed, items, hist, today, asof, hstate):
    """Target/stop alerts and a P/L line for each thing you own."""
    alerts, table = [], []
    for h in holdings:
        name, paid = h.get("item"), float(h.get("bought_at") or 0)
        if not name or paid <= 0:
            continue
        qty = int(h.get("qty") or 1)
        now = current_price(name, items, hist, today, asof)
        if not now:
            table.append(f"• {name}: no current price")
            continue
        a = analysed.get(name)
        breakeven = paid / (1 - FEE)
        target = float(h.get("target") or 0) or max(a["sell_above"] if a else 0, breakeven * (1 + HOLD_MIN_GAIN))
        stop = float(h.get("stop") or 0) or ((a["typical_low"] if a else paid) * HOLD_STOP)
        net = now * (1 - FEE) / paid - 1
        net_gold = (now * (1 - FEE) - paid) * qty
        key = f"{name}|{paid}|{h.get('date', '')}"
        flags = hstate.setdefault(key, {})
        if now >= target and not flags.get("target"):
            flags["target"] = today.isoformat()
            alerts.append(f"\U0001F3AF **{name}** hit your target: {gold(now)} (target {gold(target)}). "
                          f"Selling now = **{net * 100:+.0f}%** after fee ({net_gold:+,.2f} G on {qty}).")
        if now <= stop and not flags.get("stop"):
            flags["stop"] = today.isoformat()
            why = "below its usual low, so the swing may be over" if a else "well below what you paid"
            alerts.append(f"\U0001F6D1 **{name}** fell to {gold(now)}, {why} (stop {gold(stop)}). "
                          f"Selling now = **{net * 100:+.0f}%** after fee ({net_gold:+,.2f} G on {qty}).")
        if now < target * 0.90:
            flags.pop("target", None)       # re-arm only once it has clearly dropped back
        if now > stop * 1.10:
            flags.pop("stop", None)
        table.append(f"• {name} ×{qty} · paid {gold(paid)} · now {gold(now)} · **{net * 100:+.0f}%** after fee · target {gold(target)}")
    return alerts, table


# -------------------------------------------------------------------- main ---
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--asof")
    ap.add_argument("--no-state", action="store_true")
    ap.add_argument("--state-file", default="swing_state.json")
    ap.add_argument("--log-file", default="swing_log.json")
    ap.add_argument("--holdings-file", default="holdings.json")
    args = ap.parse_args()

    now_utc = dt.datetime.now(dt.timezone.utc)
    today = dt.date.fromisoformat(args.asof) if args.asof else now_utc.date()
    stamp = (dt.datetime.combine(today, dt.time(now_utc.hour, now_utc.minute), dt.timezone.utc)
             if args.asof else now_utc)

    hist = load("price_history_real_1.json", {}) or {}
    hist.update(load("price_history_real_2.json", {}) or {})
    items = {i["name"]: i for i in (load("items.json", []) or [])}
    state = load(args.state_file, None) or {}
    first_run = not state.get("watch")     # also after an empty watchlist, so a restart posts one summary, not one line per item
    prev_watch = set(state.get("watch", []))
    zones = state.get("zones", {})
    last_alert = state.get("last_alert", {})
    log = load(args.log_file, None) or []
    holdings = (load(args.holdings_file, None) or {}).get("holdings", [])
    market_7d = market_change(hist, today, 7)
    tracked = days_tracked(hist, today)

    # 1. who fits the pattern now
    watch, analysed = [], {}
    for name in hist:
        it = items.get(name, {})
        a = analyse(name, hist, today, it.get("spread"), tracked)
        if a is None:
            continue
        if qualifies(a) or (name in prev_watch and qualifies(a, keep=True)):
            watch.append(name); analysed[name] = a
    added = sorted(set(watch) - prev_watch)
    dropped = sorted(prev_watch - set(watch))
    held_names = {h.get("item") for h in holdings}
    for name in held_names - set(analysed):      # holdings that aren't on the watchlist still get levels if they swing at all
        a = analyse(name, hist, today, items.get(name, {}).get("spread"), tracked) if name in hist else None
        if a and a["flips"] >= 1:
            analysed[name] = a

    # 2. where each watched item is now
    rows = []
    for name in watch:
        a = analysed[name]
        now = None
        if not args.asof:
            now = float(items.get(name, {}).get("price") or 0) or None
        if now is None:
            now = price_on_or_before(a["series"], today)
        if not now:
            continue
        z = zone_of(a, now)
        # hysteresis: an item only leaves a zone once it is clearly out of it,
        # so a price wobbling around the line doesn't re-alert every day
        before = zones.get(name)
        if before == "strong" and z == "buy" and now <= a["typical_low"] * STRONG_EXIT:
            z = "strong"
        elif before in ("strong", "buy") and z == "mid" and now <= a["buy_below"] * EXIT_PAD:
            z = "buy"
        elif before == "sell" and z == "mid" and now >= a["sell_above"] / EXIT_PAD:
            z = "sell"
        r = {
            "item": name, "price_now": now, "zone": z,
            "buy_below": round(a["buy_below"], 2), "sell_above": round(a["sell_above"], 2),
            "typical_low": round(a["typical_low"], 2), "typical_high": round(a["typical_high"], 2),
            "swing_x": round(a["ratio"], 2), "swings_18mo": a["swings"], "flips": a["flips"],
            "avg_net_pct": round((a["avg_net"] or 0) * 100, 1),
            "median_hold_days": a["median_hold_days"], "days_between_lows": a["days_between_lows"],
            "type": items.get(name, {}).get("type", ""), "spread_pct": a["spread"],
        }
        r["buy"] = buy_facts(a, now, today) if z in ("strong", "buy") else None
        rows.append(r)

    # 3. zone changes worth an alert
    def recently(item, zone):
        t = last_alert.get(f"{item}|{zone}")
        return t and (stamp - dt.datetime.fromisoformat(t)).total_seconds() < REALERT_HOURS * 3600

    entered_buy, entered_sell = [], []
    for r in rows:
        before = zones.get(r["item"])
        climbed_out = before == "strong" and r["zone"] == "buy"      # rising off the low isn't a new buy
        if (r["zone"] != before and r["zone"] in ("strong", "buy", "sell") and not climbed_out
                and not first_run and not recently(r["item"], r["zone"])):
            (entered_sell if r["zone"] == "sell" else entered_buy).append(r)
            last_alert[f"{r['item']}|{r['zone']}"] = stamp.isoformat()
        zones[r["item"]] = r["zone"]
    for gone in dropped:
        zones.pop(gone, None)
    def rank(r):      # closest to (or furthest under) the usual low first, possibly broken patterns last
        return (r["buy"]["broken"], r["price_now"] / r["typical_low"])
    entered_buy.sort(key=rank)
    entered_sell.sort(key=lambda r: -(r["price_now"] / r["sell_above"]))

    in_buy = sorted([r for r in rows if r["zone"] in ("strong", "buy")], key=rank)
    in_sell = sorted([r for r in rows if r["zone"] == "sell"], key=lambda r: -(r["price_now"] / r["sell_above"]))

    # 3b. report card log: grade old entries, then log every new buy-zone entry (alerted or not)
    grade_log(log, items, hist, today, args.asof, stamp)
    for r in entered_buy:
        log.append({"item": r["item"], "at": stamp.isoformat(), "price": r["price_now"], "buy": r["buy_below"],
                    "sell": r["sell_above"], "level": r["zone"], "posted": r["zone"] == "strong",
                    "market_7d": round(market_7d, 4) if market_7d is not None else None, "status": "open"})

    # 3c. holdings
    hstate = state.setdefault("holdings", {})
    hold_alerts, hold_table = holdings_check(holdings, analysed, items, hist, today, args.asof, hstate)

    # 4. messages
    lines = []
    if first_run:
        lines.append(f"## \U0001F4E1 Swing bot is live: watching {len(watch)} items")
        lines.append("I'll post when one of them drops to its usual low or climbs into its sell zone, and once a day with the full list.")
    if hold_alerts:
        lines.append("## \U0001F4BC Your holdings")
        lines += hold_alerts
    loud = [r for r in entered_buy if r["zone"] == "strong"]
    if loud:
        lines.append(f"## \U0001F7E2 Dropped to their usual low ({len(loud)})")
        lines += [buy_line(r) for r in loud]
    if entered_sell:
        lines.append(f"## \U0001F4B0 Entered the sell zone ({len(entered_sell)})")
        lines += [sell_line(r) for r in entered_sell]
    if added and not first_run:
        lines.append(f"## \U0001F195 New swing items ({len(added)})")
        for n in added:
            a = analysed[n]
            lines.append(f"**{n}** · swings {gold(a['typical_low'])} ↔ {gold(a['typical_high'])}, {a['swings']} times in 18 months")
    if dropped and not first_run:
        lines.append(f"## \U0001F6AB No longer swinging ({len(dropped)})")
        lines.append(", ".join(f"**{n}**" for n in dropped))

    digest_due = (state.get("last_digest") != today.isoformat()) and (args.asof or now_utc.hour >= DIGEST_HOUR_UTC)
    if digest_due or first_run:
        lines.append(f"## \U0001F4CB Daily list · {today.isoformat()}")
        if market_7d is not None:
            lines.append(f"Whole market this week: **{market_7d * 100:+.1f}%**")
        if in_buy:
            top = [r for r in in_buy if r["zone"] == "strong"][:15]
            rest = [r for r in in_buy if r not in top]
            if top:
                lines.append(f"**At their usual low now ({sum(r['zone'] == 'strong' for r in in_buy)}):**")
                lines += [buy_line(r) for r in top]
            if rest:
                lines.append(f"**Also in the buy zone ({len(rest)}):** " + ", ".join(f"{r['item']} {gold(r['price_now'])}" for r in rest[:25]))
        if in_sell:
            lines.append(f"**In the sell zone now ({len(in_sell)}):** " + ", ".join(f"{r['item']} {gold(r['price_now'])}" for r in in_sell[:20]))
        if hold_table:
            lines.append("**Your holdings:**")
            lines += hold_table
        lines.append(REPLAY_NOTE)
        state["last_digest"] = today.isoformat()
        if today.weekday() == REPORT_WEEKDAY and state.get("last_report") != today.isoformat() and not first_run:
            lines += report_lines(log, stamp)
            state["last_report"] = today.isoformat()

    if lines:
        lines.append("_Levels come from each item's last 18 months; past swings don't guarantee the next one._")
        webhook = os.environ.get("SWING_WEBHOOK") or os.environ.get("DISCORD_WEBHOOK", "")
        n = post(lines, webhook, args.dry_run)
        print(f"Posted {n} message(s).")
    else:
        print("Nothing new to alert.")

    print(f"watching {len(watch)} | buy zone {len(in_buy)} | sell zone {len(in_sell)} | "
          f"entered buy {len(entered_buy)} (alerted {len(loud)}) | entered sell {len(entered_sell)} | new {len(added)} | dropped {len(dropped)}"
          f" | market 7d {'n/a' if market_7d is None else f'{market_7d * 100:+.1f}%'} | holdings alerts {len(hold_alerts)}")

    # 5. remember
    if not args.no_state:
        state.update({"updated": stamp.isoformat(), "watch": sorted(watch), "zones": zones,
                      "last_alert": {k: v for k, v in last_alert.items()
                                     if (stamp - dt.datetime.fromisoformat(v)).days < 30}})
        save(args.state_file, state)
        keep_from = stamp - dt.timedelta(days=365)
        save(args.log_file, [e for e in log if e["status"] == "open" or dt.datetime.fromisoformat(e["closed"]) >= keep_from])
        save("swing_data.json", {"generated": stamp.isoformat(), "fee": FEE,
                                 "market_7d": market_7d, "items": rows})


if __name__ == "__main__":
    main()
