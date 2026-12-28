#!/usr/bin/env python3
"""
Deals bot: posts new sealed-MTG deals to the #deals forum on Discord.

Tim's daily sealed-deal check (a Claude scheduled task) drops files named
deals-YYYY-MM-DD*.json into a public Google Drive folder. Each file is a JSON
list of deals: [{"id": "...", "title": "...", "body": "...", "tag": "sealed"}].
This script runs with the spoiler bot every 15 minutes, reads the newest files,
and posts each deal it hasn't posted before into the "Sealed & Secret Lair Finds" thread.

Remembers what it posted in posted_deals.json. Never fails the workflow: any
error is printed and the script exits 0, so spoilers keep working.

`python3 deals_bot.py --manual` posts the deals in the DEALS env var (a JSON list,
same format) into the same thread right away. post-deals.yml uses it, so deals sent
through the workflow-dispatch API follow the single-thread rule too. It never starts
a new thread (it can't save the new id); if the thread is gone it fails and says so.

Env vars:
  DEALS_DISCORD_WEBHOOK_URL  webhook in the #deals forum
  DEALS                      --manual only: the JSON list of deals to post
  DRY_RUN=1                  print instead of posting
"""
import json
import os
import re
import sys
import time
import urllib.error

from botkit import (DISCORD_UA, HERE, beat, chunks, dry_run, env, get_text, load_json, log, post_in_thread,
                    post_webhook, save_json, thread_unusable)

FOLDER_ID = "1azCWzaJgKqTp4Rpv1qm0dGC3Z30_OozB"  # "Discord deal queue" in Tim's Drive
STATE_FILE = HERE / "posted_deals.json"
FILES_TO_CHECK = 10   # newest N files in the folder
MAX_POSTS = 10        # per run
TAGS = {  # forum tag IDs in #deals
    "sealed": "1572361864002666497",
    "singles": "1572361892813475982",
    "secret_lair": "1572361916251377806",
    "arena": "1572361945103990885",
}
# All deals from this source go into ONE forum thread (Tim's request, Nov 19 2026).
# The ID lives in deals_thread.txt (falls back to DEFAULT_THREAD); if that thread is
# deleted or locked, a new "Sealed & Secret Lair Finds" thread is started and saved.
THREAD_FILE = HERE / "deals_thread.txt"
DEFAULT_THREAD = "1572958267640913930"
THREAD_NAME = "Sealed & Secret Lair Finds"
UA = DISCORD_UA
WEBHOOK = env("DEALS_DISCORD_WEBHOOK_URL")
# Items tagged "event" (MagicCon / SCG CON and other big-event news) go to #tournaments
EVENTS_WEBHOOK = env("TOURNAMENTS_WEBHOOK_URL")
DRY_RUN = dry_run()


def get(url):
    return get_text(url, headers={"User-Agent": "Mozilla/5.0"})


def queue_files():
    html = get(f"https://drive.google.com/embeddedfolderview?id={FOLDER_ID}")
    files = re.findall(
        r'id="entry-([A-Za-z0-9_-]+)".*?flip-entry-title">([^<]+)<', html, re.S)
    files = [(name.strip(), fid) for fid, name in files
             if name.strip().startswith("deals-") and name.strip().endswith(".json")]
    return sorted(files)[-FILES_TO_CHECK:]


def post_event(d):
    title = (d.get("title") or "Event").strip()[:250]
    body = (d.get("body") or "").replace("\\n", "\n").strip()
    if DRY_RUN:
        log(f"[dry run, #tournaments] {title}\n{body}\n")
        return
    first, *rest = chunks(f"**{title}**\n{body}")
    base = {"username": "Big Events", "allowed_mentions": {"parse": []}}
    post_webhook(EVENTS_WEBHOOK, {**base, "content": first}, "?wait=true")
    time.sleep(1)
    post_rest(EVENTS_WEBHOOK, base, rest, "?wait=true")


