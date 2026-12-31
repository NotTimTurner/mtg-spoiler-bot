"""The Dec 28, 2026 bug hunt: each test is a bug that was in the bots."""
import json
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import scenarios
from harness import Resp, http_error, import_bot, run_bot, serve
from test_bots import run

GOOD = {"cal": 1700, "budget": 1848, "protein": 150, "fat": 40, "steps": 11000}
BAD = {"cal": 4000, "budget": 1848, "protein": 10, "fat": 90, "steps": 11000}


def refuse(when, code=400):
    """Discord that answers `code` to any post containing `when`."""
    def handler(req):
        if when in (req.data or b"").decode("utf-8", "replace"):
            raise http_error(req.full_url, code, b'{"code": 50035}')
        return Resp({"id": "m1", "channel_id": "c1"})
    return handler


class WeekClose(unittest.TestCase):
    def setUp(self):
        self.gb = import_bot("game_bot")
        self.gb.MONEY_START = "2027-01-11"
        self.gb.EXERCISE_BREAKS[:] = []   # a normal week
        self.stats = {f"2027-01-{d}": dict(GOOD, cook_extra=True, meal_prep=True, activity=True) for d in range(11, 18)}

    def settle(self, state, fit, day, gap=None):
        self.gb.settle(state, self.stats, date.fromisoformat(day), fit, gap)
        return state["ledger"].get("week:2027-01-11", {}).get("amount")

    def test_waits_for_fitbit_then_counts_the_lifts(self):
        lifts = {f"2027-01-{d}": {"steps": 11000, "exercises": [["WEIGHTS", 40]]} for d in (11, 13)}
        state = {"xp": 0, "ledger": {}, "days": {}}
        self.assertIsNone(self.settle(state, lifts, "2027-01-18", "2027-01-15"))   # out since Friday
        self.assertIsNone(self.settle(state, lifts, "2027-01-20", "2027-01-15"))
        lifts["2027-01-15"] = {"steps": 11000, "exercises": [["WEIGHTS", 40]]}
        self.assertEqual(self.settle(state, lifts, "2027-01-20"), 5)               # a good read: perfect week, no -$3
        self.assertFalse(state.get("busts"))

    def test_stays_open_until_monday_noon(self):
        self.stats = {k: {x: y for x, y in v.items() if x != "workout"} for k, v in self.stats.items()}
        lifts = {f"2027-01-{d}": {"steps": 11000, "exercises": [["WEIGHTS", 40]]} for d in (11, 13)}
        late = {**lifts, "2027-01-17": {"steps": 11000, "exercises": [["WEIGHTS", 40]]}}
        closes = lambda state, fit, now: (self.gb.settle(state, self.stats, now.date(), fit, None, now),
                                          state["ledger"].get("week:2027-01-11", {}).get("amount"))[1]
        at = lambda d, h, m=0: datetime(2027, 1, d, h, m, tzinfo=self.gb.ET)
        state = {"xp": 0, "ledger": {}, "days": {}}
        self.assertIsNone(closes(state, lifts, at(18, 0, 10)))
        self.assertIsNone(closes(state, lifts, at(18, 11, 59)))
        self.assertIn("day:2027-01-17", state["ledger"])              # the days themselves are scored as before
        synced = closes(state, late, at(18, 12))                      # Sunday's lift synced on Monday morning
        missed = closes({"xp": 0, "ledger": {}, "days": {}}, lifts, at(18, 12))
        self.assertGreater(synced, missed)
        self.assertEqual(closes(state, lifts, at(19, 9)), synced)     # closed once, never again

    def test_doesnt_wait_for_good(self):
        state = {"xp": 0, "ledger": {}, "days": {}}
        self.assertIsNone(self.settle(state, {}, "2027-01-24", "2027-01-15"))
        self.assertEqual(self.settle(state, {}, "2027-01-25", "2027-01-15"), -9)
        state = {"xp": 0, "ledger": {}, "days": {}}
        self.assertEqual(self.settle(state, {}, "2027-01-18", "2027-01-18"), -9)   # the outage began after that week

    def test_a_late_close_leaves_mondays_misses_out_of_the_bust(self):
        del self.stats["2027-01-17"]
        self.stats["2027-01-18"] = BAD
        base = {"xp": 0, "ledger": {}, "days": {}}
        self.settle(base, {}, "2027-01-19")
        through_sunday = sum(e["amount"] for e in base["ledger"].values() if e["date"] <= "2027-01-17")
        for start, bust in ((1 - through_sunday, False), (-2 - through_sunday, True)):
            state = {"xp": 0, "ledger": {"pre": {"amount": start, "date": "2027-01-10"}}, "days": {}}
            self.settle(state, {}, "2027-01-19")
            self.assertLess(state["ledger"]["day:2027-01-18"]["amount"], 0)
            self.assertEqual(bool(state.get("busts")), bust)
            if bust:
                self.assertEqual(state["busts"][0]["owed"], 4)                    # 2x the $2, not Monday's misses too


