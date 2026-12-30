#!/usr/bin/env python3
"""
Game bot ("Quest Log"): Tim's real-life GTA-style game.
Daily missions (food goals, steps, lifts, meal prep) pay or cost REAL dollars in a balance Tim can
spend on Magic. Tim moves all real money himself; the bot only keeps score. Also: XP + Gunpla levels,
a weekly boss (XP only), the workout guide card, the Sunday meal plan and schedule reminders.

Input: a private Google Calendar ("Tim HQ Bot", secret iCal URL in GAME_ICS_URL) used as a mailbox.
  * STATS (all-day, JSON description) written by the daily food-logging chat:
      {"cal": 1840, "budget": 1848, "protein": 142, "sat_fat": 13, "sugar": 48, "steps": 9200,
       "workout": "A", "pedal_min": 25, "weight": 231.4, "meal_prep": true, "cook_extra": true, "activity": true}
    Missing money fields count as a miss.
  * SPEND / SAVED (all-day, {"amount": N, "note": "..."}): Tim spent balance on Magic / moved money to savings.
  * MEALPLAN (Sunday, Markdown) from the Sunday meal-plan task -> #meal-plan.
  Since Dec 2026 the same events also live in Tim's Day's own database (so Claude writes them without a
  Google Calendar prompt). The Game sync task on Tim's PC copies them, encrypted with GAME_STATE_KEY, to
  mailbox.enc on the `mailbox` branch; the bot reads that file and the calendar together (see mailbox_cal).
  Newer entries also come from Tim's private Google Sheet, through the script on it (see read_sheet).
  Older events stay on the calendar; the Day page removes one by writing a {"deleted": true} entry for it.

Output (Discord webhooks): GAME_WEBHOOK_URL (#workouts: mission board edited in place, day payouts,
weekly payday, reminders), MEALPLAN_WEBHOOK_URL, GUIDES_WEBHOOK_URL.
State: game_state.json (hub_bot.py reads todayLine). Never fails the workflow. DRY_RUN=1 prints only.
"""
import hashlib
import hmac
import json
import math
import random
import re
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from botkit import DISCORD_UA, HERE, beat, dry_run, get_bytes, load_json, log, open_url, post_webhook, save_json

ET = ZoneInfo("America/New_York")
STATE_FILE = HERE / "game_state.json"
DRY_RUN = dry_run()
UA = DISCORD_UA

# ---- goals (Lose It goals, Oct 30 2026) ----
GOALS = {"protein": 140, "sat_fat": 15, "fat": 51, "carbs": 180, "sugar": 60, "fiber": 30, "chol": 200, "steps": 10000}

# ---- workout plan: 3 lifts after work (Mon/Wed/Fri); pedal only to catch up on steps ----
LIFT_DAYS = {0: "A", 2: "B", 4: "C"}  # weekday -> workout (the planned days; from LIFT_ANYDAY a lift counts on any day)
LIFT_ANYDAY = "2026-11-30"  # Lifts pay on any day: +$3 each for the first 3 in a Mon-Sun week, -$3 per lift short at week close
LIFTS_PER_WEEK = 3
WORKOUTS = {  # 3-day full-body split (full sets; until FULL_SETS_FROM it's 2 sets of 12, lighter)
    "A": ("Full body A", ["DB goblet squat 4×8–10", "Bench press 4×6–8", "One-arm DB row 3×10/side",
                          "DB Romanian deadlift 3×10", "Farmer carry 3×40 steps", "Dead bugs + toe taps + leg kicks 3×10 each"]),
    "B": ("Full body B", ["Barbell Romanian deadlift 4×8", "Flat DB press 3×10", "DB pullover 3×12",
                          "Assisted reverse lunge 3×8/leg", "DB lateral raise 3×12", "Side plank 3×30 s/side"]),
    "C": ("Full body C", ["Barbell deadlift 3×5", "DB split squat 3×8/leg", "Barbell bent-over row 4×8",
                          "Push-ups 3×as many as good form allows", "Suitcase carry 3×30 steps/side", "Plank 3×30–45 s"]),
}
FULL_SETS_FROM = "2026-12-28"  # first month: 2 sets of 12 with lighter weight (carries 2×40 / 2×30 steps, planks 2×30 s)
PEDAL_GOAL = 10  # minutes for the pedal XP bonus (Concept2 rower minutes count as pedal_min too, Tim Dec 10)
STEP_TARGET = 10000  # Tim's daily step target; short of it at 5 PM -> pedal to catch up
PEDAL_STEPS_PER_MIN = 100  # light pedaling ~3.5-4.0 MET (2024 Compendium 01210/01214) vs walking 2.8-3.4 mph 3.8 MET at ~100 steps a minute
ROW_STEPS_PER_MIN = 190  # Concept2 rowing, general 7.3 MET (2024 Compendium 02070), ~1.9x walking effort (Tim, Dec 14)
WALK_ONLY_UNDER = 50  # this few steps short -> a lap around the house, not the pedal (Tim, Dec 14)


def pedal_minutes(steps, per_min=PEDAL_STEPS_PER_MIN):
    """Whole minutes (rounded up, max 60) to reach STEP_TARGET from `steps` at `per_min` steps a minute; 0 = not needed."""
    if steps is None or steps >= STEP_TARGET:
        return 0
    return min(60, -(-(STEP_TARGET - steps) // per_min))


def row_minutes(steps):
    return pedal_minutes(steps, ROW_STEPS_PER_MIN)
DONE_KEYS = ("workout", "cook_extra", "activity", "meal_prep", "pedal_min", "pills", "weighed")  # what the Day page can mark ("pills": 4 once all four are ticked in its tracker; "weighed": true from the weigh-in row)
WEIGH_START = "2026-12-13"  # Daily weigh-in quest (Tim, Dec 12): 10 XP for a weigh-in that day (Fitbit weight, STATS "weight" or a Day-page tap); XP only, no back-pay
GUIDES_CHANNEL = "1573751266402635786"  # #workout-guides (Tim + Daisy)


def split_move(move):
    """'Plank 3×30 s' -> ('Plank', '3×30 s')."""
    words = move.split(" ")
    for i, w in enumerate(words):
        if w[:1].isdigit():
            return " ".join(words[:i]), " ".join(words[i:])
    return move, ""


def video(exercise):
    """YouTube search link for a form tutorial (search links never go stale)."""
    name = split_move(exercise)[0].replace("DB ", "dumbbell ")
    return "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(f"how to {name} proper form")


# ---- XP table ----
LEVELS = [(0, "SD"), (300, "HG"), (900, "RG"), (2000, "MG"), (4000, "PG"), (7000, "PG Unleashed")]
FAT_SWAP = "2026-11-30"  # Total fat < 51 g replaces sat fat as the $1 mission, perfect-day goal and boss; sat fat becomes 10 XP only
BOSSES = {  # key: (name, emoji, stat checker, hits needed per week)
    "sat_fat": ("Sat Fat Dragon", "🐉", "sat fat under 15 g", 5),
    "fat": ("Grease Golem", "🧈", "fat under 51 g", 5),
    "carbs": ("Carb Kraken", "🦑", "carbs under 180 g", 5), "fiber": ("Fiber Hydra", "🌿", "fiber 30 g+", 5),
    "protein": ("Protein Golem", "🗿", "protein 140 g+", 5),
    "lift": ("Iron Titan", "🏋️", "3 lifts this week (any day)", 3),
    "cal": ("Snack Goblin", "👺", "at or under your calorie budget", 5),
}

def hits(s):
    """Per-goal pass/fail for one day's stats (None = not reported)."""
    g = lambda k: s.get(k)
    return {
        "cal": None if g("cal") is None or g("budget") is None else g("cal") <= g("budget"),
        "protein": None if g("protein") is None else g("protein") >= GOALS["protein"],
        "sat_fat": None if g("sat_fat") is None else g("sat_fat") < GOALS["sat_fat"],
        "carbs": None if g("carbs") is None else g("carbs") < GOALS["carbs"], "sugar": None if g("sugar") is None else g("sugar") < GOALS["sugar"],
        "fiber": None if g("fiber") is None else g("fiber") >= GOALS["fiber"],
        "fat": None if g("fat") is None else g("fat") < GOALS["fat"],  # total fat < 51 g (25% of 1,834); the $1 mission from FAT_SWAP
        "chol": None if g("chol") is None else g("chol") < GOALS["chol"],
        "steps": None if g("steps") is None else g("steps") >= GOALS["steps"],
        "lift": bool(s.get("workout")),
        "pedal": None if g("pedal_min") is None else g("pedal_min") >= PEDAL_GOAL,
        "pills": None if g("pills") is None else g("pills") >= 4,
        "weighed": bool(s.get("weighed")),
    }


def score(day, s):
    h = hits(s)
    xp, lines = 10, ["+10 logged"]
    swap = day.isoformat() >= FAT_SWAP
    table = [("cal", 20, "calories ≤ budget"), ("protein", 25, "protein 140 g+"),
             ("fat", 20, "fat < 51 g") if swap else ("sat_fat", 20, "sat fat < 15 g"),
             ("carbs", 10, "carbs < 180 g"), ("fiber", 10, "fiber 30 g+"),
             ("sat_fat", 10, "sat fat < 15 g") if swap else ("fat", 10, "fat < 51 g"),
             ("steps", 15, "10k steps"), ("pedal", 10, "pedal/row session"), ("pills", 5, "all 4 pills"), ("weighed", 10, "weighed in")]
    for k, pts, label in table:
        if h[k]:
            xp += pts; lines.append(f"+{pts} {label}")
    if s.get("cal") is not None and s.get("budget") is not None and not h["cal"] and s["cal"] - s["budget"] <= 100:
        xp += 5; lines.append("+5 within 100 of budget")
    if (s.get("protein") or 0) >= 120 and not h["protein"]:
        xp += 10; lines.append("+10 protein 120 g+")
    if (s.get("steps") or 0) >= 12500:
        xp += 10; lines.append("+10 12.5k steps bonus")
    if s.get("workout"):
        full = day.weekday() in LIFT_DAYS or day.isoformat() >= LIFT_ANYDAY  # Any day counts in full
        pts = 40 if full else 20
        xp += pts; lines.append(f"+{pts} workout" + ("" if full else " (bonus day)"))
    if all(h[k] for k in ("cal", "protein", "fat" if swap else "sat_fat", "carbs")):
        xp += 25; lines.append("+25 PERFECT DAY")
    return xp, h, lines


def level_of(xp):
    cur = LEVELS[0]
    for lv in LEVELS:
        if xp >= lv[0]:
            cur = lv
    i = LEVELS.index(cur)
    nxt = LEVELS[i + 1] if i + 1 < len(LEVELS) else None
    return cur, nxt


def bar(frac, n=16):
    k = max(0, min(n, round(frac * n)))
    return "█" * k + "░" * (n - k)


def week_start(d):
    return d - timedelta(days=d.weekday())  # Monday


def pick_boss(state, monday):
    """This week's boss = the goal with the worst hit rate last week (rotates if tied)."""
    prev = [d for d in state["days"] if week_start(date.fromisoformat(d)) == monday - timedelta(days=7)]
    swap = monday.isoformat() >= FAT_SWAP
    if not prev:
        return "fat" if swap else "sat_fat"
    rates = {}
    skip = {"sat_fat" if swap else "fat"}  # sat fat boss -> fat boss from FAT_SWAP
    if any(on_break(monday + timedelta(days=i)) for i in range(-7, 7)):  # no lift boss during an exercise break or the week after
        skip.add("lift")
    for k in [b for b in BOSSES if b not in skip]:
        vals = [state["days"][d]["hits"].get(k) for d in prev]
        vals = [v for v in vals if v is not None]
        rates[k] = (sum(vals) / len(vals)) if vals else 1.0
    return min(rates, key=lambda k: (rates[k], k == state.get("lastBoss")))


def boss_progress(state, monday, key):
    days = [d for d in state["days"] if week_start(date.fromisoformat(d)) == monday]
    got = sum(1 for d in days if state["days"][d]["hits"].get(key))
    return got, BOSSES[key][3]


def food_line(s):
    """Yesterday's food against the goals, for hub_bot's #today post; None when nothing was logged."""
    if not s or s.get("cal") is None:
        return None
    h, out = hits(s), []
    n = lambda x: f"{x:,.0f}"
    if s.get("budget") is not None:
        out.append(f"{'✅' if h['cal'] else '❌'} {n(s['cal'])} of {n(s['budget'])} cal")
    else:
        out.append(f"{n(s['cal'])} cal")
    for k, label, goal in (("protein", "protein", f"{GOALS['protein']}+"), ("fat", "fat", f"under {GOALS['fat']}"),
                           ("sat_fat", "sat fat", f"under {GOALS['sat_fat']}"), ("carbs", "carbs", f"under {GOALS['carbs']}"),
                           ("fiber", "fiber", f"{GOALS['fiber']}+")):
        if s.get(k) is not None:
            out.append(f"{'✅' if h[k] else '❌'} {label} {n(s[k])} g ({goal})")
    return " · ".join(out)


def streak(state, key, today):
    n, d = 0, today - timedelta(days=1)
    while True:
        rec = state["days"].get(d.isoformat())
        rested = key in EXERCISE_KEYS and on_break(d) and not (rec and rec["hits"].get(key))
        if paused(d) or rested:  # skipped: neither adds to a streak nor breaks it
            d -= timedelta(days=1)
            continue
        if not rec or not rec["hits"].get(key):
            break
        n += 1
        d -= timedelta(days=1)
    return n

# ---------- I/O ----------

def get(url):
    return get_bytes(url, headers={"User-Agent": UA})


# ---- Tim's Day database copy (mailbox.enc), read together with the calendar ----
MAILBOX_URL = "https://raw.githubusercontent.com/NotTimTurner/mtg-spoiler-bot/mailbox/mailbox.enc"
MAILBOX_STALE = timedelta(hours=6)   # older than this: days missing data wait instead of settling
MAILBOX_TYPES = ("STATS", "DONE", "MEALPLAN", "SPEND", "SAVED", "GUNPLA", "VIDEO", "QUEST", "SYSPLAN", "ACH")
MAILBOX_INFO = {"found": False, "synced": None, "items": 0, "sheet": None}   # sheet: rows read, None = not linked
_CALS = {}


def read_mailbox_file():
    """(items, synced_at) from mailbox.enc, or (None, None) when there is no file yet or no key.
    Any other failure raises, so a failed download can never look like deleted events."""
    if os.environ.get("GAME_TEST_MAILBOX") is not None:  # local testing only
        j = json.loads(os.environ["GAME_TEST_MAILBOX"]) or None
    else:
        key = os.environ.get("GAME_STATE_KEY", "").strip()
        if not key:
            return None, None
        url = os.environ.get("MAILBOX_URL", "").strip() or MAILBOX_URL
        try:
            raw = get_bytes(f"{url}?t={int(time.time())}", headers={"User-Agent": UA, "Cache-Control": "no-cache"})
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return None, None
            raise
        from cryptography.fernet import Fernet
        j = json.loads(Fernet(key.encode()).decrypt(raw.strip()))
    if not j:
        return None, None
    synced = datetime.fromisoformat(str(j["synced_at"]))
    synced = synced.replace(tzinfo=ET) if synced.tzinfo is None else synced.astimezone(ET)
    return [it for it in j.get("items", []) if isinstance(it, dict)], synced


# ---- Tim's private Google Sheet: Day-page entries in, wallet numbers out ----
# The script on the Sheet (a web app) answers only requests carrying a key made from GAME_STATE_KEY.
SHEET_LINK = HERE / "sheet_link.enc"   # {"url": the web app's address}, encrypted with GAME_STATE_KEY


class SheetError(Exception):
    """The Sheet is linked but couldn't be used this run."""


def sheet_link():
    """(url, key) of the Sheet's script, or None while it isn't linked."""
    secret = os.environ.get("GAME_STATE_KEY", "").strip()
    if not secret or not SHEET_LINK.exists():
        return None
    from cryptography.fernet import Fernet
    url = json.loads(Fernet(secret.encode()).decrypt(SHEET_LINK.read_bytes().strip()))["url"]
    return url, hmac.new(secret.encode(), b"tims-day-sheet-v1", hashlib.sha256).hexdigest()


def sheet_call(link, **body):
    """One request to the Sheet's script. The address stays out of errors, so it never reaches the public log."""
    url, key = link
    data = json.dumps(dict(body, key=key), ensure_ascii=False).encode()
    why = ""
    for wait in (3, 8, 0):
        try:
            with open_url(url, data=data, headers={"User-Agent": UA, "Content-Type": "application/json"}, timeout=45) as r:
                out = json.loads(r.read())
            if out.get("ok"):
                return out
            why = str(out.get("error", "refused"))[:60]
        except (OSError, ValueError) as ex:
            why = f"{type(ex).__name__} {getattr(ex, 'code', '')}".strip()
        time.sleep(wait)
    raise SheetError(why)


def read_sheet():
    """({id: entry}, synced) from the Sheet, or None while it isn't linked. Raises SheetError when it can't be read."""
    if os.environ.get("GAME_TEST_SHEET") is not None:  # local testing only
        out = json.loads(os.environ["GAME_TEST_SHEET"])
    else:
        link = sheet_link()
        if link is None:
            return None
        out = sheet_call(link)
    items = {}
    for row in out.get("rows", []):   # newest last; a late copy of an older version never replaces a newer one
        try:
            it = json.loads(row)
            k = str(it["id"])
            if k not in items or not older_entry(it, items[k]):
                items[k] = it
        except (ValueError, KeyError, TypeError):
            log("Game: skipped a Sheet row that isn't a game entry")
    return items, parse_when(out.get("synced"))


def parse_when(text):
    try:
        t = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.replace(tzinfo=ET) if t.tzinfo is None else t.astimezone(ET)


def older_entry(a, b):
    """Was entry `a` written before `b`? False when either has no time."""
    at_a, at_b = parse_when(a.get("at")), parse_when(b.get("at"))
    return bool(at_a and at_b and at_a < at_b)


def merge_sheet(items, synced, sheet):
    """mailbox.enc plus the Sheet. For an entry in both, the Sheet wins when its copy is the newer one."""
    rows, sheet_synced = sheet
    out = {str(it.get("id")): it for it in items or []}
    for k, it in rows.items():
        at = parse_when(it.get("at"))
        if k in out and older_entry(it, out[k]):
            continue
        if k not in out or synced is None or (sheet_synced and sheet_synced >= synced) or (at and at >= synced):
            out[k] = it
    return list(out.values()), max((t for t in (synced, sheet_synced) if t), default=None)


def save_sheet_board(state, now):
    """Sends the Day page its numbers. The page shows the older ones when this fails."""
    link = sheet_link()
    if link is None:
        return
    try:
        state["board"]["at"] = now.isoformat(timespec="seconds")
        sheet_call(link, board=json.dumps(state["board"], ensure_ascii=False))
        log("Game: numbers sent to the Sheet")
    except SheetError as ex:
        log(f"Game: couldn't send the numbers to the Sheet ({ex})")


def mailbox_events(items):
    """Database entries -> all-day calendar events shaped like the ones the Day page used to write."""
    import icalendar
    out = []
    for it in items:
        try:
            d = date.fromisoformat(str(it["date"])[:10])
            kind = str(it["type"]).strip().upper()
            uid = str(it.get("uid") or it["id"]).strip()
        except (KeyError, ValueError, TypeError):
            continue
        if it.get("deleted") or kind not in MAILBOX_TYPES or not uid:
            continue
        desc = it.get("desc", "")
        ev = icalendar.Event()
        ev.add("summary", kind)
        ev.add("dtstart", d)
        ev.add("dtend", d + timedelta(days=1))
        ev.add("uid", uid)
        ev.add("description", desc if isinstance(desc, str) else json.dumps(desc, ensure_ascii=False))
        out.append(ev)
    return out


def mailbox_cal(url):
    """The mailbox calendar plus the database copy, read once per run."""
    if url not in _CALS:
        import icalendar
        cal = icalendar.Calendar.from_ical(get(url))
        items, synced = read_mailbox_file()
        sheet = read_sheet()
        if sheet is not None and items is not None:   # mailbox.enc holds the entries from before the Sheet
            items, synced = merge_sheet(items, synced, sheet)
        MAILBOX_INFO.update(found=items is not None, synced=synced, items=len(items or []),
                            sheet=None if sheet is None else len(sheet[0]))
        # A removal on the Day page leaves a {"deleted": true} entry naming the event; it hides calendar events too.
        gone = {str(it.get("uid") or it.get("id") or "").split("@")[0] for it in items or [] if it.get("deleted")} - {""}
        if gone:
            cal.subcomponents = [c for c in cal.subcomponents
                                 if not (c.name == "VEVENT" and str(c.get("UID", "")).split("@")[0] in gone)]
        for ev in mailbox_events(items or []):
            cal.add_component(ev)
        _CALS[url] = cal
    return _CALS[url]


def mailbox_fresh():
    """Time the bot has every Day-page tap up to, or None while the database copy isn't in use."""
    return MAILBOX_INFO["synced"] if MAILBOX_INFO["found"] else None


WEEK_CLOSE_HOUR = 12   # last week's payday waits until Monday noon ET (Tim, Dec 29, 2026)


def settle_day(today, now, fresh):
    """`today` for settling: while the database copy is stale (PC off), days missing data wait instead of failing."""
    if fresh is None or now - fresh <= MAILBOX_STALE:
        return today
    return min(today, fresh.date())


def send(url, payload, edit_id=None):
    if DRY_RUN:
        log("WOULD", "EDIT" if edit_id else "POST", json.dumps(payload, ensure_ascii=False)[:1800])
        return edit_id or "dry-run"
    if edit_id:
        out = post_webhook(f"{url}/messages/{edit_id}", payload, method="PATCH")
    else:
        out = post_webhook(url, payload, "?wait=true")
    time.sleep(1.5)
    return out["id"]


NUMBER_FIELDS = ("cal", "budget", "protein", "sat_fat", "fat", "carbs", "sugar", "fiber", "chol", "steps", "pedal_min", "pills", "weight")


def clean_fields(j, what):
    """Entry numbers typed as text ("1,500") become numbers; anything that isn't a number is left out, so one
    bad field can't stop the whole game. Logs only the field's name (the log is public)."""
    out = {}
    for k, v in j.items():
        if k in NUMBER_FIELDS and v is not None and not isinstance(v, bool):
            try:
                n = float(v.replace(",", "")) if isinstance(v, str) else v
                if not math.isfinite(n):
                    raise ValueError
                v = int(n) if isinstance(v, str) and n == int(n) else n
            except (TypeError, ValueError):
                log(f"Game: {what}: '{k}' isn't a number; left out")
                continue
        elif k == "workout" and isinstance(v, (list, dict)):
            log(f"Game: {what}: 'workout' isn't readable; left out")
            continue
        out[k] = v
    return out


def read_mailbox(url, since):
    import icalendar
    import recurring_ical_events
    cal = mailbox_cal(url)
    start = datetime.combine(since, datetime.min.time(), ET)
    stats, plans, moves, flags = {}, {}, [], {}
    for ev in recurring_ical_events.of(cal).between(start, datetime.now(ET) + timedelta(days=2)):
        title = str(ev.get("SUMMARY", "")).strip().upper()
        d = ev.get("DTSTART").dt
        d = d.astimezone(ET).date() if isinstance(d, datetime) else d
        body = str(ev.get("DESCRIPTION", "") or "").strip()
        if title.startswith("STATS"):
            try:
                txt = body[body.index("{"): body.rindex("}") + 1]
                stats[d.isoformat()] = clean_fields(json.loads(txt), f"STATS on {d}")
            except ValueError as ex:
                log(f"Game: STATS on {d} isn't valid JSON ({ex})")
        elif title.startswith("MEALPLAN"):
            plans[d.isoformat()] = body
        elif title.startswith("DONE"):
            try:
                j = json.loads(body[body.index("{"): body.rindex("}") + 1])
                flags.setdefault(d.isoformat(), {}).update(clean_fields({k: v for k, v in j.items() if k in DONE_KEYS}, f"DONE on {d}"))
            except (ValueError, TypeError, AttributeError) as ex:
                log(f"Game: DONE on {d} isn't valid ({ex})")
        elif title.startswith("SPEND") or title.startswith("SAVED"):
            try:
                j = json.loads(body[body.index("{"): body.rindex("}") + 1])
                if not math.isfinite(float(j["amount"])):
                    raise ValueError("amount")
                moves.append({"id": f"{title[:5]}|{d}|{str(ev.get('UID', ''))}", "kind": title[:5].lower(),
                              "date": d.isoformat(), "amount": float(j["amount"]), "note": str(j.get("note", ""))[:200]})
            except (ValueError, KeyError, TypeError) as ex:
                log(f"Game: {title[:5]} on {d} isn't valid ({ex})")
    return stats, plans, moves, flags


# ---------- Fitbit via Google Health API (read-only; secrets live in GitHub Actions) ----------
LIFT_TYPES = ("WEIGHT", "STRENGTH", "CIRCUIT", "CROSSFIT", "CALISTHENICS", "BOOTCAMP", "TRAINING")
WALK_TYPES = ("WALK", "HIK", "RUN", "BIK", "CYCL", "SPORT", "GOLF", "SWIM", "DANC", "TENNIS")


def health_token():
    cid, sec, ref = (os.environ.get(k, "").strip() for k in ("HEALTH_CLIENT_ID", "HEALTH_CLIENT_SECRET", "HEALTH_REFRESH_TOKEN"))
    if not (cid and sec and ref):
        log("Game: Fitbit not configured (missing: " + ", ".join(n for n, v in (("HEALTH_CLIENT_ID", cid), ("HEALTH_CLIENT_SECRET", sec), ("HEALTH_REFRESH_TOKEN", ref)) if not v) + ")")
        return None
    data = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "refresh_token": ref,
                                   "grant_type": "refresh_token"}).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, headers={"User-Agent": UA})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())["access_token"]


