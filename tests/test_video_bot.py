"""video_bot.py: alerts, the lore and scoreboard cards, YouTube fallback; seal_pack_results.py."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harness import Resp, discord, hook, http_error, import_bot, run_bot

try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None

NOW = datetime.now(timezone.utc)
START = datetime(2027, 1, 1, tzinfo=timezone.utc)
RECENT = max(NOW, START + timedelta(hours=1))   # inside both the alert window and the 2027 series
ROLE = "123456789012345678"
ENV = {"VIDEOS_WEBHOOK_URL": hook("videos"), "VIDEOS_ROLE_ID": ROLE, "YOUTUBE_API_KEY": "test-youtube-key",
       "GAME_STATE_KEY": ""}
PACK1 = "$15 Pull! Marvel MTG Pack #1 | Pack a Day"
GIDEON = "Gideon Jura's Origin: MTG Lore in 2 Minutes | Lore TL;DR"


def pack(n, value, best, price, pulled):
    return {"pack": n, "set": "Marvel", "paid": 3.18, "value": value, "best": best, "best_price": price,
            "box": {"box": 1, "pack_in_box": n, "box_packs": 30, "cost": 95.39, "pulled": pulled}}


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def api(*videos, privacy="public"):
    """videos: (id, title, published)."""
    return lambda req: Resp({"items": [
        {"snippet": {"title": t}, "contentDetails": {"videoId": i, "videoPublishedAt": iso(at)},
         "status": {"privacyStatus": privacy}} for i, t, at in videos]})


def feed(*videos):
    entries = "".join(f"<entry><yt:videoId>{i}</yt:videoId><title>{t}</title><published>{iso(at)}</published></entry>"
                      for i, t, at in videos)
    return lambda req: Resp(f'<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
                            f'xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'.encode(), "text/xml")


def down(req):
    raise http_error(req.full_url, 503)


def run(youtube, state=None, env=ENV, rss=down, results=None, **kw):
    routes = [("googleapis.com", youtube), ("youtube.com/feeds", rss), ("discord.com", kw.pop("disc", discord()))]
    files = {"video_state.json": json.dumps(state)} if state is not None else {}
    return run_bot("video_bot.py", routes, env, files, delete=("pack_results.enc",),
                   extra_files={"pack_results.enc": results} if results else None, **kw)


class Alerts(unittest.TestCase):
    def test_first_run_announces_nothing(self):
        r = run(api(("old1", "Old video", RECENT)))
        self.assertEqual(r.posts, [])
        self.assertEqual(r.state("video_state.json")["seen"], ["old1"])

    def test_new_video_pings_only_the_role_once(self):
        r = run(api(("new1", "A new video", RECENT)), {"seen": []})
        self.assertEqual(len(r.posts), 1)
        self.assertIn(f"<@&{ROLE}> **A new video**", r.posts[0].json["content"])
        self.assertIn("watch?v=new1", r.posts[0].json["content"])
        self.assertEqual(r.posts[0].json["allowed_mentions"], {"roles": [ROLE]})
        again = run(api(("new1", "A new video", RECENT)), r.state("video_state.json"))
        self.assertEqual(again.posts, [])

    def test_no_role_no_ping(self):
        r = run(api(("new1", "A new video", RECENT)), {"seen": []}, {**ENV, "VIDEOS_ROLE_ID": ""})
        self.assertNotIn("<@", r.posts[0].json["content"])
        self.assertEqual(r.posts[0].json["allowed_mentions"], {"parse": []})

    def test_old_and_private_videos_are_not_announced(self):
        self.assertEqual(run(api(("v", "Back again", NOW - timedelta(days=30))), {"seen": []}).posts, [])
        self.assertEqual(run(api(("v", "Secret", RECENT), privacy="private"), {"seen": []}).posts, [])

    def test_feed_is_the_fallback(self):
        r = run(down, {"seen": []}, rss=feed(("new1", "From the feed", RECENT)))
        self.assertIn("From the feed", r.posts[0].json["content"])

    def test_both_sources_down_is_recorded_not_raised(self):
        r = run(down, {"seen": []})
        self.assertEqual((r.raised, r.posts), ("", []))
        self.assertIn("last_error", r.state("bot_health.json")["bots"]["videos"])
        self.assertNotIn("test-youtube-key", r.stdout)

    def test_failed_post_is_tried_again(self):
        r = run(api(("new1", "A new video", RECENT)), {"seen": []}, disc=down)
        self.assertNotIn("video_state.json", r.files)

    def test_no_webhook_does_nothing(self):
        r = run(api(("new1", "A new video", RECENT)), env={**ENV, "VIDEOS_WEBHOOK_URL": ""})
        self.assertEqual(r.calls, [])

    def test_dry_run_posts_and_saves_nothing(self):
        r = run(api(("new1", "A new video", RECENT)), {"seen": []}, dry=True)
        self.assertEqual((r.posts, r.files), ([], {}))
        self.assertIn("WOULD POST", r.stdout)


class LoreCard(unittest.TestCase):
    SEEN = {"seen": ["g", "j"], "lore": [{"id": "g", "title": GIDEON}],
            "cards": {"lore1": {"id": "card-1", "payload": {}}}}

    def test_new_lore_video_edits_the_card(self):
        r = run(api(("j", "Jace Beleren's Origin: MTG Lore in 2 Minutes | Lore TL;DR", RECENT)), self.SEEN)
        self.assertEqual([c.method for c in r.posts], ["PATCH"])
        self.assertTrue(r.posts[0].url.endswith("/messages/card-1"))
        self.assertEqual(r.posts[0].json["embeds"][0]["description"],
                         "1. [Gideon Jura's Origin](https://youtu.be/g)\n2. [Jace Beleren's Origin](https://youtu.be/j)")

    def test_unchanged_card_is_left_alone(self):
        first = run(api(("g", GIDEON, RECENT)), {"seen": ["g"]})
        self.assertEqual(len(first.posts), 1)
        self.assertEqual(run(api(("g", GIDEON, RECENT)), first.state("video_state.json")).posts, [])

    def test_reupload_replaces_the_old_link(self):
        r = run(api(("g2", GIDEON, RECENT)), {**self.SEEN, "seen": ["g", "g2"]})
        self.assertEqual([v["id"] for v in r.state("video_state.json")["lore"]], ["g2"])

    def test_long_list_continues_on_another_card(self):
        bot = import_bot("video_bot")
        lore = [{"id": f"id{n:09d}", "title": f"Battle for Zendikar, Part {n}: Something long happens here | Lore TL;DR"}
                for n in range(85)]
        cards = bot.lore_payloads(lore)
        self.assertEqual(len(cards), 3)
        self.assertTrue(all(len(c["embeds"][0]["description"]) <= 4096 for c in cards))
        self.assertTrue(cards[2]["embeds"][0]["description"].startswith("71. "))


@unittest.skipIf(Fernet is None, "needs the cryptography package")
class Scoreboard(unittest.TestCase):
    def setUp(self):
        self.key = Fernet.generate_key().decode()

    def seal(self, packs):
        return Fernet(self.key.encode()).encrypt(json.dumps(packs).encode())

    def test_counts_only_packs_that_aired(self):
        results = self.seal({"1": pack(1, 17.36, "Hammer", 15.68, 17.36), "2": pack(2, 99.0, "Unaired card", 99.0, 116.36)})
        r = run(api(("p1", PACK1, RECENT)), {"seen": ["p1"]}, {**ENV, "GAME_STATE_KEY": self.key}, results=results)
        self.assertEqual(len(r.posts), 1)
        text = json.dumps(r.posts[0].json, ensure_ascii=False)
        for part in ('"value": "1"', "$3.18", "$17.36", "Up $14.18", "Hammer ($15.68, pack 1)", "pack 1 of 30"):
            self.assertIn(part, text)
        self.assertNotIn("Unaired card", text + r.stdout + json.dumps(r.files))

    def test_old_series_numbers_are_ignored(self):
        old = datetime(2025, 6, 1, tzinfo=timezone.utc)
        r = run(api(("p1", PACK1, old)), {"seen": ["p1"]}, {**ENV, "GAME_STATE_KEY": self.key},
                results=self.seal({"1": pack(1, 1, "X", 1, 1)}))
        self.assertEqual(r.posts, [])

    def test_no_key_no_scoreboard(self):
        self.assertEqual(run(api(("p1", PACK1, RECENT)), {"seen": ["p1"]}, results=b"sealed").posts, [])


class Seal(unittest.TestCase):
    def test_reads_finished_packs_and_skips_tests(self):
        seal = import_bot("seal_pack_results")
        cut = {"value": 17.3600001, "paid": 3.18, "box": {"short": "STAR TREK", "box": 1, "pack_in_box": 1, "box_packs": 30,
                                                          "cost": 95.39, "pulled": 17.36, "left": 78.03, "missing": []}}
        cue = 'Best card: Mjölnir, Hammer of Thor $15.68  -> say the pun here\n'
        with tempfile.TemporaryDirectory() as root:
            for name in ("pad001", "pad002", "pad901"):
                (Path(root) / name).mkdir()
                (Path(root) / name / "cue_sheet.txt").write_text(cue, encoding="utf-8")
                if name != "pad002":
                    (Path(root) / name / "cut.json").write_text(json.dumps(cut), encoding="utf-8")
            packs = seal.collect(root)
        self.assertEqual(list(packs), ["1"])
        self.assertEqual((packs["1"]["best"], packs["1"]["best_price"], packs["1"]["set"], packs["1"]["value"]),
                         ("Mjölnir, Hammer of Thor", 15.68, "Star Trek", 17.36))


if __name__ == "__main__":
    unittest.main()
