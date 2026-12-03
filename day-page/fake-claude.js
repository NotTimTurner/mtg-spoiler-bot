// Stand-in for the claude.ai artifact runtime (claude.use("db" | "mcp" | "assets")) so the Tim's Day page runs offline
// on made-up data. build.mjs puts this in front of the page's own script, with window.__DAY = { BOT, FOOD } read from
// the page itself (no calendar ids live in this repo).
//
// Scenario = the URL hash: #off (normal day, nothing done), #auto (every move ticked -> auto-DONE while "another phone"
// posts the same thing), #undo (two DONE copies on the calendar), #failsave (tracker saves fail), #calfail (the Food
// Calendar and one personal calendar fail). Every calendar write is recorded in window.__calls.
(() => {
  const sc = (location.hash || "#off").slice(1);
  const { BOT, FOOD } = window.__DAY || {};
  const etIso = (d = new Date()) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" }).format(d);
  const T = etIso(), add = (iso, n) => { const d = new Date(iso + "T12:00:00"); d.setDate(d.getDate() + n); return etIso(d); };
  const Y = add(T, -1), wd = new Date(T + "T12:00:00").getDay(), MON = add(T, -((wd + 6) % 7));
  let nid = 1;
  const ev = (date, summary, obj) => ({ id: "ev" + nid, created: "2000-01-01T00:00:" + String(nid++).padStart(2, "0"), summary, description: JSON.stringify(obj), start: { date }, end: { date: add(date, 1) } });
  const bot = [ev(Y, "STATS", { cal: 1700, budget: 1800, protein: 150, fat: 45, steps: 8000 })];   // yesterday: 2,000 steps short
  if (wd !== 1) bot.push(ev(MON, "DONE", { workout: "A" }));   // this week's Monday: Lift A (left out on a Monday, when that would be today)
  const liftLetter = { 1: "A", 3: "B", 5: "C" }[wd] || "B";   // what the page should pick today (see checks.js)
  if (sc === "undo") bot.push(ev(T, "DONE", { workout: liftLetter }), ev(T, "DONE", { workout: liftLetter }));
  const PLAN = {
    A: ["DB goblet squat", "Bench press", "One-arm DB row", "DB Romanian deadlift", "Farmer carry", "Dead bug"],
    B: ["Barbell Romanian deadlift", "Incline DB press", "DB pullover", "DB reverse lunge", "DB lateral raise", "Side plank"],
    C: ["Barbell deadlift", "DB split squat", "Barbell bent-over row", "Push-ups", "Suitcase carry", "Plank"],
  };
  const docs = {
    "board/today": { date: T, asOf: "test data", balance: 10, week: 1, yesterday: 0, level: "HG", xp: 100, next: "RG", toNext: 50, levelSpan: 100,
      steps: 6400, stepsAt: "17:30", stepTarget: 10000, fitWalk: false, fitLift: false, history: [], weights: [], busted: false, owed: 0,
      lifts: { days: wd !== 1 ? [MON] : [], need: 3, pay: 3 }, streaks: {}, boss: "Test boss 0/5" },
    "board/lifts": sc === "auto" ? { _done: { d: T, moves: PLAN[liftLetter] } } : {},
    "board/hobby": {},
  };
  window.__calls = [];
  window.__bot = bot;
  window.__expect = { T, Y, MON, wd, liftLetter };
  const snapOf = (path) => ({ exists: !!docs[path], data: () => docs[path], metadata: { fromCache: false } });
  const db = {
    doc(path) {
      return {
        onSnapshot(cb) { setTimeout(() => cb(snapOf(path)), 30); return () => {}; },
        async set(data) {
          window.__calls.push(["db.set", path]);
          if (sc === "failsave" && path.startsWith("days/")) throw new Error("permission denied (test)");
          docs[path] = data;
        },
        async get() { return snapOf(path); },
      };
    },
  };
  let created = 0, failedPersonal = false;
  const mcp = {
    async callTool(server, tool, args) {
      const cal = args.calendarId === BOT ? "BOT" : args.calendarId === FOOD ? "FOOD" : "personal";
      window.__calls.push([tool, cal, args.description || args.eventId || ""]);
      await new Promise((r) => setTimeout(r, 20));
      if (tool === "list_events") {
        if (cal === "BOT") return { payload: { events: bot.slice() } };
        if (sc === "calfail" && (cal === "FOOD" || !failedPersonal)) {
          if (cal === "personal") failedPersonal = true;
          throw Object.assign(new Error("calendar unavailable (test)"), { code: "server_unavailable" });
        }
        return { payload: { events: [] } };
      }
      if (tool === "create_event") {
        const e = ev(args.startTime.slice(0, 10), args.summary, JSON.parse(args.description));
        bot.push(e); created++;
        if (sc === "auto" && created === 1) bot.push(ev(args.startTime.slice(0, 10), "DONE", JSON.parse(args.description)));   // the other phone's copy
        return { payload: { event: e } };
      }
      if (tool === "delete_event") { const i = bot.findIndex((e) => e.id === args.eventId); if (i >= 0) bot.splice(i, 1); return { payload: {} }; }
      return { payload: {} };
    },
  };
  window.claude = { use: async (what) => (what === "db" ? db : what === "mcp" ? mcp : Promise.reject(new Error("not available in the test runtime"))) };
})();