def health_api(tok, path, body=None):
    req = urllib.request.Request("https://health.googleapis.com/v4/users/me/" + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json",
                                          "User-Agent": UA})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def civil(d):
    return {"date": {"year": d.year, "month": d.month, "day": d.day}}


def rollup(tok, kind, start, end):
    out = {}
    for p in health_api(tok, f"dataTypes/{kind}/dataPoints:dailyRollUp",
                        {"range": {"start": civil(start), "end": civil(end)}, "windowSizeDays": 1}).get("rollupDataPoints", []):
        dd = p["civilStartTime"]["date"]
        out[date(dd["year"], dd["month"], dd["day"]).isoformat()] = p
    return out


def read_fitbit(since, today):
    """{date: {"steps", "weight", "active_min", "exercises": [(type, minutes)]}}; {} when not configured."""
    tok = health_token()
    if not tok:
        return {}
    fit = {}
    end = today + timedelta(days=1)
    start = max(since, end - timedelta(days=89))
    for k, p in rollup(tok, "steps", start, end).items():
        fit.setdefault(k, {})["steps"] = int(p.get("steps", {}).get("countSum", 0))
    for k, p in rollup(tok, "weight", start, end).items():
        g = p.get("weight", {}).get("weightGramsAvg")
        if g:
            fit.setdefault(k, {})["weight"] = round(g / 453.59237, 1)
    for k, p in rollup(tok, "active-minutes", max(start, end - timedelta(days=13)), end).items():
        lv = {x.get("activityLevel"): int(x.get("activeMinutesSum", 0))
              for x in p.get("activeMinutes", {}).get("activeMinutesRollupByActivityLevel", [])}
        fit.setdefault(k, {})["active_min"] = lv.get("MODERATE", 0) + lv.get("VIGOROUS", 0)
    flt = urllib.parse.quote(f'exercise.interval.civil_start_time >= "{start.isoformat()}T00:00:00"')
    page, token = 0, ""
    while True:
        res = health_api(tok, f"dataTypes/exercise/dataPoints?filter={flt}" + (f"&pageToken={token}" if token else ""))
        for p in res.get("dataPoints", []):
            iv = p.get("exercise", {}).get("interval", {})
            try:
                st = datetime.fromisoformat(iv["startTime"].replace("Z", "+00:00")).astimezone(ET)
                en = datetime.fromisoformat(iv["endTime"].replace("Z", "+00:00")).astimezone(ET)
            except (KeyError, ValueError):
                continue
            mins = round((en - st).total_seconds() / 60)
            fit.setdefault(st.date().isoformat(), {}).setdefault("exercises", []).append(
                (p["exercise"].get("exerciseType", "OTHER"), mins))
        token = res.get("nextPageToken") or ""
        page += 1
        if not token:
            break
        if page >= 60:   # an incomplete list would look like deleted workouts (merge_fit), so count it as a failed read
            raise RuntimeError("too many workout pages")
    # (The Nov 21 "Nutrition test" that printed food-log values into the public Actions log was removed.)
    try:  # Resting heart rate + HRV for the Day page's recovery line (display only; counts go in the public log, never values)
        rec = read_recovery(tok, today)
        for k, v in rec.items():
            fit.setdefault(k, {}).update(v)
        log(f"Game: recovery ok, RHR {sum('rhr' in v for v in rec.values())} days, HRV {sum('hrv' in v for v in rec.values())} days")
    except urllib.error.HTTPError as ex:
        log(f"Game: recovery read failed: {ex.code} " + " ".join(ex.read().decode("utf-8", "replace").split())[:200])
    except Exception as ex:
        log(f"Game: recovery read failed: {type(ex).__name__}: {str(ex)[:200]}")
    try:  # Sleep for Sleep XP and Vitality; a failure never breaks the run
        for k, v in read_sleep(tok, today).items():
            fit.setdefault(k, {})["sleep"] = v
        log(f"Game: sleep ok, {sum('sleep' in v for v in fit.values())} nights")
    except urllib.error.HTTPError as ex:
        log(f"Game: sleep read failed: {ex.code} " + " ".join(ex.read().decode("utf-8", "replace").split())[:200])
    except Exception as ex:
        log(f"Game: sleep read failed: {type(ex).__name__}: {str(ex)[:200]}")
    log(f"Game: Fitbit {start}..{today}: {sum('steps' in v for v in fit.values())} step days, "
          f"{sum('weight' in v for v in fit.values())} weigh-ins, {sum(len(v.get('exercises', [])) for v in fit.values())} workouts")
    return fit


# ---------- Sleep XP (Nov 28; XP only, counts toward the level like hobby XP) ----------
SLEEP_START = "2026-11-28"   # first scored night = the one that ends (wake-up) on this date
SLEEP_MIN = 420              # 7 hours asleep
SLEEP_XP, BED_XP, SLEEP_WEEK_XP = 10, 5, 15
BED_BY = (23, 30)            # asleep by 11:30 PM on work nights (Sun-Thu nights = wake-up Mon-Fri)
SLEEP_WEEK_NIGHTS = 5        # 7+ hour nights needed in a Mon-Sun game week (by wake-up day)


def read_sleep(tok, today):
    """{wake-up date: {"min": minutes asleep, "asleep": "HH:MM", "on": date fell asleep}} for the last 10 nights, main sleep only."""
    flt = urllib.parse.quote(f'sleep.interval.civil_end_time >= "{(today - timedelta(days=10)).isoformat()}"')
    out, token = {}, ""
    for _ in range(5):
        res = health_api(tok, f"dataTypes/sleep/dataPoints?filter={flt}" + (f"&pageToken={token}" if token else ""))
        for p in res.get("dataPoints", []):
            z = p.get("sleep", {})
            iv, sm = z.get("interval", {}), z.get("summary", {})
            try:
                st = datetime.fromisoformat(iv["startTime"].replace("Z", "+00:00")).astimezone(ET)
                en = datetime.fromisoformat(iv["endTime"].replace("Z", "+00:00")).astimezone(ET)
                mins = int(float(sm.get("minutesAsleep", 0)))
                st += timedelta(minutes=int(float(sm.get("minutesToFallAsleep", 0) or 0)))
            except (KeyError, ValueError, TypeError):
                continue
            main = (z.get("metadata") or {}).get("mainSleep")
            k = en.date().isoformat()
            cur = out.get(k)
            if cur and (cur["main"] and not main or (bool(cur["main"]) == bool(main) and cur["min"] >= mins)):
                continue
            out[k] = {"min": mins, "asleep": st.strftime("%H:%M"), "on": st.date().isoformat(), "main": bool(main)}
        token = res.get("nextPageToken") or ""
        if not token:
            break
    return {k: {a: b for a, b in v.items() if a != "main"} for k, v in out.items()}


def bedtime_line(state, today):
    wake = today + timedelta(days=1)
    if wake.weekday() == 0:
        return "A new sleep week starts tonight: 5 nights of 7+ hours by Sunday is +15 XP."
    nights = state.get("sleep", {}).get("nights", {})
    mon = week_start(wake)
    got = sum(nights[d]["min"] >= SLEEP_MIN for d in [(mon + timedelta(days=i)).isoformat() for i in range(7)] if d in nights)
    return f"This week so far: {got} of {SLEEP_WEEK_NIGHTS} nights at 7+ hours" + (" (+15 XP earned ✓)." if got >= SLEEP_WEEK_NIGHTS else ".")


def _civil_date(o):
    """First {year, month, day} found in a data point (the API's civil date), as an ISO string."""
    if isinstance(o, dict):
        if all(isinstance(o.get(k), int) for k in ("year", "month", "day")):
            return date(o["year"], o["month"], o["day"]).isoformat()
        for k in sorted(o, key=lambda k: k != "date"):
            if k != "metadata":
                r = _civil_date(o[k])
                if r:
                    return r
    elif isinstance(o, list):
        for x in o:
            r = _civil_date(x)
            if r:
                return r
    return None


def _number(o, want):
    """First numeric value whose key matches `want` (field names in the daily vitals aren't documented, so match loosely)."""
    if isinstance(o, dict):
        for k, v in o.items():
            if k == "metadata":
                continue
            if want(k.lower()) and not isinstance(v, (dict, list, bool)):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass
            r = _number(v, want) if isinstance(v, (dict, list)) else None
            if r is not None:
                return r
    elif isinstance(o, list):
        for x in o:
            r = _number(x, want)
            if r is not None:
                return r
    return None


def read_recovery(tok, today):
    """{date: {"rhr": bpm, "hrv": ms}} for about the last 3 weeks (Google Health daily vitals; list only, no rollup)."""
    out = {}
    since = (today - timedelta(days=21)).isoformat()
    for kind, field, key, want in (("daily-resting-heart-rate", "daily_resting_heart_rate", "rhr", lambda k: "beatsperminute" in k or k in ("bpm", "restingheartrate", "value")),
                                   ("daily-heart-rate-variability", "daily_heart_rate_variability", "hrv", lambda k: "rmssd" in k or ("variability" in k and "millisecond" in k) or k in ("hrv", "hrvms"))):
        try:
            try:
                res = health_api(tok, f"dataTypes/{kind}/dataPoints?filter=" + urllib.parse.quote(f'{field}.date >= "{since}"'))
            except urllib.error.HTTPError as ex:
                if ex.code != 400:
                    raise
                res = health_api(tok, f"dataTypes/{kind}/dataPoints?pageSize=60")  # filter syntax not accepted: read the latest page instead
        except urllib.error.HTTPError as ex:  # one vital failing never hides the other
            log(f"Game: recovery {key} read failed: {ex.code} " + " ".join(ex.read().decode("utf-8", "replace").split())[:160])
            continue
        except Exception as ex:
            log(f"Game: recovery {key} read failed: {type(ex).__name__}: {str(ex)[:160]}")
            continue
        for p in res.get("dataPoints", []):
            d, v = _civil_date(p), _number(p, want)
            if d and v and d >= since and d <= today.isoformat():
                out.setdefault(d, {})[key] = round(v, 1)
        if res.get("dataPoints") and not any(key in v for v in out.values()):
            paths = lambda o, pre="": [q for k, v in o.items() for q in ([pre + k] if not isinstance(v, dict) else paths(v, pre + k + "."))] if isinstance(o, dict) else []
            log(f"Game: recovery {key}: {len(res['dataPoints'])} points but no value found; fields: " + ",".join(paths(res["dataPoints"][0]))[:300])
    return out


