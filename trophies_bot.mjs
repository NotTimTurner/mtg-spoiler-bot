// Trophies bot: posts Tim's newly earned PlayStation trophies to #trophies.
//
// Uses the psn-api package with an NPSSO token (repo secret PSN_NPSSO).
// The NPSSO token expires after about 2 months: when it does, the bot posts
// one warning to the channel and stops until the secret is refreshed
// (sign in at playstation.com, then open https://ca.account.sony.com/api/v1/ssocookie).
//
// Runs about once an hour (when the last attempt was 55+ minutes ago) to keep PSN logins low.
// State (last check time, titles) is kept in trophies_state.json.
// Once a day it also saves Tim's whole trophy library (every game, counts, platinums)
// as "library" in that file, so the full list can be read from the bot-state branch.
// "missing" in that file holds the names of the trophies Tim hasn't earned yet, for the
// games in ALWAYS_MISSING plus his most recently played unfinished games.
// Never fails the workflow.
//
// Env vars: PSN_NPSSO, TROPHIES_WEBHOOK_URL, FORCE=1 (ignore the hourly limit)
import fs from "node:fs";
import {
  exchangeNpssoForAccessCode, exchangeAccessCodeForAuthTokens,
  getUserTitles, getTitleTrophies, getUserTrophiesEarnedForTitle,
} from "psn-api";

const STATE_FILE = new URL("./trophies_state.json", import.meta.url);
const WEBHOOK = process.env.TROPHIES_WEBHOOK_URL || "";
// Weekly recap goes to #gaming (the Free Games webhook lives there)
const RECAP_WEBHOOK = process.env.RECAP_WEBHOOK_URL || "";
const NPSSO = process.env.PSN_NPSSO || "";
const MAX_PER_TITLE = 8;
// Games that always get a list of missing trophies, and how many recent unfinished games to add
const ALWAYS_MISSING = /final fantasy (vii (remake|rebirth)|vi|ix|x|xii|Ⅻ|xiv|xv|xvi)(?![\w-])/i;
const MISSING_RECENT = 10;
const COLORS = { platinum: 0x8fb8de, gold: 0xd4af37, silver: 0xb4b4b4, bronze: 0xcd7f32 };
const UA = "DiscordBot (https://github.com/NotTimTurner/mtg-spoiler-bot, 1.0)";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function post(payload, webhook = WEBHOOK) {
  const res = await fetch(webhook, {
    method: "POST",
    headers: { "Content-Type": "application/json", "User-Agent": UA },
    body: JSON.stringify({ username: "Trophies", allowed_mentions: { parse: [] }, ...payload }),
  });
  if (!res.ok) throw new Error(`Discord ${res.status}: ${await res.text()}`);
}

function saveState(state) {
  fs.writeFileSync(STATE_FILE, JSON.stringify(state, null, 1) + "\n");
}

// Heartbeat for healthcheck.py (same format as heartbeat.py). Only error type names are kept.
const HEALTH_FILE = process.env.HEALTH_FILE || new URL("./bot_health.json", import.meta.url);
function beat({ ok = false, posted = 0, skip = null, error = null } = {}) {
  try {
    const data = fs.existsSync(HEALTH_FILE) ? JSON.parse(fs.readFileSync(HEALTH_FILE, "utf8")) : {};
    const rec = ((data.bots ||= {}).trophies ||= {});
    const at = new Date().toISOString().replace(/\.\d+Z$/, "+00:00");
    rec.last_run = at;
    if (ok) rec.last_ok = at;
    if (posted) { rec.last_post = at; rec.last_post_count = posted; rec.posts_total = (rec.posts_total || 0) + posted; }
    if (skip) rec.last_skip = { at, reason: String(skip).slice(0, 120) };
    if (error) rec.last_error = { at, type: String((error && error.name) || error).slice(0, 60) };
    const sorted = (o) => (o && typeof o === "object" && !Array.isArray(o))
      ? Object.fromEntries(Object.keys(o).sort().map((k) => [k, sorted(o[k])])) : o;
    fs.writeFileSync(HEALTH_FILE, JSON.stringify(sorted(data), null, 1) + "\n");
  } catch (e) {
    console.log(`heartbeat: couldn't record trophies (${e.name})`);
  }
}

