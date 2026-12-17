"""Sealed English catalog matching, dynamic fallback MSRP, and tiered MSRP/Market evaluation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

from .config import RetailerSpec, match_authorized_retailer
from .formats import (
    ALLOWED_PRODUCT_TYPES,
    LARGE_FORMAT_MSRP_ADDON_USD,
    LARGE_SEALED_TYPES,
    compute_tiered_ceiling,
    detect_sealed_english_format,
    is_out_of_stock,
    slugify_sku,
)


@dataclass(frozen=True)
class CatalogItem:
    sku: str
    set_code: str
    set_name: str
    title: str
    product_type: str
    msrp_usd: float
    market_price_usd: float
    keywords: tuple[str, ...]
    language: str = "en"
    is_dynamic_fallback: bool = False

    @property
    def pricing_tier(self) -> str:
        return "large" if self.product_type in LARGE_SEALED_TYPES else "small"

    def tiered_ceiling_usd(self) -> float:
        """Compute tiered price cap (never above Market Price when known):
        - Large sealed formats (ETB, PC ETB, UPC, 36-pack Booster Display Box): min(Market Price, MSRP + $15.00)
        - Smaller sealed formats (Booster Bundle, Tin, Mini Tin, 3-Pack Blister, Collection Box): min(Market Price, MSRP * 1.10)
        """
        market = None if self.is_dynamic_fallback else self.market_price_usd
        return compute_tiered_ceiling(self.product_type, self.msrp_usd, market)


@dataclass(frozen=True)
class SightingInput:
    title: str
    price_usd: float
    url: str
    retailer_id: str = ""
    seller_name: str = ""
    is_third_party: bool = False
    sku: str = ""
    in_stock: bool = True
    is_preorder: bool = False
    source: str = "manual"
    notes: str = ""


@dataclass(frozen=True)
class EvaluationResult:
    accepted: bool
    reason: str
    price_label: str = ""
    benchmark_used: str = ""
    ceiling_usd: float = 0.0
    catalog_item: CatalogItem | None = None
    retailer: RetailerSpec | None = None
    sighting: SightingInput | None = None
    savings_vs_market_usd: float = 0.0
    delta_vs_msrp_usd: float = 0.0
    fingerprint: str = ""
    deep_link: str = ""


def detect_product_type(title: str) -> tuple[str | None, str]:
    """Classify sealed English Pokemon TCG product type via shared formats.py."""
    detected, reason = detect_sealed_english_format(title)
    if detected is None:
        return None, reason
    return detected.product_type, reason


def build_dynamic_fallback_item(title: str) -> tuple[CatalogItem | None, str]:
    """Create a dynamic fallback CatalogItem for newly announced English sets not yet in catalog."""
    detected, reason = detect_sealed_english_format(title)
    if detected is None:
        return None, reason
    ceiling = compute_tiered_ceiling(detected.product_type, detected.fallback_msrp_usd, None)
    item = CatalogItem(
        sku=slugify_sku(title, detected.product_type),
        set_code="NEW",
        set_name="Newly Announced / Dynamic Set",
        title=title.strip(),
        product_type=detected.product_type,
        msrp_usd=detected.fallback_msrp_usd,
        market_price_usd=ceiling,
        keywords=(),
        language="en",
        is_dynamic_fallback=True,
    )
    return item, f"Dynamic fallback MSRP (${detected.fallback_msrp_usd:.2f}) for {detected.display_name}"


def match_catalog_item(
    title: str,
    catalog: list[CatalogItem],
    explicit_sku: str = "",
    allow_dynamic_fallback: bool = False,
) -> tuple[CatalogItem | None, str]:
    """Match a sighting title or explicit SKU to a canonical English catalog product (or dynamic fallback)."""
    if explicit_sku:
        sku_lower = explicit_sku.strip().lower()
        for item in catalog:
            if item.sku.lower() == sku_lower:
                detected, reason = detect_product_type(title or item.title)
                if detected is None:
                    return None, reason
                if detected != item.product_type:
                    return (
                        None,
                        f"Rejected: title product type ({detected}) mismatches SKU {item.sku} ({item.product_type})",
                    )
                return item, f"Matched SKU {item.sku}"
        return None, f"Rejected: unknown SKU {explicit_sku!r}"

    detected_type, reason = detect_product_type(title)
    if detected_type is None:
        return None, reason

    lower_title = title.lower()
    best_item: CatalogItem | None = None
    best_score = 0

    for item in catalog:
        if item.language != "en" or item.product_type != detected_type:
            continue
        score = 0
        set_core = item.set_name.split(":")[-1].strip().lower()
        set_matched = False
        if set_core and set_core in lower_title:
            score += 5
            set_matched = True
        if item.keywords and item.keywords[0].lower() in lower_title:
            score += 4
            set_matched = True
        if not set_matched:
            continue
        for kw in item.keywords[1:]:
            if kw.lower() in lower_title:
                score += 2
        if score > best_score:
            best_score = score
            best_item = item

    if best_item is not None:
        return best_item, f"Matched canonical catalog item {best_item.sku}"

    if allow_dynamic_fallback:
        return build_dynamic_fallback_item(title)

    return None, f"Rejected: no canonical catalog set matched for {detected_type} title"


_TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "mc_", "ref", "tag", "aff", "sdsrc")


def normalize_url_for_fingerprint(url: str) -> str:
    """Strip volatile tracking query params so cross-feed duplicates hash identically."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned.lower()
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(p) for p in _TRACKING_QUERY_PREFIXES)
    ]
    kept_params.sort()
    normalized = urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path.rstrip("/") or "/",
            "",
            urlencode(kept_params),
            "",
        )
    )
    return normalized