class Moves(unittest.TestCase):
    def setUp(self):
        self.gb = import_bot("game_bot")
        self.state = {"xp": 0, "ledger": {"day:x": {"amount": 50, "date": "2027-01-11"}},
                      "busts": [{"week": "2027-01-04", "from": "2027-01-11", "owed": 40, "saved": 0}]}

    def apply(self, *moves, day=20):
        return self.gb.apply_moves(self.state, [dict(m, note="") for m in moves], date(2027, 1, day))

    def test_edited_and_removed_spend(self):
        spend = {"id": "a", "kind": "spend", "date": "2027-01-12", "amount": 20}
        self.apply(spend)
        self.assertEqual(self.apply(spend), [])
        self.assertEqual(len(self.apply(dict(spend, amount=30))), 2)              # what changed + the new amount
        self.assertEqual(self.gb.balance(self.state), 20)
        self.assertEqual(self.apply(dict(spend, amount=30)), [])
        self.apply()
        self.assertEqual(self.gb.balance(self.state), 50)

    def test_edited_and_removed_savings(self):
        saved = {"id": "s", "kind": "saved", "date": "2027-01-12", "amount": 40}
        self.apply(saved, day=12)
        self.assertFalse(self.gb.busted_now(self.state))
        self.assertEqual(self.apply(saved), [])
        self.apply(dict(saved, amount=15), day=15)
        self.assertEqual(self.gb.owed(self.state), 25)
        self.assertEqual([self.gb.is_busted_on(self.state, f"2027-01-{d}") for d in (11, 13, 15)], [True, False, True])   # settled days stay
        self.apply()
        self.assertEqual(self.gb.owed(self.state), 40)
        self.assertEqual(self.apply(), [])


class Entries(unittest.TestCase):
    def test_numbers_typed_as_text(self):
        gb = import_bot("game_bot")
        out = gb.clean_fields({"cal": "1,500", "protein": "150", "fat": "lots", "steps": float("nan"), "pills": 4, "weight": "207.4",
                               "sugar": None, "workout": ["A"], "note": "x"}, "t")
        self.assertEqual(out, {"cal": 1500, "protein": 150, "pills": 4, "weight": 207.4, "sugar": None, "note": "x"})

    def test_the_newest_version_of_an_entry_wins(self):
        gb = import_bot("game_bot")
        row = lambda at, desc: json.dumps({"id": "stats-1", "type": "STATS", "date": "2027-01-12", "desc": desc, "at": at})
        with mock.patch.dict(os.environ, {"GAME_TEST_SHEET": json.dumps({"rows": [
                row("2027-01-12T22:00:00Z", "new"), row("2027-01-12T20:00:00Z", "old, sent late")], "synced": "2027-01-13T00:00:00Z"})}):
            rows, synced = gb.read_sheet()
        self.assertEqual(rows["stats-1"]["desc"], "new")
        base = [{"id": "stats-1", "desc": "newer", "at": "2027-01-12T23:00:00Z"}]
        items, _ = gb.merge_sheet(base, gb.parse_when("2027-01-12T23:30:00Z"), (rows, synced))
        self.assertEqual(items[0]["desc"], "newer")


