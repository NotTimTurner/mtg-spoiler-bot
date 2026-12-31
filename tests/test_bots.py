"""Every bot end to end, offline: fixtures in, fake webhooks out, state files checked."""
import gzip
import json
import pathlib
import tempfile
import unittest
from datetime import timedelta
from zoneinfo import ZoneInfo

import scenarios
from harness import NOW, Resp, fixture, http_error, import_bot, run_bot, serve


def run(name, dry=False, files=None, delete=None, **discord_opts):
    sc = getattr(scenarios, name)(**discord_opts)
    delete = sc.get("delete", ()) if delete is None else delete
    start = {k: v for k, v in {**sc.get("files", {}), **(files or {})}.items() if k not in delete}
    return run_bot(sc["script"], sc["routes"], sc["env"], start, delete, dry=dry, extra_files=sc.get("extra_files"))


def embed_titles(result):
    return [e["title"] for c in result.posts for e in (c.json or {}).get("embeds", [])]


class Spoilers(unittest.TestCase):
    def test_posts_new_cards_once_per_card(self):
        r = run("spoiler")
        self.assertEqual(r.raised, "")
        self.assertEqual(len(r.posts), 1)  # one message, up to 10 embeds
        self.assertEqual(embed_titles(r), ["Fresh Card {1}{U}", "Gold Card {W}{U}", "Day // Night", "New Commander {2}{G}{G}"])
        seen = r.state("seen.json")
        self.assertEqual(set(seen["tst"]), {"c0", "c1", "c2", "c4", "c5"})
        self.assertEqual(set(seen["tsc"]), {"k1", "k2"})

    def test_alt_art_dedupe(self):
        seen = run("spoiler").state("seen.json")["tst"]
        self.assertIn("c2", seen)          # showcase version of a posted card: skipped for good
        self.assertNotIn("c7", seen)       # borderless version held until the regular one has art
        self.assertNotIn("c6", seen)       # regular version still waiting on its image

    def test_placeholder_images_wait_for_a_later_run(self):
        r = run("spoiler")
        self.assertNotIn("c3", r.state("seen.json")["tst"])
        self.assertIn("Waiting on images for 2 cards", r.stdout)

    def test_commander_reprints_skipped(self):
        r = run("spoiler")
        self.assertNotIn("Old Staple", " ".join(embed_titles(r)))
        self.assertIn("TSC: skipped 1 reprints", r.stdout)

    def test_dry_run_leaves_seen_json_alone(self):
        self.assertNotIn("seen.json", run("spoiler", dry=True).files)

    def test_first_run_records_without_posting(self):
        r = run("spoiler", delete=["seen.json"], files={})
        self.assertEqual(r.posts, [])
        self.assertIn("First run", r.stdout)

    def test_failed_second_batch_keeps_the_first_batch_seen(self):
        cards = {"object": "list", "has_more": False, "data": [
            {"id": f"n{i}", "name": f"New Card {i}", "oracle_id": f"on{i}", "collector_number": str(100 + i),
             "rarity": "common", "type_line": "Instant", "image_status": "highres_scan",
             "image_uris": {"normal": f"https://img.test/n{i}.jpg"}} for i in range(12)]}
        calls = {"n": 0}

        def discord_fails_second_time(req):
            calls["n"] += 1
            if calls["n"] == 2:
                raise http_error(req.full_url, 500)
            return Resp(b"", status=204)
        sc = scenarios.spoiler()
        routes = [("api.scryfall.com/sets", serve("scryfall_sets.json")),
                  ("q=e%3Atst", lambda req: Resp(cards)),
                  ("q=e%3Atsc", lambda req: Resp({"data": [], "has_more": False})),
                  ("discord.com", discord_fails_second_time)]
        r = run_bot(sc["script"], routes, sc["env"], sc["files"])
        self.assertEqual(r.raised, "HTTPError")
        seen = r.state("seen.json")["tst"]
        self.assertEqual(len([c for c in seen if c.startswith("n")]), 10)   # first 10 posted and saved; 2 retry next run

    def test_discord_rate_limit_is_retried(self):
        r = run("spoiler", rate_limit_first=True)
        self.assertEqual(len(r.posts), 2)
        self.assertEqual(r.raised, "")


class ReleaseReminders(unittest.TestCase):
    """Prerelease heads-up and release-day posts, from the /sets data the spoiler bot loads."""

    def sets(self, today):
        from datetime import timedelta
        d = lambda n: (today + timedelta(days=n)).isoformat()
        return {"object": "list", "has_more": False, "data": [
            {"code": "nws", "name": "New Set", "released_at": d(0), "set_type": "expansion",
             "scryfall_uri": "https://scryfall.test/sets/nws"},
            {"code": "nwc", "name": "New Set Commander", "released_at": d(0), "set_type": "commander",
             "parent_set_code": "nws"},
            {"code": "nwt", "name": "New Set Tokens", "released_at": d(0), "set_type": "token"},
            {"code": "soon", "name": "Soon Set", "released_at": d(10), "set_type": "expansion"},
            {"code": "sooc", "name": "Soon Set Commander", "released_at": d(10), "set_type": "commander",
             "parent_set_code": "soon"},
            {"code": "far", "name": "Far Set", "released_at": d(40), "set_type": "expansion"},
            {"code": "alc", "name": "Digital Set", "released_at": d(0), "set_type": "alchemy", "digital": True}]}

    def test_due_reminders(self):
        from datetime import datetime
        from harness import import_bot
        bot = import_bot("spoiler_bot")
        now = datetime(2026, 12, 4, 9, 0, tzinfo=bot.ET)
        due = bot.due_reminders(self.sets(now.date())["data"], now, set())
        keys = [k for k, _ in due]
        self.assertEqual(keys, ["pre:soon", "rel:2026-12-04"])          # no tokens, digital, far or child sets
        rel = dict(due)["rel:2026-12-04"]
        self.assertEqual(rel["title"], "Out today: New Set (+1 more)")
        self.assertIn("New Set Commander", rel["description"])
        self.assertIn("<t:", dict(due)["pre:soon"]["description"])        # Discord date tags
        early = datetime(2026, 12, 4, 6, 0, tzinfo=bot.ET)                  # before 8 AM: no release post yet
        self.assertEqual([k for k, _ in bot.due_reminders(self.sets(early.date())["data"], early, set())], ["pre:soon"])
        self.assertEqual(bot.due_reminders(self.sets(now.date())["data"], now, set(keys)), [])   # once each

    def test_posted_once_through_the_spoiler_run(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        sc = scenarios.spoiler()
        # use yesterday so the post is due whatever the hour (a missed release post goes out the next day)
        sets = self.sets(datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=1))
        routes = [("api.scryfall.com/sets", lambda req: Resp(sets)),
                  ("q=e%3A", lambda req: Resp({"data": [], "has_more": False}))] + sc["routes"][-1:]
        r = run_bot(sc["script"], routes, sc["env"], sc["files"])
        self.assertEqual(r.raised, "")
        self.assertIn("Out now: New Set (+1 more)", embed_titles(r))
        done = r.state("release_reminders.json")
        self.assertTrue(any(k.startswith("rel:") for k in done))
        self.assertEqual(r.state("bot_health.json")["bots"]["releases"]["last_post_count"], len(done))
        again = run_bot(sc["script"], routes, sc["env"], {**sc["files"], "release_reminders.json": json.dumps(done)})
        self.assertEqual(again.posts, [])

    def test_reminder_failure_does_not_stop_spoilers(self):
        calls = {"n": 0}

        def first_post_fails(req):
            calls["n"] += 1
            if calls["n"] == 1:
                raise http_error(req.full_url, 400, b'{"message": "bad"}')
            return Resp(b"", status=204)
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        sc = scenarios.spoiler()
        sets = self.sets(datetime.now(ZoneInfo("America/New_York")).date() - timedelta(days=1))
        sets["data"] += json.loads(__import__("harness").fixture("scryfall_sets.json"))["data"]
        routes = ([("api.scryfall.com/sets", lambda req: Resp(sets))] + sc["routes"][1:-1]
                  + [("q=e%3A", lambda req: Resp({"data": [], "has_more": False})), ("discord.com", first_post_fails)])
        r = run_bot(sc["script"], routes, sc["env"], sc["files"])
        self.assertEqual(r.raised, "")
        self.assertIn("Fresh Card {1}{U}", embed_titles(r))                  # the spoilers still went out
        self.assertEqual(r.state("bot_health.json")["bots"]["releases"]["last_error"]["type"], "HTTPError")


class Deals(unittest.TestCase):
    def test_posts_queue_into_thread_and_events_to_tournaments(self):
        r = run("deals")
        urls = [c.url.split("/test-")[1] for c in r.posts]
        self.assertEqual(urls, ["deals?wait=true&thread_id=1572958267640913930", "tournaments?wait=true",
                                "deals?wait=true&thread_id=1572958267640913930"])
        self.assertEqual(r.state("posted_deals.json"), ["deal-001", "deal-002", "deal-003"])

    def test_rate_limit_waits_for_next_run_instead_of_a_new_thread(self):
        sc = scenarios.deals()

        def rate_limited(req):
            raise http_error(req.full_url, 429, b'{"retry_after": 5}')
        routes = [r for r in sc["routes"] if r[0] != "discord.com"] + [("discord.com", rate_limited)]
        r = run_bot(sc["script"], routes, sc["env"], sc["files"], sc["delete"])
        self.assertEqual(len(r.posts), 1)                       # tried once, no "start a thread" request
        self.assertNotIn("deals_thread.txt", r.files)
        self.assertNotIn("posted_deals.json", r.files)          # nothing marked posted: retried next run

    def test_deleted_thread_starts_a_new_one(self):
        r = run("deals", thread_gone=True)
        starts = [c.json for c in r.posts if "thread_name" in (c.json or {})]
        self.assertEqual(starts[0]["thread_name"], "Sealed & Secret Lair Finds")
        self.assertEqual(r.files["deals_thread.txt"].strip(), "new-thread-1")


