"""Cloud-friendly Slickdeals newest-deals RSS monitor for live Pokemon TCG drops & pre-orders."""

from __future__ import annotations

import gzip
import hashlib
import html
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import (
    AUTHORIZED_RETAILERS,
    BLOCKED_MARKETPLACE_DOMAINS,
    RetailerSpec,
    Settings,
    extract_domain,
)
from .db import MonitorStore
from .evaluator import (
    CatalogItem,
    EvaluationResult,
    SightingInput,
    compute_fingerprint,
    evaluate_sighting,
    match_catalog_item,
)
from .formats import (
    POKEMON_CONTEXT_PATTERN,
    is_lottery,
    is_lottery_or_preorder,
    is_out_of_stock,
    slugify_sku,
)
from .notifier import send_sighting_alert

# Quoted phrase queries ensure Slickdeals returns genuine Pokemon TCG deals rather than unrelated items
SLICKDEALS_FEEDS: tuple[str, ...] = (
    "https://slickdeals.net/newsearch.php?q=%22pokemon+tcg%22&searcharea=deals&searchin=first&sort=newest&rss=1",
    "https://slickdeals.net/newsearch.php?q=%22pokemon%22+%22elite+trainer+box%22&searcharea=deals&searchin=first&sort=newest&rss=1",
    "https://slickdeals.net/newsearch.php?q=%22pokemon%22+%22booster%22&searcharea=deals&searchin=first&sort=newest&rss=1",
    "https://slickdeals.net/newsearch.php?q=%22pokemon%22+%22ultra+premium%22&searcharea=deals&searchin=first&sort=newest&rss=1",
    "https://slickdeals.net/newsearch.php?q=%22pokemon%22+%22invitation%22&searcharea=deals&searchin=first&sort=newest&rss=1",
    "https://slickdeals.net/newsearch.php?q=%22pokemon%22+%22drop%22&searcharea=deals&searchin=first&sort=newest&rss=1",
)

DEFAULT_RSS_MAX_AGE_HOURS = 48
DEFAULT_FEED_DELAY_SECONDS = 1.5

PRICE_PATTERN = re.compile(r"\$\s*(\d{1,4}(?:\.\d{2})?)")
URL_PATTERN = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
BLOCKED_RETAILER_TEXT_PATTERN = re.compile(
    r"\b(ebay|tcgplayer|stockx|mercari|whatnot|tiktok\s+shop|poshmark|offerup|aliexpress|temu|etsy)\b",
    re.IGNORECASE,
)

