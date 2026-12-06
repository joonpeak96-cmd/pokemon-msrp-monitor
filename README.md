# pokemon-msrp-monitor

Zero-dependency **Python 3.12** human-in-the-loop monitor for **sealed English Pokémon TCG** products.

> **Strictly Human-in-the-Loop:** Alerts, pre-filled direct links, weekly budget tracking, and read-only Gmail IMAP email relays only — **no auto-checkout, no botting, and no CAPTCHA bypass**.

## Features

- **Canonical Sealed English Catalog (`config/market_prices.json`):** Pre-seeded with 21+ major English sets (151 UPC/ETB/Booster Bundle, Charizard UPC, Terapagos ex UPC, Prismatic Evolutions ETB/PC ETB/SPC/Booster Bundle/Mini Tins, Surging Sparks, Twilight Masquerade, Paldea Evolved, Stellar Crown, Journey Together, Destined Rivals, Mega Evolution: Delta Reign, and more) with official MSRP and editable reference market prices.
- **Tiered Pricing Cap (Never Above Market Price):**
  - **UPCs / SPCs** (`Ultra-Premium / Super-Premium Collection`): ceiling = `min(Market Price, MSRP + $25.00)`.
  - **Other Large Sealed English Formats** (`Elite Trainer Box`, `Pokemon Center ETB`, 36-pack `Booster Display Box`): ceiling = `min(Market Price, MSRP + $15.00)`.
  - **Smaller Sealed English Formats** (`Booster Bundle` 6-pack, `Tin`, `Mini Tin`, `Blister`, `Collection Box`): ceiling = `min(Market Price, MSRP * 1.10)`.
  - **Japanese Sealed Booster Boxes:** at or below Japanese MSRP with foreign shipping ≤ `$15.00` (`POKEMON_MAX_FOREIGN_SHIPPING_USD=15`) and landed cost `<= Market Price`, tagged `[JP AT/BELOW MSRP]`.
  - Clearly tags English alerts `[AT/BELOW MSRP]` vs `[WITHIN CAP & <= MARKET]`.
- **Verified Authorized Retailers Only:** Accepts direct listings from Pokémon Center, Best Buy, Target, Amazon (direct `Amazon.com` only), GameStop, Walmart (direct `Walmart.com` only), Barnes & Noble, Costco, Sam's Club, and verified TCG specialists — rejecting third-party marketplace resellers.
- **$1,000 Weekly Budget Cap in SQLite:** Tracks spend in `data/pokemon_msrp.db`, separating **in-stock orders** from **pending pre-orders**, plus alert deduplication.
- **Read-Only Gmail IMAP Relay + Discord & Gmail SMTP Alerts:** Uses `INBOX` in `readonly=True` mode and reuses `IMAP_PASSWORD` for Gmail SMTP notifications alongside `POKEMON_DISCORD_WEBHOOK_URL`.
- **24/7 GitHub Actions + Monthly Keep-Alive:**
  - `.github/workflows/monitor.yml` runs every 5 minutes (`*/5 * * * *`) plus manual `workflow_dispatch` (`send_test_alert`) with `actions/cache@v4` for `data/pokemon_msrp.db`.
  - `.github/workflows/keepalive.yml` runs monthly (`0 12 1 * *`) updating `.github/last_keepalive.txt` so GitHub never auto-pauses scheduled workflows after 60 days.

## Quick Start

```bash
python -m pokemon_msrp_monitor sync-prices
python -m pokemon_msrp_monitor list-catalog
python -m pokemon_msrp_monitor budget-status
python -m unittest discover -s tests -v
```

## GitHub Actions Secrets

Configure these repository secrets under **Settings → Secrets and variables → Actions**:

- `POKEMON_DISCORD_WEBHOOK_URL`
- `EMAIL_ADDRESS`
- `IMAP_PASSWORD` (Gmail App Password, reused for read-only IMAP + Gmail SMTP)