class ManualDeals(unittest.TestCase):
    """post-deals.yml runs `deals_bot.py --manual`: the same single thread, never a new one."""
    DEALS = [{"title": "Test Box: $99", "body": "Details\\nhttps://shop.test/box", "tag": "secret lair"},
             {"title": "Test Bundle: $40", "body": "x" * 2500}]

    def manual(self, **discord_opts):
        import sys
        from harness import discord
        saved = sys.argv
        sys.argv = ["deals_bot.py", "--manual"]
        try:
            return run_bot("deals_bot.py", [("discord.com", discord(**discord_opts))],
                           {"DEALS_DISCORD_WEBHOOK_URL": scenarios.hook("deals"), "DEALS": json.dumps(self.DEALS)},
                           delete=["deals_thread.txt"])
        finally:
            sys.argv = saved

    def test_posts_into_the_deals_thread(self):
        r = self.manual()
        self.assertEqual(r.raised, "SystemExit")                       # sys.exit(0) after posting
        self.assertTrue(all("thread_id=1572958267640913930" in c.url for c in r.posts))
        self.assertEqual(len(r.posts), 4)                               # the long one is split in three
        self.assertFalse(any("thread_name" in (c.json or {}) for c in r.posts))
        self.assertTrue(r.posts[0].json["content"].startswith("**Test Box: $99**\nDetails\nhttps://shop.test/box"))
        self.assertEqual(r.files, {})                                   # no state saved (and no heartbeat)

    def test_gone_thread_fails_without_starting_one(self):
        r = self.manual(thread_gone=True)
        self.assertEqual(len(r.posts), 1)
        self.assertIn("next scheduled bot run starts a new one", r.stdout)
        self.assertNotIn("deals_thread.txt", r.files)


class Arena(unittest.TestCase):
    def test_daily_post_with_image_and_role_ping(self):
        r = run("arena")
        self.assertEqual(len(r.posts), 1)
        post = r.posts[0]
        self.assertTrue(post.headers["Content-type"].startswith("multipart/form-data"))
        self.assertIn(b"arena-deals.jpg", post.body)
        body = post.json
        self.assertTrue(body["content"].startswith("<@&1587138235396661480>"))
        self.assertEqual(body["allowed_mentions"], {"roles": ["1587138235396661480"]})      # only the opt-in role
        self.assertEqual(body["embeds"][0]["image"], {"url": "attachment://arena-deals.jpg"})
        self.assertEqual(set(r.state("arena_seen.json")),
                         {"at://did:plc:test/app.bsky.feed.post/today1", "at://did:plc:test/app.bsky.feed.post/old1"})

    def test_deleted_thread_starts_a_new_one(self):
        r = run("arena", thread_gone=True)
        self.assertEqual(r.files["arena_thread.txt"].strip(), "new-thread-1")


class PokemonGo(unittest.TestCase):
    def test_upcoming_events_only(self):
        r = run("pogo")
        self.assertEqual(embed_titles(r)[:3], ["Test Raid Battles", "Test Community Day", "Test Spotlight Hour"])
        self.assertIn("Kommo-O", r.posts[0].json["embeds"][0]["description"])   # missing-shiny callout

    def test_time_tags(self):
        import re
        r = run("pogo")
        raids, cd = (c.json["embeds"][0]["description"] for c in r.posts[:2])
        first = raids.splitlines()[0]
        self.assertRegex(first, r"<t:\d+:f>–<t:\d+:f> · ends <t:\d+:R>")    # exact (UTC) times: Discord tags
        self.assertNotIn(" ET", first)
        line = cd.splitlines()[0]
        self.assertIn("local time · starts <t:", line)                       # local-time event: plain clock time
        self.assertFalse(re.search(r"<t:\d+:[ft]>", line))


class PokemonGoWeeklyCard(unittest.TestCase):
    def card(self, r):
        return [c for c in r.posts if (c.json or {}).get("embeds", [{}])[0].get("title", "").startswith("Pokémon GO this week")]

    def test_card_posted_then_edited_only_on_change(self):
        r = run("pogo")
        cards = self.card(r)
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0].url.endswith("?wait=true"))
        fields = {f["name"]: f["value"] for f in cards[0].json["embeds"][0]["fields"]}
        self.assertIn("**5★:** Test Legend ✨", fields["Raid bosses now"])
        self.assertIn("**Mega:** Mega Test ✨", fields["Raid bosses now"])
        self.assertIn("**10 km (Adventure Sync):** Porygon-Z", fields["Eggs that can hatch shiny"])
        self.assertNotIn("Plain Egg Mon", fields["Eggs that can hatch shiny"])
        self.assertEqual(fields["Field research with shiny rewards"], "• Make 3 Great Throws → Ho-Oh ✨")
        missing = fields["🎯 Shiny missing from Tim's dex, available now"]
        for want in ("Jangmo-O: 1★ raids", "Porygon-Z: 10 km eggs", "Ho-Oh: field research"):
            self.assertIn(want, missing)
        self.assertNotIn("GO Battle League", fields["This week's events"])
        self.assertNotIn("Finished Event", fields["This week's events"])        # already over
        state = r.state("pogo_card.json")
        self.assertTrue(state["id"].startswith("msg-"))

        same = run("pogo", files={"pogo_card.json": json.dumps(state), "pogo_seen.json": r.files["pogo_seen.json"]})
        self.assertEqual(same.posts, [])                                   # nothing changed: no edit
        changed = run("pogo", files={"pogo_card.json": json.dumps({**state, "hash": "old"}),
                                     "pogo_seen.json": r.files["pogo_seen.json"]})
        self.assertEqual([c.method for c in changed.posts], ["PATCH"])
        self.assertTrue(changed.posts[0].url.endswith(f"/messages/{state['id']}"))

    def test_new_week_gets_a_new_card(self):
        r = run("pogo", files={"pogo_card.json": json.dumps({"week": "2000-01-03", "id": "old-card", "hash": "x"})})
        self.assertTrue(self.card(r)[0].url.endswith("?wait=true"))
        self.assertNotEqual(r.state("pogo_card.json")["id"], "old-card")

    def test_card_problem_keeps_event_posts(self):
        sc = scenarios.pogo()
        routes = [rt for rt in sc["routes"] if "min.json" not in rt[0] or "events" in rt[0]]
        routes = [("raids.min.json", lambda req: (_ for _ in ()).throw(ValueError("down")))] + routes
        r = run_bot(sc["script"], routes, sc["env"], sc["files"])
        self.assertEqual(r.raised, "")
        self.assertEqual(len(r.posts), 3)                                  # the event posts still went out
        beats = r.state("bot_health.json")["bots"]
        self.assertEqual(beats["pogo_card"]["last_error"]["type"], "ValueError")
        self.assertIn("last_ok", beats["pogo"])

    def test_fit_keeps_fields_under_the_limit(self):
        from harness import import_bot
        bot = import_bot("pogo_bot")
        value = bot.fit([f"• line {i} " + "x" * 50 for i in range(100)])
        self.assertLessEqual(len(value), 1024)
        self.assertTrue(value.endswith("more"))


class FreeGames(unittest.TestCase):
    def test_end_date_time_tag(self):
        r = run("free_games")
        self.assertRegex(r.posts[0].json["embeds"][0]["description"], r"Ends <t:\d+:D> \(<t:\d+:R>\)")

    def test_odd_end_date_no_longer_blocks_everything(self):
        sc = scenarios.free_games()
        games = json.loads(__import__("harness").fixture("gamerpower.json"))
        games[0]["end_date"] = "Dec 6, 2026"
        routes = [("gamerpower.com", lambda req: Resp(games))] + [r for r in sc["routes"] if r[0] == "discord.com"]
        r = run_bot(sc["script"], routes, sc["env"], sc["files"])
        self.assertEqual(r.raised, "")
        self.assertEqual(len(r.posts), 2)
        self.assertNotIn("Ends", r.posts[0].json["embeds"][0]["description"])

    def test_new_active_giveaways(self):
        r = run("free_games")
        self.assertEqual(embed_titles(r), ["Test Quest (Epic Games)", "Test Racer Steam"])
        self.assertIn("900003", r.state("free_games_seen.json"))  # too old: remembered without posting


