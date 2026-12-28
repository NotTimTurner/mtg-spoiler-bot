#!/usr/bin/env python3
"""
Healthcheck: alerts #moderator-only when a bot has quietly stopped working.

Runs as the last bot step of every workflow run. Reads the heartbeats the bots
write to bot_health.json (see heartbeat.py) and compares them with LIMITS below:
  ok_within    hours since the bot last finished a real check
  post_within  hours since the bot last posted something
  daily_by     "HH:MM" ET: the bot must have done its daily job (post or check) by then
  error_now    alert on the first run that ends in an error (no waiting for ok_within)

Alerts once per problem: an alert opens one message, and one more when it clears.
Open alerts are kept in bot_health.json under "alerts". Never fails the workflow.

Env vars:
  HEALTH_WEBHOOK_URL  webhook in #moderator-only (the same one the 3-failures alert uses)
  DRY_RUN=1           print the message instead of posting, save nothing
  HEALTH_FILE         use another health file (local tests)
  HEALTH_NOW          pretend it's this ISO time (local tests)
"""
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from heartbeat import health_file

ET = ZoneInfo("America/New_York")
UA = "DiscordBot (https://github.com/NotTimTurner/mtg-spoiler-bot, 1.0)"

# name, rule. A bot that posting nothing for a while is normal for has no post_within.
LIMITS = {
    "spoilers":   ("MTG spoilers",          {"ok_within": 2}),
    "releases":   ("MTG release reminders", {"ok_within": 2}),           # runs inside the spoiler bot
    "deals":      ("Sealed deals queue",    {"ok_within": 2}),            # posts only when the Drive queue gets a file (2 files in Nov 18-Dec 7)
    "arena":      ("Arena daily deals",     {"ok_within": 2, "post_within": 30}),
    "mtgcompare": ("MTGCompare price drops", {"ok_within": 14}),       # runs at 12 and 23 UTC
    "pogo":       ("Pokémon GO events",     {"ok_within": 2, "post_within": 7 * 24}),
    "pogo_card":  ("Pokémon GO weekly card", {"ok_within": 2}),
    "free_games": ("Free games",            {"ok_within": 2, "post_within": 14 * 24}),
    "rss":        ("News feeds",            {"ok_within": 2, "post_within": 2 * 24}),
    "game":       ("Quest Log",             {"ok_within": 2, "error_now": True}),   # money and XP: say so on the first failed run
    "today":      ("#today morning post",   {"daily_by": "07:30"}),
    "reminders":  ("#reminders morning post", {"daily_by": "07:30"}),
    "videos":     ("New videos",            {"ok_within": 3}),             # posts only when a video goes up
    "trophies":   ("PSN trophies",          {"ok_within": 3}),             # checks hourly
    "price":      ("Price alerts",          {"daily_by": "13:00", "error_now": True}),   # daily after 11 AM ET; one try a day
}


def parse(ts):
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


def ago(hours):
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.1f} days"


def last_daily_deadline(now, hhmm):
    """The most recent ET date+time `hhmm` at or before now."""
    hh, mm = map(int, hhmm.split(":"))
    local = now.astimezone(ET)
    d = datetime.combine(local.date(), dtime(hh, mm), ET)
    return d if d <= local else d - timedelta(days=1)


def context(rec, since_ok):
    """Most recent skip reason / error newer than the last good check."""
    out = []
    skip, err = rec.get("last_skip") or {}, rec.get("last_error") or {}
    if skip and (since_ok is None or (parse(skip.get("at")) or since_ok) > since_ok):
        out.append(f"last skip: {skip.get('reason')}")
    if err and (since_ok is None or (parse(err.get("at")) or since_ok) > since_ok):
        out.append(f"last error: {err.get('type')}")
    return f" ({'; '.join(out)})" if out else ""


