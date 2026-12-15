from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS securities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    name TEXT NOT NULL,
    market TEXT NOT NULL CHECK (market IN ('A', 'HK', 'US', 'FUND')),
    currency TEXT NOT NULL DEFAULT 'CNY',
    current_price REAL NOT NULL DEFAULT 0 CHECK (current_price >= 0),
    broker_cost REAL CHECK (broker_cost IS NULL OR broker_cost >= 0),
    broker_valuation_date TEXT NOT NULL DEFAULT '',
    quote_time TEXT NOT NULL DEFAULT '',
    quote_source TEXT NOT NULL DEFAULT '',
    quote_status TEXT NOT NULL DEFAULT '',
    close_price REAL CHECK (close_price IS NULL OR close_price >= 0),
    close_date TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    roe REAL NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (market, symbol)
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    traded_on TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    shares REAL NOT NULL CHECK (shares > 0),
    price REAL NOT NULL CHECK (price >= 0),
    fee REAL NOT NULL DEFAULT 0 CHECK (fee >= 0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_transactions_security_date
    ON transactions(security_id, traded_on, id);

CREATE TABLE IF NOT EXISTS dividend_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    ex_date TEXT NOT NULL,
    record_date TEXT NOT NULL DEFAULT '',
    pay_date TEXT NOT NULL,
    cash_per_share REAL NOT NULL CHECK (cash_per_share > 0),
    tax_rate REAL NOT NULL DEFAULT 0 CHECK (tax_rate >= 0 AND tax_rate <= 1),
    status TEXT NOT NULL DEFAULT 'announced' CHECK (status IN ('announced', 'cancelled')),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (security_id, ex_date, cash_per_share)
);
CREATE INDEX IF NOT EXISTS idx_plans_pay_date ON dividend_plans(pay_date);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER REFERENCES dividend_plans(id) ON DELETE SET NULL,
    security_id INTEGER NOT NULL REFERENCES securities(id) ON DELETE CASCADE,
    received_on TEXT NOT NULL,
    shares REAL NOT NULL CHECK (shares >= 0),
    gross_amount REAL NOT NULL CHECK (gross_amount >= 0),
    tax_amount REAL NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
    net_amount REAL NOT NULL CHECK (net_amount >= 0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (plan_id)
);
CREATE INDEX IF NOT EXISTS idx_receipts_received_on ON receipts(received_on);

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '生活',
    monthly_amount REAL NOT NULL CHECK (monthly_amount >= 0),
    is_active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS statement_batches (
    id TEXT PRIMARY KEY,
    broker TEXT NOT NULL,
    range_start TEXT NOT NULL,
    range_end TEXT NOT NULL,
    added_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS statement_entries (
    fingerprint TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES statement_batches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    business_table TEXT NOT NULL,
    business_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_statement_entries_business
    ON statement_entries(business_table, business_id);
"""

DEFAULT_SETTINGS = {
    "base_currency": "CNY",
    "fx_CNY": "1",
    "fx_HKD": "1",
    "fx_USD": "1",
    "admin_username": "admin",
    "admin_password": "",
    "demo_mode": "0",
}


def database_path() -> Path:
    return Path(os.getenv("DIVIDEND_DB", str(DATA_DIR / "dividend.db"))).resolve()


def connect() -> sqlite3.Connection:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with transaction() as conn:
        conn.executescript(SCHEMA)
        security_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(securities)").fetchall()
        }
        if "broker_cost" not in security_columns:
            conn.execute(
                "ALTER TABLE securities ADD COLUMN broker_cost REAL "
                "CHECK (broker_cost IS NULL OR broker_cost >= 0)"
            )
        if "broker_valuation_date" not in security_columns:
            conn.execute(
                "ALTER TABLE securities ADD COLUMN broker_valuation_date TEXT NOT NULL DEFAULT ''"
            )
        quote_columns = {
            "quote_time": "TEXT NOT NULL DEFAULT ''",
            "quote_source": "TEXT NOT NULL DEFAULT ''",
            "quote_status": "TEXT NOT NULL DEFAULT ''",
            "close_price": "REAL CHECK (close_price IS NULL OR close_price >= 0)",
            "close_date": "TEXT NOT NULL DEFAULT ''",
        }
        for column, definition in quote_columns.items():
            if column not in security_columns:
                conn.execute(f"ALTER TABLE securities ADD COLUMN {column} {definition}")
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, value),
            )
        if os.getenv("APP_DEMO") == "1":
            count = conn.execute("SELECT COUNT(*) FROM securities").fetchone()[0]
            if count == 0:
                from .demo import seed_demo

                seed_demo(conn)


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def clear_business_data(conn: sqlite3.Connection) -> None:
    for table in (
        "statement_entries", "statement_batches", "receipts", "dividend_plans",
        "transactions", "expenses", "securities",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.execute(
        "DELETE FROM sqlite_sequence WHERE name IN "
        "('receipts', 'dividend_plans', 'transactions', 'expenses', 'securities')"
    )
    set_setting(conn, "demo_mode", "0")