class News(unittest.TestCase):
    def test_feeds_and_slickdeals_dedupe(self):
        r = run("rss")
        thread_posts = [c for c in r.posts if "thread_id=1572958099801899080" in c.url]
        self.assertEqual(len(thread_posts), 2)  # same 2 Magic deals found by 6 searches: posted once, all in one thread
        self.assertEqual(r.state("bot_health.json")["bots"]["slickdeals"]["posts_total"], 2)
        self.assertNotIn("Kitchen Knife", " ".join(embed_titles(r)))
        self.assertNotIn("Very old story", " ".join(embed_titles(r)))

    def test_slickdeals_posts_sealed_product_only(self):
        wanted = import_bot("rss_bot").is_sealed
        for title in ("Magic: The Gathering Marvel Super Heroes Play Booster Box (30 Packs) $103.95",
                      "$299.98 | Magic: The Gathering Edge of Eternities - Collector Booster Box (12 Packs) at Amazon",
                      "Magic: The Gathering The Hobbit Gift Bundle $87.95 - Amazon", "MTG Foundations Commander Deck Bundle (5 Decks)",
                      "Magic The Gathering: Tales of Middle-Earth Commander Deck 2 + Collector Booster Sample Pack $58.93",
                      "Magic: The Gathering Reality Fracture Secret Lair Bundle $99.99", "Magic the gathering Marvel 6 pack plus lands $17.91",
                      "Magic: The Gathering The Lord of the Rings and The Hobbit Booster Kit $50.99",
                      "Magic: The Gathering Avatar The Last Airbender Beginner Box $16.99", "Magic: The Gathering Star Trek 30-Pack Play Booster"):
            self.assertTrue(wanted(title), title)
        for title in ("Magic: The Gathering Star Trek Play Booster Pack $4.49", "MTG Bloomburrow Collector Booster $21",
                      "Save up to 40% on select Magic: The Gathering Star Trek card packs Bestbuy.com",
                      "Magic: The Gathering Star Trek Prerelease Pack $20", "MTG Commander Deck Box with Handle, 6 Removable Boxes",
                      "Ultra Pro - UV Magnetic ONE-Touch for Standard Size Card Booster Pack - Protect Your Magic The Gathering Cards",
                      "Games Outpost - Nationwide Reality Fracture Magic the Gathering Giveaway", "Dairy queen- Spellbound secret lair (win free items)",
                      "12-Count Mr. Clean Magic Eraser (Upgraded Version) $7.07", "Apple Magic Keyboard bundle",
                      "National Geographic Epic Magic Kit with 175+ Tricks", "Pokemon Elite Trainer Box $59.99"):
            self.assertFalse(wanted(title), title)

    def test_playstation_blog_goes_to_gaming_news(self):
        r = run("rss")
        ps = [c for c in r.posts if c.json["username"] == "PlayStation Blog"]
        self.assertEqual([c.json["embeds"][0]["title"] for c in ps],
                         ["Test Saga: Final Fantasy demo out today"])   # not the photo contest, nor Gematsu's delay story
        self.assertTrue(all("test-gaming-news" in c.url for c in ps))

    def test_gaming_news_junk_is_dropped_and_remembered(self):
        r = run("rss")
        self.assertEqual([c.json["embeds"][0]["title"] for c in r.posts if c.json["username"] == "Gematsu"],
                         ["God of War Test delayed to May 20, 2027"])
        self.assertEqual(sorted(r.state("rss_seen.json")["Gematsu"]), ["gematsu-1", "gematsu-2", "gematsu-3"])
        self.assertIn("ps-3", r.state("rss_seen.json")["PlayStation Blog"])    # the repeated story

    def test_gaming_news_filter_file(self):
        rss = import_bot("rss_bot")
        rules = rss.load_filter(rss.FILTERS["Gematsu"])
        for title in ("PlayStation Plus Monthly Games for December: Tony Hawk’s Pro Skater 3+4",
                      "PlayStation Store’s Holiday Sale promotion starts December 21",
                      "Pokémon Pokopia DLC ‘Expansion Pass Part 2’ details new features",
                      "Final Fantasy X: 25th Anniversary Interview", "Marvel’s Iron Man announced for PS5, Xbox Series, and PC",
                      "Mega Man: Dual Override launches April 23 on PS5 &amp; PS4", "The Game Awards 2026 winners announced"):
            self.assertTrue(rss.worth_posting(title, rules), title)
        for title in ("Famitsu Sales: 12/14/26 - 12/20/26 [Update]", "Share of the Week: Grand Theft Auto VI",
                      "Arcade Archives Gaiapolis launches December 24", "Maximum Thunderness launches January 12, 2027",
                      "Marvel’s Wolverine update now available, adds new suit, expanded combat options",
                      "(Philippines Only) PlayStation Holiday Sale 2026", "Onimusha: Way of the Sword sales top two million",
                      "The Legend of Heroes: Trails beyond the Horizon II announced for PS5", "Megaton Musashi announced"):
            self.assertFalse(rss.worth_posting(title, rules), title)

    def test_gaming_news_filter_missing_or_empty_posts_everything(self):
        rss = import_bot("rss_bot")
        self.assertIsNone(rss.load_filter(rss.HERE / "no_such_filter.txt"))
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "f.txt"
            p.write_text("[never]\nFamitsu\n", encoding="utf-8")
            self.assertIsNone(rss.load_filter(p))

    def test_one_story_from_two_sites(self):
        same = import_bot("rss_bot").same_story
        self.assertTrue(same("PlayStation Plus Monthly Games lineup for December 2026 announced",
                             "PlayStation Plus Monthly Games for December: Tony Hawk’s Pro Skater 3+4, Dragon Ball Xenoverse 2"))
        self.assertTrue(same("Mega Man: Dual Override launches April 23, 2027", "Mega Man: Dual Override launches April 23 on PS5 & PS4"))
        self.assertFalse(same("God of War Laufey delayed to May 20, 2027",
                              "God of War Laufey’s new Story Trailer showcases Faye’s deadly magic"))
        self.assertFalse(same("Kingdom Hearts IV announced", "Kingdom Hearts Collection launches March 3"))

    def test_magic_news_sites_go_to_mtg_news(self):
        r = run("rss")
        for site in ("MTG Rocks", "Magic Spoiler", "Card Kingdom"):
            posts = [c for c in r.posts if c.json["username"] == site]
            self.assertTrue(posts, site)
            self.assertTrue(all("test-mtg-news" in c.url for c in posts))

    def test_pbandai_posts_stand_out(self):
        r = run("rss")
        kits = {c.json["embeds"][0]["title"]: c.json["embeds"][0] for c in r.posts
                if c.json["username"] == "Gundam Kits Collection"}
        pb = kits["P-Bandai: HG Test Gundam [Clear Color] - Release Info"]
        self.assertEqual(pb["author"], {"name": "🛒 P-Bandai pre-order"})
        self.assertTrue(pb["description"].startswith("**Release:** May 2027 · **Price:** 3,300 yen\n"))
        plain = kits["HG Test Gundam revealed"]
        self.assertNotIn("author", plain)
        self.assertEqual(plain["description"], "New HG kit.")

    def test_g_gundam_names(self):
        rss = import_bot("rss_bot")
        hit = lambda title, text="", feed="Gundam Kits Collection": rss.g_gundam(feed, {"title": title, "text": text})
        for title in ("P-Bandai: HGFC 1/144 Gundam Spiegel - Release Info", "1/144 G Gundam Models are getting Reissued",
                      "RG 1/144 God Gundam announced", "MG 1/100 SHINING GUNDAM - Release Info", "HGFC Master Gundam & Fuunsaiki",
                      "HG Gundam Maxter re-release", "HG Burning Gundam revealed", "Mobile Fighter G-Gundam Blu-ray",
                      "HGFC 1/144 ゴッドガンダム", "機動武闘伝Gガンダム", "P-Bandai: God Gundam [Custom Color] - Release Info"):
            self.assertTrue(hit(title), title)
        for title in ("HG Gundam Aerial - Release Info", "RG Gundam Ver. 2.0", "HG 1/144 Build Burning Gundam",
                      "HGBF Try Burning Gundam", "HG Kamiki Burning Gundam", "HG Full Armor Gundam [Thunderbolt Ver.]",
                      "Gundam Thunderbolt Gundam", "SD Gundam G Generation Eternal", "HGガンダム", "サンダーボルトガンダム",
                      "HG Rising Freedom Gundam", "Master Grade Gundam Ver. Ka", "MG God Gundam - Custom Build",
                      "REVIEW: RG God Gundam"):
            self.assertFalse(hit(title), title)
        self.assertEqual(hit("GunPla Lineup May 2027", "HG Zaku, HG Gundam Rose [Re-release]"), "gundam rose")
        self.assertFalse(hit("Some shooter announced", "also G Gundam", "Gematsu"))      # game sites: title only
        self.assertFalse(hit("G Gundam card deck", feed="MTG Rocks"))

    def test_g_gundam_news_pings_tim_only(self):
        feed = fixture("atom_gunpla.xml").replace(b"HG Test Gundam revealed", b"HG God Gundam revealed")
        for tim, start, allowed in (("4242", "<@4242> ", {"users": ["4242"]}), ("", "\U0001f94a", {"parse": []})):
            sc = scenarios.rss()
            sc["env"]["TIM_DISCORD_ID"] = tim
            sc["routes"].insert(0, ("gundamkitscollection.com", lambda req: Resp(feed, "application/xml")))
            r = run_bot(sc["script"], sc["routes"], sc["env"], sc["files"])
            kits = {c.json["embeds"][0]["title"]: c.json for c in r.posts if c.json["username"] == "Gundam Kits Collection"}
            self.assertTrue(kits["HG God Gundam revealed"]["content"].startswith(start))
            self.assertEqual(kits["HG God Gundam revealed"]["allowed_mentions"], allowed)
            other = kits["P-Bandai: HG Test Gundam [Clear Color] - Release Info"]
            self.assertNotIn("content", other)
            self.assertEqual(other["allowed_mentions"], {"parse": []})

    def test_deleted_thread_starts_a_new_one(self):
        r = run("rss", thread_gone=True)
        self.assertEqual(r.files["slickdeals_sealed_thread.txt"].strip(), "new-thread-1")


class PriceAlerts(unittest.TestCase):
    def test_spikes_since_three_days_ago(self):
        r = run("price")
        desc = r.posts[0].json["embeds"][0]["description"]
        self.assertIn("Foil Jump", desc)
        self.assertIn("Spiky Card", desc)
        self.assertNotIn("Flat Card", desc)
        rec = r.state("bot_health.json")["bots"]["price"]
        self.assertEqual(rec["last_ok"], rec["last_post"])       # a good check once the post is out

    def test_failed_post_is_not_a_good_check(self):
        sc = scenarios.price()
        routes = sc["routes"][:-1] + [("discord.com", lambda req: (_ for _ in ()).throw(ValueError("boom")))]
        r = run_bot(sc["script"], routes, sc["env"], extra_files=sc["extra_files"])
        rec = r.state("bot_health.json")["bots"]["price"]
        self.assertNotIn("last_ok", rec)                         # healthcheck sees the failure
        self.assertEqual(rec["last_error"]["type"], "ValueError")

    def _history(self, days, alerted=None):
        """Scenario with one snapshot per {days ago: prices}, and alerted.json if given."""
        sc = scenarios.price()
        today = NOW.astimezone(ZoneInfo("America/New_York")).date()
        files = {f"price_history/prices-{today - timedelta(days=n)}.json.gz": gzip.compress(json.dumps(p).encode())
                 for n, p in days.items()}
        if alerted is not None:
            files["price_history/alerted.json"] = json.dumps(
                {k: {"price": p, "last": str(today - timedelta(days=n))} for k, (p, n) in alerted.items()}).encode()
        return run_bot(sc["script"], sc["routes"], sc["env"], extra_files=files)

    BASE = {"p1:n": 5.00, "p1:f": 29.00, "p2:n": 4.90, "p6:f": 2.00}

    def test_alerted_prices_are_remembered(self):
        alerted = run("price").state("price_history/alerted.json")
        self.assertEqual({k: v["price"] for k, v in alerted.items()}, {"p1:n": 12.00, "p6:f": 8.00})

    def test_same_spike_is_not_posted_again(self):
        r = self._history({3: self.BASE}, alerted={"p1:n": (12.00, 1), "p6:f": (7.50, 1)})
        self.assertEqual(r.posts, [])
        rec = r.state("bot_health.json")["bots"]["price"]
        self.assertIn("last_ok", rec)                            # a quiet day is still a good check
        self.assertNotIn("last_error", rec)

    def test_only_new_spikes_are_listed(self):
        r = self._history({3: self.BASE}, alerted={"p1:n": (12.00, 1)})
        desc = r.posts[0].json["embeds"][0]["description"]
        self.assertIn("Foil Jump", desc)
        self.assertNotIn("Spiky Card", desc)

    def test_another_full_jump_alerts_again(self):
        r = self._history({3: self.BASE}, alerted={"p1:n": (7.60, 1), "p6:f": (8.00, 1)})
        desc = r.posts[0].json["embeds"][0]["description"]
        self.assertIn("Spiky Card", desc)                        # $7.60 alerted, now $12.00
        self.assertNotIn("Foil Jump", desc)

    def test_old_alert_is_forgotten_once_its_jump_left_the_window(self):
        r = self._history({3: self.BASE}, alerted={"p1:n": (12.00, 4), "p6:f": (8.00, 1)})
        self.assertIn("Spiky Card", r.posts[0].json["embeds"][0]["description"])

    def test_posts_from_before_the_memory_existed_count_as_alerted(self):
        # Spiky Card went out yesterday; Foil Jump only jumped today. No alerted.json yet.
        r = self._history({2: self.BASE, 1: {**self.BASE, "p1:n": 12.00}})
        desc = r.posts[0].json["embeds"][0]["description"]
        self.assertIn("Foil Jump", desc)
        self.assertNotIn("Spiky Card", desc)

    def test_failed_post_is_not_remembered(self):
        sc = scenarios.price()
        routes = sc["routes"][:-1] + [("discord.com", lambda req: (_ for _ in ()).throw(ValueError("boom")))]
        r = run_bot(sc["script"], routes, sc["env"], extra_files=sc["extra_files"])
        self.assertNotIn("price_history/alerted.json", r.files)

    def test_malformed_webhook_skips_with_a_clear_reason(self):
        sc = scenarios.price()
        env = {**sc["env"], "PRICE_ALERTS_WEBHOOK_URL": "discord.com/api/webhooks/000/test-price-alerts"}
        r = run_bot(sc["script"], sc["routes"], env, extra_files=sc["extra_files"])
        self.assertEqual(r.calls, [])                            # nothing downloaded or posted
        self.assertIn("should start with https://", r.stdout)
        self.assertNotIn("test-price-alerts", r.stdout)          # the address itself is never printed
        self.assertIn("https://", r.state("bot_health.json")["bots"]["price"]["last_skip"]["reason"])


