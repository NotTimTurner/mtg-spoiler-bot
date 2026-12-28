#!/usr/bin/env python3
"""
Video bot: everything the YouTube channel posts to #new-videos on Discord.

1. Alerts: one message per new public video, pinging the opt-in "New videos" role.
2. Lore watch order: a card listing every "Lore TL;DR" video in release order (which is
   story order), edited in place when a new one goes up. Long lists continue on more cards.
3. Pack a Day scoreboard: a card with packs opened, money spent and pulled, the best pull
   and each box's progress, edited in place. It only counts packs whose video is already
   public, so it never spoils one.

Videos come from the YouTube Data API when YOUTUBE_API_KEY is set, and from the channel's
RSS feed when it isn't or the API fails (the feed alone has long outages). Pack results come
from pack_results.enc, encrypted with GAME_STATE_KEY because this repo is public and the
file covers packs that haven't aired; make it with seal_pack_results.py.

The first run marks existing videos as seen without announcing them. Remembers what it
posted in video_state.json. Never fails the workflow.

Env vars:
  VIDEOS_WEBHOOK_URL  webhook in #new-videos (nothing runs until it's set)
  VIDEOS_ROLE_ID      id of the "New videos" role (unset: alerts don't ping)
  YOUTUBE_API_KEY     YouTube Data API v3 key
  GAME_STATE_KEY      decrypts pack_results.enc (unset: no scoreboard)
  DRY_RUN=1           print instead of posting, save nothing
"""
import json
import re
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from botkit import (DISCORD_UA, HERE, beat, dry_run, env, get_bytes, get_json, load_json, log, post_webhook,
                    save_json)

CHANNEL_ID = "UC7xCqu2pqm0trlfiLnuni4g"
UPLOADS = "UU" + CHANNEL_ID[2:]
API_URL = f"https://www.googleapis.com/youtube/v3/playlistItems?part=snippet,contentDetails,status&maxResults=25&playlistId={UPLOADS}"
FEED_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}

STATE_FILE = HERE / "video_state.json"
RESULTS_FILE = HERE / "pack_results.enc"
SERIES_START = datetime(2027, 1, 1, tzinfo=timezone.utc)   # older Pack a Day and lore videos aren't part of these series
ALERT_WITHIN = timedelta(days=2)   # an older video that turns public again is not news
LORE_RE = re.compile(r"\bLore TL;DR\b", re.I)
PACK_RE = re.compile(r"#(\d+)\s*\|\s*Pack a Day\b", re.I)
LORE_PER_CARD = 35                 # keeps a card under Discord's 4,096-character description limit
ORANGE, BLUE = 0xF57C00, 0x3F6FB5
DRY_RUN = dry_run()


# ---------- YouTube ----------

def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def from_api(key):
    items = get_json(API_URL, {"X-Goog-Api-Key": key})["items"]
    return [{"id": i["contentDetails"]["videoId"], "title": i["snippet"]["title"],
             "at": i["contentDetails"]["videoPublishedAt"]}
            for i in items
            if i["status"]["privacyStatus"] == "public" and i["contentDetails"].get("videoPublishedAt")]


def from_feed():
    root = ET.fromstring(get_bytes(FEED_URL, {"User-Agent": DISCORD_UA}))
    return [{"id": e.findtext("yt:videoId", namespaces=NS), "title": e.findtext("a:title", namespaces=NS),
             "at": e.findtext("a:published", namespaces=NS)}
            for e in root.findall("a:entry", NS)]


def fetch_videos():
    """The channel's newest public videos, oldest first."""
    key = env("YOUTUBE_API_KEY", strip=True)
    videos = None
    if key:
        try:
            videos = from_api(key)
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as ex:
            log(f"Videos: YouTube API failed ({type(ex).__name__}); trying the RSS feed")
    if videos is None:
        videos = from_feed()
    return sorted(videos, key=lambda v: parse_time(v["at"]))


# ---------- Discord ----------

def send(webhook, payload, message_id=None):
    """Post a message, or edit message_id. A deleted message is posted again. Returns the id."""
    payload = {"username": "NotTimTurner Videos", "allowed_mentions": {"parse": []}, **payload}
    if DRY_RUN:
        log("WOULD", "EDIT" if message_id else "POST", json.dumps(payload, indent=1, ensure_ascii=False))
        return message_id or "dry-run"
    if message_id:
        try:
            post_webhook(f"{webhook}/messages/{message_id}", payload, method="PATCH", rate_limit_retries=3)
            return message_id
        except urllib.error.HTTPError as ex:
            if ex.code != 404:
                raise
    return post_webhook(webhook, payload, "?wait=true", rate_limit_retries=3)["id"]


def alert_payload(video, role):
    ping = f"<@&{role}> " if role else ""
    payload = {"content": f"{ping}**{video['title']}**\nhttps://www.youtube.com/watch?v={video['id']}"}
    if role:
        payload["allowed_mentions"] = {"roles": [role]}
    return payload


def update_card(webhook, state, name, payload):
    """Post or edit the card `name`, only when its contents changed."""
    card = state.setdefault("cards", {}).get(name, {})
    if card.get("payload") == payload:
        return False
    state["cards"][name] = {"id": send(webhook, payload, card.get("id")), "payload": payload}
    return True


# ---------- series ----------

