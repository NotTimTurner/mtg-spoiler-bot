#!/usr/bin/env python3
"""
Price alert bot: posts MTG cards whose price jumped 50%+ to #price-alerts.

Once a day (first run after 11 AM ET) it downloads Scryfall's "default cards" bulk
file (English paper printings with TCGplayer USD prices), saves a compact snapshot,
and compares it with the snapshot from LOOKBACK_DAYS ago (or the oldest one kept).
A card is a spike when the new price is at least MIN_PRICE, it went up by at least
MIN_JUMP_PCT percent and at least MIN_JUMP_USD dollars. Nonfoil and foil are checked
separately. Snapshots live in price_history/ (kept between runs with the GitHub
Actions cache, not committed). Never fails the workflow.

No repeats: one jump stays inside the LOOKBACK_DAYS window for several days, so
price_history/alerted.json remembers the price each printing was last alerted at. It is
listed again only after another full jump (same percent and dollar minimums) on top of
that price, or once its old jump has left the window and it spikes afresh.

Env vars:
  PRICE_ALERTS_WEBHOOK_URL  webhook in #price-alerts
  FORCE=1                   ignore the once-a-day / 11 AM gate
  DRY_RUN=1                 print instead of posting
"""
import gzip
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from botkit import HERE, beat, dry_run, env, load_json, log, open_url, post_webhook, save_json

HIST = HERE / "price_history"
ALERTED = HIST / "alerted.json"   # {"card id:kind": {"price": last alerted, "last": day it last counted as a spike}}
ET = ZoneInfo("America/New_York")
LOOKBACK_DAYS = 3
KEEP_DAYS = 8
MIN_PRICE = 3.00       # ignore bulk
MIN_OLD = 0.50         # ignore cards that were basically free
MIN_JUMP_PCT = 50
MIN_JUMP_USD = 2.00
MAX_POSTS = 15
WEBHOOK = env("PRICE_ALERTS_WEBHOOK_URL", strip=True)
DRY_RUN = dry_run()
FORCE = env("FORCE") == "1"
UA = "MTGSpoilerDiscordBot/1.0 (github.com/NotTimTurner/mtg-spoiler-bot)"


def get(url):
    return open_url(url, headers={"User-Agent": UA, "Accept": "application/json"}, timeout=300)


def iter_cards(meta):
    """Yield card objects from Scryfall's bulk file (new gzipped JSON Lines, or the old JSON array)."""
    url = meta.get("jsonl_download_uri")
    if url:
        log(f"Downloading {url} ({meta.get('compressed_size', 0) // 1_000_000} MB compressed)")
        with get(url) as r, gzip.open(r, "rt", encoding="utf-8") as lines:
            for line in lines:
                line = line.strip()
                if line:
                    yield json.loads(line)
        return
    url = meta["download_uri"]
    log(f"Downloading {url} ({meta.get('size', 0) // 1_000_000} MB)")
    with get(url) as r:
        yield from json.load(r)


def snapshot():
    meta = json.load(get("https://api.scryfall.com/bulk-data/default-cards"))
    snap = {}
    for c in iter_cards(meta):
        if c.get("digital") or c.get("lang") != "en" or "paper" not in c.get("games", []):
            continue
        p = c.get("prices") or {}
        for kind, key in (("n", "usd"), ("f", "usd_foil")):
            v = p.get(key)
            if v and float(v) >= 0.25:
                snap[f"{c['id']}:{kind}"] = [float(v), c["name"], c["set"].upper(),
                                             c.get("collector_number", ""), c.get("scryfall_uri", "")]
    return snap


def is_jump(new, old):
    return new - old >= MIN_JUMP_USD and (new - old) / old * 100 >= MIN_JUMP_PCT


def find_spikes(prices, base):
    """{key: old price} for every printing that jumped since `base`."""
    return {k: base[k] for k, new in prices.items()
            if base.get(k) and base[k] >= MIN_OLD and new >= MIN_PRICE and is_jump(new, base[k])}


def top_cards(spikes, prices, snap):
    """Biggest jump first, one group per card name and finish: [[key, more printings...], ...]"""
    groups = {}
    for k in sorted(spikes, key=lambda k: (prices[k] - spikes[k]) / spikes[k], reverse=True):
        groups.setdefault((snap[k][1], k.endswith(":f")), []).append(k)
    return list(groups.values())


def pick_base(older, day):
    """The snapshot from LOOKBACK_DAYS before `day` (or the newest before that, else the oldest kept)."""
    target = f"prices-{day - timedelta(days=LOOKBACK_DAYS)}.json.gz"
    return next((f for f in reversed(older) if f.name <= target), older[0])


def read_prices(path):
    with gzip.open(path, "rt") as f:
        return json.load(f)


def keep_current(alerted, spikes, day):
    """Forget alerts whose jump left the window, then note which of the rest still count as spikes."""
    kept = {k: v for k, v in alerted.items() if (day - date.fromisoformat(v["last"])).days <= LOOKBACK_DAYS}
    for k in kept.keys() & spikes.keys():
        kept[k]["last"] = str(day)
    return kept


def mark(alerted, groups, prices, day):
    for group in groups[:MAX_POSTS]:   # the "…and N more" cards were never named, so they can still come up
        for k in group:
            alerted[k] = {"price": prices[k], "last": str(day)}


