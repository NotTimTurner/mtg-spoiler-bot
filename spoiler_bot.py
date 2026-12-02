#!/usr/bin/env python3
"""
MTG Spoiler Bot: posts newly spoiled cards from Scryfall to a Discord webhook.

- Watches every set releasing in the future (plus sets released in the last
  GRACE_DAYS days, to catch late additions). Token/memorabilia sets are skipped.
- Remembers what it already posted in seen.json, so each card is posted once.
- First run (no seen.json yet) just records the existing cards without posting,
  so the channel doesn't get flooded with hundreds of cards.

Env vars:
  DISCORD_WEBHOOK_URL  required (unless DRY_RUN=1)
  DRY_RUN=1            print what would be posted instead of posting
  MAX_POSTS            max cards per run (default 15; the rest go next run)
"""
import sys
import time
import urllib.parse
from datetime import date, timedelta

from botkit import HERE, Pacer, beat, dry_run, env, get_json_retry, load_json, log, post_webhook, save_json

SCRYFALL = "https://api.scryfall.com"
HEADERS = {"User-Agent": "MTGSpoilerDiscordBot/1.0", "Accept": "application/json"}
STATE_FILE = HERE / "seen.json"
GRACE_DAYS = 7
SKIP_SET_TYPES = {"token", "memorabilia", "minigame"}
SKIP_REPRINTS_IN = {"commander"}  # in these set types, only post brand-new cards
# Sets that never "release" because new drops keep being added to them (Secret Lair,
# Secret Lair Promo, where RCQ / Regional Championship promos are added, and
# Spotlight Series promos).
# These are always watched, but only cards dated within the window are checked.
# Yearly promo sets are dated Jan 1 but get new promos all year, so this year's
# and next year's are always watched too (MagicFest pfYY, Wizards Play Network
# pwYY), plus Store Championships (sch).
_YY = date.today().year % 100
ALWAYS_WATCH = {"sld", "slp", "pspl", "sch"} | {
    f"{p}{y:02d}" for p in ("pf", "pw") for y in (_YY, _YY + 1)
}
MAX_POSTS = int(env("MAX_POSTS") or "15")
DRY_RUN = dry_run()
WEBHOOK = env("DISCORD_WEBHOOK_URL")

# Discord embed colors by card color
COLORS = {"W": 0xF8F6D8, "U": 0x0E68AB, "B": 0x150B00, "R": 0xD3202A, "G": 0x00733E}
MULTI, COLORLESS = 0xCFB53B, 0x9E9E9E


_pacer = Pacer()


def scryfall(url):
    # Scryfall rate limits: about 2 requests/second for /cards/search (and /cards/named,
    # /cards/collection), 10/second for everything else. Going over returns 429 and a
    # roughly 30-second penalty, so keep a steady gap between requests.
    gap = 0.6 if "/cards/" in url else 0.15
    _pacer.wait(gap)
    # Scryfall's CDN can serve the same URL from cache for hours, so make each run's URL unique.
    url += ("&" if "?" in url else "?") + f"_={int(time.time())}"
    # 4 tries for brief network hiccups and Scryfall server errors; 404 = search with no results
    return get_json_retry(url, HEADERS, attempts=4, pacer=_pacer, not_found={"data": [], "has_more": False},
                          label="Scryfall")


def watched_sets():
    cutoff = (date.today() - timedelta(days=GRACE_DAYS)).isoformat()
    sets = scryfall(f"{SCRYFALL}/sets")["data"]
    return [
        s for s in sets
        if s["code"] in ALWAYS_WATCH or (
            s.get("released_at", "0000") >= cutoff
            and s.get("set_type") not in SKIP_SET_TYPES
            and not s.get("digital")
        )
    ]


