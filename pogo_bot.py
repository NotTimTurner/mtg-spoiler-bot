#!/usr/bin/env python3
"""
Pokémon GO events bot: posts upcoming Pokémon GO events to Discord.

Data: ScrapedDuck (community scrape of leekduck.com), events.min.json on GitHub.
Posts each event once, when it starts within the next LOOKAHEAD_DAYS days:
Community Days, Spotlight Hours, Raid Hours/Days, raid bosses, Max Battles,
GO Tour and regular events. Skips GO Battle League, seasons and GO Pass.

Remembers what it posted in pogo_seen.json. Never fails the workflow.

Weekly card (weekly_card()): one message per week (Monday to Sunday, ET), edited in
place whenever its contents change: this week's events, current raid bosses, eggs
and field research that can be shiny, and which of those are missing from Tim's
shiny dex (missing_shinies.json). Also from ScrapedDuck (raids, eggs, research).
The card's message id is kept in pogo_card.json. A card problem never stops the
event posts.

Env vars:
  POKEMON_GO_WEBHOOK_URL  webhook in the Pokémon channel
  DRY_RUN=1               print instead of posting
"""
import hashlib
import html
import json
import re
import time
import urllib.error
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from botkit import DISCORD_UA, HERE, beat, dry_run, env, get_json_retry, load_json, log, post_webhook, save_json

DATA_URL = "https://raw.githubusercontent.com/bigfoott/ScrapedDuck/data/events.min.json"
DUCK = "https://raw.githubusercontent.com/bigfoott/ScrapedDuck/data/{}.min.json"   # raids, eggs, research
STATE_FILE = HERE / "pogo_seen.json"
CARD_FILE = HERE / "pogo_card.json"
MISSING_FILE = HERE / "missing_shinies.json"
# Hyphenated species names (so "jangmo-o" isn't read as a form of "jangmo")
HYPHENATED = {"jangmo-o", "hakamo-o", "kommo-o", "type-null", "tapu-bulu", "tapu-fini",
              "tapu-lele", "tapu-koko", "porygon-z", "ho-oh", "mr-mime", "mr-rime", "mime-jr",
              "nidoran-m", "nidoran-f", "iron-boulder", "iron-crown", "iron-leaves",
              "walking-wake", "raging-bolt", "gouging-fire", "great-tusk", "roaring-moon"}
LOOKAHEAD_DAYS = 7
MAX_POSTS = 8
SKIP_TYPES = {"go-battle-league", "season", "go-pass"}
ET = ZoneInfo("America/New_York")
COLORS = {
    "community-day": 0x3BA55D, "pokemon-spotlight-hour": 0xF1C40F,
    "raid-hour": 0xE74C3C, "raid-day": 0xE74C3C, "raid-battles": 0xC0392B,
    "max-battles": 0x9B59B6, "max-mondays": 0x9B59B6, "pokemon-go-tour": 0x1ABC9C,
}
WEBHOOK = env("POKEMON_GO_WEBHOOK_URL")
DRY_RUN = dry_run()
UA = DISCORD_UA


def parse(ts):
    """ScrapedDuck times without 'Z' are local time wherever you are."""
    if not ts:
        return None, False
    if ts.endswith("Z"):
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET), False
    return datetime.fromisoformat(ts).replace(tzinfo=ET), True


