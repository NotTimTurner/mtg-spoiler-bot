#!/usr/bin/env python3
"""
MTG Spoiler Bot: posts newly spoiled cards from Scryfall to a Discord webhook.

- Watches every set releasing in the future (plus sets released in the last
  GRACE_DAYS days, to catch late additions). Token/memorabilia sets are skipped.
- Remembers what it already posted in seen.json, so each card is posted once.
- First run (no seen.json yet) just records the existing cards without posting,
  so the channel doesn't get flooded with hundreds of cards.
- Release reminders (release_reminders(), from the same /sets data): a heads-up
  a few days before a set's prerelease weekend, and an "out today" post on
  release day. Remembered in release_reminders.json, so each is posted once.

Env vars:
  DISCORD_WEBHOOK_URL  required (unless DRY_RUN=1)
  DRY_RUN=1            print what would be posted instead of posting
  MAX_POSTS            max cards per run (default 15; the rest go next run)
"""
import sys
import time
import urllib.parse
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from botkit import HERE, Pacer, beat, dry_run, env, get_json_retry, load_json, log, post_webhook, save_json

SCRYFALL = "https://api.scryfall.com"
HEADERS = {"User-Agent": "MTGSpoilerDiscordBot/1.0", "Accept": "application/json"}
STATE_FILE = HERE / "seen.json"
REMINDER_FILE = HERE / "release_reminders.json"
ET = ZoneInfo("America/New_York")
# Release reminders: which sets count, and when to post.
RELEASE_TYPES = {"expansion", "core", "masters", "draft_innovation", "commander", "funny"}
PRERELEASE_TYPES = {"expansion", "core", "draft_innovation"}   # the sets that get prerelease events
PRERELEASE_LEAD = 7        # prerelease weekend starts this many days before release (Wizards' usual schedule)
PRERELEASE_NOTICE = 4      # post the prerelease heads-up this many days before it starts
RELEASE_POST_HOUR = 8      # release-day post at/after 8 AM ET (a missed one still posts the next day)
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


def watched_sets(sets):
    cutoff = (date.today() - timedelta(days=GRACE_DAYS)).isoformat()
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


def day_tag(d, style="D"):
    """Discord date tag for a calendar day (noon ET, so no reader sees the day before)."""
    ts = int(datetime.combine(d, dtime(12), ET).timestamp())
    return f"<t:{ts}:{style}>"


def due_reminders(sets, now, done):
    """[(key, embed)] for reminders that are due at `now` (ET) and not in `done` (already posted)."""
    today = now.date()
    paper = []
    for s in sets:
        try:
            released = date.fromisoformat(s.get("released_at", ""))
        except ValueError:
            continue
        if s.get("digital") or s.get("set_type") not in RELEASE_TYPES:
            continue
        paper.append((released, s))
    out = []

    # Prerelease heads-up: main sets only (not their Commander decks or other subsets).
    for released, s in paper:
        if s.get("set_type") not in PRERELEASE_TYPES or s.get("parent_set_code"):
            continue
        pre = released - timedelta(days=PRERELEASE_LEAD)
        key = f"pre:{s['code']}"
        # from PRERELEASE_NOTICE days before the weekend through its Saturday
        if key in done or not (pre - timedelta(days=PRERELEASE_NOTICE) <= today <= pre + timedelta(days=1)):
            continue
        out.append((key, {
            "title": f"{s['name']} prerelease weekend",
            "url": s.get("scryfall_uri"),
            "description": (f"Prerelease events start {day_tag(pre)} ({day_tag(pre, 'R')}), the week before "
                            f"the {day_tag(released)} release.\nPrerelease dates follow Wizards' usual schedule; "
                            "check your local store for times and sign-ups."),
            "color": 0x8E24AA,
            "footer": {"text": f"{s['code'].upper()} · from Scryfall's set list"},
        }))

    # Release day: one post per date, listing every set out that day.
    by_day = {}
    for released, s in paper:
        by_day.setdefault(released, []).append(s)
    post_from = datetime.combine(today, dtime(RELEASE_POST_HOUR), ET)
    for released, group in sorted(by_day.items(), key=lambda kv: kv[0]):
        key = f"rel:{released.isoformat()}"
        late = released == today - timedelta(days=1)    # a missed post still goes out the next day
        if key in done or not ((released == today and now >= post_from) or late):
            continue
        group.sort(key=lambda s: (bool(s.get("parent_set_code")), s["name"]))
        main = group[0]
        lines = [f"• [{s['name']}]({s['scryfall_uri']})" if s.get("scryfall_uri") else f"• {s['name']}"
                 for s in group]
        out.append((key, {
            "title": f"Out {'now' if late else 'today'}: {main['name']}"
                     + (f" (+{len(group) - 1} more)" if len(group) > 1 else ""),
            "url": main.get("scryfall_uri"),
            "description": f"Released {day_tag(released)}\n" + "\n".join(lines[:10]),
            "color": 0x2E7D32,
            "footer": {"text": "From Scryfall's set list"},
        }))
    return out