class Hub(unittest.TestCase):
    def test_today_post_and_shiny_card_edit(self):
        r = run("hub")
        self.assertEqual([c.method for c in r.posts], ["POST", "PATCH"])
        fields = {f["name"] for f in r.posts[0].json["embeds"][0]["fields"]}
        self.assertTrue({"Weather", "Calendar", "Pokémon GO"} <= fields)
        self.assertTrue(r.posts[1].url.endswith("/messages/shiny-card-1"))

    def test_overnight_counts_come_from_running_totals(self):
        r = run("hub")
        overnight = next(f["value"] for f in r.posts[0].json["embeds"][0]["fields"] if f["name"] == "Overnight")
        self.assertIn("12 new spoilers", overnight)
        self.assertIn("3 deals and 1 Arena deal post", overnight)
        self.assertEqual(r.state("hub_state.json")["postCounts"]["spoilers"], 112)

    def test_pogo_times(self):
        from datetime import date, datetime, timezone
        from harness import import_bot
        hub = import_bot("hub_bot")
        d = date(2026, 12, 5)
        utc = {"start": "2026-12-05T15:00:00.000Z", "end": "2026-12-08T01:00:00.000Z"}
        ts = lambda s: int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
        self.assertEqual(hub.pogo_when(d, date(2026, 12, 8), utc, d), f"starts <t:{ts(utc['start'])}:t>")
        self.assertEqual(hub.pogo_when(date(2026, 12, 4), date(2026, 12, 8), utc, d), f"until <t:{ts(utc['end'])}:D>")
        local = {"start": "2026-12-05T14:00:00.000", "end": "2026-12-05T17:00:00.000"}
        self.assertEqual(hub.pogo_when(d, d, local, d), "today 2:00 PM local–5:00 PM local")
        last = {"start": "2026-12-01T10:00:00.000", "end": "2026-12-05T20:00:00.000"}
        self.assertEqual(hub.pogo_when(date(2026, 12, 1), d, last, d), "last day, ends 8:00 PM local")

    def test_reminder_dates(self):
        from datetime import date
        from harness import import_bot
        hub = import_bot("hub_bot")
        today = date(2026, 12, 20)
        got = hub.dated_items("31|Card renews\n01-05|Car registration\n2026-12-22|Dentist\n2025-01-01|Past\nnot a line", today, 45)
        self.assertIn((date(2026, 12, 31), "Card renews"), got)
        self.assertIn((date(2027, 1, 31), "Card renews"), got)
        self.assertIn((date(2027, 1, 5), "Car registration"), got)
        self.assertIn((date(2026, 12, 22), "Dentist"), got)
        self.assertNotIn("Past", [l for _, l in got])
        feb = hub.dated_items("31|X", date(2027, 2, 1), 30)
        self.assertEqual(feb[0][0], date(2027, 2, 28))       # short month: last day

    def test_reminders_post_when_hooked_up(self):
        from harness import hook
        r = run("hub")
        self.assertEqual(len(r.posts), 2)                     # no #reminders post without its webhook
        sc = scenarios.hub()
        sc["env"].update(REMINDERS_WEBHOOK_URL=hook("reminders"), FORCE_REMINDERS="1", REMINDERS="05|Test renewal")
        r = run_bot(sc["script"], sc["routes"], sc["env"], sc["files"])
        rem = [c.json for c in r.posts if c.json and c.json.get("username") == "Reminders"]
        self.assertEqual(len(rem), 1)
        text = json.dumps(rem[0], ensure_ascii=False)
        self.assertIn("Test renewal", text)
        self.assertEqual(r.state("hub_state.json")["remindersPosted"][:2], "20")


def failing_on(call_number, then=None):
    """Fake Discord that fails the Nth call with a 500, otherwise answers like discord()."""
    from harness import discord
    ok, calls = then or discord(), {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == call_number:
            raise http_error(req.full_url, 500)
        return ok(req)
    return handler


class SaveAsYouPost(unittest.TestCase):
    def test_quest_log_outbox_resumes_without_duplicates(self):
        sc = scenarios.game()
        first = run_bot(sc["script"], [("discord.com", failing_on(4))], sc["env"], sc["files"])
        sent_first = [c.json for c in first.posts][:3]          # calls 1-3 succeeded (1 = guide card)
        state = first.state("game_state.json")
        self.assertTrue(state["outbox"])                          # the rest are queued, saved
        second = run_bot(sc["script"], sc["routes"], sc["env"], {"game_state.json": json.dumps(state)})
        titles = lambda posts: [json.dumps(p, sort_keys=True) for p in posts]
        resent = [c.json for c in second.posts if "Mission board" not in json.dumps(c.json)]
        self.assertFalse(set(titles(sent_first[1:])) & set(titles(resent)))   # nothing posted twice
        everything = [c.json for c in scenarios_run_once()]
        self.assertEqual(len(sent_first) - 1 + len(resent), len(everything))  # and nothing lost
        self.assertEqual(second.state("game_state.json")["outbox"], [])


def scenarios_run_once():
    """Quest Log's non-board posts in a run where Discord never fails."""
    sc = scenarios.game()
    r = run_bot(sc["script"], sc["routes"], sc["env"], sc["files"])
    return [c for c in r.posts if "Mission board" not in json.dumps(c.json) and "Workout Guides" not in json.dumps(c.json)]


class QuestLog(unittest.TestCase):
    def test_test_mode_run(self):
        r = run("game")
        self.assertEqual(r.raised, "")
        board = [c for c in r.posts if "Mission board" in json.dumps(c.json)]
        self.assertEqual(len(board), 1)
        self.assertIn("pedal about **36 min** or row about **19 min**", json.dumps(r.posts[-2].json, ensure_ascii=False))

    def test_pedal_minutes_scale_with_steps_left(self):
        gb = import_bot("game_bot")
        self.assertEqual(gb.pedal_minutes(9996), 1)    # 4 steps short: no 10-minute floor any more
        self.assertEqual(gb.pedal_minutes(9850), 2)
        self.assertEqual(gb.pedal_minutes(6400), 36)
        self.assertEqual(gb.row_minutes(6400), 19)     # rowing counts steps faster than the pedal
        self.assertEqual(gb.pedal_minutes(0), 60)      # capped
        self.assertEqual(gb.pedal_minutes(10000), 0)
        self.assertIn("lap around the house", gb.pedal_line(9996))
        self.assertIn("pedal about **2 min**", gb.pedal_line(9850))


class PillsFromDayPage(unittest.TestCase):
    """The Day page posts DONE {"pills": 4} once all four are ticked; that day then earns the +5 XP."""
    def test_done_pills_earn_xp(self):
        sc = scenarios.game()
        stats = {"2026-12-02": {"cal": 1800, "budget": 1848}}
        def xp_lines(flags):
            env = {**sc["env"], "GAME_TEST_NOW": "2026-12-03T09:00:00", "GAME_TEST_STATS": json.dumps(stats),
                   "GAME_TEST_FLAGS": json.dumps(flags)}
            r = run_bot(sc["script"], sc["routes"], env, sc["files"])
            self.assertEqual(r.raised, "")
            return r.state("game_state.json")["days"]["2026-12-02"]
        self.assertFalse(xp_lines({})["hits"].get("pills"))
        day = xp_lines({"2026-12-02": {"pills": 4}})
        self.assertTrue(day["hits"]["pills"])


class DailyWeighIn(unittest.TestCase):
    """Daily weigh-in quest (from WEIGH_START): a Fitbit weight, STATS weight or a DONE {"weighed": true} earns +10 XP."""
    def day(self, stats, flags=None, fit=None):
        sc = scenarios.game()
        env = {**sc["env"], "GAME_TEST_NOW": "2026-12-15T09:00:00", "GAME_TEST_STATS": json.dumps(stats),
               "GAME_TEST_FLAGS": json.dumps(flags or {}), "GAME_TEST_FIT": json.dumps(fit or {})}
        r = run_bot(sc["script"], sc["routes"], env, sc["files"])
        self.assertEqual(r.raised, "")
        return r.state("game_state.json")["days"]["2026-12-14"]

    def test_weigh_in_sources(self):
        base = {"cal": 1800, "budget": 1848}
        none = self.day({"2026-12-14": dict(base)})
        self.assertFalse(none["hits"]["weighed"])
        fit = self.day({"2026-12-14": dict(base)}, fit={"2026-12-14": {"weight": 210.4}})
        self.assertTrue(fit["hits"]["weighed"])
        self.assertEqual(fit["xp"] - none["xp"], 10)
        self.assertTrue(self.day({"2026-12-14": {**base, "weight": 210.4}})["hits"]["weighed"])
        self.assertTrue(self.day({"2026-12-14": dict(base)}, flags={"2026-12-14": {"weighed": True}})["hits"]["weighed"])

    def test_no_back_pay(self):
        sc = scenarios.game()
        env = {**sc["env"], "GAME_TEST_NOW": "2026-12-13T09:00:00",
               "GAME_TEST_STATS": json.dumps({"2026-12-12": {"cal": 1800, "budget": 1848, "weight": 210.0}})}
        r = run_bot(sc["script"], sc["routes"], env, sc["files"])
        self.assertFalse(r.state("game_state.json")["days"]["2026-12-12"]["hits"]["weighed"])


class WeekCloseBust(unittest.TestCase):
    """Week penalties double if Tim was busted on that week's Sunday, whatever the bust state when the week settles."""
    def close(self, bust):
        from datetime import date
        from harness import import_bot
        gb = import_bot("game_bot")
        state = {"xp": 0, "ledger": {}, "busts": [bust] if bust else []}
        days = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28", "2026-11-29",
                "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06"]
        for k in days[:7]:   # the week before closes first; settle it so only the Nov 30 week matters
            state["ledger"]["day:" + k] = {"amount": 0, "date": k}
        state["ledger"]["week:2026-11-23"] = {"amount": 1000, "date": "2026-11-29"}   # keep the balance positive
        stats = {k: {"cal": 1800, "budget": 1848} for k in days[7:]}   # no lifts that week
        gb.settle(state, stats, date(2026, 12, 8))
        return state["ledger"]["week:2026-11-30"]["amount"]

    def test_bust_paid_monday_still_doubles_its_week(self):
        single = self.close(None)
        self.assertLess(single, 0)
        paid_monday = self.close({"week": "2026-11-16", "owed": 10, "saved": 10, "from": "2026-11-24", "paid": "2026-12-07"})
        self.assertEqual(paid_monday, 2 * single)

    def test_bust_paid_before_sunday_does_not_double(self):
        paid_friday = self.close({"week": "2026-11-16", "owed": 10, "saved": 10, "from": "2026-11-24", "paid": "2026-12-04"})
        self.assertEqual(paid_friday, self.close(None))