async function main() {
  if (!WEBHOOK || !NPSSO) {
    console.log("TROPHIES_WEBHOOK_URL or PSN_NPSSO not set; skipping trophies");
    return;
  }
  const state = fs.existsSync(STATE_FILE) ? JSON.parse(fs.readFileSync(STATE_FILE, "utf8")) : null;
  // Hourly: check when the last attempt was 55+ minutes ago, however late GitHub started
  // this run (it used to need a run in the first 15 minutes of the hour and skipped the
  // whole hour otherwise). Failed sign-ins count as attempts, so PSN logins stay hourly.
  const last = state && (state.lastAttempt || state.lastCheck);
  if (last && Date.now() - new Date(last).getTime() < 55 * 60 * 1000 && process.env.FORCE !== "1") {
    console.log("Trophies: checked within the hour; skipping this run");
    return;
  }
  const runStart = new Date().toISOString();

  let auth;
  try {
    auth = await exchangeAccessCodeForAuthTokens(await exchangeNpssoForAccessCode(NPSSO));
  } catch (e) {
    console.log(`Trophies: PSN sign-in failed: ${e.message}`);
    beat({ skip: "PSN sign-in failed (PSN_NPSSO expired?)" });
    if (state) {
      state.authFails = (state.authFails || 0) + 1;   // one PSN or network hiccup isn't an expired token
      if (!state.authWarned && state.authFails >= 3) {
        await post({ content: "Trophy feed paused: the PlayStation sign-in token (PSN_NPSSO) has expired. Refresh the repo secret to turn it back on." });
        state.authWarned = true;
      }
      state.lastAttempt = runStart;
      saveState(state);
    }
    return;
  }

  let library = state && state.library;
  try {
    library = await fetchLibrary(auth, library);
  } catch (e) {
    console.log(`Trophies: library snapshot failed: ${e.message}`);
  }

  let missing = state && state.missing;
  try {
    missing = await fetchMissing(auth, missing);
  } catch (e) {
    console.log(`Trophies: missing list failed: ${e.message}`);
  }

  const week = (state && state.week) || [];
  const { trophyTitles } = await getUserTitles(auth, "me", { limit: 50 });
  if (!state) {
    const plats = trophyTitles.filter((t) => t.earnedTrophies.platinum > 0).length;
    saveState({ lastCheck: runStart, authWarned: false, library, missing });
    await post({ content: `Trophy feed connected. Watching ${trophyTitles.length} recent games (${plats} with platinums). New trophies will show up here.` });
    console.log("Trophies: first run, state saved");
    return;
  }

  if (state.authFails) delete state.authFails;

  const since = new Date(state.lastCheck);
  // Trophies earned offline sync later with their old time, so look back a week and skip what "week" says was posted.
  const back = new Date(Math.min(since.getTime(), Date.now() - 7 * 864e5));
  const posted = new Set(week.map((w) => `${w.game}|${w.at}`));
  const changed = trophyTitles.filter((t) => new Date(t.lastUpdatedDateTime) > since);
  console.log(`Trophies: ${changed.length} game(s) with new trophies since ${state.lastCheck}`);
  let count = 0;
  let lastTrophy = state.lastTrophy || null;
  // Save as we go: after each game's trophies are posted, add them to "week" and save,
  // so a failure on a later game can't re-post this one next run.
  for (const t of changed.reverse()) {
    const opts = { npServiceName: t.npServiceName };
    const earned = await getUserTrophiesEarnedForTitle(auth, "me", t.npCommunicationId, "all", opts);
    const fresh = earned.trophies
      .filter((x) => x.earned && x.earnedDateTime && new Date(x.earnedDateTime) > back
        && !posted.has(`${t.trophyTitleName}|${x.earnedDateTime}`))
      .sort((a, b) => new Date(a.earnedDateTime) - new Date(b.earnedDateTime));
    if (!fresh.length) continue;
    const info = await getTitleTrophies(auth, t.npCommunicationId, "all", opts);
    const byId = new Map(info.trophies.map((x) => [x.trophyId, x]));
    const total = Object.values(t.earnedTrophies).reduce((a, b) => a + b, 0);
    const defined = Object.values(t.definedTrophies).reduce((a, b) => a + b, 0);
    const show = fresh.length > MAX_PER_TITLE
      ? [...fresh.filter((x) => x.trophyType === "platinum"), ...fresh.filter((x) => x.trophyType !== "platinum").slice(-(MAX_PER_TITLE - 1))]
      : fresh;
    const embeds = show.map((x) => {
      const d = byId.get(x.trophyId) || {};
      const plat = x.trophyType === "platinum";
      return {
        author: { name: t.trophyTitleName, icon_url: t.trophyTitleIconUrl },
        title: (plat ? "Platinum! " : "") + (d.trophyName || "Trophy"),
        description: d.trophyDetail || "",
        color: COLORS[x.trophyType] || 0x5865f2,
        thumbnail: d.trophyIconUrl ? { url: d.trophyIconUrl } : undefined,
        footer: { text: `${x.trophyType[0].toUpperCase()}${x.trophyType.slice(1)}` +
          (x.trophyEarnedRate ? ` · ${x.trophyEarnedRate}% of players` : "") +
          ` · ${total}/${defined} (${t.progress}%)` },
        timestamp: x.earnedDateTime,
      };
    });
    if (fresh.length > show.length) {
      embeds.unshift({ author: { name: t.trophyTitleName, icon_url: t.trophyTitleIconUrl },
        description: `${fresh.length} new trophies; showing the latest ${show.length}.`, color: 0x5865f2 });
    }
    for (let i = 0; i < embeds.length; i += 10) {
      await post({ embeds: embeds.slice(i, i + 10) });
      await sleep(1500);
    }
    count += fresh.length;
    const newest = fresh[fresh.length - 1];
    if (!lastTrophy || new Date(newest.earnedDateTime) > new Date(lastTrophy.at)) lastTrophy = { game: t.trophyTitleName, name: (byId.get(newest.trophyId) || {}).trophyName || "Trophy",
      type: newest.trophyType, at: newest.earnedDateTime };
    for (const x of fresh) week.push({ game: t.trophyTitleName, type: x.trophyType, at: x.earnedDateTime });
    saveState({ ...state, week, lastTrophy, lastAttempt: runStart, library, missing });
  }
  const recapDate = await weeklyRecap(week, state.lastRecap);
  let nowPlaying = { id: state.nowPlayingId, sig: state.nowPlayingSig };
  try {
    nowPlaying = await updateNowPlaying(trophyTitles, lastTrophy, nowPlaying);
  } catch (e) {
    console.log(`Now Playing card error: ${e.message}`);
  }
  const cutoff = Date.now() - 8 * 864e5;
  saveState({ lastCheck: runStart, lastAttempt: runStart, authWarned: false, lastRecap: recapDate || state.lastRecap,
    week: week.filter((w) => new Date(w.at).getTime() > cutoff), lastTrophy,
    nowPlayingId: nowPlaying.id, nowPlayingSig: nowPlaying.sig, library, missing });
  console.log(`${count} trophy(s) posted`);
  beat({ ok: true, posted: count });
}