def fmt_time(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def tag(dt, style):
    """Discord time tag: shown in each reader's own time zone; "R" counts down live."""
    return f"<t:{int(dt.timestamp())}:{style}>"


def when(e, now=None):
    start, local = parse(e.get("start"))
    end, _ = parse(e.get("end"))
    if not start:
        return "Date TBA"
    if local:
        # "Local time" events start at that clock time in every time zone, so a Discord tag
        # (one moment worldwide) would be wrong: keep the plain text.
        if end and start.date() == end.date():
            s = f"{start:%a %b} {start.day} · {fmt_time(start)}–{fmt_time(end)} local time"
        else:
            s = f"{start:%a %b} {start.day}, {fmt_time(start)}"
            if end:
                s += f" → {end:%a %b} {end.day}, {fmt_time(end)}"
            s += " local time"
    else:
        s = tag(start, "f")
        if end:
            s += "–" + (tag(end, "t") if start.date() == end.date() else tag(end, "f"))
    # Live countdown (for local-time events it's counted from Eastern time)
    now = now or datetime.now(ET)
    if start > now:
        s += f" · starts {tag(start, 'R')}"
    elif end and end > now:
        s += f" · ends {tag(end, 'R')}"
    return s


def details(e):
    x = e.get("extraData") or {}
    lines = []
    cd = x.get("communityday") or {}
    if cd.get("spawns"):
        lines.append("**Featured:** " + ", ".join(s["name"] for s in cd["spawns"]))
    if cd.get("bonuses"):
        lines.append("**Bonuses:** " + "; ".join(b["text"].rstrip("*") for b in cd["bonuses"][:6]))
    sp = x.get("spotlight") or {}
    if sp:
        mons = sp.get("list") or [sp]
        names = ", ".join(m["name"] + (" ✨" if m.get("canBeShiny") else "") for m in mons)
        lines.append(f"**Pokémon:** {names}")
        if sp.get("bonus"):
            lines.append(f"**Bonus:** {sp['bonus']}")
    rb = x.get("raidbattles") or {}
    if rb.get("bosses"):
        names = ", ".join(b["name"] + (" ✨" if b.get("canBeShiny") else "") for b in rb["bosses"])
        lines.append(f"**Bosses:** {names}")
    if rb.get("shinies") and not rb.get("bosses"):
        lines.append("**Can be shiny:** " + ", ".join(m["name"] for m in rb["shinies"]))
    if any("✨" in l for l in lines):
        lines.append("✨ = can be shiny")
    return lines


def load_missing():
    try:
        return json.loads(MISSING_FILE.read_text())["missing"]
    except Exception:
        return []


def slugify(name):
    n = name.lower()
    n = re.sub(r"\(.*?\)", "", n)
    for word in ("shadow ", "mega ", "dynamax ", "gigantamax ", "primal ", "alolan ", "galarian ",
                 "hisuian ", "paldean "):
        n = n.replace(word, "")
    n = n.replace("♀", "-f").replace("♂", "-m").replace(".", "").replace("'", "").replace("é", "e")
    return re.sub(r"[^a-z0-9]+", "-", n).strip("-")


def species(slug):
    for h in HYPHENATED:
        if slug == h or slug.startswith(h + "-"):
            return h
    return slug.split("-")[0]


def missing_shinies(e, missing):
    """Missing-shiny slugs that this event could help with."""
    if not missing:
        return []
    x = e.get("extraData") or {}
    names = [s["name"] for s in (x.get("communityday") or {}).get("spawns", [])]
    sp = x.get("spotlight") or {}
    names += [m["name"] for m in (sp.get("list") or ([sp] if sp else []))]
    rb = x.get("raidbattles") or {}
    names += [b["name"] for b in rb.get("bosses", [])] + [b["name"] for b in rb.get("shinies", [])]
    wanted = {species(slugify(n)) for n in names if n}
    raw = e.get("name", "").lower().replace("♂", " m ").replace("♀", " f ")
    title = " " + re.sub(r"[^a-z0-9]+", " ", raw) + " "
    hits = []
    for m in missing:
        sp_name = species(m)
        if sp_name in wanted or f" {sp_name.replace('-', ' ')} " in title:
            hits.append(m)
    return hits


def pretty(slug):
    sp_name = species(slug)
    base = {"type-null": "Type: Null", "nidoran-m": "Nidoran♂", "nidoran-f": "Nidoran♀"}.get(
        sp_name, sp_name.title())
    form = slug[len(sp_name):].strip("-").replace("-", " ")
    return f"{base} ({form})" if form else base


# ---------- weekly card ----------

def fmt_short(dt, local):
    """Short start time: a Discord tag for exact times, plain clock time for local-time events."""
    if local:
        return f"{dt:%a %b} {dt.day}, {fmt_time(dt)} local"
    return f"<t:{int(dt.timestamp())}:f>"


def fit(lines, limit=1024):
    """Join lines into one embed field value, dropping the rest (with "...and N more") to fit."""
    out = []
    for i, line in enumerate(lines):
        more = f"…and {len(lines) - i} more"
        if len("\n".join(out + [line])) + len(more) + 1 > limit:
            out.append(more)
            break
        out.append(line)
    return "\n".join(out) or "None"


def week_bounds(now):
    monday = (now - timedelta(days=now.weekday())).date()
    start = datetime.combine(monday, dtime.min, ET)
    return start, start + timedelta(days=7)


def week_events(events, start, end, now):
    """This week's events that haven't ended yet."""
    rows = []
    for e in events:
        if e.get("eventType") in SKIP_TYPES:
            continue
        s, local = parse(e.get("start"))
        t, _ = parse(e.get("end"))
        if not s or s >= end or (t or s) < max(start, now):
            continue
        rows.append((s, local, t, e))
    rows.sort(key=lambda r: r[0])
    out = []
    for s, local, t, e in rows:
        name = e.get("name", "Event")
        link = f"[{name}]({e['link']})" if e.get("link") else name
        when = "already running" if s < start else fmt_short(s, local)
        if t and t.date() != s.date():
            when += f" → {t:%a %b} {t.day}"
        out.append(f"• {link}: {when}")
    return out


def tier_label(tier):
    t = re.sub(r"-Star Raids?", "★", tier or "").replace(" Raids", "").strip()
    return t or "Other"


def raid_lines(raids):
    order, groups = [], {}
    for r in raids:
        label = tier_label(r.get("tier"))
        if label not in groups:
            order.append(label)
            groups[label] = []
        groups[label].append(r["name"] + (" ✨" if r.get("canBeShiny") else ""))
    return [f"**{label}:** " + ", ".join(groups[label]) for label in order]


def egg_lines(eggs):
    order, groups = [], {}
    for e in eggs:
        if not e.get("canBeShiny"):
            continue
        kind = e.get("eggType", "?") + (" (Adventure Sync)" if e.get("isAdventureSync") else "")
        if kind not in groups:
            order.append(kind)
            groups[kind] = []
        if e["name"] not in groups[kind]:
            groups[kind].append(e["name"])
    return [f"**{k}:** " + ", ".join(groups[k]) for k in order]


def task_text(t):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t.get("text", "")))).strip()