def recovery_board(state, fit, today):
    """Latest resting HR / HRV and the average of the 14 readings before it (display only)."""
    log = state.setdefault("recovery", {})
    for k, v in fit.items():
        if "rhr" in v or "hrv" in v:
            log[k] = {a: v[a] for a in ("rhr", "hrv") if a in v}
    for k in [k for k in log if k < (today - timedelta(days=30)).isoformat()]:
        log.pop(k)
    out = {}
    for key in ("rhr", "hrv"):
        days = sorted(k for k, v in log.items() if key in v and k <= today.isoformat())
        if not days:
            continue
        prev = [log[k][key] for k in days[-15:-1]]
        out.update({key: log[days[-1]][key], key + "D": days[-1], key + "Avg": round(sum(prev) / len(prev), 1) if len(prev) >= 3 else None})
    return out


def sleep_hits(wake, n):
    """(7+ hours?, asleep on time? or None when it isn't a work night) for the night ending on `wake`."""
    w = date.fromisoformat(wake)
    long_ok = n.get("min", 0) >= SLEEP_MIN
    if w.weekday() > 4:  # Fri and Sat nights aren't work nights
        return long_ok, None
    hh, mm = map(int, n.get("asleep", "99:99").split(":"))
    return long_ok, n.get("on") == (w - timedelta(days=1)).isoformat() and (hh, mm) <= BED_BY


def sleep_quests(state, fit, today):
    """Keep sleep XP matching the nights on record (re-scores a night if Fitbit changes it). Returns lines to post."""
    sl = state.setdefault("sleep", {})
    nights, weeks = sl.setdefault("nights", {}), sl.setdefault("weeks", {})
    notes = []
    for k, v in sorted(fit.items()):
        n = v.get("sleep")
        if not n or k < SLEEP_START or k > today.isoformat():
            continue
        long_ok, bed = sleep_hits(k, n)
        xp = SLEEP_XP * long_ok + BED_XP * bool(bed)
        old = nights.get(k)
        nights[k] = dict(n, xp=xp)
        state["xp"] += xp - (old["xp"] if old else 0)
        if not old and xp:
            notes.append(f"😴 +{xp} XP sleep: {n['min'] // 60}h{n['min'] % 60:02d} asleep"
                         + (f", asleep {n['asleep']}" if bed else ""))
    # Nights are kept for good: the weekly bonus below and the sleep achievements count them again on every run.
    hist = sl.setdefault("hist", {})  # every night Fitbit has (display only, also before SLEEP_START), for the caffeine chart
    for k, v in fit.items():
        if v.get("sleep") and k <= today.isoformat():
            hist[k] = [v["sleep"]["min"], v["sleep"]["asleep"]]
    for k in [k for k in hist if k < (today - timedelta(days=30)).isoformat()]:
        hist.pop(k)
    for mon in sorted({week_start(date.fromisoformat(k)).isoformat() for k in nights}):
        wk = [(date.fromisoformat(mon) + timedelta(days=i)).isoformat() for i in range(7)]
        got = sum(nights[d]["min"] >= SLEEP_MIN for d in wk if d in nights)
        xp = SLEEP_WEEK_XP if got >= SLEEP_WEEK_NIGHTS else 0
        if xp != weeks.get(mon, 0):
            state["xp"] += xp - weeks.get(mon, 0)
            weeks[mon] = xp
            if xp:
                notes.append(f"😴 +{xp} XP: 7+ hours on {got} nights this week")
    return notes


def sleep_board(state, today):
    """Last night's sleep and the counts for the Day page."""
    nights = state.get("sleep", {}).get("nights", {})
    t = today.isoformat()
    last = nights.get(t)
    mon = week_start(today)
    wk = [(mon + timedelta(days=i)).isoformat() for i in range(7)]
    out = {"n7": sum(nights[d]["min"] >= SLEEP_MIN for d in [(today - timedelta(days=i)).isoformat() for i in range(7)] if d in nights),
           "week": sum(nights[d]["min"] >= SLEEP_MIN for d in wk if d in nights), "weekNeed": SLEEP_WEEK_NIGHTS,
           "weekBonus": bool(state.get("sleep", {}).get("weeks", {}).get(mon.isoformat())), "goalMin": SLEEP_MIN,
           "bedBy": "%02d:%02d" % BED_BY}
    hist = state.get("sleep", {}).get("hist", {})
    out["hist"] = [[d] + hist[d] for d in sorted(hist)[-14:]]
    if last:
        long_ok, bed = sleep_hits(t, last)
        out.update({"d": t, "min": last["min"], "asleep": last["asleep"], "long": long_ok, "bed": bed, "xp": last.get("xp", 0)})
    return out


def fit_lift(f):
    return any(any(t in typ for t in LIFT_TYPES) and m >= 15 for typ, m in (f or {}).get("exercises", []))


def fit_walk(f):
    return any(any(t in typ for t in WALK_TYPES) and m >= 30 for typ, m in (f or {}).get("exercises", []))


# ---------- posts ----------
def day_post(day, s, xp, h, lines):
    def mark(k, label, val, unit=""):
        if h.get(k) is None or (not h[k] and k in EXERCISE_KEYS and on_break(day)):
            return None
        return f"{'✅' if h[k] else '❌'} {label} {val}{unit}"
    parts = [mark("cal", "calories", f"{s.get('cal')}/{s.get('budget')}"),
             mark("protein", "protein", s.get("protein"), " g"), mark("fat", "fat", s.get("fat"), " g"),
             mark("carbs", "carbs", s.get("carbs"), " g"), mark("fiber", "fiber", s.get("fiber"), " g"),
             mark("sat_fat", "sat fat", s.get("sat_fat"), " g"),
             mark("steps", "steps", f"{s.get('steps'):,}" if s.get("steps") is not None else None),
             ("✅ workout " + WORKOUTS.get(s["workout"], (s["workout"],))[0]) if s.get("workout") else None,
             mark("pedal", "pedal/row", s.get("pedal_min"), " min")]
    return {"title": f"📊 {day:%a %b} {day.day}: +{xp} XP",
            "description": "\n".join(p for p in parts if p) + "\n\n" + " · ".join(lines),
            "color": 0x43A047 if xp >= 120 else (0xFBC02D if xp >= 70 else 0xE53935)}


def guide_payload():
    days = {"A": "Monday", "B": "Wednesday", "C": "Friday"}
    embeds = []
    if datetime.now(ET).date().isoformat() < FULL_SETS_FROM:
        embeds.append({"title": "First month: 2 sets of 12, lighter", "color": 0xF57C00, "description":
                       "Until Mon Dec 28 do **2 sets of 12** of every move with about 25% less weight, finishing each set with 2–3 reps left "
                       "(carries 2×40 / 2×30 steps, planks 2×30 s, push-ups 2×12 on your knees or the bench if needed). The full sets below start Dec 28."})
    for key, (title, moves) in WORKOUTS.items():
        lines = []
        for m in moves:
            name, sets = split_move(m)
            lines.append(f"**{name}** {sets} · [▶ video]({video(m)})")
        embeds.append({"title": f"{days[key]} · {title}", "description": "\n".join(lines), "color": 0xF57C00})
    embeds.append({"title": "Every day · steps, pedal + how-to", "color": 0x43A047, "description": "\n".join([
        f"**Pedal exerciser** only on days you're under {STEP_TARGET:,} steps at 5 PM; the 5 PM reminder says how long",
        "**Warm up** 5 min easy pedal + 1 light set of the first lift",
        "**Rest** 60–90 s between sets",
        "**Weight** pick one where the last 2 reps feel hard but your form stays clean; go up a little when every set feels easy",
        "**Each of you** uses your own weights; do the sets together, taking turns",
        "Videos are YouTube searches for a form tutorial, so pick one from a trusted trainer. Stop if anything hurts; this isn't medical advice.",
    ])})
    return {"username": "Workout Guides", "embeds": embeds, "allowed_mentions": {"parse": []}}


def split_markdown(text, limit=3900):
    chunks, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > limit:
            chunks.append(cur); cur = ""
        cur += para + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks



# ---- real-money missions (1 credit = $1; Tim moves real money himself) ----
GAME_START = "2026-11-23"   # XP counts from here
MONEY_START = "2026-11-23"  # dollars count from here (Tim, Nov 22: real money from the first day)
PENALTY_START = "2026-11-30"  # misses cost $0 before this (grace week Nov 23-29; wins still pay)
# Pauses: (first day, last day), both included. The game skips these days for good (settle() re-scores every past day on
# each run, so an old pause has to stay in this list). A paused day has no missions, money, penalties, daily XP, surprise
# quests or reminders, and doesn't break a streak. In a week with paused days: no perfect-week or weight money, a balance
# under $0 doesn't bust, and each paused day covers one missing lift (it was a day the lift could still have been done).
PAUSES = [("2026-12-24", "2027-01-03")]
# Exercise breaks: (first day, last day), both included. Food missions and everything else score as usual, but on these days
# a missed exercise mission (steps, Saturday walk) is left out instead of charged, there are no exercise reminders or
# exercise quests, and a miss doesn't break an exercise streak. Each day covers one missing lift and none of it costs the
# perfect-week bonus. Exercise that does get done still pays. Like PAUSES, an old break has to stay in this list.
EXERCISE_BREAKS = [("2026-12-28", "2027-01-10")]
EXERCISE_KEYS = ("steps", "lift", "pedal")   # state["days"] hits
EXERCISE_FACTS = ("steps", "lift", "pedal", "active_min")   # ach_facts fields
EXERCISE_WORDS = re.compile(   # a surprise quest that asks for exercise, by its title and note
    r"\b(exercis|work[- ]?out|lift|step|walk|stroll|hik(e|ing)|jog|run(s|ning)?\b|sprint|march|stair|pedal|bik(e|ing)|cycl|row(s|ing|er)?\b|treadmill"
    r"|push[- ]?up|sit[- ]?up|pull[- ]?up|crunch|squat|lunge|plank|burpee|jump|glute|bridge|dead ?bug|core\b|curl|press(es)?\b|carr(y|ies)"
    r"|dumbbell|barbell|weights|bench|reps?\b|sets? of|cardio|stretch|yoga|mobility|foam roll|danc(e|ing)|swim|sport|gym|fitbit|active"
    r"|shovel|rake|mow|haul|vacuum|basement|laps?\b|outside|outdoors)", re.I)
# First scored day after a pause (Tim, Dec 27): wins pay as usual and misses cost $0, surprise quests included. Only
# pauses that start on or after FREE_DAY_FROM count, so no day settled before this rule changes.
FREE_DAY_FROM = "2026-12-24"
# Comeback bonus (Tim, Dec 27): the first day with a positive total after COMEBACK_AFTER or more scored days in a row with
# a negative one pays COMEBACK_PAY, at most once in a Mon-Sun week. Paused days are skipped (they neither count nor break
# the run). No day before COMEBACK_START gets it, so days settled before the rule never change.
COMEBACK_START = "2027-01-04"
COMEBACK_PAY = 2
COMEBACK_AFTER = 2
# Fitbit (Tim, Dec 27: "stop the balance swinging"): every good read's steps, weight, active minutes and workouts are kept
# per day in state["fitLog"], and scoring uses the kept numbers under this run's. A failed read used to score every day
# with no steps and no Fitbit lifts (and could close a week that way for good). While reads have been failing for less
# than FIT_FAIL_WAIT, days and weeks aren't scored at all; after that they score on the kept numbers.
FIT_KEEP = ("steps", "weight", "active_min", "exercises")
FIT_DAYS = 89                # how far back one Fitbit read goes
FIT_FAIL_WAIT = timedelta(hours=48)
DAY_PAGE_URL = "https://claude.ai/artifact/Sc8KaeyS6coqmWZpaw5fS6"  # Tim's Day page (same link as hub_bot's #today)
DAILY = [  # key, label, pay, miss
    ("log", "log food", 1, 1),
    ("cal", "calories ≤ budget", 1, 1),
    ("protein", "protein 140 g+", 1, 1),
    ("sat_fat", "sat fat < 15 g", 1, 1),
    ("steps", "10k steps", 1, 1),
]
LIFT_PAY = (3, 3)
COOK_EXTRA_PAY = (1, 1)      # Wednesday: cook extra so Daisy has Thursday lunch
SAT_ACTIVITY_PAY = 3         # Saturday long walk / activity (or 12k+ steps); no penalty
SAT_STEPS = 12000
MEAL_PREP_PAY = (3, 3)       # Sunday: Mon/Tue lunches (Daisy + Tim)
WEIGHT_PAY = (4, 2)          # weekly average weight down / up vs last week
PERFECT_WEEK = 5
LEVEL_REWARD = {"HG": 10, "RG": 15, "MG": 25, "PG": 40, "PG Unleashed": 75}
BUST_MULT = 2                # negative at week close -> move 2x the debt to savings by Wednesday
BUST_CAP = 100               # most a single bust can cost
FORFEIT_AFTER = 3            # this many busted weeks in a row cancels the next level-up reward

# reminders: (weekdays, "HH:MM" ET, text, text on an exercise break or None for no reminder then).
# Tim works from home 9-5 M-F, lunch hour at noon.
REMINDERS = [
    ((0, 1, 2, 3, 4), "12:00", "🍽️ Lunch hour: log breakfast + lunch in Lose It, aim for 40 g protein, take a 10-min walk.",
     "🍽️ Lunch hour: log breakfast + lunch in Lose It, aim for 40 g protein."),
    ((0,), "17:00", "🏋️ Work's done. **Lift A: Full body** when Daisy's home (~5:30). +$3 (3 lifts a week, any day)", None),
    ((1,), "17:00", "🚶 Work's done. Daisy's home ~7:30: take a walk for steps.", None),
    ((2,), "17:00", "🏋️ Work's done. **Lift B: Full body** tonight (+$3; 3 lifts a week, any day), and **cook extra** so Daisy has Thursday lunch (+$1 / −$1).",
     "🍽️ Work's done. **Cook extra** tonight so Daisy has Thursday lunch (+$1 / −$1)."),
    ((3,), "17:00", "🚶 Work's done. Daisy's home ~6:30: take a walk for steps.", None),
    ((4,), "17:00", "🏋️ Work's done. **Lift C: Full body** (Daisy's home from ~4). +$3 (3 lifts a week, any day)", None),
    ((5,), "09:00", "🌳 Fun day: long walk or an activity with Daisy (+$3), then lunch or dinner out. Log it in Lose It.",
     "🌳 Fun day with Daisy: lunch or dinner out. Log it in Lose It."),
    ((6,), "10:00", "🥡 Meal prep day: Mon/Tue lunches for you and Daisy. +$3 / −$3",
     "🥡 Meal prep day: Mon/Tue lunches for you and Daisy. +$3 / −$3"),
    ((5, 6), "17:00", "", None),  # weekend: just the 5 PM step check
    ((0, 1, 2, 3, 4, 5, 6), "21:00", "📝 Log the rest of today in Lose It before bed (logging is +$1, and no log costs every food mission).",
     "📝 Log the rest of today in Lose It before bed (logging is +$1, and no log costs every food mission)."),
    ((6, 0, 1, 2, 3), "22:45", "😴 45 minutes to lights out: asleep by 11:30 PM is +5 XP, and 7+ hours is +10.",
     "😴 45 minutes to lights out: asleep by 11:30 PM is +5 XP, and 7+ hours is +10."),  # Work nights (Sun-Thu)
]


def pedal_line(steps):
    if steps is None:
        return (f"🚲 Couldn't read your Fitbit steps. If you're under {STEP_TARGET:,}, pedal (about {PEDAL_STEPS_PER_MIN} steps a minute) "
                f"or row (about {ROW_STEPS_PER_MIN} a minute) to catch up.")
    m = pedal_minutes(steps)
    if not m:
        return f"✅ {steps:,} steps: {STEP_TARGET // 1000}k done, no pedal or row needed today."
    short = STEP_TARGET - steps
    if short < WALK_ONLY_UNDER:
        return f"🚶 {steps:,} steps: only {short:,} to go. A quick lap around the house does it, no pedal needed."
    return (f"🚲 {steps:,} steps so far ({short:,} short of {STEP_TARGET // 1000}k): "
            f"pedal about **{m} min** or row about **{row_minutes(steps)} min** tonight, or walk it off.")