// Whole trophy library, refreshed at most once a day (LIBRARY=1 forces it).
// One row per game: name, platform, progress %, earned and defined counts as
// [bronze, silver, gold, platinum], and when it last changed. Newest first.
async function fetchLibrary(auth, prev) {
  if (prev && prev.at && Date.now() - new Date(prev.at).getTime() < 20 * 3600e3 && process.env.LIBRARY !== "1") {
    return prev;
  }
  const titles = await allTitles(auth);
  const counts = (o) => ["bronze", "silver", "gold", "platinum"].map((k) => (o && o[k]) || 0);
  const games = titles
    .sort((a, b) => new Date(b.lastUpdatedDateTime) - new Date(a.lastUpdatedDateTime))
    .map((t) => ({
      name: t.trophyTitleName, platform: t.trophyTitlePlatform, progress: t.progress,
      earned: counts(t.earnedTrophies), defined: counts(t.definedTrophies),
      last: String(t.lastUpdatedDateTime || "").slice(0, 10),
    }));
  const total = games.reduce((a, g) => a.map((n, i) => n + g.earned[i]), [0, 0, 0, 0]);
  console.log(`Trophies: library snapshot, ${games.length} games, ${total[3]} platinums`);
  return { at: new Date().toISOString(), games: games.length, earned: total, list: games };
}