def cards_in_set(code):
    query = f"e:{code}"
    if code in ALWAYS_WATCH:
        cutoff = (date.today() - timedelta(days=GRACE_DAYS)).isoformat()
        query += f" date>={cutoff}"
    # include_extras: brand-new previews often aren't tagged as paper cards yet,
    # and Scryfall's default search hides them until they are.
    q = urllib.parse.urlencode({
        "q": query, "unique": "prints", "order": "spoiled", "dir": "asc",
        "include_extras": "true", "include_variations": "true",
    })
    url = f"{SCRYFALL}/cards/search?{q}"
    cards = []
    while url:
        page = scryfall(url)
        cards.extend(page.get("data", []))
        url = page.get("next_page") if page.get("has_more") else None
    return cards


def oracle_id(card):
    return card.get("oracle_id") or (card.get("card_faces") or [{}])[0].get("oracle_id")


def older_printings(oracle_ids, released_at):
    """Return the oracle IDs that were printed in any set released before `released_at`.

    Scryfall's `reprint` flag is often wrong for brand-new previews, so we check
    for earlier printings directly.
    """
    found = set()
    ids = [o for o in oracle_ids if o]
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        query = f"date<{released_at} (" + " or ".join(f"oracleid:{o}" for o in chunk) + ")"
        params = urllib.parse.urlencode({"q": query, "unique": "cards", "include_extras": "true"})
        url = f"{SCRYFALL}/cards/search?{params}"
        while url:
            page = scryfall(url)
            found.update(oracle_id(c) for c in page.get("data", []))
            url = page.get("next_page") if page.get("has_more") else None
    return found


def has_real_image(card):
    """False while Scryfall only has its "Card image coming right up!" placeholder.

    Those cards are left out of seen.json so a later run posts them once the art is up.
    """
    if card.get("image_status") in ("missing", "placeholder"):
        return False
    faces = card.get("card_faces") or [card]
    return bool((card.get("image_uris") or faces[0].get("image_uris") or {}).get("normal"))


ALT_FRAME_EFFECTS = {"extendedart", "showcase", "inverted", "etched", "shatteredglass", "fullart"}


def is_alt_art(card):
    """Collector-booster style versions: extended, borderless, showcase, full art, etc."""
    return bool(
        ALT_FRAME_EFFECTS & set(card.get("frame_effects") or [])
        or card.get("border_color") == "borderless"
        or card.get("full_art")
        or card.get("variation")
        or "boosterfun" in (card.get("promo_types") or [])
    )


def card_text(face):
    lines = [f"**{face.get('type_line', '')}**"]
    if face.get("oracle_text"):
        lines.append(face["oracle_text"])
    if "power" in face:
        lines.append(f"*{face['power']}/{face['toughness']}*")
    if "loyalty" in face:
        lines.append(f"*Loyalty: {face['loyalty']}*")
    return "\n".join(lines)


def to_embed(card, set_name):
    faces = card.get("card_faces") or [card]
    image = (card.get("image_uris") or faces[0].get("image_uris") or {}).get("normal")
    if len(faces) > 1:
        desc = "\n\n".join(f"__{f['name']}__ {f.get('mana_cost', '')}\n{card_text(f)}" for f in faces)
        title = card["name"]
    else:
        desc = card_text(card)
        title = f"{card['name']} {card.get('mana_cost', '')}".strip()
    colors = card.get("colors") or faces[0].get("colors") or []
    color = COLORS.get(colors[0], COLORLESS) if len(colors) == 1 else (MULTI if colors else COLORLESS)
    embed = {
        "title": title[:256],
        "url": card.get("scryfall_uri"),
        "description": desc[:4000],
        "color": color,
        "footer": {"text": f"{set_name} · {card.get('rarity', '').title()}"},
    }
    if image:
        embed["image"] = {"url": image}
    return embed


def post_embeds(embeds):
    # up to 5 tries, waiting out Discord's retry_after when rate limited
    post_webhook(WEBHOOK, {"username": "MTG Spoilers", "embeds": embeds}, ua=HEADERS["User-Agent"],
                 rate_limit_retries=5)


