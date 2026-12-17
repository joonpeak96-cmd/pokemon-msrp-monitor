"""Read-only Gmail IMAP relay for authorized retailers and restock alert services."""

from __future__ import annotations

import email
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from urllib.parse import quote_plus

from .config import (
    AUTHORIZED_RETAILERS,
    BLOCKED_MARKETPLACE_DOMAINS,
    RetailerSpec,
    Settings,
    extract_domain,
)
from .db import MonitorStore
from .evaluator import CatalogItem, match_catalog_item
from .formats import is_lottery, is_out_of_stock
from .notifier import send_imap_relay_alert

ALERT_SERVICE_SENDERS: dict[str, RetailerSpec] = {
    "trackalacker": RetailerSpec(
        retailer_id="trackalacker",
        display_name="TrackaLacker Alert",
        domains=("trackalacker.com",),
        direct_seller_names=("trackalacker", "trackalacker.com"),
        search_url_template="https://www.trackalacker.com/search?q={query}",
        has_marketplace=False,
    ),
    "nowinstock": RetailerSpec(
        retailer_id="nowinstock",
        display_name="NowInStock Alert",
        domains=("nowinstock.net",),
        direct_seller_names=("nowinstock", "nowinstock.net"),
        search_url_template="https://www.nowinstock.net/toys/pokemon/",
        has_marketplace=False,
    ),
    "hotstock": RetailerSpec(
        retailer_id="hotstock",
        display_name="HotStock Alert",
        domains=("hotstock.io",),
        direct_seller_names=("hotstock", "hotstock.io"),
        search_url_template="https://www.hotstock.io/us/search?q={query}",
        has_marketplace=False,
    ),
    "restockradar": RetailerSpec(
        retailer_id="restockradar",
        display_name="RestockRadar Alert",
        domains=("restockradarapp.com", "restockradar.com"),
        direct_seller_names=("restockradar",),
        search_url_template="https://restockradarapp.com/",
        has_marketplace=False,
    ),
    "page_monitor": RetailerSpec(
        retailer_id="page_monitor",
        display_name="Page Monitor Alert",
        domains=("distill.io", "visualping.io"),
        direct_seller_names=("distill", "visualping"),
        search_url_template="https://www.pokemoncenter.com/search/{query}",
        has_marketplace=False,
    ),
}

RESTOCK_KEYWORDS = re.compile(
    r"\b(back\s+in\s+stock|in\s+stock|restock|invitation|invite[\s-]?only|invite\s+request|"
    r"request\s+an?\s+invite|now\s+available|pre[\s-]?order|available\s+now|order\s+now|"
    r"limited\s+drop|queue\s+open|virtual\s+queue|lottery|raffle|drawing|ballot|"
    r"early\s+access|collector\s+con|target\s+circle\s+drop|target\s+drop|alert|drop\s+live|stock\s+alert)\b",
    re.IGNORECASE,
)

URL_PATTERN = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
PRICE_PATTERN = re.compile(r"\$\s*(\d{1,4}(?:\.\d{2})?)")


@dataclass(frozen=True)
class ParsedRelayCandidate:
    message_id: str
    sender: str
    subject: str
    retailer: RetailerSpec
    catalog_item: CatalogItem
    observed_price: float | None
    price_label: str
    deep_link: str
    snippet: str


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_text_body(msg: Message) -> str:
    if msg.is_multipart():
        texts: list[str] = []
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    text = payload.decode(charset, errors="replace")
                    if ctype == "text/html":
                        text = re.sub(r"<[^>]+>", " ", text)
                    texts.append(text)
        return "\n".join(texts)
    payload = msg.get_payload(decode=True)
    if payload:
        return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
    return ""


def match_sender_retailer(sender: str) -> RetailerSpec | None:
    """Match sender domain against authorized retailers (incl. pokemon.com) and trusted alert services."""
    domain = extract_domain(sender)
    if not domain:
        return None
    for spec in AUTHORIZED_RETAILERS.values():
        if any(domain == d or domain.endswith(f".{d}") for d in spec.domains):
            return spec
    for spec in ALERT_SERVICE_SENDERS.values():
        if any(domain == d or domain.endswith(f".{d}") for d in spec.domains):
            return spec
    return None