class Pause(unittest.TestCase):
    """PAUSES: those days are never scored, not even once the pause is over (settle() re-scores every past day)."""
    PAUSE = ("2026-12-24", "2027-01-03")
    GOOD = {"cal": 1800, "budget": 1848, "protein": 150, "fat": 40, "steps": 11000}

    def bot(self):
        from datetime import date, timedelta
        gb = import_bot("game_bot")
        self.assertIn(self.PAUSE, gb.PAUSES)
        gb.EXERCISE_BREAKS[:] = []  # the pause alone
        state = {"xp": 0, "days": {}, "ledger": {"week:pre": {"amount": 100, "date": "2026-12-20"}}, "busts": []}
        d = date.fromisoformat(gb.MONEY_START)
        while d < date(2026, 12, 21):  # everything before the pause's first week is settled already
            state["ledger"]["day:" + d.isoformat()] = {"amount": 0, "date": d.isoformat()}
            if d.weekday() == 0:
                state["ledger"]["week:" + d.isoformat()] = {"amount": 0, "date": d.isoformat()}
            d += timedelta(days=1)
        return gb, state

    def new(self, state):
        return {k: e["amount"] for k, e in state["ledger"].items() if k != "week:pre" and k.split(":")[1] >= "2026-12-21"}

    def settle(self, stats, until, fit=None, start=100):
        """Settle once a day from Dec 24 through `until`, as the live bot does. Dates before Dec 21 are left out of the result."""
        from datetime import date, timedelta
        gb, state = self.bot()
        state["ledger"]["week:pre"]["amount"] = start
        base = {k: e["amount"] for k, e in state["ledger"].items()}
        msgs, d = [], date(2026, 12, 24)
        while d <= until:
            msgs += gb.settle(state, {**stats}, d, fit)
            for k, v in base.items():  # old days re-score as misses here (no stats for them); keep them at 0
                state["ledger"][k]["amount"] = v
            d += timedelta(days=1)
        return gb, state, msgs

    def test_paused_days_never_get_scored(self):
        from datetime import date
        stats = {"2026-12-21": self.GOOD, "2026-12-22": self.GOOD, "2026-12-23": self.GOOD, "2026-12-26": {"cal": 4000, "budget": 1848}}
        _, state, msgs = self.settle(stats, date(2027, 1, 12), start=1000)
        new = self.new(state)
        self.assertFalse([k for k in new if k.startswith("day:") and self.PAUSE[0] <= k[4:] <= self.PAUSE[1]])
        self.assertEqual((new["day:2026-12-21"], new["day:2026-12-22"]), (5, 5))   # earned before the pause: kept
        self.assertEqual(new["day:2026-12-23"], 4)                                 # the last day before it is a normal day
        self.assertEqual((new["week:2026-12-21"], new["week:2026-12-28"]), (0, 0))
        self.assertEqual(new["day:2027-01-04"], 0)                                 # first day back: misses are free
        self.assertLess(new["day:2027-01-05"], 0)                                  # the day after: nothing logged is a miss again
        self.assertEqual(new["week:2027-01-04"], -9)                               # and three missing lifts cost money
        self.assertNotIn(date(2026, 12, 28), [p[0] for kind, p in msgs if kind == "week"])  # no payday post for a paused week

    def test_paused_days_cover_only_as_many_lifts(self):
        from datetime import date
        gb, state = self.bot()
        gb.PAUSES[:] = [("2026-12-27", "2027-01-03")]  # one paused day in the week of Dec 21, no lifts: two still count
        gb.settle(state, {}, date(2026, 12, 29))
        self.assertEqual(state["ledger"]["week:2026-12-21"]["amount"], -6)

    def test_no_bust_or_weight_money_in_paused_weeks(self):
        from datetime import date
        fit = {"2026-12-19": {"weight": 200.0}, "2026-12-22": {"weight": 205.0}, "2027-01-02": {"weight": 190.0}, "2027-01-05": {"weight": 206.0}}
        _, state, _ = self.settle({}, date(2027, 1, 5), fit, start=-50)
        self.assertEqual(state["busts"], [])
        self.assertEqual(state["ledger"]["week:2026-12-21"]["amount"], 0)

    def test_streaks_carry_over(self):
        from datetime import date
        gb, state = self.bot()
        for k in ("2026-12-22", "2026-12-23", "2027-01-04"):
            state["days"][k] = {"xp": 0, "hits": {"logged": True}}
        self.assertEqual(gb.streak(state, "logged", date(2026, 12, 30)), 2)
        self.assertEqual(gb.streak(state, "logged", date(2027, 1, 5)), 3)
        self.assertEqual(gb.streak(state, "logged", date(2027, 1, 6)), 0)   # a missed day after the pause still breaks it

    def test_quests(self):
        from datetime import datetime
        gb, state = self.bot()
        q = {"title": "T", "note": "", "reward": 5, "penalty": 2, "xp": 20, "reveal": "08:00"}
        quests = {"before": {**q, "date": "2026-12-23", "due": "2026-12-25T12:00"}, "in": {**q, "date": "2026-12-30", "due": "2026-12-30T20:00"},
                  "after": {**q, "date": "2027-01-04", "due": "2027-01-04T20:00"}}
        at = lambda s: datetime.fromisoformat(s).replace(tzinfo=gb.ET)
        self.assertEqual(gb.system_quests(state, {k: quests[k] for k in ("in",)}, set(), at("2026-12-30T09:00")), ([], []))
        state["system"]["revealed"] += ["before", "after"]
        gb.system_quests(state, quests, set(), at("2027-01-05T09:00"))
        self.assertEqual({k: r["result"] for k, r in state["system"]["quests"].items()}, {"after": "failed"})

    def test_run_inside_the_pause_is_quiet(self):
        sc = scenarios.game()
        for now in ("2026-12-28T17:30:00", "2026-12-30T21:10:00"):
            env = {**sc["env"], "GAME_TEST_NOW": now, "GAME_TEST_FIT": "{}",
                   "GAME_TEST_STATS": json.dumps({"2026-12-23": self.GOOD, "2026-12-27": {"cal": 4000, "budget": 1848}})}
            r = run_bot(sc["script"], sc["routes"], env, sc["files"])
            self.assertEqual(r.raised, "")
            sent = json.dumps([c.json for c in r.posts], ensure_ascii=False)
            self.assertNotIn("📟", sent)
            self.assertIn("Back on Mon Jan 4", sent)
            state = r.state("game_state.json")
            self.assertNotIn("2026-12-27", state["days"])
            self.assertEqual(state["board"]["pauses"][0], list(self.PAUSE))
        env["GAME_TEST_NOW"] = "2027-01-04T21:10:00"
        r = run_bot(sc["script"], sc["routes"], env, sc["files"])
        sent = json.dumps([c.json for c in r.posts], ensure_ascii=False)
        self.assertIn("📟", sent)
        self.assertNotIn("Game paused", sent)