RETAILER_NAME_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pokemon_center", re.compile(r"\bpok[eé]mon\s+center\b", re.IGNORECASE)),
    ("best_buy", re.compile(r"\bbest\s*buy\b", re.IGNORECASE)),
    ("target", re.compile(r"\btarget\b", re.IGNORECASE)),
    ("amazon", re.compile(r"\bamazon\b", re.IGNORECASE)),
    ("gamestop", re.compile(r"\bgamestop\b", re.IGNORECASE)),
    ("walmart", re.compile(r"\bwalmart\b", re.IGNORECASE)),
    ("barnes_and_noble", re.compile(r"\b(barnes\s*&\s*noble|barnes\s+and\s+noble|b&n)\b", re.IGNORECASE)),
    ("costco", re.compile(r"\bcostco\b", re.IGNORECASE)),
    ("sams_club", re.compile(r"\bsam'?s\s+club\b", re.IGNORECASE)),
    (
        "tcg_specialist",
        re.compile(
            r"\b(gamenerdz|miniature\s+market|smoke\s+and\s+mirrors|safari\s+zone|"
            r"forge\s+and\s+fire|josh'?s\s+cards|collector'?s\s+cache|zulu'?s|blowout\s+cards|"
            r"dave\s*&\s*adam'?s)\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class RssDealItem:
    title: str
    link: str
    description: str
    pub_date_utc: datetime | None
    guid: str = ""


def _strip_html(raw: str) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_pub_date(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_rss_xml(xml_text: str) -> list[RssDealItem]:
    """Parse an RSS 2.0 XML feed string into RssDealItem objects."""
    root = ET.fromstring(xml_text)
    items: list[RssDealItem] = []
    for elem in root.findall(".//item"):
        title = _strip_html(elem.findtext("title") or "")
        link = (elem.findtext("link") or "").strip()
        description = _strip_html(elem.findtext("description") or "")
        guid = (elem.findtext("guid") or link or title).strip()
        pub_dt = _parse_pub_date(elem.findtext("pubDate"))
        if title:
            items.append(
                RssDealItem(
                    title=title,
                    link=link,
                    description=description,
                    pub_date_utc=pub_dt,
                    guid=guid,
                )
            )
    return items


def is_fresh_item(
    item: RssDealItem,
    max_age_hours: int = DEFAULT_RSS_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
) -> bool:
    """Enforce pubDate freshness window (default 48 hours)."""
    if item.pub_date_utc is None:
        return True
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now - item.pub_date_utc) <= timedelta(hours=max_age_hours)


def extract_price_usd(title: str, description: str = "") -> float | None:
    """Extract plausible sealed Pokemon TCG product price in USD (title preferred over body)."""
    for text in (title, description):
        matches = PRICE_PATTERN.findall(text or "")
        for m in matches:
            val = float(m)
            if 4.0 <= val <= 1500.0:
                return round(val, 2)
    return None


def detect_rss_retailer(title: str, description: str, link: str) -> tuple[RetailerSpec | None, str]:
    """Identify verified authorized retailer from RSS item text/links, rejecting blocked marketplaces."""
    combined = f"{title} {description}"
    if BLOCKED_RETAILER_TEXT_PATTERN.search(combined):
        return None, "Rejected: third-party marketplace or reseller mentioned in deal"

    # Check embedded URLs for blocked domains or authorized retailer domains
    for url in [link, *URL_PATTERN.findall(combined)]:
        domain = extract_domain(url)
        if not domain:
            continue
        for blocked in BLOCKED_MARKETPLACE_DOMAINS:
            if domain == blocked or domain.endswith(f".{blocked}"):
                return None, f"Rejected: blocked marketplace URL ({domain})"
        for spec in AUTHORIZED_RETAILERS.values():
            if any(domain == d or domain.endswith(f".{d}") for d in spec.domains):
                return spec, f"Matched retailer domain {domain}"

    for retailer_id, pattern in RETAILER_NAME_HINTS:
        if pattern.search(combined):
            spec = AUTHORIZED_RETAILERS.get(retailer_id)
            if spec is not None:
                return spec, f"Matched authorized retailer name ({spec.display_name})"

    return None, "Rejected: no verified authorized retailer identified in RSS item"


def evaluate_rss_deal(
    deal: RssDealItem,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
    max_age_hours: int = DEFAULT_RSS_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
) -> EvaluationResult:
    """Evaluate a single Slickdeals RSS item against freshness, OOS, retailer, format, and tiered caps."""
    if not is_fresh_item(deal, max_age_hours=max_age_hours, now_utc=now_utc):
        return EvaluationResult(accepted=False, reason=f"Rejected: RSS item older than {max_age_hours}h")

    combined = f"{deal.title} {deal.description}"
    if not POKEMON_CONTEXT_PATTERN.search(combined):
        return EvaluationResult(accepted=False, reason="Rejected: RSS item is not Pokemon TCG related")

    if is_out_of_stock(combined):
        return EvaluationResult(accepted=False, reason="Rejected: RSS item indicates out of stock / expired")

    retailer, retailer_reason = detect_rss_retailer(deal.title, deal.description, deal.link)
    if retailer is None:
        return EvaluationResult(accepted=False, reason=retailer_reason)

    lottery_deal = is_lottery(combined)
    is_preorder_or_lottery = is_lottery_or_preorder(combined)
    observed_price = extract_price_usd(deal.title, deal.description)

    if observed_price is not None:
        # Lotteries (Amazon Invite, Target Drop, Walmart+/Collector Con, etc.) require strict MSRP (<= MSRP)
        effective_benchmark = "msrp" if lottery_deal else benchmark
        direct_url = deal.link
        if extract_domain(direct_url) == "slickdeals.net":
            direct_url = ""
        sighting = SightingInput(
            title=deal.title,
            price_usd=observed_price,
            url=direct_url,
            retailer_id=retailer.retailer_id,
            seller_name=retailer.direct_seller_names[0],
            in_stock=True,
            is_preorder=is_preorder_or_lottery,
            source="slickdeals_rss",
            notes=deal.link,
        )
        result = evaluate_sighting(
            sighting,
            catalog,
            benchmark=effective_benchmark,
            allow_dynamic_fallback=True,
        )
        if result.accepted:
            final_label = "[LOTTERY @ MSRP]" if lottery_deal else result.price_label
            final_url = deal.link or result.deep_link
            return EvaluationResult(
                accepted=True,
                reason=result.reason,
                price_label=final_label,
                benchmark_used=result.benchmark_used,
                ceiling_usd=result.ceiling_usd,
                catalog_item=result.catalog_item,
                retailer=result.retailer,
                sighting=result.sighting,
                savings_vs_market_usd=result.savings_vs_market_usd,
                delta_vs_msrp_usd=result.delta_vs_msrp_usd,
                fingerprint=compute_fingerprint(
                    result.catalog_item.sku if result.catalog_item else "rss",
                    retailer.retailer_id,
                    observed_price,
                    final_url,
                ),
                deep_link=final_url,
            )
        return result

    # Catch Amazon/Target/Walmart lotteries & pre-orders even when the RSS title omits a dollar price
    if is_preorder_or_lottery:
        item, match_reason = match_catalog_item(deal.title, catalog, allow_dynamic_fallback=True)
        if item is None:
            item, match_reason = match_catalog_item(combined, catalog, allow_dynamic_fallback=True)
        if item is None and lottery_deal and re.search(r"\b(trading\s+card|tcg|pok[eé]mon)\b", combined, re.IGNORECASE):
            # Multi-set official retail drop event (e.g. Walmart Daily Drop / Target Drop Schedule)
            item = CatalogItem(
                sku=slugify_sku(deal.title, "etb"),
                set_code="DROP",
                set_name="Multi-Set Retail Drop Event",
                title=deal.title.strip(),
                product_type="etb",
                msrp_usd=49.99,
                market_price_usd=49.99,
                keywords=(),
                language="en",
                is_dynamic_fallback=True,
            )
        if item is None:
            return EvaluationResult(accepted=False, reason=match_reason, retailer=retailer)
        ceiling = item.msrp_usd if lottery_deal else item.tiered_ceiling_usd()
        label = "[LOTTERY @ MSRP — VERIFY]" if lottery_deal else "[PRE-ORDER — VERIFY MSRP]"
        sighting = SightingInput(
            title=deal.title,
            price_usd=item.msrp_usd,
            url=deal.link,
            retailer_id=retailer.retailer_id,
            seller_name=retailer.direct_seller_names[0],
            in_stock=True,
            is_preorder=True,
            source="slickdeals_rss",
            notes="Retail lottery / pre-order detected (confirm price is at MSRP at retailer)",
        )
        return EvaluationResult(
            accepted=True,
            reason=f"Accepted {label} at {retailer.display_name}",
            price_label=label,
            benchmark_used="msrp" if lottery_deal else benchmark,
            ceiling_usd=ceiling,
            catalog_item=item,
            retailer=retailer,
            sighting=sighting,
            savings_vs_market_usd=round(item.market_price_usd - item.msrp_usd, 2),
            delta_vs_msrp_usd=0.0,
            fingerprint=compute_fingerprint(item.sku, retailer.retailer_id, item.msrp_usd, deal.link or deal.guid),
            deep_link=deal.link,
        )

    return EvaluationResult(accepted=False, reason="Rejected: no price or pre-order/lottery signal in RSS item")


def _decode_http_body(resp) -> str:
    raw = resp.read()
    if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", errors="replace")


def fetch_rss_feed(url: str, timeout: int = 15) -> str:
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; pokemon-msrp-monitor/1.1; +human-in-the-loop)",
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            "Accept-Encoding": "gzip",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        return _decode_http_body(resp)


def fetch_rss_feed_conditional(
    url: str,
    etag: str = "",
    last_modified: str = "",
    timeout: int = 15,
) -> tuple[str | None, str, str]:
    """Fetch RSS feed with gzip + ETag/Last-Modified conditional GET (returns None on 304)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; pokemon-msrp-monitor/1.1; +human-in-the-loop)",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        "Accept-Encoding": "gzip",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            new_etag = (resp.headers.get("ETag") or "").strip()
            new_lm = (resp.headers.get("Last-Modified") or "").strip()
            return _decode_http_body(resp), new_etag, new_lm
    except HTTPError as exc:
        if exc.code == 304:
            return None, etag, last_modified
        raise


def poll_slickdeals_rss(
    settings: Settings,
    store: MonitorStore,
    feeds: tuple[str, ...] = SLICKDEALS_FEEDS,
    max_age_hours: int = DEFAULT_RSS_MAX_AGE_HOURS,
    feed_delay_seconds: float = DEFAULT_FEED_DELAY_SECONDS,
    fetcher=None,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Poll Slickdeals newest-deals RSS feeds politely with gzip + 304 conditional caching."""
    catalog = store.list_catalog()
    budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)

    feeds_checked = 0
    not_modified = 0
    items_parsed = 0
    fresh_items = 0
    matched = 0
    alerted = 0
    skipped_dedup = 0
    errors = 0
    seen_guids: set[str] = set()

    for idx, feed_url in enumerate(feeds):
        if idx > 0 and feed_delay_seconds > 0:
            time.sleep(feed_delay_seconds)
        try:
            if fetcher is not None:
                xml_text = fetcher(feed_url)
            else:
                key_hash = hashlib.sha256(feed_url.encode("utf-8")).hexdigest()[:12]
                prev_etag = store.get_meta(f"rss_etag_{key_hash}")
                prev_lm = store.get_meta(f"rss_lm_{key_hash}")
                xml_text, new_etag, new_lm = fetch_rss_feed_conditional(
                    feed_url, etag=prev_etag, last_modified=prev_lm
                )
                if new_etag and new_etag != prev_etag:
                    store.set_meta(f"rss_etag_{key_hash}", new_etag)
                if new_lm and new_lm != prev_lm:
                    store.set_meta(f"rss_lm_{key_hash}", new_lm)
                if xml_text is None:
                    feeds_checked += 1
                    not_modified += 1
                    continue
            deals = parse_rss_xml(xml_text)
            feeds_checked += 1
        except (HTTPError, URLError, ET.ParseError, OSError) as exc:
            errors += 1
            print(f"Warning: RSS feed fetch failed ({feed_url}): {exc}", file=sys.stderr)
            continue

        for deal in deals:
            items_parsed += 1
            if deal.guid in seen_guids:
                continue
            seen_guids.add(deal.guid)

            if not is_fresh_item(deal, max_age_hours=max_age_hours, now_utc=now_utc):
                continue
            fresh_items += 1

            result = evaluate_rss_deal(
                deal,
                catalog=catalog,
                benchmark=settings.price_benchmark,
                max_age_hours=max_age_hours,
                now_utc=now_utc,
            )
            if not result.accepted or result.catalog_item is None or result.retailer is None:
                continue

            matched += 1
            if store.is_duplicate_alert(result.fingerprint, dedup_hours=settings.dedup_hours, now_utc=now_utc):
                skipped_dedup += 1
                continue

            store.record_sighting(result, now_utc=now_utc)
            channels = send_sighting_alert(settings, result, budget)
            if channels:
                store.mark_alert_sent(
                    fingerprint=result.fingerprint,
                    sku=result.catalog_item.sku,
                    retailer_id=result.retailer.retailer_id,
                    price_usd=result.sighting.price_usd if result.sighting else result.catalog_item.msrp_usd,
                    price_label=result.price_label,
                    channels=channels,
                    now_utc=now_utc,
                )
                alerted += 1

    return {
        "feeds_checked": feeds_checked,
        "not_modified": not_modified,
        "items_parsed": items_parsed,
        "fresh_items": fresh_items,
        "matched": matched,
        "alerted": alerted,
        "skipped_dedup": skipped_dedup,
        "errors": errors,
    }
