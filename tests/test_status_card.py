"""status_card.py: one card, edited in place, rebuilt from bot_health.json."""
import json
import unittest

from harness import discord, hook, http_error, run_bot

HEALTH = {"since": "2026-11-01T00:00:00+00:00",
          "bots": {"spoilers": {"last_ok": "2026-12-05T16:00:32+00:00", "last_post": "2026-12-04T18:30:28+00:00"},
                   "price": {"last_ok": "2026-12-04T16:01:00+00:00"}},
          "alerts": {"price:error": {"since": "2026-12-05T16:15:00+00:00",
                                     "text": "**Price alerts**: the last run failed (last error: ValueError)"}}}
ENV = {"STATUS_WEBHOOK_URL": hook("status")}


def run(health=HEALTH, routes=None, env=ENV):
    return run_bot("status_card.py", routes or [("discord.com", discord())], env,
                   {"bot_health.json": json.dumps(health)})


class StatusCard(unittest.TestCase):
    def test_first_run_posts_and_saves_the_message_id(self):
        r = run()
        self.assertEqual([c.method for c in r.posts], ["POST"])
        self.assertIn("wait=true", r.posts[0].url)
        embed = r.posts[0].json["embeds"][0]
        self.assertIn("✅ **MTG spoilers**: checked <t:", embed["description"])
        self.assertIn("⚠️ **Price alerts**", embed["description"])
        self.assertIn("ValueError", embed["fields"][0]["value"])
        self.assertEqual(r.posts[0].json["allowed_mentions"], {"parse": []})
        self.assertEqual(r.state("bot_health.json")["status_card"], {"id": "msg-1"})
        self.assertNotIn("test-status", r.stdout)                 # webhook never printed

    def test_later_runs_edit_the_same_message(self):
        r = run({**HEALTH, "status_card": {"id": "card-7"}})
        self.assertEqual([c.method for c in r.posts], ["PATCH"])
        self.assertTrue(r.posts[0].url.endswith("/messages/card-7"))
        self.assertNotIn("bot_health.json", r.files)              # nothing to save

    def test_deleted_card_is_posted_again(self):
        stub = discord()
        def handler(req):
            if req.get_method() == "PATCH":
                raise http_error(req.full_url, 404)
            return stub(req)
        r = run({**HEALTH, "status_card": {"id": "gone"}}, routes=[("discord.com", handler)])
        self.assertEqual([c.method for c in r.posts], ["PATCH", "POST"])
        self.assertEqual(r.state("bot_health.json")["status_card"]["id"], "msg-1")

    def test_forum_channel_gets_its_own_thread(self):
        stub = discord()
        def handler(req):
            if req.get_method() == "POST" and b"thread_name" not in (req.data or b""):
                raise http_error(req.full_url, 400)
            return stub(req)
        r = run(routes=[("discord.com", handler)])
        self.assertEqual(r.state("bot_health.json")["status_card"], {"id": "msg-1", "thread": "new-thread-1"})
        r2 = run({**HEALTH, "status_card": {"id": "msg-1", "thread": "new-thread-1"}})
        self.assertIn("/messages/msg-1?thread_id=new-thread-1", r2.posts[0].url)

    def test_no_webhook_no_card(self):
        r = run(env={})
        self.assertEqual(r.calls, [])
        self.assertIn("STATUS_WEBHOOK_URL not set", r.stdout)

    def test_discord_outage_never_fails_the_workflow(self):
        def down(req):
            raise http_error(req.full_url, 503)
        r = run(routes=[("discord.com", down)])
        self.assertEqual(r.raised, "")
        self.assertIn("Status card error: HTTPError", r.stdout)
        self.assertNotIn("status_card", r.state("bot_health.json") or {})


if __name__ == "__main__":
    unittest.main()
