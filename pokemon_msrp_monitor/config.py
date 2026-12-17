"""Configuration, canonical product types, and authorized-retailer registry."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .formats import (
    ALLOWED_PRODUCT_TYPES,
    LARGE_FORMAT_MSRP_ADDON_USD,
    LARGE_SEALED_TYPES,
    SMALL_FORMAT_MSRP_MULTIPLIER,
    SMALL_SEALED_TYPES,
)

DEFAULT_DB_PATH = Path("data/pokemon_msrp.db")
DEFAULT_PRICES_PATH = Path("config/market_prices.json")
DEFAULT_WEEKLY_BUDGET_USD = 1000.0
DEFAULT_DEDUP_HOURS = 12
DEFAULT_IMAP_LOOKBACK_HOURS = 48

ALLOWED_BENCHMARKS = {"tiered", "msrp", "market"}


@dataclass(frozen=True)
class RetailerSpec:
    retailer_id: str
    display_name: str
    domains: tuple[str, ...]
    direct_seller_names: tuple[str, ...]
    search_url_template: str
    has_marketplace: bool = False


AUTHORIZED_RETAILERS: dict[str, RetailerSpec] = {
    "pokemon_center": RetailerSpec(
        retailer_id="pokemon_center",
        display_name="Pokemon Center",
        domains=("pokemoncenter.com", "pokemon.com"),
        direct_seller_names=(
            "pokemon center",
            "the pokemon company international",
            "pokemoncenter.com",
            "pokemon.com",
        ),
        search_url_template="https://www.pokemoncenter.com/search/{query}",
        has_marketplace=False,
    ),
    "best_buy": RetailerSpec(
        retailer_id="best_buy",
        display_name="Best Buy",
        domains=("bestbuy.com",),
        direct_seller_names=("best buy", "bestbuy.com"),
        search_url_template="https://www.bestbuy.com/site/searchpage.jsp?st={query}",
        has_marketplace=True,
    ),
    "target": RetailerSpec(
        retailer_id="target",
        display_name="Target",
        domains=("target.com",),
        direct_seller_names=("target", "target.com"),
        search_url_template="https://www.target.com/s?searchTerm={query}",
        has_marketplace=True,
    ),
    "amazon": RetailerSpec(
        retailer_id="amazon",
        display_name="Amazon",
        domains=("amazon.com",),
        direct_seller_names=("amazon.com", "amazon", "amazon.com services llc", "amazon.com services, inc."),
        search_url_template="https://www.amazon.com/s?k={query}",
        has_marketplace=True,
    ),
    "gamestop": RetailerSpec(
        retailer_id="gamestop",
        display_name="GameStop",
        domains=("gamestop.com",),
        direct_seller_names=("gamestop", "gamestop.com"),
        search_url_template="https://www.gamestop.com/search/?q={query}",
        has_marketplace=False,
    ),
    "walmart": RetailerSpec(
        retailer_id="walmart",
        display_name="Walmart",
        domains=("walmart.com",),
        direct_seller_names=("walmart", "walmart.com"),
        search_url_template="https://www.walmart.com/search?q={query}",
        has_marketplace=True,
    ),
    "barnes_and_noble": RetailerSpec(
        retailer_id="barnes_and_noble",
        display_name="Barnes & Noble",
        domains=("barnesandnoble.com",),
        direct_seller_names=("barnes & noble", "barnes and noble", "barnesandnoble.com"),
        search_url_template="https://www.barnesandnoble.com/s/{query}",
        has_marketplace=False,
    ),
    "costco": RetailerSpec(
        retailer_id="costco",
        display_name="Costco",
        domains=("costco.com",),
        direct_seller_names=("costco", "costco wholesale", "costco.com"),
        search_url_template="https://www.costco.com/CatalogSearch?keyword={query}",
        has_marketplace=False,
    ),
    "sams_club": RetailerSpec(
        retailer_id="sams_club",
        display_name="Sam's Club",
        domains=("samsclub.com",),
        direct_seller_names=("sam's club", "sams club", "samsclub.com"),
        search_url_template="https://www.samsclub.com/s/{query}",
        has_marketplace=False,
    ),
    "pokemon_center_jp": RetailerSpec(
        retailer_id="pokemon_center_jp",
        display_name="Pokemon Center Japan",
        domains=("pokemoncenter-online.com",),
        direct_seller_names=("pokemon center japan", "pokemon center online", "pokemoncenter-online.com"),
        search_url_template="https://www.pokemoncenter-online.com/?main_page=product_list&keyword={query}",
        has_marketplace=False,
    ),
    "amazon_jp": RetailerSpec(
        retailer_id="amazon_jp",
        display_name="Amazon Japan",
        domains=("amazon.co.jp",),
        direct_seller_names=("amazon.co.jp", "amazon japan", "amazon japan g.k."),
        search_url_template="https://www.amazon.co.jp/s?k={query}",
        has_marketplace=True,
    ),
    "tcg_specialist": RetailerSpec(
        retailer_id="tcg_specialist",
        display_name="Verified TCG Specialist",
        domains=(
            "gamenerdz.com",
            "miniaturemarket.com",
            "smokeandmirrorshobby.com",
            "safari-zone.com",
            "forgeandfiregaming.com",
            "joshscards.com",
            "collectorscache.com",
            "zulusgames.com",
            "blowoutcards.com",
            "dacardworld.com",
            "doubleinfinitygaming.com",
        ),
        direct_seller_names=(
            "gamenerdz",
            "miniature market",
            "smoke and mirrors hobby",
            "safari zone collectibles",
            "safari zone",
            "forge and fire gaming",
            "josh's cards",
            "collector's cache",
            "zulu's board game cafe",
            "blowout cards",
            "dave & adam's card world",
            "double infinity gaming",
        ),
        search_url_template="https://www.gamenerdz.com/search.php?search_query={query}",
        has_marketplace=False,
    ),
}

BLOCKED_MARKETPLACE_DOMAINS: tuple[str, ...] = (
    "ebay.com",
    "tcgplayer.com",
    "stockx.com",
    "mercari.com",
    "whatnot.com",
    "poshmark.com",
    "offerup.com",
    "facebook.com",
    "craigslist.org",
    "aliexpress.com",
    "temu.com",
    "etsy.com",
)


def load_dotenv_if_present(env_path: Path | None = None) -> None:
    """Zero-dependency .env loader for local / Task Scheduler runs (does not overwrite existing env vars)."""
    candidate = env_path or Path(".env")
    if not candidate.is_file():
        return
    for raw_line in candidate.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


@dataclass(frozen=True)
class Settings:
    db_path: Path
    prices_path: Path
    price_benchmark: str
    weekly_budget_usd: float
    dedup_hours: int
    discord_webhook_url: str
    discord_bot_token: str
    discord_channel_id: str
    discord_allowed_user_ids: tuple[str, ...]
    email_address: str
    imap_password: str
    alert_email_to: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    imap_lookback_hours: int
    bestbuy_api_key: str

    @classmethod
    def from_env(
        cls,
        db_path: Path | None = None,
        prices_path: Path | None = None,
    ) -> "Settings":
        load_dotenv_if_present()
        benchmark = os.getenv("POKEMON_PRICE_BENCHMARK", "tiered").strip().lower()
        if benchmark not in ALLOWED_BENCHMARKS:
            benchmark = "tiered"

        email_address = os.getenv("EMAIL_ADDRESS", "").strip()
        alert_email_to = os.getenv("ALERT_EMAIL_TO", "").strip() or email_address

        allowed_users_raw = os.getenv("DISCORD_ALLOWED_USER_IDS", "")
        allowed_users = tuple(u.strip() for u in allowed_users_raw.split(",") if u.strip())

        return cls(
            db_path=db_path or Path(os.getenv("POKEMON_DB_PATH", str(DEFAULT_DB_PATH))),
            prices_path=prices_path or Path(os.getenv("POKEMON_PRICES_PATH", str(DEFAULT_PRICES_PATH))),
            price_benchmark=benchmark,
            weekly_budget_usd=float(os.getenv("POKEMON_WEEKLY_BUDGET_USD", str(DEFAULT_WEEKLY_BUDGET_USD))),
            dedup_hours=int(os.getenv("POKEMON_DEDUP_HOURS", str(DEFAULT_DEDUP_HOURS))),
            discord_webhook_url=os.getenv("POKEMON_DISCORD_WEBHOOK_URL", "").strip(),
            discord_bot_token=os.getenv("DISCORD_BOT_TOKEN", "").strip(),
            discord_channel_id=os.getenv("POKEMON_DISCORD_CHANNEL_ID", "").strip(),
            discord_allowed_user_ids=allowed_users,
            email_address=email_address,
            imap_password=os.getenv("IMAP_PASSWORD", "").strip(),
            alert_email_to=alert_email_to,
            imap_host=os.getenv("IMAP_HOST", "imap.gmail.com").strip(),
            imap_port=int(os.getenv("IMAP_PORT", "993")),
            smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
            smtp_port=int(os.getenv("SMTP_PORT", "465")),
            imap_lookback_hours=int(os.getenv("IMAP_LOOKBACK_HOURS", str(DEFAULT_IMAP_LOOKBACK_HOURS))),
            bestbuy_api_key=os.getenv("BESTBUY_API_KEY", "").strip(),
        )


def extract_domain(url_or_email: str) -> str:
    """Return normalized lowercase domain without leading www. from URL or email."""
    raw = (url_or_email or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        domain = raw.rsplit("@", 1)[-1].strip("<> ,;\"'")
    else:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        domain = (parsed.hostname or "").lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def match_authorized_retailer(
    retailer_id: str = "",
    url: str = "",
    seller_name: str = "",
    is_third_party: bool = False,
) -> tuple[RetailerSpec | None, str]:
    """Validate that a sighting comes from a verified authorized retailer (not a 3P reseller)."""
    if is_third_party:
        return None, "Rejected: explicitly flagged as third-party marketplace reseller"

    domain = extract_domain(url)
    for blocked in BLOCKED_MARKETPLACE_DOMAINS:
        if domain == blocked or domain.endswith(f".{blocked}"):
            return None, f"Rejected: blocked reseller/marketplace domain ({domain})"

    spec: RetailerSpec | None = None
    norm_id = retailer_id.strip().lower().replace("-", "_").replace(" ", "_")
    if norm_id in AUTHORIZED_RETAILERS:
        spec = AUTHORIZED_RETAILERS[norm_id]
    elif domain:
        for candidate in AUTHORIZED_RETAILERS.values():
            if any(domain == d or domain.endswith(f".{d}") for d in candidate.domains):
                spec = candidate
                break

    if spec is None and seller_name:
        norm_seller = seller_name.strip().lower()
        for candidate in AUTHORIZED_RETAILERS.values():
            if norm_seller in candidate.direct_seller_names:
                spec = candidate
                break

    if spec is None:
        return None, f"Rejected: unrecognized or unauthorized retailer (id={retailer_id!r}, domain={domain!r})"

    if domain:
        if not any(domain == d or domain.endswith(f".{d}") for d in spec.domains):
            return None, f"Rejected: URL domain {domain!r} does not match authorized retailer {spec.display_name}"

    if spec.has_marketplace:
        norm_seller = seller_name.strip().lower()
        if not norm_seller:
            return (
                None,
                f"Rejected: {spec.display_name} hosts third-party resellers; seller_name must verify direct fulfillment",
            )
        if norm_seller not in spec.direct_seller_names:
            return (
                None,
                f"Rejected: third-party marketplace seller {seller_name!r} on {spec.display_name}",
            )
    elif seller_name:
        norm_seller = seller_name.strip().lower()
        if norm_seller not in spec.direct_seller_names:
            return (
                None,
                f"Rejected: seller {seller_name!r} is not an authorized direct seller for {spec.display_name}",
            )

    return spec, "Verified authorized direct retailer"
