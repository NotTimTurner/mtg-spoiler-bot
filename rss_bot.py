#!/usr/bin/env python3
"""
RSS news bot: posts new articles from a few RSS/Atom feeds to Discord news channels.

Replaces the 3-feed MonitoRSS free tier. Add a feed by adding a line to FEEDS.
Posts each article once and remembers it in rss_seen.json. The first time a
feed is seen, only its newest article is posted (the rest are marked seen) so
the channel isn't flooded. Never fails the workflow.

#gaming-news is filtered: gaming_news_filter.txt says which titles are worth posting.

Env vars:
  GAMING_NEWS_WEBHOOK_URL   webhook in #gaming-news
  GUNPLA_NEWS_WEBHOOK_URL   webhook in #gunpla-news
  MTG_NEWS_WEBHOOK_URL      webhook in #mtg-news
  DEALS_DISCORD_WEBHOOK_URL webhook in #deals (forum) for the Slickdeals searches below
  TIM_DISCORD_ID            optional: the user G Gundam news @mentions (see G_GUNDAM)
  DRY_RUN=1                 print instead of posting
"""
import html
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from botkit import HERE, beat, dry_run, env, get_bytes, load_json, log, post_in_thread, post_webhook, save_json

# name, feed url, webhook env var, embed color
FEEDS = [
    ("Gematsu", "https://www.gematsu.com/feed", "GAMING_NEWS_WEBHOOK_URL", 0xE53935),
    ("PlayStation Blog", "https://blog.playstation.com/feed/", "GAMING_NEWS_WEBHOOK_URL", 0x0070D1),
    ("Gundam Kits Collection", "https://www.gundamkitscollection.com/feeds/posts/default?alt=rss",
     "GUNPLA_NEWS_WEBHOOK_URL", 0xF57C00),
    ("MTG Rocks", "https://mtgrocks.com/feed/", "MTG_NEWS_WEBHOOK_URL", 0x8E24AA),
    ("Magic Spoiler", "https://www.magicspoiler.com/feed/", "MTG_NEWS_WEBHOOK_URL", 0xF9A825),   # Secret Lairs, bans, promos
    ("Card Kingdom", "https://blog.cardkingdom.com/feed/", "MTG_NEWS_WEBHOOK_URL", 0x00897B),   # (mtgazone.com refuses GitHub's servers)
    # Lodestone "topics" only: events, Live Letters, sales. Maintenance notices are in news.xml, left out on purpose.
    ("FFXIV Lodestone", "https://na.finalfantasyxiv.com/lodestone/news/topics.xml", "FF14_NEWS_WEBHOOK_URL", 0x3F6FB5),
]

# Slickdeals searches, all posted into one #deals forum thread: the only sealed deals feed.
SLICKDEALS = "https://slickdeals.net/newsearch.php?q={}&searcharea=deals&searchin=first&rss=1"
SEALED_THREAD = {
    "key": "thread:slickdeals_extra",         # seen list shared by all searches, so a deal posts once
    "name": "Slickdeals: MTG Sealed",
    "file": HERE / "slickdeals_sealed_thread.txt",
    "default": "1572958099801899080",
    "tags": ["1572361864002666497"],          # Sealed (same ID as deals_bot.py)
}
for _q in ("secret lair", "collector booster", "commander deck", "mtg", "play booster box", "magic the gathering"):
    FEEDS.append((f"Slickdeals: {_q}", SLICKDEALS.format(_q.replace(" ", "+")),
                  "DEALS_DISCORD_WEBHOOK_URL", 0x1E88E5, SEALED_THREAD))
MAGIC_RE = re.compile(r"\bmagic\W+(?:the\W+)?gathering\b|\bmtg\b|secret lair|commander deck|collector booster", re.I)
# Boxes, bundles, decks and kits, or a set of 6+ packs. Single packs, and sales on "card packs", are left out.
SEALED_RE = re.compile(r"\b(?:box(?:es)?|bundles?|decks?|kits?|displays?|secret lairs?|superdrop)\b"
                       r"|\b(?:[6-9]|[1-9]\d)[ -]?packs?\b", re.I)
NOT_SEALED_RE = re.compile(r"deck (?:box|case)(?! set)|\bsleeves?\b|binder|play ?mat|top ?loader|one-touch|dice tray|card storage"
                           r"|giveaway|win free|\b(?:mtg|magic|gathering) arena\b", re.I)