// Every title on the account, 800 per page.
async function allTitles(auth) {
  const titles = [];
  for (let offset = 0; ; ) {
    const r = await getUserTitles(auth, "me", { limit: 800, offset });
    const page = r.trophyTitles || [];
    titles.push(...page);
    offset += page.length;
    if (!page.length || offset >= (r.totalItemCount || 0)) return titles;
  }
}

// Names of the trophies not earned yet, per game (key: npCommunicationId). A game is only
// looked up again when its trophies changed, so most runs cost one PSN request.
// A game that fails keeps its old entry; a finished game drops off the list.
async function fetchMissing(auth, prev) {
  const unfinished = (await allTitles(auth))
    .filter((t) => t.progress < 100)
    .sort((a, b) => new Date(b.lastUpdatedDateTime) - new Date(a.lastUpdatedDateTime));
  const always = unfinished.filter((t) => ALWAYS_MISSING.test(t.trophyTitleName));
  const recent = unfinished.filter((t) => !always.includes(t)).slice(0, MISSING_RECENT);
  const out = {};
  for (const t of [...always, ...recent]) {
    const id = t.npCommunicationId;
    const old = prev && prev[id];
    if (old && old.last === t.lastUpdatedDateTime) { out[id] = old; continue; }
    try {
      const opts = { npServiceName: t.npServiceName };
      const earned = await getUserTrophiesEarnedForTitle(auth, "me", id, "all", opts);
      const info = await getTitleTrophies(auth, id, "all", opts);
      const mine = new Map(earned.trophies.map((x) => [x.trophyId, x]));
      out[id] = {
        name: t.trophyTitleName, platform: t.trophyTitlePlatform, last: t.lastUpdatedDateTime,
        list: info.trophies.filter((x) => !(mine.get(x.trophyId) || {}).earned).map((x) => ({
          name: x.trophyName, type: x.trophyType, detail: x.trophyDetail,
          rate: (mine.get(x.trophyId) || {}).trophyEarnedRate,
        })),
      };
      await sleep(500);
    } catch (e) {
      console.log(`Trophies: no missing list for ${t.trophyTitleName}: ${e.message}`);
      if (old) out[id] = old;
    }
  }
  return out;
}

