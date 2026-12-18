/**
 * Gold Upgrader — trusted server-side wager processor.
 *
 * Required Netlify environment variables:
 *   FIREBASE_API_KEY   — public Firebase Web API key for Identity Toolkit token validation
 *   FIREBASE_DB_SECRET — existing RTDB admin database secret used by the Ko-fi webhook
 *
 * The browser must send a Firebase ID token and a unique playId. Outcomes, wallet
 * checks, ledger writes, cooldown enforcement and idempotency are all server-side.
 */
const crypto = require("crypto");

const FIREBASE_DB = "https://standoff-2-tracker-default-rtdb.firebaseio.com";
const ALLOWED_ORIGINS = new Set([
  "https://cheapstandoff2gold.com",
  "https://www.cheapstandoff2gold.com"
]);
const WELCOME_POINTS = 10;
const DAY_MS = 86400000;
const WEEK_MS = 7 * DAY_MS;
const CHECKIN_POINTS = 3;
const CHECKIN_STREAK_BONUS = 25;
const TASK_POINTS = {
  discord: 10, youtube: 10, tiktok: 10,
  tracker_watch: 15, tracker_alert: 15
};
const DAILY_GOLD = { bronze: 25, silver: 67, gold: 217 };
const FIRST_EXCHANGE_BONUS = 25;
const RATING_BONUS = 5;
const TRACKER_WEEK_BONUS = 10;
const MIN_BET = 10;
const MAX_BET = 10000;
const MIN_CHANCE_BPS = 100;  // 1%
const MAX_CHANCE_BPS = 9000; // 90%
const COOLDOWN_MS = 3000;
const HISTORY_LIMIT = 100;

function json(statusCode, body, origin) {
  return {
    statusCode,
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": "no-store",
      "Access-Control-Allow-Origin": origin || "https://cheapstandoff2gold.com",
      "Access-Control-Allow-Headers": "Content-Type, Authorization",
      "Access-Control-Allow-Methods": "POST, OPTIONS",
      "Vary": "Origin"
    },
    body: JSON.stringify(body)
  };
}

function dayIdx(ts) { return Math.floor(ts / DAY_MS); }
function weekIdx(ts) { return Math.floor((ts + 3 * DAY_MS) / WEEK_MS); }

function walletBalance(p, now) {
  p = p || {};
  let balance = WELCOME_POINTS;
  for (const l of Object.values(p.ledger || {})) balance += Number(l && l.amt) || 0;

  const days = Object.keys(p.checkins || {})
    .filter(k => {
      const v = p.checkins[k];
      return v && typeof v.ts === "number" && String(dayIdx(v.ts)) === k;
    })
    .map(Number).sort((a, b) => a - b);
  let run = 0, prev = null;
  for (const d of days) {
    run = prev !== null && d === prev + 1 ? run + 1 : 1;
    prev = d;
    balance += CHECKIN_POINTS + (run % 7 === 0 ? CHECKIN_STREAK_BONUS : 0);
  }

  for (const [k, v] of Object.entries(p.tasks || {})) {
    if (v && typeof v.ts === "number" && TASK_POINTS[k]) balance += TASK_POINTS[k];
  }
  const currentWeek = weekIdx(now);
  for (const [k, v] of Object.entries(p.video || {})) {
    if (v && typeof v.ts === "number" && String(weekIdx(v.ts)) === k) balance += 15;
  }

  const today = dayIdx(now);
  for (const per of Object.values(p.periods || {})) {
    if (!per) continue;
    const daily = DAILY_GOLD[per.tier] || 0;
    if (!daily || !per.start || !per.end) continue;
    const first = dayIdx(per.start);
    const lastDay = dayIdx(per.end) - 1;
    const n = Math.max(0, Math.min(today, lastDay) - first + 1);
    balance += daily * n;
  }

  const visitsByWeek = {};
  for (const [k, v] of Object.entries(p.trackerVisits || {})) {
    if (!v || typeof v.ts !== "number" || String(dayIdx(v.ts)) !== k) continue;
    const w = weekIdx(v.ts);
    visitsByWeek[w] = (visitsByWeek[w] || 0) + 1;
  }
  for (const count of Object.values(visitsByWeek)) {
    if (count >= 3) balance += TRACKER_WEEK_BONUS;
  }

  const exchanges = p.exchanges || {};
  const filled = Object.values(exchanges).filter(x => x && x.status === "filled")
    .sort((a, b) => (a.filledAt || a.createdAt || 0) - (b.filledAt || b.createdAt || 0));
  if (filled.length) balance += FIRST_EXCHANGE_BONUS;
  for (const [id, rating] of Object.entries(p.ratings || {})) {
    if (rating && typeof rating.ts === "number" && exchanges[id] && exchanges[id].status === "filled") {
      balance += RATING_BONUS;
    }
  }
  for (const x of Object.values(exchanges)) {
    if (!x || x.status === "rejected" || x.status === "cancelled") continue;
    balance -= Number(x.amt) || 0;
  }
  return Math.floor(balance);
}