class QuestLog(unittest.TestCase):
    def game(self, now, stats, state=None, routes=None, fit=None, **env):
        sc = scenarios.game()
        env = {**sc["env"], "GAME_TEST_NOW": now, "GAME_TEST_STATS": json.dumps(stats), "GAME_TEST_FIT": json.dumps(fit or {}), **env}
        r = run_bot(sc["script"], routes or sc["routes"], env, {"game_state.json": json.dumps(state or {})})
        return r, r.state("game_state.json") or state

    def test_sunday_counts_for_the_boss(self):
        week = {f"2027-01-{d}": GOOD for d in range(13, 17)}
        for sunday, now, won in ((True, "2027-01-18T00:10:00", True), (False, "2027-01-18T00:10:00", None), (False, "2027-01-19T00:10:00", False)):
            stats = dict(week, **({"2027-01-17": GOOD} if sunday else {}))
            state = {"boss": {"week": "2027-01-11", "key": "fat"}, "xp": 0}
            _, state = self.game(now, stats, state)
            self.assertEqual([b["won"] for b in state.get("bossLog", [])], [] if won is None else [won])
            self.assertEqual(state["boss"]["week"], "2027-01-18")
            self.assertEqual(len(state["bossOpen"]), 1 if won is None else 0)
        short = {"boss": {"week": "2027-01-11", "key": "fat"}, "xp": 0}
        lost = {f"2027-01-{d}": BAD for d in range(11, 18)}
        for now, log in (("2027-01-18T11:50:00", []), ("2027-01-18T12:10:00", [False])):
            _, state = self.game(now, lost, dict(short))
            self.assertEqual([b["won"] for b in state.get("bossLog", [])], log)
        _, state = self.game("2027-01-18T09:00:00", dict(week, **{"2027-01-17": GOOD}),
                             {"boss": {"week": "2027-01-18", "key": "cal"}, "bossOpen": [{"week": "2027-01-11", "key": "fat"}]})
        self.assertEqual(state["bossLog"], [{"week": "2027-01-11", "key": "fat", "won": True}])   # Sunday logged on Monday morning

    def test_a_refused_post_doesnt_block_the_rest(self):
        state = {"outbox": [{"content": "REFUSED"}, {"content": "fine"}]}
        r, state = self.game("2027-01-13T14:30:00", {"2027-01-12": GOOD}, state, [("discord.com", refuse("REFUSED"))])
        self.assertEqual(state["outbox"], [])
        self.assertIn("Mission board", json.dumps([c.json for c in r.posts]))

    def test_discord_down_still_saves_the_numbers(self):
        r, state = self.game("2027-01-13T21:05:00", {"2027-01-12": GOOD}, None, [("discord.com", refuse("", 503))])
        self.assertEqual(state["board"]["date"], "2027-01-13")
        self.assertIn("last_error", r.state("bot_health.json")["bots"]["game"])
        self.assertIn("Still open tonight", json.dumps(state["outbox"]))
        r, state = self.game("2027-01-14T08:00:00", {"2027-01-12": GOOD}, state)     # back in the morning
        said = json.dumps([c.json for c in r.posts], ensure_ascii=False)
        self.assertNotIn("Still open tonight", said)                                  # last night's reminder is dropped
        self.assertNotIn("_until", said)
        self.assertIn("Jan 12", said)                                                 # the day's post isn't
        self.assertEqual(state["outbox"], [])

    def test_nine_pm_counts_food_that_isnt_logged(self):
        gb = import_bot("game_bot")
        line = gb.tonight_line(date(2027, 1, 12), {"weight": 207}, {"steps": 11000}, {"busts": []}, {}, {})
        self.assertIn("protein · calories (not logged yet) · fat (not logged yet). Worth **+$3** done, **−$3** if missed", line)

    def test_long_meal_plan_goes_out_in_pieces_once(self):
        code = (scenarios.game(), "🍽️ plan\n" + "\n".join(f"line {i} " + "x" * 90 for i in range(90)))
        sc, body = code
        sizes = []

        def discord(req):
            j = json.loads(req.data)
            if j.get("username") == "Meal Plan":
                sizes.append(sum(len(e.get("description", "")) + len(e.get("title", "")) for e in j["embeds"]))
                if len(sizes) == 2:
                    raise http_error(req.full_url, 503)
            return Resp({"id": "m"})
        gb = import_bot("game_bot")
        with mock.patch.object(gb, "read_mailbox", lambda url, since: ({}, {"2026-11-29": body}, [], {})), \
             mock.patch.object(gb, "post_webhook", lambda url, payload, q="", method="POST": json.loads(
                 discord(mock.Mock(data=json.dumps(payload).encode(), full_url=url)).read())), \
             mock.patch.object(gb, "read_fitbit", lambda *a: {}), mock.patch.object(gb.time, "sleep", lambda s: None), \
             mock.patch.object(gb, "philly_games", lambda *a: []), mock.patch.object(gb, "hobby_quests", lambda *a: []), \
             mock.patch.object(gb, "read_system_events", lambda u: ({}, set(), {})), mock.patch.object(gb, "beat", lambda *a, **k: None), \
             mock.patch.object(gb, "load_json", lambda p, d: self.saved), \
             mock.patch.object(gb, "save_json", lambda p, s: setattr(self, "saved", json.loads(json.dumps(s)))), \
             mock.patch.dict(os.environ, {k: v for k, v in sc["env"].items() if k not in ("GAME_TEST_STATS", "GAME_TEST_FIT")}):
            self.saved = {}
            with self.assertRaises(OSError):
                gb.main()
            self.assertEqual((self.saved["planPart"], self.saved["plans"]), ({"2026-11-29": 1}, []))
            gb.main()
            self.assertEqual((self.saved["planPart"], self.saved["plans"]), ({}, ["2026-11-29"]))
            sent = len(sizes)
            gb.main()
            self.assertEqual(len(sizes), sent)
        self.assertEqual(sent, len(gb.split_markdown(body)) + 1)     # each piece once, plus the one that failed
        self.assertLess(max(sizes), 6000)


