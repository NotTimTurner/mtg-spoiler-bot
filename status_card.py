#!/usr/bin/env python3
"""
Bot status card: one Discord message, edited in place every run, showing each bot's
last good check, last post and any open health alert (from bot_health.json).

Runs right after healthcheck.py. The first run posts the card; later runs edit it.
If the card was deleted, the next run posts a new one. Edits don't notify anyone.
The card's message id is kept in bot_health.json under "status_card" (a message id
is not a secret: it can't be used without the webhook). Never fails the workflow.

Env vars:
  STATUS_WEBHOOK_URL  webhook for the channel that shows the card (unset: no card)
  DRY_RUN=1           print the card instead of posting, save nothing
  HEALTH_FILE         use another health file (local tests)
"""
import json
import urllib.error
from datetime import datetime, timezone

from botkit import dry_run, env, log, post_webhook
from healthcheck import LIMITS, parse
from heartbeat import health_file

THREAD_NAME = "Bot status"


def tag(ts, style="R"):
    """Discord time tag: shown in each reader's own time zone, and "R" counts live."""
    t = parse(ts)
    return f"<t:{int(t.timestamp())}:{style}>" if t else "never"


def card(data):
    alerts = data.get("alerts", {})
    bots = data.get("bots", {})
    lines = []
    for bot, (name, rule) in LIMITS.items():
        rec = bots.get(bot, {})
        open_here = [a for k, a in alerts.items() if k.split(":")[0] == bot]
        mark = "⚠️" if open_here else "✅"
        parts = [f"checked {tag(rec.get('last_ok'))}"]
        if rec.get("last_post") or "post_within" in rule or "daily_by" in rule:
            parts.append(f"posted {tag(rec.get('last_post'))}")
        lines.append(f"{mark} **{name}**: " + ", ".join(parts))
    problems = [a.get("text", "") for a in alerts.values()]
    embed = {
        "title": "Bot status",
        "description": "\n".join(lines)[:4000],
        "color": 0xE67E22 if problems else 0x2ECC71,
        "footer": {"text": "Updated every run · times are in your own time zone"},
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if problems:
        embed["fields"] = [{"name": "Open alerts", "value": "\n".join(f"• {p}" for p in problems)[:1024]}]
    return {"username": "Bot Status", "embeds": [embed], "allowed_mentions": {"parse": []}}


def main():
    webhook = env("STATUS_WEBHOOK_URL", strip=True)
    if not webhook and not dry_run():
        log("STATUS_WEBHOOK_URL not set; no status card")
        return
    path = health_file()
    data = json.loads(path.read_text()) if path.exists() else {}
    payload = card(data)
    if dry_run():
        log(json.dumps(payload, indent=1, ensure_ascii=False))
        return

    saved = data.get("status_card") or {}
    thread = f"?thread_id={saved['thread']}" if saved.get("thread") else ""
    if saved.get("id"):
        try:
            post_webhook(f"{webhook}/messages/{saved['id']}", payload, thread, method="PATCH")
            log("Status card updated")
            return
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            log("Status card was deleted; posting a new one")
    try:
        msg = post_webhook(webhook, payload, "?wait=true")
        saved = {"id": msg["id"]}
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        # A forum channel needs each post in a thread: start one for the card.
        msg = post_webhook(webhook, {**payload, "thread_name": THREAD_NAME}, "?wait=true")
        saved = {"id": msg["id"], "thread": msg["channel_id"]}
    log("Status card posted")
    data = json.loads(path.read_text()) if path.exists() else {}
    data["status_card"] = saved
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never fail the workflow; never print the webhook
        log(f"Status card error: {type(ex).__name__}")