def tonight_line(today, s, f, state, stats, fit, steps_known=True):
    """The 9 PM reminder: what can still be won today and the dollars riding on it.
    s = today's STATS so far (None = nothing logged), f = today's Fitbit data and Day-page taps."""
    f = f or {}
    fl = f.get("flags", {})
    mult = BUST_MULT if busted_now(state) else 1
    free, rest, wd = free_day(today), on_break(today), today.weekday()
    names, win, lose = [], 0, 0

    def add(label, pay, miss):
        nonlocal win, lose
        names.append(label); win += pay; lose += 0 if free else miss * mult
    if s is None:
        add("food log (no log also misses calories, protein and fat)", 4, 4)
    else:
        h = hits(s)   # calories and fat are "stay under" goals: on track or already lost, nothing to finish tonight
        if h.get("protein") is not True:
            add(f"protein {s['protein']:g}/{GOALS['protein']} g" if isinstance(s.get("protein"), (int, float)) else "protein", 1, 1)
        for key, label in (("cal", "calories"), ("fat", "fat")):   # not in the log yet (e.g. only a weight): settles as a miss
            if h.get(key) is None:
                add(f"{label} (not logged yet)" if s.get(key) is None else "calories (no budget in the log)", 1, 1)
    if not rest:
        steps = f.get("steps") if steps_known else None
        if steps is None:
            add("steps (couldn't read your Fitbit)", 1, 1)
        elif steps < GOALS["steps"]:
            add(f"steps {steps:,}/{GOALS['steps']:,}", 1, 1)
    done = lambda key: bool((s or {}).get(key) or fl.get(key))
    if wd == 2 and not done("cook_extra"):
        add("cook extra for Daisy's Thursday lunch", *COOK_EXTRA_PAY)
    if wd == 5 and not rest and not (done("activity") or (steps_known and (f.get("steps") or 0) >= SAT_STEPS) or fit_walk(f)):
        add("Saturday walk or activity", SAT_ACTIVITY_PAY, 0)
    if wd == 6:
        if not done("meal_prep"):
            add("meal prep", *MEAL_PREP_PAY)
        monday = week_start(today)
        lifted = week_lift_days(monday, stats, fit)
        if today.isoformat() not in lifted and LIFTS_PER_WEEK - len(lifted) - week_no_lift_days(monday) > 0:
            add(f"lift ({len(lifted)}/{LIFTS_PER_WEEK} this week, last day)", *LIFT_PAY)
    if not names:
        text = "✅ Nothing left to finish today. Log anything else you eat in Lose It before bed."
    else:
        text = (f"📝 Still open tonight: {' · '.join(names)}. Worth **+${win:g}** done"
                + (f", **−${lose:g}** if missed" if lose else (", and misses are free today (first day back)" if free else ""))
                + ". Log the rest of today in Lose It before bed.")
    return text + f"\n[Open Tim's Day](<{DAY_PAGE_URL}>)"


def is_busted_on(state, d):
    for b in state.get("busts", []):
        if any(a <= d < z for a, z in b.get("cleared", [])):   # it counted as paid then (that SAVED was undone later)
            continue
        if b["from"] <= d and (not b.get("paid") or d < b["paid"]):
            return True
    return False


def paused(d):
    """The pause covering that day as (first, last) iso dates, or None. d = a date or an iso string."""
    k = d if isinstance(d, str) else d.isoformat()
    return next((p for p in PAUSES if p[0] <= k <= p[1]), None)


def resumes(p):
    """First day the game is back on after that pause."""
    return date.fromisoformat(p[1]) + timedelta(days=1)


def free_day(d):
    """Is that day the first one back after a pause? Misses cost $0 on it. d = a date or an iso string."""
    day = d if isinstance(d, date) else date.fromisoformat(str(d)[:10])
    return any(p[0] >= FREE_DAY_FROM and resumes(p) == day for p in PAUSES)


def fit_window(since, today):
    """First day one Fitbit read covers."""
    return max(since, today + timedelta(days=1) - timedelta(days=FIT_DAYS))


def merge_fit(state, fresh, start=None):
    """Keep this read's numbers in state["fitLog"] and return every kept day with this read's data on top.
    fresh = read_fitbit()'s answer, or None when the read failed (then only the kept numbers come back).
    start = first day the read covered: from there on, a workout Fitbit no longer lists is dropped."""
    kept = state.setdefault("fitLog", {})
    if fresh:
        for k, v in fresh.items():
            keep = {x: v[x] for x in FIT_KEEP if x in v}
            if keep:
                kept.setdefault(k, {}).update(keep)
        if start:
            for k, v in kept.items():
                if k >= start.isoformat() and "exercises" in v and "exercises" not in fresh.get(k, {}):
                    del v["exercises"]
        for k in [k for k, v in kept.items() if not v]:
            del kept[k]
    out = {k: json.loads(json.dumps(v)) for k, v in kept.items()}
    for k, v in (fresh or {}).items():
        out.setdefault(k, {}).update(v)
    return out


def week_paused_days(monday):
    return sum(bool(paused(monday + timedelta(days=i))) for i in range(7))


def on_break(d):
    """The exercise break covering that day as (first, last) iso dates, or None. d = a date or an iso string."""
    k = d if isinstance(d, str) else d.isoformat()
    return next((b for b in EXERCISE_BREAKS if b[0] <= k <= b[1]), None)


def week_no_lift_days(monday):
    """Days that week that each cover one missing lift: paused ones and exercise-break ones."""
    return sum(bool(paused(d) or on_break(d)) for d in (monday + timedelta(days=i) for i in range(7)))


def is_exercise(q):
    """Does this surprise quest ask for exercise? Errs on the side of yes."""
    return bool(EXERCISE_WORDS.search(f"{q.get('title', '')} {q.get('note', '')}"))


def on_break_quest(q):
    """An exercise quest given or due on an exercise break: never rolled, never failed."""
    return bool(on_break(q["date"]) or on_break(str(q.get("due", ""))[:10])) and is_exercise(q)


def daily_for(day):
    """DAILY for that day: from FAT_SWAP the sat fat mission is total fat < 51 g."""
    if day.isoformat() < FAT_SWAP:
        return DAILY
    return [("fat", "fat < 51 g", 1, 1) if k == "sat_fat" else (k, l, p, m) for k, l, p, m in DAILY]


def lift_done(s, f):
    """A lift that day: STATS/DONE "workout", or a Fitbit weights session of 15+ min."""
    return bool((s or {}).get("workout") or (f or {}).get("flags", {}).get("workout")) or fit_lift(f)


def week_lift_days(monday, stats, fit, upto=None):
    """Days (iso) in that Mon-Sun week with a lift, in order; upto = last day to look at."""
    out = []
    for i in range(7):
        d = monday + timedelta(days=i)
        if upto and d > upto:
            break
        k = d.isoformat()
        if lift_done(stats.get(k), (fit or {}).get(k)):
            out.append(k)
    return out


def lift_rank(d, stats, fit):
    """1-based rank of d's lift within its week (None if no lift that day)."""
    days = week_lift_days(week_start(d), stats, fit, upto=d)
    return len(days) if days and days[-1] == d.isoformat() else None


def planned_workout(day, stats, fit=None):
    """The workout letter for day, the same way the Day page picks it: the weekday's letter on
    Mon/Wed/Fri, otherwise the next one in the A->B->C rotation after the last lift logged
    earlier that week, otherwise the letter of the next Mon/Wed/Fri."""
    if day.weekday() in LIFT_DAYS:
        return LIFT_DAYS[day.weekday()]
    monday, last = week_start(day), None
    for i in range((day - monday).days):
        k = (monday + timedelta(days=i)).isoformat()
        w = str((stats.get(k) or {}).get("workout") or ((fit or {}).get(k) or {}).get("flags", {}).get("workout") or "").upper()
        if w in WORKOUTS:
            last = w
    if last:
        return {"A": "B", "B": "C", "C": "A"}[last]
    return next(LIFT_DAYS[(day.weekday() + i) % 7] for i in range(1, 8) if (day.weekday() + i) % 7 in LIFT_DAYS)


def day_missions(day, s, doubled=False, f=None, rank=None):
    """[(label, ok, amount)] for one finished day. s=None means nothing logged (every food mission missed).
    f = that day's Fitbit data (steps and workouts are checked against it when present)."""
    h = hits(s) if s else {}
    mult = BUST_MULT if doubled else 1
    out = []
    steps = f["steps"] if f and "steps" in f else (s or {}).get("steps")
    fl = (f or {}).get("flags", {})
    rest = on_break(day)   # a missed exercise mission is left out
    free = free_day(day)   # first day back after a pause: misses cost $0

    def m(label, ok, pay, miss):
        out.append((label, ok, pay if ok else (-miss * mult if day.isoformat() >= PENALTY_START and not free else 0)))
    for key, label, pay, miss in daily_for(day):
        if key == "steps":
            if rest and (steps or 0) < GOALS["steps"]:
                continue
            m(label + (" ⌚" if f and "steps" in f else ""), (steps or 0) >= GOALS["steps"], pay, miss)
        else:
            m(label, s is not None if key == "log" else h.get(key) is True, pay, miss)
    wd = day.weekday()
    if day.isoformat() >= LIFT_ANYDAY:  # Any day; +$3 for each of the week's first 3 lifts (shortfall settles at week close)
        if lift_done(s, f) and (rank is None or rank <= LIFTS_PER_WEEK):
            wk_key = str((s or {}).get("workout") or fl.get("workout") or "")
            name = WORKOUTS[wk_key][0] if wk_key in WORKOUTS else (wk_key or "workout")
            out.append((f"lift{' %d/%d' % (rank, LIFTS_PER_WEEK) if rank else ''} ({name})" + (" ⌚" if fit_lift(f) else ""), True, LIFT_PAY[0]))
    elif wd in LIFT_DAYS:
        ok = bool((s or {}).get("workout") or fl.get("workout")) or fit_lift(f)
        m(f"lift {LIFT_DAYS[wd]} ({WORKOUTS[LIFT_DAYS[wd]][0].split(' (')[0]})" + (" ⌚" if fit_lift(f) else ""), ok, *LIFT_PAY)
    if wd == 2:
        m("cook extra for Thursday", bool((s or {}).get("cook_extra") or fl.get("cook_extra")), *COOK_EXTRA_PAY)
    if wd == 5:
        ok = bool((s or {}).get("activity") or fl.get("activity")) or (steps or 0) >= SAT_STEPS or fit_walk(f)
        if ok or not rest:
            out.append(("Saturday walk/activity" + (" ⌚" if fit_walk(f) else ""), ok, SAT_ACTIVITY_PAY if ok else 0))
    if wd == 6:
        m("meal prep", bool((s or {}).get("meal_prep") or fl.get("meal_prep")), *MEAL_PREP_PAY)
    return out


def balance(state):
    return round(sum(e["amount"] for e in state.get("ledger", {}).values()), 2)


def owed(state):
    return round(sum(b["owed"] - b.get("saved", 0) for b in state.get("busts", []) if not b.get("paid")), 2)


def busted_now(state):
    return any(not b.get("paid") for b in state.get("busts", []))


def usd(x):
    return f"${x:g}" if x >= 0 else f"−${-x:g}"


def fmt(x):
    return ("+" if x > 0 else ("−" if x < 0 else "")) + f"${abs(x):g}"


def week_open(sun, now):
    """Is the week ending on `sun` still open? It closes Monday at WEEK_CLOSE_HOUR, so a Sunday lift that syncs
    Monday morning still counts."""
    return now.replace(tzinfo=None) < datetime(sun.year, sun.month, sun.day, WEEK_CLOSE_HOUR) + timedelta(days=1)


def settle(state, stats, today, fit=None, fit_gap=None, now=None):
    fit = fit or {}
    """Recompute every finished day's dollars (idempotent), close finished weeks, pay level-ups.
    fit_gap = the first day (iso) of a Fitbit outage that's still going on. A closed week is never scored again, so a
    week that ran into the outage waits for a good read, for at most a week.
    now = the time (ET), which keeps last week open until Monday noon (see week_open).
    Returns a list of (kind, payload) messages for anything new or changed."""
    led = state.setdefault("ledger", {})
    msgs = []
    start = date.fromisoformat(MONEY_START)
    state.pop("practice", None)  # The test week's practice dollars are gone (the test week ended Nov 22)
    # real days
    d = start
    neg_run, came_back = 0, set()   # scored days in a row with a negative total; weeks that already paid a comeback bonus
    while d <= today - timedelta(days=1):
        k = d.isoformat()
        if not paused(d) and (k in stats or d <= today - timedelta(days=2)):
            items = day_missions(d, stats.get(k), is_busted_on(state, k), fit.get(k), lift_rank(d, stats, fit))
            amt = sum(a for _, _, a in items)
            if k >= COMEBACK_START and amt > 0 and neg_run >= COMEBACK_AFTER and week_start(d) not in came_back:
                came_back.add(week_start(d))
                items.append((f"comeback bonus (first good day after {neg_run} rough ones)", True, COMEBACK_PAY))
                amt += COMEBACK_PAY
            neg_run = neg_run + 1 if amt < 0 else 0
            old = led.get("day:" + k)
            if not old or old["amount"] != amt:
                led["day:" + k] = {"amount": amt, "date": k, "note": "missions"}
                msgs.append(("day", (d, items, amt, old["amount"] if old else None)))
        d += timedelta(days=1)
    # week close: Monday payday, from noon, once Sunday is logged (Tuesday at the latest)
    w = start
    while w + timedelta(days=6) <= today - timedelta(days=1):
        sun = w + timedelta(days=6)
        wk = w.isoformat()
        if now and "week:" + wk not in led and week_open(sun, now):
            break
        if fit_gap and "week:" + wk not in led and sun.isoformat() >= fit_gap and today < sun + timedelta(days=8):
            break
        if "week:" + wk not in led and (sun.isoformat() in stats or sun <= today - timedelta(days=2)):
            lines, amt = [], 0
            days = [(w + timedelta(days=i)).isoformat() for i in range(7)]
            # Week penalties double if Tim was busted on that week's Sunday, not "at settle time" (a bust paid on Monday
            # morning still doubles the week it covered; a bust made by this close starts after it).
            mult = BUST_MULT if is_busted_on(state, sun.isoformat()) else 1
            off, no_lift = week_paused_days(w), week_no_lift_days(w)
            perfect = not off and all(k in stats and all(ok for _, ok, _ in day_missions(date.fromisoformat(k), stats[k], False, fit.get(k)))
                          for k in days)
            if wk >= LIFT_ANYDAY:  # Lifts settle weekly (3 a week, any day)
                n_l = len(week_lift_days(w, stats, fit))
                if n_l < LIFTS_PER_WEEK:
                    short = max(0, LIFTS_PER_WEEK - n_l - no_lift)  # a paused day was a chance to lift
                    perfect = perfect and not short
                    pen = short * LIFT_PAY[1] * mult
                    amt -= pen
                    lines.append(f"🏋️ Lifts: {n_l} of {LIFTS_PER_WEEK} this week " + (fmt(-pen) if pen else "(no charge, game paused)" if off else "(no charge, exercise break)"))
                else:
                    lines.append(f"🏋️ Lifts: {n_l} of {LIFTS_PER_WEEK} this week ✅ (paid as you went)")
            if perfect:
                amt += PERFECT_WEEK; lines.append(f"🏆 Perfect week {fmt(PERFECT_WEEK)}")
            wt = lambda ds: [fit[k]["weight"] if "weight" in fit.get(k, {}) else stats[k]["weight"] for k in ds if not paused(k)
                            if "weight" in fit.get(k, {}) or (k in stats and isinstance(stats[k].get("weight"), (int, float)))]
            cur, prev = wt(days), wt([(w - timedelta(days=7 - i)).isoformat() for i in range(7)])
            if cur and prev and not off:
                a, b = sum(cur) / len(cur), sum(prev) / len(prev)
                if a < b:
                    amt += WEIGHT_PAY[0]; lines.append(f"⚖️ Weekly average down {b - a:.1f} lb {fmt(WEIGHT_PAY[0])}")
                elif a > b:
                    pen = (WEIGHT_PAY[1] if sun.isoformat() >= PENALTY_START else 0) * mult
                    amt -= pen; lines.append(f"⚖️ Weekly average up {a - b:.1f} lb {fmt(-pen)}")
            led["week:" + wk] = {"amount": amt, "date": sun.isoformat(), "note": "weekly bonuses"}
            week_total = sum(e["amount"] for k2, e in led.items() if k2.startswith("day:") and e["date"] in days) + amt
            # A week that closes late isn't busted by what came after its Sunday.
            bal = max(balance(state), round(sum(e["amount"] for e in led.values() if e["date"] <= sun.isoformat()), 2))
            if bal < 0 and not off:
                debt = -bal
                led["bust:" + wk] = {"amount": debt, "date": sun.isoformat(), "note": "busted: balance reset to $0"}
                state.setdefault("busts", []).append({"week": wk, "owed": min(BUST_MULT * debt, BUST_CAP), "saved": 0,
                                                      "from": today.isoformat(),
                                                      "due": (w + timedelta(days=9)).isoformat()})
                state["bustStreak"] = state.get("bustStreak", 0) + 1
                lines.append(f"🚨 **BUSTED** at {fmt(-debt)}. Move **${min(BUST_MULT * debt, BUST_CAP):g}** to savings by "
                             f"Wed {(w + timedelta(days=9)):%b} {(w + timedelta(days=9)).day}. Balance {'reset to $0' if not balance(state) else 'now ' + usd(balance(state))}; "
                             f"until it's paid: no Magic spending and penalties are doubled.")
            elif not off:
                state["bustStreak"] = 0
            if off < 7:
                msgs.append(("week", (w, week_total, lines)))
        w += timedelta(days=7)
    # level-up rewards (only once money is live)
    if today >= start:
        names = [n for _, n in LEVELS]
        cur = level_of(state["xp"])[0][1]
        for lv in names[1: names.index(cur) + 1]:
            if "level:" + lv in led:
                continue
            if state.get("bustStreak", 0) >= FORFEIT_AFTER:
                led["level:" + lv] = {"amount": 0, "date": today.isoformat(), "note": f"{lv} reward forfeited"}
                msgs.append(("note", f"🎉 Level up: **{lv}**, but the ${LEVEL_REWARD[lv]} reward is forfeited "
                                     f"({FORFEIT_AFTER} busted weeks in a row)."))
                state["bustStreak"] = 0
            else:
                led["level:" + lv] = {"amount": LEVEL_REWARD[lv], "date": today.isoformat(), "note": f"reached {lv}"}
                msgs.append(("note", f"🎉 **Level up: {lv}!** {fmt(LEVEL_REWARD[lv])}"))
    return msgs


def undo_saved(state, key, today):
    """Take back what a savings entry paid off. Days that counted as bust-free meanwhile stay that way."""
    took = state["savedLog"].pop(key)["took"]
    for b in state.get("busts", []):
        if took.get(b["week"]):
            b["saved"] = round(b.get("saved", 0) - took[b["week"]], 2)
            if b.get("paid") and b["saved"] < b["owed"]:
                b.setdefault("cleared", []).append([b.pop("paid"), today.isoformat()])


