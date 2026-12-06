"""Strict sealed English & Japanese filtering, catalog matching, and tiered MSRP/Market evaluation."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import quote_plus

from .config import (
    ALLOWED_PRODUCT_TYPES,
    DEFAULT_MAX_FOREIGN_SHIPPING_USD,
    LARGE_FORMAT_MSRP_ADDON_USD,
    LARGE_SEALED_TYPES,
    SMALL_FORMAT_MSRP_MULTIPLIER,
    SMALL_SEALED_TYPES,
    UPC_MSRP_ADDON_USD,
    UPC_SEALED_TYPES,
    RetailerSpec,
    match_authorized_retailer,
)

DISALLOWED_LANGUAGE_PATTERN = re.compile(
    r"\b(korean|kor|chinese|s-chinese|t-chinese|simplified chinese|"
    r"traditional chinese|french|german|spanish|italian|portuguese|thai|indonesian)\b",
    re.IGNORECASE,
)

JAPANESE_PATTERN = re.compile(r"\b(japanese|jpn|jp|sv2a|sv8a|pokemon\s+card\s+151\s+jp)\b", re.IGNORECASE)

UNSEALED_OR_EXCLUDED_PATTERN = re.compile(
    r"\b(opened|unsealed|resealed|empty box|box only|code card|single card|singles|"
    r"psa\s*\d+|bgs\s*\d+|cgc\s*\d+|graded|slab|loose pack|sleeves only|dice only|"
    r"half booster|18-pack|battle deck|build\s*&\s*battle)\b",
    re.IGNORECASE,
)

PC_ETB_PATTERN = re.compile(
    r"(pok[eé]mon\s+center.*\b(elite\s+trainer\s+box|etb)\b|\bpc\s+etb\b)",
    re.IGNORECASE,
)
ETB_PATTERN = re.compile(r"\b(elite\s+trainer\s+box|etb)\b", re.IGNORECASE)
UPC_PATTERN = re.compile(
    r"\b(ultra[\s-]+premium\s+collection|super[\s-]+premium\s+collection|upc|spc)\b",
    re.IGNORECASE,
)
BOOSTER_BOX_PATTERN = re.compile(
    r"\b(booster\s+display\s+box|booster\s+box|high\s+class\s+pack\s+box)\b",
    re.IGNORECASE,
)
BOOSTER_BUNDLE_PATTERN = re.compile(r"\bbooster\s+bundle\b", re.IGNORECASE)
MINI_TIN_PATTERN = re.compile(r"\bmini\s+tins?\b", re.IGNORECASE)
TIN_PATTERN = re.compile(r"\btins?\b", re.IGNORECASE)
BLISTER_PATTERN = re.compile(
    r"\b(blister|checklane|tech\s+sticker|3[\s-]?pack\s+(blister|collection))\b",
    re.IGNORECASE,
)
COLLECTION_BOX_PATTERN = re.compile(
    r"\b(collection\s+box|poster\s+collection|binder\s+collection|ex\s+box|v\s+box|special\s+collection)\b",
    re.IGNORECASE,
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

    @property
    def pricing_tier(self) -> str:
        if self.language == "ja":
            return "japanese_msrp"
        if self.product_type in UPC_SEALED_TYPES:
            return "upc"
        return "large" if self.product_type in LARGE_SEALED_TYPES else "small"

    def tiered_ceiling_usd(self) -> float:
        """Compute tiered price cap (never above Market Price):
        - Japanese sealed boxes: at/below Japanese MSRP (min(Market, MSRP))
        - English UPCs / SPCs: min(Market, MSRP + $25.00)
        - English large formats (ETB, PC ETB, 36-pack Booster Box): min(Market, MSRP + $15.00)
        - English small formats (Booster Bundle, Tin, Mini Tin, Blister, Collection Box): min(Market, MSRP * 1.10)
        """
        msrp = float(self.msrp_usd)
        market = float(self.market_price_usd)
        if self.language == "ja":
            return round(min(market, msrp), 2)
        if self.product_type in UPC_SEALED_TYPES:
            cap = round(msrp + UPC_MSRP_ADDON_USD, 2)
        elif self.product_type in LARGE_SEALED_TYPES:
            cap = round(msrp + LARGE_FORMAT_MSRP_ADDON_USD, 2)
        elif self.product_type in SMALL_SEALED_TYPES:
            cap = round(msrp * SMALL_FORMAT_MSRP_MULTIPLIER, 2)
        else:
            cap = round(msrp, 2)
        return round(min(market, cap), 2)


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
    shipping_usd: float = 0.0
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


def detect_language(title: str) -> str:
    if JAPANESE_PATTERN.search(title or ""):
        return "ja"
    return "en"


def detect_product_type(title: str) -> tuple[str | None, str]:
    """Classify sealed English or Japanese Pokemon TCG products."""
    cleaned = (title or "").strip()
    if not cleaned:
        return None, "Rejected: empty product title"

    if DISALLOWED_LANGUAGE_PATTERN.search(cleaned):
        return None, "Rejected: unsupported non-English/non-Japanese language detected"

    if UNSEALED_OR_EXCLUDED_PATTERN.search(cleaned):
        return None, "Rejected: excluded or non-sealed product category"

    lang = detect_language(cleaned)

    if PC_ETB_PATTERN.search(cleaned):
        return "pc_etb", "Matched Pokemon Center Elite Trainer Box (large)"

    if UPC_PATTERN.search(cleaned):
        return "upc", "Matched Ultra-Premium / Super-Premium Collection (large)"

    if ETB_PATTERN.search(cleaned):
        return "etb", "Matched Elite Trainer Box (large)"

    if BOOSTER_BOX_PATTERN.search(cleaned):
        pack_match = re.search(r"\b(\d+)\s*[- ]?\s*packs?\b", cleaned, re.IGNORECASE)
        if pack_match:
            packs = int(pack_match.group(1))
            if lang == "ja":
                if packs not in (10, 20, 30):
                    return None, f"Rejected: Japanese booster box has unexpected pack count ({packs})"
            elif packs != 36:
                return None, f"Rejected: English booster display box has {packs} packs (must be 36-pack)"
        return "booster_box", f"Matched Booster Display Box ({lang})"

    if BOOSTER_BUNDLE_PATTERN.search(cleaned):
        return "booster_bundle", "Matched Booster Bundle (small)"

    if MINI_TIN_PATTERN.search(cleaned):
        return "mini_tin", "Matched Mini Tin (small)"

    if BLISTER_PATTERN.search(cleaned):
        return "blister", "Matched Blister / Tech Sticker Pack (small)"

    if COLLECTION_BOX_PATTERN.search(cleaned):
        return "collection_box", "Matched Collection Box (small)"

    if TIN_PATTERN.search(cleaned):
        return "tin", "Matched Collector Tin (small)"

    return None, "Rejected: title does not match an allowed sealed English or Japanese Pokemon TCG format"


def match_catalog_item(
    title: str,
    catalog: list[CatalogItem],
    explicit_sku: str = "",
) -> tuple[CatalogItem | None, str]:
    """Match a sighting title or explicit SKU to a canonical catalog product."""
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

    detected_lang = detect_language(title)
    lower_title = title.lower()
    best_item: CatalogItem | None = None
    best_score = 0

    for item in catalog:
        if item.product_type != detected_type or item.language != detected_lang:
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

    if best_item is None:
        return None, f"Rejected: no canonical catalog set matched for {detected_lang}/{detected_type} title"

    return best_item, f"Matched canonical catalog item {best_item.sku}"


def compute_fingerprint(sku: str, retailer_id: str, price_usd: float, url: str) -> str:
    payload = f"{sku.lower()}|{retailer_id.lower()}|{price_usd:.2f}|{url.strip().lower()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def evaluate_sighting(
    sighting: SightingInput,
    catalog: list[CatalogItem],
    benchmark: str = "tiered",
    max_foreign_shipping_usd: float = DEFAULT_MAX_FOREIGN_SHIPPING_USD,
) -> EvaluationResult:
    """Evaluate a sighting for authorized retailer, sealed English/JP format, shipping, and tiered cap."""
    if not sighting.in_stock:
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
    shipping = round(max(0.0, float(sighting.shipping_usd)), 2)
    msrp = round(float(item.msrp_usd), 2)
    market = round(float(item.market_price_usd), 2)

    # Japanese cards: must be at/below JP MSRP and avoid high foreign shipping
    if item.language == "ja":
        ceiling = round(min(msrp, market), 2)
        if shipping > max_foreign_shipping_usd:
            return EvaluationResult(
                accepted=False,
                reason=(
                    f"Rejected: foreign shipping ${shipping:.2f} exceeds cap "
                    f"${max_foreign_shipping_usd:.2f} for Japanese sealed product"
                ),
                benchmark_used=norm_benchmark,
                ceiling_usd=ceiling,
                catalog_item=item,
                retailer=retailer,
                sighting=sighting,
            )
        if price > ceiling:
            return EvaluationResult(
                accepted=False,
                reason=(
                    f"Rejected: Japanese price ${price:.2f} exceeds Japanese MSRP ceiling "
                    f"${ceiling:.2f} (MSRP=${msrp:.2f}, Market=${market:.2f})"
                ),
                benchmark_used=norm_benchmark,
                ceiling_usd=ceiling,
                catalog_item=item,
                retailer=retailer,
                sighting=sighting,
            )
        landed = round(price + shipping, 2)
        if landed > market:
            return EvaluationResult(
                accepted=False,
                reason=f"Rejected: landed cost ${landed:.2f} (price + shipping) exceeds Market ${market:.2f}",
                benchmark_used=norm_benchmark,
                ceiling_usd=ceiling,
                catalog_item=item,
                retailer=retailer,
                sighting=sighting,
            )
        label = "[JP AT/BELOW MSRP]"
    else:
        if norm_benchmark == "msrp":
            ceiling = round(min(msrp, market), 2)
        elif norm_benchmark == "market":
            ceiling = market
        else:
            ceiling = item.tiered_ceiling_usd()

        if price > ceiling:
            if item.pricing_tier == "upc":
                tier_rule = f"min(Market=${market:.2f}, MSRP+${UPC_MSRP_ADDON_USD:.2f})"
            elif item.pricing_tier == "large":
                tier_rule = f"min(Market=${market:.2f}, MSRP+${LARGE_FORMAT_MSRP_ADDON_USD:.2f})"
            else:
                tier_rule = f"min(Market=${market:.2f}, MSRP*1.10)"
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
        savings_vs_market_usd=round(market - (price + shipping), 2),
        delta_vs_msrp_usd=round(price - msrp, 2),
        fingerprint=fingerprint,
        deep_link=deep_link,
    )