def remember_series(state, video):
    """File a video under its series. A re-upload with the same title replaces the old one."""
    if parse_time(video["at"]) < SERIES_START:
        return
    pack = PACK_RE.search(video["title"])
    if pack:
        packs = state.setdefault("packs", {})
        for n in [n for n, vid in packs.items() if vid == video["id"] and n != pack.group(1)]:
            del packs[n]   # the number in the title was corrected: the wrong pack hasn't aired
        packs[pack.group(1)] = video["id"]
    elif LORE_RE.search(video["title"]):
        lore = state.setdefault("lore", [])
        for entry in lore:
            if entry["id"] == video["id"] or entry["title"] == video["title"]:
                entry.update(id=video["id"], title=video["title"])
                return
        lore.append({"id": video["id"], "title": video["title"]})


def lore_name(title):
    """"Gideon Jura's Origin: MTG Lore in 2 Minutes | Lore TL;DR" -> "Gideon Jura's Origin"."""
    name = title.split("|")[0]
    return re.sub(r":\s*MTG Lore in .*$", "", name, flags=re.I).strip().replace("[", "(").replace("]", ")")


def lore_payloads(lore):
    cards = []
    for start in range(0, len(lore), LORE_PER_CARD):
        lines = [f"{n}. [{lore_name(v['title'])}](https://youtu.be/{v['id']})"
                 for n, v in enumerate(lore[start:start + LORE_PER_CARD], start + 1)]
        heading = "📖 MTG Lore TL;DR: watch in this order" if start == 0 else "📖 MTG Lore TL;DR, continued"
        cards.append({"embeds": [{"title": heading, "description": "\n".join(lines), "color": BLUE}]})
    return cards


def load_results():
    key = env("GAME_STATE_KEY", strip=True)
    if not key or not RESULTS_FILE.exists():
        return {}
    from cryptography.fernet import Fernet
    return json.loads(Fernet(key.encode()).decrypt(RESULTS_FILE.read_bytes().strip()))


def money(amount):
    return f"-${-amount:,.2f}" if amount < 0 else f"${amount:,.2f}"


def score_payload(packs, results):
    """The scoreboard for the packs that have aired, or None when none has a result."""
    aired = [results[n] for n in sorted(packs, key=int) if n in results]
    if not aired:
        return None
    spent = sum(p["paid"] for p in aired)
    pulled = sum(p["value"] for p in aired)
    best = max(aired, key=lambda p: p["best_price"])
    boxes = {}
    for p in aired:
        if p.get("box"):
            boxes[p["set"], p["box"]["box"]] = p     # the latest pack from each box
    net = round(pulled - spent, 2)
    fields = [
        {"name": "Packs opened", "value": str(len(aired)), "inline": True},
        {"name": "Spent", "value": money(spent), "inline": True},
        {"name": "Pulled", "value": money(pulled), "inline": True},
        {"name": "Overall", "value": f"{'Up' if net >= 0 else 'Down'} {money(abs(net))}", "inline": True},
        {"name": "Best pull", "value": f"{best['best']} ({money(best['best_price'])}, pack {best['pack']})", "inline": True},
    ]
    if boxes:
        fields.append({"name": "Boxes", "value": "\n".join(
            f"**{p['set']}**: pack {p['box']['pack_in_box']} of {p['box']['box_packs']}, "
            f"{money(p['box']['pulled'])} back of {money(p['box']['cost'])}" for p in boxes.values())[:1024]})
    return {"embeds": [{"title": "📦 Pack a Day scoreboard", "color": ORANGE, "fields": fields,
                        "footer": {"text": "Prices are from when each pack was opened. Cards under $0.25 don't count."}}]}


# ---------- main ----------

def run(webhook):
    """Returns how many messages went out."""
    state = load_json(STATE_FILE, None)
    first_run = state is None
    state = state or {"seen": []}
    role = env("VIDEOS_ROLE_ID", strip=True)
    now = datetime.now(timezone.utc)
    posted = 0

    def save():
        if not DRY_RUN:
            save_json(STATE_FILE, state)

    for video in fetch_videos():
        remember_series(state, video)
        if video["id"] in state["seen"]:
            continue
        if not first_run and now - parse_time(video["at"]) <= ALERT_WITHIN:
            send(webhook, alert_payload(video, role))
            posted += 1
        state["seen"] = (state["seen"] + [video["id"]])[-200:]
        if not first_run:
            save()                      # after each alert, so a later problem can't repeat it
    save()

    for n, payload in enumerate(lore_payloads(state.get("lore", [])), 1):
        posted += update_card(webhook, state, f"lore{n}", payload)
        save()
    score = score_payload(state.get("packs", {}), load_results())
    if score:
        posted += update_card(webhook, state, "score", score)
        save()
    return posted


def main():
    webhook = env("VIDEOS_WEBHOOK_URL", strip=True)
    if not webhook and not DRY_RUN:
        log("VIDEOS_WEBHOOK_URL not set; skipping videos")
        beat("videos", skip="VIDEOS_WEBHOOK_URL not set")
        return
    posted = run(webhook)
    log(f"Videos: {posted} message(s)")
    beat("videos", ok=True, posted=posted)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        log(f"Video bot problem: {type(ex).__name__}: {ex}")
        beat("videos", error=ex)
