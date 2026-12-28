#!/usr/bin/env python3
"""
Arena daily deals bot: posts @mtgadailydeals.com's daily Bluesky post to the
#deals forum (Arena tag) with the deals image shown in the post.

Replaces the MonitoRSS feed, whose Bluesky RSS has no image. Reads the public
Bluesky API (no login), posts each "Daily Deals" post once, and remembers what
it posted in arena_seen.json. Never fails the workflow.

All days go into ONE forum thread (Tim's request, Nov 18 2026): the thread ID is
in arena_thread.txt (falls back to DEFAULT_THREAD). If posting there fails (thread
deleted or locked), the bot starts a new "Arena Daily Deals" thread and saves its ID.

Env vars:
  DEALS_DISCORD_WEBHOOK_URL  webhook in the #deals forum (same one deals_bot.py uses)
  DRY_RUN=1                  print instead of posting
"""
import html
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from botkit import (DISCORD_UA, HERE, beat, dry_run, env, get_json, load_json, log, open_url, post_in_thread,
                    read_thread_id, save_json)

ACTOR = "mtgadailydeals.com"
FEED_URL = ("https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?"
            + urllib.parse.urlencode({"actor": ACTOR, "limit": 10, "filter": "posts_no_replies"}))
STATE_FILE = HERE / "arena_seen.json"
ARENA_TAG = "1572361945103990885"   # "Arena" tag in the #deals forum
THREAD_FILE = HERE / "arena_thread.txt"
DEFAULT_THREAD = "1572653988241739797"  # "Arena Daily Deals" post in #deals
THREAD_NAME = "Arena Daily Deals"
ARENA_ROLE = "1587138235396661480"   # @Arena deals: opt-in (Channels & Roles), pinged when Gold or Gems are on sale
SITE_DAY = "https://mtgadailydeals.com/day/{}"
MAX_AGE = timedelta(days=2)
MAX_POSTS = 3
UA = DISCORD_UA
WEBHOOK = env("DEALS_DISCORD_WEBHOOK_URL")
DRY_RUN = dry_run()


def download(url):
    with open_url(url, headers={"User-Agent": UA}, timeout=60) as r:
        return r.read(), r.headers.get_content_type()


def attach_image(payload, image):
    """Set the embed to show an uploaded image (Discord won't render cdn.bsky.app links in
    embeds). Returns the attachment for post_in_thread, or None with no image."""
    if not image:
        return None
    body, itype = image
    ext = {"image/png": "png", "image/webp": "webp"}.get(itype, "jpg")
    name = f"arena-deals.{ext}"
    payload["embeds"][0]["image"] = {"url": f"attachment://{name}"}
    payload["attachments"] = [{"id": 0, "filename": name}]
    return body, itype, name, "----arenadeals"


def currency_deals(text, day):
    """Gold/Gems bundles on sale that day, e.g. ["550 Gold (10 gems, was 100)"].
    Uses the full list on mtgadailydeals.com (the Bluesky text cuts off with "+2 more"),
    and falls back to the Bluesky text if the site can't be read."""
    found = []
    try:
        page = download(SITE_DAY.format(day))[0].decode("utf-8", "replace")
        for chunk in page.split("<li")[1:]:
            m = re.search(r'card/(\d+)-(gold|gems)"', chunk)
            if not m:
                continue
            words = html.unescape(re.sub(r"<[^>]+>", " ", chunk))
            words = re.sub(r"\s+", " ", words)
            item = f"{m.group(1)} {m.group(2).title()}"
            price = re.search(r"Gems\s*([\d,]+)\s*was\s*([\d,]+)", words)
            if price:
                item += f" ({price.group(1)} gems, was {price.group(2)})"
            found.append(item)
    except Exception as e:
        log(f"Couldn't read the deals site: {e}")
    if not found:
        found = [f"{n} {w.title()}" for n, w in
                 re.findall(r"(?<![\w,])(\d[\d,]*)\s+(gold|gems)\b", text, re.I)]
    return list(dict.fromkeys(found))


def main():
    if not WEBHOOK and not DRY_RUN:
        log("DEALS_DISCORD_WEBHOOK_URL not set; skipping Arena deals")
        beat("arena", skip="DEALS_DISCORD_WEBHOOK_URL not set")
        return
    seen = load_json(STATE_FILE, [])
    feed = get_json(FEED_URL, headers={"User-Agent": UA, "Accept": "application/json"}).get("feed", [])
    now = datetime.now(timezone.utc)
    new = []
    for item in feed:
        if "reason" in item:            # skip reposts / pinned-post markers
            continue
        p = item["post"]
        rec = p.get("record", {})
        text = rec.get("text", "")
        if p["uri"] in seen or "daily deals" not in text.lower():
            continue
        created = datetime.fromisoformat(rec.get("createdAt", "").replace("Z", "+00:00"))
        if now - created > MAX_AGE:
            seen.append(p["uri"])       # old: remember silently
            continue
        new.append((created, p, text))
    new.sort(key=lambda x: x[0])
    log(f"Arena deals: {len(feed)} posts checked, {len(new)} new")

    for created, p, text in new[:MAX_POSTS]:
        rkey = p["uri"].rsplit("/", 1)[-1]
        web = f"https://bsky.app/profile/{ACTOR}/post/{rkey}"
        images = (p.get("embed") or {}).get("images") or []
        lines = text.split("\n")
        title_line = lines[0].strip() or "MTG Arena Daily Deals"
        body = "\n".join(lines[1:]).strip()
        embed = {
            "title": title_line[:256],
            "url": web,
            "description": body[:4000],
            "color": 0xE67E22,
            "footer": {"text": f"@{ACTOR} on Bluesky"},
            "timestamp": created.isoformat(),
        }
        image = None
        if images:
            try:
                image = download(images[0]["fullsize"])
            except Exception as e:
                log(f"Couldn't download the deals image: {e}")
        day = created.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        currency = currency_deals(text, day)
        if currency:
            base_extra = {"content": f"<@&{ARENA_ROLE}> 💰 Gold/Gems deal today: " + ", ".join(currency),
                          "allowed_mentions": {"roles": [ARENA_ROLE]}}
            log("Gold/Gems on sale:", ", ".join(currency))
        else:
            base_extra = {}
        thread_id = read_thread_id(THREAD_FILE, DEFAULT_THREAD)
        base = {"username": "Arena Daily Deals", "allowed_mentions": {"parse": []}, **base_extra}
        if DRY_RUN:
            log(json.dumps({"thread_id": thread_id, "content": base.get("content"), "embed": embed,
                            "image_bytes": len(image[0]) if image else 0}, indent=1))
        else:
            payload = {**base, "embeds": [embed]}
            tid, started = post_in_thread(WEBHOOK, payload, THREAD_FILE, DEFAULT_THREAD,
                                          new_thread={"name": THREAD_NAME, "tags": [ARENA_TAG]},
                                          attachment=attach_image(payload, image), timeout=60)
            log(f"New thread: {tid}" if started else f"Posted {title_line} in thread {tid}")
        seen.append(p["uri"])
        if not DRY_RUN:  # save as we go, so a later failure can't re-post this one
            save_json(STATE_FILE, seen[-200:])
        time.sleep(2)

    if not DRY_RUN:
        save_json(STATE_FILE, seen[-200:])
    beat("arena", ok=True, posted=0 if DRY_RUN else len(new[:MAX_POSTS]))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never break the spoiler workflow
        log(f"Arena deals bot error: {e}")
        beat("arena", error=e)