def is_sealed(title):
    """Is this Slickdeals title a deal on sealed Magic product (not a single pack or an accessory)?"""
    return bool(MAGIC_RE.search(title) and SEALED_RE.search(title) and not NOT_SEALED_RE.search(title))


# Feed posts whose title matches get a label and, when the article gives them, its release
# date and price (Gundam Kits Collection writes "Release Date: January 2027 Price: 26,400 yen").
# No stable P-Bandai or Gunpla release-calendar feed exists (checked Dec 5, 2026), so
# P-Bandai pre-orders are picked out of this feed instead.
HIGHLIGHTS = {
    "Gundam Kits Collection": (re.compile(r"^\s*(?:P-Bandai|Premium Bandai)\b", re.I), "🛒 P-Bandai pre-order"),
}
RELEASE_RE = re.compile(r"Release Date:\s*([A-Z][a-z]+\.?(?: \d{1,2},?)? \d{4}|TBA)", re.I)
PRICE_RE = re.compile(r"Price:\s*([\d,]+\s*(?:yen|JPY)|[$¥]\s?[\d,]+(?:\.\d\d)?)", re.I)
# G Gundam news @mentions Tim. The show's names and its mobile suits, in English and Japanese; the (?<!...)
# parts skip other series ("HG Gundam", "Build Burning Gundam", "Thunderbolt Gundam"). Checked against plain() text.
G_GUNDAM = [
    r"(?<!\w)g[- ]gundam(?!\w)", r"mobile fighter(?!\w)", r"shuffle alliance", r"domon kasshu", r"schwarz bruder",
    r"(?<!\w)(?:god|shining|(?:grand )?master|dragon|nobell?|devil|dark|rising|mandala|kowloon|zeus|walter) gundam(?!\w)",
    r"(?<!\w)(?<!build )(?<!try )(?<!kamiki )burning gundam(?!\w)", r"(?<!\w)(?<!thunder )bolt gundam(?!\w)",
    r"(?<!\w)gundam (?:maxter|rose|spiegel)(?!\w)",
    r"(?<!\w)gガンダム", "機動武闘伝", "ゴッドガンダム", "シャイニングガンダム", "マスターガンダム", "ドラゴンガンダム",
    "ガンダムマックスター", "ガンダムローズ", "(?<!サンダー)ボルトガンダム", "ガンダムシュピーゲル", "ノーベルガンダム",
    "デビルガンダム", "ライジングガンダム", "マンダラガンダム",
]
G_GUNDAM_FEEDS = {"Gundam Kits Collection": True, "Gematsu": False, "PlayStation Blog": False}   # True: read the article too
# Reviews and fan builds of old kits aren't announcements, unless the title also says there's news
NOT_NEWS_RE = re.compile(r"\b(?:review|custom|painted|built by|build by|work by|diorama|revisiting)\b", re.I)
NEWS_RE = re.compile(r"\b(?:release|announce[sd]?|reveal(?:s|ed)?|pre-?orders?|re-?issued?|re-?releases?|p-bandai|line-?up)\b", re.I)
# Feeds that only post titles their filter file lets through (rules explained in the file)
FILTERS = {"Gematsu": HERE / "gaming_news_filter.txt", "PlayStation Blog": HERE / "gaming_news_filter.txt"}
FILTER_SECTIONS = ("never", "my games", "always", "big games", "big news")
RECENT_KEY = "recent:gaming"      # titles posted lately, so the two sites don't both post one story
RECENT_FOR = timedelta(days=2)
STORY_FILLER = set("a an and as at by for from in into is it its more new now of on or out the to today with "
                   "ps5 ps4 xbox series switch pc steam announced lineup".split())
STATE_FILE = HERE / "rss_seen.json"
MAX_PER_FEED = 3          # per run, so a busy feed can't flood the channel
MAX_AGE = timedelta(days=3)
KEEP = 300                # ids remembered per feed
DRY_RUN = dry_run()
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


def web_image(url):
    """The image address if Discord can use it (https or http), else None. One bad address used to block the feed."""
    url = html.unescape(url or "").strip()
    url = "https:" + url if url.startswith("//") else url
    return url if re.match(r"https?://[^\s/]+\S*$", url) else None


