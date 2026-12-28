"""game_bot.py: Tim's Day database copy (mailbox.enc) read together with the mailbox calendar."""
import json
import os
import unittest
import urllib.error
from datetime import datetime, timedelta
from unittest import mock

from harness import import_bot

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover
    Fernet = None
try:
    import icalendar  # noqa: F401
    import recurring_ical_events  # noqa: F401
    HAVE_ICAL = True
except ImportError:  # pragma: no cover
    HAVE_ICAL = False

ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:cal-stats-1@google.com
SUMMARY:STATS
DTSTART;VALUE=DATE:20261210
DTEND;VALUE=DATE:20261211
DESCRIPTION:{"cal": 1800\\, "protein": 150}
END:VEVENT
BEGIN:VEVENT
UID:cal-spend-1@google.com
SUMMARY:SPEND
DTSTART;VALUE=DATE:20261211
DTEND;VALUE=DATE:20261212
DESCRIPTION:{"amount": 20\\, "note": "Foundations box"}
END:VEVENT
END:VCALENDAR
"""

ITEMS = [
    {"id": "db1", "type": "STATS", "date": "2026-12-12", "desc": {"cal": 1900, "protein": 141}},
    {"id": "db2", "type": "DONE", "date": "2026-12-12", "desc": "{\"workout\": \"B\", \"quest_q1\": true}"},
    {"id": "cal-spend-1", "uid": "cal-spend-1@google.com", "type": "SPEND", "date": "2026-12-11",
     "desc": {"amount": 20, "note": "Foundations box"}},   # copied from the calendar: same UID, counts once
    {"id": "db3", "type": "MEALPLAN", "date": "2026-12-13", "desc": "## Week\n- Sun: soup"},
    {"id": "db4", "type": "NOPE", "date": "2026-12-13", "desc": {}},
    {"id": "db5", "type": "STATS", "date": "not a date", "desc": {}},
    {"id": "db6", "type": "DONE", "date": "2026-12-12", "desc": {"activity": True}, "deleted": True},
]
TOMBSTONE = {"id": "cal-stats-1", "uid": "cal-stats-1", "type": "STATS", "date": "2026-12-10", "deleted": True}


def fresh_bot():
    gb = import_bot("game_bot")
    gb._CALS.clear()
    gb.MAILBOX_INFO.update(found=False, synced=None, items=0, sheet=None)
    return gb


@unittest.skipUnless(HAVE_ICAL, "icalendar / recurring_ical_events aren't installed")
class MailboxMerge(unittest.TestCase):
    def test_database_events_join_the_calendar(self):
        gb = fresh_bot()
        env = {"GAME_TEST_MAILBOX": json.dumps({"synced_at": "2026-12-13T12:30:00", "items": ITEMS})}
        with mock.patch.dict(os.environ, env), mock.patch.object(gb, "get", return_value=ICS):
            stats, plans, moves, flags = gb.read_mailbox("https://cal.test/x.ics", gb.date(2026, 12, 1))
        self.assertEqual(stats["2026-12-10"]["cal"], 1800)          # from the calendar
        self.assertEqual(stats["2026-12-12"]["protein"], 141)       # from the database
        self.assertEqual(flags["2026-12-12"], {"workout": "B"})            # the deleted DONE doesn't count
        self.assertEqual(plans["2026-12-13"], "## Week\n- Sun: soup")
        self.assertEqual(len({m["id"] for m in moves}), 1)          # same UID in both: one spend
        self.assertTrue(gb.MAILBOX_INFO["found"])
        self.assertEqual(gb.MAILBOX_INFO["synced"].hour, 12)
        state = {}
        gb.apply_moves(state, moves, gb.date(2026, 12, 13))
        self.assertEqual(sum(e["amount"] for e in state["ledger"].values()), -20)

    def test_deleted_entry_hides_a_calendar_event(self):
        gb = fresh_bot()
        env = {"GAME_TEST_MAILBOX": json.dumps({"synced_at": "2026-12-13T12:30:00", "items": ITEMS + [TOMBSTONE]})}
        with mock.patch.dict(os.environ, env), mock.patch.object(gb, "get", return_value=ICS):
            stats, _, moves, _ = gb.read_mailbox("https://cal.test/x.ics", gb.date(2026, 12, 1))
        self.assertNotIn("2026-12-10", stats)
        self.assertEqual(len(moves), 1)

    def test_no_file_yet_means_calendar_only(self):
        gb = fresh_bot()
        with mock.patch.dict(os.environ, {"GAME_TEST_MAILBOX": "null"}), mock.patch.object(gb, "get", return_value=ICS):
            stats, _, _, _ = gb.read_mailbox("https://cal.test/x.ics", gb.date(2026, 12, 1))
        self.assertEqual(list(stats), ["2026-12-10"])
        self.assertFalse(gb.MAILBOX_INFO["found"])
        self.assertIsNone(gb.mailbox_fresh())


@unittest.skipIf(Fernet is None, "the cryptography package isn't installed")
class MailboxFile(unittest.TestCase):
    def setUp(self):
        self.key = Fernet.generate_key().decode()
        self.env = mock.patch.dict(os.environ, {"GAME_STATE_KEY": self.key, "MAILBOX_URL": "https://raw.test/mailbox.enc"})
        self.env.start()
        os.environ.pop("GAME_TEST_MAILBOX", None)

    def tearDown(self):
        self.env.stop()

    def test_decrypts_with_the_game_key(self):
        gb = fresh_bot()
        blob = Fernet(self.key.encode()).encrypt(json.dumps({"synced_at": "2026-12-13T17:30:00Z", "items": ITEMS[:2]}).encode())
        with mock.patch.object(gb, "get_bytes", return_value=blob) as g:
            items, synced = gb.read_mailbox_file()
        self.assertEqual([i["id"] for i in items], ["db1", "db2"])
        self.assertEqual(synced.utcoffset(), timedelta(hours=-5))   # converted to New York time
        self.assertTrue(g.call_args[0][0].startswith("https://raw.test/mailbox.enc?t="))

    def test_404_is_no_file_yet(self):
        gb = fresh_bot()
        err = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        with mock.patch.object(gb, "get_bytes", side_effect=err):
            self.assertEqual(gb.read_mailbox_file(), (None, None))

    def test_other_failures_raise(self):
        gb = fresh_bot()
        err = urllib.error.HTTPError("u", 500, "Oops", {}, None)
        with mock.patch.object(gb, "get_bytes", side_effect=err), self.assertRaises(urllib.error.HTTPError):
            gb.read_mailbox_file()
        with mock.patch.object(gb, "get_bytes", return_value=b"not encrypted"), self.assertRaises(Exception):
            gb.read_mailbox_file()


class SheetMerge(unittest.TestCase):
    """Entries from the Google Sheet on top of mailbox.enc."""
    def setUp(self):
        self.gb = fresh_bot()
        self.t = datetime(2026, 12, 20, 12, 0, tzinfo=self.gb.ET)

    def row(self, id, at, **kw):
        return dict({"id": id, "type": "DONE", "date": "2026-12-20", "desc": "{}", "at": at}, **kw)

    def test_newer_copy_wins_and_new_entries_are_added(self):
        old = [self.row("a", "", desc="old"), self.row("b", "", desc="old")]
        rows = {"a": self.row("a", "2026-12-20T18:00:00.000Z", desc="new"),    # changed after mailbox.enc was made
                "b": self.row("b", "2026-12-20T10:00:00.000Z", desc="stale"),
                "c": self.row("c", "2026-12-20T10:00:00.000Z", desc="added")}
        items, synced = self.gb.merge_sheet(old, self.t, (rows, self.t - timedelta(hours=1)))
        self.assertEqual({i["id"]: i["desc"] for i in items}, {"a": "new", "b": "old", "c": "added"})
        self.assertEqual(synced, self.t)

    def test_sheet_takes_over_once_its_copy_is_newer(self):
        items, synced = self.gb.merge_sheet([self.row("b", "", desc="old")], self.t,
                                            ({"b": self.row("b", "", desc="sheet")}, self.t + timedelta(hours=1)))
        self.assertEqual(items[0]["desc"], "sheet")
        self.assertEqual(synced, self.t + timedelta(hours=1))

    def test_last_row_for_an_entry_counts_and_junk_is_skipped(self):
        rows = [json.dumps(self.row("a", "", desc="1")), "junk", json.dumps(self.row("a", "", desc="2"))]
        with mock.patch.dict(os.environ, {"GAME_TEST_SHEET": json.dumps({"rows": rows, "synced": "2026-12-20T17:00:00.000Z"})}):
            items, synced = self.gb.read_sheet()
        self.assertEqual(items["a"]["desc"], "2")
        self.assertEqual(synced, self.t)

    def test_not_linked_changes_nothing(self):
        with mock.patch.object(self.gb, "sheet_link", return_value=None):
            self.assertIsNone(self.gb.read_sheet())

    def test_failure_raises_without_the_address(self):
        with mock.patch.object(self.gb, "open_url", side_effect=urllib.error.URLError("https://secret.test/x")), \
                mock.patch.object(self.gb.time, "sleep"), self.assertRaises(self.gb.SheetError) as e:
            self.gb.sheet_call(("https://secret.test/x", "k"))
        self.assertNotIn("secret", str(e.exception))


class Freshness(unittest.TestCase):
    def test_settle_day_waits_while_stale(self):
        gb = fresh_bot()
        now = datetime(2026, 12, 14, 9, 0, tzinfo=gb.ET)
        today = now.date()
        self.assertEqual(gb.settle_day(today, now, None), today)
        self.assertEqual(gb.settle_day(today, now, now - timedelta(hours=2)), today)
        self.assertEqual(gb.settle_day(today, now, now - timedelta(hours=30)), today - timedelta(days=1))

    def test_quest_fails_only_once_taps_are_synced_past_the_deadline(self):
        gb = fresh_bot()
        q = {"q1": {"date": "2026-12-13", "title": "Row 10 min", "note": "", "reward": 5, "penalty": 2, "xp": 30,
                    "reveal": "08:00", "due": "2026-12-13T12:00"}}
        now = datetime(2026, 12, 13, 13, 0, tzinfo=gb.ET)
        due = datetime(2026, 12, 13, 12, 0, tzinfo=gb.ET)
        st = {"xp": 0, "system": {"revealed": ["q1"]}}
        gb.system_quests(st, q, set(), now, fresh=due - timedelta(minutes=10))
        self.assertNotIn("q1", st["system"]["quests"])               # copy is older than the deadline: wait
        gb.system_quests(st, q, {"q1"}, now + timedelta(hours=1), fresh=due + timedelta(minutes=40))
        self.assertEqual(st["system"]["quests"]["q1"]["result"], "won")   # tap arrived with the next sync
        st = {"xp": 0, "system": {"revealed": ["q1"]}}
        gb.system_quests(st, q, set(), now, fresh=due + timedelta(minutes=5))
        self.assertEqual(st["system"]["quests"]["q1"]["result"], "failed")
        st = {"xp": 0, "system": {"revealed": ["q1"]}}
        gb.system_quests(st, q, set(), now)                            # calendar only: as before
        self.assertEqual(st["system"]["quests"]["q1"]["result"], "failed")


if __name__ == "__main__":
    unittest.main()
