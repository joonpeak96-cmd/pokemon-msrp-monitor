"""Discord channel command intake (!add / !price / !budget / !rules) and rules poster (stdlib only)."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import ALLOWED_PRODUCT_TYPES, Settings
from .db import MonitorStore
from .notifier import _post_discord_webhook

DISCORD_API_BASE = "https://discord.com/api/v10"


def _discord_bot_request(
    method: str,
    path: str,
    bot_token: str,
    payload: dict | None = None,
    timeout: int = 15,
) -> object:
    url = f"{DISCORD_API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": "pokemon-msrp-monitor/1.0 (+human-in-the-loop)",
        },
        method=method,
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def build_rules_embed_payload(catalog_count: int, weekly_cap_usd: float) -> dict:
    """Build the formatted Discord Server Rules & Commands card for pokemon-msrp-monitor."""
    return {
        "username": "Pokemon MSRP Monitor",
        "embeds": [
            {
                "title": "🎴 Pokemon MSRP Monitor — Bot Rules & Commands",
                "color": 0xF1C40F,
                "description": (
                    "**Strictly Human-in-the-Loop:** Alerts, pre-filled direct links, weekly budget tracking, "
                    "RSS/Atom monitoring, and read-only IMAP relays only — **no auto-checkout, no botting, and no CAPTCHA bypass**."
                ),
                "fields": [
                    {
                        "name": "📦 Sealed English Formats & Tiered Price Caps (Never Above Market)",
                        "value": (
                            "• **Large Sealed** (`ETB`, `Pokemon Center ETB`, `UPC`, `36-Pack Booster Box`): `<= min(Market Price, MSRP + $15.00)`\n"
                            "• **Small Sealed** (`6-Pack Booster Bundle`, `Tin`, `Mini Tin`, `3-Pack Blister`, `Collection Box`): `<= min(Market Price, MSRP * 1.10)`\n"
                            "• **Retail Lotteries** (Amazon Invite, Target Drop, Walmart+/Collector Con): **strictly `<= MSRP`**\n"
                            "• **Excluded:** Japanese/non-English, singles, graded slabs, binders/sleeves, opened/resealed items"
                        ),
                        "inline": False,
                    },
                    {
                        "name": "🏪 Verified Sources, Budget & Daily Audit",
                        "value": (
                            f"• **Catalog:** `{catalog_count}` tracked SKUs + dynamic fallback MSRP for newly announced sets\n"
                            "• **Authorized Retailers Only:** Pokemon Center, Target, Best Buy, Amazon (direct), Walmart (direct), GameStop, Barnes & Noble, Costco, Sam's Club & verified TCG specialists (rejects eBay, TCGplayer, StockX, Mercari, Whatnot & 3P resellers)\n"
                            f"• **Live Feeds:** 6 quoted Slickdeals RSS feeds, 6 TCG specialist Shopify Atom feeds (with ETag/gzip), Best Buy API (optional), and fast UID-tracked Gmail IMAP (`TrackaLacker`, `NowInStock`, `HotStock`, `pokemon.com`)\n"
                            f"• **Weekly Budget Cap:** `${weekly_cap_usd:,.2f}/week` (separating in-stock vs pending pre-orders) + **Daily 7:00 AM ET** link/feed audit"
                        ),
                        "inline": False,
                    },
                    {
                        "name": "💬 Discord Commands (Active once Bot Token + Channel ID are set)",
                        "value": (
                            "• `!price <sku> <market_usd>` — Update editable market reference price\n"
                            "• `!add <sku> | <Set Name> | <type> | <msrp> | <market>` — Add a sealed SKU\n"
                            "• `!budget` — Show current weekly spend vs cap | `!rules` — Repost these rules"
                        ),
                        "inline": False,
                    },
                ],
                "footer": {"text": "100% Free on GitHub Actions • Zero Local Resources • Monthly Keep-Alive Enabled"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def post_rules_to_discord(settings: Settings, catalog_count: int) -> bool:
    if not settings.discord_webhook_url:
        return False
    return _post_discord_webhook(
        settings.discord_webhook_url,
        build_rules_embed_payload(catalog_count, settings.weekly_budget_usd),
    )


def apply_discord_messages(
    messages: list[dict],
    prices_path: Path,
    store: MonitorStore,
    weekly_cap_usd: float = 1000.0,
    allowed_user_ids: tuple[str, ...] = (),
) -> tuple[bool, list[str]]:
    """Process Discord commands (!price, !add, !budget, !rules) oldest-first."""
    raw = json.loads(prices_path.read_text(encoding="utf-8"))
    products: list[dict] = list(raw.get("products", []))
    changed = False
    replies: list[str] = []

    for msg in sorted(messages, key=lambda m: int(m.get("id", "0"))):
        author = msg.get("author") or {}
        if author.get("bot"):
            continue
        author_id = str(author.get("id") or "")
        if allowed_user_ids and author_id not in allowed_user_ids:
            continue

        content = str(msg.get("content") or "").strip()
        lower = content.lower()

        if lower.startswith("!price "):
            parts = content.split()
            if len(parts) != 3:
                replies.append("⚠️ Usage: `!price <sku> <market_price_usd>`")
                continue
            target_sku = parts[1].strip().lower()
            try:
                new_price = round(float(parts[2].lstrip("$")), 2)
            except ValueError:
                replies.append(f"⚠️ Invalid price `{parts[2]}`.")
                continue
            updated = False
            for prod in products:
                if str(prod.get("sku", "")).lower() == target_sku:
                    prod["market_price_usd"] = new_price
                    updated = True
                    changed = True
                    replies.append(f"✅ Updated `{prod['sku']}` market price to **${new_price:.2f}**.")
                    break
            if not updated:
                replies.append(f"⚠️ SKU `{target_sku}` not found in `config/market_prices.json`.")

        elif lower.startswith("!add "):
            cols = [c.strip() for c in content[5:].split("|")]
            if len(cols) < 5:
                replies.append("⚠️ Usage: `!add <sku> | <Set Name> | <etb|pc_etb|upc|booster_box|booster_bundle|tin|mini_tin|blister|collection_box> | <msrp> | <market>`")
                continue
            sku, set_name, ptype = cols[0].lower(), cols[1], cols[2].lower()
            if ptype not in ALLOWED_PRODUCT_TYPES:
                replies.append(f"⚠️ Unsupported type `{ptype}`.")
                continue
            try:
                msrp = round(float(cols[3].lstrip("$")), 2)
                market = round(float(cols[4].lstrip("$")), 2)
            except ValueError:
                replies.append("⚠️ MSRP and Market price must be numbers.")
                continue
            if any(str(p.get("sku", "")).lower() == sku for p in products):
                replies.append(f"ℹ️ SKU `{sku}` already exists.")
                continue
            products.append(
                {
                    "sku": sku,
                    "set_code": "CUSTOM",
                    "set_name": set_name,
                    "title": f"Pokemon TCG: {set_name} {ALLOWED_PRODUCT_TYPES[ptype]}",
                    "product_type": ptype,
                    "language": "en",
                    "msrp_usd": msrp,
                    "market_price_usd": market,
                    "keywords": [set_name.lower(), ALLOWED_PRODUCT_TYPES[ptype].lower()],
                }
            )
            changed = True
            replies.append(f"✅ Added `{sku}` (**{set_name}**, `{ptype}`, MSRP `${msrp:.2f}`, Market `${market:.2f}`).")

        elif lower == "!budget":
            st = store.get_weekly_budget_status(weekly_cap_usd=weekly_cap_usd)
            replies.append(
                f"💰 Weekly Budget: In-stock `${st.in_stock_spent_usd:.2f}` | "
                f"Pre-orders `${st.pending_preorder_usd:.2f}` | "
                f"Remaining `${st.remaining_total_usd:.2f}` / `${st.weekly_cap_usd:.2f}`"
            )

        elif lower in ("!rules", "!help"):
            replies.append("__POST_RULES__")

    if changed:
        raw["products"] = products
        prices_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    return changed, replies


def poll_discord_commands(settings: Settings, store: MonitorStore) -> dict[str, object]:
    """Poll Discord channel via official REST API when DISCORD_BOT_TOKEN & channel ID are configured."""
    if not (settings.discord_bot_token and settings.discord_channel_id):
        return {
            "skipped": True,
            "reason": "DISCORD_BOT_TOKEN or POKEMON_DISCORD_CHANNEL_ID not configured",
            "checked": 0,
            "config_changed": False,
            "replies_sent": 0,
        }

    last_id = store.get_meta("discord_last_message_id")
    query = f"?after={last_id}&limit=50" if last_id else "?limit=20"
    try:
        raw_msgs = _discord_bot_request(
            "GET",
            f"/channels/{settings.discord_channel_id}/messages{query}",
            settings.discord_bot_token,
        )
    except (HTTPError, URLError, OSError, ValueError) as exc:
        print(f"Warning: Discord intake poll failed: {exc}", file=sys.stderr)
        return {"skipped": False, "checked": 0, "config_changed": False, "replies_sent": 0, "errors": 1}

    messages = raw_msgs if isinstance(raw_msgs, list) else []
    if not messages:
        return {"skipped": False, "checked": 0, "config_changed": False, "replies_sent": 0}

    newest_id = str(max(int(m.get("id", "0")) for m in messages))
    if not last_id:
        store.set_meta("discord_last_message_id", newest_id)
        return {
            "skipped": False,
            "seeded_cursor": newest_id,
            "checked": len(messages),
            "config_changed": False,
            "replies_sent": 0,
        }

    changed, replies = apply_discord_messages(
        messages,
        prices_path=settings.prices_path,
        store=store,
        weekly_cap_usd=settings.weekly_budget_usd,
        allowed_user_ids=settings.discord_allowed_user_ids,
    )
    store.set_meta("discord_last_message_id", newest_id)

    replies_sent = 0
    for reply in replies:
        if reply == "__POST_RULES__":
            if post_rules_to_discord(settings, len(store.list_catalog())):
                replies_sent += 1
        else:
            try:
                _discord_bot_request(
                    "POST",
                    f"/channels/{settings.discord_channel_id}/messages",
                    settings.discord_bot_token,
                    payload={"content": reply[:1900]},
                )
                replies_sent += 1
            except (HTTPError, URLError, OSError):
                if settings.discord_webhook_url:
                    _post_discord_webhook(settings.discord_webhook_url, {"content": reply[:1900]})
                    replies_sent += 1

    return {
        "skipped": False,
        "checked": len(messages),
        "config_changed": changed,
        "replies_sent": replies_sent,
    }
