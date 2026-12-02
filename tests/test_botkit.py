"""botkit: secret scrubbing, Discord helpers and state files."""
import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from harness import Resp, discord, http_error, import_bot

bk = import_bot("botkit")


class Redaction(unittest.TestCase):
    ENV = {"FAKE_WEBHOOK_URL": "https://discord.com/api/webhooks/123/fake-token-abc",
           "TODAY_ICS_URLS": "https://cal.test/private/aaaa1111/basic.ics  https://cal.test/private/bbbb2222/basic.ics",
           "PSN_NPSSO": "npsso-fake-value-1234"}

    def logged(self, *args):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.ENV), contextlib.redirect_stdout(out):
            bk.log(*args)
        return out.getvalue()

    def test_secret_values_hidden(self):
        out = self.logged("unknown url type: 'https://cal.test/private/bbbb2222/basic.ics'")
        self.assertNotIn("bbbb2222", out)     # one URL out of a multi-URL secret
        out = self.logged("to https://discord.com/api/webhooks/123/fake-token-abc?wait=true", "npsso-fake-value-1234")
        self.assertNotIn("fake-token", out)
        self.assertNotIn("npsso-fake", out)

    def test_any_webhook_shaped_url_hidden(self):
        self.assertNotIn("zzz", self.logged("https://discordapp.com/api/webhooks/999/zzz"))

    def test_plain_text_untouched(self):
        self.assertEqual(self.logged("posted", 3, "cards"), "posted 3 cards\n")


class Webhooks(unittest.TestCase):
    def fake_web(self, handler):
        self.calls = []

        def urlopen(req, timeout=None):
            self.calls.append(req)
            return handler(req)
        return mock.patch.object(urllib.request, "urlopen", urlopen)

    def test_post_returns_reply_or_none(self):
        with self.fake_web(discord()):
            self.assertIsNone(bk.post_webhook("https://discord.com/api/webhooks/1/x", {"content": "hi"}))
            self.assertEqual(bk.post_webhook("https://discord.com/api/webhooks/1/x", {"content": "hi"}, "?wait=true")["id"],
                             "msg-2")

    def test_rate_limit_retry_only_when_asked(self):
        with self.fake_web(discord(rate_limit_first=True)), mock.patch("time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                bk.post_webhook("https://discord.com/api/webhooks/1/x", {})
        with self.fake_web(discord(rate_limit_first=True)), mock.patch("time.sleep"):
            bk.post_webhook("https://discord.com/api/webhooks/1/x", {}, rate_limit_retries=5)
            self.assertEqual(len(self.calls), 2)

    def test_thread_fallback(self):
        tmp = Path(tempfile.mkdtemp()) / "thread.txt"
        with self.fake_web(discord(thread_gone=True)), contextlib.redirect_stdout(io.StringIO()):
            tid, started = bk.post_in_thread("https://discord.com/api/webhooks/1/x", {"content": "a"}, tmp, "111",
                                             new_thread={"name": "Finds", "tags": ["9"]})
        self.assertEqual((tid, started), ("new-thread-1", True))
        self.assertEqual(tmp.read_text(), "new-thread-1\n")
        self.assertEqual(json.loads(self.calls[1].data)["thread_name"], "Finds")

    def test_rate_limit_or_outage_never_starts_a_thread(self):
        for code in (429, 500, 502, 503):
            with self.subTest(code=code):
                tmp = Path(tempfile.mkdtemp()) / "thread.txt"
                tmp.write_text("111\n")

                def busy(req, code=code):
                    raise http_error(req.full_url, code, b'{"retry_after": 1}')
                with self.fake_web(busy):
                    with self.assertRaises(urllib.error.HTTPError):
                        bk.post_in_thread("https://discord.com/api/webhooks/1/x", {}, tmp, "",
                                          new_thread={"name": "Finds", "tags": []})
                self.assertEqual(len(self.calls), 1)          # no second "start a thread" request
                self.assertEqual(tmp.read_text(), "111\n")    # saved thread id untouched

    def test_archived_or_locked_thread_starts_a_new_one(self):
        for code, body in ((403, b"{}"), (400, b'{"code": 50083}'), (400, b'{"code": 160005}')):
            with self.subTest(code=code, body=body):
                self.assertTrue(bk.thread_unusable(http_error("u", code, body)))
        self.assertFalse(bk.thread_unusable(http_error("u", 400, b'{"code": 50035}')))  # bad payload: not a thread problem
        self.assertFalse(bk.thread_unusable(http_error("u", 404, b'{"code": 10015}')))  # the webhook itself is gone

    def test_thread_without_fallback_raises(self):
        tmp = Path(tempfile.mkdtemp()) / "none.txt"
        with self.fake_web(discord(thread_gone=True)):
            with self.assertRaises(urllib.error.HTTPError):
                bk.post_in_thread("https://discord.com/api/webhooks/1/x", {}, tmp, "111")

    def test_chunks_stay_under_discord_limit(self):
        parts = bk.chunks("line\n" * 1000 + "x" * 5000)
        self.assertTrue(all(len(p) <= 1901 for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), ("line" * 1000) + "x" * 5000)  # nothing lost, in order

    def test_chunks_keep_order_around_a_very_long_line(self):
        # used to emit a line over 1900 characters before the text that came ahead of it
        parts = bk.chunks("intro\n" + "x" * 2500 + "\noutro")
        self.assertTrue(parts[0].startswith("intro"))
        self.assertEqual("".join(parts).replace("\n", ""), "intro" + "x" * 2500 + "outro")
        self.assertTrue(all(len(p) <= 1901 for p in parts))


class StateFiles(unittest.TestCase):
    def test_formats_match_the_bots(self):
        path = Path(tempfile.mkdtemp()) / "s.json"
        self.assertEqual(bk.load_json(path, []), [])
        bk.save_json(path, {"b": 1, "a": [1]}, sort_keys=True, newline=False)
        self.assertEqual(path.read_text(), '{\n "a": [\n  1\n ],\n "b": 1\n}')
        bk.save_json(path, ["x"], indent=0, newline=False)
        self.assertEqual(path.read_text(), '[\n"x"\n]')
        self.assertEqual(bk.load_json(path, None), ["x"])


class Retries(unittest.TestCase):
    def test_get_json_retry_404_and_server_errors(self):
        responses = [http_error("u", 503), Resp({"ok": 1})]

        def urlopen(req, timeout=None):
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(urllib.request, "urlopen", urlopen), mock.patch("time.sleep"):
            self.assertEqual(bk.get_json_retry("https://api.test/x"), {"ok": 1})
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(http_error("u", 404))):
            empty = bk.get_json_retry("https://api.test/x", not_found={"data": []})
            empty["data"].append(1)
            self.assertEqual(bk.get_json_retry("https://api.test/x", not_found={"data": []}), {"data": []})


if __name__ == "__main__":
    unittest.main()