def problems(data, now):
    """{alert key: text} for every bot that is outside its limits."""
    since = parse(data.get("since")) or now
    found = {}
    for bot, (name, rule) in LIMITS.items():
        rec = data.get("bots", {}).get(bot, {})
        last_ok, last_post = parse(rec.get("last_ok")), parse(rec.get("last_post"))
        ctx = context(rec, last_ok)
        if "ok_within" in rule:
            ref = last_ok or since
            hours = (now - ref).total_seconds() / 3600
            if hours > rule["ok_within"]:
                what = f"no successful check in {ago(hours)}" if last_ok else f"no successful check since tracking began {ago(hours)} ago"
                found[f"{bot}:ok"] = f"**{name}**: {what} (expected every {rule['ok_within']} h){ctx}"
        err_at = parse((rec.get("last_error") or {}).get("at"))
        if rule.get("error_now") and err_at and (last_ok is None or err_at > last_ok) and f"{bot}:ok" not in found:
            found[f"{bot}:error"] = f"**{name}**: the last run failed{ctx}"
        if "post_within" in rule:
            ref = last_post or since
            hours = (now - ref).total_seconds() / 3600
            if hours > rule["post_within"]:
                found[f"{bot}:post"] = (f"**{name}**: nothing posted in {ago(hours)} "
                                        f"(expected within {ago(rule['post_within'])}){ctx}")
        if "daily_by" in rule:
            deadline = last_daily_deadline(now, rule["daily_by"])
            done = max((t for t in (last_ok, last_post) if t), default=None)
            if since < deadline and (done is None or done.astimezone(ET).date() < deadline.date()):
                found[f"{bot}:daily"] = (f"**{name}**: not done for {deadline:%a %b} {deadline.day} "
                                         f"(due by {rule['daily_by']} ET){ctx}")
    return found


def post(webhook, content):
    body = json.dumps({"username": "Bot Health", "content": content[:1990],
                       "allowed_mentions": {"parse": []}}).encode()
    for attempt in range(3):
        req = urllib.request.Request(webhook, data=body,
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            urllib.request.urlopen(req, timeout=30).read()
            return
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(5)


def main():
    path = health_file()
    data = json.loads(path.read_text()) if path.exists() else {}
    now = datetime.fromisoformat(os.environ["HEALTH_NOW"]) if os.environ.get("HEALTH_NOW") \
        else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    dry = os.environ.get("DRY_RUN") == "1"
    data.setdefault("since", now.isoformat(timespec="seconds"))  # grace period starts on the first check

    current = problems(data, now)
    open_alerts = data.get("alerts", {})
    new = {k: v for k, v in current.items() if k not in open_alerts}
    cleared = [k for k in open_alerts if k not in current]
    print(f"Healthcheck: {len(current)} problem(s), {len(new)} new, {len(cleared)} cleared")
    for text in current.values():
        print(" -", text.replace("**", ""))

    if new or any(k.split(":")[0] not in {c.split(":")[0] for c in current} for k in cleared):
        lines = []
        if new:
            lines.append("⚠️ **Bot problem" + ("s" if len(new) > 1 else "") + "**")
            lines += [f"• {t}" for t in new.values()]
        still = {k.split(":")[0] for k in current}   # one alert of a bot can clear while another is still on
        fixed = [b for b in dict.fromkeys(k.split(":")[0] for k in cleared) if b not in still]
        if fixed:
            lines.append("✅ **Back to normal:** " + ", ".join(LIMITS.get(b, (b,))[0] for b in fixed))
        if os.environ.get("GITHUB_RUN_ID"):
            lines.append(f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                         f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
        content = "\n".join(lines)
        webhook = os.environ.get("HEALTH_WEBHOOK_URL", "").strip()
        if dry:
            print("WOULD POST:\n" + content)
        elif not webhook:
            print("Healthcheck: HEALTH_WEBHOOK_URL not set; not alerting")
            return  # keep alerts unsent so they go out once the secret exists
        else:
            post(webhook, content)
            print("Healthcheck: alert posted")
    data["alerts"] = {k: open_alerts.get(k) or {"since": now.isoformat(timespec="seconds"), "text": v}
                      for k, v in current.items()}
    if not dry or os.environ.get("HEALTH_FILE"):
        path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never fail the workflow; never print the webhook
        print(f"Healthcheck error: {type(ex).__name__}")
