"""state_crypt.py: game_state.json is only ever committed encrypted."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import REPO

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover
    Fernet = None

BLANK = "\n\n"   # ends the STATE_FILES block in spoilers.yml
STATE = {"xp": 1234, "weightLog": {"2026-11-30": 200.0}, "recovery": {"2026-11-30": {"rhr": 60}},
         "ledger": {"day:2026-11-30": {"amount": 3}}}


@unittest.skipIf(Fernet is None, "the cryptography package isn't installed")
class StateCrypt(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        shutil.copy(REPO / "state_crypt.py", self.dir)
        self.key = Fernet.generate_key().decode()

    def run_cmd(self, *args, key=None):
        env = {k: v for k, v in os.environ.items() if k != "GAME_STATE_KEY"}
        if key is not None:
            env["GAME_STATE_KEY"] = key
        r = subprocess.run([sys.executable, "state_crypt.py", *args], cwd=self.dir, env=env,
                           capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    def write_plain(self, data=STATE):
        (self.dir / "game_state.json").write_text(json.dumps(data, indent=1) + "\n")

    def test_first_locked_run_migrates_the_plain_file(self):
        self.write_plain()
        code, out = self.run_cmd("unlock", key=self.key)
        self.assertEqual(code, 0)
        self.assertIn("No game_state.enc yet", out)
        code, out = self.run_cmd("lock", key=self.key)
        self.assertEqual(code, 0)
        enc = (self.dir / "game_state.enc").read_bytes()
        for secret in (b"weightLog", b"200.0", b"rhr", b"ledger"):
            self.assertNotIn(secret, enc)
        self.assertNotIn(self.key, out)

    def test_round_trip(self):
        self.write_plain()
        self.run_cmd("lock", key=self.key)
        (self.dir / "game_state.json").unlink()
        code, _ = self.run_cmd("unlock", key=self.key)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.dir / "game_state.json").read_text()), STATE)
        code, out = self.run_cmd("show", key=self.key)
        self.assertEqual(json.loads(out), STATE)

    def test_unchanged_state_keeps_the_file(self):
        self.write_plain()
        self.run_cmd("lock", key=self.key)
        before = (self.dir / "game_state.enc").read_bytes()
        code, out = self.run_cmd("lock", key=self.key)
        self.assertIn("unchanged", out)
        self.assertEqual((self.dir / "game_state.enc").read_bytes(), before)   # no needless commit
        self.write_plain({**STATE, "xp": 1300})
        self.run_cmd("lock", key=self.key)
        self.assertNotEqual((self.dir / "game_state.enc").read_bytes(), before)

    def test_wrong_key_stops_and_leaves_no_empty_state(self):
        self.write_plain()
        self.run_cmd("lock", key=self.key)
        (self.dir / "game_state.json").unlink()
        code, out = self.run_cmd("unlock", key=Fernet.generate_key().decode())
        self.assertNotEqual(code, 0)
        self.assertIn("can't be decrypted", out)
        self.assertFalse((self.dir / "game_state.json").exists())

    def test_without_a_key_nothing_changes(self):
        self.write_plain()
        for cmd in ("unlock", "lock"):
            code, out = self.run_cmd(cmd)
            self.assertEqual(code, 0)
            self.assertIn("not set", out)
        self.assertFalse((self.dir / "game_state.enc").exists())

    def test_bad_key_format(self):
        self.write_plain()
        code, out = self.run_cmd("lock", key="not-a-key")
        self.assertNotEqual(code, 0)
        self.assertIn("isn't a valid key", out)
        self.assertNotIn("not-a-key", out)


class Workflow(unittest.TestCase):
    def test_plain_game_state_never_saved(self):
        wf = (REPO / ".github" / "workflows" / "spoilers.yml").read_text(encoding="utf-8")
        state_files = wf.split("STATE_FILES: >-")[1].split("\n\n")[0]
        self.assertIn("game_state.enc", state_files.split())
        self.assertNotIn("game_state.json", wf.split("- name: Save seen cards")[1].split("- name:")[0])
        self.assertIn("steps.unlock.outcome == 'success'", wf)

    def test_state_is_only_saved_after_a_good_load(self):
        wf = (REPO / ".github" / "workflows" / "spoilers.yml").read_text(encoding="utf-8")
        self.assertIn("id: load", wf.split("- name: Load bot state")[1].split("- name:")[0])
        for step in ("Check bot health", "Update the bot status card", "Save seen cards"):
            block = wf.split(f"- name: {step}")[1].split("- name:")[0]
            self.assertIn("steps.load.outcome == 'success'", block, step)

    def test_no_state_files_on_main(self):
        wf = (REPO / ".github" / "workflows" / "spoilers.yml").read_text(encoding="utf-8")
        names = wf.split("STATE_FILES: >-")[1].split(BLANK)[0].split()
        tracked = subprocess.run(["git", "ls-files", *names], cwd=REPO, capture_output=True, text=True)
        if tracked.returncode != 0:
            self.skipTest("not a git checkout")
        self.assertEqual(tracked.stdout.split(), [])

    def test_bots_never_push_to_main(self):
        wf = (REPO / ".github" / "workflows" / "spoilers.yml").read_text(encoding="utf-8")
        self.assertNotIn("git push", wf)                  # only state_branch.sh pushes, and only bot-state
        self.assertNotIn("origin main", wf)
        sh = (REPO / "state_branch.sh").read_text(encoding="utf-8")
        self.assertIn('BRANCH="${STATE_BRANCH:-bot-state}"', sh)
        self.assertIn('"HEAD:refs/heads/$BRANCH"', sh)
        self.assertNotIn("refs/heads/main", sh)
        self.assertNotIn("origin main", sh)


if __name__ == "__main__":
    unittest.main()