def apply_moves(state, moves, today):
    led = state.setdefault("ledger", {})
    saved = state.setdefault("savedLog", {})   # {key: {"amount", "date", "took": {bust week: dollars}}}
    state.setdefault("movesSeen", [])
    msgs = []
    for mv in sorted(moves, key=lambda m: m["date"]):
        key = ("spend:" if mv["kind"] == "spend" else "saved:") + mv["id"]
        if key in state.setdefault("movesSeen", []):
            old = led.get(key) if mv["kind"] == "spend" else saved.get(key)
            if not old or abs(old["amount"]) == abs(mv["amount"]):
                continue
            msgs.append(f"✏️ The entry from {mv['date']} changed from ${abs(old['amount']):g} to ${mv['amount']:g}")
            if mv["kind"] == "spend":
                led.pop(key)
            else:
                undo_saved(state, key, today)
        else:
            state["movesSeen"].append(key)
        if mv["kind"] == "spend":
            warn = ""
            if busted_now(state):
                warn = " ⚠️ spent while BUSTED"
            elif mv["amount"] > balance(state):
                warn = f" ⚠️ that's more than the {fmt(balance(state))} balance"
            led[key] = {"amount": -mv["amount"], "date": mv["date"], "note": mv["note"] or "Magic"}
            msgs.append(f"🛒 Spent ${mv['amount']:g}" + (f" on {mv['note']}" if mv["note"] else "") + warn)
        else:
            left = mv["amount"]
            saved[key] = {"amount": mv["amount"], "date": mv["date"], "took": {}}
            for b in state.get("busts", []):
                if b.get("paid") or left <= 0:
                    continue
                take = min(left, b["owed"] - b.get("saved", 0))
                b["saved"] = round(b.get("saved", 0) + take, 2)
                left -= take
                saved[key]["took"][b["week"]] = take
                if b["saved"] >= b["owed"]:
                    b["paid"] = mv["date"]
            msgs.append(f"🏦 Moved ${mv['amount']:g} to savings" +
                        (" · **bust cleared, you're free** ✅" if not busted_now(state) else f" · still owe ${owed(state):g}"))
    live = {("spend:" if m["kind"] == "spend" else "saved:") + m["id"] for m in moves}
    for k in [k for k in saved if k not in live]:  # savings entry removed on the Day page
        msgs.append(f"Removed a ${saved[k]['amount']:g} move to savings from {saved[k]['date']} (undone on the Day page)")
        undo_saved(state, k, today)
        if k in state["movesSeen"]:
            state["movesSeen"].remove(k)
    for k in [k for k in led if k.startswith("spend:") and k not in live]:  # spend removed on the Day page
        msgs.append(f"Removed a ${-led[k]['amount']:g} spend from {led[k]['date']} (undone on the Day page)")
        led.pop(k)
        if k in state["movesSeen"]:
            state["movesSeen"].remove(k)
    return msgs   # movesSeen is never trimmed: a forgotten move would count again


def board(state, today):
    xp = state["xp"]
    (lo, name), nxt = level_of(xp)
    frac = 1.0 if not nxt else (xp - lo) / (nxt[0] - lo)
    bal = balance(state)
    monday = week_start(today)
    wk_days = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    wk = sum(e["amount"] for k, e in state["ledger"].items() if k.startswith("day:") and e["date"] in wk_days)
    top = f"💵 Balance **{usd(bal)}** · this week {fmt(wk)}"
    if busted_now(state):
        b = next(b for b in state["busts"] if not b.get("paid"))
        top = (f"🚨 **BUSTED** 🚨 Move **${owed(state):g}** to savings by {date.fromisoformat(b['due']):%a %b} "
               f"{date.fromisoformat(b['due']).day}\nNo Magic spending · penalties doubled\n" + top)
    mult = (BUST_MULT if busted_now(state) else 1) if today.isoformat() >= PENALTY_START else 0
    todays = []
    pause, rest = paused(today), on_break(today)
    for key, label, pay, miss in [] if pause else daily_for(today):
        if rest and key == "steps":
            continue
        todays.append(f"⬜ {label} `+${pay}/−${miss * mult}`")
    wd = today.weekday()
    # Lifts any day, 3 a week
    n_l = sum(1 for d, r in state["days"].items() if week_start(date.fromisoformat(d)) == monday and d < today.isoformat() and r["hits"].get("lift"))
    if pause:
        todays.append(f"⏸️ **Game paused.** Back on {resumes(pause):%a %b} {resumes(pause).day}. No missions, money or penalties until then.")
        wd = None
    elif rest:
        end = date.fromisoformat(rest[1])
        todays.append(f"⏸️ **Exercise break** through {end:%a %b} {end.day}. No lift or step charges.")
    if free_day(today):
        todays.append("🛟 **First day back:** wins pay as usual, misses cost $0 today.")
    if pause or rest:
        pass
    else:
        todays.append(f"✅ lifts this week: {n_l}/{LIFTS_PER_WEEK}" if n_l >= LIFTS_PER_WEEK else
                      f"⬜ **lift (any day)**: {n_l}/{LIFTS_PER_WEEK} this week `+${LIFT_PAY[0]} each · −${LIFT_PAY[1] * mult} per lift short on Sunday`")
    if wd == 2:
        todays.append(f"⬜ cook extra for Daisy's Thursday lunch `+${COOK_EXTRA_PAY[0]}/−${COOK_EXTRA_PAY[1] * mult}`")
    if wd == 5 and not rest:
        todays.append(f"⬜ long walk or activity `+${SAT_ACTIVITY_PAY}`")
    if wd == 6:
        todays.append(f"⬜ meal prep (Mon/Tue lunches) `+${MEAL_PREP_PAY[0]}/−${MEAL_PREP_PAY[1] * mult}`")
    fsteps = state.get("fitbit", {}).get("today_steps")
    if fsteps is not None and (pause or not rest):
        todays.append(f"⌚ steps so far: **{fsteps:,}** / {GOALS['steps']:,}")
    y = (today - timedelta(days=1)).isoformat()
    ye = state["ledger"].get("day:" + y)
    yline = fmt(ye["amount"]) if ye else "game paused" if paused(y) else "waiting for the log"
    bkey = state["boss"]["key"]
    bname, bemoji, bdesc, _ = BOSSES[bkey]
    got, need = boss_progress(state, monday, bkey)
    fields = [
        {"name": "Wallet", "value": top, "inline": False},
        {"name": f"Today's missions ({today:%a})", "value": "\n".join(todays), "inline": False},
        {"name": "Yesterday", "value": yline, "inline": True},
        {"name": "Level", "value": f"**{name}** · {xp:,} XP\n`{bar(frac, 12)}` "
                                    + (f"{nxt[0] - xp:,} to {nxt[1]} ({fmt(LEVEL_REWARD[nxt[1]])})" if nxt else "max!"),
         "inline": True},
        {"name": f"{bemoji} Boss: {bname} (XP only)", "value": f"{bdesc}: {got}/{need}", "inline": False},
    ]
    return {"title": "📱 Mission board", "color": 0xE53935 if busted_now(state) else 0x43A047,
            "fields": fields,
            "footer": {"text": "Missions settle from the daily food-log wrap-up · videos in #workout-guides · "
                               "not medical advice"},
            "timestamp": datetime.now(ZoneInfo("UTC")).isoformat()}


def day_money_post(d, items, amt, old):
    lines = [f"{'✅' if ok else '❌'} {label} `{fmt(a)}`" for label, ok, a in items]
    title = f"💵 {d:%a %b} {d.day}: {fmt(amt)}" + (f" (corrected from {fmt(old)})" if old is not None else "")
    return {"title": title, "description": "\n".join(lines),
            "color": 0x43A047 if amt > 0 else (0xFBC02D if amt == 0 else 0xE53935)}


# ---- hobby quests (XP only, no dollars): PlayStation trophies + Gunpla build stages ----
TROPHY_XP = {"bronze": 2, "silver": 5, "gold": 10, "platinum": 100}
GUNPLA_STAGE_XP = {"built": 40, "panel": 10, "decals": 10, "topcoat": 15, "section": 5}
GUNPLA_STAGE_NAME = {"built": "built", "panel": "panel lines", "decals": "decals", "topcoat": "top coat", "section": "decal section"}
GUNPLA_GRADE_MULT = {"SD": 0.75, "EG": 0.75, "HG": 1, "MGSD": 1, "RG": 1.5, "MG": 2, "PG": 4}  # MGSD 1x (Tim); same table as GP_MULT on the Day page
# Video making (Tim's MTG channel). One VIDEO event per posted video, with its link; same link counts once.
VIDEO_XP = {"pack": 20, "lore": 40}
VIDEO_NAME = {"pack": "Pack a Day", "lore": "MTG Lore Drop"}


def read_builds(url):
    """GUNPLA events in the mailbox calendar -> {key: (kit, grade, stage)}. A stage only counts with a photo."""
    import icalendar
    import recurring_ical_events
    cal = mailbox_cal(url)
    start = datetime.combine(date.fromisoformat(GAME_START), datetime.min.time(), ET)
    out = {}
    for ev in recurring_ical_events.of(cal).between(start, datetime.now(ET) + timedelta(days=2)):
        if not str(ev.get("SUMMARY", "")).strip().upper().startswith("GUNPLA"):
            continue
        body = str(ev.get("DESCRIPTION", "") or "")
        try:
            j = json.loads(body[body.index("{"): body.rindex("}") + 1])
            kit, grade, stage = str(j["kit"]).strip()[:60], str(j.get("grade", "HG")).upper(), str(j["stage"]).lower()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if kit and stage in GUNPLA_STAGE_XP and j.get("photo"):
            part = str(j.get("part", "")).strip()[:30]
            if stage == "section" and (not part or sum(1 for k in out if k.startswith(kit.lower() + "|section|")) >= 10):
                continue  # a decal section needs a name; at most 10 sections per kit
            out[f"{kit.lower()}|{stage}" + (f"|{part.lower()}" if stage == "section" else "")] = (kit + (f" / {part}" if stage == "section" else ""), grade, stage)
    return out


def read_videos(url):
    """VIDEO events in the mailbox calendar -> {link key: (kind, title)}. A video only counts with an http(s) link."""
    import icalendar
    import recurring_ical_events
    cal = mailbox_cal(url)
    start = datetime.combine(date.fromisoformat(GAME_START), datetime.min.time(), ET)
    out = {}
    for ev in recurring_ical_events.of(cal).between(start, datetime.now(ET) + timedelta(days=2)):
        if not str(ev.get("SUMMARY", "")).strip().upper().startswith("VIDEO"):
            continue
        body = str(ev.get("DESCRIPTION", "") or "")
        try:
            j = json.loads(body[body.index("{"): body.rindex("}") + 1])
            kind, link = str(j["kind"]).lower(), str(j["link"]).strip()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if kind in VIDEO_XP and link.lower().startswith(("http://", "https://")):
            key = link.lower().split("#")[0].rstrip("/")[:300]
            out.setdefault(key, (kind, str(j.get("title", "")).strip()[:80]))
    return out


def hobby_quests(state, url):
    """Keep hobby XP matching the trophies and Gunpla stages on record (adds new ones, removes deleted stages). Returns lines to post."""
    hob = state.setdefault("hobby", {})
    hob.setdefault("trophies", {}); hob.setdefault("builds", {})
    notes = []
    tfile = HERE / "trophies_state.json"
    if tfile.exists():
        for t in json.loads(tfile.read_text()).get("week", []):
            at, typ = str(t.get("at", "")), str(t.get("type", "")).lower()
            key = f"{t.get('game', '')}|{typ}|{at}"
            if at[:10] >= GAME_START and typ in TROPHY_XP and key not in hob["trophies"]:
                hob["trophies"][key] = TROPHY_XP[typ]
                state["xp"] += TROPHY_XP[typ]
                notes.append(f"\U0001F3C6 +{TROPHY_XP[typ]} XP {typ} trophy ({t.get('game', '')})")
        hob["trophies"] = dict(list(hob["trophies"].items())[-400:])
    builds = read_builds(url)
    for key, (kit, grade, stage) in builds.items():
        if key not in hob["builds"]:
            xp = round(GUNPLA_STAGE_XP[stage] * GUNPLA_GRADE_MULT.get(grade, 1))
            hob["builds"][key] = xp
            state["xp"] += xp
            notes.append(f"\U0001F916 +{xp} XP Gunpla: {kit} ({grade}) {GUNPLA_STAGE_NAME[stage]}")
    for key in [k for k in hob["builds"] if k not in builds]:
        state["xp"] -= hob["builds"].pop(key)
        notes.append(f"Removed a Gunpla stage ({key.replace('|', ', ')})")
    try:  # Videos posted (XP only); a failure here never stops trophies or Gunpla
        vids = read_videos(url)
        hob.setdefault("videos", {})
        for key, (kind, title) in vids.items():
            if key not in hob["videos"]:
                hob["videos"][key] = VIDEO_XP[kind]
                state["xp"] += VIDEO_XP[kind]
                notes.append(f"\U0001F3AC +{VIDEO_XP[kind]} XP video: {VIDEO_NAME[kind]}" + (f" \u2014 {title}" if title else ""))
        for key in [k for k in hob["videos"] if k not in vids]:
            state["xp"] -= hob["videos"].pop(key)
            notes.append("Removed a video quest")
    except Exception as ex:
        log(f"Game: video quests failed ({type(ex).__name__}: {str(ex)[:120]})")
    return notes[:7] + ([f"...and {len(notes) - 7} more"] if len(notes) > 7 else [])


# ---------- The System: surprise quests (real money) + achievements (loot boxes) ----------
# Surprise quests (Tim, Dec 5): roll_quests() picks them (from Jan 4; before that a scheduled task wrote an all-day QUEST
# event with {"surprise": true, "title", "note", "reward": 5-10, "penalty": 2, "xp", "reveal": "HH:MM", "due": "YYYY-MM-DDTHH:MM"}.
# Once the reveal time passes the bot posts "[SYSTEM] A quest has arrived." The Day page's Mark done writes
# DONE {"quest_<event id>": true}. Done before due -> +reward (capped at $30 of surprise wins per Mon-Sun week) and XP;
# no DONE by due -> -penalty (doubled when busted). Undoing the DONE before the due time takes the win back.
# Achievements: one-time unlocks paying a loot box (Bronze XP only, Silver +$1, Gold +$3, Legendary +$5, plus XP).
# Auto ones are checked from data the bot already has; manual ones come from ACH events {"id": "<achievement id>"}.
SYSTEM_START = "2026-12-05"   # surprise quests count from here
ACH_FROM = "2026-11-30"       # achievement checks look at days from this game week on (Dec 4 = first perfect food day)
SQ_WEEK_CAP = 30              # most surprise-quest winnings per Mon-Sun week (penalties aren't capped)
SQ_DEFAULT_XP = {5: 20, 6: 30, 7: 30, 8: 40, 9: 50, 10: 60}
BOX = {"bronze": ("Bronze Box", 0, 25), "silver": ("Silver Box", 1, 25), "gold": ("Gold Box", 3, 50),
       "legendary": ("Legendary Box", 5, 100)}  # tier: (name, dollars, XP)
FOOD_GOALS = ("cal", "protein", "fat", "sat_fat", "carbs", "fiber")
ACHIEVEMENTS = {  # id: (name, tier, text when unlocked, hint shown while locked, hidden, manual)
    "clean_plate": ("Clean Plate", "bronze", "Every food goal in one day. The System checked twice. It's real.",
                    "Hit every food goal in one day", False, False),
    "fiber_optic": ("Fiber Optic", "bronze", "Three days of 30 g+ fiber. Your gut sent a thank-you card.",
                    "30 g+ fiber 3 days running", False, False),
    "hydro_homie": ("Hydro Homie", "bronze", "No caffeine after 2 PM for three days. Your pillow noticed.",
                    "No caffeine after 2 PM for 3 days (Claude awards it)", False, True),
    "field_trip": ("Field Trip", "bronze", "Ate out and still hit protein. The menu never stood a chance.",
                   "Log a restaurant meal and still hit protein (Claude awards it)", False, True),
    "first_blood": ("First Blood", "bronze", "First surprise quest cleared. The System is watching you now.",
                    "Clear your first surprise quest", False, False),
    "walk_it_off": ("Walk It Off", "silver", "Lifted on legs that were filing a formal complaint.",
                    "Lift within 2 days of sore legs (Claude awards it)", False, True),
    "thaw_master": ("Thaw Master", "silver", "Meat in the fridge on time, three prep days in a row. Frost fears you.",
                    "Move meat to the fridge on time 3 prep days in a row (Claude awards it)", False, True),
    "party_up": ("Party Up", "silver", "Five workouts with Daisy. Co-op mode unlocked.",
                 "5 workouts with Daisy (Claude awards it)", False, True),
    "hat_trick": ("Hat Trick", "silver", "Three lifts in one week. The bench remembers your name.",
                  "3 lifts in one Mon-Sun week", False, False),
    "new_phone": ("New Phone Who Dis", "silver", "Tried a food you'd never had. Your taste buds leveled up.",
                  "Try a food you've never had (Claude awards it)", False, True),
    "fifty_one": ("Fifty-One Club", "gold", "Fat under 51 g seven days running. The Grease Golem filed for unemployment.",
                  "Fat under 51 g 7 days running", False, False),
    "iron_habit": ("Iron Habit", "gold", "Three lifts a week, four weeks straight. That's not a phase, that's a build.",
                   "3 lifts a week for 4 weeks in a row", False, False),
    "quest_hoarder": ("Quest Hoarder", "gold", "Ten surprise quests cleared. The System is running out of ideas.",
                      "Clear 10 surprise quests", False, False),
    "perfect_week": ("Perfect Week", "gold", "Every food goal, seven days running. Frame this one.",
                     "Every food goal 7 days running", False, False),
    "system_fears": ("The System Fears You", "legendary", "Every surprise quest in a month cleared. The System is updating its threat model.",
                     "???", True, False),
    "comeback_kid": ("Comeback Kid", "legendary", "A perfect food day right after a 400+ over day. Redemption arc complete.",
                     "???", True, False),
    "burger_diplomacy": ("Burger Diplomacy", "bronze", "Went over on fat for date night and owned it. Diplomacy has a price.",
                         "???", True, True),
    "frozen_assets": ("Frozen Assets", "bronze", "The planned dinner was still frozen. Bold strategy.",
                      "???", True, True),
}
# Catalog (Dec 5, Tim: "I want like 1000"): achievements.json next to this file holds every achievement
# (id, name, tier, text, hint, hidden, manual, rule). The built-in dict above is the fallback if it's missing.
# Tier "participation" pays nothing, except a ~5% chance to drop a Bronze Box (25 XP).
ACH_TIERS = {"participation": ("Nothing. Absolutely nothing.", 0, 0), **BOX}
ACH_COLOR = {"participation": 0x78909C, "bronze": 0xCD7F32, "silver": 0xB0BEC5, "gold": 0xFFD54F, "legendary": 0xAB47BC}
PART_DROP = 0.05


