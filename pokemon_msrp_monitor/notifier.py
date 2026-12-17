"""Human-in-the-loop Discord Webhook and Gmail SMTP notifiers (stdlib only)."""

from __future__ import annotations

import json
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import ALLOWED_PRODUCT_TYPES, Settings
from .db import WeeklyBudgetStatus
from .evaluator import EvaluationResult


def _post_discord_webhook(webhook_url: str, payload: dict, timeout: int = 15, max_retries: int = 2) -> bool:
    if not webhook_url:
        return False
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(max_retries + 1):
        req = Request(
            webhook_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "pokemon-msrp-monitor/1.1 (+human-in-the-loop)",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait_s = min(5.0, max(0.5, float(retry_after))) if retry_after else 1.5 * (attempt + 1)
                except ValueError:
                    wait_s = 1.5 * (attempt + 1)
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"Discord webhook delivery failed: {exc}") from exc
        except URLError as exc:
            if attempt < max_retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Discord webhook delivery failed: {exc}") from exc
    return False


def _deliver_dual_channel(settings: Settings, discord_payload: dict, subject: str, body_text: str) -> list[str]:
    """Deliver to Discord and Gmail SMTP independently so one channel error never blocks the other."""
    channels: list[str] = []
    if settings.discord_webhook_url:
        try:
            if _post_discord_webhook(settings.discord_webhook_url, discord_payload):
                channels.append("discord")
        except Exception as exc:
            print(f"Warning: Discord notification failed: {exc}", file=sys.stderr)
    if settings.email_address and settings.imap_password:
        try:
            if _send_gmail_smtp(settings, subject, body_text):
                channels.append("gmail_smtp")
        except Exception as exc:
            print(f"Warning: Gmail SMTP notification failed: {exc}", file=sys.stderr)
    return channels


def _send_gmail_smtp(
    settings: Settings,
    subject: str,
    body_text: str,
    timeout: int = 20,
) -> bool:
    if not (settings.email_address and settings.imap_password and settings.alert_email_to):
        return False
    msg = EmailMessage()
    msg["From"] = settings.email_address
    msg["To"] = settings.alert_email_to
    msg["Subject"] = subject
    msg.set_content(body_text)

    with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=timeout) as smtp:
        smtp.login(settings.email_address, settings.imap_password)
        smtp.send_message(msg)
    return True


