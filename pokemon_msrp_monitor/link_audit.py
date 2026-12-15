"""Daily automated feed & retailer link auditor for pokemon-msrp-monitor."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus

from .config import AUTHORIZED_RETAILERS, BLOCKED_MARKETPLACE_DOMAINS, Settings, extract_domain
from .notifier import send_link_audit_alert
from .rss_monitor import SLICKDEALS_FEEDS, fetch_rss_feed, parse_rss_xml
from .shopify_atom import SPECIALIST_ATOM_FEEDS, fetch_atom_feed, parse_shopify_atom_xml


@dataclass(frozen=True)
class PokemonLinkAuditItem:
    category: str
    name: str
    url: str
    ok: bool
    detail: str


def audit_retailer_templates() -> list[PokemonLinkAuditItem]:
    """Verify every authorized retailer's search URL template formats to a valid authorized HTTPS domain."""
    results: list[PokemonLinkAuditItem] = []
    for spec in AUTHORIZED_RETAILERS.values():
        url = spec.search_url_template.format(query=quote_plus("Pokemon TCG Elite Trainer Box"))
        domain = extract_domain(url)
        is_https = url.startswith("https://")
        matches_domain = any(domain == d or domain.endswith(f".{d}") for d in spec.domains)
        is_blocked = any(domain == b or domain.endswith(f".{b}") for b in BLOCKED_MARKETPLACE_DOMAINS)
        ok = is_https and matches_domain and not is_blocked
        detail = "OK" if ok else f"Invalid or mismatched search URL domain ({domain})"
        results.append(
            PokemonLinkAuditItem(
                category="retailer_template",
                name=spec.display_name,
                url=url,
                ok=ok,
                detail=detail,
            )
        )
    return results


def audit_rss_feeds(
    feeds: tuple[str, ...] = SLICKDEALS_FEEDS,
    delay_seconds: float = 2.0,
    fetcher=fetch_rss_feed,
) -> list[PokemonLinkAuditItem]:
    results: list[PokemonLinkAuditItem] = []
    for idx, url in enumerate(feeds):
        if idx > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        try:
            xml_text = fetcher(url)
            items = parse_rss_xml(xml_text)
            results.append(
                PokemonLinkAuditItem(
                    category="slickdeals_rss",
                    name=f"Slickdeals RSS #{idx + 1}",
                    url=url,
                    ok=True,
                    detail=f"OK ({len(items)} items)",
                )
            )
        except (HTTPError, URLError, ET.ParseError, OSError) as exc:
            results.append(
                PokemonLinkAuditItem(
                    category="slickdeals_rss",
                    name=f"Slickdeals RSS #{idx + 1}",
                    url=url,
                    ok=False,
                    detail=f"Failed: {exc}",
                )
            )
    return results


def audit_specialist_feeds(
    feeds: tuple[tuple[str, str], ...] = SPECIALIST_ATOM_FEEDS,
    delay_seconds: float = 2.0,
    fetcher=fetch_atom_feed,
) -> list[PokemonLinkAuditItem]:
    results: list[PokemonLinkAuditItem] = []
    for idx, (store_name, url) in enumerate(feeds):
        if idx > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        try:
            xml_text = fetcher(url)
            entries = parse_shopify_atom_xml(xml_text, store_name=store_name)
            results.append(
                PokemonLinkAuditItem(
                    category="specialist_atom",
                    name=f"{store_name} ({url.rsplit('/', 1)[-1]})",
                    url=url,
                    ok=True,
                    detail=f"OK ({len(entries)} products)",
                )
            )
        except (HTTPError, URLError, ET.ParseError, OSError) as exc:
            results.append(
                PokemonLinkAuditItem(
                    category="specialist_atom",
                    name=f"{store_name} ({url.rsplit('/', 1)[-1]})",
                    url=url,
                    ok=False,
                    detail=f"Failed: {exc}",
                )
            )
    return results


def run_daily_pokemon_link_audit(
    settings: Settings,
    check_live: bool = True,
    notify_on_issues: bool = True,
    delay_seconds: float = 2.0,
) -> dict[str, object]:
    """Audit retailer URL templates, Slickdeals RSS feeds, and specialist Shopify Atom feeds."""
    results: list[PokemonLinkAuditItem] = audit_retailer_templates()
    if check_live:
        results.extend(audit_rss_feeds(delay_seconds=delay_seconds))
        results.extend(audit_specialist_feeds(delay_seconds=delay_seconds))

    failures = [r for r in results if not r.ok]
    alert_channels: list[str] = []
    if failures and notify_on_issues:
        alert_channels = send_link_audit_alert(settings, failures, total_checked=len(results))

    return {
        "total_checked": len(results),
        "healthy": len(results) - len(failures),
        "issues_found": len(failures),
        "alert_channels": alert_channels,
        "failures": [
            {
                "category": f.category,
                "name": f.name,
                "url": f.url,
                "detail": f.detail,
            }
            for f in failures
        ],
    }