def find_image(item, body):
    for path in ("media:content", "media:thumbnail", "enclosure"):
        for el in item.findall(path, NS):
            url = el.get("url", "")
            kind = el.get("type", "") or el.get("medium", "") or "image"
            if url and ("image" in kind or re.search(r"\.(jpe?g|png|webp|gif)(\?|$)", url, re.I)):
                if web_image(url):
                    return web_image(url)
    return next(filter(None, map(web_image, re.findall(r'<img[^>]+src="([^"]+)"', body or ""))), None)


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
            "text": clean(body + " " + text(it, "description"), 40000),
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
            "text": clean(body + " " + text(it, "atom:summary"), 40000),
            "image": find_image(it, body),
        })
    return [i for i in items if i["id"] and i["title"]]


def plain(s):
    """Lower case, no accents, straight quotes: 'Pokémon’s' -> "pokemon's"."""
    s = html.unescape(s).replace("\u2019", "'").replace("\u2018", "'").replace("\u2013", "-")
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


G_GUNDAM_RE = re.compile("|".join(map(plain, G_GUNDAM)))


def g_gundam(name, item):
    """The G Gundam name this news is about ("god gundam"), or None."""
    title = html.unescape(item["title"])
    if name not in G_GUNDAM_FEEDS or (NOT_NEWS_RE.search(title) and not NEWS_RE.search(title)):
        return None
    m = G_GUNDAM_RE.search(plain(title))
    if not m and G_GUNDAM_FEEDS[name]:
        m = G_GUNDAM_RE.search(plain(item.get("text", "")))
    return m.group(0) if m else None


def load_filter(path):
    """{section: regex} from a filter file, or None (post everything) if it can't be used."""
    phrases, section = {name: [] for name in FILTER_SECTIONS}, None
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as ex:
        log(f"RSS: {path.name}: {type(ex).__name__}; posting everything")
        return None
    for line in map(plain, lines):
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]") and line[1:-1] in phrases:
            section = line[1:-1]
        elif section:
            start = line.startswith("^")
            phrases[section].append(("^" if start else r"(?<!\w)") + re.escape(line[start:].strip()) + r"(?!\w)")
    if not any(phrases[s] for s in ("my games", "always", "big games")):
        log(f"RSS: {path.name}: nothing to look for in it; posting everything")
        return None
    return {name: re.compile("|".join(p) or r"(?!)") for name, p in phrases.items()}


def worth_posting(title, rules):
    t = plain(title)
    if rules["never"].search(t):
        return False
    return bool(rules["my games"].search(t) or rules["always"].search(t)
                or (rules["big games"].search(t) and rules["big news"].search(t)))


def same_story(a, b):
    """Two sites' titles about one piece of news: most of the shorter title's words are in the other."""
    a, b = ({w for w in re.findall(r"\w+", plain(t).replace("'s", "")) if not re.fullmatch(r"20\d\d", w)} - STORY_FILLER for t in (a, b))
    both = len(a & b)
    return both >= 3 and both >= 0.6 * min(len(a), len(b))


