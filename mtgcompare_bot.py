"""MTGCompare sealed price drops -> #deals "Sealed & Secret Lair Finds" thread.

Reads MTGCompare's public US pages twice a day, finds sealed products whose
cheapest in-stock price dropped by MIN_DROP_PCT or more (2+ stores in stock),
and posts each one once to the existing deals thread.

Runs once per slot (12:00 and 23:00 UTC): the first workflow run at or after each slot
time does the check, however late it starts, and later runs wait for the next slot.
(It used to need a run in the first 15 minutes of the hour, and silently skipped the
slot when GitHub started the workflow late.)

Env: DEALS_DISCORD_WEBHOOK_URL (same webhook deals_bot.py uses). FORCE=1 ignores the slots.
State: mtgcompare_seen.json (slug|price keys; a further drop posts again),
       mtgcompare_state.json (the last slot checked).
Set DRY_RUN=1 to print instead of posting.
"""
import html
import re
import sys
import time
import urllib.robotparser
from datetime import datetime, timedelta, timezone

from botkit import HERE, beat, dry_run, env, get_text, load_json, log, post_webhook, read_thread_id, save_json

BASE = "https://mtgcompare.app"
PAGES = ["/us/price-moves", "/us/hot-100"]  # drops (▼) are read from both
MIN_DROP_PCT = 15.0      # trigger: price fell at least this much
MIN_STORES = 2           # in stock at 2+ stores
MIN_PRICE = 10.0         # skip single packs and other small change
MAX_POSTS = 10           # per run
RUN_HOURS_UTC = {12, 23}  # ~7-8 AM and ~6-7 PM ET
SEEN_FILE = HERE / "mtgcompare_seen.json"
STATE_FILE = HERE / "mtgcompare_state.json"
THREAD_FILE = HERE / "deals_thread.txt"
DEFAULT_THREAD = "1572958267640913930"  # "Sealed & Secret Lair Finds" (same fallback as deals_bot.py; deals_thread.txt only exists after a thread is re-created)
UA = "NotTimTurner-mtg-spoiler-bot (+https://github.com/NotTimTurner/mtg-spoiler-bot)"

LINK_RE = re.compile(r'<a\b[^>]*href="(?:https://mtgcompare\.app)?(/us/p/[^"#?]+)"[^>]*>(.*?)</a>', re.S | re.I)
ALT_RE = re.compile(r'alt="([^"]+)"', re.I)
STOCK_RE = re.compile(r"In stock at (\d+) of (\d+) stores", re.I)
# Hot 100 shows "▼ 29.4 % · $84.99 → $60.00"; Price moves shows "▼ 16 % · $125.49 7 days ago From $105".
# The % sits in its own tag, so after stripping tags there is a space before it.
DROP_RE = re.compile(r"▼\s*([\d.]+)\s*%\s*·\s*\$([\d,.]+)\s*(?:→\s*\$([\d,.]+)|\d+\s+days?\s+ago\s*From\s*\$([\d,.]+))")


def get(url):
    return get_text(url, headers={"User-Agent": UA})


def allowed(path):
    rp = urllib.robotparser.RobotFileParser()
    try:
        rp.parse(get(BASE + "/robots.txt").splitlines())
    except Exception:
        return True  # no robots.txt reachable: treat as allowed
    return rp.can_fetch(UA, BASE + path)


def money(s):
    return float(s.replace(",", ""))


def parse(page_html):
    items = {}
    for slug, inner in LINK_RE.findall(page_html):
        alt = ALT_RE.search(inner)
        text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)))
        drop, stock = DROP_RE.search(text), STOCK_RE.search(text)
        if not (drop and stock):
            continue
        title = html.unescape(alt.group(1)) if alt else slug.rsplit("/", 1)[-1].replace("-", " ").title()
        pct, old, new = float(drop.group(1)), money(drop.group(2)), money(drop.group(3) or drop.group(4))
        stores, total = int(stock.group(1)), int(stock.group(2))
        if pct >= MIN_DROP_PCT and stores >= MIN_STORES and new >= MIN_PRICE:
            items[slug] = dict(slug=slug, title=title, pct=pct, old=old, new=new, stores=stores, total=total)
    return items


