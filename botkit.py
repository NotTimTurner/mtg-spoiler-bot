"""
Shared helpers for the bots: settings, logging, HTTP, Discord webhooks, forum
threads and state files. Each helper does exactly what the bots used to do on
their own; options cover the places where bots differed.

    from botkit import beat, dry_run, env, get_json, load_json, log, post_webhook, save_json
"""
import copy
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from heartbeat import beat  # noqa: F401  (re-exported so bots import everything from here)

HERE = Path(__file__).parent
DISCORD_UA = "DiscordBot (https://github.com/NotTimTurner/mtg-spoiler-bot, 1.0)"


# ---------- settings ----------

def dry_run():
    return os.environ.get("DRY_RUN") == "1"


def env(name, strip=False):
    value = os.environ.get(name, "")
    return value.strip() if strip else value


# ---------- logging (never prints a secret) ----------

# env vars whose values must never reach the (public) Actions log
_SECRET_NAME = re.compile(r"(WEBHOOK_URL|_ICS_URLS?|NPSSO|SECRET|TOKEN|_KEY)$")
_WEBHOOK = re.compile(r"https?://(?:[\w-]+\.)*discord(?:app)?\.com/api/webhooks/[^\s'\"<>)]+", re.I)


def redact(text):
    """Hide secret env values (whole, or any space-separated part, e.g. one of several
    iCal URLs) and anything shaped like a Discord webhook URL."""
    text = str(text)
    for name, value in os.environ.items():
        if not value or not _SECRET_NAME.search(name):
            continue
        for part in sorted({value.strip(), *value.split()}, key=len, reverse=True):
            if len(part) >= 8:
                text = text.replace(part, "[redacted]")
    return _WEBHOOK.sub("[redacted webhook]", text)


def log(*args):
    print(redact(" ".join(str(a) for a in args)))


# ---------- HTTP ----------

def open_url(url, data=None, headers=None, method=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def get_bytes(url, headers=None, timeout=30):
    with open_url(url, headers=headers, timeout=timeout) as r:
        return r.read()


def get_text(url, headers=None, timeout=30):
    return get_bytes(url, headers, timeout).decode("utf-8", "replace")


def get_json(url, headers=None, timeout=30, allow_empty=False):
    body = get_bytes(url, headers, timeout)
    if allow_empty and not body:
        return None
    return json.loads(body)


class Pacer:
    """Keeps a minimum gap between requests to one API."""

    def __init__(self):
        self.last = 0.0

    def wait(self, gap):
        delay = self.last + gap - time.time()
        if delay > 0:
            time.sleep(delay)

    def mark(self):
        self.last = time.time()


def get_json_retry(url, headers=None, attempts=4, pacer=None, gap=0.0, not_found=None,
                   retry_codes=(429, 500, 502, 503, 504), label="API"):
    """GET JSON, retrying brief network hiccups and server errors with a growing pause.
    429 waits out Retry-After (30 s if missing). 404 returns `not_found` when given."""
    if pacer:
        pacer.wait(gap)
    for attempt in range(attempts):
        if pacer:
            pacer.mark()
        try:
            return get_json(url, headers, allow_empty=True)
        except urllib.error.HTTPError as e:
            if e.code == 404 and not_found is not None:
                return copy.deepcopy(not_found)
            if e.code not in retry_codes or attempt == attempts - 1:
                raise
            if e.code == 429:
                retry = e.headers.get("Retry-After") if e.headers else None
                delay = float(retry) if retry and retry.replace(".", "", 1).isdigit() else 30
                print(f"{label} rate limit hit; waiting {delay:.0f}s")
                time.sleep(delay + 1)
                continue
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 * (attempt + 1))


# ---------- Discord webhooks ----------

