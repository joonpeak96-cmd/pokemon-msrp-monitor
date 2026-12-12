"""Shared sealed English Pokemon TCG format detection, OOS filtering, and dynamic fallback MSRP."""

from __future__ import annotations

import re
from dataclasses import dataclass

LARGE_SEALED_TYPES: frozenset[str] = frozenset({"etb", "pc_etb", "upc", "booster_box"})
SMALL_SEALED_TYPES: frozenset[str] = frozenset(
    {"booster_bundle", "tin", "mini_tin", "blister", "collection_box"}
)

LARGE_FORMAT_MSRP_ADDON_USD = 15.00
SMALL_FORMAT_MSRP_MULTIPLIER = 1.10

ALLOWED_PRODUCT_TYPES: dict[str, str] = {
    "etb": "Elite Trainer Box",
    "pc_etb": "Pokemon Center Elite Trainer Box",
    "upc": "Ultra-Premium / Super-Premium Collection",
    "booster_box": "36-Pack Booster Display Box",
    "booster_bundle": "Booster Bundle (6-Pack)",
    "tin": "Collector Tin",
    "mini_tin": "Mini Tin",
    "blister": "3-Pack Blister",
    "collection_box": "Collection Box",
}

# Dynamic fallback official MSRPs for newly announced English sets not yet in catalog JSON
FALLBACK_MSRP_USD: dict[str, float] = {
    "etb": 49.99,
    "pc_etb": 59.99,
    "upc": 119.99,
    "booster_box": 161.64,
    "booster_bundle": 26.94,
    "tin": 24.99,
    "mini_tin": 9.99,
    "blister": 13.99,
    "collection_box": 21.99,
}

NON_ENGLISH_PATTERN = re.compile(
    r"\b(japanese|jpn|jp|korean|kor|chinese|s-chinese|t-chinese|simplified\s+chinese|"
    r"traditional\s+chinese|french|german|spanish|italian|portuguese|thai|indonesian)\b",
    re.IGNORECASE,
)

EXCLUDED_PRODUCT_PATTERN = re.compile(
    r"\b(opened|unsealed|resealed|empty\s+box|box\s+only|code\s+card|single\s+card|singles|"
    r"psa\s*\d+|bgs\s*\d+|cgc\s*\d+|sgc\s*\d+|graded|slab|loose\s+pack|sleeves|card\s+sleeves|"
    r"deck\s+sleeves|penny\s+sleeves|toploader|top\s+loader|binder|card\s+binder|zip\s+binder|"
    r"portfolio|playmat|deck\s+box|dice\s+only|plush|funko|backpack|hoodie|t-shirt|shirt|"
    r"half\s+booster|18[\s-]?pack|battle\s+deck|build\s*&\s*battle|academy|theme\s+deck)\b",
    re.IGNORECASE,
)

# Word-boundary \boos\b ensures "booster" is NEVER matched as "oos"
OUT_OF_STOCK_PATTERN = re.compile(
    r"(\boos\b|\bout\s+of\s+stock\b|\bsold\s+out\b|\bcurrently\s+unavailable\b|"
    r"\bno\s+longer\s+available\b|\bdead\s+deal\b|\bdeal\s+expired\b|\bexpired\b)",
    re.IGNORECASE,
)

LOTTERY_PATTERN = re.compile(
    r"\b(lottery|raffle|drawing|ballot|invitation|invite[\s-]?only|invite\s+request|"
    r"request\s+an?\s+invite|amazon\s+invite|walmart\+?\s+early\s+access|walmart\s+plus\s+early\s+access|"
    r"walmart\s+daily\s+drop|walmart\s+deal\s+drop|collectibles/draw|"
    r"collector\s+con|target\s+circle\s+drop|target\s+drop|best\s*buy\s+drop|"
    r"virtual\s+queue|queue\s+open|early\s+access)\b",
    re.IGNORECASE,
)

PREORDER_PATTERN = re.compile(r"\b(pre[\s-]?order|preorder)\b", re.IGNORECASE)

LOTTERY_OR_PREORDER_PATTERN = re.compile(
    f"({LOTTERY_PATTERN.pattern}|{PREORDER_PATTERN.pattern})",
    re.IGNORECASE,
)