def _extract_best_link(combined: str, sender_spec: RetailerSpec) -> str:
    urls = URL_PATTERN.findall(combined)
    # Prefer direct authorized-retailer links first (skipping blocked marketplace domains)
    for url in urls:
        url_domain = extract_domain(url)
        if not url_domain:
            continue
        if any(url_domain == b or url_domain.endswith(f".{b}") for b in BLOCKED_MARKETPLACE_DOMAINS):
            continue
        for spec in AUTHORIZED_RETAILERS.values():
            if any(url_domain == d or url_domain.endswith(f".{d}") for d in spec.domains):
                return url.rstrip(".,;)")
    # Fallback to sender domain link (e.g., trackalacker.com / nowinstock.net / hotstock.io)
    for url in urls:
        url_domain = extract_domain(url)
        if any(url_domain == d or url_domain.endswith(f".{d}") for d in sender_spec.domains):
            return url.rstrip(".,;)")
    return ""


def parse_restock_email(
    msg: Message,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
) -> ParsedRelayCandidate | None:
    """Inspect an email from authorized retailers or TrackaLacker/NowInStock/HotStock/pokemon.com."""
    message_id = (msg.get("Message-ID") or "").strip()
    sender = _decode_mime_header(msg.get("From"))
    subject = _decode_mime_header(msg.get("Subject"))

    retailer = match_sender_retailer(sender)
    if retailer is None:
        return None

    body = _extract_text_body(msg)
    combined = f"{subject}\n{body}"
    if is_out_of_stock(subject):
        return None
    if not RESTOCK_KEYWORDS.search(combined):
        return None

    # Try canonical catalog first, then dynamic fallback MSRP for newly announced sets
    item, _ = match_catalog_item(subject, catalog, allow_dynamic_fallback=False)
    if item is None:
        item, _ = match_catalog_item(combined, catalog, allow_dynamic_fallback=False)
    if item is None:
        item, _ = match_catalog_item(subject, catalog, allow_dynamic_fallback=True)
    if item is None:
        item, _ = match_catalog_item(combined, catalog, allow_dynamic_fallback=True)
    if item is None:
        return None

    observed_price: float | None = None
    for match_str in PRICE_PATTERN.findall(combined):
        candidate_price = float(match_str)
        if 4.0 <= candidate_price <= 2000.0:
            observed_price = round(candidate_price, 2)
            break

    lottery_email = is_lottery(combined)
    if observed_price is not None:
        if lottery_email or benchmark == "msrp":
            ceiling = round(min(item.msrp_usd, item.market_price_usd), 2) if not item.is_dynamic_fallback else item.msrp_usd
        elif benchmark == "market":
            ceiling = round(item.market_price_usd, 2)
        else:
            ceiling = item.tiered_ceiling_usd()

        if observed_price > ceiling:
            return None
        if lottery_email:
            price_label = "[LOTTERY @ MSRP]"
        else:
            price_label = "[AT/BELOW MSRP]" if observed_price <= item.msrp_usd else "[WITHIN CAP & <= MARKET]"
    else:
        price_label = "[LOTTERY — VERIFY MSRP]" if lottery_email else "[RESTOCK/INVITE RELAY]"

    deep_link = _extract_best_link(combined, retailer)
    if not deep_link:
        deep_link = retailer.search_url_template.format(query=quote_plus(item.title))

    snippet = re.sub(r"\s+", " ", body).strip()[:300]
    fallback_id = message_id or f"{sender}|{subject}"
    return ParsedRelayCandidate(
        message_id=fallback_id,
        sender=sender,
        subject=subject,
        retailer=retailer,
        catalog_item=item,
        observed_price=observed_price,
        price_label=price_label,
        deep_link=deep_link,
        snippet=snippet,
    )


def _parse_uid_fetch_pairs(fetched: list) -> list[tuple[int, bytes]]:
    """Extract (uid, raw_bytes) pairs from an imap.uid('fetch', ...) response."""
    pairs: list[tuple[int, bytes]] = []
    for entry in fetched or []:
        if not isinstance(entry, tuple) or len(entry) < 2:
            continue
        meta_bytes, payload_bytes = entry[0], entry[1]
        if not isinstance(meta_bytes, (bytes, bytearray)) or not isinstance(payload_bytes, (bytes, bytearray)):
            continue
        m = re.search(rb"UID\s+(\d+)", meta_bytes)
        if m:
            pairs.append((int(m.group(1)), bytes(payload_bytes)))
    return pairs