def fetch(url):
    return get_bytes(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, */*"})


def thread_post(webhook, payload, thread):
    """Post into the feed's forum thread; start the thread (and save its id) if it's missing."""
    _, started = post_in_thread(webhook, payload, thread["file"], thread.get("default", ""), new_thread=thread,
                                log_prefix="RSS: ", ua=UA)
    if started:
        log(f"RSS: started thread {thread['name']!r}")


def highlight(name, item):
    """(label, release line) for a highlighted post (see HIGHLIGHTS), else (None, "")."""
    rule = HIGHLIGHTS.get(name)
    if not rule or not rule[0].search(html.unescape(item["title"])):
        return None, ""
    body = item.get("text", "")
    parts = []
    m = RELEASE_RE.search(body)
    if m:
        parts.append(f"**Release:** {m.group(1)}")
    m = PRICE_RE.search(body)
    if m:
        parts.append(f"**Price:** {m.group(1)}")
    return rule[1], " · ".join(parts)


def post(webhook, name, color, item, thread=None):
    label, release = highlight(name, item)
    embed = {
        "title": html.unescape(item["title"])[:256],
        "url": item["link"] or None,
        "description": (release + "\n" if release else "") + item["summary"],
        "color": color,
        "footer": {"text": name},
    }
    if label:
        embed["author"] = {"name": label}
    if item["date"]:
        embed["timestamp"] = item["date"].astimezone(timezone.utc).isoformat()
    if item["image"]:
        embed["image"] = {"url": item["image"]}
    if DRY_RUN:
        log("WOULD POST:", name, "|", embed["title"], "|", item["link"], "| thread:" if thread else "", thread["name"] if thread else "")
        return
    payload = {"username": name[:80], "embeds": [embed], "allowed_mentions": {"parse": []}}
    match = g_gundam(name, item)
    if match:
        tim = env("TIM_DISCORD_ID").strip()
        ping = tim.isdigit()
        payload["content"] = (f"<@{tim}> " if ping else "") + f"🥊 **G Gundam news!** ({match.title()})"
        if ping:
            payload["allowed_mentions"] = {"users": [tim]}
        log(f"RSS: {name}: G Gundam news ({match}), " + ("pinging Tim" if ping else "TIM_DISCORD_ID not set, no ping"))
    if thread:
        thread_post(webhook, payload, thread)
    else:
        post_webhook(webhook, payload, ua=UA)
    time.sleep(2)


def main():
    state = load_json(STATE_FILE, {})
    now = datetime.now(timezone.utc)
    total = deals = 0
    feeds_ok, problem = 0, None
    for name, url, env_name, color, *rest in FEEDS:
        thread = rest[0] if rest else None
        webhook = env(env_name)
        if not webhook and not DRY_RUN:
            log(f"RSS: {name}: {env_name} not set; skipping")
            continue
        try:
            items = parse_feed(fetch(url))
        except Exception as ex:
            log(f"RSS: {name}: fetch/parse error: {ex}")
            problem = f"{name}: fetch/parse error ({type(ex).__name__})"
            continue
        feeds_ok += 1
        first_run = name not in state
        seen = state.get(name, [])
        seen_set = set(seen)
        if thread:   # keep sealed Magic deals only, and skip deals another search already posted
            items = [i for i in items if is_sealed(html.unescape(i["title"]))]
            group = state.setdefault(thread["key"], [])
            group_set = set(group)
        new = [i for i in items if i["id"] not in seen_set and not (thread and i["link"] in group_set)]
        fresh = [i for i in new if not i["date"] or now - i["date"] <= MAX_AGE]
        fresh.sort(key=lambda i: i["date"] or now)  # oldest first, so channel reads in order
        rules = load_filter(FILTERS[name]) if name in FILTERS else None
        if name in FILTERS:
            recent = [x for x in state.get(RECENT_KEY, []) if now - datetime.fromisoformat(x["at"]) <= RECENT_FOR]
            state[RECENT_KEY] = recent
        if rules:   # dropped ones leave fresh, so they are remembered below like stale ones
            keep = [i for i in fresh if (worth_posting(i["title"], rules) or g_gundam(name, i))
                    and not any(x["feed"] != name and same_story(x["title"], i["title"]) for x in recent)]
            for i in fresh:
                if i not in keep:
                    log(f"RSS: {name}: filtered out: {i['title']}")
            fresh = keep
        to_post = fresh[-1:] if first_run else fresh[:MAX_PER_FEED]
        log(f"RSS: {name}: {len(items)} items, {len(new)} new, posting {len(to_post)}"
              + (" (first run)" if first_run else ""))
        posted_ids, failed = set(), set()
        for item in to_post:
            try:
                post(webhook, name, color, item, thread)
                posted_ids.add(item["id"]); total += 1
                if name in FILTERS:
                    recent.append({"feed": name, "title": item["title"], "at": now.isoformat()})
                if thread:
                    deals += 1
                    group.append(item["link"]); group_set.add(item["link"])
            except Exception as ex:
                log(f"RSS: {name}: post error: {ex}")
                problem = f"{name}: post error ({type(ex).__name__})"
                if getattr(ex, "code", None) == 400:   # Discord will never take this one: skip it, or it blocks the feed
                    posted_ids.add(item["id"])
                    continue
                failed.add(item["id"])
                break
        # remember posted items, stale items, and on first run everything
        for i in new:
            if i["id"] in posted_ids or (first_run and i["id"] not in failed) or i not in fresh:
                seen.append(i["id"])
        state[name] = seen[-KEEP:]
        if thread:
            if first_run:   # links seen on a first run count as already posted for the other searches too
                group.extend(i["link"] for i in new if i["link"] not in group_set and i["id"] not in failed)
            state[thread["key"]] = group[-KEEP:]
    if not DRY_RUN:
        save_json(STATE_FILE, state)
    log(f"RSS: {total} article(s) posted")
    beat("rss", ok=feeds_ok > 0, posted=0 if DRY_RUN else total, skip=problem)
    beat("slickdeals", ok=feeds_ok > 0, posted=0 if DRY_RUN else deals)   # counted in #today's recap


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never break the spoiler workflow
        log(f"RSS bot error: {ex}")
        beat("rss", error=ex)