class System(unittest.TestCase):
    def test_a_quest_that_was_never_shown_costs_nothing(self):
        gb = import_bot("game_bot")
        q = {"title": "T", "note": "", "reward": 5, "penalty": 2, "xp": 20, "reveal": "08:00", "date": "2027-01-19", "due": "2027-01-19T23:30"}
        at = lambda s: datetime.fromisoformat(s).replace(tzinfo=gb.ET)
        state = {"xp": 0, "ledger": {}}
        gb.system_quests(state, {"q": q}, set(), at("2027-01-20T09:00"))
        self.assertEqual((state["ledger"], state["system"]["quests"]), ({}, {}))
        state = {"xp": 0, "ledger": {}}
        gb.system_quests(state, {"q": q}, set(), at("2027-01-19T09:00"))
        gb.system_quests(state, {"q": q}, set(), at("2027-01-20T09:00"))
        self.assertEqual(state["ledger"]["sq:q"]["amount"], -2)

    def test_sleep_bonus_stays(self):
        gb = import_bot("game_bot")
        nights = {f"2027-01-{d:02d}": {"sleep": {"min": 450, "asleep": "23:00", "on": f"2027-01-{d - 1:02d}"}} for d in range(5, 11)}
        state = {"xp": 0}
        gb.sleep_quests(state, nights, date(2027, 1, 11))
        xp = state["xp"]
        for day in (date(2027, 3, 8), date(2027, 6, 1)):
            gb.sleep_quests(state, {}, day)
            self.assertEqual(state["xp"], xp)

    def test_open_quest_holds_the_month(self):
        gb = import_bot("game_bot")
        state = {"xp": 0, "days": {}, "ledger": {}, "system": {
            "quests": {f"q{i}": {"result": "won", "date": f"2027-01-{10 + i}", "amount": 5, "xp": 1} for i in range(4)},
            "rolled": {"late": {"date": "2027-01-30", "due": "2027-02-02T23:30"}}}}
        gb.achievements_check(state, {}, {}, date(2027, 2, 1), {})
        self.assertNotIn("system_fears", state["system"]["ach"])
        state["system"]["quests"]["late"] = {"result": "won", "date": "2027-01-30", "amount": 5, "xp": 1}
        gb.achievements_check(state, {}, {}, date(2027, 2, 2), {})
        self.assertIn("system_fears", state["system"]["ach"])