def build_sighting_alert_messages(
    result: EvaluationResult,
    budget: WeeklyBudgetStatus,
) -> tuple[str, str, dict]:
    """Create (subject, plain_text_body, discord_payload) for an accepted sighting."""
    assert result.catalog_item is not None
    assert result.retailer is not None
    assert result.sighting is not None

    item = result.catalog_item
    retailer = result.retailer
    sighting = result.sighting
    type_label = ALLOWED_PRODUCT_TYPES.get(item.product_type, item.product_type)
    stock_tag = "PRE-ORDER" if sighting.is_preorder else "IN STOCK"
    budget_note = (
        f"Fits weekly cap (${budget.remaining_total_usd:.2f} remaining)"
        if budget.can_afford(sighting.price_usd)
        else f"EXCEEDS weekly cap (${budget.remaining_total_usd:.2f} remaining of ${budget.weekly_cap_usd:.2f})"
    )

    subject = (
        f"{result.price_label} [{stock_tag}] {item.title} — "
        f"${sighting.price_usd:.2f} at {retailer.display_name}"
    )

    pct_below_market = (
        round((result.savings_vs_market_usd / item.market_price_usd) * 100.0, 1)
        if item.market_price_usd > 0 and result.savings_vs_market_usd > 0
        else 0.0
    )
    savings_note = (
        f"${result.savings_vs_market_usd:.2f} ({pct_below_market:.0f}% below market)"
        if pct_below_market > 0
        else f"${result.savings_vs_market_usd:.2f}"
    )

    body = "\n".join(
        [
            f"Human-in-the-Loop Pokemon TCG Alert ({result.price_label})",
            "=" * 60,
            f"Product:      {item.title}",
            f"Category:     {type_label} ({item.set_name})",
            f"Retailer:     {retailer.display_name} ({stock_tag})",
            f"Observed:     ${sighting.price_usd:.2f} (ceiling: ${result.ceiling_usd:.2f})",
            f"Official MSRP:${item.msrp_usd:.2f} (delta: {result.delta_vs_msrp_usd:+.2f})",
            f"Market Ref:   ${item.market_price_usd:.2f} (savings: {savings_note})",
            f"Direct Link:  {result.deep_link}",
            "",
            "Weekly Budget Cap ($1,000/wk):",
            f"  In-Stock Spent:    ${budget.in_stock_spent_usd:.2f}",
            f"  Pending Pre-Orders:${budget.pending_preorder_usd:.2f}",
            f"  Combined Committed:${budget.combined_committed_usd:.2f} / ${budget.weekly_cap_usd:.2f}",
            f"  Status:            {budget_note}",
            "",
            "Action: Open the direct link above and complete checkout manually.",
        ]
    )

    is_urgent = result.price_label.startswith("[AT/BELOW MSRP") or result.price_label.startswith("[LOTTERY")
    color = 0x2ECC71 if is_urgent else 0x3498DB
    discord_payload: dict = {
        "username": "Pokemon MSRP Monitor",
        "embeds": [
            {
                "title": f"{result.price_label} {item.title}",
                "url": result.deep_link,
                "color": color,
                "description": (
                    f"**{retailer.display_name}** ({stock_tag}) — **${sighting.price_usd:.2f}**"
                    + (f" (`{pct_below_market:.0f}% below market`)" if pct_below_market >= 5 else "")
                    + "\nHuman-in-the-loop alert: click link to review and buy manually."
                ),
                "fields": [
                    {"name": "Product Type", "value": type_label, "inline": True},
                    {"name": "Official MSRP", "value": f"${item.msrp_usd:.2f} ({result.delta_vs_msrp_usd:+.2f})", "inline": True},
                    {"name": "Market Reference", "value": f"${item.market_price_usd:.2f}", "inline": True},
                    {
                        "name": "Weekly Budget",
                        "value": (
                            f"In-stock: `${budget.in_stock_spent_usd:.2f}` | "
                            f"Pre-orders: `${budget.pending_preorder_usd:.2f}` | "
                            f"Remaining: `${budget.remaining_total_usd:.2f}`"
                        ),
                        "inline": False,
                    },
                ],
                "footer": {"text": f"SKU: {item.sku} | Source: {sighting.source} | Cap: ${result.ceiling_usd:.2f}"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    if is_urgent:
        discord_payload["content"] = (
            f"@here 🎴 **{result.price_label}** {item.title} — **${sighting.price_usd:.2f}** at **{retailer.display_name}**!"
        )
    return subject, body, discord_payload


def send_sighting_alert(
    settings: Settings,
    result: EvaluationResult,
    budget: WeeklyBudgetStatus,
) -> list[str]:
    subject, body, discord_payload = build_sighting_alert_messages(result, budget)
    return _deliver_dual_channel(settings, discord_payload, subject, body)


def send_imap_relay_alert(
    settings: Settings,
    subject_line: str,
    sender: str,
    retailer_name: str,
    matched_title: str,
    msrp_usd: float,
    market_price_usd: float,
    observed_price: float | None,
    price_label: str,
    deep_link: str,
    snippet: str,
    budget: WeeklyBudgetStatus,
) -> list[str]:
    price_line = (
        f"${observed_price:.2f} ({price_label})"
        if observed_price is not None
        else f"Check email/link ({price_label})"
    )
    alert_subject = f"{price_label} [EMAIL RELAY] {matched_title} — {retailer_name}"
    body = "\n".join(
        [
            "Read-Only Gmail IMAP Restock / Invite Relay",
            "=" * 60,
            f"Retailer:       {retailer_name}",
            f"Product Match:  {matched_title}",
            f"Price Signal:   {price_line}",
            f"Official MSRP:  ${msrp_usd:.2f} | Market Ref: ${market_price_usd:.2f}",
            f"Original Email: {subject_line}",
            f"From:           {sender}",
            f"Direct Link:    {deep_link}",
            "",
            f"Weekly Budget Remaining: ${budget.remaining_total_usd:.2f} "
            f"(In-stock: ${budget.in_stock_spent_usd:.2f}, Pre-orders: ${budget.pending_preorder_usd:.2f})",
            "",
            f"Excerpt: {snippet[:300]}",
        ]
    )
    discord_payload = {
        "username": "Pokemon MSRP Monitor",
        "embeds": [
            {
                "title": f"{price_label} Email Relay: {matched_title}",
                "url": deep_link,
                "color": 0xF1C40F,
                "description": f"**{retailer_name}** restock/invite email detected.\nSubject: `{subject_line}`",
                "fields": [
                    {"name": "Price Signal", "value": price_line, "inline": True},
                    {"name": "MSRP / Market", "value": f"${msrp_usd:.2f} / ${market_price_usd:.2f}", "inline": True},
                    {
                        "name": "Weekly Remaining",
                        "value": f"${budget.remaining_total_usd:.2f} / ${budget.weekly_cap_usd:.2f}",
                        "inline": True,
                    },
                ],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    return _deliver_dual_channel(settings, discord_payload, alert_subject, body)


def send_link_audit_alert(
    settings: Settings,
    failures: list[object],
    total_checked: int,
) -> list[str]:
    """Alert Discord + Gmail when the daily Pokemon feed/link audit finds broken feeds or URLs."""
    subject = f"[POKEMON LINK AUDIT ALERT] {len(failures)}/{total_checked} feed(s)/link(s) need attention"
    lines = [
        "Daily Pokemon Monitor Feed & Link Audit — Issues Detected",
        "=" * 60,
        f"Checked: {total_checked} | Failed: {len(failures)}",
        "",
    ]
    embed_fields: list[dict] = []
    for f in failures:
        name = getattr(f, "name", "Unknown")
        category = getattr(f, "category", "")
        detail = getattr(f, "detail", "")
        url = getattr(f, "url", "")
        lines.append(f"- [{category}] {name}: {detail} ({url})")
        embed_fields.append({"name": f"{name} ({category})", "value": f"{detail}\n{url}"[:1000], "inline": False})

    body = "\n".join(lines)
    discord_payload = {
        "username": "Pokemon MSRP Monitor",
        "embeds": [
            {
                "title": f"[LINK AUDIT ALERT] {len(failures)} Pokemon feed(s)/link(s) failing",
                "color": 0xE67E22,
                "description": "The daily Pokemon monitor audit detected broken RSS/Atom feeds or links:",
                "fields": embed_fields[:10],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    return _deliver_dual_channel(settings, discord_payload, subject, body)


def send_test_alert(settings: Settings, budget: WeeklyBudgetStatus, catalog_count: int) -> list[str]:
    """Send a live verification alert to Discord and Gmail SMTP."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = "[TEST ALERT] pokemon-msrp-monitor live workflow check"
    body = "\n".join(
        [
            "pokemon-msrp-monitor — Live Human-in-the-Loop Alert Test",
            "=" * 60,
            f"Timestamp:        {now_iso}",
            f"Price Benchmark:  {settings.price_benchmark.upper()}",
            f"Catalog SKUs:     {catalog_count} sealed English SKUs (large + small tiered caps)",
            f"Weekly Cap:       ${budget.weekly_cap_usd:.2f}",
            f"  In-Stock Spent: ${budget.in_stock_spent_usd:.2f}",
            f"  Pre-Orders:     ${budget.pending_preorder_usd:.2f}",
            f"  Remaining:      ${budget.remaining_total_usd:.2f}",
            "",
            "Status: Discord webhook & Gmail SMTP alerting pipeline is operational.",
        ]
    )
    discord_payload = {
        "username": "Pokemon MSRP Monitor",
        "embeds": [
            {
                "title": "[TEST ALERT] pokemon-msrp-monitor is live",
                "color": 0x2ECC71,
                "description": (
                    "Manual `workflow_dispatch` test alert succeeded.\n"
                    "Mode: strictly human-in-the-loop (alerts, pre-filled links, read-only IMAP relay)."
                ),
                "fields": [
                    {"name": "Benchmark", "value": settings.price_benchmark.upper(), "inline": True},
                    {"name": "Catalog SKUs", "value": str(catalog_count), "inline": True},
                    {
                        "name": "Weekly Budget",
                        "value": f"${budget.remaining_total_usd:.2f} remaining of ${budget.weekly_cap_usd:.2f}",
                        "inline": False,
                    },
                ],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }

    return _deliver_dual_channel(settings, discord_payload, subject, body)