def poll_gmail_imap_readonly(settings: Settings, store: MonitorStore) -> dict[str, int]:
    """Read-only Gmail IMAP poller using UID high-water tracking & header-first pre-filtering.

    Downloads lightweight headers in batches and only fetches full message bodies for
    new emails from authorized retailers or trusted alert services (10x-20x faster).
    """
    if not (settings.email_address and settings.imap_password):
        return {"scanned": 0, "headers_checked": 0, "bodies_fetched": 0, "relayed": 0, "skipped": 0}

    catalog = store.list_catalog()
    lookback_hours = max(48, settings.imap_lookback_hours)
    since_date = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%d-%b-%Y")
    scanned = 0
    headers_checked = 0
    bodies_fetched = 0
    relayed = 0
    skipped = 0

    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as imap:
        imap.login(settings.email_address, settings.imap_password)
        # Strictly read-only mailbox selection: never marks read or mutates messages
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Failed to open Gmail INBOX in read-only mode")

        _, uidval_resp = imap.response("UIDVALIDITY")
        uidvalidity = (
            uidval_resp[0].decode("ascii", errors="ignore").strip()
            if uidval_resp and uidval_resp[0]
            else ""
        )

        # Search all UIDs SINCE last 2 days (not UNSEEN-only)
        status, data = imap.uid("search", None, f'(SINCE "{since_date}")')
        if status != "OK" or not data or not data[0]:
            return {"scanned": 0, "headers_checked": 0, "bodies_fetched": 0, "relayed": 0, "skipped": 0}

        all_uids = sorted(int(u) for u in data[0].split() if u.isdigit())
        if not all_uids:
            return {"scanned": 0, "headers_checked": 0, "bodies_fetched": 0, "relayed": 0, "skipped": 0}

        prev_uidvalidity = store.get_meta("imap_uidvalidity")
        prev_last_uid_raw = store.get_meta("imap_last_uid")
        prev_last_uid = int(prev_last_uid_raw) if (prev_uidvalidity == uidvalidity and prev_last_uid_raw.isdigit()) else 0

        if prev_last_uid > 0:
            target_uids = [u for u in all_uids if u > prev_last_uid][-150:]
        else:
            target_uids = all_uids[-150:]

        if not target_uids:
            return {"scanned": 0, "headers_checked": 0, "bodies_fetched": 0, "relayed": 0, "skipped": 0}

        candidate_uids: list[tuple[int, str, str, str]] = []
        # Phase 1: Batched header-only fetch (tiny payload, no bodies/attachments)
        for idx in range(0, len(target_uids), 50):
            batch = target_uids[idx : idx + 50]
            uid_set = ",".join(str(u) for u in batch)
            fetch_status, fetched = imap.uid(
                "fetch", uid_set, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])"
            )
            if fetch_status != "OK" or not fetched:
                continue
            for uid, hdr_bytes in _parse_uid_fetch_pairs(fetched):
                headers_checked += 1
                hdr_msg = email.message_from_bytes(hdr_bytes)
                msg_id = (hdr_msg.get("Message-ID") or f"uid-{uid}").strip()
                if store.is_imap_processed(msg_id):
                    skipped += 1
                    continue
                sender = _decode_mime_header(hdr_msg.get("From"))
                subject = _decode_mime_header(hdr_msg.get("Subject"))
                if match_sender_retailer(sender) is None:
                    skipped += 1
                    continue
                candidate_uids.append((uid, msg_id, sender, subject))

        budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)

        # Phase 2: Fetch full message bodies ONLY for matched authorized-retailer/alert senders
        for uid, msg_id, sender, subject in candidate_uids:
            fetch_status, fetched = imap.uid("fetch", str(uid), "(BODY.PEEK[])")
            pairs = _parse_uid_fetch_pairs(fetched) if fetch_status == "OK" else []
            if not pairs:
                continue
            bodies_fetched += 1
            scanned += 1
            msg = email.message_from_bytes(pairs[0][1])

            candidate = parse_restock_email(msg, catalog, benchmark=settings.price_benchmark)
            if candidate is None:
                store.mark_imap_processed(
                    message_id=msg_id,
                    subject=subject,
                    sender=sender,
                    relayed=False,
                )
                continue

            send_imap_relay_alert(
                settings=settings,
                subject_line=candidate.subject,
                sender=candidate.sender,
                retailer_name=candidate.retailer.display_name,
                matched_title=candidate.catalog_item.title,
                msrp_usd=candidate.catalog_item.msrp_usd,
                market_price_usd=candidate.catalog_item.market_price_usd,
                observed_price=candidate.observed_price,
                price_label=candidate.price_label,
                deep_link=candidate.deep_link,
                snippet=candidate.snippet,
                budget=budget,
            )
            store.mark_imap_processed(
                message_id=msg_id,
                subject=candidate.subject,
                sender=candidate.sender,
                matched_sku=candidate.catalog_item.sku,
                relayed=True,
            )
            relayed += 1

        max_seen_uid = max(target_uids)
        if uidvalidity:
            store.set_meta("imap_uidvalidity", uidvalidity)
        store.set_meta("imap_last_uid", str(max_seen_uid))

    return {
        "scanned": scanned,
        "headers_checked": headers_checked,
        "bodies_fetched": bodies_fetched,
        "relayed": relayed,
        "skipped": skipped,
    }