PC_ETB_PATTERN = re.compile(
    r"(pok[eé]mon\s+center.*\b(elite\s+trainer\s+box|etb)\b|\bpc\s+etb\b)",
    re.IGNORECASE,
)
ETB_PATTERN = re.compile(r"\b(elite\s+trainer\s+box|etb)\b", re.IGNORECASE)
SPC_PATTERN = re.compile(r"\b(super[\s-]+premium\s+collection|spc)\b", re.IGNORECASE)
UPC_PATTERN = re.compile(r"\b(ultra[\s-]+premium\s+collection|upc)\b", re.IGNORECASE)
BOOSTER_BOX_PATTERN = re.compile(r"\b(booster\s+display\s+box|booster\s+box)\b", re.IGNORECASE)
BOOSTER_BUNDLE_PATTERN = re.compile(r"\bbooster\s+bundle\b", re.IGNORECASE)
MINI_TIN_PATTERN = re.compile(r"\bmini\s+tins?\b", re.IGNORECASE)
TIN_PATTERN = re.compile(r"\btins?\b", re.IGNORECASE)
BLISTER_PATTERN = re.compile(
    r"\b(3[\s-]?pack\s+blister|three[\s-]?pack\s+blister|tech\s+sticker\s+collection|"
    r"tech\s+sticker\s+blister|blister\s+pack|checklane\s+blister|blister)\b",
    re.IGNORECASE,
)
COLLECTION_BOX_PATTERN = re.compile(
    r"\b(collection\s+box|poster\s+collection|special\s+collection|ex\s+box|v\s+box|"
    r"premium\s+collection|figure\s+collection|pin\s+collection)\b",
    re.IGNORECASE,
)

POKEMON_CONTEXT_PATTERN = re.compile(r"\b(pok[eé]mon|tcg|scarlet\s*&\s*violet|mega\s+evolution)\b", re.IGNORECASE)


@dataclass(frozen=True)
class DetectedFormat:
    product_type: str
    display_name: str
    pricing_tier: str  # "large" or "small"
    fallback_msrp_usd: float


def is_out_of_stock(text: str) -> bool:
    """Return True if text indicates out-of-stock/expired; uses \\boos\\b so 'booster' is safe."""
    return bool(OUT_OF_STOCK_PATTERN.search(text or ""))


def is_lottery(text: str) -> bool:
    """Return True if text indicates a retail lottery, invitation, early-access drop, or virtual queue."""
    return bool(LOTTERY_PATTERN.search(text or ""))


def is_lottery_or_preorder(text: str) -> bool:
    return bool(LOTTERY_OR_PREORDER_PATTERN.search(text or ""))


