"""Read-only Gmail IMAP relay for authorized Pokemon TCG restock & invite emails."""

from __future__ import annotations

import email
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from urllib.parse import quote_plus

from .config import AUTHORIZED_RETAILERS, RetailerSpec, Settings, extract_domain
from .db import MonitorStore
from .evaluator import CatalogItem, match_catalog_item
from .notifier import send_imap_relay_alert

RESTOCK_KEYWORDS = re.compile(
    r"\b(back\s+in\s+stock|restock|invitation|invite\s+request|now\s+available|"
    r"pre[\s-]?order|available\s+now|order\s+now|limited\s+drop|queue\s+open)\b",
    re.IGNORECASE,
)

URL_PATTERN = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
PRICE_PATTERN = re.compile(r"\$\s*(\d{2,4}(?:\.\d{2})?)")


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
    """Match an email sender domain strictly against verified authorized retailers."""
    domain = extract_domain(sender)
    if not domain:
        return None
    for spec in AUTHORIZED_RETAILERS.values():
        if any(domain == d or domain.endswith(f".{d}") for d in spec.domains):
            return spec
    return None


def parse_restock_email(
    msg: Message,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
) -> ParsedRelayCandidate | None:
    """Inspect a single email message and return a ParsedRelayCandidate if it matches rules."""
    message_id = (msg.get("Message-ID") or "").strip()
    sender = _decode_mime_header(msg.get("From"))
    subject = _decode_mime_header(msg.get("Subject"))

    retailer = match_sender_retailer(sender)
    if retailer is None:
        return None

    body = _extract_text_body(msg)
    combined = f"{subject}\n{body}"
    if not RESTOCK_KEYWORDS.search(combined):
        return None

    # Prefer matching on subject first, then combined text
    item, _ = match_catalog_item(subject, catalog)
    if item is None:
        item, _ = match_catalog_item(combined, catalog)
    if item is None:
        return None

    observed_price: float | None = None
    price_match = PRICE_PATTERN.search(combined)
    if price_match:
        candidate_price = float(price_match.group(1))
        if 20.0 <= candidate_price <= 2000.0:
            observed_price = round(candidate_price, 2)

    if observed_price is not None:
        if benchmark == "msrp":
            ceiling = round(min(item.msrp_usd, item.market_price_usd), 2)
        elif benchmark == "market":
            ceiling = round(item.market_price_usd, 2)
        else:
            ceiling = item.tiered_ceiling_usd()

        if observed_price > ceiling:
            return None
        price_label = "[AT/BELOW MSRP]" if observed_price <= item.msrp_usd else "[WITHIN CAP & <= MARKET]"
    else:
        price_label = "[RESTOCK/INVITE RELAY]"

    deep_link = ""
    for url in URL_PATTERN.findall(combined):
        url_domain = extract_domain(url)
        if any(url_domain == d or url_domain.endswith(f".{d}") for d in retailer.domains):
            deep_link = url.rstrip(".,;)")
            break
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


def poll_gmail_imap_readonly(settings: Settings, store: MonitorStore) -> dict[str, int]:
    """Connect read-only to Gmail IMAP and relay qualifying restock/invite emails."""
    if not (settings.email_address and settings.imap_password):
        return {"scanned": 0, "relayed": 0, "skipped": 0}

    catalog = store.list_catalog()
    since_date = (datetime.now(timezone.utc) - timedelta(hours=settings.imap_lookback_hours)).strftime("%d-%b-%Y")
    scanned = 0
    relayed = 0
    skipped = 0

    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as imap:
        imap.login(settings.email_address, settings.imap_password)
        # Strictly read-only mailbox selection: never marks read or mutates messages
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Failed to open Gmail INBOX in read-only mode")

        status, data = imap.search(None, f'(SINCE "{since_date}")')
        if status != "OK" or not data or not data[0]:
            return {"scanned": 0, "relayed": 0, "skipped": 0}

        msg_nums = data[0].split()[-100:]
        budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)

        for num in msg_nums:
            fetch_status, fetched = imap.fetch(num, "(BODY.PEEK[])")
            if fetch_status != "OK" or not fetched or not isinstance(fetched[0], tuple):
                continue
            raw_bytes = fetched[0][1]
            msg = email.message_from_bytes(raw_bytes)
            scanned += 1

            msg_id = (msg.get("Message-ID") or f"uid-{num.decode()}").strip()
            if store.is_imap_processed(msg_id):
                skipped += 1
                continue

            candidate = parse_restock_email(msg, catalog, benchmark=settings.price_benchmark)
            if candidate is None:
                store.mark_imap_processed(
                    message_id=msg_id,
                    subject=_decode_mime_header(msg.get("Subject")),
                    sender=_decode_mime_header(msg.get("From")),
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

    return {"scanned": scanned, "relayed": relayed, "skipped": skipped}
