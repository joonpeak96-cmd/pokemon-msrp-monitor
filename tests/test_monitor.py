"""Unit tests for pokemon-msrp-monitor covering formats, tiered caps, RSS, Best Buy API, and IMAP."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from pokemon_msrp_monitor.bestbuy_api import evaluate_bestbuy_product, poll_bestbuy_api
from pokemon_msrp_monitor.config import AUTHORIZED_RETAILERS, Settings, match_authorized_retailer
from pokemon_msrp_monitor.db import MonitorStore
from pokemon_msrp_monitor.discord_intake import apply_discord_messages as apply_pokemon_discord_messages
from pokemon_msrp_monitor.discord_intake import build_rules_embed_payload as build_pokemon_rules_payload
from pokemon_msrp_monitor.evaluator import (
    SightingInput,
    compute_fingerprint,
    detect_product_type,
    evaluate_sighting,
)
from pokemon_msrp_monitor.formats import compute_tiered_ceiling, detect_sealed_english_format, is_out_of_stock
from pokemon_msrp_monitor.imap_relay import parse_restock_email
from pokemon_msrp_monitor.link_audit import audit_retailer_templates, audit_rss_feeds
from pokemon_msrp_monitor.notifier import build_sighting_alert_messages
from pokemon_msrp_monitor.rss_monitor import (
    RssDealItem,
    evaluate_rss_deal,
    parse_rss_xml,
    poll_slickdeals_rss,
)
from pokemon_msrp_monitor.shopify_atom import evaluate_specialist_item, parse_shopify_atom_xml

REPO_ROOT = Path(__file__).resolve().parents[1]
PRICES_PATH = REPO_ROOT / "config" / "market_prices.json"


class FormatsAndOosTests(unittest.TestCase):
    def test_sealed_english_formats_and_dynamic_fallback_msrp(self) -> None:
        fmt_etb, _ = detect_sealed_english_format("Pokemon TCG: Brand New Unannounced Set Elite Trainer Box")
        self.assertIsNotNone(fmt_etb)
        assert fmt_etb is not None
        self.assertEqual(fmt_etb.product_type, "etb")
        self.assertEqual(fmt_etb.pricing_tier, "large")
        self.assertAlmostEqual(fmt_etb.fallback_msrp_usd, 49.99, places=2)

        fmt_bundle, _ = detect_sealed_english_format("Pokemon TCG: Future Set Booster Bundle (6 Packs)")
        self.assertIsNotNone(fmt_bundle)
        assert fmt_bundle is not None
        self.assertEqual(fmt_bundle.product_type, "booster_bundle")
        self.assertEqual(fmt_bundle.pricing_tier, "small")
        self.assertAlmostEqual(fmt_bundle.fallback_msrp_usd, 26.94, places=2)

        self.assertEqual(detect_product_type("Pokemon TCG: Prismatic Evolutions Pokemon Center ETB")[0], "pc_etb")
        self.assertEqual(detect_product_type("Pokemon TCG: 151 Ultra-Premium Collection")[0], "upc")
        self.assertEqual(detect_product_type("Pokemon TCG: Surging Sparks Booster Display Box (36 Packs)")[0], "booster_box")
        self.assertEqual(detect_product_type("Pokemon TCG: Prismatic Evolutions Mini Tin")[0], "mini_tin")
        self.assertEqual(detect_product_type("Pokemon TCG: Surging Sparks 3-Pack Blister")[0], "blister")

    def test_rejects_japanese_non_english_singles_slabs_binders_sleeves(self) -> None:
        rejected_titles = [
            "Japanese Pokemon 151 Booster Box",
            "Pokemon TCG JP Terastal Festival ex Booster Box",
            "Korean Prismatic Evolutions ETB",
            "Simplified Chinese 151 Booster Box",
            "Pokemon 151 Opened Empty Box",
            "Charizard ex PSA 10 Graded Slab",
            "Pokemon Scarlet & Violet 9-Pocket Card Binder",
            "Pokemon Prismatic Evolutions Binder Collection",
            "Pokemon TCG Card Sleeves (65 Count)",
            "Pokemon Twilight Masquerade 18-Pack Half Booster Box",
            "Pokemon 151 Loose Pack Single",
            "Pokemon Destined Rivals Code Card",
        ]
        for title in rejected_titles:
            fmt, _ = detect_sealed_english_format(title)
            self.assertIsNone(fmt, f"Should have rejected: {title}")

    def test_word_boundary_oos_never_matches_booster(self) -> None:
        # "booster" contains substring "oos" -> MUST NOT be treated as out-of-stock!
        self.assertFalse(is_out_of_stock("Pokemon TCG: Surging Sparks Booster Box 36 Packs $159.99"))
        self.assertFalse(is_out_of_stock("Pokemon 151 Booster Bundle in stock at Target"))
        # Standalone OOS / Sold Out / Out of Stock MUST match
        self.assertTrue(is_out_of_stock("Pokemon 151 ETB [OOS]"))
        self.assertTrue(is_out_of_stock("Target Pokemon Booster Bundle - OOS online"))
        self.assertTrue(is_out_of_stock("Item is Out of Stock at Best Buy"))
        self.assertTrue(is_out_of_stock("Deal Expired / Sold Out"))


class AuthorizedRetailerTests(unittest.TestCase):
    def test_accepts_direct_authorized_retailers(self) -> None:
        spec, _ = match_authorized_retailer(
            retailer_id="pokemon_center",
            url="https://www.pokemoncenter.com/product/123",
        )
        self.assertIsNotNone(spec)
        spec_amz, _ = match_authorized_retailer(
            retailer_id="amazon",
            url="https://www.amazon.com/dp/B0EXAMPLE",
            seller_name="Amazon.com",
        )
        self.assertIsNotNone(spec_amz)

    def test_rejects_third_party_resellers_and_marketplaces(self) -> None:
        spec, reason = match_authorized_retailer(
            retailer_id="amazon",
            url="https://www.amazon.com/dp/B0EXAMPLE",
            seller_name="FlipMaster Cards LLC",
        )
        self.assertIsNone(spec)
        self.assertIn("third-party", reason.lower())

        for url in (
            "https://www.ebay.com/itm/12345",
            "https://www.tcgplayer.com/product/12345",
            "https://stockx.com/pokemon-151-upc",
        ):
            spec_m, _ = match_authorized_retailer(url=url)
            self.assertIsNone(spec_m, f"Should reject {url}")


class TieredPricingRssBestBuyImapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.store = MonitorStore(self.db_path)
        self.store.sync_prices_from_file(PRICES_PATH)
        self.catalog = self.store.list_catalog()

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_large_and_small_tiered_caps(self) -> None:
        # Large: UPC cap = min(Market, MSRP + $15.00) -> 30th Celebration Night UPC ($179.99 + $15 = $194.99)
        self.assertAlmostEqual(compute_tiered_ceiling("upc", 179.99, 285.00), 194.99, places=2)
        self.assertAlmostEqual(compute_tiered_ceiling("etb", 49.99, 115.00), 64.99, places=2)
        # Never above Market Price even when Market < MSRP
        self.assertAlmostEqual(compute_tiered_ceiling("etb", 49.99, 48.00), 48.00, places=2)
        # Small: Booster Bundle ($26.94 * 1.10 = $29.63), Mini Tin ($9.99 * 1.10 = $10.99)
        self.assertAlmostEqual(compute_tiered_ceiling("booster_bundle", 26.94, 62.00), 29.63, places=2)
        self.assertAlmostEqual(compute_tiered_ceiling("mini_tin", 9.99, 24.00), 10.99, places=2)

        # Dynamic fallback for a newly announced English set not yet in catalog JSON
        new_set = SightingInput(
            title="Pokemon TCG: Radiant Horizon Elite Trainer Box",
            price_usd=54.99,
            url="https://www.target.com/p/radiant-horizon-etb",
            retailer_id="target",
            seller_name="Target",
        )
        res_new = evaluate_sighting(new_set, self.catalog, benchmark="tiered", allow_dynamic_fallback=True)
        self.assertTrue(res_new.accepted)
        self.assertEqual(res_new.price_label, "[WITHIN CAP & <= MARKET]")
        self.assertAlmostEqual(res_new.ceiling_usd, 64.99, places=2)

        # Above cap rejected on dynamic set too ($69.99 > $64.99)
        over_new = SightingInput(
            title="Pokemon TCG: Radiant Horizon Elite Trainer Box",
            price_usd=69.99,
            url="https://www.target.com/p/radiant-horizon-etb",
            retailer_id="target",
            seller_name="Target",
        )
        self.assertFalse(evaluate_sighting(over_new, self.catalog, benchmark="tiered").accepted)

    def test_slickdeals_rss_parser_freshness_and_evaluation(self) -> None:
        now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
        fresh_pub = format_datetime(now - timedelta(hours=2))
        stale_pub = format_datetime(now - timedelta(hours=72))

        sample_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Slickdeals</title>
          <item>
            <title>Target: Pokemon TCG Prismatic Evolutions Booster Bundle $26.94</title>
            <link>https://slickdeals.net/f/10001</link>
            <description>In stock online at Target for $26.94!</description>
            <pubDate>{fresh_pub}</pubDate>
            <guid>sd-10001</guid>
          </item>
          <item>
            <title>Amazon Invite Request: Pokemon TCG Future Legends Elite Trainer Box Pre-Order</title>
            <link>https://slickdeals.net/f/10002</link>
            <description>Request an invite on Amazon now for the new English ETB pre-order.</description>
            <pubDate>{fresh_pub}</pubDate>
            <guid>sd-10002</guid>
          </item>
          <item>
            <title>Best Buy: Pokemon TCG 151 Elite Trainer Box $49.99 (OOS)</title>
            <link>https://slickdeals.net/f/10003</link>
            <description>Now OOS at Best Buy.</description>
            <pubDate>{fresh_pub}</pubDate>
            <guid>sd-10003</guid>
          </item>
          <item>
            <title>Target: Pokemon TCG Surging Sparks Booster Box $159.99</title>
            <link>https://slickdeals.net/f/10004</link>
            <description>Old deal from 3 days ago.</description>
            <pubDate>{stale_pub}</pubDate>
            <guid>sd-10004</guid>
          </item>
        </channel></rss>"""

        deals = parse_rss_xml(sample_xml)
        self.assertEqual(len(deals), 4)

        # 1) Fresh Target Booster Bundle at MSRP -> accepted (and "Booster" not matched as "oos"!)
        res1 = evaluate_rss_deal(deals[0], self.catalog, now_utc=now)
        self.assertTrue(res1.accepted)
        self.assertEqual(res1.price_label, "[AT/BELOW MSRP]")

        # 2) Fresh Amazon Invitation / Pre-Order on newly announced set -> accepted via dynamic fallback!
        res2 = evaluate_rss_deal(deals[1], self.catalog, now_utc=now)
        self.assertTrue(res2.accepted)
        self.assertEqual(res2.price_label, "[LOTTERY @ MSRP — VERIFY]")

        # 3) Explicit OOS deal -> rejected
        res3 = evaluate_rss_deal(deals[2], self.catalog, now_utc=now)
        self.assertFalse(res3.accepted)

        # 4) Stale (> 48h) deal -> rejected
        res4 = evaluate_rss_deal(deals[3], self.catalog, now_utc=now)
        self.assertFalse(res4.accepted)

        # End-to-end poll_slickdeals_rss with injected fetcher (no network, 0s delay in unit test)
        settings = Settings(
            db_path=self.db_path,
            prices_path=PRICES_PATH,
            price_benchmark="tiered",
            weekly_budget_usd=1000.0,
            dedup_hours=12,
            discord_webhook_url="",
            discord_bot_token="",
            discord_channel_id="",
            discord_allowed_user_ids=(),
            email_address="",
            imap_password="",
            alert_email_to="",
            imap_host="imap.gmail.com",
            imap_port=993,
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            imap_lookback_hours=48,
            bestbuy_api_key="",
        )
        summary = poll_slickdeals_rss(
            settings,
            self.store,
            feeds=("https://example.test/rss1",),
            feed_delay_seconds=0.0,
            fetcher=lambda _u: sample_xml,
            now_utc=now,
        )
        self.assertEqual(summary["feeds_checked"], 1)
        self.assertEqual(summary["fresh_items"], 3)
        self.assertEqual(summary["matched"], 2)

    def test_retail_lotteries_require_strict_msrp(self) -> None:
        now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)

        # Target Circle Drop / Lottery at MSRP ($26.94) -> accepted
        target_lotto = RssDealItem(
            title="Target Circle Drop: Pokemon TCG Prismatic Evolutions Booster Bundle $26.94",
            link="https://slickdeals.net/f/20001",
            description="Target drop live at MSRP $26.94.",
            pub_date_utc=now - timedelta(minutes=30),
        )
        res_t = evaluate_rss_deal(target_lotto, self.catalog, now_utc=now)
        self.assertTrue(res_t.accepted)
        self.assertEqual(res_t.price_label, "[LOTTERY @ MSRP]")

        # Walmart+ Early Access / Collector Con lottery at MSRP ($49.99) -> accepted
        walmart_lotto = RssDealItem(
            title="Walmart+ Early Access Lottery: Pokemon TCG Destined Rivals Elite Trainer Box $49.99",
            link="https://slickdeals.net/f/20002",
            description="Walmart Collector Con early access drop at MSRP.",
            pub_date_utc=now - timedelta(minutes=20),
        )
        res_w = evaluate_rss_deal(walmart_lotto, self.catalog, now_utc=now)
        self.assertTrue(res_w.accepted)
        self.assertEqual(res_w.price_label, "[LOTTERY @ MSRP]")

        # Amazon Invite lottery ABOVE MSRP ($54.99 > $49.99 MSRP) -> REJECTED (even though <= MSRP+$15)
        amazon_over_msrp = RssDealItem(
            title="Amazon Invite Lottery: Pokemon TCG Destined Rivals Elite Trainer Box $54.99",
            link="https://slickdeals.net/f/20003",
            description="Request an invite on Amazon for $54.99.",
            pub_date_utc=now - timedelta(minutes=15),
        )
        res_a_over = evaluate_rss_deal(amazon_over_msrp, self.catalog, now_utc=now)
        self.assertFalse(res_a_over.accepted)

        # IMAP email from Walmart / Amazon for lottery at MSRP vs above MSRP
        w_msg = EmailMessage()
        w_msg["Message-ID"] = "<wm-lotto-1@walmart.com>"
        w_msg["From"] = "Walmart+ <noreply@walmart.com>"
        w_msg["Subject"] = "Walmart+ Early Access Drop: Pokemon TCG Prismatic Evolutions Elite Trainer Box $49.99"
        w_msg.set_content("Your early access link is live at https://www.walmart.com/ip/prismatic-etb for $49.99.")
        cand_w = parse_restock_email(w_msg, self.catalog)
        self.assertIsNotNone(cand_w)
        assert cand_w is not None
        self.assertEqual(cand_w.price_label, "[LOTTERY @ MSRP]")

        w_over = EmailMessage()
        w_over["Message-ID"] = "<wm-lotto-2@walmart.com>"
        w_over["From"] = "Walmart+ <noreply@walmart.com>"
        w_over["Subject"] = "Walmart+ Early Access Drop: Pokemon TCG Prismatic Evolutions Elite Trainer Box $59.99"
        w_over.set_content("Your early access link is live for $59.99.")
        self.assertIsNone(parse_restock_email(w_over, self.catalog))

        # Multi-set Walmart Daily Drop event caught cleanly
        wm_daily = RssDealItem(
            title="Walmart Daily Drop: Limited-Stock Pokémon Trading Card Sets & More",
            link="https://slickdeals.net/f/20004",
            description="https://www.walmart.com/shop/collectibles/draw Drop includes Pokemon TCG sets",
            pub_date_utc=now - timedelta(minutes=10),
        )
        res_daily = evaluate_rss_deal(wm_daily, self.catalog, now_utc=now)
        self.assertTrue(res_daily.accepted)
        self.assertEqual(res_daily.price_label, "[LOTTERY @ MSRP — VERIFY]")

        # Non-Pokemon TCG deals (Magic: The Gathering) rejected even if Booster Box matches
        mtg_deal = RssDealItem(
            title="Amazon: Magic: The Gathering Play Booster Box $118.75",
            link="https://slickdeals.net/f/20005",
            description="Magic The Gathering box at Amazon",
            pub_date_utc=now - timedelta(minutes=5),
        )
        self.assertFalse(evaluate_rss_deal(mtg_deal, self.catalog, now_utc=now).accepted)

    def test_shopify_atom_specialist_feed_parser_and_caps(self) -> None:
        now = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)
        fresh_iso = (now - timedelta(hours=3)).isoformat()
        atom_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xml:lang="en" xmlns="http://www.w3.org/2005/Atom" xmlns:s="http://jadedpixel.com/-/spec/shopify">
          <entry>
            <id>https://www.smokeandmirrorshobby.com/products/1</id>
            <updated>{fresh_iso}</updated>
            <link rel="alternate" type="text/html" href="https://www.smokeandmirrorshobby.com/products/30th-tin"/>
            <title>Pokémon TCG: 30th Celebration ex Tin (Greninja ex)</title>
            <summary>Factory sealed English Pokemon TCG Tin.</summary>
            <s:variant><s:price>24.99</s:price></s:variant>
          </entry>
          <entry>
            <id>https://www.smokeandmirrorshobby.com/products/2</id>
            <updated>{fresh_iso}</updated>
            <link rel="alternate" type="text/html" href="https://www.smokeandmirrorshobby.com/products/overpriced-etb"/>
            <title>Pokemon TCG: Prismatic Evolutions Elite Trainer Box</title>
            <summary>Sealed ETB</summary>
            <s:variant><s:price>99.99</s:price></s:variant>
          </entry>
        </feed>"""

        entries = parse_shopify_atom_xml(atom_xml, store_name="Smoke and Mirrors Hobby")
        self.assertEqual(len(entries), 2)
        res_tin = evaluate_specialist_item(entries[0], self.catalog, now_utc=now)
        self.assertTrue(res_tin.accepted)
        self.assertEqual(res_tin.price_label, "[AT/BELOW MSRP]")
        # $99.99 ETB exceeds $64.99 cap -> rejected
        res_over = evaluate_specialist_item(entries[1], self.catalog, now_utc=now)
        self.assertFalse(res_over.accepted)

    def test_daily_pokemon_link_audit(self) -> None:
        template_results = audit_retailer_templates()
        self.assertGreaterEqual(len(template_results), 10)
        self.assertTrue(all(r.ok for r in template_results))

        sample_rss = "<rss version='2.0'><channel><item><title>Test</title><link>https://example.com</link></item></channel></rss>"
        ok_feeds = audit_rss_feeds(feeds=("https://example.test/rss",), delay_seconds=0.0, fetcher=lambda _u: sample_rss)
        self.assertEqual(len(ok_feeds), 1)
        self.assertTrue(ok_feeds[0].ok)

        def _fail(_u: str) -> str:
            raise OSError("network error")

        bad_feeds = audit_rss_feeds(feeds=("https://example.test/bad",), delay_seconds=0.0, fetcher=_fail)
        self.assertEqual(len(bad_feeds), 1)
        self.assertFalse(bad_feeds[0].ok)

        # Discord intake !price / !add / !rules test on a temporary copy of market_prices.json
        tmp_prices = Path(self.tmpdir.name) / "prices.json"
        tmp_prices.write_text(PRICES_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        msgs = [
            {"id": "101", "author": {"id": "user1", "bot": False}, "content": "!price sv3pt5-upc 260"},
            {"id": "102", "author": {"id": "user1", "bot": False}, "content": "!add test-etb | Test Horizon | etb | 49.99 | 75.00"},
            {"id": "103", "author": {"id": "user2", "bot": False}, "content": "!price sv3pt5-upc 999"},
        ]
        changed, replies = apply_pokemon_discord_messages(
            msgs, tmp_prices, self.store, allowed_user_ids=("user1",)
        )
        self.assertTrue(changed)
        self.assertEqual(len(replies), 2)  # user2 ignored by allowlist
        json.dumps(build_pokemon_rules_payload(len(self.catalog), 1000.0))

    def test_bestbuy_api_skips_when_unset_and_evaluates_products(self) -> None:
        settings_unset = Settings(
            db_path=self.db_path,
            prices_path=PRICES_PATH,
            price_benchmark="tiered",
            weekly_budget_usd=1000.0,
            dedup_hours=12,
            discord_webhook_url="",
            discord_bot_token="",
            discord_channel_id="",
            discord_allowed_user_ids=(),
            email_address="",
            imap_password="",
            alert_email_to="",
            imap_host="imap.gmail.com",
            imap_port=993,
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            imap_lookback_hours=48,
            bestbuy_api_key="",
        )
        skipped = poll_bestbuy_api(settings_unset, self.store)
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["checked"], 0)

        bb_prod = {
            "sku": 6599999,
            "name": "Pokemon - Scarlet & Violet Destined Rivals Elite Trainer Box",
            "salePrice": 49.99,
            "regularPrice": 49.99,
            "onlineAvailability": True,
            "orderable": "Available",
            "url": "https://www.bestbuy.com/site/pokemon-destined-rivals-etb/6599999.p",
            "condition": "New",
            "marketplace": False,
        }
        res = evaluate_bestbuy_product(bb_prod, self.catalog)
        self.assertTrue(res.accepted)
        self.assertEqual(res.price_label, "[AT/BELOW MSRP]")

        bb_marketplace = dict(bb_prod, marketplace=True)
        self.assertFalse(evaluate_bestbuy_product(bb_marketplace, self.catalog).accepted)

    def test_broadened_imap_accepts_trackalacker_nowinstock_hotstock_pokemon_and_new_sets(self) -> None:
        # TrackaLacker email for a newly announced set not in catalog JSON!
        tl_msg = EmailMessage()
        tl_msg["Message-ID"] = "<tl-001@trackalacker.com>"
        tl_msg["From"] = "TrackaLacker <alerts@trackalacker.com>"
        tl_msg["Subject"] = "In Stock Alert: Pokemon TCG Starlight Zenith Booster Bundle ($26.94)"
        tl_msg.set_content(
            "Back in stock at Target for $26.94! Buy here: https://www.target.com/p/starlight-zenith-bundle"
        )
        cand_tl = parse_restock_email(tl_msg, self.catalog)
        self.assertIsNotNone(cand_tl)
        assert cand_tl is not None
        self.assertEqual(cand_tl.price_label, "[AT/BELOW MSRP]")
        self.assertIn("target.com", cand_tl.deep_link)

        # NowInStock, HotStock, and pokemon.com senders all accepted
        for sender, domain_url in (
            ("NowInStock <alerts@nowinstock.net>", "https://www.bestbuy.com/site/151-etb"),
            ("HotStock <notify@hotstock.io>", "https://www.walmart.com/ip/151-etb"),
            ("Pokemon <news@pokemon.com>", "https://www.pokemoncenter.com/product/new-etb"),
        ):
            m = EmailMessage()
            m["Message-ID"] = f"<{sender}@test>"
            m["From"] = sender
            m["Subject"] = "Pre-Order Alert: Pokemon TCG Celestial Dawn Elite Trainer Box $49.99"
            m.set_content(f"Available now for $49.99 at {domain_url}")
            parsed = parse_restock_email(m, self.catalog)
            self.assertIsNotNone(parsed, f"Should accept trusted sender: {sender}")

    def test_weekly_budget_cap_and_alert_formatting(self) -> None:
        now = datetime(2026, 5, 13, 15, 0, tzinfo=timezone.utc)
        ok1, _, status1 = self.store.record_order(
            sku="sv3pt5-upc",
            retailer_id="pokemon_center",
            unit_price_usd=119.99,
            quantity=3,
            order_type="in_stock",
            now_utc=now,
        )
        self.assertTrue(ok1)
        self.assertAlmostEqual(status1.in_stock_spent_usd, 359.97, places=2)

        ok2, _, status2 = self.store.record_order(
            sku="me-delta-reign-bb",
            retailer_id="pokemon_center",
            unit_price_usd=161.64,
            quantity=3,
            order_type="preorder",
            now_utc=now,
        )
        self.assertTrue(ok2)
        self.assertAlmostEqual(status2.remaining_total_usd, 155.11, places=2)

        sighting = SightingInput(
            title="Pokemon TCG: Mega Evolution - Delta Reign Booster Display Box (36 Packs)",
            price_usd=161.64,
            url="https://www.pokemoncenter.com/product/delta-reign-bb",
            retailer_id="pokemon_center",
        )
        result = evaluate_sighting(sighting, self.catalog, benchmark="tiered")
        subject, body, discord_payload = build_sighting_alert_messages(result, status2)
        self.assertIn("[AT/BELOW MSRP]", subject)
        self.assertIn("Delta Reign", body)
        self.assertIn("@here", discord_payload.get("content", ""))
        json.dumps(discord_payload)
        self.assertGreaterEqual(len(AUTHORIZED_RETAILERS), 10)

    def test_efficiency_dedup_normalization_hash_skip_and_pruning(self) -> None:
        # Tracking params (utm_*, ref, tag) stripped so identical drops hash identically across feeds
        fp1 = compute_fingerprint("sv3pt5-etb", "target", 49.99, "https://www.target.com/p/151-etb?utm_source=sd&ref=abc")
        fp2 = compute_fingerprint("sv3pt5-etb", "target", 49.99, "https://www.target.com/p/151-etb/")
        self.assertEqual(fp1, fp2)

        # Second sync with unchanged JSON skips writes and returns identical catalog count
        count_second = self.store.sync_prices_from_file(PRICES_PATH)
        self.assertEqual(count_second, len(self.catalog))

        # Double Infinity Gaming is recognized as an authorized TCG specialist
        spec_dig, _ = match_authorized_retailer(
            retailer_id="tcg_specialist",
            url="https://doubleinfinitygaming.com/products/pokemon-etb",
            seller_name="Double Infinity Gaming",
        )
        self.assertIsNotNone(spec_dig)

        # Pruning removes stale >30d IMAP entries cleanly
        old_ts = datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.store.mark_imap_processed("<old@test>", "Old", "a@b.com", now_utc=old_ts)
        pruned = self.store.prune_old_records(retention_days=30, now_utc=datetime(2026, 12, 16, tzinfo=timezone.utc))
        self.assertEqual(pruned["imap_pruned"], 1)
        self.assertFalse(self.store.is_imap_processed("<old@test>"))


if __name__ == "__main__":
    unittest.main()
