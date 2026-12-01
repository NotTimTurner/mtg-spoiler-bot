#!/usr/bin/env python3
"""
RSS news bot: posts new articles from a few RSS/Atom feeds to Discord news channels.

Replaces the 3-feed MonitoRSS free tier. Add a feed by adding a line to FEEDS.
Posts each article once and remembers it in rss_seen.json. The first time a
feed is seen, only its newest article is posted (the rest are marked seen) so
the channel isn't flooded. Never fails the workflow.

Env vars:
  GAMING_NEWS_WEBHOOK_URL   webhook in #gaming-news
  GUNPLA_NEWS_WEBHOOK_URL   webhook in #gunpla-news
  MTG_NEWS_WEBHOOK_URL      webhook in #mtg-news
  DEALS_DISCORD_WEBHOOK_URL webhook in #deals (forum) for the Slickdeals searches below
  DRY_RUN=1                 print instead of posting
"""
import html
import json
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from heartbeat import beat

# name, feed url, webhook env var, embed color
FEEDS = [
    ("Gematsu", "https://www.gematsu.com/feed", "GAMING_NEWS_WEBHOOK_URL", 0xE53935),
    ("Gundam Kits Collection", "https://www.gundamkitscollection.com/feeds/posts/default?alt=rss",
     "GUNPLA_NEWS_WEBHOOK_URL", 0xF57C00),
    # dormant until the MTG_NEWS_WEBHOOK_URL secret exists (MonitoRSS still posts MTG Rocks until then)
    ("MTG Rocks", "https://mtgrocks.com/feed/", "MTG_NEWS_WEBHOOK_URL", 0x8E24AA),
]

# Slickdeals searches posted into their own #deals forum thread (Tim, Nov 28 2026).
# MonitoRSS (3-feed free tier) already covers "magic the gathering booster" and
# "magic the gathering" into the "Slickdeals: MTG Sealed" thread; these add more.
SLICKDEALS = "https://slickdeals.net/newsearch.php?q={}&searcharea=deals&searchin=first&rss=1"
DEAL_THREAD = {
    "key": "thread:slickdeals_extra",         # shared seen list, so a deal found by 2 searches posts once
    "name": "Slickdeals: Secret Lair, Collector & Commander",
    "file": Path(__file__).with_name("slickdeals_thread.txt"),
    "tags": ["1572361864002666497", "1572361916251377806"],   # Sealed, Secret Lair (same IDs as deals_bot.py)
    "title_re": re.compile(r"magic|\bmtg\b|secret lair|commander deck|collector booster", re.I),
}
for _q in ("secret lair", "collector booster", "commander deck", "mtg"):
    FEEDS.append((f"Slickdeals: {_q}", SLICKDEALS.format(_q.replace(" ", "+")),
                  "DEALS_DISCORD_WEBHOOK_URL", 0x1E88E5, DEAL_THREAD))
STATE_FILE = Path(__file__).with_name("rss_seen.json")
MAX_PER_FEED = 3          # per run, so a busy feed can't flood the channel
MAX_AGE = timedelta(days=3)
KEEP = 300                # ids remembered per feed
DRY_RUN = os.environ.get("DRY_RUN") == "1"
UA = "Mozilla/5.0 (compatible; NotTimTurner-news-bot; +https://github.com/NotTimTurner/mtg-spoiler-bot)"
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
}


def text(el, path):
    found = el.find(path, NS)
    return (found.text or "").strip() if found is not None and found.text else ""


def clean(s, limit=280):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"\s+", " ", html.unescape(s)).strip()
    return s if len(s) <= limit else s[: limit - 1].rsplit(" ", 1)[0] + "…"


def parse_date(s):
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def find_image(item, body):
    for path in ("media:content", "media:thumbnail", "enclosure"):
        for el in item.findall(path, NS):
            url = el.get("url", "")
            kind = el.get("type", "") or el.get("medium", "") or "image"
            if url and ("image" in kind or re.search(r"\.(jpe?g|png|webp|gif)(\?|$)", url, re.I)):
                return url
    m = re.search(r'<img[^>]+src="([^"]+)"', body or "")
    return html.unescape(m.group(1)) if m else None