def multipart(payload, filename, content, content_type, boundary_prefix="----botkit"):
    """(body, content type) for a webhook post with one attached file."""
    b = boundary_prefix + str(int(time.time() * 1000))
    parts = [
        f'--{b}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
        f"Content-Type: application/json\r\n\r\n".encode() + json.dumps(payload).encode() + b"\r\n",
        f'--{b}\r\nContent-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode() + content + b"\r\n",
        f"--{b}--\r\n".encode(),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={b}"


def post_webhook(url, payload, query="", method="POST", ua=DISCORD_UA, timeout=30,
                 body=None, content_type="application/json", rate_limit_retries=0):
    """Send to a webhook (url + query exactly as given). Returns the parsed reply, or None
    when Discord sends no body (no ?wait=true). With rate_limit_retries, a 429 waits out
    Discord's retry_after and tries again; otherwise any HTTP error is raised."""
    data = body if body is not None else json.dumps(payload).encode()
    headers = {"Content-Type": content_type, "User-Agent": ua}
    tries = max(1, rate_limit_retries)
    for _ in range(tries):
        try:
            with open_url(url + query, data=data, headers=headers,
                          method=None if method == "POST" else method, timeout=timeout) as r:
                raw = r.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code != 429 or not rate_limit_retries:
                raise
            retry = json.loads(e.read() or b"{}").get("retry_after", 5)
            time.sleep(float(retry) + 0.5)
    raise RuntimeError("Discord kept rate-limiting; giving up this run")


def chunks(text, size=1900):
    """Split text into pieces under Discord's 2000-character limit, on line breaks where possible."""
    out, cur = [], ""
    for line in text.split("\n"):
        if len(line) > size:  # a very long line: send what came before it first, so order is kept
            if cur.strip():
                out.append(cur)
            cur = ""
            while len(line) > size:
                out.append(line[:size]); line = line[size:]
        if len(cur) + len(line) + 1 > size:
            if cur.strip():
                out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur)
    return out or ["(no details)"]


# ---------- forum threads ----------

# Discord error codes that mean the thread itself can't be used any more
# (10003 Unknown Channel, 50083 thread archived, 160005 thread locked).
_THREAD_GONE_CODES = {10003, 50083, 160005}


def thread_unusable(error):
    """True when an HTTP error means the thread is gone or closed: 404, 403, or a Discord
    error code saying so. Rate limits (429) and Discord outages (5xx) are not: those
    must not start a duplicate thread."""
    if error.code not in (400, 403, 404):
        return False
    try:
        code = json.loads(error.read() or b"{}").get("code")
    except (ValueError, AttributeError, OSError):
        code = None
    if code == 10015:  # Unknown Webhook: the webhook itself is gone, a new thread won't help
        return False
    return error.code in (403, 404) or code in _THREAD_GONE_CODES


def read_thread_id(path, default=""):
    path = Path(path)
    return (path.read_text().strip() if path.exists() else "") or default


def post_in_thread(webhook, payload, thread_file, default="", new_thread=None, attachment=None,
                   log_prefix="", timeout=30, ua=DISCORD_UA):
    """Post into the forum thread whose id is in `thread_file` (or `default`).
    new_thread = {"name": ..., "tags": [...]}: if the thread is gone or closed (see
    thread_unusable), or there's no id yet, start that thread and save its id. Any other
    error (rate limit, Discord outage) raises, so the post is retried next run.
    Without new_thread, every error raises.
    attachment = (bytes, content_type, filename, boundary_prefix) for one uploaded file.
    Returns (thread id, True if a new thread was started)."""
    def send(p, query):
        if attachment:
            content, ctype, filename, prefix = attachment
            if "attachments" in p:  # keep the file list last, as the bots always sent it
                p = {**{k: v for k, v in p.items() if k != "attachments"}, "attachments": p["attachments"]}
            body, ctype_full = multipart(p, filename, content, ctype, prefix)
            return post_webhook(webhook, p, query, body=body, content_type=ctype_full, timeout=timeout, ua=ua)
        return post_webhook(webhook, p, query, timeout=timeout, ua=ua)

    tid = read_thread_id(thread_file, default)
    if tid:
        try:
            send(payload, f"?wait=true&thread_id={tid}")
            return tid, False
        except urllib.error.HTTPError as e:
            if not new_thread or not thread_unusable(e):
                raise
            print(f"{log_prefix}Couldn't post in thread {tid} ({e.code}); starting a new thread")
    elif not new_thread:
        raise RuntimeError("no forum thread id")
    msg = send({**payload, "thread_name": new_thread["name"], "applied_tags": new_thread["tags"]}, "?wait=true")
    tid = msg["channel_id"]
    Path(thread_file).write_text(tid + "\n")
    return tid, True


# ---------- state files ----------

def load_json(path, default):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path, data, indent=1, sort_keys=False, newline=True):
    Path(path).write_text(json.dumps(data, indent=indent, sort_keys=sort_keys) + ("\n" if newline else ""))
