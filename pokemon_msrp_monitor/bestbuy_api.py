"""Official Best Buy Products API monitor for live sealed English Pokemon TCG drops."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .config import Settings
from .db import MonitorStore
from .evaluator import CatalogItem, EvaluationResult, SightingInput, evaluate_sighting
from .notifier import send_sighting_alert

BESTBUY_PRODUCTS_API_BASE = "https://api.bestbuy.com/v1/products"
BESTBUY_QUERY_FILTER = "((search=pokemon&search=tcg)&(onlineAvailability=true|orderable=PreOrder))"
BESTBUY_SHOW_FIELDS = (
    "sku,name,salePrice,regularPrice,onlineAvailability,orderable,url,condition,marketplace"
)


def build_bestbuy_api_url(api_key: str, page_size: int = 50, page: int = 1) -> str:
    params = urlencode(
        {
            "apiKey": api_key,
            "format": "json",
            "pageSize": page_size,
            "page": page,
            "show": BESTBUY_SHOW_FIELDS,
        }
    )
    return f"{BESTBUY_PRODUCTS_API_BASE}{BESTBUY_QUERY_FILTER}?{params}"


def fetch_bestbuy_products(api_key: str, page_size: int = 50, timeout: int = 20) -> list[dict]:
    url = build_bestbuy_api_url(api_key=api_key, page_size=page_size)
    req = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "pokemon-msrp-monitor/1.0 (+human-in-the-loop)",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    return list(payload.get("products", []))


def evaluate_bestbuy_product(
    product: dict,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
) -> EvaluationResult:
    """Evaluate a single Best Buy Products API JSON entry."""
    if product.get("marketplace") is True:
        return EvaluationResult(accepted=False, reason="Rejected: Best Buy third-party marketplace listing")

    condition = str(product.get("condition") or "New").strip().lower()
    if condition and condition != "new":
        return EvaluationResult(accepted=False, reason=f"Rejected: non-new condition ({condition})")

    orderable = str(product.get("orderable") or "").strip().lower()
    online_avail = bool(product.get("onlineAvailability"))
    is_preorder = orderable == "preorder"
    if not online_avail and not is_preorder:
        return EvaluationResult(accepted=False, reason="Rejected: not available online or for pre-order")

    name = str(product.get("name") or "").strip()
    sale_price = product.get("salePrice")
    reg_price = product.get("regularPrice")
    price = float(sale_price if sale_price is not None else (reg_price or 0.0))
    url = str(product.get("url") or "").strip()
    bb_sku = str(product.get("sku") or "").strip()

    sighting = SightingInput(
        title=name,
        price_usd=price,
        url=url or f"https://www.bestbuy.com/site/searchpage.jsp?st={bb_sku}",
        retailer_id="best_buy",
        seller_name="Best Buy",
        is_third_party=False,
        in_stock=True,
        is_preorder=is_preorder,
        source="bestbuy_api",
        notes=f"Best Buy SKU {bb_sku}" if bb_sku else "",
    )
    return evaluate_sighting(
        sighting,
        catalog,
        benchmark=benchmark,
        allow_dynamic_fallback=True,
    )


def poll_bestbuy_api(
    settings: Settings,
    store: MonitorStore,
    fetcher=fetch_bestbuy_products,
    now_utc: datetime | None = None,
) -> dict[str, object]:
    """Poll Best Buy's official Products API when BESTBUY_API_KEY is set; skip cleanly when unset."""
    if not settings.bestbuy_api_key:
        return {
            "skipped": True,
            "reason": "BESTBUY_API_KEY not configured",
            "checked": 0,
            "matched": 0,
            "alerted": 0,
            "skipped_dedup": 0,
            "errors": 0,
        }

    catalog = store.list_catalog()
    budget = store.get_weekly_budget_status(weekly_cap_usd=settings.weekly_budget_usd)

    try:
        products = fetcher(settings.bestbuy_api_key)
    except (HTTPError, URLError, ValueError, OSError) as exc:
        print(f"Warning: Best Buy Products API request failed: {exc}", file=sys.stderr)
        return {
            "skipped": False,
            "checked": 0,
            "matched": 0,
            "alerted": 0,
            "skipped_dedup": 0,
            "errors": 1,
        }

    checked = 0
    matched = 0
    alerted = 0
    skipped_dedup = 0

    for prod in products:
        checked += 1
        result = evaluate_bestbuy_product(prod, catalog=catalog, benchmark=settings.price_benchmark)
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
        "skipped": False,
        "checked": checked,
        "matched": matched,
        "alerted": alerted,
        "skipped_dedup": skipped_dedup,
        "errors": 0,
    }