class ExerciseBreak(unittest.TestCase):
    """EXERCISE_BREAKS: food still scores, but missed lifts, steps and the Saturday walk never cost anything."""
    FOOD = {"cal": 1800, "budget": 1848, "protein": 150, "fat": 40, "steps": 3000}

    def close(self, stats, until=(2027, 1, 20), fit=None):
        from datetime import date, timedelta
        gb = import_bot("game_bot")
        gb.EXERCISE_BREAKS[:] = [("2026-12-28", "2027-01-10")]   # these tests use a break that ends Jan 10
        gb.MONEY_START = "2027-01-04"
        state = {"xp": 0, "days": {}, "ledger": {"week:pre": {"amount": 100, "date": "2027-01-03"}}, "busts": []}
        msgs, d = [], date(2027, 1, 5)
        while d <= date(*until):   # once a day, long past the end: old days are re-scored every run
            msgs += gb.settle(state, stats, d, fit)
            d += timedelta(days=1)
        return gb, {k: e["amount"] for k, e in state["ledger"].items()}, msgs

    def week(self, **extra):
        return {f"2027-01-{i:02d}": {**self.FOOD, **extra.get(f"d{i}", {})} for i in range(4, 11)}

    def test_only_food_counts(self):
        stats = self.week(d5={"protein": 90}, d6={"cook_extra": True}, d10={"meal_prep": True})
        _, led, msgs = self.close(stats)
        self.assertEqual([led[f"day:2027-01-{i:02d}"] for i in range(4, 11)], [4, 2, 5, 4, 4, 4, 7])
        self.assertEqual(led["week:2027-01-04"], 0)
        lines = next(p[2] for kind, p in msgs if kind == "week")
        self.assertEqual(lines, ["🏋️ Lifts: 0 of 3 this week (no charge, exercise break)"])
        self.assertEqual((led["day:2027-01-11"], led["week:2027-01-11"]), (-5, -9))   # the day after: everything is back

    def test_missed_food_still_costs(self):
        _, led, _ = self.close({})
        self.assertEqual(led["day:2027-01-04"], 0)     # first day back after the pause: misses are free
        self.assertEqual(led["day:2027-01-05"], -4)
        self.assertEqual(led["day:2027-01-06"], -5)    # and cook extra
        self.assertEqual(led["day:2027-01-09"], -4)
        self.assertEqual(led["day:2027-01-10"], -7)    # and meal prep
        self.assertEqual(led["week:2027-01-04"], 0)

    def test_perfect_week_and_done_exercise_still_pay(self):
        stats = self.week(d6={"cook_extra": True}, d10={"meal_prep": True})
        self.assertEqual(self.close(stats)[1]["week:2027-01-04"], 5)
        stats["2027-01-09"].update(steps=12500, workout="A")
        self.assertEqual(self.close(stats)[1]["day:2027-01-09"], 4 + 1 + 3 + 3)

    def test_streaks(self):
        from datetime import date
        gb = import_bot("game_bot")
        gb.EXERCISE_BREAKS[:] = [("2026-12-28", "2027-01-10")]   # these tests use a break that ends Jan 10
        good = {"logged": True, "steps": True}
        state = {"days": {"2026-12-23": {"hits": good}, "2027-01-05": {"hits": good}, "2027-01-11": {"hits": good},
                          **{f"2027-01-{i:02d}": {"hits": {"logged": True, "steps": False}} for i in (4, 6, 8, 9, 10)}}}
        self.assertEqual(gb.streak(state, "steps", date(2027, 1, 12)), 3)
        self.assertEqual(gb.streak(state, "steps", date(2027, 1, 13)), 0)
        self.assertEqual(gb.streak(state, "logged", date(2027, 1, 12)), 4)   # Jan 7 not logged: a food streak still breaks

    def test_quests(self):
        import os
        import random
        from datetime import datetime
        from unittest import mock
        gb = import_bot("game_bot")
        at = lambda s: datetime.fromisoformat(s).replace(tzinfo=gb.ET)
        asks = ["Take a 20-minute walk", "Knee push-ups x 15", "Row 2,000 m", "Stretch for 10 minutes", "Hold a plank", "Go up the stairs 5 times"]
        fine = ["Drink water with dinner", "Tidy your desk", "Read a chapter", "Sort a box of cards", "Try a new vegetable", "Return a library book"]
        self.assertEqual([gb.is_exercise({"title": t}) for t in asks + fine], [True] * 6 + [False] * 6)
        self.assertTrue(gb.is_exercise({"title": "Fresh air", "note": "Go for a walk"}))
        pool = [{"title": t, "note": "", "reward": 5, "xp": 30} for t in asks + fine[:1]]
        with mock.patch.dict(os.environ, {"GAME_TEST_POOL": json.dumps(pool)}):
            for seed in range(20):
                state = {"system": {"plan": {"week": "2027-01-04", "days": ["2027-01-05"]}}}
                self.assertEqual(gb.roll_quests(state, {}, at("2027-01-05T06:30"), random.Random(seed))["sq-2027-01-05"]["title"], fine[0])
        q = {"title": asks[0], "note": "", "reward": 5, "penalty": 2, "xp": 20, "reveal": "08:00", "date": "2027-01-10", "due": "2027-01-10T20:00"}
        state = {"xp": 0, "ledger": {}, "system": {"revealed": ["walk", "food"]}}
        gb.system_quests(state, {"walk": q, "food": {**q, "title": fine[0]}}, set(), at("2027-01-12T09:00"))
        self.assertEqual({k: r["result"] for k, r in state["system"]["quests"].items()}, {"food": "failed"})

    def test_no_lift_boss(self):
        from datetime import date
        gb = import_bot("game_bot")
        gb.EXERCISE_BREAKS[:] = [("2026-12-28", "2027-01-10")]   # these tests use a break that ends Jan 10
        for monday, days, boss in ((date(2027, 1, 11), range(4, 11), False), (date(2027, 1, 18), range(11, 18), True)):
            state = {"days": {f"2027-01-{i:02d}": {"hits": {"lift": False, "cal": True}} for i in days}}
            self.assertEqual(gb.pick_boss(state, monday) == "lift", boss)

    def test_break_runs_through_jan_17(self):
        gb = import_bot("game_bot")
        self.assertTrue(all(gb.on_break(f"2027-01-{i:02d}") for i in range(4, 18)))
        self.assertIsNone(gb.on_break("2027-01-18"))
        gb.MONEY_START = "2027-01-11"
        week = {f"2027-01-{i}": {**self.FOOD, "cook_extra": True, "meal_prep": True} for i in range(11, 18)}
        state = {"xp": 0, "days": {}, "ledger": {}, "busts": []}
        gb.settle(state, week, gb.date(2027, 1, 22), None)
        amounts = {k: e["amount"] for k, e in state["ledger"].items()}
        self.assertEqual([amounts[f"day:2027-01-{i}"] for i in range(11, 18)], [4, 4, 5, 4, 4, 4, 7])   # food only, nothing charged
        self.assertEqual(amounts["week:2027-01-11"], 5)                                                 # no lift charge, perfect week kept
        self.assertEqual(amounts["day:2027-01-19"], -5)                                                 # normal rules are back

    def test_no_exercise_nudges(self):
        sc = scenarios.game()
        words = ("Lift A", "Lift B", "Lift C", "walk", "🚲", "pedal", "10k steps", "Couldn't read your Fitbit")
        for day, hhmm in ((4, "12:10"), (4, "17:30"), (5, "17:30"), (6, "17:30"), (7, "17:30"), (8, "17:30"), (9, "09:10"), (9, "17:30"), (10, "17:30"), (10, "21:10"), (12, "17:30"), (17, "17:30")):
            with self.subTest(day=day, at=hhmm):
                env = {**sc["env"], "GAME_TEST_NOW": f"2027-01-{day:02d}T{hhmm}:00", "GAME_TEST_FIT": "{}", "GAME_TEST_STATS": json.dumps({"2027-01-04": self.FOOD})}
                r = run_bot(sc["script"], sc["routes"], env, sc["files"])
                self.assertEqual(r.raised, "")
                said = [c.json["content"] for c in r.posts if str(c.json.get("content", "")).startswith("📟")]
                board = json.dumps([c.json for c in r.posts if "Mission board" in json.dumps(c.json)], ensure_ascii=False)
                self.assertIn("Exercise break", board)
                self.assertIn("log food", board)
                self.assertNotIn("❌ steps", json.dumps([c.json for c in r.posts if "Mon Jan 4" in json.dumps(c.json)], ensure_ascii=False))
                for w in words:
                    self.assertNotIn(w, " ".join(said) + board)
                self.assertEqual(len(said), 0 if hhmm == "17:30" and day != 6 else 1, said)
                state = r.state("game_state.json")
                self.assertEqual(state["board"]["pedalMin"], 0)
                self.assertIn(["2026-12-28", "2027-01-17"], state["board"]["breaks"])
                self.assertEqual(state["todayLine"]["workout"], "Exercise break, back on Mon Jan 18")