def load_catalog():
    cat = {aid: {"id": aid, "name": n, "tier": t, "text": tx, "hint": h, "hidden": hd, "manual": m, "rule": {"k": "code"}}
           for aid, (n, t, tx, h, hd, m) in ACHIEVEMENTS.items()}
    try:
        for e in json.loads((HERE / "achievements.json").read_text()).get("ach", []):
            if isinstance(e, dict) and e.get("id") and e.get("tier") in ACH_TIERS:
                cat[str(e["id"])] = e
    except Exception as ex:
        log(f"Game: achievements.json not loaded ({type(ex).__name__})")
    return cat


ACH = load_catalog()


def _ev_json(ev):
    body = str(ev.get("DESCRIPTION", "") or "")
    try:
        j = json.loads(body[body.index("{"): body.rindex("}") + 1])
        return j if isinstance(j, dict) else None
    except (ValueError, TypeError):
        return None


def read_system_events(url):
    """Surprise QUEST events, DONE quest taps and manual ACH events from the mailbox calendar."""
    if os.environ.get("GAME_TEST_SYSTEM"):  # local testing only
        t = json.loads(os.environ["GAME_TEST_SYSTEM"])
        return t.get("quests", {}), set(t.get("done", [])), t.get("ach", {})
    import icalendar
    import recurring_ical_events
    cal = mailbox_cal(url)
    start = datetime.combine(date.fromisoformat(ACH_FROM), datetime.min.time(), ET)
    quests, done, ach = {}, set(), {}
    for ev in recurring_ical_events.of(cal).between(start, datetime.now(ET) + timedelta(days=4)):
        title = str(ev.get("SUMMARY", "")).strip().upper()
        d = ev.get("DTSTART").dt
        d = d.astimezone(ET).date() if isinstance(d, datetime) else d
        j = _ev_json(ev)
        if j is None:
            continue
        uid = str(ev.get("UID", "")).split("@")[0]
        if title.startswith("QUEST") and j.get("surprise") and uid and d.isoformat() >= SYSTEM_START:
            try:
                reward = max(1, min(10, int(j.get("reward", 5))))
                quests[uid] = {"date": d.isoformat(), "title": str(j.get("title", "Surprise quest"))[:80],
                               "note": str(j.get("note", ""))[:300], "reward": reward,
                               "penalty": max(0, min(5, int(j.get("penalty", 2)))),
                               "xp": max(0, min(100, int(j.get("xp", SQ_DEFAULT_XP.get(reward, 30))))),
                               "reveal": str(j.get("reveal", "08:00"))[:5],
                               "due": str(j.get("due") or f"{d.isoformat()}T23:59")[:16]}
            except (ValueError, TypeError):
                log(f"Game: surprise quest on {d} isn't valid")
        elif title.startswith("DONE"):
            done.update(k[6:] for k, v in j.items() if str(k).startswith("quest_") and v)
        elif title.startswith("ACH"):
            aid = str(j.get("id", "")).strip().lower()
            if aid in ACH and ACH[aid].get("manual"):
                ach.setdefault(aid, {"d": d.isoformat(), "note": str(j.get("note", ""))[:120]})
    return quests, done, ach


# ---- Surprise quest roll (Dec 23: moved here from a Claude scheduled task) ----
# Each Mon-Sun week gets 0-5 quest days. On a quest day the first run picks one quest from quest_pool.enc (a JSON list of
# {"title", "note", "reward", "xp", "days"}, encrypted with GAME_STATE_KEY because this repo is public and quests stay
# secret until their reveal). To change the pool: state_crypt.py's Fernet key, same format.
# state["system"]["rolled"] = {quest id: quest} is never trimmed: system_quests undoes the result of a quest that's gone.
ROLL_START = "2027-01-04"
ROLL_WEIGHTS = (15, 35, 30, 12, 5, 3)   # chance (%) of 0, 1, 2, 3, 4, 5 quest days in a week
ROLL_NO_REPEAT = 28                     # days before a title can come back
QUEST_POOL = HERE / "quest_pool.enc"


def load_quest_pool():
    if os.environ.get("GAME_TEST_POOL"):  # local testing only
        return json.loads(os.environ["GAME_TEST_POOL"])
    key = os.environ.get("GAME_STATE_KEY", "").strip()
    if not key or not QUEST_POOL.exists():
        return []
    from cryptography.fernet import Fernet
    return json.loads(Fernet(key.encode()).decrypt(QUEST_POOL.read_bytes().strip()))


def roll_quests(state, quests, now, rng=random):
    """Plans this week's quest days and picks today's quest. `quests` = the ones already in the mailbox.
    Returns every quest rolled so far, in read_system_events' format. Logs never name a quest (the log is public)."""
    sysst = state.setdefault("system", {})
    rolled = sysst.setdefault("rolled", {})
    today = now.date()
    if today.isoformat() < ROLL_START or paused(today):
        return rolled
    monday = week_start(today)
    plan = sysst.get("plan") or {}
    if plan.get("week") != monday.isoformat():
        left = [d for d in (monday + timedelta(days=i) for i in range(7)) if d >= today and not paused(d)]
        n = min(rng.choices(range(len(ROLL_WEIGHTS)), weights=ROLL_WEIGHTS)[0], len(left))
        plan = sysst["plan"] = {"week": monday.isoformat(), "days": sorted(d.isoformat() for d in rng.sample(left, n))}
        log("Game: surprise quest days planned for the week")
    day = today.isoformat()
    if day not in plan["days"] or any(q["date"] == day for q in [*quests.values(), *rolled.values()]):
        return rolled
    first = max(8 * 60, now.hour * 60 + now.minute + 15)   # reveal 8 AM-8 PM, never in the past
    if first > 20 * 60:
        return rolled
    since = (today - timedelta(days=ROLL_NO_REPEAT)).isoformat()
    used = {q["title"] for q in [*quests.values(), *rolled.values()] if q["date"] >= since}
    pool = [q for q in load_quest_pool() if q["title"] not in used and not (on_break(today) and is_exercise(q))]
    if not pool:
        log("Game: no surprise quest to roll (quest pool missing or used up)")
        return rolled
    q, at = rng.choice(pool), rng.randint(first, 20 * 60)
    due = today + timedelta(days=max(0, min(3, int(q.get("days", 0)))))
    rolled["sq-" + day] = {"date": day, "title": str(q["title"])[:80], "note": str(q.get("note", ""))[:300],
                           "reward": max(5, min(10, int(q["reward"]))), "penalty": 2, "xp": max(20, min(60, int(q["xp"]))),
                           "reveal": f"{at // 60:02d}:{at % 60:02d}", "due": f"{due.isoformat()}T23:30"}
    log("Game: surprise quest rolled for today")
    return rolled


def _sq_time(day_iso, hhmm):
    try:
        hh, mm = map(int, hhmm.split(":"))
        return datetime.combine(date.fromisoformat(day_iso), datetime.min.time(), ET).replace(hour=hh, minute=mm)
    except (ValueError, TypeError):
        return datetime.combine(date.fromisoformat(day_iso), datetime.min.time(), ET).replace(hour=8)


def _sq_due(q):
    try:
        return datetime.fromisoformat(q["due"]).replace(tzinfo=ET)
    except (ValueError, TypeError):
        return _sq_time(q["date"], "23:59")


def _due_text(dt):
    return f"{dt:%a %b} {dt.day}, {dt.strftime('%I:%M %p').lstrip('0')}"


def system_quests(state, quests, done, now, fresh=None):
    """Reveal posts and payouts for surprise quests. Returns (embeds to post, wallet notes)."""
    sysst = state.setdefault("system", {})
    rec, revealed = sysst.setdefault("quests", {}), sysst.setdefault("revealed", [])
    led = state.setdefault("ledger", {})
    posts, notes = [], []
    quests = {k: q for k, q in quests.items() if not paused(q["date"])}  # a quest dated in a pause never existed
    for qid, q in sorted(quests.items(), key=lambda kv: (kv[1]["date"], kv[1]["reveal"])):
        due = _sq_due(q)
        if qid not in revealed and now >= _sq_time(q["date"], q["reveal"]) and now < due:
            revealed.append(qid)
            posts.append({"title": "[SYSTEM] A quest has arrived.",
                          "description": f"**{q['title']}**\n{q['note']}\n\n⏳ Deadline: {_due_text(due)}\n"
                                         f"🎁 Reward: +${q['reward']} · +{q['xp']} XP\n"
                                         + ("🛟 No penalty today: first day back." if free_day(q["date"])
                                            else f"☠️ Penalty for failure: −${q['penalty']}"),
                          "color": 0x2979FF, "_until": due.isoformat()})   # not worth posting after the deadline
        r = rec.get(qid)
        is_done = qid in done
        if r and r["result"] == "won" and not is_done and now < due:  # DONE undone before the deadline: take it back
            led.pop("sq:" + qid, None); state["xp"] -= r.get("xp", 0); rec.pop(qid)
            notes.append(f"↩️ Surprise quest un-cleared: {q['title']}")
            r = None
        if r:
            continue
        if is_done:  # a DONE seen before the bot records a failure counts (it runs every ~15 min)
            monday = week_start(date.fromisoformat(q["date"]))
            won = sum(e["amount"] for k, e in led.items() if k.startswith("sq:") and e["amount"] > 0
                      and week_start(date.fromisoformat(e["date"])) == monday)
            pay = max(0, min(q["reward"], SQ_WEEK_CAP - won))
            if pay:
                led["sq:" + qid] = {"amount": pay, "date": q["date"], "note": "surprise quest: " + q["title"]}
            state["xp"] += q["xp"]
            rec[qid] = {"result": "won", "amount": pay, "xp": q["xp"], "date": q["date"], "title": q["title"]}
            notes.append(f"⚔️ [SYSTEM] Quest cleared: **{q['title']}** {fmt(pay)} · +{q['xp']} XP"
                         + ("" if pay == q["reward"] else f" (weekly ${SQ_WEEK_CAP} cap)"))
        elif qid not in revealed:   # its reveal never went out (the bot was down): it can't be failed
            continue
        elif paused(due.date()) or on_break_quest(q):  # due in a pause: it can still be won, but never failed
            continue
        elif now >= due + timedelta(minutes=30) and (fresh is None or fresh >= due):  # only once taps are synced past the deadline
            pen = q["penalty"] * (BUST_MULT if is_busted_on(state, due.date().isoformat()) else 1)
            if free_day(q["date"]):   # first day back after a pause: misses cost $0
                pen = 0
            if pen:
                led["sq:" + qid] = {"amount": -pen, "date": q["date"], "note": "surprise quest failed: " + q["title"]}
            rec[qid] = {"result": "failed", "amount": -pen, "xp": 0, "date": q["date"], "title": q["title"]}
            notes.append(f"☠️ [SYSTEM] Quest failed: **{q['title']}** {fmt(-pen)}")
    for qid in [k for k in rec if k not in quests]:  # quest event deleted: undo its result
        r = rec.pop(qid)
        led.pop("sq:" + qid, None); state["xp"] -= r.get("xp", 0)
        notes.append(f"Removed a surprise quest ({r.get('title', '')})")
    sysst["revealed"] = revealed[-200:]
    return posts, notes


def _days_hit(state, days, keys):
    return all(state["days"].get(d) and all(state["days"][d]["hits"].get(k) for k in keys) for d in days)


def open_quests(state, today):
    """Dates of the rolled quests that have no result yet but can still get one."""
    sysst = state.get("system", {})
    return [q["date"] for k, q in sysst.get("rolled", {}).items()
            if k not in sysst.get("quests", {}) and today <= _sq_due(q).date() + timedelta(days=3)]


def achievements_check(state, stats, fit, today, manual):
    """Unlock new achievements (one-time). Returns embeds to post."""
    sysst = state.setdefault("system", {})
    got = sysst.setdefault("ach", {})
    led = state.setdefault("ledger", {})
    days = sorted(d for d in state["days"] if ACH_FROM <= d < today.isoformat())
    def run(end, n):  # the n days up to `end`, paused days left out
        out, d = [], date.fromisoformat(end)
        while len(out) < n:
            if not paused(d):
                out.append(d.isoformat())
            d -= timedelta(days=1)
        return out
    found = {}
    for d in days:
        if _days_hit(state, [d], FOOD_GOALS):
            found.setdefault("clean_plate", d)
            prev = stats.get((date.fromisoformat(d) - timedelta(days=1)).isoformat()) or {}
            if isinstance(prev.get("cal"), (int, float)) and isinstance(prev.get("budget"), (int, float)) \
                    and prev["cal"] - prev["budget"] >= 400:
                found.setdefault("comeback_kid", d)
        if _days_hit(state, run(d, 3), ("fiber",)):
            found.setdefault("fiber_optic", d)
        if _days_hit(state, run(d, 7), ("fat",)):
            found.setdefault("fifty_one", d)
        if _days_hit(state, run(d, 7), FOOD_GOALS):
            found.setdefault("perfect_week", d)
    mon, full_weeks = week_start(date.fromisoformat(ACH_FROM)), 0  # full lift weeks in a row
    while mon <= today:
        n = len(week_lift_days(mon, stats, fit, upto=today))
        if n >= LIFTS_PER_WEEK:
            found.setdefault("hat_trick", min(today, mon + timedelta(days=6)).isoformat())
            full_weeks += 1
            if full_weeks >= 4:
                found.setdefault("iron_habit", min(today, mon + timedelta(days=6)).isoformat())
            if full_weeks >= 8:
                found.setdefault("lift_weeks_8", min(today, mon + timedelta(days=6)).isoformat())
        elif not week_no_lift_days(mon):
            full_weeks = 0
        mon += timedelta(days=7)
    wins = sorted(r["date"] for r in sysst.get("quests", {}).values() if r["result"] == "won")
    if wins:
        found.setdefault("first_blood", wins[0])
    if len(wins) >= 10:
        found.setdefault("quest_hoarder", wins[9])
    months = {}
    for r in sysst.get("quests", {}).values():
        months.setdefault(r["date"][:7], []).append(r["result"])
    waiting = {d[:7] for d in open_quests(state, today)}
    for m, res in sorted(months.items()):
        if m not in waiting and m < today.isoformat()[:7] and len(res) >= 4 and all(x == "won" for x in res):
            found.setdefault("system_fears", m + "-28")
    for aid, info in manual.items():
        found.setdefault(aid, info["d"])
    try:  # catalog rules (day / streak / count / total / state)
        for aid, d in ach_rules(state, stats, fit, today, len(set(got) | set(found))).items():
            found.setdefault(aid, d)
    except Exception as ex:
        log(f"Game: achievement rules failed ({type(ex).__name__}: {str(ex)[:120]})")
    posts = []
    for aid, d in sorted(found.items(), key=lambda kv: kv[1]):
        if aid in got or aid not in ACH:
            continue
        e = ACH[aid]
        tier = e["tier"]
        box, usd_, xp = ACH_TIERS[tier]
        drop = tier == "participation" and random.random() < PART_DROP
        if drop:
            box, usd_, xp = BOX["bronze"]
        got[aid] = {"d": d, "tier": tier, **({"drop": True} if drop else {})}
        state["xp"] += xp
        if usd_:
            led["ach:" + aid] = {"amount": usd_, "date": today.isoformat(), "note": "achievement: " + e["name"]}
        if tier == "participation" and not drop:
            reward = "Reward: nothing. Absolutely nothing."
        else:
            reward = f"Reward: **{box}** (" + (f"+${usd_}, " if usd_ else "") + f"+{xp} XP)" + (" 🎲 lucky drop!" if drop else "")
        posts.append({"title": "[SYSTEM] New achievement!" if tier != "participation" else "[SYSTEM] Achievement unlocked.",
                      "description": f"**{e['name']}.** {e['text']}\n{reward}", "color": ACH_COLOR[tier]})
    return posts