async function verifyIdToken(idToken, apiKey) {
  const response = await fetch(
    "https://identitytoolkit.googleapis.com/v1/accounts:lookup?key=" + encodeURIComponent(apiKey),
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idToken })
    }
  );
  if (!response.ok) throw new Error("AUTH_INVALID");
  const data = await response.json();
  const user = data && data.users && data.users[0];
  if (!user || !user.localId || user.emailVerified !== true) throw new Error("AUTH_UNVERIFIED");
  return user.localId;
}

async function readPoints(uid, dbSecret) {
  const url = FIREBASE_DB + "/points/" + encodeURIComponent(uid) +
    ".json?auth=" + encodeURIComponent(dbSecret);
  const response = await fetch(url, { headers: { "X-Firebase-ETag": "true" } });
  if (!response.ok) throw new Error("DB_READ_FAILED");
  return { data: (await response.json()) || {}, etag: response.headers.get("ETag") };
}

async function writePoints(uid, points, etag, dbSecret) {
  const url = FIREBASE_DB + "/points/" + encodeURIComponent(uid) +
    ".json?auth=" + encodeURIComponent(dbSecret);
  return fetch(url, {
    method: "PUT",
    headers: {
      "Content-Type": "application/json",
      "If-Match": etag
    },
    body: JSON.stringify(points)
  });
}