class Feeds(unittest.TestCase):
    def test_a_refused_article_doesnt_block_its_feed(self):
        sc = scenarios.rss()
        titles = lambda r: [e["title"] for c in r.posts for e in c.json.get("embeds", [])]
        first = titles(run("rss"))[0]
        routes = [x for x in sc["routes"] if x[0] != "discord.com"] + [("discord.com", refuse(json.dumps(first)[1:-1]))]
        r = run_bot(sc["script"], routes, sc["env"], sc["files"])
        self.assertGreater(len(set(titles(r))), 1)
        again = run_bot(sc["script"], sc["routes"], sc["env"], {**sc["files"], "rss_seen.json": r.files["rss_seen.json"]})
        self.assertNotIn(first, titles(again))
        self.assertIn("post error", r.state("bot_health.json")["bots"]["rss"]["last_skip"]["reason"])

    def test_only_web_images(self):
        rss = import_bot("rss_bot")
        self.assertEqual([rss.web_image(u) for u in ("https://a.b/c.jpg?x=1&amp;y=2", "//a.b/c.jpg", "/img/c.jpg", "data:image/gif;base64,AA", "")],
                         ["https://a.b/c.jpg?x=1&y=2", "https://a.b/c.jpg", None, None, None])

    def test_spoiler_batches_fit_discords_limit(self):
        sp = import_bot("spoiler_bot")
        with mock.patch.object(sp, "to_embed", lambda c, n: {"title": c["name"], "description": "x" * 900, "footer": {"text": n}}):
            out = sp.batches([("tst", {"name": f"Card {i}"}, "Set") for i in range(13)])
        self.assertEqual(sum(len(c) for c, _ in out), 13)
        self.assertTrue(all(sum(map(sp.embed_size, e)) < 6000 and len(e) <= 10 for _, e in out))

    def test_no_sets_keeps_the_seen_cards(self):
        sc = scenarios.spoiler()
        r = run_bot(sc["script"], [("/sets", lambda req: Resp({"data": []}))] + sc["routes"], sc["env"], sc.get("files"))
        self.assertNotIn("seen.json", r.files)
        self.assertEqual(r.raised, "RuntimeError")

    def test_price_history_that_didnt_load_isnt_replaced(self):
        sc = scenarios.price()
        env = {k: v for k, v in sc["env"].items() if k != "FORCE"}
        now = datetime.now(timezone.utc)
        for hours, saved in ((20, False), (60, True)):
            health = {"bots": {"price": {"last_ok": (now - timedelta(hours=hours)).isoformat()}}}
            r = run_bot(sc["script"], sc["routes"], env, {"bot_health.json": json.dumps(health)})
            if "already checked today (or before 11 AM ET)" in r.stdout:
                self.skipTest("before 11 AM in New York")
            self.assertEqual("price_history/UPDATED" in r.files, saved)

    def test_long_deal_doesnt_repeat_its_first_part(self):
        d = import_bot("deals_bot")
        sent = []

        def post(url, payload, query="", **kw):
            sent.append(payload["content"])
            raise RuntimeError("Discord kept rate-limiting")
        with mock.patch.object(d, "post_in_thread", lambda *a, **k: ("1", False)), mock.patch.object(d, "post_webhook", post), \
             mock.patch.object(d, "DRY_RUN", False), mock.patch.object(d.time, "sleep", lambda s: None):
            d.post_deal({"title": "Long", "body": "\n".join("y" * 100 for _ in range(50))})   # no error: it counts as posted
        self.assertEqual(len(sent), 1)

    def test_chunks_are_never_empty(self):
        self.assertTrue(all(c.strip() for c in import_bot("botkit").chunks("a" * 3800 + "\n" + "b" * 1900)))


