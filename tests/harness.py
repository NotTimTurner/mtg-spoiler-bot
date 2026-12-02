"""
Offline harness: runs a bot in a throwaway copy of the repo with every HTTP request
answered from tests/fixtures (or a small handler), and fake webhook URLs that never
leave this machine. Records each request, each state file the run changed, and
what the bot printed.

    from harness import run_bot
    result = run_bot("arena_deals_bot.py", routes=[...], env={...}, dry=True)

Fixtures can hold relative times so they never go stale, e.g. {{now-3h}} or
{{now+2d|local}}. Formats: iso (default, UTC with Z), rfc822, date, local (naive ET),
gp (GamerPower "YYYY-MM-DD HH:MM:SS").
"""
import contextlib
import gzip
import http.client
import io
import json
import os
import re
import runpy
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
FIXTURES = TESTS / "fixtures"
sys.path.insert(0, str(TESTS))

import tzfallback  # noqa: E402

tzfallback.install()

NOW = datetime.now(timezone.utc)
_TOKEN = re.compile(r"\{\{now(?:([+-]\d+)([mhd]))?(?:\|(\w+))?\}\}")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def _render(match):
    amount, unit, fmt = match.groups()
    t = NOW + (timedelta(**{_UNITS[unit]: int(amount)}) if amount else timedelta())
    if fmt == "rfc822":
        return t.strftime("%a, %d %b %Y %H:%M:%S +0000")
    if fmt == "date":
        return t.strftime("%Y-%m-%d")
    if fmt == "gp":
        return t.strftime("%Y-%m-%d %H:%M:%S")
    if fmt == "local":  # ScrapedDuck "local time" values (no zone); ET is close enough here
        return (t - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%S.000")
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fixture(name):
    """Bytes of tests/fixtures/<name>, with {{now...}} filled in. *.gz names are served
    gzipped from the plain file without the .gz."""
    if name.endswith(".gz"):
        return gzip.compress(fixture(name[:-3]))
    raw = (FIXTURES / name).read_bytes()
    try:
        return _TOKEN.sub(_render, raw.decode("utf-8")).encode("utf-8")
    except UnicodeDecodeError:
        return raw


# ---------- fake web ----------

class Resp(io.BytesIO):
    def __init__(self, body=b"", ctype="application/json", status=200):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = http.client.HTTPMessage()
        self.headers["Content-Type"] = ctype
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def http_error(url, code, body=b'{"message": "Unknown Channel", "code": 10003}', headers=None):
    h = http.client.HTTPMessage()
    for k, v in (headers or {}).items():
        h[k] = v
    return urllib.error.HTTPError(url, code, "error", h, io.BytesIO(body))


CTYPES = {".json": "application/json", ".html": "text/html", ".xml": "application/rss+xml",
          ".txt": "text/plain", ".gz": "application/gzip", ".png": "image/png", ".jsonl": "application/x-ndjson"}


def serve(name):
    """Route handler that answers with a fixture file."""
    return lambda req: Resp(fixture(name), CTYPES.get(Path(name).suffix, "application/octet-stream"))


def discord(thread_gone=False, rate_limit_first=False):
    """Fake Discord webhook. ?wait=true gets a message back; a new forum post gets a new
    channel id. thread_gone: posting into an existing thread_id fails with 404 (each time,
    for any thread). rate_limit_first: the first call gets a 429."""
    state = {"calls": 0}

    def handler(req):
        state["calls"] += 1
        if rate_limit_first and state["calls"] == 1:
            raise http_error(req.full_url, 429, b'{"retry_after": 0.01}')
        if thread_gone and "thread_id=" in req.full_url:
            raise http_error(req.full_url, 404)
        if "wait=true" not in req.full_url and req.get_method() != "PATCH":
            return Resp(b"", status=204)
        data = req.data or b""
        body = json.loads(data) if data[:1] == b"{" else {}
        if data.startswith(b"--"):  # multipart: payload_json is the first part
            m = re.search(rb"\r\n\r\n(\{.*?\})\r\n--", data, re.S)
            body = json.loads(m.group(1)) if m else {}
        return Resp({"id": f"msg-{state['calls']}",
                     "channel_id": "new-thread-1" if "thread_name" in body else "chan-1"})
    return handler


def hook(name):
    """A fake webhook URL. Only ever answered by the fake web; never a real one."""
    return f"https://discord.com/api/webhooks/000/test-{name}"


# ---------- results ----------

@dataclass
class Call:
    method: str
    url: str
    headers: dict
    body: bytes

    @property
    def json(self):
        if self.body.startswith(b"--"):
            m = re.search(rb"\r\n\r\n(\{.*?\})\r\n--", self.body, re.S)
            return json.loads(m.group(1)) if m else None
        return json.loads(self.body) if self.body[:1] in (b"{", b"[") else None

    @property
    def is_discord(self):
        return "discord.com/api/webhooks" in self.url


@dataclass
class Result:
    calls: list = field(default_factory=list)
    files: dict = field(default_factory=dict)   # changed files: path -> text (None if deleted)
    stdout: str = ""
    raised: str = ""

    @property
    def posts(self):
        return [c for c in self.calls if c.is_discord]

    def state(self, name):
        text = self.files.get(name)
        return json.loads(text) if text else None


RUNTIME_STATE = ("bot_health.json", "mtgcompare_state.json", "game_state.enc")


def run_bot(script, routes=(), env=None, files=None, delete=(), dry=False, extra_files=None):
    """Run one bot offline. routes: [(url substring, handler)], first match wins.
    files: {path: text} written before the run. delete: paths removed first."""
    work = Path(tempfile.mkdtemp(prefix="bot-test-"))
    root = work / "repo"
    shutil.copytree(REPO, root, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests", "price_history"))
    # Run-time state the live workflow commits: every test starts without it unless the
    # scenario provides its own, so results don't depend on the last real run.
    for name in RUNTIME_STATE:
        (root / name).unlink(missing_ok=True)
    for name in delete:
        (root / name).unlink(missing_ok=True)
    for name, text in (files or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    for name, data in (extra_files or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    before = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    result = Result()

    def fake_urlopen(req, timeout=None, **kw):
        if isinstance(req, str):
            req = urllib.request.Request(req)
        result.calls.append(Call(req.get_method(), req.full_url, dict(req.header_items()), req.data or b""))
        for pattern, handler in routes:
            if pattern in req.full_url:
                return handler(req)
        raise urllib.error.URLError(f"no fixture for {req.full_url}")

    keys = set(env or {}) | {"DRY_RUN", "HEALTH_FILE", "FORCE", "FORCE_TODAY"}
    saved_env = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    os.environ.update(env or {})
    if dry:
        os.environ["DRY_RUN"] = "1"
    saved = (urllib.request.urlopen, time.sleep, list(sys.path), os.getcwd())
    urllib.request.urlopen, time.sleep = fake_urlopen, (lambda s: None)
    for mod in ("botkit", "heartbeat"):
        sys.modules.pop(mod, None)
    sys.path.insert(0, str(root))
    os.chdir(root)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            try:
                runpy.run_path(str(root / script), run_name="__main__")
            except BaseException as ex:  # noqa: BLE001 - record SystemExit too
                result.raised = type(ex).__name__
    finally:
        urllib.request.urlopen, time.sleep, sys.path[:], cwd = saved
        os.chdir(cwd)
        for mod in ("botkit", "heartbeat"):
            sys.modules.pop(mod, None)
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    after = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
             if p.is_file() and "__pycache__" not in p.parts}
    for name in sorted(set(before) | set(after)):
        if before.get(name) != after.get(name):
            data = after.get(name)
            result.files[name] = None if data is None else (
                gzip.decompress(data).decode() if name.endswith(".gz") else data.decode("utf-8", "replace"))
    result.stdout = out.getvalue()
    shutil.rmtree(work, ignore_errors=True)
    return result


def import_bot(module):
    """Import a bot module (for unit tests of its functions) without running main()."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    sys.modules.pop(module, None)
    import importlib
    return importlib.import_module(module)