def parse_feed(raw):
    root = ET.fromstring(raw)
    items = []
    for it in root.iter("item"):  # RSS 2.0
        body = text(it, "content:encoded") or text(it, "description")
        items.append({
            "id": text(it, "guid") or text(it, "link"),
            "title": text(it, "title"),
            "link": text(it, "link"),
            "date": parse_date(text(it, "pubDate")),
            "summary": clean(text(it, "description") or body),
            "image": find_image(it, body),
        })
    for it in root.iter("{%s}entry" % NS["atom"]):  # Atom
        link = it.find("atom:link[@rel='alternate']", NS)
        if link is None:
            link = it.find("atom:link", NS)
        body = text(it, "atom:content") or text(it, "atom:summary")
        items.append({
            "id": text(it, "atom:id") or (link.get("href") if link is not None else ""),
            "title": text(it, "atom:title"),
            "link": link.get("href", "") if link is not None else "",
            "date": parse_date(text(it, "atom:published") or text(it, "atom:updated")),
            "summary": clean(text(it, "atom:summary") or body),
            "image": find_image(it, body),
        })
    return [i for i in items if i["id"] and i["title"]]


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, */*"})
    return urllib.request.urlopen(req, timeout=30).read()


def thread_post(webhook, payload, thread):
    """Post into the feed's forum thread; start the thread (and save its id) if it's missing."""
    tid = thread["file"].read_text().strip() if thread["file"].exists() else ""
    if tid:
        try:
            send(webhook + "?wait=true&thread_id=" + tid, payload)
            return
        except urllib.error.HTTPError as ex:
            print(f"RSS: thread {tid} unusable ({ex.code}); starting a new one")
    msg = send(webhook + "?wait=true", {**payload, "thread_name": thread["name"], "applied_tags": thread["tags"]})
    thread["file"].write_text(msg["channel_id"] + "\n")
    print(f"RSS: started thread {thread['name']!r}")


def send(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    raw = urllib.request.urlopen(req, timeout=30).read()
    return json.loads(raw) if raw else {}


def post(webhook, name, color, item, thread=None):
    embed = {
        "title": html.unescape(item["title"])[:256],
        "url": item["link"] or None,
        "description": item["summary"],
        "color": color,
        "footer": {"text": name},
    }
    if item["date"]:
        embed["timestamp"] = item["date"].astimezone(timezone.utc).isoformat()
    if item["image"]:
        embed["image"] = {"url": item["image"]}
    if DRY_RUN:
        print("WOULD POST:", name, "|", embed["title"], "|", item["link"], "| thread:" if thread else "", thread["name"] if thread else "")
        return
    payload = {"username": name[:80], "embeds": [embed], "allowed_mentions": {"parse": []}}
    if thread:
        thread_post(webhook, payload, thread)
    else:
        send(webhook, payload)
    time.sleep(2)


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    now = datetime.now(timezone.utc)
    total = 0
    feeds_ok, problem = 0, None
    for name, url, env, color, *rest in FEEDS:
        thread = rest[0] if rest else None
        webhook = os.environ.get(env, "")
        if not webhook and not DRY_RUN:
            print(f"RSS: {name}: {env} not set; skipping")
            continue
        try:
            items = parse_feed(fetch(url))
        except Exception as ex:
            print(f"RSS: {name}: fetch/parse error: {ex}")
            problem = f"{name}: fetch/parse error ({type(ex).__name__})"
            continue
        feeds_ok += 1
        first_run = name not in state
        seen = state.get(name, [])
        seen_set = set(seen)
        if thread:   # keep Magic deals only, and skip deals another search already posted
            items = [i for i in items if thread["title_re"].search(i["title"])]
            group = state.setdefault(thread["key"], [])
            group_set = set(group)
        new = [i for i in items if i["id"] not in seen_set and not (thread and i["link"] in group_set)]
        fresh = [i for i in new if not i["date"] or now - i["date"] <= MAX_AGE]
        fresh.sort(key=lambda i: i["date"] or now)  # oldest first, so channel reads in order
        to_post = fresh[-1:] if first_run else fresh[:MAX_PER_FEED]
        print(f"RSS: {name}: {len(items)} items, {len(new)} new, posting {len(to_post)}"
              + (" (first run)" if first_run else ""))
        posted_ids = set()
        for item in to_post:
            try:
                post(webhook, name, color, item, thread)
                posted_ids.add(item["id"]); total += 1
                if thread:
                    group.append(item["link"]); group_set.add(item["link"])
            except Exception as ex:
                print(f"RSS: {name}: post error: {ex}")
                break
        # remember posted items, stale items, and on first run everything
        for i in new:
            if i["id"] in posted_ids or first_run or i not in fresh:
                seen.append(i["id"])
        state[name] = seen[-KEEP:]
        if thread:
            if first_run:   # links seen on a first run count as already posted for the other searches too
                group.extend(i["link"] for i in new if i["link"] not in group_set)
            state[thread["key"]] = group[-KEEP:]
    if not DRY_RUN:
        STATE_FILE.write_text(json.dumps(state, indent=1) + "\n")
    print(f"RSS: {total} article(s) posted")
    beat("rss", ok=feeds_ok > 0, posted=0 if DRY_RUN else total, skip=problem)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never break the spoiler workflow
        print(f"RSS bot error: {ex}")
        beat("rss", error=ex)
