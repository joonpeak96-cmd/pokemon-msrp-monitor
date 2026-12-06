"""Unit tests for pokemon-msrp-monitor covering both tiered pricing rules (stdlib unittest)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from pokemon_msrp_monitor.config import AUTHORIZED_RETAILERS, match_authorized_retailer
from pokemon_msrp_monitor.db import MonitorStore
from pokemon_msrp_monitor.evaluator import SightingInput, detect_product_type, evaluate_sighting
from pokemon_msrp_monitor.imap_relay import parse_restock_email
from pokemon_msrp_monitor.notifier import build_sighting_alert_messages

REPO_ROOT = Path(__file__).resolve().parents[1]
PRICES_PATH = REPO_ROOT / "config" / "market_prices.json"


class ProductFilterTests(unittest.TestCase):
    def test_allowed_large_and_small_sealed_english_types(self) -> None:
        self.assertEqual(detect_product_type("Pokemon TCG: 151 Elite Trainer Box")[0], "etb")
        self.assertEqual(
            detect_product_type("Pokemon TCG: Prismatic Evolutions Pokemon Center Elite Trainer Box")[0],
            "pc_etb",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Terapagos ex Ultra-Premium Collection")[0],
            "upc",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Prismatic Evolutions Super-Premium Collection")[0],
            "upc",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Surging Sparks Booster Display Box (36 Packs)")[0],
            "booster_box",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: 151 Booster Bundle (6 Packs)")[0],
            "booster_bundle",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Prismatic Evolutions Mini Tin")[0],
            "mini_tin",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Crown Zenith Tin")[0],
            "tin",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Prismatic Evolutions Tech Sticker Blister")[0],
            "blister",
        )
        self.assertEqual(
            detect_product_type("Pokemon TCG: Prismatic Evolutions Poster Collection Box")[0],
            "collection_box",
        )

    def test_rejects_non_english_and_unsealed_items(self) -> None:
        rejected_titles = [
            "Korean Prismatic Evolutions ETB",
            "Simplified Chinese 151 Booster Box",
            "Pokemon 151 Opened Empty Box",
            "Charizard ex PSA 10 Graded Slab",
            "Pokemon Twilight Masquerade 18-Pack Half Booster Box",
            "Pokemon 151 Loose Pack Single",
            "Pokemon Destined Rivals Code Card",
        ]
        for title in rejected_titles:
            ptype, _ = detect_product_type(title)
            self.assertIsNone(ptype, f"Should have rejected: {title}")

        # Japanese sealed booster boxes ARE allowed (10/20/30 packs)
        self.assertEqual(
            detect_product_type("Pokemon TCG Japanese: Pokemon Card 151 Booster Box (20 Packs)")[0],
            "booster_box",
        )


class AuthorizedRetailerTests(unittest.TestCase):
    def test_accepts_direct_authorized_retailers(self) -> None:
        spec, _ = match_authorized_retailer(
            retailer_id="pokemon_center",
            url="https://www.pokemoncenter.com/product/123",
        )
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.retailer_id, "pokemon_center")

        spec_amz, _ = match_authorized_retailer(
            retailer_id="amazon",
            url="https://www.amazon.com/dp/B0EXAMPLE",
            seller_name="Amazon.com",
        )
        self.assertIsNotNone(spec_amz)

        spec_specialist, _ = match_authorized_retailer(
            url="https://www.gamenerdz.com/pokemon-surging-sparks-booster-box",
            seller_name="GameNerdz",
        )
        self.assertIsNotNone(spec_specialist)
        assert spec_specialist is not None
        self.assertEqual(spec_specialist.retailer_id, "tcg_specialist")

    def test_rejects_third_party_resellers_and_marketplaces(self) -> None:
        spec, reason = match_authorized_retailer(
            retailer_id="amazon",
            url="https://www.amazon.com/dp/B0EXAMPLE",
            seller_name="FlipMaster Cards LLC",
        )
        self.assertIsNone(spec)
        self.assertIn("third-party", reason.lower())

        spec_w, _ = match_authorized_retailer(
            retailer_id="walmart",
            url="https://www.walmart.com/ip/12345",
        )
        self.assertIsNone(spec_w)

        for url in (
            "https://www.ebay.com/itm/12345",
            "https://www.tcgplayer.com/product/12345",
            "https://stockx.com/pokemon-151-upc",
        ):
            spec_m, _ = match_authorized_retailer(url=url)
            self.assertIsNone(spec_m, f"Should reject {url}")


class TieredPricingAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.store = MonitorStore(self.db_path)
        self.count = self.store.sync_prices_from_file(PRICES_PATH)
        self.catalog = self.store.list_catalog()

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_catalog_contains_required_sets_and_formats(self) -> None:
        unique_sets = {item.set_name for item in self.catalog}
        self.assertGreaterEqual(len(unique_sets), 21)
        skus = {item.sku for item in self.catalog}
        required_skus = {
            "ce30-upc-day",
            "ce30-upc-night",
            "ce30-etb",
            "ce30-pc-etb",
            "ce30-bundle",
            "ce30-mini-tin",
            "jp-30th-bb",
            "jp-sv2a-151-bb",
            "sv3pt5-upc",
            "sv3pt5-etb",
            "sv3pt5-bundle",
            "swsh-charizard-upc",
            "sv-terapagos-upc",
            "sv8pt5-etb",
            "sv8pt5-pc-etb",
            "sv8pt5-spc",
            "sv8pt5-bundle",
            "sv8pt5-mini-tin",
            "sv8-bb",
            "sv6-bb",
            "sv2-bb",
            "sv7-bb",
            "sv9-bb",
            "sv10-bb",
            "me-delta-reign-bb",
        }
        self.assertTrue(required_skus.issubset(skus))

    def test_30th_celebration_and_japanese_msrp_shipping_cap(self) -> None:
        # 30th Celebration Night UPC: MSRP=$179.99, Market=$285.00 => UPC ceiling = min(285.00, 179.99 + 25) = $204.99
        upc_ok = SightingInput(
            title="Pokemon TCG: 30th Celebration Ultra-Premium Collection - Night (Umbreon ex)",
            price_usd=204.99,
            url="https://www.target.com/p/30th-celebration-upc-night",
            retailer_id="target",
            seller_name="Target",
        )
        res_upc = evaluate_sighting(upc_ok, self.catalog, benchmark="tiered")
        self.assertTrue(res_upc.accepted)
        self.assertEqual(res_upc.price_label, "[WITHIN CAP & <= MARKET]")
        self.assertAlmostEqual(res_upc.ceiling_usd, 204.99, places=2)

        upc_over = SightingInput(
            title="Pokemon TCG: 30th Celebration Ultra-Premium Collection - Night (Umbreon ex)",
            price_usd=205.00,
            url="https://www.target.com/p/30th-celebration-upc-night",
            retailer_id="target",
            seller_name="Target",
        )
        self.assertFalse(evaluate_sighting(upc_over, self.catalog, benchmark="tiered").accepted)

        # Verify newly added in-print English & Japanese sets exist
        skus = {item.sku for item in self.catalog}
        for sku in ("sv10pt5b-etb", "me1-bb", "me2-bb", "me2pt5-etb", "me3-bb", "me4-bb", "me5-bb", "me7-bb", "jp-m7-aura-seeker-bb"):
            self.assertIn(sku, skus)

        # Japanese 151 Booster Box at JP MSRP ($40) with reasonable shipping ($12 <= $15) -> accepted
        jp_ok = SightingInput(
            title="Pokemon TCG Japanese: Pokemon Card 151 Booster Box (20 Packs)",
            price_usd=40.00,
            shipping_usd=12.00,
            url="https://www.pokemoncenter-online.com/?p_cd=sv2a",
            retailer_id="pokemon_center_jp",
        )
        res_jp_ok = evaluate_sighting(jp_ok, self.catalog, benchmark="tiered", max_foreign_shipping_usd=15.0)
        self.assertTrue(res_jp_ok.accepted)
        self.assertEqual(res_jp_ok.price_label, "[JP AT/BELOW MSRP]")

        # Reject Japanese box if foreign shipping is too high ($25 > $15)
        jp_high_ship = SightingInput(
            title="Pokemon TCG Japanese: Pokemon Card 151 Booster Box (20 Packs)",
            price_usd=40.00,
            shipping_usd=25.00,
            url="https://www.amazon.co.jp/dp/B0SV2A",
            retailer_id="amazon_jp",
            seller_name="Amazon.co.jp",
        )
        res_jp_ship = evaluate_sighting(jp_high_ship, self.catalog, benchmark="tiered", max_foreign_shipping_usd=15.0)
        self.assertFalse(res_jp_ship.accepted)
        self.assertIn("foreign shipping", res_jp_ship.reason.lower())

        # Reject Japanese box above Japanese MSRP ($45 > $40)
        jp_over_msrp = SightingInput(
            title="Pokemon TCG Japanese: Pokemon Card 151 Booster Box (20 Packs)",
            price_usd=45.00,
            shipping_usd=5.00,
            url="https://www.pokemoncenter-online.com/?p_cd=sv2a",
            retailer_id="pokemon_center_jp",
        )
        self.assertFalse(evaluate_sighting(jp_over_msrp, self.catalog, benchmark="tiered").accepted)

    def test_large_format_tiered_cap_min_market_or_msrp_plus_15(self) -> None:
        # Prismatic Evolutions ETB: MSRP=$49.99, Market=$115.00 => ceiling = min(115.00, 64.99) = $64.99
        at_msrp = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Prismatic Evolutions Elite Trainer Box",
            price_usd=49.99,
            url="https://www.target.com/p/prismatic-etb",
            retailer_id="target",
            seller_name="Target",
        )
        res_msrp = evaluate_sighting(at_msrp, self.catalog, benchmark="tiered")
        self.assertTrue(res_msrp.accepted)
        self.assertEqual(res_msrp.price_label, "[AT/BELOW MSRP]")
        self.assertAlmostEqual(res_msrp.ceiling_usd, 64.99, places=2)

        within_cap = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Prismatic Evolutions Elite Trainer Box",
            price_usd=64.99,
            url="https://www.gamenerdz.com/prismatic-evolutions-etb",
            retailer_id="tcg_specialist",
            seller_name="GameNerdz",
        )
        res_cap = evaluate_sighting(within_cap, self.catalog, benchmark="tiered")
        self.assertTrue(res_cap.accepted)
        self.assertEqual(res_cap.price_label, "[WITHIN CAP & <= MARKET]")

        over_cap = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Prismatic Evolutions Elite Trainer Box",
            price_usd=65.00,
            url="https://www.gamenerdz.com/prismatic-evolutions-etb",
            retailer_id="tcg_specialist",
            seller_name="GameNerdz",
        )
        res_over = evaluate_sighting(over_cap, self.catalog, benchmark="tiered")
        self.assertFalse(res_over.accepted)

        # Never above Market Price even when Market < MSRP (Shrouded Fable ETB: MSRP=$49.99, Market=$48.00)
        above_market_but_at_msrp = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Shrouded Fable Elite Trainer Box",
            price_usd=49.99,
            url="https://www.target.com/p/shrouded-fable-etb",
            retailer_id="target",
            seller_name="Target",
        )
        res_sf_over = evaluate_sighting(above_market_but_at_msrp, self.catalog, benchmark="tiered")
        self.assertFalse(res_sf_over.accepted)
        self.assertAlmostEqual(res_sf_over.ceiling_usd, 48.00, places=2)

        at_market_sf = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Shrouded Fable Elite Trainer Box",
            price_usd=48.00,
            url="https://www.target.com/p/shrouded-fable-etb",
            retailer_id="target",
            seller_name="Target",
        )
        res_sf_ok = evaluate_sighting(at_market_sf, self.catalog, benchmark="tiered")
        self.assertTrue(res_sf_ok.accepted)
        self.assertEqual(res_sf_ok.price_label, "[AT/BELOW MSRP]")

    def test_small_format_tiered_cap_min_market_or_msrp_times_1_10(self) -> None:
        # 151 Booster Bundle: MSRP=$26.94, Market=$62.00 => ceiling = min(62.00, round(26.94 * 1.10, 2)) = $29.63
        at_msrp = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - 151 Booster Bundle (6 Packs)",
            price_usd=26.94,
            url="https://www.bestbuy.com/site/151-bundle",
            retailer_id="best_buy",
            seller_name="Best Buy",
        )
        res_msrp = evaluate_sighting(at_msrp, self.catalog, benchmark="tiered")
        self.assertTrue(res_msrp.accepted)
        self.assertEqual(res_msrp.price_label, "[AT/BELOW MSRP]")
        self.assertAlmostEqual(res_msrp.ceiling_usd, 29.63, places=2)

        within_10pct = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - 151 Booster Bundle (6 Packs)",
            price_usd=29.63,
            url="https://www.gamenerdz.com/151-booster-bundle",
            retailer_id="tcg_specialist",
            seller_name="GameNerdz",
        )
        res_cap = evaluate_sighting(within_10pct, self.catalog, benchmark="tiered")
        self.assertTrue(res_cap.accepted)
        self.assertEqual(res_cap.price_label, "[WITHIN CAP & <= MARKET]")

        over_10pct = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - 151 Booster Bundle (6 Packs)",
            price_usd=29.64,
            url="https://www.gamenerdz.com/151-booster-bundle",
            retailer_id="tcg_specialist",
            seller_name="GameNerdz",
        )
        self.assertFalse(evaluate_sighting(over_10pct, self.catalog, benchmark="tiered").accepted)

        # Prismatic Evolutions Mini Tin: MSRP=$9.99, Market=$24.00 => ceiling = $10.99
        mini_tin_ok = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Prismatic Evolutions Mini Tin",
            price_usd=10.99,
            url="https://www.gamestop.com/prismatic-mini-tin",
            retailer_id="gamestop",
        )
        res_tin = evaluate_sighting(mini_tin_ok, self.catalog, benchmark="tiered")
        self.assertTrue(res_tin.accepted)
        self.assertEqual(res_tin.price_label, "[WITHIN CAP & <= MARKET]")
        self.assertAlmostEqual(res_tin.ceiling_usd, 10.99, places=2)

        mini_tin_over = SightingInput(
            title="Pokemon TCG: Scarlet & Violet - Prismatic Evolutions Mini Tin",
            price_usd=11.00,
            url="https://www.gamestop.com/prismatic-mini-tin",
            retailer_id="gamestop",
        )
        self.assertFalse(evaluate_sighting(mini_tin_over, self.catalog, benchmark="tiered").accepted)

    def test_weekly_budget_cap_and_dedup(self) -> None:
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
        self.assertAlmostEqual(status1.pending_preorder_usd, 0.0, places=2)

        ok2, _, status2 = self.store.record_order(
            sku="me-delta-reign-bb",
            retailer_id="pokemon_center",
            unit_price_usd=161.64,
            quantity=3,
            order_type="preorder",
            now_utc=now,
        )
        self.assertTrue(ok2)
        self.assertAlmostEqual(status2.in_stock_spent_usd, 359.97, places=2)
        self.assertAlmostEqual(status2.pending_preorder_usd, 484.92, places=2)
        self.assertAlmostEqual(status2.combined_committed_usd, 844.89, places=2)
        self.assertAlmostEqual(status2.remaining_total_usd, 155.11, places=2)

        ok3, order_id3, _ = self.store.record_order(
            sku="sv8-bb",
            retailer_id="best_buy",
            unit_price_usd=200.00,
            quantity=1,
            order_type="in_stock",
            now_utc=now,
        )
        self.assertFalse(ok3)
        self.assertIsNone(order_id3)

        self.store.mark_alert_sent(
            fingerprint="fp-test-1",
            sku="sv3pt5-upc",
            retailer_id="pokemon_center",
            price_usd=119.99,
            price_label="[AT/BELOW MSRP]",
            channels=["discord"],
            now_utc=now,
        )
        self.assertTrue(self.store.is_duplicate_alert("fp-test-1", dedup_hours=12, now_utc=now + timedelta(hours=2)))
        self.assertFalse(self.store.is_duplicate_alert("fp-test-1", dedup_hours=12, now_utc=now + timedelta(hours=13)))

    def test_imap_restock_email_parser(self) -> None:
        msg = EmailMessage()
        msg["Message-ID"] = "<restock-001@pokemoncenter.com>"
        msg["From"] = "Pokemon Center <noreply@pokemoncenter.com>"
        msg["Subject"] = "Pre-Order Now Available: Scarlet & Violet - Destined Rivals Pokemon Center Elite Trainer Box"
        msg.set_content(
            "Good news! Your Pokemon Center Elite Trainer Box is available now for $59.99. "
            "Order here: https://www.pokemoncenter.com/product/destined-rivals-pc-etb"
        )
        candidate = parse_restock_email(msg, self.catalog, benchmark="tiered")
        self.assertIsNotNone(candidate)
        assert candidate is not None
        self.assertEqual(candidate.catalog_item.sku, "sv10-pc-etb")
        self.assertEqual(candidate.price_label, "[AT/BELOW MSRP]")
        self.assertEqual(candidate.observed_price, 59.99)

        spam = EmailMessage()
        spam["From"] = "Deals <alerts@random-reseller.example>"
        spam["Subject"] = "Restock: Destined Rivals ETB $49.99"
        spam.set_content("Buy now!")
        self.assertIsNone(parse_restock_email(spam, self.catalog, benchmark="tiered"))

    def test_alert_message_formatting(self) -> None:
        sighting = SightingInput(
            title="Pokemon TCG: Mega Evolution - Delta Reign Booster Display Box (36 Packs)",
            price_usd=161.64,
            url="https://www.pokemoncenter.com/product/delta-reign-bb",
            retailer_id="pokemon_center",
        )
        result = evaluate_sighting(sighting, self.catalog, benchmark="tiered")
        budget = self.store.get_weekly_budget_status()
        subject, body, discord_payload = build_sighting_alert_messages(result, budget)
        self.assertIn("[AT/BELOW MSRP]", subject)
        self.assertIn("Delta Reign", body)
        self.assertEqual(len(discord_payload["embeds"]), 1)
        self.assertEqual(len(AUTHORIZED_RETAILERS), 12)
        json.dumps(discord_payload)


if __name__ == "__main__":
    unittest.main()
