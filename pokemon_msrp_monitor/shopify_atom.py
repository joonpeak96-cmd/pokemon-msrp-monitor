"""Authorized TCG specialist Shopify Atom feed monitor (zero-dependency stdlib)."""

from __future__ import annotations

import gzip
import hashlib
import html
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .config import Settings
from .db import MonitorStore
from .evaluator import CatalogItem, EvaluationResult, SightingInput, evaluate_sighting
from .formats import POKEMON_CONTEXT_PATTERN, is_lottery_or_preorder, is_out_of_stock
from .notifier import send_sighting_alert

ATOM_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "s": "http://jadedpixel.com/-/spec/shopify",
}

SPECIALIST_ATOM_FEEDS: tuple[tuple[str, str], ...] = (
    ("Smoke and Mirrors Hobby", "https://www.smokeandmirrorshobby.com/collections/pokemon-in-stock.atom"),
    ("Smoke and Mirrors Hobby", "https://www.smokeandmirrorshobby.com/collections/pokemon.atom"),
    ("Zulu's Board Game Cafe", "https://zulusgames.com/collections/pokemon.atom"),
    ("Josh's Cards", "https://joshscards.com/collections/pokemon.atom"),
    ("Safari Zone Collectibles", "https://safari-zone.com/collections/pokemon.atom"),
    ("Double Infinity Gaming", "https://doubleinfinitygaming.com/collections/pokemon.atom"),
)

DEFAULT_ATOM_MAX_AGE_HOURS = 48
DEFAULT_ATOM_DELAY_SECONDS = 1.5


@dataclass(frozen=True)
class SpecialistAtomItem:
    store_name: str
    title: str
    link: str
    summary: str
    price_usd: float
    updated_utc: datetime | None
    entry_id: str = ""


def _strip_html(raw: str) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_shopify_atom_xml(xml_text: str, store_name: str) -> list[SpecialistAtomItem]:
    """Parse a Shopify collection Atom feed into SpecialistAtomItem entries."""
    root = ET.fromstring(xml_text)
    items: list[SpecialistAtomItem] = []
    for entry in root.findall("a:entry", ATOM_NS):
        title = _strip_html(entry.findtext("a:title", "", ATOM_NS))
        summary = _strip_html(entry.findtext("a:summary", "", ATOM_NS))
        entry_id = (entry.findtext("a:id", "", ATOM_NS) or "").strip()
        updated = _parse_iso_dt(entry.findtext("a:updated", "", ATOM_NS))

        link = ""
        link_elem = entry.find("a:link", ATOM_NS)
        if link_elem is not None:
            link = (link_elem.attrib.get("href") or "").strip()

        # Pick lowest positive variant price from Shopify <s:variant><s:price>
        prices: list[float] = []
        for variant in entry.findall("s:variant", ATOM_NS):
            p_raw = (variant.findtext("s:price", "", ATOM_NS) or "").strip()
            try:
                p_val = float(p_raw)
            except ValueError:
                continue
            if p_val > 0:
                prices.append(round(p_val, 2))
        if not prices:
            continue

        if title and link:
            items.append(
                SpecialistAtomItem(
                    store_name=store_name,
                    title=title,
                    link=link,
                    summary=summary,
                    price_usd=min(prices),
                    updated_utc=updated,
                    entry_id=entry_id or link,
                )
            )
    return items


def evaluate_specialist_item(
    item: SpecialistAtomItem,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
    max_age_hours: int = DEFAULT_ATOM_MAX_AGE_HOURS,
    now_utc: datetime | None = None,
) -> EvaluationResult:
    """Evaluate a verified TCG specialist Atom entry against freshness, OOS, format, and tiered caps."""
    if item.updated_utc is not None:
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if (now - item.updated_utc) > timedelta(hours=max_age_hours):
            return EvaluationResult(accepted=False, reason=f"Rejected: Atom entry older than {max_age_hours}h")

    combined = f"{item.title} {item.summary}"
    if not POKEMON_CONTEXT_PATTERN.search(combined):
        return EvaluationResult(accepted=False, reason="Rejected: entry is not Pokemon TCG related")

    if is_out_of_stock(combined):
        return EvaluationResult(accepted=False, reason="Rejected: entry indicates out of stock")

    sighting = SightingInput(
        title=item.title,
        price_usd=item.price_usd,
        url=item.link,
        retailer_id="tcg_specialist",
        seller_name=item.store_name,
        is_third_party=False,
        in_stock=True,
        is_preorder=is_lottery_or_preorder(combined),
        source="shopify_atom",
        notes=item.store_name,
    )
    return evaluate_sighting(
        sighting,
        catalog,
        benchmark=benchmark,
        allow_dynamic_fallback=True,
    )


def _decode_atom_body(resp) -> str:
    raw = resp.read()
    if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw.decode("utf-8", errors="replace")


def fetch_atom_feed(url: str, timeout: int = 15) -> str:
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; pokemon-msrp-monitor/1.1; +human-in-the-loop)",
            "Accept": "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
            "Accept-Encoding": "gzip",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        return _decode_atom_body(resp)