// "Now Playing" card in #trophies: one message the bot keeps editing (Tim pins it).
// Shows the most recently played game and its trophy count, like Tim's
// nickname "Final fantasy Resonance[14/40]" (bots can't change the owner's nickname).
async function updateNowPlaying(titles, lastTrophy, prev) {
  const t = [...titles].sort((a, b) => new Date(b.lastUpdatedDateTime) - new Date(a.lastUpdatedDateTime))[0];
  if (!t) return prev;
  const sum = (o) => Object.values(o).reduce((a, b) => a + b, 0);
  const earned = sum(t.earnedTrophies), total = sum(t.definedTrophies);
  const e = t.earnedTrophies, d = t.definedTrophies;
  const plat = d.platinum ? (e.platinum ? "🏆 Platinum earned!" : "Platinum not yet") : "No platinum in this game";
  const lines = [
    `**${earned}/${total}** trophies · **${t.progress}%**`,
    `🥇 ${e.gold}/${d.gold}  🥈 ${e.silver}/${d.silver}  🥉 ${e.bronze}/${d.bronze}`,
    plat,
  ];
  if (lastTrophy && lastTrophy.game === t.trophyTitleName) {
    lines.push(`Latest: **${lastTrophy.name}** (${lastTrophy.type}) <t:${Math.floor(new Date(lastTrophy.at) / 1000)}:R>`);
  }
  const sig = `${t.npCommunicationId}|${earned}|${t.progress}|${lastTrophy ? lastTrophy.at : ""}`;
  if (prev.id && prev.sig === sig) return prev;          // nothing changed
  const payload = {
    username: "Trophies", allowed_mentions: { parse: [] },
    embeds: [{
      author: { name: "🎮 Tim is playing" },
      title: `${t.trophyTitleName} [${earned}/${total}]`,
      description: lines.join("\n"),
      thumbnail: t.trophyTitleIconUrl ? { url: t.trophyTitleIconUrl } : undefined,
      color: e.platinum ? 0x8fb8de : 0x5865f2,
      footer: { text: "Updates automatically" },
      timestamp: t.lastUpdatedDateTime,
    }],
  };
  const headers = { "Content-Type": "application/json", "User-Agent": UA };
  if (prev.id) {
    const res = await fetch(`${WEBHOOK}/messages/${prev.id}`, { method: "PATCH", headers, body: JSON.stringify(payload) });
    if (res.ok) {
      console.log(`Now Playing card updated: ${t.trophyTitleName} [${earned}/${total}]`);
      return { id: prev.id, sig };
    }
    if (res.status !== 404) throw new Error(`Discord ${res.status} on the edit; trying again next run`);
    console.log("The Now Playing card was deleted; posting a new one");
  }
  const res = await fetch(`${WEBHOOK}?wait=true`, { method: "POST", headers, body: JSON.stringify(payload) });
  if (!res.ok) throw new Error(`Discord ${res.status}: ${await res.text()}`);
  const msg = await res.json();
  console.log(`Now Playing card posted (message ${msg.id}); pin it in #trophies`);
  return { id: msg.id, sig };
}

// Sunday evening (7 PM ET hour): post a "what we're playing" recap in #gaming
async function weeklyRecap(week, lastRecap) {
  if (!RECAP_WEBHOOK) return null;
  const now = new Date();
  const et = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", weekday: "short", hour: "numeric", hour12: false, year: "numeric", month: "2-digit", day: "2-digit" })
    .formatToParts(now).reduce((o, p) => ({ ...o, [p.type]: p.value }), {});
  const today = `${et.year}-${et.month}-${et.day}`;
  if (et.weekday !== "Sun" || Number(et.hour) !== 19 || lastRecap === today) return null;
  const since = now.getTime() - 7 * 864e5;
  const recent = week.filter((w) => new Date(w.at).getTime() > since);
  const byGame = {};
  for (const w of recent) (byGame[w.game] ||= []).push(w.type);
  const lines = Object.entries(byGame).sort((a, b) => b[1].length - a[1].length).map(([g, types]) => {
    const plat = types.includes("platinum") ? " (Platinum!)" : "";
    return `• **${g}**: ${types.length} troph${types.length === 1 ? "y" : "ies"}${plat}`;
  });
  const content = [
    "**Weekly recap: what are you playing?**",
    recent.length ? `Tim earned ${recent.length} trophies this week:` : "Quiet trophy week for Tim.",
    ...lines,
    "",
    "Drop what you've been playing (or stuck on) this week below.",
  ].join("\n");
  await post({ username: "Weekly Recap", content: content.slice(0, 1990) }, RECAP_WEBHOOK);
  return today;
}

main().catch((e) => {
  console.log(`Trophies bot error: ${e.message}`);
  beat({ error: e });
});
