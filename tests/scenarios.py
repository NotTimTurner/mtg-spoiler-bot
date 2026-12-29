"""
One offline scenario per bot: which fixture answers which URL, the env (fake webhooks
only) and any starting state. Used by run_bot.py (local dry runs) and test_bots.py.
"""
import gzip
import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from harness import NOW, Resp, discord, hook, serve

ALL_RSS_FEEDS = ["Gematsu", "PlayStation Blog", "Gundam Kits Collection", "MTG Rocks",
                 "Magic Spoiler", "Card Kingdom", "Slickdeals: secret lair",
                 "Slickdeals: collector booster", "Slickdeals: commander deck", "Slickdeals: mtg",
                 "Slickdeals: magic the gathering booster", "Slickdeals: magic the gathering"]


def spoiler(**discord_opts):
    return dict(
        script="spoiler_bot.py",
        env={"DISCORD_WEBHOOK_URL": hook("spoilers")},
        files={"seen.json": json.dumps({"tst": ["c0"], "tsc": []})},
        routes=[("api.scryfall.com/sets", serve("scryfall_sets.json")),
                ("oracleid%3A", serve("scryfall_older_printings.json")),   # reprint check for commander sets
                ("q=e%3Atst", serve("scryfall_cards_tst.json")),
                ("q=e%3Atsc", serve("scryfall_cards_tsc.json")),
                ("discord.com", discord(**discord_opts))])


def deals(**discord_opts):
    return dict(
        script="deals_bot.py",
        env={"DEALS_DISCORD_WEBHOOK_URL": hook("deals"), "TOURNAMENTS_WEBHOOK_URL": hook("tournaments")},
        files={"posted_deals.json": "[]"}, delete=["deals_thread.txt"],
        routes=[("embeddedfolderview", serve("drive_folder.html")),
                ("id=FILEA1", serve("deals_queue_a.json")),
                ("id=FILEB2", serve("deals_queue_b.json")),
                ("discord.com", discord(**discord_opts))])


def arena(**discord_opts):
    return dict(
        script="arena_deals_bot.py",
        env={"DEALS_DISCORD_WEBHOOK_URL": hook("deals")},
        files={"arena_seen.json": "[]"}, delete=["arena_thread.txt"],
        routes=[("public.api.bsky.app", serve("bluesky_feed.json")),
                ("cdn.bsky.test", lambda req: Resp(b"\xff\xd8\xff\xe0fake-jpeg", "image/jpeg")),
                ("mtgadailydeals.com/day/", serve("mtgadailydeals_day.html")),
                ("discord.com", discord(**discord_opts))])


def mtgcompare(**discord_opts):
    return dict(
        script="mtgcompare_bot.py",
        env={"DEALS_DISCORD_WEBHOOK_URL": hook("deals"), "FORCE": "1"},
        files={"mtgcompare_seen.json": "[]"}, delete=["deals_thread.txt"],
        routes=[("/robots.txt", lambda req: Resp(b"User-agent: *\nDisallow: /admin\n", "text/plain")),
                ("/us/hot-100", serve("mtgcompare_hot100.html")),
                ("/us/price-moves", serve("mtgcompare_price_moves.html")),
                ("discord.com", discord(**discord_opts))])


def pogo(**discord_opts):
    return dict(
        script="pogo_bot.py",
        env={"POKEMON_GO_WEBHOOK_URL": hook("pogo")},
        files={"pogo_seen.json": "[]",
               "missing_shinies.json": json.dumps({"missing": ["kommo-o", "porygon-z", "jangmo-o", "ho-oh"]})},
        routes=[("raids.min.json", serve("scrapedduck_raids.json")), ("eggs.min.json", serve("scrapedduck_eggs.json")),
                ("research.min.json", serve("scrapedduck_research.json")),
                ("ScrapedDuck", serve("scrapedduck_events.json")), ("discord.com", discord(**discord_opts))])


def free_games(**discord_opts):
    return dict(
        script="free_games_bot.py",
        env={"FREE_GAMES_WEBHOOK_URL": hook("free-games")},
        files={"free_games_seen.json": "[]"},
        routes=[("gamerpower.com", serve("gamerpower.json")), ("discord.com", discord(**discord_opts))])


