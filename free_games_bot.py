#!/usr/bin/env python3
"""
Free games bot: posts free-to-keep PC games (Epic, Steam, GOG) to #gaming.

Data: GamerPower API (gamerpower.com/api). Posts each giveaway once.
Skips giveaways published more than MAX_AGE_DAYS ago, so the first run
doesn't dig up old ones. Remembers what it posted in free_games_seen.json.
Never fails the workflow.

Env vars:
  FREE_GAMES_WEBHOOK_URL  webhook in #gaming
  DRY_RUN=1               print instead of posting
"""
import json
import time
from datetime import datetime, timedelta, timezone

from botkit import DISCORD_UA, HERE, beat, dry_run, env, get_json, load_json, log, post_webhook, save_json

API = "https://www.gamerpower.com/api/filter?platform=epic-games-store.steam.gog&type=game"
STATE_FILE = HERE / "free_games_seen.json"
MAX_AGE_DAYS = 14
MAX_POSTS = 6
WEBHOOK = env("FREE_GAMES_WEBHOOK_URL")
DRY_RUN = dry_run()
UA = DISCORD_UA
COLORS = {"Epic Games Store": 0x2F2F2F, "Steam": 0x1B2838, "GOG": 0x86328A}


def store(platforms):
    for name in COLORS:
        if name in platforms:
            return name
    return platforms


def main():
    if not WEBHOOK and not DRY_RUN:
        log("FREE_GAMES_WEBHOOK_URL not set; skipping free games")
        beat("free_games", skip="FREE_GAMES_WEBHOOK_URL not set")
        return
    seen = load_json(STATE_FILE, [])
    seen_set = set(seen)
    data = get_json(API, headers={"User-Agent": UA, "Accept": "application/json"})
    if not isinstance(data, list):
        log(f"GamerPower returned no list: {data}")
        beat("free_games", skip="GamerPower returned no list")
        return
    cutoff = datetime.now() - timedelta(days=MAX_AGE_DAYS)
    new = []
    for g in data:
        if not g.get("id") or not g.get("title"):
            continue   # can't be remembered or shown
        gid = str(g["id"])
        if gid in seen_set or g.get("status") != "Active":
            continue
        try:
            published = datetime.strptime(g["published_date"], "%Y-%m-%d %H:%M:%S")
        except (KeyError, ValueError):
            published = datetime.now()
        if published < cutoff:
            seen.append(gid); seen_set.add(gid)  # too old to announce; remember quietly
            continue
        new.append(g)
    log(f"Free games: {len(data)} active, {len(new)} new")
    count = 0
    for g in new[:MAX_POSTS]:
        shop = store(g.get("platforms", ""))
        title = g["title"].replace(" Giveaway", "").replace(" Key", "")
        lines = [f"**Free on {shop}**" + (f" (normally {g['worth']})" if g.get("worth") not in (None, "", "N/A") else "")]
        if g.get("end_date") and g["end_date"] != "N/A":
            try:  # an odd date format used to crash every run and block all later giveaways
                end = datetime.strptime(g["end_date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                # Discord date tag + live countdown. GamerPower gives no time zone; UTC is assumed,
                # so the date is shown (not the hour), and the countdown is right to within hours.
                ts = int(end.timestamp())
                lines.append(f"Ends <t:{ts}:D> (<t:{ts}:R>)")
            except (TypeError, ValueError):
                log(f"Free games: couldn't read end date {g['end_date']!r} for {title!r}; posting without it")
        if g.get("description"):
            lines.append(g["description"][:300])
        embed = {
            "title": title[:256], "url": g.get("open_giveaway_url") or g.get("gamerpower_url"),
            "description": "\n".join(lines),
            "color": COLORS.get(shop, 0x5865F2),
            "footer": {"text": "Free to keep · via GamerPower"},
        }
        if g.get("image"):
            embed["image"] = {"url": g["image"]}
        if DRY_RUN:
            log(json.dumps(embed, indent=1))
        else:
            post_webhook(WEBHOOK, {"username": "Free Games", "embeds": [embed], "allowed_mentions": {"parse": []}})
            time.sleep(2)
        seen.append(str(g["id"])); seen_set.add(str(g["id"])); count += 1
        if not DRY_RUN:
            save_json(STATE_FILE, seen[-500:])
    if not DRY_RUN:
        save_json(STATE_FILE, seen[-500:])
    log(f"{count} free game(s) posted")
    beat("free_games", ok=True, posted=0 if DRY_RUN else count)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never break the spoiler workflow
        log(f"Free games bot error: {ex}")
        beat("free_games", error=ex)
