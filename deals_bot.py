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

Env vars:
  DEALS_DISCORD_WEBHOOK_URL  webhook in the #deals forum
  DRY_RUN=1                  print instead of posting
"""
import json
import re
import time

from botkit import (DISCORD_UA, HERE, beat, chunks, dry_run, env, get_text, load_json, log, post_in_thread,
                    post_webhook, save_json)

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
    for part in chunks(f"**{title}**\n{body}"):
        post_webhook(EVENTS_WEBHOOK, {"username": "Big Events", "allowed_mentions": {"parse": []}, "content": part},
                     "?wait=true")
        time.sleep(1)


def post_deal(d):
    title = (d.get("title") or "Deal").strip()[:100]
    body = (d.get("body") or title).replace("\\n", "\n").strip()
    tag = TAGS.get((d.get("tag") or "sealed").lower().replace(" ", "_"), TAGS["sealed"])
    if DRY_RUN:
        log(f"[dry run] {title} ({tag})\n{body}\n")
        return
    base = {"username": "Sealed Deals", "allowed_mentions": {"parse": []}}
    parts = chunks(f"**{title}**\n{body}")
    thread_id, _ = post_in_thread(WEBHOOK, {**base, "content": parts[0]}, THREAD_FILE, DEFAULT_THREAD,
                                  new_thread={"name": THREAD_NAME, "tags": [TAGS["sealed"], TAGS["secret_lair"]]})
    for part in parts[1:]:
        time.sleep(1)
        post_webhook(WEBHOOK, {**base, "content": part}, f"?wait=true&thread_id={thread_id}")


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
    try:
        main()
    except Exception as e:  # never break the spoiler workflow
        log(f"Deals bot error: {e}")
        beat("deals", error=e)