def rss(**discord_opts):
    return dict(
        script="rss_bot.py",
        env={"GAMING_NEWS_WEBHOOK_URL": hook("gaming-news"), "GUNPLA_NEWS_WEBHOOK_URL": hook("gunpla-news"),
             "MTG_NEWS_WEBHOOK_URL": hook("mtg-news"), "DEALS_DISCORD_WEBHOOK_URL": hook("deals")},
        files={"rss_seen.json": json.dumps({name: [] for name in ALL_RSS_FEEDS}),
               "slickdeals_thread.txt": "5550001\n"},
        routes=[("gematsu.com", serve("rss_gematsu.xml")),
                ("blog.playstation.com", serve("rss_psblog.xml")),
                ("mtgrocks.com", serve("rss_gaming.xml")),
                ("magicspoiler.com", serve("rss_gaming.xml")),
                ("blog.cardkingdom.com", serve("rss_gaming.xml")),
                ("gundamkitscollection.com", serve("atom_gunpla.xml")),
                ("slickdeals.net", serve("rss_slickdeals.xml")),
                ("discord.com", discord(**discord_opts))])


def price(**discord_opts):
    et = ZoneInfo("America/New_York")
    old_day = (NOW.astimezone(et) - timedelta(days=3)).strftime("%Y-%m-%d")
    old = {"p1:n": 5.00, "p1:f": 29.00, "p2:n": 4.90, "p6:f": 2.00}
    return dict(
        script="price_bot.py",
        env={"PRICE_ALERTS_WEBHOOK_URL": hook("price-alerts"), "FORCE": "1"},
        extra_files={f"price_history/prices-{old_day}.json.gz": gzip.compress(json.dumps(old).encode())},
        routes=[("bulk-data/default-cards", serve("scryfall_bulk_meta.json")),
                ("default-cards.jsonl.gz", serve("scryfall_bulk.jsonl.gz")),
                ("discord.com", discord(**discord_opts))])


def hub(**discord_opts):
    return dict(
        script="hub_bot.py",
        env={"TODAY_WEBHOOK_URL": hook("today"), "SHINY_WEBHOOK_URL": hook("shiny-dex"), "FORCE_TODAY": "1",
             "TODAY_COUNTDOWNS": "12-31|Test New Year's Eve\n2099-01-01|Far away"},
        files={"hub_state.json": json.dumps({"postCounts": {"spoilers": 100, "drops": 40, "arena": 9, "news": 300},
                                             "shinyMsgId": "shiny-card-1", "shinyMissing": 0, "shinyDay": "2000-01-01"}),
               # running totals since yesterday's recap: +12 spoilers, +3 drops (2 MTGCompare + 1 deal), +1 Arena
               "bot_health.json": json.dumps({"bots": {"spoilers": {"posts_total": 112}, "mtgcompare": {"posts_total": 30},
                                                       "deals": {"posts_total": 13}, "arena": {"posts_total": 10},
                                                       "rss": {"posts_total": 310}}}),
               "missing_shinies.json": json.dumps({"missing": ["kommo-o", "porygon-z"]})},
        routes=[("open-meteo.com", serve("openmeteo.json")), ("ScrapedDuck", serve("scrapedduck_events.json")),
                ("gamerpower.com", serve("gamerpower.json")), ("discord.com", discord(**discord_opts))])


GAME_STATS = {"2026-11-29": {"cal": 1800, "budget": 1850, "protein": 150, "sat_fat": 12, "fat": 40, "carbs": 150,
                             "steps": 11000, "meal_prep": True},
              "2026-11-30": {"cal": 2100, "budget": 1850, "protein": 100, "fat": 60, "steps": 4000, "workout": "A"}}


def game(**discord_opts):
    # game_bot's own test mode: stats come from GAME_TEST_STATS, no calendar or Fitbit reads
    return dict(
        script="game_bot.py",
        env={"GAME_ICS_URL": "https://calendar.test/never-fetched.ics", "GAME_WEBHOOK_URL": hook("workouts"),
             "MEALPLAN_WEBHOOK_URL": hook("meal-plan"), "GUIDES_WEBHOOK_URL": hook("workout-guides"),
             "GAME_TEST_NOW": "2026-12-01T17:30:00", "GAME_TEST_STATS": json.dumps(GAME_STATS),
             "GAME_TEST_FIT": json.dumps({"2026-12-01": {"steps": 6400}})},
        files={"game_state.json": "{}"},
        routes=[("discord.com", discord(**discord_opts))])


SCENARIOS = {"spoiler": spoiler, "deals": deals, "arena": arena, "mtgcompare": mtgcompare, "pogo": pogo,
             "free_games": free_games, "rss": rss, "price": price, "hub": hub, "game": game}
