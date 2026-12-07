"""healthcheck.py: limits, once-per-problem alerts, and heartbeats from the bots."""
import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest import mock

import scenarios
from harness import Resp, import_bot, run_bot

HC = import_bot("healthcheck")


def at(ts):
    return datetime.fromisoformat(ts)


class Rules(unittest.TestCase):
    def test_grace_period_from_first_check(self):
        # tracking began after today's 7:30 ET deadline, so even #today isn't due yet
        self.assertEqual(HC.problems({"since": "2026-12-01T12:45:00+00:00"}, at("2026-12-01T14:00:00+00:00")), {})

    def test_stale_check_and_quiet_bot(self):
        data = {"since": "2026-11-01T00:00:00+00:00", "bots": {
            "arena": {"last_ok": "2026-12-01T15:20:00+00:00", "last_post": "2026-11-30T08:00:00+00:00",
                      "last_skip": {"at": "2026-12-01T15:25:00+00:00", "reason": "webhook not set"}},
            "spoilers": {"last_ok": "2026-12-01T12:00:00+00:00",
                         "last_error": {"at": "2026-12-01T15:00:00+00:00", "type": "URLError"}}}}
        found = HC.problems(data, at("2026-12-01T15:30:00+00:00"))
        self.assertIn("nothing posted in 32 h", found["arena:post"])
        self.assertIn("last skip: webhook not set", found["arena:post"])
        self.assertIn("last error: URLError", found["spoilers:ok"])
        self.assertNotIn("arena:ok", found)

    def test_game_error_alerts_on_the_first_failed_run(self):
        data = {"since": "2026-11-01T00:00:00+00:00", "bots": {"game": {
            "last_ok": "2026-12-01T15:00:00+00:00", "last_error": {"at": "2026-12-01T15:15:00+00:00", "type": "KeyError"}}}}
        found = HC.problems(data, at("2026-12-01T15:20:00+00:00"))
        self.assertIn("the last run failed", found["game:error"])
        self.assertIn("KeyError", found["game:error"])
        data["bots"]["game"]["last_ok"] = "2026-12-01T15:30:00+00:00"   # the next run worked: the alert clears
        self.assertNotIn("game:error", HC.problems(data, at("2026-12-01T15:35:00+00:00")))

    def test_price_error_alerts_right_away(self):
        data = {"since": "2026-11-01T00:00:00+00:00", "bots": {"price": {
            "last_ok": "2026-12-04T16:01:00+00:00", "last_error": {"at": "2026-12-05T16:01:06+00:00", "type": "ValueError"}}}}
        found = HC.problems(data, at("2026-12-05T16:15:00+00:00"))   # 11:15 ET, before the 13:00 deadline
        self.assertIn("ValueError", found["price:error"])

    def test_deals_quiet_queue_is_not_a_problem(self):
        # the Drive queue only gets a file when there's a deal: weeks without a post are normal
        data = {"since": "2026-11-01T00:00:00+00:00", "bots": {"deals": {
            "last_ok": "2026-12-07T13:45:27+00:00", "last_post": "2026-11-18T23:45:00+00:00"}}}
        self.assertEqual({k for k in HC.problems(data, at("2026-12-07T14:00:00+00:00")) if k.startswith("deals")}, set())
        # but it still alerts when the bot itself stops checking
        self.assertIn("deals:ok", HC.problems(data, at("2026-12-07T16:00:00+00:00")))

    def test_mtgcompare_allows_half_a_day(self):
        data = {"since": "2026-11-01T00:00:00+00:00", "bots": {"mtgcompare": {"last_ok": "2026-12-01T12:05:00+00:00"}}}
        self.assertNotIn("mtgcompare:ok", HC.problems(data, at("2026-12-01T23:30:00+00:00")))
        self.assertIn("mtgcompare:ok", HC.problems(data, at("2026-12-02T02:30:00+00:00")))

    def test_today_due_by_730_et(self):
        data = {"since": "2026-11-29T00:00:00+00:00", "bots": {"today": {"last_post": "2026-11-30T11:30:00+00:00"}}}
        self.assertNotIn("today:daily", HC.problems(data, at("2026-12-01T12:00:00+00:00")))   # 7:00 ET
        self.assertIn("today:daily", HC.problems(data, at("2026-12-01T12:45:00+00:00")))      # 7:45 ET
        data["bots"]["today"]["last_post"] = "2026-12-01T12:50:00+00:00"
        self.assertNotIn("today:daily", HC.problems(data, at("2026-12-01T13:00:00+00:00")))