def post(webhook, thread_id, item):
    content = (
        f"📉 **{item['title']}**\n"
        f"${item['new']:,.2f} (was ${item['old']:,.2f}, down {item['pct']:.1f}%) · "
        f"in stock at {item['stores']} of {item['total']} stores\n"
        f"<{BASE}{item['slug']}> · via MTGCompare, check the store's page before buying"
    )
    post_webhook(webhook, {"content": content, "allowed_mentions": {"parse": []}},
                 query=f"?thread_id={thread_id}&wait=true", ua=UA)


def current_slot(now):
    """The latest slot time at or before `now` (UTC), as "YYYY-MM-DDTHH"."""
    candidates = [datetime(d.year, d.month, d.day, h, tzinfo=timezone.utc)
                  for d in (now.date(), now.date() - timedelta(days=1)) for h in RUN_HOURS_UTC]
    return max(c for c in candidates if c <= now).strftime("%Y-%m-%dT%H")


def main():
    now = datetime.now(timezone.utc)
    dry = dry_run()
    slot = current_slot(now)
    state = load_json(STATE_FILE, {})
    if not dry and state.get("lastSlot") == slot and env("FORCE") != "1":
        log(f"MTGCompare: already checked the {slot}:00 UTC slot, skipping")
        return
    webhook = env("DEALS_DISCORD_WEBHOOK_URL")
    if not webhook and not dry:
        log("MTGCompare: no DEALS_DISCORD_WEBHOOK_URL, skipping")
        beat("mtgcompare", skip="DEALS_DISCORD_WEBHOOK_URL not set")
        return
    thread_id = read_thread_id(THREAD_FILE, DEFAULT_THREAD)
    if not thread_id and not dry:
        log("MTGCompare: no deals_thread.txt yet, skipping")
        beat("mtgcompare", skip="no deals thread id")
        return

    seen = load_json(SEEN_FILE, [])
    found = {}
    pages_read, last_problem = 0, None
    for path in PAGES:
        if not allowed(path):
            log(f"MTGCompare: robots.txt disallows {path}, skipping it")
            last_problem = f"robots.txt disallows {path}"
            continue
        try:
            page_items = parse(get(BASE + path))
            log(f"MTGCompare: {path} -> {len(page_items)} drops over {MIN_DROP_PCT}%")
            found.update(page_items)
            pages_read += 1
        except Exception as e:
            log(f"MTGCompare: failed to read {path}: {e}")
            last_problem = f"couldn't read {path} ({type(e).__name__})"
        time.sleep(2)

    new_items = [i for i in sorted(found.values(), key=lambda i: -i["pct"])
                 if f"{i['slug']}|{i['new']:.2f}" not in seen][:MAX_POSTS]
    for item in new_items:
        if dry:
            log("WOULD POST:", item)
        else:
            post(webhook, thread_id, item)
            seen.append(f"{item['slug']}|{item['new']:.2f}")
            save_json(SEEN_FILE, seen[-2000:], indent=0, newline=False)  # save as we go: no re-posts after a failure
            time.sleep(1.5)
            continue
        seen.append(f"{item['slug']}|{item['new']:.2f}")

    log(f"MTGCompare: posted {len(new_items)}")
    if not dry:
        save_json(SEEN_FILE, seen[-2000:], indent=0, newline=False)
        save_json(STATE_FILE, {"lastSlot": slot})  # one check per slot, like the old window
    # a check only counts when at least one page was read and parsed
    beat("mtgcompare", ok=pages_read > 0, posted=0 if dry else len(new_items), skip=last_problem)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"MTGCompare error: {e}")
        beat("mtgcompare", error=e)
        sys.exit(1)