class Dec27Rules(unittest.TestCase):
    """Tim's Dec 27 picks: kept Fitbit numbers, a free first day back, the comeback bonus and the 9 PM "still open" line."""
    GOOD = {"cal": 1800, "budget": 1848, "protein": 150, "fat": 40, "steps": 11000}
    BAD = {"cal": 2600, "budget": 1848, "protein": 60, "fat": 90, "steps": 2000}

    def test_first_day_back_can_only_earn(self):
        from datetime import date
        gb = import_bot("game_bot")
        self.assertTrue(gb.free_day(date(2027, 1, 4)))
        d = date.fromisoformat(gb.MONEY_START)
        while d < date(2027, 1, 4):   # no day settled before the rule is touched by it
            self.assertFalse(gb.free_day(d), d)
            d += gb.timedelta(days=1)
        self.assertFalse(gb.free_day("2027-01-05"))
        self.assertEqual([a for _, _, a in gb.day_missions(date(2027, 1, 4), None)], [0, 0, 0, 0])
        self.assertEqual(sum(a for _, _, a in gb.day_missions(date(2027, 1, 4), self.GOOD)), 5)
        self.assertEqual(sum(a for _, _, a in gb.day_missions(date(2027, 1, 4), self.BAD)), 1)   # the log pays, the misses are $0
        self.assertEqual(sum(a for _, _, a in gb.day_missions(date(2027, 1, 5), self.BAD)), 1 - 3)

    def test_first_day_back_quest_has_no_penalty(self):
        from datetime import datetime
        gb = import_bot("game_bot")
        at = lambda s: datetime.fromisoformat(s).replace(tzinfo=gb.ET)
        q = {"title": "T", "note": "", "reward": 5, "penalty": 2, "xp": 20, "reveal": "08:00"}
        quests = {"first": {**q, "date": "2027-01-04", "due": "2027-01-04T20:00"}, "next": {**q, "date": "2027-01-05", "due": "2027-01-05T20:00"}}
        state = {"xp": 0, "ledger": {}}
        posts, _ = gb.system_quests(state, quests, set(), at("2027-01-04T09:00"))
        self.assertIn("No penalty today", posts[0]["description"])
        self.assertNotIn("Penalty for failure", posts[0]["description"])
        posts, _ = gb.system_quests(state, quests, set(), at("2027-01-05T09:00"))
        self.assertIn("Penalty for failure: −$2", posts[0]["description"])
        gb.system_quests(state, quests, set(), at("2027-01-06T09:00"))
        self.assertEqual({k: r["amount"] for k, r in state["system"]["quests"].items()}, {"first": 0, "next": -2})
        self.assertEqual({k: e["amount"] for k, e in state["ledger"].items()}, {"sq:next": -2})

    def comeback(self, stats, today, start="2027-01-11"):
        from datetime import date
        gb = import_bot("game_bot")
        gb.EXERCISE_BREAKS[:] = [("2026-12-28", "2027-01-10")]   # these tests use a break that ends Jan 10
        gb.MONEY_START = start
        state = {"xp": 0, "days": {}, "ledger": {"week:pre": {"amount": 500, "date": "2027-01-10"}}, "busts": []}
        msgs = gb.settle(state, stats, date.fromisoformat(today), {})
        return {k[4:]: e["amount"] for k, e in state["ledger"].items() if k.startswith("day:")}, msgs

    def test_comeback_bonus(self):
        G, B = self.GOOD, self.BAD
        stats = {"2027-01-11": B, "2027-01-12": B, "2027-01-13": G,      # Wed: first good day after two rough ones
                 "2027-01-14": B, "2027-01-15": B, "2027-01-16": G,      # again the same week: once a week only
                 "2027-01-17": B, "2027-01-18": B, "2027-01-19": G,      # Tue of the next week: pays again
                 "2027-01-20": B, "2027-01-21": G}                       # one rough day isn't a run
        led, msgs = self.comeback(stats, "2027-01-23")
        self.assertEqual(led["2027-01-11"], 1 - 4)
        self.assertEqual(led["2027-01-13"], 5 - 1 + 2)                   # (Wednesday's cook extra missed)
        self.assertEqual(led["2027-01-16"], 5)                           # no second comeback in one week
        self.assertEqual(led["2027-01-19"], 5 + 2)
        self.assertEqual(led["2027-01-21"], 5)
        items = next(p[1] for kind, p in msgs if kind == "day" and p[0].isoformat() == "2027-01-13")
        self.assertIn(("comeback bonus (first good day after 2 rough ones)", True, 2), items)
        again, msgs = self.comeback(stats, "2027-01-23")                 # settling again gives the same answer
        self.assertEqual(again, led)

    def test_comeback_never_changes_days_before_it_started(self):
        G, B = self.GOOD, self.BAD
        led, _ = self.comeback({"2026-12-14": B, "2026-12-15": B, "2026-12-16": G, "2026-12-22": B, "2026-12-23": B, "2027-01-04": G},
                               "2027-01-05", start="2026-12-14")
        self.assertEqual(led["2026-12-16"], 5 - 1)                       # (Wednesday's cook extra missed) no bonus before Jan 4
        self.assertEqual(led["2027-01-04"], 5 + 2)                       # paused days are skipped: Dec 22-23 were the run

    def test_fitbit_numbers_are_kept(self):
        from datetime import date
        gb = import_bot("game_bot")
        state = {}
        read1 = {"2026-10-01": {"steps": 9000, "exercises": [["WEIGHTS", 40]]},
                 "2027-01-12": {"steps": 12000, "weight": 208.2, "exercises": [["WEIGHTS", 40]], "sleep": {"min": 430}},
                 "2027-01-13": {"steps": 4000, "exercises": [["WALK", 45]]}}
        fit = gb.merge_fit(state, read1, date(2026, 10, 16))
        self.assertEqual(fit["2027-01-12"]["sleep"], {"min": 430})
        self.assertNotIn("sleep", state["fitLog"]["2027-01-12"])          # only what scoring needs is kept
        self.assertEqual(gb.merge_fit(state, None)["2027-01-12"], {"steps": 12000, "weight": 208.2, "exercises": [["WEIGHTS", 40]]})
        self.assertTrue(gb.fit_lift(gb.merge_fit(state, None)["2027-01-12"]))
        read2 = {"2027-01-12": {"steps": 12000, "weight": 208.2}, "2027-01-13": {"steps": 10400, "exercises": [["WALK", 45]]}}
        fit = gb.merge_fit(state, read2, date(2026, 10, 16))
        self.assertNotIn("exercises", fit["2027-01-12"])                  # a workout deleted in Fitbit goes away
        self.assertEqual(fit["2027-01-13"]["steps"], 10400)
        self.assertEqual(fit["2026-10-01"], {"steps": 9000, "exercises": [["WEIGHTS", 40]]})   # too old for a read: kept as it was

    def test_failed_fitbit_read_changes_nothing(self):
        sc = scenarios.game()
        stats = {"2027-01-12": {"cal": 1800, "budget": 1848, "protein": 150, "fat": 40}}
        env = {**sc["env"], "GAME_TEST_NOW": "2027-01-13T09:00:00", "GAME_TEST_STATS": json.dumps(stats),
               "GAME_TEST_FIT": json.dumps({"2027-01-12": {"steps": 12000, "exercises": [["WEIGHTS", 40]]}})}
        r = run_bot(sc["script"], sc["routes"], env, sc["files"])
        self.assertEqual(r.raised, "")
        good = r.state("game_state.json")
        self.assertEqual(good["ledger"]["day:2027-01-12"]["amount"], 5 + 3 + 2)   # (+2: a comeback after the unlogged days before it)
        xp = good["days"]["2027-01-12"]["xp"]
        for now, scored in (("2027-01-13T09:20:00", False), ("2027-01-14T09:00:00", False), ("2027-01-15T09:30:00", True)):
            with self.subTest(now=now):
                env2 = {**env, "GAME_TEST_NOW": now, "GAME_TEST_FIT_FAIL": "1"}
                r = run_bot(sc["script"], sc["routes"], env2, {"game_state.json": json.dumps(good)})
                self.assertEqual(r.raised, "")
                state = r.state("game_state.json")
                self.assertEqual(state["ledger"]["day:2027-01-12"]["amount"], 5 + 3 + 2)   # steps and the Fitbit lift still count
                self.assertEqual(state["days"]["2027-01-12"]["xp"], xp)
                self.assertNotIn("corrected", json.dumps([c.json for c in r.posts], ensure_ascii=False))
                self.assertFalse(state["fitbit"]["ok"])
                self.assertEqual("day:2027-01-13" in state["ledger"], scored)    # nothing new is scored for the first 48 hours
                good = state
        env3 = {**env, "GAME_TEST_NOW": "2027-01-15T10:00:00"}                 # a good read again clears the failure
        self.assertNotIn("failSince", run_bot(sc["script"], sc["routes"], env3, {"game_state.json": json.dumps(good)}).state("game_state.json")["fitbit"])

    def test_nine_pm_line(self):
        from datetime import date
        gb = import_bot("game_bot")
        gb.EXERCISE_BREAKS[:] = []
        state = {"busts": []}
        tue, wed, sun = date(2027, 1, 12), date(2027, 1, 13), date(2027, 1, 17)
        line = lambda day, s, f, **kw: gb.tonight_line(day, s, f, state, kw.pop("stats", {}), kw.pop("fit", {}), **kw).split("\n")[0]
        self.assertEqual(line(tue, None, {"steps": 6400}),
                         "📝 Still open tonight: food log (no log also misses calories, protein and fat) · steps 6,400/10,000. "
                         "Worth **+$5** done, **−$5** if missed. Log the rest of today in Lose It before bed.")
        self.assertEqual(line(tue, {"cal": 1500, "budget": 1848, "protein": 92, "fat": 30}, {"steps": 10400}),
                         "📝 Still open tonight: protein 92/140 g. Worth **+$1** done, **−$1** if missed. Log the rest of today in Lose It before bed.")
        self.assertEqual(line(tue, self.GOOD, {"steps": 11000}), "✅ Nothing left to finish today. Log anything else you eat in Lose It before bed.")
        self.assertIn("cook extra for Daisy's Thursday lunch", line(wed, self.GOOD, {"steps": 11000}))
        self.assertNotIn("cook extra", line(wed, self.GOOD, {"steps": 11000, "flags": {"cook_extra": True}}))
        self.assertIn("steps (couldn't read your Fitbit)", line(tue, self.GOOD, {"steps": 11000}, steps_known=False))
        s = line(sun, self.GOOD, {"steps": 11000}, stats={"2027-01-11": {"workout": "A"}})
        self.assertIn("meal prep · lift (1/3 this week, last day). Worth **+$6** done, **−$6** if missed", s)
        state["busts"] = [{"from": "2027-01-11", "owed": 10}]
        self.assertIn("**−$2** if missed", line(tue, {**self.GOOD, "protein": 92}, {"steps": 10400}))          # busted: misses are doubled
        self.assertIn("claude.ai/artifact/", gb.tonight_line(tue, None, {}, state, {}, {}))

    def test_nine_pm_line_first_day_back_and_break(self):
        from datetime import date
        gb = import_bot("game_bot")
        s = gb.tonight_line(date(2027, 1, 4), None, {"steps": 300}, {"busts": []}, {}, {})
        self.assertIn("Worth **+$4** done, and misses are free today (first day back).", s)
        self.assertNotIn("steps", s)                                       # exercise break: nothing about exercise
        sun = gb.tonight_line(date(2027, 1, 10), self.GOOD, {"steps": 300}, {"busts": []}, {}, {})
        self.assertIn("Still open tonight: meal prep. Worth **+$3** done, **−$3** if missed", sun)
        sc = scenarios.game()
        env = {**sc["env"], "GAME_TEST_NOW": "2027-01-19T21:10:00", "GAME_TEST_FIT": json.dumps({"2027-01-19": {"steps": 6400}}),
               "GAME_TEST_STATS": json.dumps({"2027-01-19": {"cal": 1500, "budget": 1848, "protein": 92, "fat": 30}})}
        r = run_bot(sc["script"], sc["routes"], env, sc["files"])
        said = [c.json["content"] for c in r.posts if str(c.json.get("content", "")).startswith("📟")]
        self.assertEqual(len(said), 1)
        self.assertIn("📟 📝 Still open tonight: protein 92/140 g · steps 6,400/10,000. Worth **+$2** done, **−$4** if missed.", said[0])   # (busted in this made-up run: doubled)
        self.assertTrue(r.state("game_state.json")["board"]["freeDay"] is False)


