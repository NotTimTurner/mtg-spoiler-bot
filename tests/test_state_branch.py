"""state_branch.sh trim: keeps the newest snapshots of bot-state, never changes the newest state."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def find_bash():
    if sys.platform != "win32":
        return shutil.which("bash")
    git = shutil.which("git")   # on Windows plain "bash" can be WSL; use the one that ships with Git
    for up in (1, 2) if git else ():
        cand = Path(git).resolve().parents[up] / "bin" / "bash.exe"
        if cand.exists():
            return str(cand)
    return None


BASH = find_bash()
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test", "GIT_CONFIG_GLOBAL": os.devnull}


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


@unittest.skipUnless(BASH, "needs bash")
class Trim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.remote, self.seed, self.work = root / "remote.git", root / "seed", root / "work"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        git(root, "init", "-q", "-b", "main", str(self.seed))
        (self.seed / "code.txt").write_text("code\n")
        git(self.seed, "add", "-A"); git(self.seed, "commit", "-q", "-m", "code")
        git(self.seed, "remote", "add", "origin", str(self.remote))
        git(self.seed, "push", "-q", "origin", "main")
        git(self.seed, "checkout", "-q", "--orphan", "bot-state")
        git(self.seed, "rm", "-rqf", ".")
        for i in range(1, 13):                       # 12 snapshots
            (self.seed / "seen.json").write_text(f"[{i}]\n")
            git(self.seed, "add", "-A"); git(self.seed, "commit", "-q", "-m", f"snap {i}")
        git(self.seed, "push", "-q", "origin", "bot-state")
        # like the workflow: a shallow checkout of main only
        git(root, "clone", "-q", "--depth=1", "--branch", "main", self.remote.as_uri(), str(self.work))

    def tearDown(self):
        self.tmp.cleanup()

    def trim(self, keep, slack):
        r = subprocess.run([BASH, str(REPO / "state_branch.sh"), "trim"], cwd=self.work, capture_output=True, text=True,
                           env={**ENV, "STATE_KEEP": str(keep), "STATE_SLACK": str(slack)})
        self.assertEqual(r.returncode, 0, r.stderr)   # a trim never fails the run
        return r.stdout

    def remote_log(self):
        return git(self.remote, "log", "--format=%s", "bot-state").splitlines()

    def test_keeps_the_newest_snapshots_and_the_same_state(self):
        tree = git(self.remote, "rev-parse", "bot-state^{tree}")
        dates = git(self.remote, "log", "-5", "--format=%aI %cI", "bot-state")
        self.assertIn("Trimmed bot-state to its newest 5", self.trim(5, 2))
        self.assertEqual(self.remote_log(), ["snap 12", "snap 11", "snap 10", "snap 9", "snap 8"])
        self.assertEqual(git(self.remote, "rev-parse", "bot-state^{tree}"), tree)
        self.assertEqual(git(self.remote, "show", "bot-state~4:seen.json"), "[8]")
        self.assertEqual(git(self.remote, "log", "--format=%aI %cI", "bot-state"), dates)
        self.assertIn("nothing to trim", self.trim(5, 2))          # second run the same day: no rewrite
        self.assertEqual(git(self.remote, "show", "main:code.txt"), "code")   # main untouched

    def test_short_branch_is_left_alone(self):
        tip = git(self.remote, "rev-parse", "bot-state")
        self.assertIn("nothing to trim", self.trim(10, 2))          # 12 is not over 10 + 2
        self.assertEqual(git(self.remote, "rev-parse", "bot-state"), tip)

    def test_a_save_in_between_wins(self):
        # another run saves after the trim fetched: the lease refuses the push and nothing is lost
        sh = (REPO / "state_branch.sh").read_text(encoding="utf-8")
        hooked = sh.replace("  # The lease makes the push fail", '  eval "$TEST_BEFORE_PUSH"\n  # The lease makes the push fail', 1)
        self.assertNotEqual(hooked, sh)
        script = Path(self.tmp.name) / "hooked.sh"
        script.write_text(hooked, encoding="utf-8", newline="\n")
        (self.seed / "seen.json").write_text("[13]\n")
        git(self.seed, "add", "-A"); git(self.seed, "commit", "-q", "-m", "snap 13")
        push = f"git -C '{self.seed.as_posix()}' push -q origin bot-state"
        r = subprocess.run([BASH, str(script), "trim"], cwd=self.work, capture_output=True, text=True,
                           env={**ENV, "STATE_KEEP": "5", "STATE_SLACK": "2", "TEST_BEFORE_PUSH": push})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("it stays as it was", r.stdout)
        self.assertEqual(len(self.remote_log()), 13)
        self.assertEqual(self.remote_log()[0], "snap 13")

    def test_trim_only_touches_bot_state(self):
        sh = (REPO / "state_branch.sh").read_text(encoding="utf-8")
        forced = [ln for ln in sh.splitlines() if "git push" in ln and "--force" in ln]
        self.assertEqual(len(forced), 1)
        self.assertIn('"--force-with-lease=refs/heads/$BRANCH:$tip"', forced[0])   # only bot-state, only if unchanged
        self.assertIn('"$parent:refs/heads/$BRANCH"', forced[0])