def post_rest(webhook, base, parts, query):
    """The later parts of a long post. The first part is already out, so a failure here is only logged:
    raising would post the first part again on every run."""
    for part in parts:
        try:
            post_webhook(webhook, {**base, "content": part}, query, rate_limit_retries=5)
        except Exception as e:
            log(f"Deals: a later part of a long post didn't go out: {e}")
            return
        time.sleep(1)


def post_deal(d, may_start_thread=True):
    title = (d.get("title") or "Deal").strip()[:100]
    body = (d.get("body") or title).replace("\\n", "\n").strip()
    tag = TAGS.get((d.get("tag") or "sealed").lower().replace(" ", "_"), TAGS["sealed"])
    if DRY_RUN:
        log(f"[dry run] {title} ({tag})\n{body}\n")
        return
    base = {"username": "Sealed Deals", "allowed_mentions": {"parse": []}}
    parts = chunks(f"**{title}**\n{body}")
    new_thread = {"name": THREAD_NAME, "tags": [TAGS["sealed"], TAGS["secret_lair"]]} if may_start_thread else None
    thread_id, _ = post_in_thread(WEBHOOK, {**base, "content": parts[0]}, THREAD_FILE, DEFAULT_THREAD,
                                  new_thread=new_thread)
    post_rest(WEBHOOK, base, parts[1:], f"?wait=true&thread_id={thread_id}")


def manual(raw):
    """--manual: post the deals given to post-deals.yml into the deals thread, right away.
    Errors raise, so the workflow run fails and shows it (as the old forum-post step did)."""
    if not WEBHOOK and not DRY_RUN:
        sys.exit("DEALS_DISCORD_WEBHOOK_URL secret is not set")
    deals = json.loads(raw)
    if isinstance(deals, dict):
        deals = [deals]
    for d in deals:
        try:
            post_deal(d, may_start_thread=False)
        except urllib.error.HTTPError as e:
            if thread_unusable(e):
                log(f"The deals thread can't be posted in ({e.code}). The next scheduled bot run "
                    "starts a new one; run this workflow again after that.")
                sys.exit(1)
            raise
        log("Posted:", (d.get("title") or "Deal").strip()[:100])
        time.sleep(2)


def main():
    if not WEBHOOK and not DRY_RUN:
        log("DEALS_DISCORD_WEBHOOK_URL not set; skipping deals")
        beat("deals", skip="DEALS_DISCORD_WEBHOOK_URL not set")
        return
    posted = load_json(STATE_FILE, [])
    seen = set(posted)
    files = queue_files()
    log(f"Deal queue: {len(files)} file(s)")
    count = 0
    for name, fid in files:
        try:
            deals = json.loads(get(f"https://drive.google.com/uc?export=download&id={fid}"))
        except Exception as e:
            log(f"Couldn't read {name}: {e}")
            continue
        if isinstance(deals, dict):
            deals = [deals]
        for d in deals:
            key = str(d.get("id") or d.get("title") or "").strip()
            if not key or key in seen:
                continue
            if count >= MAX_POSTS:
                log("Hit MAX_POSTS; the rest wait for the next run")
                break
            if (d.get("tag") or "").lower() == "event":
                if not EVENTS_WEBHOOK and not DRY_RUN:
                    continue  # wait until TOURNAMENTS_WEBHOOK_URL is set
                post_event(d)
            else:
                post_deal(d)
            seen.add(key); posted.append(key); count += 1
            if not DRY_RUN:
                save_json(STATE_FILE, posted[-500:])
            log("Posted deal:", d.get("title"))
            time.sleep(2)
    if not DRY_RUN:
        save_json(STATE_FILE, posted[-500:])
    log(f"{count} new deal(s) posted")
    beat("deals", ok=True, posted=0 if DRY_RUN else count)


if __name__ == "__main__":
    if sys.argv[1:] == ["--manual"]:
        manual(os.environ.get("DEALS", ""))   # post-deals.yml: errors fail that workflow run
        sys.exit(0)
    try:
        main()
    except Exception as e:  # never break the spoiler workflow
        log(f"Deals bot error: {e}")
        beat("deals", error=e)