def release_reminders(sets):
    """Post due release reminders. Never raises: spoilers still run if this fails."""
    try:
        done = load_json(REMINDER_FILE, [])
        due = due_reminders(sets, datetime.now(ET), set(done))
        for key, embed in due:
            if DRY_RUN:
                log(" - reminder:", embed["title"])
                continue
            post_webhook(WEBHOOK, {"username": "MTG Releases", "embeds": [embed],
                                   "allowed_mentions": {"parse": []}},
                         ua=HEADERS["User-Agent"], rate_limit_retries=5)
            done.append(key)
            save_json(REMINDER_FILE, done[-200:])     # save as we go: never posted twice
            time.sleep(2)
        if due:
            log(f"Release reminders: {len(due)} {'would be ' if DRY_RUN else ''}posted")
        beat("releases", ok=True, posted=0 if DRY_RUN else len(due))
    except Exception as ex:
        log(f"Release reminders error: {ex}")
        beat("releases", error=ex)


def post_embeds(embeds):
    # up to 5 tries, waiting out Discord's retry_after when rate limited
    post_webhook(WEBHOOK, {"username": "MTG Spoilers", "embeds": embeds}, ua=HEADERS["User-Agent"],
                 rate_limit_retries=5)


def embed_size(embed):
    """Characters Discord counts toward its limit of 6,000 across all embeds of a message."""
    return (len(embed.get("title") or "") + len(embed.get("description") or "")
            + len((embed.get("footer") or {}).get("text") or "") + len((embed.get("author") or {}).get("name") or "")
            + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields") or []))


def batches(cards):
    """[(cards, embeds)] with up to 10 embeds and 5,500 characters each."""
    out, size = [], 0
    for x in cards:
        embed = to_embed(x[1], x[2])
        n = embed_size(embed)
        if not out or len(out[-1][0]) == 10 or size + n > 5500:
            out.append(([], []))
            size = 0
        out[-1][0].append(x); out[-1][1].append(embed)
        size += n
    return out


def main():
    if not WEBHOOK and not DRY_RUN:
        beat("spoilers", skip="DISCORD_WEBHOOK_URL not set")
        sys.exit("DISCORD_WEBHOOK_URL is not set")

    first_run = not STATE_FILE.exists()
    seen = load_json(STATE_FILE, {})

    all_sets = scryfall(f"{SCRYFALL}/sets")["data"]
    if not all_sets:   # carrying on would forget every posted card
        raise RuntimeError("Scryfall returned no sets")
    release_reminders(all_sets)   # before the card checks, so a Scryfall search problem can't block it
    sets = watched_sets(all_sets)
    log(f"Watching {len(sets)} sets: {', '.join(s['code'].upper() for s in sets)}")

    new = []  # (set_code, card, set_name)
    listed = {s["code"] for s in all_sets}
    new_seen = {code: ids for code, ids in seen.items() if code not in listed}   # a set Scryfall left out this time keeps its history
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
        for batch, embeds in batches(to_post):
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
