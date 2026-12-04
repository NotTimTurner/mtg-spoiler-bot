// Checks for each scenario in fake-claude.js. They run inside the test page and report in the tab title
// ("PASS off" / "FAIL off: ...") and a box pinned to the top of the page, so a browser tool can read the result.
(() => {
  const sc = (location.hash || "#off").slice(1);
  const errors = [];
  window.addEventListener("error", (e) => errors.push("script error: " + e.message));
  window.addEventListener("unhandledrejection", (e) => errors.push("unhandled rejection: " + (e.reason && e.reason.message || e.reason)));
  const STAGE = "day-page-check-stage";
  if (sc === "auto" && sessionStorage.getItem(STAGE) !== "reload") {   // a clean start: forget earlier auto-DONE posts on this browser
    for (const k of Object.keys(localStorage)) if (k.startsWith("tims-day-wk-auto")) localStorage.removeItem(k);
  }
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const $ = (id) => document.getElementById(id);
  // A row inside a closed fold (the phone layout) has no innerText, so fall back to its textContent.
  const text = (el) => (el.innerText || el.textContent).replace(/\s+/g, " ").trim();
  const rows = () => [...document.querySelectorAll("#missions li")].map(text);
  const writes = () => window.__calls.filter((c) => c[0] !== "list_events");
  const doneToday = () => window.__bot.filter((e) => e.summary === "DONE" && e.start.date === window.__expect.T && /"workout"/.test(e.description));
  const fails = [];
  const expect = (ok, what) => { if (!ok) fails.push(what); };

  function report(extra = "") {
    for (const k of Object.keys(localStorage)) if (k.startsWith("tims-day-wk-auto")) localStorage.removeItem(k);
    const all = [...fails, ...errors];
    document.title = (all.length ? "FAIL " : "PASS ") + sc + (all.length ? ": " + all.join(" | ") : "");
    const box = document.createElement("pre");
    box.id = "day-page-report";
    box.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:99999;margin:0;padding:8px 12px;font:13px/1.4 monospace;white-space:pre-wrap;color:#fff;background:" + (all.length ? "#b00020" : "#1b5e20");
    box.textContent = document.title + (extra ? "\n" + extra : "");
    document.body.appendChild(box);
    console.log("[day-page] " + document.title);
  }

  const checks = {
    async off() {
      const { liftLetter, wd } = window.__expect, planned = [1, 3, 5].includes(wd);
      const title = $("wk-title").textContent;
      expect(title === (planned ? "Today's workout: " : "Up next, any day: ") + "Full body " + liftLetter, `workout title "${title}"`);
      expect(rows().some((t) => t.startsWith(`Lift ${liftLetter}:`)), `Daily quest lift row isn't Lift ${liftLetter}`);
      expect(document.querySelectorAll("#wk-body button[data-done]").length === 6, "the six 'Done with this move' buttons are missing");
      document.querySelector('[aria-label="Which day to mark"] button:nth-child(2)').click();
      await wait(300);
      const y = rows();
      expect(y.some((t) => /^10,000 steps/.test(t) && /2,000 short/.test(t)), "Yesterday's steps didn't settle to '2,000 short'");
      expect(!y.some((t) => /^Pedal/.test(t)), "Yesterday still shows a pedal row");
      document.querySelector('[aria-label="Which day to mark"] button:nth-child(1)').click();
    },
    async auto() {
      if (sessionStorage.getItem(STAGE) === "reload") {   // second visit: the post is remembered on this phone, so no second post
        sessionStorage.removeItem(STAGE);
        expect(writes().length === 0, "posted again after a reload: " + JSON.stringify(writes()));
        return;
      }
      const L = window.__expect.liftLetter, w = writes();
      expect(w.length === 2 && w[0][0] === "create_event" && w[0][2] === JSON.stringify({ workout: L }) && w[1][0] === "delete_event",
        "expected one post and one duplicate deleted, got " + JSON.stringify(w));
      expect(doneToday().length === 1, `${doneToday().length} DONE workout events left today (want 1)`);
      expect(/The board has it/.test(($("wk-body").querySelector(".wk-all") || {}).textContent || ""), "Workout panel doesn't say the board has it");
      if (!fails.length && !errors.length) { sessionStorage.setItem(STAGE, "reload"); location.reload(); return "reloading"; }
    },
    async undo() {
      const li = [...document.querySelectorAll("#missions li")].find((x) => /^Lift/.test(text(x)));
      const b = li && li.querySelector("button");
      expect(b && b.textContent === "Done ✓", "lift row isn't Done before Undo");
      if (!b) return;
      b.click();
      await wait(800);
      expect(writes().filter((c) => c[0] === "delete_event").length === 2, "Undo didn't delete both copies: " + JSON.stringify(writes()));
      expect(doneToday().length === 0, "a DONE copy is still on the calendar");
    },
    async failsave() {
      const panel = [...document.querySelectorAll("section")].find((s) => /Caffeine & pills/.test((s.querySelector("h2") || {}).textContent || ""));
      const b = panel && panel.querySelector("button[data-mg]");
      expect(!!b, "no caffeine button found");
      if (!b) return;
      b.click();
      await wait(400);
      const txt = panel.innerText.replace(/\s+/g, " ");
      expect(/Caffeine 0 mg/.test(txt), "the failed save stayed on screen: " + txt.slice(0, 120));
      expect(/Couldn't save that/.test(txt), "no error message after the failed save");
    },
    async calfail() {
      const e = $("sched-err");
      expect(!e.hidden, "no calendar error shown");
      expect(/Food Calendar/.test(e.textContent), "the Food Calendar failure isn't named: " + e.textContent);
      expect((e.textContent.match(/Couldn't read/g) || []).length === 2, "the failing personal calendar isn't named: " + e.textContent);
    },
  };

  window.addEventListener("load", async () => {
    await wait(sc === "auto" ? 2000 : 1200);
    if (!checks[sc]) { fails.push("unknown scenario #" + sc); return report(); }
    try { if ((await checks[sc]()) === "reloading") return; } catch (e) { fails.push("check crashed: " + e.message); }
    report();
  });
})();
