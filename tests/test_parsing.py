"""Parsing that has broken before: MTGCompare regexes, Scryfall bulk formats, placeholder
images, alt-art detection; plus the other scrapers' parsers."""
import gzip
import io
import unittest

from harness import fixture, import_bot


class MTGCompareParsing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = import_bot("mtgcompare_bot")

    def test_hot100_layout(self):
        items = self.bot.parse(fixture("mtgcompare_hot100.html").decode())
        self.assertEqual(set(items), {"/us/p/test-play-booster-box", "/us/p/test-collector-box"})
        box = items["/us/p/test-play-booster-box"]
        self.assertEqual((box["pct"], box["old"], box["new"], box["stores"], box["total"]), (29.4, 84.99, 60.0, 3, 9))
        self.assertEqual(box["title"], "Test Set Play Booster Box")

    def test_prices_with_thousands_and_absolute_links(self):
        items = self.bot.parse(fixture("mtgcompare_hot100.html").decode())
        cb = items["/us/p/test-collector-box"]
        self.assertEqual((cb["old"], cb["new"]), (1249.99, 999.99))
        self.assertEqual(cb["title"], "Test Set Collector Booster Box & Extras")  # &amp; unescaped

    def test_filters_small_packs_single_store_small_drops_and_rises(self):
        items = self.bot.parse(fixture("mtgcompare_hot100.html").decode())
        for slug in ("test-play-booster", "test-bundle", "test-prerelease", "test-commander-deck"):
            self.assertNotIn(f"/us/p/{slug}", items)

    def test_price_moves_layout(self):
        items = self.bot.parse(fixture("mtgcompare_price_moves.html").decode())
        sl = items["/us/p/test-secret-lair-drop"]
        self.assertEqual((sl["pct"], sl["old"], sl["new"], sl["stores"]), (16.0, 125.49, 105.0, 2))
        self.assertEqual(sl["title"], "Test Secret Lair Drop")  # no image: title from the slug
        self.assertEqual(items["/us/p/test-play-booster-box"]["new"], 69.5)  # "1 day ago" also matches

    def test_layout_change_finds_nothing_instead_of_crashing(self):
        self.assertEqual(self.bot.parse("<a href='/us/p/x'>▲ new layout</a>"), {})


class ScryfallBulkFormat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = import_bot("price_bot")

    def _serve(self, files):
        self.bot.get = lambda url: io.BytesIO(files[url])

    def test_jsonl_gz_format(self):
        meta = {"jsonl_download_uri": "u", "compressed_size": 10}
        self._serve({"u": gzip.compress(fixture("scryfall_bulk.jsonl"))})
        cards = list(self.bot.iter_cards(meta))
        self.assertEqual([c["id"] for c in cards], ["p1", "p2", "p3", "p4", "p5", "p6"])  # blank line skipped

    def test_legacy_json_array_format(self):
        self._serve({"d": fixture("scryfall_bulk_legacy.json")})
        cards = list(self.bot.iter_cards({"download_uri": "d", "size": 10}))
        self.assertEqual([c["id"] for c in cards], ["p1", "p2"])

    def test_snapshot_keeps_english_paper_prices_only(self):
        self._serve({"meta": fixture("scryfall_bulk_meta.json"),
                     "https://data.scryfall.test/default-cards.jsonl.gz": gzip.compress(fixture("scryfall_bulk.jsonl"))})
        real_get = self.bot.get
        self.bot.get = lambda url: real_get("meta" if "bulk-data" in url else url)
        snap = self.bot.snapshot()
        self.assertEqual(sorted(snap), ["p1:f", "p1:n", "p2:n", "p6:f", "p6:n"])  # no digital, no ja, no $0.10
        self.assertEqual(snap["p1:n"][:3], [12.0, "Spiky Card", "TST"])


class ScryfallCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = import_bot("spoiler_bot")

    def test_placeholder_images_wait(self):
        has = self.bot.has_real_image
        self.assertFalse(has({"image_status": "placeholder", "image_uris": {"normal": "x"}}))
        self.assertFalse(has({"image_status": "missing"}))
        self.assertFalse(has({"image_status": "highres_scan", "image_uris": {}}))
        self.assertTrue(has({"image_status": "lowres", "image_uris": {"normal": "x"}}))
        self.assertTrue(has({"image_status": "highres_scan", "card_faces": [{"image_uris": {"normal": "x"}}, {}]}))

    def test_alt_art_detection(self):
        alt = self.bot.is_alt_art
        for card in ({"frame_effects": ["showcase"]}, {"frame_effects": ["extendedart"]}, {"border_color": "borderless"},
                     {"full_art": True}, {"variation": True}, {"promo_types": ["boosterfun"]}):
            self.assertTrue(alt(card), card)
        self.assertFalse(alt({"frame_effects": ["legendary"], "border_color": "black"}))

    def test_double_faced_embed(self):
        import json
        card = json.loads(fixture("scryfall_cards_tst.json"))["data"][-1]
        embed = self.bot.to_embed(card, "Test Set")
        self.assertEqual(embed["title"], "Day // Night")
        self.assertIn("__Night__", embed["description"])
        self.assertEqual(embed["image"]["url"], "https://img.test/c4.jpg")


class OtherParsers(unittest.TestCase):
    def test_rss_and_atom(self):
        rss = import_bot("rss_bot")
        items = rss.parse_feed(fixture("rss_gaming.xml"))
        self.assertEqual([i["id"] for i in items], ["gaming-1001", "gaming-1000", "gaming-0001"])
        self.assertEqual(items[0]["image"], "https://img.test/gaming/rpg.jpg")          # media:content
        self.assertEqual(items[1]["image"], "https://img.test/gaming/racer.png")        # <img> in content:encoded
        self.assertEqual(items[0]["summary"], "A new test RPG is coming.")
        atom = rss.parse_feed(fixture("atom_gunpla.xml"))
        self.assertEqual(atom[0]["link"], "https://kits.test/77")                       # rel=alternate, not replies
        self.assertEqual(atom[0]["image"], "https://img.test/kits/77.jpg")

    def test_arena_currency_from_site_and_fallback(self):
        arena = import_bot("arena_deals_bot")
        arena.download = lambda url: (fixture("mtgadailydeals_day.html"), "text/html")
        self.assertEqual(arena.currency_deals("", "2026-12-01"),
                         ["550 Gold (10 gems, was 100)", "1200 Gold (20 gems, was 200)"])

        def offline(url):
            raise OSError("offline")
        arena.download = offline
        self.assertEqual(arena.currency_deals("550 Gold for 10 gems, 1,200 Gold +2 more", "2026-12-01"),
                         ["550 Gold", "10 Gems", "1,200 Gold"])

    def test_drive_queue_listing(self):
        deals = import_bot("deals_bot")
        deals.get = lambda url: fixture("drive_folder.html").decode()
        self.assertEqual(deals.queue_files(), [("deals-2026-11-29.json", "FILEA1"),
                                               ("deals-2026-11-30-evening.json", "FILEB2")])

    def test_pogo_hyphenated_species(self):
        pogo = import_bot("pogo_bot")
        self.assertEqual(pogo.species("jangmo-o"), "jangmo-o")
        self.assertEqual(pogo.species("ho-oh-shadow"), "ho-oh")
        self.assertEqual(pogo.species(pogo.slugify("Shadow Ho-Oh")), "ho-oh")
        self.assertEqual(pogo.species("pikachu-libre"), "pikachu")
        self.assertEqual(pogo.pretty("nidoran-f"), "Nidoran♀")


if __name__ == "__main__":
    unittest.main()