def rebuild_alerted(older, snap):
    """No alerted.json yet: work out what the earlier posts listed from the kept snapshots,
    so nothing already posted goes out again."""
    alerted = {}
    for i, f in enumerate(older[1:], 1):
        day = date.fromisoformat(f.name[7:17])
        prices = {k: p for k, p in read_prices(f).items() if k in snap}
        spikes = find_spikes(prices, read_prices(pick_base(older[:i], day)))
        alerted = keep_current(alerted, spikes, day)
        mark(alerted, top_cards(spikes, prices, snap), prices, day)
    return alerted


def checked_lately(now):
    """Did a check work in the last 2 days? Then a price history must exist. (Longer ago: start over.)"""
    at = load_json(HERE / "bot_health.json", {}).get("bots", {}).get("price", {}).get("last_ok")
    return bool(at) and now - datetime.fromisoformat(at) < timedelta(days=2)


def main():
    if not WEBHOOK and not DRY_RUN:
        log("PRICE_ALERTS_WEBHOOK_URL not set; skipping price alerts")
        beat("price", skip="PRICE_ALERTS_WEBHOOK_URL not set")
        return
    if WEBHOOK and not WEBHOOK.startswith("https://"):
        # A malformed secret used to crash only at posting time (ValueError), after the snapshot
        # was saved and marked as a good check, so the health check never noticed.
        log("PRICE_ALERTS_WEBHOOK_URL doesn't look like a webhook address (should start with https://); skipping")
        beat("price", skip="PRICE_ALERTS_WEBHOOK_URL isn't an https:// address")
        return
    HIST.mkdir(exist_ok=True)
    (HIST / "UPDATED").unlink(missing_ok=True)
    now = datetime.now(ET)
    today = now.strftime("%Y-%m-%d")
    files = sorted(HIST.glob("prices-*.json.gz"))
    if not FORCE and (now.hour < 11 or any(f.name == f"prices-{today}.json.gz" for f in files)):
        log("Price alerts: already checked today (or before 11 AM ET); skipping")
        return

    if not files and not FORCE and checked_lately(now):
        # The saved history didn't load (a GitHub cache hiccup). Saving a fresh one-day history would replace it for good.
        log("Price alerts: the price history didn't load this run; trying again next run")
        beat("price", skip="price history didn't load")
        return

    snap = snapshot()
    log(f"Price snapshot: {len(snap)} prices")
    with gzip.open(HIST / f"prices-{today}.json.gz", "wt") as f:
        json.dump({k: v[0] for k, v in snap.items()}, f)
    (HIST / "UPDATED").write_text(today)

    older = [f for f in files if f.name < f"prices-{today}.json.gz"]
    for f in older:  # prune
        if f.name < (now - timedelta(days=KEEP_DAYS)).strftime("prices-%Y-%m-%d"):
            f.unlink()
    older = [f for f in older if f.exists()]
    if not older:
        log("Price alerts: first snapshot saved; alerts start tomorrow")
        beat("price", ok=True)
        return
    day = now.date()
    base_file = pick_base(older, day)
    base_day = base_file.name[7:17]
    prices = {k: v[0] for k, v in snap.items()}
    spikes = find_spikes(prices, read_prices(base_file))
    alerted = load_json(ALERTED, None)
    if alerted is None:
        alerted = rebuild_alerted(older, snap)
    alerted = keep_current(alerted, spikes, day)
    fresh = {k: old for k, old in spikes.items() if k not in alerted or is_jump(prices[k], alerted[k]["price"])}
    top = top_cards(fresh, prices, snap)
    log(f"Price alerts: {len(top)} new cards up {MIN_JUMP_PCT}%+ since {base_day} "
        f"({len(spikes) - len(fresh)} prices already alerted)")
    if not top:
        if not DRY_RUN:
            save_json(ALERTED, alerted)
        beat("price", ok=True)
        return
    lines = []
    for key, *_ in top[:MAX_POSTS]:
        new, name, set_code, num, uri = snap[key]
        old = spikes[key]
        foil = ", foil" if key.endswith(":f") else ""
        lines.append(f"**[{name}]({uri})** ({set_code} #{num}{foil}): ${old:.2f} → **${new:.2f}** "
                     f"(+{(new - old) / old * 100:.0f}%)")
    more = f"\n…and {len(top) - MAX_POSTS} more" if len(top) > MAX_POSTS else ""
    embed = {
        "title": f"Price spikes since {base_day}",
        "description": ("\n".join(lines) + more)[:4000],
        "color": 0x2ECC71,
        "footer": {"text": f"TCGplayer market via Scryfall · min ${MIN_PRICE:.0f}, +{MIN_JUMP_PCT}% and +${MIN_JUMP_USD:.0f}"},
    }
    if DRY_RUN:
        log(json.dumps(embed, indent=1))
        beat("price", ok=True)
    else:
        post_webhook(WEBHOOK, {"username": "Price Alerts", "embeds": [embed], "allowed_mentions": {"parse": []}})
        mark(alerted, top, prices, day)
        save_json(ALERTED, alerted)        # only after the post: a failed one is tried again tomorrow
        beat("price", ok=True, posted=1)   # a good check only once the alerts are out


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:  # never break the spoiler workflow
        log(f"Price bot error: {ex}")
        beat("price", error=ex)