def compute_fingerprint(sku: str, retailer_id: str, price_usd: float, url: str) -> str:
    norm_url = normalize_url_for_fingerprint(url)
    payload = f"{sku.lower()}|{retailer_id.lower()}|{price_usd:.2f}|{norm_url}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def evaluate_sighting(
    sighting: SightingInput,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
    allow_dynamic_fallback: bool = True,
) -> EvaluationResult:
    """Evaluate a sighting for OOS status, authorized retailer, sealed English format, and tiered cap."""
    if not sighting.in_stock or is_out_of_stock(f"{sighting.title} {sighting.notes}"):
        return EvaluationResult(accepted=False, reason="Rejected: item is out of stock", sighting=sighting)

    if sighting.price_usd <= 0:
        return EvaluationResult(accepted=False, reason="Rejected: price must be greater than $0", sighting=sighting)

    retailer, retailer_reason = match_authorized_retailer(
        retailer_id=sighting.retailer_id,
        url=sighting.url,
        seller_name=sighting.seller_name,
        is_third_party=sighting.is_third_party,
    )
    if retailer is None:
        return EvaluationResult(accepted=False, reason=retailer_reason, sighting=sighting)

    item, catalog_reason = match_catalog_item(
        title=sighting.title,
        catalog=catalog,
        explicit_sku=sighting.sku,
        allow_dynamic_fallback=allow_dynamic_fallback,
    )
    if item is None:
        return EvaluationResult(accepted=False, reason=catalog_reason, retailer=retailer, sighting=sighting)

    if item.product_type not in ALLOWED_PRODUCT_TYPES:
        return EvaluationResult(
            accepted=False,
            reason=f"Rejected: product type {item.product_type!r} not allowed",
            catalog_item=item,
            retailer=retailer,
            sighting=sighting,
        )

    norm_benchmark = benchmark.strip().lower()
    if norm_benchmark not in ("tiered", "msrp", "market"):
        norm_benchmark = "tiered"

    price = round(float(sighting.price_usd), 2)
    msrp = round(float(item.msrp_usd), 2)
    market = round(float(item.market_price_usd), 2)

    if norm_benchmark == "msrp":
        ceiling = round(min(msrp, market), 2) if not item.is_dynamic_fallback else msrp
    elif norm_benchmark == "market":
        ceiling = market
    else:
        ceiling = item.tiered_ceiling_usd()

    if price > ceiling:
        tier_rule = (
            f"min(Market=${market:.2f}, MSRP+${LARGE_FORMAT_MSRP_ADDON_USD:.2f})"
            if item.pricing_tier == "large"
            else f"min(Market=${market:.2f}, MSRP*1.10)"
        )
        return EvaluationResult(
            accepted=False,
            reason=(
                f"Rejected: ${price:.2f} exceeds {norm_benchmark.upper()} ceiling "
                f"${ceiling:.2f} ({tier_rule}; MSRP=${msrp:.2f}, Market=${market:.2f})"
            ),
            benchmark_used=norm_benchmark,
            ceiling_usd=ceiling,
            catalog_item=item,
            retailer=retailer,
            sighting=sighting,
            savings_vs_market_usd=round(market - price, 2),
            delta_vs_msrp_usd=round(price - msrp, 2),
        )

    label = "[AT/BELOW MSRP]" if price <= msrp else "[WITHIN CAP & <= MARKET]"
    deep_link = sighting.url.strip() or retailer.search_url_template.format(query=quote_plus(item.title))
    fingerprint = compute_fingerprint(item.sku, retailer.retailer_id, price, deep_link)

    return EvaluationResult(
        accepted=True,
        reason=f"Accepted {label} at {retailer.display_name} (ceiling=${ceiling:.2f})",
        price_label=label,
        benchmark_used=norm_benchmark,
        ceiling_usd=ceiling,
        catalog_item=item,
        retailer=retailer,
        sighting=sighting,
        savings_vs_market_usd=round(market - price, 2),
        delta_vs_msrp_usd=round(price - msrp, 2),
        fingerprint=fingerprint,
        deep_link=deep_link,
    )