exports.handler = async function(event) {
  const origin = event.headers && (event.headers.origin || event.headers.Origin);
  if (event.httpMethod === "OPTIONS") {
    if (!ALLOWED_ORIGINS.has(origin)) return json(403, { error: "Origin not allowed" }, origin);
    return json(204, {}, origin);
  }
  if (event.httpMethod !== "POST") return json(405, { error: "Method not allowed" }, origin);
  if (!ALLOWED_ORIGINS.has(origin)) return json(403, { error: "Origin not allowed" }, origin);

  const apiKey = process.env.FIREBASE_API_KEY;
  const dbSecret = process.env.FIREBASE_DB_SECRET;
  if (!apiKey || !dbSecret) {
    console.error("Gold Upgrader is missing FIREBASE_API_KEY or FIREBASE_DB_SECRET");
    return json(503, { error: "Gold Upgrader is temporarily unavailable" }, origin);
  }

  try {
    const authHeader = event.headers && (event.headers.authorization || event.headers.Authorization);
    const tokenMatch = String(authHeader || "").match(/^Bearer\s+(.+)$/i);
    if (!tokenMatch) return json(401, { error: "Sign in again to play" }, origin);

    let body;
    try { body = JSON.parse(event.body || "{}"); }
    catch (_) { return json(400, { error: "Invalid request" }, origin); }

    const bet = Number(body.bet);
    const chanceBps = Number(body.chanceBps);
    const playId = String(body.playId || "");
    if (!Number.isSafeInteger(bet) || bet < MIN_BET || bet > MAX_BET) {
      return json(400, { error: "Bet must be between 10 and 10,000 points" }, origin);
    }
    if (!Number.isSafeInteger(chanceBps) ||
        chanceBps < MIN_CHANCE_BPS || chanceBps > MAX_CHANCE_BPS) {
      return json(400, { error: "Win chance must be between 1% and 90%" }, origin);
    }
    if (!/^[A-Za-z0-9_-]{16,80}$/.test(playId)) {
      return json(400, { error: "Invalid play ID" }, origin);
    }

    const uid = await verifyIdToken(tokenMatch[1], apiKey);
    const now = Date.now();
    const win = crypto.randomInt(0, 10000) < chanceBps;
    const multiplier = 0.93 / (chanceBps / 10000);
    const payout = win ? Math.floor(bet * multiplier) : 0;

    // ETag compare-and-swap protects concurrent plays and wallet writes. A repeated
    // playId returns the original result without charging the user a second time.
    for (let attempt = 0; attempt < 5; attempt++) {
      const snapshot = await readPoints(uid, dbSecret);
      const points = snapshot.data || {};
      points.ledger = points.ledger || {};
      points.upgraderHistory = points.upgraderHistory || {};

      const prior = points.upgraderHistory[playId];
      if (prior) return json(200, prior, origin);

      const lastPlayed = Number(points.upgraderLastPlayedAt) || 0;
      if (now - lastPlayed < COOLDOWN_MS) {
        return json(429, { error: "Please wait a moment before playing again", cooldownMs: COOLDOWN_MS - (now - lastPlayed) }, origin);
      }

      const balance = walletBalance(points, now);
      if (balance < bet) return json(400, { error: "Not enough points", balance }, origin);

      const ts = now;
      const betId = "upg_" + playId + "_bet";
      points.ledger[betId] = {
        amt: -bet, kind: "game", label: "Gold Upgrader wager", ts,
        game: "gold-upgrader", playId
      };
      if (win) {
        const winId = "upg_" + playId + "_win";
        points.ledger[winId] = {
          amt: payout, kind: "game", label: "Gold Upgrader win", ts,
          game: "gold-upgrader", playId
        };
      }

      const result = {
        playId, bet, chance: chanceBps / 100,
        multiplier: Number(multiplier.toFixed(4)),
        won: win, payout, net: win ? payout - bet : -bet,
        balance: balance + (win ? payout - bet : -bet),
        createdAt: ts
      };
      points.upgraderHistory[playId] = result;
      const historyKeys = Object.keys(points.upgraderHistory);
      if (historyKeys.length > HISTORY_LIMIT) {
        historyKeys.sort((a, b) =>
          (points.upgraderHistory[a].createdAt || 0) - (points.upgraderHistory[b].createdAt || 0)
        );
        for (const key of historyKeys.slice(0, historyKeys.length - HISTORY_LIMIT)) {
          delete points.upgraderHistory[key];
        }
      }
      points.upgraderLastPlayedAt = ts;

      const write = await writePoints(uid, points, snapshot.etag, dbSecret);
      if (write.status === 412) continue;
      if (!write.ok) {
        console.error("Gold Upgrader RTDB write failed:", write.status, await write.text());
        return json(503, { error: "Could not complete the play. Please try again." }, origin);
      }
      return json(200, result, origin);
    }
    return json(409, { error: "Wallet changed during the play. Please try again." }, origin);
  } catch (error) {
    if (error.message === "AUTH_INVALID" || error.message === "AUTH_UNVERIFIED") {
      return json(401, { error: "Please use a verified account to play" }, origin);
    }
    console.error("Gold Upgrader error:", error);
    return json(500, { error: "Something went wrong. Please try again." }, origin);
  }
};