def detect_sealed_english_format(title: str, require_pokemon_context: bool = False) -> tuple[DetectedFormat | None, str]:
    """Detect sealed English Pokemon TCG format; rejects Japanese/non-English, singles, slabs, binders/sleeves."""
    cleaned = (title or "").strip()
    if not cleaned:
        return None, "Rejected: empty product title"

    if require_pokemon_context and not POKEMON_CONTEXT_PATTERN.search(cleaned):
        return None, "Rejected: title does not reference Pokemon TCG"

    if NON_ENGLISH_PATTERN.search(cleaned):
        return None, "Rejected: Japanese or non-English product detected"

    if EXCLUDED_PRODUCT_PATTERN.search(cleaned):
        return None, "Rejected: excluded accessory, binder/sleeves, single, graded slab, or unsealed item"

    if PC_ETB_PATTERN.search(cleaned):
        return (
            DetectedFormat("pc_etb", ALLOWED_PRODUCT_TYPES["pc_etb"], "large", FALLBACK_MSRP_USD["pc_etb"]),
            "Matched Pokemon Center Elite Trainer Box (large)",
        )

    if SPC_PATTERN.search(cleaned):
        return (
            DetectedFormat("upc", ALLOWED_PRODUCT_TYPES["upc"], "large", 89.99),
            "Matched Super-Premium Collection (large)",
        )

    if UPC_PATTERN.search(cleaned):
        msrp = 179.99 if re.search(r"\b30th\b", cleaned, re.IGNORECASE) else FALLBACK_MSRP_USD["upc"]
        return (
            DetectedFormat("upc", ALLOWED_PRODUCT_TYPES["upc"], "large", msrp),
            "Matched Ultra-Premium Collection (large)",
        )

    if ETB_PATTERN.search(cleaned):
        return (
            DetectedFormat("etb", ALLOWED_PRODUCT_TYPES["etb"], "large", FALLBACK_MSRP_USD["etb"]),
            "Matched Elite Trainer Box (large)",
        )

    if BOOSTER_BOX_PATTERN.search(cleaned):
        pack_match = re.search(r"\b(\d+)\s*[- ]?\s*packs?\b", cleaned, re.IGNORECASE)
        if pack_match and int(pack_match.group(1)) != 36:
            return None, f"Rejected: booster display box has {pack_match.group(1)} packs (must be 36-pack)"
        return (
            DetectedFormat(
                "booster_box",
                ALLOWED_PRODUCT_TYPES["booster_box"],
                "large",
                FALLBACK_MSRP_USD["booster_box"],
            ),
            "Matched 36-Pack Booster Display Box (large)",
        )

    if BOOSTER_BUNDLE_PATTERN.search(cleaned):
        return (
            DetectedFormat(
                "booster_bundle",
                ALLOWED_PRODUCT_TYPES["booster_bundle"],
                "small",
                FALLBACK_MSRP_USD["booster_bundle"],
            ),
            "Matched Booster Bundle (small)",
        )

    if MINI_TIN_PATTERN.search(cleaned):
        return (
            DetectedFormat("mini_tin", ALLOWED_PRODUCT_TYPES["mini_tin"], "small", FALLBACK_MSRP_USD["mini_tin"]),
            "Matched Mini Tin (small)",
        )

    if BLISTER_PATTERN.search(cleaned):
        return (
            DetectedFormat("blister", ALLOWED_PRODUCT_TYPES["blister"], "small", FALLBACK_MSRP_USD["blister"]),
            "Matched 3-Pack Blister (small)",
        )

    if COLLECTION_BOX_PATTERN.search(cleaned):
        return (
            DetectedFormat(
                "collection_box",
                ALLOWED_PRODUCT_TYPES["collection_box"],
                "small",
                FALLBACK_MSRP_USD["collection_box"],
            ),
            "Matched Collection Box (small)",
        )

    if TIN_PATTERN.search(cleaned):
        return (
            DetectedFormat("tin", ALLOWED_PRODUCT_TYPES["tin"], "small", FALLBACK_MSRP_USD["tin"]),
            "Matched Collector Tin (small)",
        )

    return None, "Rejected: title does not match an allowed sealed English Pokemon TCG format"


def compute_tiered_ceiling(
    product_type: str,
    msrp_usd: float,
    market_price_usd: float | None = None,
) -> float:
    """Compute tiered pricing ceiling (never above Market Price when market price is known):
    - Large sealed formats (ETB, PC ETB, UPC, 36-pack Booster Display Box): min(Market Price, MSRP + $15.00)
    - Smaller sealed formats (Booster Bundle, Tin, Mini Tin, 3-Pack Blister, Collection Box): min(Market Price, MSRP * 1.10)
    """
    msrp = float(msrp_usd)
    if product_type in LARGE_SEALED_TYPES:
        cap = round(msrp + LARGE_FORMAT_MSRP_ADDON_USD, 2)
    elif product_type in SMALL_SEALED_TYPES:
        cap = round(msrp * SMALL_FORMAT_MSRP_MULTIPLIER, 2)
    else:
        cap = round(msrp, 2)

    if market_price_usd is not None and market_price_usd > 0:
        return round(min(float(market_price_usd), cap), 2)
    return cap


def slugify_sku(title: str, product_type: str) -> str:
    tokens = re.findall(r"[a-z0-9]+", (title or "").lower())
    stem = "-".join(tokens[:6]) or "new-set"
    return f"dyn-{stem}-{product_type}"[:48]