class HubAndHealth(unittest.TestCase):
    def test_reminders_without_birthdays(self):
        hub = import_bot("hub_bot")
        env = {"BIRTHDAYS_ICS_URL": "https://calendar.test/x.ics", "REMINDERS": "2027-01-12|Car due"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hub, "ics_events", side_effect=OSError("down")):
            labels = [l for _, l in hub.reminder_items(date(2027, 1, 12))]
        self.assertIn("🔁 Car due", labels)
        self.assertTrue(any("Birthdays couldn't load" in l for l in labels))

    def test_leap_day_and_new_york_day(self):
        hub = import_bot("hub_bot")
        self.assertEqual(hub.dated_items("02-29|Leap", date(2027, 2, 20), 30), [(date(2027, 2, 28), "Leap")])
        self.assertEqual(hub.dated_items("02-29|Leap", date(2028, 2, 20), 30), [(date(2028, 2, 29), "Leap")])
        event = [{"start": "2027-01-03T18:00:00.000Z", "end": "2027-01-06T01:00:00.000Z"}, {"start": "2027-01-06T10:00:00.000", "end": "2027-01-06T20:00:00.000"}]
        with mock.patch.object(hub, "get", lambda url: json.dumps(event).encode()):
            self.assertEqual([len(hub.todays_pogo(date(2027, 1, d))) for d in (5, 6)], [1, 1])

    def test_no_exercise_nudge_without_todays_numbers(self):
        hub = import_bot("hub_bot")
        with mock.patch.object(hub, "HERE", hub.HERE / "tests" / "nowhere"):
            self.assertEqual(hub.quest_lines(date(2027, 1, 2)), [])

    def test_overnight_counts_survive_a_failed_post(self):
        sc = scenarios.hub()
        down = run_bot(sc["script"], [("discord.com", refuse("", 503))] + sc["routes"], sc["env"], sc["files"], extra_files=sc.get("extra_files"))
        kept = down.state("hub_state.json")
        self.assertEqual((kept or json.loads(sc["files"]["hub_state.json"]))["postCounts"], json.loads(sc["files"]["hub_state.json"])["postCounts"])

    def test_health_never_says_normal_while_broken(self):
        now = datetime(2027, 1, 12, 12, tzinfo=timezone.utc)
        ago = lambda h: (now - timedelta(hours=h)).isoformat()
        data = {"since": ago(500), "bots": {"game": {"last_ok": ago(5), "last_error": {"at": ago(0.1), "type": "HTTPError"}}},
                "alerts": {"game:error": {"since": ago(4), "text": "x"}}}
        r = run_bot("healthcheck.py", [("discord.com", serve("scryfall_sets.json"))],
                    {"HEALTH_WEBHOOK_URL": "https://discord.com/api/webhooks/000/test-h", "HEALTH_NOW": now.isoformat()}, {"bot_health.json": json.dumps(data)})
        text = json.dumps([c.json for c in r.posts], ensure_ascii=False)
        self.assertIn("Quest Log", text)
        self.assertNotIn("Back to normal", text)

    def test_corrected_pack_number(self):
        v = import_bot("video_bot")
        state, at = {}, "2027-01-12T17:00:00Z"
        for title in ("Pack Opening #21 | Pack a Day", "Pack Opening #12 | Pack a Day"):
            v.remember_series(state, {"id": "vid", "title": title, "at": at})
        self.assertEqual(state["packs"], {"12": "vid"})


class StateLock(unittest.TestCase):
    def test_no_key_never_starts_the_game_from_nothing(self):
        env = {"GAME_STATE_KEY": ""}
        r = run_bot("state_crypt.py", [], env, {"game_state.enc": "locked"}, delete=["game_state.json"])
        self.assertNotIn("game_state.json", r.files)
        sc = import_bot("state_crypt")
        with mock.patch.dict(os.environ, env), mock.patch.object(sc, "LOCKED", mock.Mock(exists=lambda: True)), \
             mock.patch.object(sc, "PLAIN", mock.Mock(exists=lambda: False)), self.assertRaises(SystemExit):
            sc.unlock()


if __name__ == "__main__":
    unittest.main()