class AchievementCounters(unittest.TestCase):
    """Batch 3 (Dec 27): the counters, the new day facts and the "from" start date."""
    def setUp(self):
        import json as j
        self.gb = import_bot("game_bot")
        self.cat = j.loads((self.gb.HERE / "achievements.json").read_text())["ach"]
        self.today = self.gb.date(2027, 2, 20)

    def state(self, **kw):
        return {"xp": 0, "ledger": {}, "days": {}, **kw}

    def test_catalog_is_sound(self):
        ids = [a["id"] for a in self.cat]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), len({a["name"].lower() for a in self.cat}))
        known = set(self.gb.ach_counters(self.state())) | {"xp", "balance", "level_idx", "bosses_won", "quests_won",
                "quests_failed", "builds", "videos", "trophies", "ach_count", "lib_ff7_remake", "lib_ff7_rebirth"}
        facts = set(self.gb.ach_facts(self.state(), {}, {}, self.today)[0][1])
        for a in self.cat:
            r = a.get("rule") or {}
            self.assertTrue(r or a.get("manual"), a["id"])
            if r.get("k") == "state":
                self.assertIn(r["s"], known, a["id"])
            for f in [c[0] for c in r.get("w", [])] + ([r["f"]] if "f" in r else []):
                self.assertIn(f, facts, a["id"])

    def test_counters(self):
        st = self.state(
            hobby={"videos": {"a": 20, "b": 20, "c": 40}, "builds": {"k|section|arm": 5, "k|topcoat": 15, "k|built": 40},
                   # 11 PM and 1 AM New York time are two different days
                   "trophies": {"G|gold|2026-12-21T04:00:00Z": 1, "G|bronze|2026-12-21T04:30:00Z": 1, "G|bronze|2026-12-21T06:00:00Z": 1}},
            system={"quests": {str(i): {"date": f"2027-01-{i + 10}", "result": r} for i, r in enumerate(["won", "won", "failed", "won"])}},
            ledger={"week:2026-11-30": {"amount": 4, "date": "2026-12-06"}, "day:2026-12-01": {"amount": 3, "date": "2026-12-01"},
                    "week:2026-12-07": {"amount": 1, "date": "2026-12-13"}, "week:2026-12-28": {"amount": 0, "date": "2027-01-03"},
                    "week:2027-01-04": {"amount": 2, "date": "2027-01-10"}, "week:2027-01-11": {"amount": -2, "date": "2027-01-17"}})
        c = self.gb.ach_counters(st)
        self.assertEqual((c["packs"], c["lores"], c["decal_sections"], c["topcoats"]), (2, 1, 1, 1))
        self.assertEqual((c["trophy_gold"], c["trophy_best_day"], c["quest_streak"]), (1, 2, 2))
        self.assertEqual((c["best_week"], c["green_week_streak"]), (7, 3))   # the fully paused week is skipped

    def test_exercise_achievements_start_jan_11(self):
        days = [self.gb.date(2026, 12, 1) + timedelta(days=i) for i in range(81)]
        fit = {d.isoformat(): {"steps": 9000, "exercises": []} for d in days}
        stats = {"2026-12-02": {"workout": "A"}}
        got = self.gb.ach_rules(self.state(), stats, fit, self.today, 0)
        self.assertNotIn("back_lift", got)
        self.assertEqual(got["floor_7500_10"], "2027-01-20")
        self.assertEqual(got["floor_5k_30"], "2027-02-09")
        stats["2027-01-12"] = {"workout": "B"}
        self.assertEqual(self.gb.ach_rules(self.state(), stats, fit, self.today, 0)["back_lift"], "2027-01-12")
        for a in self.cat[464:]:
            r = a.get("rule") or {}
            if {c[0] for c in r.get("w", [])} & {*self.gb.EXERCISE_FACTS, "activity"} or r.get("f") in self.gb.EXERCISE_FACTS:
                self.assertEqual(r.get("from"), "2027-01-11", a["id"])

    def test_cook_extra_and_prep_count(self):
        stats = {}
        for i in range(12):
            stats[(self.gb.date(2026, 11, 25) + timedelta(days=7 * i)).isoformat()] = {"cook_extra": True}
            stats[(self.gb.date(2026, 11, 29) + timedelta(days=7 * i)).isoformat()] = {"meal_prep": True}
        got = self.gb.ach_rules(self.state(), stats, {}, self.today, 0)
        self.assertEqual((got["cook_extra_12"], got["prep_12"]), ("2027-02-10", "2027-02-14"))

    def test_a_bad_counter_never_stops_the_older_rules(self):
        self.gb.ach_counters = lambda st: 1 / 0
        self.assertIn("xp_1000", self.gb.ach_rules(self.state(xp=1200), {}, {}, self.today, 0))


class TodayWorkout(unittest.TestCase):
    """#today's workout line now that lifts count on any day (no more "Rest day" on Tue/Thu/Sat/Sun)."""
    STATS = {"2026-11-30": {"cal": 1800, "workout": "A"}, "2026-12-01": {"cal": 1800}, "2026-12-02": {"cal": 1800}}

    def today_line(self, now, stats, fit):
        sc = scenarios.game()
        env = {**sc["env"], "GAME_TEST_NOW": now, "GAME_TEST_STATS": json.dumps(stats), "GAME_TEST_FIT": json.dumps(fit)}
        r = run_bot(sc["script"], sc["routes"], env, sc["files"])
        self.assertEqual(r.raised, "")
        return r.state("game_state.json")["todayLine"]["workout"]

    def test_off_day_shows_next_in_rotation(self):
        # Mon: A logged. Tue: a Fitbit weights session with no workout logged gets the next letter (B),
        # so Thursday's line points at C, not "Rest day" (and not B, which the old "lift" label gave).
        line = self.today_line("2026-12-03T09:00:00", self.STATS,
                               {"2026-12-01": {"exercises": [["WEIGHTS", 40]]}})
        self.assertTrue(line.startswith("Next up, any day: Full body C: "), line)
        self.assertIn("(2/3 this week)", line)

    def test_lifted_today_and_all_done(self):
        stats = {**self.STATS, "2026-12-03": {"cal": 1800, "workout": "B"}}
        self.assertEqual(self.today_line("2026-12-03T20:00:00", stats, {}), "Lifted today (2/3 this week)")
        stats["2026-12-04"] = {"cal": 1800, "workout": "C"}
        self.assertIn("All 3 lifts done", self.today_line("2026-12-05T09:00:00", stats, {}))

    def test_planned_day_keeps_its_letter(self):
        line = self.today_line("2026-12-02T09:00:00", self.STATS, {})
        self.assertTrue(line.startswith("Full body B: "), line)
        self.assertIn("(1/3 this week)", line)


class DryRuns(unittest.TestCase):
    def test_no_bot_posts_in_dry_run(self):
        for name in scenarios.SCENARIOS:
            with self.subTest(bot=name):
                r = run(name, dry=True)
                self.assertEqual(r.posts, [], name)
                self.assertEqual(r.raised, "", name)

    def test_no_heartbeats_in_dry_run(self):
        for name in scenarios.SCENARIOS:
            with self.subTest(bot=name):
                self.assertNotIn("bot_health.json", run(name, dry=True).files)


class QuestRoll(unittest.TestCase):
    """The bot plans surprise quest days and picks the quests itself (Dec 23; it was a Claude task)."""
    POOL = [{"title": f"Q{i}", "note": "n", "reward": 5 + i % 6, "xp": 30, "days": i % 3} for i in range(40)]

    def roll(self, state, when, quests=None, seed=1):
        import os
        import random
        from datetime import datetime
        from unittest import mock
        gb = import_bot("game_bot")
        with mock.patch.dict(os.environ, {"GAME_TEST_POOL": json.dumps(self.POOL)}):
            return gb, gb.roll_quests(state, quests or {}, datetime.fromisoformat(when).replace(tzinfo=gb.ET), random.Random(seed))

    def test_nothing_before_the_start_or_in_a_pause(self):
        state = {}
        for when in ("2026-12-23T06:30", "2026-12-30T06:30", "2027-01-03T06:30"):
            self.assertEqual(self.roll(state, when)[1], {})
        self.assertNotIn("plan", state["system"])

    def test_a_year_of_rolls(self):
        from datetime import date, timedelta
        state, d, plans = {}, date(2027, 1, 4), {}
        for i in range(364):
            day = d + timedelta(days=i)
            for hhmm in ("00:10", "09:00", "21:00"):   # later runs never change the plan or roll again
                gb, rolled = self.roll(state, f"{day}T{hhmm}", seed=i)
                plan = state["system"]["plan"]
                self.assertEqual(plans.setdefault(plan["week"], list(plan["days"])), plan["days"])
        self.assertEqual({q["date"] for q in rolled.values()}, {x for days in plans.values() for x in days})
        self.assertTrue(40 < len(rolled) < 130, len(rolled))
        last = {}
        for k, q in rolled.items():
            self.assertEqual(k, "sq-" + q["date"])
            self.assertTrue("08:00" <= q["reveal"] <= "20:00")
            self.assertTrue(5 <= q["reward"] <= 10 and q["due"].endswith("T23:30") and q["due"][:10] >= q["date"])
            if q["title"] in last:
                self.assertGreater((date.fromisoformat(q["date"]) - last[q["title"]]).days, gb.ROLL_NO_REPEAT)
            last[q["title"]] = date.fromisoformat(q["date"])

    def test_late_or_already_covered_days_are_skipped(self):
        plan = {"week": "2027-01-04", "days": ["2027-01-05"]}
        self.assertEqual(self.roll({"system": {"plan": dict(plan)}}, "2027-01-05T20:30")[1], {})
        mine = {"x": {"date": "2027-01-05", "title": "From the mailbox"}}
        self.assertEqual(self.roll({"system": {"plan": dict(plan)}}, "2027-01-05T07:00", mine)[1], {})
        q = self.roll({"system": {"plan": dict(plan)}}, "2027-01-05T15:00")[1]["sq-2027-01-05"]
        self.assertGreaterEqual(q["reveal"], "15:15")

    def test_a_rolled_quest_pays_and_reaches_the_board(self):
        from datetime import date, datetime
        state = {"system": {"plan": {"week": "2027-01-04", "days": ["2027-01-05"]}}}
        gb, rolled = self.roll(state, "2027-01-05T07:00")
        at = datetime.fromisoformat("2027-01-05T21:00").replace(tzinfo=gb.ET)
        state["xp"] = 0
        posts, notes = gb.system_quests(state, rolled, set(), at)
        self.assertEqual(len(posts), 1)
        gb.system_quests(state, rolled, {"sq-2027-01-05"}, at)
        self.assertEqual(state["ledger"]["sq:sq-2027-01-05"]["amount"], rolled["sq-2027-01-05"]["reward"])
        out = gb.system_board(state, date(2027, 1, 5), rolled)["rolled"]
        self.assertEqual((out[0]["id"], out[0]["surprise"]), ("sq-2027-01-05", True))


class FoodLine(unittest.TestCase):
    def test_yesterdays_food_in_today(self):
        gb = import_bot("game_bot")
        self.assertIsNone(gb.food_line(None))
        self.assertIsNone(gb.food_line({"steps": 9000}))
        line = gb.food_line({"cal": 1800, "budget": 1900, "protein": 100, "fat": 60, "fiber": 12})
        self.assertEqual(line, "✅ 1,800 of 1,900 cal · ❌ protein 100 g (140+) · ❌ fat 60 g (under 51) · ❌ fiber 12 g (30+)")
        self.assertEqual(gb.food_line({"cal": 1500}), "1,500 cal")


if __name__ == "__main__":
    unittest.main()