def fetch_atom_feed_conditional(
    url: str,
    etag: str = "",
    last_modified: str = "",
    timeout: int = 15,
) -> tuple[str | None, str, str]:
    """Fetch Shopify Atom feed with gzip + ETag/Last-Modified conditional GET (None on 304)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; pokemon-msrp-monitor/1.1; +human-in-the-loop)",
        "Accept": "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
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
            return _decode_atom_body(resp), new_etag, new_lm
    except HTTPError as exc:
        if exc.code == 304:
            return None, etag, last_modified
        raise


def poll_specialist_atom_feeds(
    settings: Settings,
    store: MonitorStore,
    feeds: tuple[tuple[str, str], ...] = SPECIALIST_ATOM_FEEDS,
    max_age_hours: int = DEFAULT_ATOM_MAX_AGE_HOURS,
    feed_delay_seconds: float = DEFAULT_ATOM_DELAY_SECONDS,
    fetcher=None,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Poll verified authorized TCG specialist Shopify Atom feeds concurrently per host."""
    catalog = store.list_catalog()
    budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)

    # Read cached conditional headers on main thread (SQLite connection is main-thread owned)
    cached_headers: dict[str, tuple[str, str, str]] = {}
    if fetcher is None:
        for _, feed_url in feeds:
            key_hash = hashlib.sha256(feed_url.encode("utf-8")).hexdigest()[:12]
            cached_headers[feed_url] = (
                key_hash,
                store.get_meta(f"atom_etag_{key_hash}"),
                store.get_meta(f"atom_lm_{key_hash}"),
            )

    # Group by hostname so distinct stores run in parallel while same-host feeds stay polite
    by_host: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for store_name, feed_url in feeds:
        host = (urlparse(feed_url).hostname or store_name).lower()
        by_host[host].append((store_name, feed_url))

    def _fetch_host_group(group: list[tuple[str, str]]) -> list[tuple[str, str, str | None, str, str, Exception | None]]:
        out: list[tuple[str, str, str | None, str, str, Exception | None]] = []
        for idx, (s_name, f_url) in enumerate(group):
            if idx > 0 and feed_delay_seconds > 0:
                time.sleep(feed_delay_seconds)
            try:
                if fetcher is not None:
                    out.append((s_name, f_url, fetcher(f_url), "", "", None))
                else:
                    _, prev_etag, prev_lm = cached_headers[f_url]
                    xml_text, new_etag, new_lm = fetch_atom_feed_conditional(
                        f_url, etag=prev_etag, last_modified=prev_lm
                    )
                    out.append((s_name, f_url, xml_text, new_etag, new_lm, None))
            except (HTTPError, URLError, OSError) as exc:
                out.append((s_name, f_url, None, "", "", exc))
        return out

    fetched_results: list[tuple[str, str, str | None, str, str, Exception | None]] = []
    if len(by_host) <= 1 or fetcher is not None:
        for group in by_host.values():
            fetched_results.extend(_fetch_host_group(group))
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(by_host))) as pool:
            for group_res in pool.map(_fetch_host_group, by_host.values()):
                fetched_results.extend(group_res)

    feeds_checked = 0
    not_modified = 0
    items_parsed = 0
    matched = 0
    alerted = 0
    skipped_dedup = 0
    errors = 0
    seen_ids: set[str] = set()

    for store_name, feed_url, xml_text, new_etag, new_lm, exc in fetched_results:
        if exc is not None:
            errors += 1
            print(f"Warning: Specialist Atom feed failed ({feed_url}): {exc}", file=sys.stderr)
            continue

        if fetcher is None and feed_url in cached_headers:
            key_hash, prev_etag, prev_lm = cached_headers[feed_url]
            if new_etag and new_etag != prev_etag:
                store.set_meta(f"atom_etag_{key_hash}", new_etag)
            if new_lm and new_lm != prev_lm:
                store.set_meta(f"atom_lm_{key_hash}", new_lm)

        if xml_text is None:
            feeds_checked += 1
            not_modified += 1
            continue

        try:
            entries = parse_shopify_atom_xml(xml_text, store_name=store_name)
            feeds_checked += 1
        except ET.ParseError as parse_exc:
            errors += 1
            print(f"Warning: Specialist Atom XML parse failed ({feed_url}): {parse_exc}", file=sys.stderr)
            continue

        for entry in entries:
            items_parsed += 1
            if entry.entry_id in seen_ids:
                continue
            seen_ids.add(entry.entry_id)

            result = evaluate_specialist_item(
                entry,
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
                    price_usd=entry.price_usd,
                    price_label=result.price_label,
                    channels=channels,
                    now_utc=now_utc,
                )
                alerted += 1

    return {
        "feeds_checked": feeds_checked,
        "not_modified": not_modified,
        "items_parsed": items_parsed,
        "matched": matched,
        "alerted": alerted,
        "skipped_dedup": skipped_dedup,
        "errors": errors,
    }
