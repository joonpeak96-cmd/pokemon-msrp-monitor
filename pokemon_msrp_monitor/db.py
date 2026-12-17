"""SQLite persistence for catalog, sightings, dedup alerts, IMAP state, and weekly budget cap."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .config import ALLOWED_PRODUCT_TYPES, DEFAULT_WEEKLY_BUDGET_USD
from .evaluator import CatalogItem, EvaluationResult

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS catalog (
    sku TEXT PRIMARY KEY,
    set_code TEXT NOT NULL,
    set_name TEXT NOT NULL,
    title TEXT NOT NULL,
    product_type TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en',
    msrp_usd REAL NOT NULL,
    market_price_usd REAL NOT NULL,
    keywords_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL,
    sku TEXT NOT NULL,
    retailer_id TEXT NOT NULL,
    retailer_name TEXT NOT NULL,
    price_usd REAL NOT NULL,
    msrp_usd REAL NOT NULL,
    market_price_usd REAL NOT NULL,
    price_label TEXT NOT NULL,
    is_preorder INTEGER NOT NULL DEFAULT 0,
    url TEXT NOT NULL,
    source TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts_sent (
    fingerprint TEXT PRIMARY KEY,
    sku TEXT NOT NULL,
    retailer_id TEXT NOT NULL,
    price_usd REAL NOT NULL,
    price_label TEXT NOT NULL,
    channels TEXT NOT NULL,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL,
    retailer_id TEXT NOT NULL,
    unit_price_usd REAL NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    total_usd REAL NOT NULL,
    order_type TEXT NOT NULL CHECK(order_type IN ('in_stock', 'preorder')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'cancelled', 'fulfilled')),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS imap_processed (
    message_id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    sender TEXT NOT NULL,
    matched_sku TEXT NOT NULL DEFAULT '',
    relayed INTEGER NOT NULL DEFAULT 0,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_sightings_fingerprint ON sightings(fingerprint);
"""


@dataclass(frozen=True)
class WeeklyBudgetStatus:
    weekly_cap_usd: float
    week_start_utc: str
    in_stock_spent_usd: float
    pending_preorder_usd: float
    combined_committed_usd: float
    remaining_total_usd: float
    remaining_in_stock_only_usd: float

    def can_afford(self, amount_usd: float) -> bool:
        return round(self.combined_committed_usd + amount_usd, 2) <= round(self.weekly_cap_usd, 2)


class MonitorStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.init_schema()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "MonitorStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(catalog)").fetchall()}
        if "language" not in cols:
            self.conn.execute("ALTER TABLE catalog ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")
        self.conn.commit()

    def sync_prices_from_file(self, prices_path: Path, force: bool = False) -> int:
        """Load canonical sets and editable reference market prices from JSON into SQLite.

        Skips redundant SQLite writes when the file hash matches the last synced hash.
        """
        raw_bytes = Path(prices_path).read_bytes()
        file_sha = hashlib.sha256(raw_bytes).hexdigest()
        existing_count = int(self.conn.execute("SELECT COUNT(*) FROM catalog").fetchone()[0])
        if not force and existing_count > 0 and self.get_meta("prices_file_sha256") == file_sha:
            return existing_count

        data = json.loads(raw_bytes.decode("utf-8"))
        products = data.get("products", [])
        now_iso = datetime.now(timezone.utc).isoformat()
        count = 0
        with self.conn:
            for entry in products:
                ptype = str(entry["product_type"]).strip().lower()
                if ptype not in ALLOWED_PRODUCT_TYPES:
                    raise ValueError(f"Unsupported product_type {ptype!r} in {prices_path}")
                self.conn.execute(
                    """
                    INSERT INTO catalog (
                        sku, set_code, set_name, title, product_type, language,
                        msrp_usd, market_price_usd, keywords_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sku) DO UPDATE SET
                        set_code = excluded.set_code,
                        set_name = excluded.set_name,
                        title = excluded.title,
                        product_type = excluded.product_type,
                        language = excluded.language,
                        msrp_usd = excluded.msrp_usd,
                        market_price_usd = excluded.market_price_usd,
                        keywords_json = excluded.keywords_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(entry["sku"]).strip(),
                        str(entry["set_code"]).strip(),
                        str(entry["set_name"]).strip(),
                        str(entry["title"]).strip(),
                        ptype,
                        str(entry.get("language", "en")).strip().lower(),
                        round(float(entry["msrp_usd"]), 2),
                        round(float(entry["market_price_usd"]), 2),
                        json.dumps(list(entry.get("keywords", []))),
                        now_iso,
                    ),
                )
                count += 1
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('prices_file_sha256', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (file_sha,),
            )
        return count

    def prune_old_records(self, retention_days: int = 30, now_utc: datetime | None = None) -> dict[str, int]:
        """Keep cached SQLite DB compact by pruning stale dedup/sighting/IMAP rows."""
        cutoff = ((now_utc or datetime.now(timezone.utc)) - timedelta(days=retention_days)).isoformat()
        with self.conn:
            imap_del = self.conn.execute(
                "DELETE FROM imap_processed WHERE processed_at < ?", (cutoff,)
            ).rowcount or 0
            alerts_del = self.conn.execute(
                "DELETE FROM alerts_sent WHERE sent_at < ?", (cutoff,)
            ).rowcount or 0
            sightings_del = self.conn.execute(
                "DELETE FROM sightings WHERE created_at < ?", (cutoff,)
            ).rowcount or 0
        return {
            "imap_pruned": imap_del,
            "alerts_pruned": alerts_del,
            "sightings_pruned": sightings_del,
        }

    def list_catalog(self) -> list[CatalogItem]:
        rows = self.conn.execute(
            "SELECT sku, set_code, set_name, title, product_type, language, msrp_usd, market_price_usd, keywords_json "
            "FROM catalog ORDER BY language, set_code, sku"
        ).fetchall()
        items: list[CatalogItem] = []
        for row in rows:
            items.append(
                CatalogItem(
                    sku=row["sku"],
                    set_code=row["set_code"],
                    set_name=row["set_name"],
                    title=row["title"],
                    product_type=row["product_type"],
                    language=row["language"],
                    msrp_usd=float(row["msrp_usd"]),
                    market_price_usd=float(row["market_price_usd"]),
                    keywords=tuple(json.loads(row["keywords_json"])),
                )
            )
        return items

    def is_duplicate_alert(
        self,
        fingerprint: str,
        dedup_hours: int = 12,
        now_utc: datetime | None = None,
    ) -> bool:
        row = self.conn.execute(
            "SELECT sent_at FROM alerts_sent WHERE fingerprint = ?",
            (fingerprint,),
        ).fetchone()
        if row is None:
            return False
        sent_at = datetime.fromisoformat(row["sent_at"])
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=timezone.utc)
        now = now_utc or datetime.now(timezone.utc)
        return (now - sent_at) < timedelta(hours=dedup_hours)

    def record_sighting(self, result: EvaluationResult, now_utc: datetime | None = None) -> int:
        if not result.accepted or result.catalog_item is None or result.retailer is None or result.sighting is None:
            raise ValueError("Can only record accepted EvaluationResult")
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO sightings (
                    fingerprint, sku, retailer_id, retailer_name, price_usd,
                    msrp_usd, market_price_usd, price_label, is_preorder, url,
                    source, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.fingerprint,
                    result.catalog_item.sku,
                    result.retailer.retailer_id,
                    result.retailer.display_name,
                    round(float(result.sighting.price_usd), 2),
                    result.catalog_item.msrp_usd,
                    result.catalog_item.market_price_usd,
                    result.price_label,
                    1 if result.sighting.is_preorder else 0,
                    result.deep_link,
                    result.sighting.source,
                    result.sighting.notes,
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def mark_alert_sent(
        self,
        fingerprint: str,
        sku: str,
        retailer_id: str,
        price_usd: float,
        price_label: str,
        channels: Iterable[str],
        now_utc: datetime | None = None,
    ) -> None:
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        channels_str = ",".join(sorted(set(channels)))
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO alerts_sent (fingerprint, sku, retailer_id, price_usd, price_label, channels, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    price_usd = excluded.price_usd,
                    price_label = excluded.price_label,
                    channels = excluded.channels,
                    sent_at = excluded.sent_at
                """,
                (fingerprint, sku, retailer_id, round(price_usd, 2), price_label, channels_str, now_iso),
            )

    def record_order(
        self,
        sku: str,
        retailer_id: str,
        unit_price_usd: float,
        quantity: int = 1,
        order_type: str = "in_stock",
        notes: str = "",
        weekly_cap_usd: float = DEFAULT_WEEKLY_BUDGET_USD,
        now_utc: datetime | None = None,
    ) -> tuple[bool, int | None, WeeklyBudgetStatus]:
        """Record an in_stock order or pending preorder, enforcing the $1,000 weekly budget cap."""
        if order_type not in ("in_stock", "preorder"):
            raise ValueError("order_type must be 'in_stock' or 'preorder'")
        if quantity < 1 or unit_price_usd <= 0:
            raise ValueError("quantity must be >= 1 and unit_price_usd > 0")

        now = now_utc or datetime.now(timezone.utc)
        total_usd = round(unit_price_usd * quantity, 2)
        status = self.get_weekly_budget_status(weekly_cap_usd=weekly_cap_usd, now_utc=now)
        if not status.can_afford(total_usd):
            return False, None, status

        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO orders (
                    sku, retailer_id, unit_price_usd, quantity, total_usd,
                    order_type, status, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    sku.strip(),
                    retailer_id.strip(),
                    round(unit_price_usd, 2),
                    quantity,
                    total_usd,
                    order_type,
                    notes.strip(),
                    now.isoformat(),
                ),
            )
            order_id = int(cur.lastrowid)

        updated = self.get_weekly_budget_status(weekly_cap_usd=weekly_cap_usd, now_utc=now)
        return True, order_id, updated

    def get_weekly_budget_status(
        self,
        weekly_cap_usd: float = DEFAULT_WEEKLY_BUDGET_USD,
        now_utc: datetime | None = None,
    ) -> WeeklyBudgetStatus:
        """Compute current ISO week (Monday 00:00 UTC) spend separating in-stock vs pending pre-orders."""
        now = now_utc or datetime.now(timezone.utc)
        week_start = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        rows = self.conn.execute(
            """
            SELECT order_type, COALESCE(SUM(total_usd), 0.0) AS total
            FROM orders
            WHERE status != 'cancelled' AND created_at >= ?
            GROUP BY order_type
            """,
            (week_start.isoformat(),),
        ).fetchall()

        in_stock = 0.0
        preorder = 0.0
        for row in rows:
            if row["order_type"] == "in_stock":
                in_stock = round(float(row["total"]), 2)
            elif row["order_type"] == "preorder":
                preorder = round(float(row["total"]), 2)

        combined = round(in_stock + preorder, 2)
        remaining_total = round(max(0.0, weekly_cap_usd - combined), 2)
        remaining_in_stock = round(max(0.0, weekly_cap_usd - in_stock), 2)

        return WeeklyBudgetStatus(
            weekly_cap_usd=round(weekly_cap_usd, 2),
            week_start_utc=week_start.isoformat(),
            in_stock_spent_usd=in_stock,
            pending_preorder_usd=preorder,
            combined_committed_usd=combined,
            remaining_total_usd=remaining_total,
            remaining_in_stock_only_usd=remaining_in_stock,
        )

    def is_imap_processed(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM imap_processed WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return row is not None

    def mark_imap_processed(
        self,
        message_id: str,
        subject: str,
        sender: str,
        matched_sku: str = "",
        relayed: bool = False,
        now_utc: datetime | None = None,
    ) -> None:
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO imap_processed (
                    message_id, subject, sender, matched_sku, relayed, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (message_id, subject, sender, matched_sku, 1 if relayed else 0, now_iso),
            )

    def get_meta(self, key: str) -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