def ach_facts(state, stats, fit, today):
    """Per-day numbers the catalog rules read, GAME_START through yesterday (oldest first)."""
    num = lambda x: x if isinstance(x, (int, float)) and not isinstance(x, bool) else None
    steplog = state.setdefault("stepLog", {})
    for k, v in fit.items():
        if num(v.get("steps")) is not None and k < today.isoformat():
            steplog[k] = v["steps"]
    state["stepLog"] = dict(sorted(steplog.items())[-400:])
    nights = state.get("sleep", {}).get("nights", {})
    out, d = [], date.fromisoformat(GAME_START)
    while d < today:
        k = d.isoformat()
        s, f, rec = stats.get(k, {}), fit.get(k, {}), state["days"].get(k)
        h = rec["hits"] if rec else {}
        x = {key: num(s.get(key)) for key in ("cal", "budget", "protein", "fat", "sat_fat", "carbs", "fiber", "chol", "sugar", "pills")}
        x["over"] = x["cal"] - x["budget"] if x["cal"] is not None and x["budget"] is not None else None
        x["steps"] = num(f.get("steps")) if num(f.get("steps")) is not None else num(steplog.get(k, s.get("steps")))
        x["weight"] = num(state.get("weightLog", {}).get(k)) or num(f.get("weight")) or num(s.get("weight"))
        n = nights.get(k) or f.get("sleep")
        x["sleep"] = num(n.get("min")) if isinstance(n, dict) else None
        try:
            hh, mm = map(int, str(n.get("asleep"))[:5].split(":"))
            x["asleep_h"] = hh + mm / 60 + (24 if hh < 15 else 0)
        except (AttributeError, ValueError, TypeError):
            x["asleep_h"] = None
        for key in ("rhr", "hrv", "active_min"):
            x[key] = num(f.get(key))
        x["lift"] = int(bool(h.get("lift") or s.get("workout") or f.get("flags", {}).get("workout") or fit_lift(f)))
        x["pedal"] = num(s.get("pedal_min")) or num(f.get("flags", {}).get("pedal_min"))
        for key in ("cook_extra", "meal_prep"):
            x[key] = int(bool(s.get(key) or f.get("flags", {}).get(key)))
        x["activity"] = int(d.weekday() == 5 and bool(s.get("activity") or f.get("flags", {}).get("activity")
                                                      or (x["steps"] or 0) >= SAT_STEPS or fit_walk(f)))
        x["dow"] = d.weekday()
        x["xp"] = rec["xp"] if rec else None
        x["logged"] = int(bool(rec and h.get("logged")))
        x["food_hits"] = sum(1 for g in FOOD_GOALS if h.get(g)) if rec else None
        out.append((k, x))
        d += timedelta(days=1)
    return out


ACH_OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
           "<": lambda a, b: a < b, "==": lambda a, b: a == b, "!=": lambda a, b: a != b}


def _ach_ok(x, conds):
    for f, op, v in conds:
        a = x.get(f)
        if a is None or op not in ACH_OPS or not ACH_OPS[op](a, v):
            return False
    return True


def ach_counters(state, today=None):
    """Counters for "state" rules that come from the hobby lists, quest results, closed weeks and the trophy library."""
    hob, led = state.get("hobby", {}), state.get("ledger", {})
    videos, trophies, builds = (hob.get(k, {}) for k in ("videos", "trophies", "builds"))
    out = {"packs": sum(1 for xp in videos.values() if xp == VIDEO_XP["pack"]),
           "lores": sum(1 for xp in videos.values() if xp == VIDEO_XP["lore"]),
           "decal_sections": sum(1 for k in builds if "|section|" in k),
           "topcoats": sum(1 for k in builds if k.endswith("|topcoat"))}
    per_day, gold = {}, 0
    for key in trophies:  # "game|type|2026-12-21T00:18:34Z"
        typ, at = key.split("|")[-2:]
        gold += typ == "gold"
        try:
            d = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(ET).date()
        except ValueError:
            continue
        per_day[d] = per_day.get(d, 0) + 1
    out["trophy_gold"], out["trophy_best_day"] = gold, max(per_day.values(), default=0)
    run = best = 0
    first_open = min(open_quests(state, today) if today else [], default="9999")
    for q in sorted(state.get("system", {}).get("quests", {}).values(), key=lambda q: q["date"]):
        if q["date"] > first_open:   # a quest before this one still has no result
            break
        if q["result"] in ("won", "failed"):
            run = run + 1 if q["result"] == "won" else 0
            best = max(best, run)
    out["quest_streak"] = best
    run = best = 0  # closed weeks in a row above $0; a fully paused week neither counts nor breaks it
    totals = []
    for wk in sorted(k[5:] for k in led if k.startswith("week:")):
        w = date.fromisoformat(wk)
        if week_paused_days(w) >= 7:
            continue
        days = {(w + timedelta(days=i)).isoformat() for i in range(7)}
        totals.append(led["week:" + wk]["amount"] + sum(e["amount"] for k, e in led.items() if k.startswith("day:") and e["date"] in days))
        run = run + 1 if totals[-1] > 0 else 0
        best = max(best, run)
    out["green_week_streak"], out["best_week"] = best, max(totals, default=0)
    try:  # trophy % per game (PS5 versions; the PS4 Remake is already at 100%)
        games = json.loads((HERE / "trophies_state.json").read_text())["library"]["list"]
        pct = {g["name"].upper(): g["progress"] for g in games if g.get("platform") == "PS5"}
        out["lib_ff7_remake"] = pct.get("FINAL FANTASY VII REMAKE")
        out["lib_ff7_rebirth"] = pct.get("FINAL FANTASY VII REBIRTH")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass  # no library this run: those two just wait
    return out


def ach_rules(state, stats, fit, today, n_got):
    """First date each catalog rule was met: {id: "YYYY-MM-DD"}."""
    facts = ach_facts(state, stats, fit, today)
    sysst = state.get("system", {})
    hob = state.get("hobby", {})
    qs = sysst.get("quests", {}).values()
    nums = {"xp": state["xp"], "balance": balance(state), "level_idx": LEVELS.index(level_of(state["xp"])[0]),
            "bosses_won": sum(1 for b in state.get("bossLog", []) if b.get("won")),
            "quests_won": sum(1 for r in qs if r["result"] == "won"), "quests_failed": sum(1 for r in qs if r["result"] == "failed"),
            "builds": len(hob.get("builds", {})), "videos": len(hob.get("videos", {})), "trophies": len(hob.get("trophies", {}))}
    try:
        nums.update(ach_counters(state, today))
    except Exception as ex:  # the older rules still run
        log(f"Game: achievement counters failed ({type(ex).__name__}: {str(ex)[:120]})")
    all_facts, found, later = facts, {}, []
    for aid, e in ACH.items():
        r = e.get("rule") or {}
        k, w, n = r.get("k"), r.get("w", []), r.get("n", 1)
        facts = [f for f in all_facts if f[0] >= r["from"]] if r.get("from") else all_facts  # "from": first date that counts
        if k == "day":
            hit = next((d for d, x in facts if _ach_ok(x, w)), None)
        elif k in ("streak", "count"):
            hit, run = None, 0
            in_week = any(c[0] == "dow" for c in w)   # "Mon-Fri" kinds: the days have to be next to each other
            for d, x in facts:
                if k == "streak" and in_week and paused(d):
                    run = 0
                    continue
                if k == "streak" and (paused(d) or on_break(d) and any(c[0] in EXERCISE_FACTS for c in w) and not _ach_ok(x, w)):
                    continue
                run = run + 1 if _ach_ok(x, w) else (run if k == "count" else 0)
                if run >= n:
                    hit = d
                    break
        elif k == "total":
            hit, tot = None, 0
            for d, x in facts:
                tot += x.get(r.get("f")) or 0
                if tot >= n:
                    hit = d
                    break
        elif k == "state":
            if r.get("s") == "ach_count":
                later.append((aid, r))
                continue
            v = nums.get(r.get("s"))
            hit = today.isoformat() if v is not None and ACH_OPS.get(r.get("op", ">="), ACH_OPS[">="])(v, n) else None
        else:
            continue
        if hit:
            found[aid] = hit
    total = n_got + len([a for a in found if a not in sysst.get("ach", {})])
    for aid, r in later:
        if ACH_OPS.get(r.get("op", ">="), ACH_OPS[">="])(total, r.get("n", 1)):
            found[aid] = today.isoformat()
    return found


def system_board(state, today, quests, fit_streaks=None):
    """Compact System summary for the Day page: this week's surprise winnings, quest results, achievements."""
    sysst = state.get("system", {})
    monday = week_start(today)
    rec = sysst.get("quests", {})
    won = sum(r["amount"] for r in rec.values() if r["result"] == "won" and week_start(date.fromisoformat(r["date"])) == monday)
    # Slim (Dec 5): the page reads names/text/hints from its own copy of achievements.json; the board carries only unlocks.
    got = {aid: [g["d"], g.get("tier", "")] + ([1] if g.get("drop") else []) for aid, g in sysst.get("ach", {}).items()}
    ach = {"got": got, "n": len(got), "total": len(ACH)}
    return {"cap": SQ_WEEK_CAP, "weekWon": won, "cleared": sum(1 for r in rec.values() if r["result"] == "won"),
            "results": {k: r["result"] for k, r in rec.items() if r["date"] >= (today - timedelta(days=14)).isoformat()},
            # The bot's own quests, unrevealed ones too: the page (private) hides each until its reveal time.
            "rolled": [dict(q, id=k, surprise=True) for k, q in sysst.get("rolled", {}).items()
                       if q["date"] >= (today - timedelta(days=10)).isoformat()],
            "ach": ach}


# ---------- Philly sports: today's and tomorrow's games for the Day page's schedule ----------
SPORTS = [("Flyers", "hockey/nhl"), ("Sixers", "basketball/nba"), ("Eagles", "football/nfl"), ("Phillies", "baseball/mlb")]


