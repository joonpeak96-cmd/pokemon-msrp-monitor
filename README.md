# pokemon-msrp-monitor

Zero-dependency **Python 3.12** human-in-the-loop monitor for **sealed English Pokémon TCG** live drops, pre-orders, and Amazon/retail lotteries.

> **Strictly Human-in-the-Loop:** Alerts, pre-filled direct links, weekly budget tracking, cloud-friendly RSS feeds, official Best Buy Products API polling, and read-only Gmail IMAP relays only — **no auto-checkout, no botting, and no CAPTCHA bypass**.

## Features

- **Shared Sealed English Format Detection (`formats.py`):** Detects sealed English formats and provides dynamic fallback MSRP for newly announced sets not yet in `config/market_prices.json`, while ignoring Japanese/non-English items, singles, graded slabs, and binders/sleeves. Uses word-boundary `\boos\b` out-of-stock matching so `"booster"` is never flagged as `"oos"`.
- **Tiered Pricing Caps (Never Above Market Price):**
  - **Large sealed formats** (`Elite Trainer Box`, `Pokemon Center ETB`, `Ultra-Premium Collection`, 36-pack `Booster Display Box`): `<= min(Market Price, MSRP + $15.00)`.
  - **Smaller sealed formats** (`Booster Bundle` 6-pack, `Tin`, `Mini Tin`, `3-Pack Blister`, `Collection Box`): `<= min(Market Price, MSRP * 1.10)`.
  - Clearly labels alerts `[AT/BELOW MSRP]` vs `[WITHIN CAP & <= MARKET]`.
- **Live Drop Sources:**
  - **Slickdeals Newest-Deals RSS (`poll-rss`):** Monitors 3 cloud-friendly Pokemon TCG Slickdeals RSS feeds with a 48-hour `pubDate` freshness filter and polite 3-second spacing between feeds.
  - **Best Buy Official Products API (`poll-bestbuy`):** Queries `https://api.bestbuy.com/v1/products` when `BESTBUY_API_KEY` is configured (skips cleanly when unset).
  - **Broadened Read-Only Gmail IMAP Relay (`poll-imap`):** Searches recent messages (`SINCE` last 2 days, not `UNSEEN`-only) from authorized retailers plus **TrackaLacker** (`trackalacker.com`), **NowInStock** (`nowinstock.net`), **HotStock** (`hotstock.io`), and **`pokemon.com`**, using dynamic format matching for new sets.
- **$1,000 Weekly Budget Cap in SQLite:** Tracks spend in `data/pokemon_msrp.db`, separating **in-stock orders** from **pending pre-orders**, with alert deduplication.
- **24/7 GitHub Actions + Monthly Keep-Alive:**
  - `.github/workflows/monitor.yml` runs `poll-rss`, `poll-bestbuy`, and `poll-imap` every 10 minutes (`*/10 * * * *`) plus manual `workflow_dispatch` (`send_test_alert`).
  - `.github/workflows/keepalive.yml` runs monthly (`0 12 1 * *`) with `permissions: { contents: write }` updating `.github/last_keepalive.txt`.

## Quick Start

```bash
python -m pokemon_msrp_monitor sync-prices
python -m pokemon_msrp_monitor poll-rss
python -m pokemon_msrp_monitor poll-bestbuy
python -m pokemon_msrp_monitor poll-imap
python -m unittest discover -s tests -v
```

## GitHub Actions Secrets

Configure under **Settings → Secrets and variables → Actions**:

- `POKEMON_DISCORD_WEBHOOK_URL`
- `EMAIL_ADDRESS`
- `IMAP_PASSWORD` (Gmail App Password, reused for read-only IMAP + Gmail SMTP)
- `BESTBUY_API_KEY` *(optional — `poll-bestbuy` skips cleanly if unset)*