def research_lines(tasks):
    out = []
    for t in tasks:
        shiny = [r["name"] for r in t.get("rewards", []) if r.get("canBeShiny")]
        if shiny:
            out.append(f"• {task_text(t)} → " + ", ".join(f"{n} ✨" for n in shiny))
    return out


def missing_now(missing, raids, eggs, tasks):
    """[(slug, where)] for missing shinies that can be found in raids, eggs or research now."""
    if not missing:
        return []
    where = {}
    for r in raids:
        if r.get("canBeShiny"):
            where.setdefault(species(slugify(r["name"])), f"{tier_label(r.get('tier'))} raids")
    for e in eggs:
        if e.get("canBeShiny"):
            where.setdefault(species(slugify(e["name"])), f"{e.get('eggType', '?')} eggs")
    for t in tasks:
        for r in t.get("rewards", []):
            if r.get("canBeShiny"):
                where.setdefault(species(slugify(r["name"])), "field research")
    return [(m, where[species(m)]) for m in missing if species(m) in where]


def build_card(events, raids, eggs, tasks, missing, now):
    """(week id, webhook payload) for the week containing `now`."""
    start, end = week_bounds(now)
    last = end - timedelta(days=1)
    fields = [{"name": "This week's events", "value": fit(week_events(events, start, end, now) or ["Nothing else listed this week"])}]
    hits = missing_now(missing, raids, eggs, tasks)
    if hits:
        fields.insert(0, {"name": "🎯 Shiny missing from Tim's dex, available now",
                          "value": fit([f"• {pretty(m)}: {where}" for m, where in hits])})
    fields.append({"name": "Raid bosses now", "value": fit(raid_lines(raids) or ["None listed"])})
    fields.append({"name": "Eggs that can hatch shiny", "value": fit(egg_lines(eggs) or ["None listed"])})
    fields.append({"name": "Field research with shiny rewards", "value": fit(research_lines(tasks) or ["None listed"])})
    embed = {
        "title": f"Pokémon GO this week · {start:%b} {start.day}–{last:%b} {last.day}",
        "description": "✨ = can be shiny. Exact times show in your own time zone; local-time events "
                       "start at that clock time everywhere.",
        "color": 0x5865F2,
        "fields": fields,
        "footer": {"text": "Updated when anything changes · Data: LeekDuck via ScrapedDuck"},
    }
    return start.date().isoformat(), {"username": "Pokémon GO Events", "embeds": [embed],
                                      "allowed_mentions": {"parse": []}}