def philly_games(state, now):
    """Flyers / Sixers / Eagles / Phillies games in the next 7 days, from ESPN's public schedule feed (cached 6 hours)."""
    cache = state.get("sports") or {}
    try:
        fresh = bool(cache.get("at")) and (now - datetime.fromisoformat(cache["at"])).total_seconds() < 6 * 3600
    except (ValueError, TypeError):
        fresh = False
    if not fresh:
        games, ok = [], 0
        for nick, path in SPORTS:
            try:
                j = json.loads(get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/teams/phi/schedule"))
                ok += 1
            except Exception as ex:
                log(f"Game: {nick} schedule read failed ({type(ex).__name__})")
                continue
            for e in j.get("events", []):
                try:
                    when = datetime.fromisoformat(str(e["date"]).replace("Z", "+00:00")).astimezone(ET)
                except (KeyError, ValueError):
                    continue
                if not 0 <= (when.date() - now.date()).days <= 7:
                    continue
                short = str(e.get("shortName", ""))
                a, sep, b = short.partition(" @ ")
                label = (f"{nick} at {b}" if a == "PHI" else f"{nick} vs {a}") if sep else f"{nick}: {short}"
                comp = (e.get("competitions") or [{}])[0]
                tv = [str((x.get("media") or {}).get("shortName", "")) for x in comp.get("broadcasts", [])]
                tv = next((x for x in tv if "Phil" in x), "") or next((x for x in tv if x), "")
                games.append({"d": when.date().isoformat(), "t": when.strftime("%H:%M") if e.get("timeValid", True) else "",
                              "label": label, "tv": tv})
        if ok:
            cache = {"at": now.isoformat(timespec="minutes") if ok == len(SPORTS) else "", "games": sorted(games, key=lambda g: (g["d"], g["t"]))}
            state["sports"] = cache
            log(f"Game: sports ok, {len(games)} games in the next 7 days")
    return cache.get("games", [])


def main():
    state = load_json(STATE_FILE, {})
    state.setdefault("days", {}); state.setdefault("xp", 0); state.setdefault("posted", [])
    state.setdefault("plans", [])
    state.setdefault("ledger", {})
    now = datetime.fromisoformat(os.environ["GAME_TEST_NOW"]).replace(tzinfo=ET) if os.environ.get("GAME_TEST_NOW") else datetime.now(ET)
    today = now.date()
    for d in [d for d in state["days"] if d < GAME_START]:  # drop test days from before the start
        state["xp"] -= state["days"].pop(d)["xp"]
    url = os.environ.get("GAME_ICS_URL", "").strip()
    game_hook = os.environ.get("GAME_WEBHOOK_URL", "").strip()
    plan_hook = os.environ.get("MEALPLAN_WEBHOOK_URL", "").strip()
    guide_hook = os.environ.get("GUIDES_WEBHOOK_URL", "").strip()
    # Quest Log posts go through an outbox kept in game_state.json: everything this run wants
    # to post is queued and saved first, then sent one by one, saving after each. If Discord
    # fails partway, the rest go out next run: nothing is posted twice and nothing is lost.
    outbox = state.setdefault("outbox", [])
    post = lambda payload: outbox.append(dict({"allowed_mentions": {"parse": []}}, **payload, username="Quest Log"))
    tim_id = os.environ.get("TIM_DISCORD_ID", "").strip()  # optional: @mention Tim on surprise quest reveals (phone push)
    tim_id = tim_id if tim_id.isdigit() else ""
    if guide_hook or DRY_RUN:  # workout guide card, re-posted only when the plan changes
        gp = guide_payload()
        sig = json.dumps(gp, sort_keys=True)
        if state.get("guideSig") != sig:
            try:
                try:
                    state["guideId"] = send(guide_hook, gp, edit_id=state.get("guideId"))
                except urllib.error.HTTPError as ex:
                    if ex.code != 404:
                        raise
                    state["guideId"] = send(guide_hook, gp)
                state["guideSig"] = sig
                if not DRY_RUN:
                    save_json(STATE_FILE, state)   # a run that stops early must not post the card again
            except OSError as ex:   # the card can wait; the game can't
                log(f"Game: couldn't update the workout guide card ({type(ex).__name__})")
    if not url:
        log("Game: GAME_ICS_URL not set; skipping")
        beat("game", skip="GAME_ICS_URL not set")
        if not DRY_RUN:
            save_json(STATE_FILE, state)
        return
    if os.environ.get("GAME_TEST_STATS"):  # local testing only
        stats, plans, moves = json.loads(os.environ["GAME_TEST_STATS"]), {}, json.loads(os.environ.get("GAME_TEST_MOVES", "[]"))
        flags = json.loads(os.environ.get("GAME_TEST_FLAGS", "{}"))
    else:
        try:
            stats, plans, moves, flags = read_mailbox(url, date.fromisoformat(GAME_START) - timedelta(days=7))
        except SheetError as ex:
            # Same rule as a missing mailbox.enc below: playing without the newest entries would undo them.
            log(f"Game: couldn't read the Sheet ({ex}); skipping this run so nothing gets undone")
            beat("game", skip="Google Sheet not readable")
            return
        if MAILBOX_INFO["sheet"] is not None:
            if MAILBOX_INFO["sheet"] < state.get("sheetRows", 0):   # entries are only ever added
                log("Game: the Sheet lost entries; skipping this run so nothing gets undone")
                beat("game", skip="Google Sheet lost entries")
                return
            state["sheetRows"] = MAILBOX_INFO["sheet"]
        if MAILBOX_INFO["found"]:
            state["mailboxSeen"] = True
            log(f"Game: database copy ok, {MAILBOX_INFO['items']} entries, synced {MAILBOX_INFO['synced']:%m-%d %H:%M}")
        elif state.get("mailboxSeen") and os.environ.get("GAME_STATE_KEY", "").strip():
            # The copy existed before: playing without it would undo its spends, quests and Gunpla stages.
            log("Game: mailbox.enc is missing; skipping this run so nothing gets undone")
            beat("game", skip="mailbox.enc missing")
            return
    weights = {k: v for k, v in stats.items()}  # keep pre-start weights for the first weekly comparison
    stats = {k: v for k, v in stats.items() if k >= GAME_START or "weight" in v}
    fit, fit_ok = {}, True   # fit_ok False = the Fitbit read failed this run (not the same as "not set up")
    fit_since = date.fromisoformat(GAME_START) - timedelta(days=14)
    if not os.environ.get("GAME_TEST_STATS"):
        try:
            fit = read_fitbit(fit_since, today)
            ex = sorted({t for v in fit.values() for t, _ in v.get("exercises", [])})
            log(f"Game: Fitbit ok, {len(fit)} days, workout types seen: {', '.join(ex) or 'none'}")
        except Exception as e:  # Fitbit trouble never breaks the game; self-reported stats still count
            log(f"Game: Fitbit read failed ({type(e).__name__}: {str(e)[:120]})")
            fit, fit_ok = {}, False
    elif os.environ.get("GAME_TEST_FIT_FAIL"):
        fit_ok = False
    else:
        fit = json.loads(os.environ.get("GAME_TEST_FIT", "{}"))
    fresh = fit
    # Scoring uses every day's last good Fitbit numbers, with this read's on top (see FIT_KEEP).
    fit = merge_fit(state, fresh if fit_ok else None, fit_window(fit_since, today) if not os.environ.get("GAME_TEST_STATS") else None)
    fail_since = None if fit_ok else state.get("fitbit", {}).get("failSince") or now.isoformat(timespec="minutes")
    fit_gap = fail_since[:10] if fail_since else None
    fit_wait = bool(fail_since) and now - datetime.fromisoformat(fail_since).replace(tzinfo=ET) < FIT_FAIL_WAIT
    if fit_wait:
        log("Game: Fitbit read failed; not scoring days or weeks this run (kept numbers are used after 48 hours)")
    if fresh:
        state["fitbit"] = {"ok": True, "checked": now.isoformat(timespec="minutes"),
                           "today_steps": fresh.get(today.isoformat(), {}).get("steps")}
        for k, v in fit.items():
            if "weight" in v:
                state.setdefault("weightLog", {})[k] = v["weight"]
        state["weightLog"] = dict(sorted(state.get("weightLog", {}).items())[-120:])
    else:
        state.setdefault("fitbit", {})["ok"] = False
    if fail_since:
        state["fitbit"]["failSince"] = fail_since
    for k, s in stats.items():  # Fitbit is the source of truth for steps
        f = fit.get(k, {})
        if "steps" in f:
            s["steps"] = f["steps"]
        if k >= WEIGH_START and ("weight" in f or isinstance(s.get("weight"), (int, float))):
            s["weighed"] = True  # daily weigh-in quest (a Day-page DONE {"weighed": true} also sets it below)
    for k, fl in flags.items():  # taps from the Day page (DONE events)
        if k < GAME_START:
            continue
        if k in stats:
            stats[k].update(fl)
        else:
            fit.setdefault(k, {})["flags"] = fl
    for k in sorted(stats):  # a Fitbit lift fills in a missing workout (after the DONE taps, so the rotation sees them)
        s, f = stats[k], fit.get(k, {})
        if not s.get("workout") and fit_lift(f) and (date.fromisoformat(k).weekday() in LIFT_DAYS or k >= LIFT_ANYDAY):
            s["workout"] = planned_workout(date.fromisoformat(k), stats, fit)  # Rotation letter on any day, not "lift"

    monday = week_start(today)
    # XP for new or changed days
    changed = []
    for d, s in sorted(stats.items()):
        if d < GAME_START or d >= today.isoformat() or paused(d) or fit_wait:  # today can be a running total; score it tomorrow
            continue
        sig = json.dumps(s, sort_keys=True)
        old = state["days"].get(d)
        if old and old.get("sig") == sig:
            continue
        xp, h, lines = score(date.fromisoformat(d), s)
        h["logged"] = True
        for hk, label in (("logged", "food log"), ("protein", "protein"), ("steps", "steps")):  # +20 XP each time a streak reaches a multiple of 7 days
            if h.get(hk):
                run = streak(state, hk, date.fromisoformat(d)) + 1
                if run % 7 == 0:
                    xp += 20; lines.append(f"+20 {run}-day {label} streak")
        state["xp"] += xp - (old["xp"] if old else 0)
        state["days"][d] = {"xp": xp, "hits": h, "sig": sig}
        changed.append((d, s, xp, h, lines, bool(old)))

    # weekly boss (XP only), after the days above so Sunday counts. Last week's fight ends once its Sunday is scored,
    # or on Tuesday; until then it waits in "bossOpen".
    if state.get("boss", {}).get("week") != monday.isoformat():
        if state.get("boss"):
            state["lastBoss"] = state["boss"]["key"]
            state.setdefault("bossOpen", []).append(state["boss"])
        state["boss"] = {"week": monday.isoformat(), "key": pick_boss(state, monday)}
    for old in list(state.get("bossOpen", [])):
        sun = date.fromisoformat(old["week"]) + timedelta(days=6)
        if fit_wait or not (sun.isoformat() in state["days"] or today >= sun + timedelta(days=2)):
            continue
        got, need = boss_progress(state, date.fromisoformat(old["week"]), old["key"])
        if got < need and week_open(sun, now):   # a late sync can still win it
            continue
        state.setdefault("bossLog", []).append({"week": old["week"], "key": old["key"], "won": got >= need})
        if got >= need:
            state["xp"] += 100
        state["bossOpen"].remove(old)

    msgs = [] if fit_wait else settle(state, weights, settle_day(today, now, mailbox_fresh()), fit, fit_gap, now)
    notes = apply_moves(state, moves, today)
    try:  # hobby quests (XP only); never allowed to break the game
        if not os.environ.get("GAME_TEST_STATS"):
            notes += hobby_quests(state, url)
    except Exception as ex:
        log(f"Game: hobby quests failed ({type(ex).__name__}: {str(ex)[:120]})")
    try:  # Sleep XP (XP only); never allowed to break the game
        notes += sleep_quests(state, fit, today)
    except Exception as ex:
        log(f"Game: sleep XP failed ({type(ex).__name__}: {str(ex)[:120]})")
    sys_posts, sq = [], {}
    try:  # The System: surprise quests + achievements; never allowed to break the game
        sq, sq_done, ach_manual = read_system_events(url)
        sq = {**roll_quests(state, sq, now), **sq}
        sys_posts, sq_notes = system_quests(state, sq, sq_done, now, mailbox_fresh())
        notes += sq_notes
        sys_posts += achievements_check(state, stats, fit, today, ach_manual)
    except Exception as ex:
        log(f"Game: System failed ({type(ex).__name__}: {str(ex)[:120]})")
    log(f"Game: {len(stats)} STATS days, {len(changed)} new/changed, {state['xp']} XP, "
          f"balance {usd(balance(state))}, owed ${owed(state):g}, {len(msgs)} money events")

    failed = None   # a Discord problem: the rest of the run still counts and is saved, and the error is reported at the end
    if game_hook or DRY_RUN:
        for d, s, xp, h, lines, was in changed:  # XP post per newly logged day (last 7 days only)
            if (d in state["posted"] and was) or (today - date.fromisoformat(d)).days > 7:
                continue
            post({"embeds": [day_post(date.fromisoformat(d), s, xp, h, lines)]})
            state["posted"].append(d)
        state["posted"] = state["posted"][-60:]
        until = [e.pop("_until") for e in sys_posts if "_until" in e]
        reveals = [e for e in sys_posts if e.get("title") == "[SYSTEM] A quest has arrived."]
        if reveals:   # on their own, so an old one can expire without taking anything else with it
            sys_posts = [e for e in sys_posts if e not in reveals]
            ping = {"content": f"<@{tim_id}>", "allowed_mentions": {"users": [tim_id]}} if tim_id else {}
            post({**ping, "embeds": reveals[:10], "_until": max(until)})   # quest reveals ping Tim's phone (#workouts set to "Only @mentions")
        for i in range(0, len(sys_posts), 10):  # [SYSTEM] quest reveals and achievement unlocks (10 embeds a message)
            post({"embeds": sys_posts[i:i + 10]})
        for kind, p in msgs:
            if kind == "day":
                post({"embeds": [day_money_post(*p)]})
            elif kind == "week":
                w, total, lines = p
                post({"embeds": [{"title": f"💰 Payday: week of {w:%b} {w.day}",
                                  "description": f"Missions this week: **{fmt(total)}**\n" + "\n".join(lines)
                                                 + f"\n\n💵 Balance **{usd(balance(state))}**",
                                  "color": 0xE53935 if busted_now(state) else 0xFFD54F}]})
            else:
                notes.insert(0, p)
        if notes:
            post({"embeds": [{"title": "💵 Wallet", "description": "\n".join(notes)[:3900]
                              + f"\n\nBalance **{usd(balance(state))}**" + (f" · owe savings **${owed(state):g}**"
                                                                          if busted_now(state) else ""),
                              "color": 0xFFD54F}]})
        # reminders (first run inside a 2-hour window after the time)
        sent = state.setdefault("reminded", [])
        for i, (days, hhmm, text, break_text) in enumerate(REMINDERS):
            if on_break(today):
                if break_text is None:
                    continue
                text = break_text
            hh, mm = map(int, hhmm.split(":"))
            at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            key = f"{today}|{i}"
            if not paused(today) and today.weekday() in days and at <= now < at + timedelta(hours=2) and key not in sent:
                msg = text
                if hhmm == "17:00" and not on_break(today):  # 5 PM step check decides tonight's pedal time
                    msg = (text + "\n" if text else "") + pedal_line(fit.get(today.isoformat(), {}).get("steps") if fit and fit_ok else None)
                if hhmm == "21:00":  # what's still open tonight and the dollars on it
                    msg = tonight_line(today, stats.get(today.isoformat()), fit.get(today.isoformat()), state, stats, fit, fit_ok)
                if hhmm == "22:45":  # bedtime nudge: this sleep week's count (tonight's night counts toward tomorrow's week)
                    msg += "\n" + bedtime_line(state, today)
                post({"content": "📟 " + msg, "_until": (at + timedelta(hours=2)).isoformat()})
                sent.append(key)
        state["reminded"] = sent[-60:]
        if outbox:
            if not DRY_RUN:
                save_json(STATE_FILE, state)  # the queue and everything it reports, before any sending
            while outbox:
                until = outbox[0].get("_until")   # a reminder that couldn't go out in time is dropped
                if not until or now <= datetime.fromisoformat(until):
                    try:
                        send(game_hook, {k: v for k, v in outbox[0].items() if k != "_until"})
                    except OSError as ex:
                        if getattr(ex, "code", None) != 400:   # Discord is down or busy: the rest wait for the next run
                            failed, state["boardHour"] = ex, ""
                            break
                        log("Game: Discord refused a post for good (400); dropped it so the rest can go out")
                outbox.pop(0)
                if not DRY_RUN:
                    save_json(STATE_FILE, state)
        # mission board: edit in place; refresh when anything changed or once an hour
        hour_key = now.strftime("%Y-%m-%d %H")
        if not failed and (changed or msgs or notes or sys_posts or state.get("boardHour") != hour_key):
            payload = {"username": "Quest Log", "embeds": [board(state, today)], "allowed_mentions": {"parse": []}}
            try:
                try:
                    state["boardId"] = send(game_hook, payload, edit_id=state.get("boardId"))
                except urllib.error.HTTPError as ex:
                    if ex.code != 404:
                        raise
                    state["boardId"] = send(game_hook, payload)
                state["boardHour"] = hour_key
            except OSError as ex:
                failed, state["boardHour"] = ex, ""

    if plan_hook or DRY_RUN:
        for d, body in sorted(plans.items()):
            if d in state["plans"] or not body:
                continue
            # One message per piece: Discord allows 6,000 characters across all embeds of a message.
            part = state.setdefault("planPart", {})   # pieces already sent, so a retry goes on from there
            for i, c in enumerate(split_markdown(body)):
                if i < part.get(d, 0):
                    continue
                embeds = [{"description": c, "color": 0x43A047}]
                if i == 0:
                    nd = date.fromisoformat(d) + timedelta(days=(6 - date.fromisoformat(d).weekday()) % 7)  # food week runs Sunday-Saturday: the first Sunday on or after the plan's date
                    embeds[0]["title"] = f"🍽️ Meal plan, week of {nd:%b} {nd.day}"
                try:
                    send(plan_hook, {"username": "Meal Plan", "embeds": embeds, "allowed_mentions": {"parse": []}})
                except OSError as ex:
                    failed = ex
                    break
                part[d] = i + 1
                if not DRY_RUN:
                    save_json(STATE_FILE, state)
            else:
                state["plans"].append(d)   # never trimmed: a forgotten old plan would be posted again
                part.pop(d, None)

    # summary for hub_bot's #today
    y = (today - timedelta(days=1)).isoformat()
    # Lifts count any day, so no more "Rest day" on Tue/Thu/Sat/Sun
    wk = planned_workout(today, stats, fit)
    lifted = week_lift_days(monday, stats, fit, upto=today)
    if today.isoformat() in lifted:
        wk_line = f"Lifted today ({len(lifted)}/{LIFTS_PER_WEEK} this week)"
    elif len(lifted) >= LIFTS_PER_WEEK:
        wk_line = f"All {LIFTS_PER_WEEK} lifts done this week (walk; pedal if under 10k)"
    else:
        wk_line = (f"{'' if today.weekday() in LIFT_DAYS else 'Next up, any day: '}{WORKOUTS[wk][0]}: "
                   + " · ".join(WORKOUTS[wk][1]) + f" ({len(lifted)}/{LIFTS_PER_WEEK} this week)")
    if on_break(today) and today.isoformat() not in lifted:
        back = resumes(on_break(today))
        wk_line = f"Exercise break, back on {back:%a %b} {back.day}"
    if paused(today):
        wk_line = f"Game paused, back on {resumes(paused(today)):%a %b} {resumes(paused(today)).day}"
    (_, name), _ = level_of(state["xp"])
    state["todayLine"] = {
        "date": today.isoformat(),
        "food": food_line(stats.get(y)),
        "level": f"{name} · {state['xp']:,} XP",
        "yesterday": state["days"][y]["xp"] if y in state["days"] else None,
        "workout": wk_line,
        "money": ("🚨 BUSTED: move $%g to savings · " % owed(state) if busted_now(state) else "")
                 + f"{usd(balance(state))} balance",
        "boss": f"{BOSSES[state['boss']['key']][1]} {BOSSES[state['boss']['key']][0]} "
                f"{'%d/%d' % boss_progress(state, monday, state['boss']['key'])}",
    }
    # compact summary for the "Tim's Day" page (copied into the page by a scheduled task)
    (lo, lname), nx = level_of(state["xp"])
    wk_days = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    yl = state["ledger"].get("day:" + y)
    due = next((b["due"] for b in state.get("busts", []) if not b.get("paid")), "")
    state["board"] = {
        "date": today.isoformat(), "asOf": now.strftime("%a %I:%M %p").replace(" 0", " "),
        "balance": balance(state),
        "week": sum(e["amount"] for k, e in state["ledger"].items() if k.startswith("day:") and e["date"] in wk_days),
        "yesterday": yl["amount"] if yl else None,
        "pauses": [list(p) for p in PAUSES],  # the Day page hides missions, quests and money on these days
        "breaks": [list(b) for b in EXERCISE_BREAKS],  # and exercise missions and nudges on these
        "freeDay": free_day(today),  # first day back after a pause: misses cost $0 (the Day page says so)
        "busted": busted_now(state), "owed": owed(state),
        "due": (date.fromisoformat(due).strftime("%a %b ") + str(date.fromisoformat(due).day)) if due else "",
        "level": lname, "xp": state["xp"], "next": nx[1] if nx else None,
        "toNext": (nx[0] - state["xp"]) if nx else None, "levelSpan": (nx[0] - lo) if nx else None,
        "nextReward": LEVEL_REWARD.get(nx[1]) if nx else None,
        "boss": state["todayLine"]["boss"], "steps": state.get("fitbit", {}).get("today_steps"),
        "stepsAt": state.get("fitbit", {}).get("checked", "")[11:16],
        "stepTarget": STEP_TARGET, "fitWalk": fit_walk(fit.get(today.isoformat())), "fitLift": fit_lift(fit.get(today.isoformat())), "pedalMin": 0 if on_break(today) else pedal_minutes(state.get("fitbit", {}).get("today_steps")),
        "history": [{"d": dd, "amt": (state["ledger"].get("day:" + dd) or {}).get("amount")}
                    for dd in [(today - timedelta(days=i)).isoformat() for i in range(28, 0, -1)]],
        "weights": [{"d": k, "lb": v} for k, v in state.get("weightLog", {}).items() if k >= (today - timedelta(days=60)).isoformat()],
        "lifts": {"days": week_lift_days(monday, stats, fit), "need": LIFTS_PER_WEEK, "pay": LIFT_PAY[0]},  # This week's lift days (any day)
    }
    try:  # Streaks and Strength/Agility totals for the Day page (display only)
        state["board"]["streaks"] = {k: streak(state, hk, today) for k, hk in (
            ("log", "logged"), ("cal", "cal"), ("protein", "protein"), ("sat_fat", "sat_fat"), ("carbs", "carbs"), ("fiber", "fiber"), ("fat", "fat"), ("steps", "steps"))}
        num = lambda x: x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0
        tot, d0 = {"str": [0, 0], "agi": [0, 0]}, date.fromisoformat(GAME_START)
        for i in range((today - d0).days + 1):  # [through yesterday, through today]
            dd = d0 + timedelta(days=i)
            s, f = stats.get(dd.isoformat(), {}), fit.get(dd.isoformat(), {})
            fl = f.get("flags", {})
            steps = num(f.get("steps")) or num(s.get("steps"))
            agi = (int(steps >= 10000) + int(steps >= 12500)
                   + int(bool(s.get("activity") or fl.get("activity") or (dd.weekday() == 5 and fit_walk(f))))
                   + int(max(num(s.get("pedal_min")), num(fl.get("pedal_min"))) >= PEDAL_GOAL))
            lift = 2 if (s.get("workout") or fl.get("workout") or fit_lift(f)) else 0
            for j in (0, 1):
                if j == 1 or dd < today:
                    tot["agi"][j] += agi
                    tot["str"][j] += lift
        state["board"]["stats"] = tot
    except Exception as ex:
        log(f"Game: board extras failed ({type(ex).__name__}: {str(ex)[:120]})")
    try:  # Last night's sleep + Vitality (+1 for 7+ h, +1 asleep on time on a work night, +3 for the 5-of-7 week)
        state["board"]["sleep"] = sleep_board(state, today)
        vit = [0, 0]
        for k, n in state.get("sleep", {}).get("nights", {}).items():
            if k > today.isoformat():
                continue
            long_ok, bed = sleep_hits(k, n)
            for j in (0, 1):
                if j == 1 or k < today.isoformat():
                    vit[j] += int(long_ok) + int(bool(bed))
        nights = state.get("sleep", {}).get("nights", {})
        for mon, xp in state.get("sleep", {}).get("weeks", {}).items():
            if xp:
                wk = [(date.fromisoformat(mon) + timedelta(days=i)).isoformat() for i in range(7)]
                vit[1] += 3
                vit[0] += 3 * (sum(nights[d]["min"] >= SLEEP_MIN for d in wk if d in nights and d < today.isoformat()) >= SLEEP_WEEK_NIGHTS)
        state["board"].setdefault("stats", {})["vit"] = vit
    except Exception as ex:
        log(f"Game: sleep board failed ({type(ex).__name__}: {str(ex)[:120]})")
    try:  # The System for the Day page (surprise-quest results, achievements)
        state["board"]["system"] = system_board(state, today, sq)
    except Exception as ex:
        log(f"Game: system board failed ({type(ex).__name__}: {str(ex)[:120]})")
    try:  # Recovery line (display only)
        state["board"]["recovery"] = recovery_board(state, fit, today)
    except Exception as ex:
        log(f"Game: recovery board failed ({type(ex).__name__}: {str(ex)[:120]})")
    try:
        if not os.environ.get("GAME_TEST_STATS") or os.environ.get("GAME_TEST_SPORTS"):
            days2 = (today.isoformat(), (today + timedelta(days=1)).isoformat())
            state["board"]["games"] = [g for g in philly_games(state, now) if g["d"] in days2]
    except Exception as ex:
        log(f"Game: board extras failed ({type(ex).__name__}: {str(ex)[:120]})")
    if not DRY_RUN:
        save_sheet_board(state, now)
        save_json(STATE_FILE, state)
    if failed:
        raise failed
    beat("game", ok=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never break the spoiler workflow
        log(f"Game bot error: {type(ex).__name__}: {str(ex)[:200]}")
        beat("game", error=ex)
