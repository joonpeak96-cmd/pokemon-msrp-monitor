"""Command-line interface for pokemon-msrp-monitor."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .bestbuy_api import poll_bestbuy_api
from .config import ALLOWED_PRODUCT_TYPES, Settings
from .db import MonitorStore
from .discord_intake import poll_discord_commands, post_rules_to_discord
from .evaluator import SightingInput, evaluate_sighting
from .imap_relay import poll_gmail_imap_readonly
from .link_audit import run_daily_pokemon_link_audit
from .notifier import send_sighting_alert, send_test_alert
from .rss_monitor import poll_slickdeals_rss
from .shopify_atom import poll_specialist_atom_feeds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pokemon-msrp-monitor",
        description="Human-in-the-loop English sealed Pokemon TCG MSRP & Market monitor.",
    )
    parser.add_argument("--db", type=Path, default=None, help="Path to SQLite database")
    parser.add_argument("--prices", type=Path, default=None, help="Path to config/market_prices.json")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Initialize SQLite database schema")
    sub.add_parser("sync-prices", help="Sync canonical catalog & editable market prices from JSON")
    sub.add_parser("list-catalog", help="List tracked sealed English Pokemon TCG SKUs")

    eval_p = sub.add_parser("evaluate-sighting", help="Evaluate an authorized-retailer sighting")
    eval_p.add_argument("--title", required=True, help="Product listing title")
    eval_p.add_argument("--price", required=True, type=float, help="Observed price in USD")
    eval_p.add_argument("--url", required=True, help="Direct product URL")
    eval_p.add_argument("--retailer", default="", help="Retailer ID (e.g. pokemon_center, target, amazon)")
    eval_p.add_argument("--seller", default="", help="Seller name (required for marketplace hosts)")
    eval_p.add_argument("--sku", default="", help="Optional explicit catalog SKU")
    eval_p.add_argument("--preorder", action="store_true", help="Flag sighting as a pre-order")
    eval_p.add_argument("--third-party", action="store_true", help="Flag as third-party marketplace seller")
    eval_p.add_argument("--notify", action="store_true", help="Send Discord/Gmail alerts if accepted & not duplicate")

    rss_p = sub.add_parser("poll-rss", help="Poll Slickdeals newest-deals RSS feeds for live drops & pre-orders")
    rss_p.add_argument("--max-age-hours", type=int, default=48, help="pubDate freshness window in hours (default: 48)")
    rss_p.add_argument("--delay", type=float, default=1.5, help="Polite spacing in seconds between feeds (default: 1.5)")

    spec_p = sub.add_parser("poll-specialists", help="Poll verified TCG specialist Shopify Atom feeds")
    spec_p.add_argument("--max-age-hours", type=int, default=48, help="Atom updated freshness window in hours (default: 48)")
    spec_p.add_argument("--delay", type=float, default=1.5, help="Polite spacing in seconds for same-host feeds (default: 1.5)")

    sub.add_parser("poll-bestbuy", help="Poll Best Buy Products API (skips cleanly if BESTBUY_API_KEY unset)")
    sub.add_parser("poll-imap", help="Poll Gmail IMAP read-only (UID high-water + header-first) for restock/alert emails")
    sub.add_parser("run-cycle", help="Run full single-process cycle: sync, RSS, specialists, Best Buy, IMAP, prune & budget")
    audit_p = sub.add_parser("audit-links", help="Audit retailer templates, Slickdeals RSS, and specialist Atom feeds")
    audit_p.add_argument("--offline", action="store_true", help="Only audit retailer URL templates without HTTP calls")
    audit_p.add_argument("--no-notify", action="store_true", help="Do not send Discord/Gmail alerts on failure")
    sub.add_parser("poll-discord", help="Poll Discord channel for !add/!price/!budget/!rules commands")
    sub.add_parser("post-rules", help="Post formatted bot rules & commands card into Discord channel")

    order_p = sub.add_parser("record-order", help="Record an order against the $1,000 weekly budget cap")
    order_p.add_argument("--sku", required=True, help="Catalog SKU")
    order_p.add_argument("--retailer", required=True, help="Retailer ID")
    order_p.add_argument("--price", required=True, type=float, help="Unit price in USD")
    order_p.add_argument("--qty", type=int, default=1, help="Quantity purchased")
    order_p.add_argument("--type", dest="order_type", choices=["in_stock", "preorder"], default="in_stock")
    order_p.add_argument("--notes", default="", help="Optional notes")

    sub.add_parser("budget-status", help="Display weekly $1,000 cap breakdown (in-stock vs pending pre-orders)")
    sub.add_parser("send-test-alert", help="Send a live verification alert to Discord and Gmail SMTP")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env(db_path=args.db, prices_path=args.prices)

    with MonitorStore(settings.db_path) as store:
        if args.command == "init-db":
            print(f"Initialized database at {settings.db_path}")
            return 0

        if args.command == "sync-prices":
            count = store.sync_prices_from_file(settings.prices_path)
            print(f"Synced {count} canonical sealed SKUs from {settings.prices_path}")
            return 0

        if args.command == "list-catalog":
            items = store.list_catalog()
            if not items:
                store.sync_prices_from_file(settings.prices_path)
                items = store.list_catalog()
            for item in items:
                ptype = ALLOWED_PRODUCT_TYPES.get(item.product_type, item.product_type)
                print(
                    f"{item.sku:22s} | {ptype:38s} | "
                    f"MSRP ${item.msrp_usd:6.2f} | Market ${item.market_price_usd:6.2f} | {item.set_name}"
                )
            print(f"\nTotal tracked SKUs: {len(items)}")
            return 0

        if args.command == "evaluate-sighting":
            catalog = store.list_catalog()
            if not catalog:
                store.sync_prices_from_file(settings.prices_path)
                catalog = store.list_catalog()
            sighting = SightingInput(
                title=args.title,
                price_usd=args.price,
                url=args.url,
                retailer_id=args.retailer,
                seller_name=args.seller,
                is_third_party=args.third_party,
                sku=args.sku,
                is_preorder=args.preorder,
            )
            result = evaluate_sighting(
                sighting,
                catalog,
                benchmark=settings.price_benchmark,
                allow_dynamic_fallback=True,
            )
            output = {
                "accepted": result.accepted,
                "reason": result.reason,
                "price_label": result.price_label,
                "sku": result.catalog_item.sku if result.catalog_item else "",
                "retailer": result.retailer.display_name if result.retailer else "",
                "deep_link": result.deep_link,
                "alert_sent": False,
                "channels": [],
            }
            if result.accepted:
                store.record_sighting(result)
                budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)
                if args.notify:
                    if store.is_duplicate_alert(result.fingerprint, dedup_hours=settings.dedup_hours):
                        output["reason"] += " (suppressed: duplicate alert within cooldown)"
                    else:
                        channels = send_sighting_alert(settings, result, budget)
                        if channels:
                            store.mark_alert_sent(
                                fingerprint=result.fingerprint,
                                sku=result.catalog_item.sku if result.catalog_item else "",
                                retailer_id=result.retailer.retailer_id if result.retailer else "",
                                price_usd=sighting.price_usd,
                                price_label=result.price_label,
                                channels=channels,
                            )
                            output["alert_sent"] = True
                            output["channels"] = channels
            print(json.dumps(output, indent=2))
            return 0 if result.accepted else 2

        if args.command == "poll-rss":
            if not store.list_catalog():
                store.sync_prices_from_file(settings.prices_path)
            summary = poll_slickdeals_rss(
                settings,
                store,
                max_age_hours=args.max_age_hours,
                feed_delay_seconds=args.delay,
            )
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "poll-specialists":
            if not store.list_catalog():
                store.sync_prices_from_file(settings.prices_path)
            summary = poll_specialist_atom_feeds(
                settings,
                store,
                max_age_hours=args.max_age_hours,
                feed_delay_seconds=args.delay,
            )
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "poll-bestbuy":
            if not store.list_catalog():
                store.sync_prices_from_file(settings.prices_path)
            summary = poll_bestbuy_api(settings, store)
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "poll-imap":
            if not store.list_catalog():
                store.sync_prices_from_file(settings.prices_path)
            summary = poll_gmail_imap_readonly(settings, store)
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "run-cycle":
            t0 = time.monotonic()
            catalog_count = store.sync_prices_from_file(settings.prices_path)

            t_rss = time.monotonic()
            rss_summary = poll_slickdeals_rss(settings, store)
            rss_sec = round(time.monotonic() - t_rss, 2)

            t_spec = time.monotonic()
            spec_summary = poll_specialist_atom_feeds(settings, store)
            spec_sec = round(time.monotonic() - t_spec, 2)

            bb_summary = poll_bestbuy_api(settings, store)

            t_imap = time.monotonic()
            try:
                imap_summary: dict[str, object] = poll_gmail_imap_readonly(settings, store)
            except Exception as exc:
                print(f"Warning: IMAP poll failed: {exc}", file=sys.stderr)
                imap_summary = {"error": str(exc)}
            imap_sec = round(time.monotonic() - t_imap, 2)

            pruned = store.prune_old_records(retention_days=30)
            budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)

            print(
                json.dumps(
                    {
                        "duration_seconds": round(time.monotonic() - t0, 2),
                        "timings_seconds": {"rss": rss_sec, "specialists": spec_sec, "imap": imap_sec},
                        "catalog_count": catalog_count,
                        "rss": rss_summary,
                        "specialists": spec_summary,
                        "bestbuy": bb_summary,
                        "imap": imap_summary,
                        "pruned": pruned,
                        "budget_remaining_usd": budget.remaining_total_usd,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "audit-links":
            summary = run_daily_pokemon_link_audit(
                settings=settings,
                check_live=not args.offline,
                notify_on_issues=not args.no_notify,
            )
            print(json.dumps(summary, indent=2))
            return 0 if summary["issues_found"] == 0 else 2

        if args.command == "poll-discord":
            if not store.list_catalog():
                store.sync_prices_from_file(settings.prices_path)
            summary = poll_discord_commands(settings=settings, store=store)
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "post-rules":
            catalog = store.list_catalog()
            if not catalog:
                store.sync_prices_from_file(settings.prices_path)
                catalog = store.list_catalog()
            ok = post_rules_to_discord(settings=settings, catalog_count=len(catalog))
            print(json.dumps({"posted": ok, "catalog_count": len(catalog)}, indent=2))
            return 0 if ok else 1

        if args.command == "record-order":
            ok, order_id, status = store.record_order(
                sku=args.sku,
                retailer_id=args.retailer,
                unit_price_usd=args.price,
                quantity=args.qty,
                order_type=args.order_type,
                notes=args.notes,
                weekly_cap_usd=settings.weekly_budget_usd,
            )
            print(
                json.dumps(
                    {
                        "recorded": ok,
                        "order_id": order_id,
                        "weekly_cap_usd": status.weekly_cap_usd,
                        "in_stock_spent_usd": status.in_stock_spent_usd,
                        "pending_preorder_usd": status.pending_preorder_usd,
                        "combined_committed_usd": status.combined_committed_usd,
                        "remaining_total_usd": status.remaining_total_usd,
                    },
                    indent=2,
                )
            )
            return 0 if ok else 3

        if args.command == "budget-status":
            status = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)
            print(
                json.dumps(
                    {
                        "week_start_utc": status.week_start_utc,
                        "weekly_cap_usd": status.weekly_cap_usd,
                        "in_stock_spent_usd": status.in_stock_spent_usd,
                        "pending_preorder_usd": status.pending_preorder_usd,
                        "combined_committed_usd": status.combined_committed_usd,
                        "remaining_total_usd": status.remaining_total_usd,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "send-test-alert":
            catalog = store.list_catalog()
            if not catalog:
                store.sync_prices_from_file(settings.prices_path)
                catalog = store.list_catalog()
            budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)
            channels = send_test_alert(settings, budget, len(catalog))
            print(json.dumps({"test_alert_channels": channels, "catalog_count": len(catalog)}, indent=2))
            if not channels:
                print(
                    "Warning: no alert channels configured (set POKEMON_DISCORD_WEBHOOK_URL and/or EMAIL_ADDRESS + IMAP_PASSWORD)",
                    file=sys.stderr,
                )
                return 1
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