class Alerts(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.file = self.dir / "health.json"
        self.file.write_text(json.dumps({"since": "2026-11-01T00:00:00+00:00"}))
        self.sent = []

    def check(self, now, webhook="https://discord.com/api/webhooks/000/test-health"):
        def fake(req, timeout=None):
            self.sent.append(json.loads(req.data))
            return Resp(b"", status=204)
        env = {"HEALTH_FILE": str(self.file), "HEALTH_NOW": now, "HEALTH_WEBHOOK_URL": webhook,
               "GITHUB_RUN_ID": "42", "GITHUB_REPOSITORY": "owner/repo", "DRY_RUN": ""}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(urllib.request, "urlopen", fake), \
                contextlib.redirect_stdout(out):
            HC.main()
        return out.getvalue()

    def test_alert_once_then_back_to_normal(self):
        out = self.check("2026-12-01T15:00:00+00:00")
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["username"], "Bot Health")
        self.assertEqual(msg["allowed_mentions"], {"parse": []})
        self.assertLessEqual(len(msg["content"]), 2000)
        self.assertIn("actions/runs/42", msg["content"])
        self.assertNotIn("test-health", out)                    # webhook never printed

        self.check("2026-12-01T15:15:00+00:00")
        self.assertEqual(len(self.sent), 1)                     # same problems: nothing new

        data = json.loads(self.file.read_text())
        data.setdefault("bots", {})["spoilers"] = {"last_ok": "2026-12-01T15:20:00+00:00"}
        self.file.write_text(json.dumps(data))
        self.check("2026-12-01T15:30:00+00:00")
        self.assertIn("Back to normal:** MTG spoilers", self.sent[-1]["content"])

    def test_no_webhook_keeps_alert_pending(self):
        out = self.check("2026-12-01T15:00:00+00:00", webhook="")
        self.assertIn("not set; not alerting", out)
        self.assertNotIn("alerts", json.loads(self.file.read_text()))


class Heartbeats(unittest.TestCase):
    def test_offline_bots_record_errors_by_type_only(self):
        for name in ("spoiler", "deals", "arena", "pogo", "free_games", "price"):
            with self.subTest(bot=name):
                sc = getattr(scenarios, name)()
                r = run_bot(sc["script"], [], sc["env"], sc.get("files"), sc.get("delete", ()))  # no routes: offline
                beats = r.state("bot_health.json")["bots"]
                rec = next(iter(beats.values()))
                self.assertEqual(rec["last_error"]["type"], "URLError")
                self.assertNotIn("no fixture", r.files["bot_health.json"])   # messages never stored

    def test_partial_sources_down_records_skip(self):
        sc = scenarios.rss()
        r = run_bot(sc["script"], [], sc["env"], sc["files"])
        rec = r.state("bot_health.json")["bots"]["rss"]
        self.assertNotIn("last_ok", rec)
        self.assertIn("fetch/parse error (URLError)", rec["last_skip"]["reason"])

    def test_successful_runs_record_ok_and_posts(self):
        for name, bot in (("free_games", "free_games"), ("mtgcompare", "mtgcompare"), ("hub", "today")):
            with self.subTest(bot=name):
                sc = getattr(scenarios, name)()
                r = run_bot(sc["script"], sc["routes"], sc["env"], sc.get("files"), sc.get("delete", ()))
                rec = r.state("bot_health.json")["bots"][bot]
                self.assertIn("last_ok", rec)
                self.assertGreater(rec["last_post_count"], 0)
                self.assertGreaterEqual(rec["posts_total"], rec["last_post_count"])   # running count for #today


if __name__ == "__main__":
    unittest.main()