def main():
    if not WEBHOOK and not DRY_RUN:
        beat("spoilers", skip="DISCORD_WEBHOOK_URL not set")
        sys.exit("DISCORD_WEBHOOK_URL is not set")

    first_run = not STATE_FILE.exists()
    seen = load_json(STATE_FILE, {})

    sets = watched_sets()
    log(f"Watching {len(sets)} sets: {', '.join(s['code'].upper() for s in sets)}")

    new = []  # (set_code, card, set_name)
    new_seen = {}
    shown = set()  # oracle IDs of cards already posted (any version)
    for s in sets:
        code = s["code"]
        already = set(seen.get(code, []))
        new_seen[code] = list(already)
        cards = cards_in_set(code)
        shown.update(oracle_id(c) for c in cards if c["id"] in already)
        fresh = [c for c in cards if c["id"] not in already]
        if s.get("set_type") in SKIP_REPRINTS_IN and fresh:
            old = older_printings({oracle_id(c) for c in fresh}, s["released_at"])
            reprints = [c for c in fresh if c.get("reprint") or oracle_id(c) in old]
            new_seen[code].extend(c["id"] for c in reprints)  # skip them for good
            fresh = [c for c in fresh if c not in reprints]
            if reprints:
                log(f"{code.upper()}: skipped {len(reprints)} reprints")
        new.extend((code, c, s["name"]) for c in fresh)

    # Cards with no real image yet aren't marked seen, so they're picked up on a later run.
    waiting = [x for x in new if not has_real_image(x[1])]
    new = [x for x in new if has_real_image(x[1])]
    if waiting:
        log(f"Waiting on images for {len(waiting)} cards: "
              + ", ".join(f"{c['name']} ({code.upper()})" for code, c, _ in waiting[:10]))

    # One post per card. Fresh previews carry no frame data (alt arts look like plain
    # black-border cards), so the lowest collector number wins and every other version
    # of that card -- borderless, showcase, extended, etc. -- is skipped.
    def rank(card):
        num = "".join(ch for ch in card.get("collector_number", "") if ch.isdigit())
        return (is_alt_art(card), int(num or 10**6))

    best = {}  # oracle id -> best version among cards posting now or waiting on an image
    for _, c, _ in new + waiting:
        oid = oracle_id(c)
        if oid not in best or rank(c) < rank(best[oid]):
            best[oid] = c
    keep, dupes, held = [], [], []
    for x in new:
        oid = oracle_id(x[1])
        if oid in shown:
            dupes.append(x)
        elif best[oid] is x[1]:
            keep.append(x)
        elif any(best[oid] is w[1] for w in waiting):
            held.append(x)  # wait for the regular version's image, then post that one
        else:
            dupes.append(x)
    for code, card, _ in dupes:
        new_seen[code].append(card["id"])
    new = keep
    if dupes:
        log(f"Skipped {len(dupes)} alternate versions of cards: "
              + ", ".join(f"{c['name']} #{c.get('collector_number')}" for _, c, _ in dupes[:10]))
    if held:
        log(f"Holding {len(held)} alternate versions until the regular card has an image")

    if first_run:
        for code, card, _ in new:
            new_seen[code].append(card["id"])
        log(f"First run: recorded {len(new)} existing cards, posted nothing.")
    else:
        to_post = new[:MAX_POSTS]
        log(f"{len(new)} new cards; posting {len(to_post)} this run.")
        for i in range(0, len(to_post), 10):  # Discord allows 10 embeds per message
            batch = to_post[i:i + 10]
            embeds = [to_embed(c, n) for _, c, n in batch]
            if DRY_RUN:
                for e in embeds:
                    log(" -", e["title"], "|", e["footer"]["text"])
            else:
                post_embeds(embeds)
                time.sleep(2)
            for code, card, _ in batch:  # mark seen only after a successful post
                new_seen[code].append(card["id"])
            if not DRY_RUN:  # save as we go, so a later failed batch can't re-post this one
                save_json(STATE_FILE, new_seen, sort_keys=True, newline=False)

    # Sets that left the watch window are dropped, which keeps the file small.
    # A dry run saves nothing (it used to mark cards seen without posting them).
    if not DRY_RUN:
        save_json(STATE_FILE, new_seen, sort_keys=True, newline=False)
    beat("spoilers", ok=True, posted=0 if first_run or DRY_RUN else len(to_post))


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        beat("spoilers", error=ex)
        raise
