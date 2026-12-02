"""
Heartbeats for healthcheck.py: each bot records when it last did a real check,
last posted, last skipped (and why) and last hit an error, in bot_health.json.

    from heartbeat import beat
    beat("arena", ok=True, posted=2)          # a real check finished; 2 posts
    beat("arena", skip="webhook not set")     # nothing was checked
    beat("arena", error=ex)                   # crashed (only the type name is kept)

Only exception TYPE names are stored, never messages: messages can contain URLs,
and this file is committed to a public repo. Never raises, so a heartbeat problem
can't break a bot. Does nothing when DRY_RUN=1, unless HEALTH_FILE points at a
scratch file (used by local tests).
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_FILE = Path(__file__).with_name("bot_health.json")


def health_file():
    return Path(os.environ["HEALTH_FILE"]) if os.environ.get("HEALTH_FILE") else DEFAULT_FILE


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def beat(bot, ok=False, posted=0, skip=None, error=None):
    if os.environ.get("DRY_RUN") == "1" and not os.environ.get("HEALTH_FILE"):
        return
    try:
        path = health_file()
        data = json.loads(path.read_text()) if path.exists() else {}
        rec = data.setdefault("bots", {}).setdefault(bot, {})
        at = now_iso()
        rec["last_run"] = at
        if ok:
            rec["last_ok"] = at
        if posted:
            rec["last_post"] = at
            rec["last_post_count"] = int(posted)
            rec["posts_total"] = int(rec.get("posts_total", 0)) + int(posted)  # running count, for #today's recap
        if skip:
            rec["last_skip"] = {"at": at, "reason": str(skip)[:120]}
        if error is not None:
            name = error if isinstance(error, str) else type(error).__name__
            rec["last_error"] = {"at": at, "type": str(name)[:60]}
        path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    except Exception as ex:  # never break the bot
        print(f"heartbeat: couldn't record {bot} ({type(ex).__name__})")