def weekly_card(events, missing, now=None):
    """Post this week's card, or edit it when its contents changed. Never raises."""
    try:
        now = now or datetime.now(ET)
        get = lambda name: get_json_retry(f"{DUCK.format(name)}?_={int(time.time())}", headers={"User-Agent": UA}, label="ScrapedDuck")
        raids, eggs, tasks = get("raids"), get("eggs"), get("research")
        week, payload = build_card(events, raids, eggs, tasks, missing, now)
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
        state = load_json(CARD_FILE, {})
        if DRY_RUN:
            log("WOULD", "EDIT" if state.get("week") == week else "POST", "weekly card:",
                json.dumps(payload, ensure_ascii=False, indent=1))
            return
        if state.get("week") == week and state.get("hash") == digest:
            beat("pogo_card", ok=True)
            return                                     # nothing changed: no edit
        payload["embeds"][0]["timestamp"] = now.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds")
        msg_id = state.get("id") if state.get("week") == week else None   # a new week gets a new card
        if msg_id:
            try:
                post_webhook(f"{WEBHOOK}/messages/{msg_id}", payload, method="PATCH")
                log("Weekly card updated")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                msg_id = None
                log("Weekly card was deleted; posting a new one")
        if not msg_id:
            msg_id = post_webhook(WEBHOOK, payload, "?wait=true")["id"]
            log("Weekly card posted")
        save_json(CARD_FILE, {"week": week, "id": msg_id, "hash": digest})
        beat("pogo_card", ok=True)
    except Exception as ex:
        log(f"Weekly card error: {ex}")
        beat("pogo_card", error=ex)


def main():
    if not WEBHOOK and not DRY_RUN:
        log("POKEMON_GO_WEBHOOK_URL not set; skipping Pokémon GO events")
        beat("pogo", skip="POKEMON_GO_WEBHOOK_URL not set")
        return
    seen = load_json(STATE_FILE, [])
    seen_set = set(seen)
    missing = load_missing()
    events = get_json_retry(f"{DATA_URL}?_={int(time.time())}", headers={"User-Agent": UA}, label="ScrapedDuck")
    now = datetime.now(ET)
    horizon = now + timedelta(days=LOOKAHEAD_DAYS)
    due = []
    for e in events:
        if not e.get("eventID") or not e.get("name"):
            continue   # can't be remembered or shown
        if e.get("eventType") in SKIP_TYPES or e.get("eventID") in seen_set:
            continue
        start, _ = parse(e.get("start"))
        end, _ = parse(e.get("end"))
        # skip events that are over, too far out, or already running for days
        if not start or start > horizon or (end and end < now) or start < now - timedelta(days=2):
            continue
        due.append((start, e))
    due.sort(key=lambda t: t[0])
    log(f"Pokémon GO: {len(events)} events listed, {len(due)} new within {LOOKAHEAD_DAYS} days")
    count = 0
    for start, e in due[:MAX_POSTS]:
        lines = [f"**{e.get('heading') or 'Event'}** · {when(e)}"] + details(e)
        hits = missing_shinies(e, missing)
        if hits:
            shown = ", ".join(pretty(h) for h in hits[:8]) + (f" +{len(hits) - 8} more" if len(hits) > 8 else "")
            lines.insert(1, f"🎯 **Shiny missing from Tim's dex:** {shown}")
        embed = {
            "title": e["name"][:256], "url": e.get("link"),
            "description": "\n".join(lines)[:4000],
            "color": COLORS.get(e.get("eventType"), 0x5865F2),
            "footer": {"text": "Data: LeekDuck via ScrapedDuck"},
        }
        if e.get("image"):
            embed["image"] = {"url": e["image"]}
        if DRY_RUN:
            log(json.dumps(embed, ensure_ascii=False, indent=1))
        else:
            post_webhook(WEBHOOK, {"username": "Pokémon GO Events", "embeds": [embed],
                                   "allowed_mentions": {"parse": []}})
            time.sleep(2)
        seen.append(e["eventID"]); seen_set.add(e["eventID"]); count += 1
        if not DRY_RUN:
            save_json(STATE_FILE, seen[-500:])
    if not DRY_RUN:
        save_json(STATE_FILE, seen[-500:])
    log(f"{count} Pokémon GO event(s) posted")
    beat("pogo", ok=True, posted=0 if DRY_RUN else count)
    weekly_card(events, missing)


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never break the spoiler workflow
        log(f"Pokémon GO bot error: {ex}")
        beat("pogo", error=ex)
