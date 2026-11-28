"""SQLite connection + schema.  Raw ids are INTEGER, dates ISO text, counts INTEGER."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .migrations import TARGET_VERSION, _has_user_tables, backup_database, migrate


# How long a connection waits for a sibling writer's lock before failing
# with "database is locked" (SQLite default is 5 s).  Concurrent writers
# (two downloads at once, or a download plus a workbook import) share one
# WAL database; pilot B (2026-11-07) proved 5 s is too short -- a writer
# died in cache_put while its sibling held a write lock through a
# multi-thousand-row transaction.  30 s absorbs that, and bulk writes are
# committed in 500-row chunks (database/repository.py, 2026-11-11), so no
# lock hold lasts anywhere near 30 s; single-process runs never wait (no
# contention) so their behaviour is unchanged.
BUSY_TIMEOUT_MS = 30_000


class DatabaseConnection(sqlite3.Connection):
    """SQLite connection carrying the report for its most recent startup migration."""

    last_migration: dict | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    ins_code TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    symbol_normalized TEXT,
    name TEXT,
    cisin TEXT,
    total_shares_current INTEGER,
    source_url TEXT,
    retrieved_at TEXT,
    price_depth_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_companies_symbol ON companies(symbol_normalized);

CREATE TABLE IF NOT EXISTS trading_days (
    ins_code TEXT NOT NULL,
    date TEXT NOT NULL,
    jalali_date TEXT NOT NULL,
    is_trading_day INTEGER NOT NULL,
    p_closing NUMERIC, p_last NUMERIC, p_first NUMERIC,
    p_min NUMERIC, p_max NUMERIC, p_yesterday NUMERIC,
    trades_count INTEGER, volume NUMERIC, value NUMERIC,
    source_url TEXT, retrieved_at TEXT,
    PRIMARY KEY (ins_code, date)
);

-- master table: identity is (id_scheme, shareholder_id) -- NEVER the name
CREATE TABLE IF NOT EXISTS shareholders (
    id_scheme TEXT NOT NULL,
    shareholder_id INTEGER NOT NULL,
    name TEXT,
    name_normalized TEXT,
    shareholder_type TEXT NOT NULL,
    shareholder_type_source TEXT,
    first_seen_date TEXT,
    last_seen_date TEXT,
    PRIMARY KEY (id_scheme, shareholder_id)
);
CREATE TABLE IF NOT EXISTS shareholder_names (
    id_scheme TEXT NOT NULL,
    shareholder_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    name_normalized TEXT,
    first_seen_date TEXT,
    last_seen_date TEXT,
    PRIMARY KEY (id_scheme, shareholder_id, name)
);
CREATE TABLE IF NOT EXISTS shareholder_company (
    ins_code TEXT NOT NULL,
    id_scheme TEXT NOT NULL,
    shareholder_id INTEGER NOT NULL,
    first_seen_date TEXT,
    last_seen_date TEXT,
    PRIMARY KEY (ins_code, id_scheme, shareholder_id)
);
-- links established by the SOURCE itself (both ids in the same row)
CREATE TABLE IF NOT EXISTS shareholder_id_links (
    ins_code TEXT NOT NULL,
    scheme_a TEXT NOT NULL, id_a INTEGER NOT NULL,
    scheme_b TEXT NOT NULL, id_b INTEGER NOT NULL,
    basis TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (ins_code, scheme_a, id_a, scheme_b, id_b)
);
-- suspected duplicates; NEVER merged automatically
CREATE TABLE IF NOT EXISTS identity_link_candidates (
    ins_code TEXT NOT NULL,
    scheme_a TEXT NOT NULL, id_a INTEGER NOT NULL,
    scheme_b TEXT NOT NULL, id_b INTEGER NOT NULL,
    evidence TEXT,
    status TEXT NOT NULL DEFAULT 'unconfirmed',
    created_at TEXT,
    PRIMARY KEY (ins_code, scheme_a, id_a, scheme_b, id_b)
);

CREATE TABLE IF NOT EXISTS shareholder_holdings (
    ins_code TEXT NOT NULL,
    symbol TEXT NOT NULL,
    id_scheme TEXT NOT NULL,
    shareholder_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    jalali_date TEXT NOT NULL,
    shares INTEGER,
    price NUMERIC,
    price_field TEXT,
    market_value NUMERIC,
    ownership_percent NUMERIC,
    ownership_percent_calc NUMERIC,
    ownership_diff NUMERIC,
    total_company_shares INTEGER,
    total_shares_basis TEXT,
    previous_date TEXT,
    previous_shares INTEGER,
    shares_change INTEGER,
    shares_change_percent NUMERIC,
    gap_trading_days INTEGER,
    change_type TEXT NOT NULL,
    corporate_action TEXT,
    corporate_action_date TEXT,
    corporate_action_ratio NUMERIC,
    source_change_code INTEGER,
    source_change_amount NUMERIC,
    anomaly_flags TEXT,
    data_available INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    source TEXT NOT NULL,
    source_endpoint TEXT,
    source_url TEXT,
    retrieved_at TEXT,
    PRIMARY KEY (ins_code, id_scheme, shareholder_id, date)
);
CREATE INDEX IF NOT EXISTS idx_holdings_date ON shareholder_holdings(ins_code, date);

CREATE TABLE IF NOT EXISTS corporate_actions (
    ins_code TEXT NOT NULL,
    date TEXT NOT NULL,
    jalali_date TEXT,
    action_type TEXT NOT NULL,
    old_total_shares INTEGER,
    new_total_shares INTEGER,
    ratio NUMERIC,
    detail TEXT,
    source_endpoint TEXT NOT NULL,
    source_url TEXT,
    retrieved_at TEXT,
    PRIMARY KEY (ins_code, date, action_type, source_endpoint)
);

CREATE TABLE IF NOT EXISTS other_holdings (
    id_scheme TEXT NOT NULL,
    shareholder_id INTEGER NOT NULL,
    held_ins_code TEXT NOT NULL,
    held_symbol TEXT,
    held_name TEXT,
    shares NUMERIC,
    percent NUMERIC,
    source TEXT,
    source_url TEXT,
    retrieved_at TEXT,
    PRIMARY KEY (id_scheme, shareholder_id, held_ins_code, source)
);

CREATE TABLE IF NOT EXISTS symbol_progress (
    ins_code TEXT PRIMARY KEY,
    symbol TEXT,
    stage TEXT,
    status TEXT NOT NULL,
    params_hash TEXT,
    detail TEXT,
    updated_at TEXT,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS data_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ins_code TEXT NOT NULL,
    id_scheme TEXT, shareholder_id INTEGER,
    date_from TEXT, date_to TEXT,
    data_available INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    endpoint TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS validation_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ins_code TEXT, symbol TEXT,
    id_scheme TEXT, shareholder_id INTEGER,
    date TEXT,
    severity TEXT NOT NULL,
    code TEXT NOT NULL,
    message TEXT,
    raw TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_issues_ins ON validation_issues(ins_code);

CREATE TABLE IF NOT EXISTS fetch_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    symbol TEXT, ins_code TEXT, shareholder_ref TEXT,
    endpoint TEXT, url TEXT, request_date TEXT,
    outcome TEXT NOT NULL,
    http_status INTEGER, bytes INTEGER,
    retry_count INTEGER NOT NULL DEFAULT 0,
    from_cache INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_fetchlog_ins ON fetch_log(ins_code);

CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    http_status INTEGER NOT NULL,
    body BLOB NOT NULL,
    fetched_at TEXT NOT NULL,
    sha256 TEXT
);
"""


# Columns added after the first release.  CREATE TABLE IF NOT EXISTS never alters an existing
# table, so databases created earlier get these via ALTER TABLE ADD COLUMN (idempotent, keeps data).
COLUMN_MIGRATIONS: dict[str, dict[str, str]] = {
    "companies": {"price_depth_note": "TEXT"},
}


# Equities universe + export state (additive only).  These tables are
# created by ensure_equity_tables(), called unconditionally by
# connect(): unlike SCHEMA above, they must also appear in databases
# that already sit at TARGET_VERSION, because they are new feature
# state, not a schema version.  No existing table is altered and
# user_version is untouched, so this cannot collide with any pending
# versioned migration.
EQUITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS equity_universe (
    ins_code TEXT PRIMARY KEY,
    symbol TEXT,
    symbol_normalized TEXT,
    name TEXT,
    cisin TEXT,
    market TEXT NOT NULL,
    kind TEXT NOT NULL,
    decision TEXT NOT NULL,
    exclusion_category TEXT,
    flow_title TEXT,
    cgr_val_cot TEXT,
    etf_issued_units INTEGER,
    nav NUMERIC,
    info_status TEXT,
    discovered_at TEXT,
    updated_at TEXT,
    flow INTEGER,
    cgr_val_cot_title TEXT,
    classification_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_equity_universe_decision ON equity_universe(decision);
CREATE TABLE IF NOT EXISTS equity_exports (
    ins_code TEXT PRIMARY KEY,
    symbol TEXT,
    market TEXT,
    status TEXT NOT NULL,
    output_path TEXT,
    error TEXT,
    updated_at TEXT,
    exported_at TEXT
);
"""


def ensure_equity_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(EQUITY_SCHEMA)
    # CREATE TABLE IF NOT EXISTS never alters an existing table, so
    # databases whose equity_universe predates the classification
    # columns get them here (idempotent, keeps every stored row).
    _EQUITY_UNIVERSE_COLUMNS = {"flow": "INTEGER", "cgr_val_cot_title": "TEXT",
                                "classification_reason": "TEXT"}
    existing = {r[1] for r in conn.execute("PRAGMA table_info(equity_universe)")}
    for name, decl in _EQUITY_UNIVERSE_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE equity_universe ADD COLUMN {name} {decl}")


def ensure_columns(conn: sqlite3.Connection) -> None:
    for table, cols in COLUMN_MIGRATIONS.items():
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """BUG-014: open an existing database read-only for ``--export-only``.

    This is deliberately NOT ``connect()``: it creates nothing, runs no
    schema DDL, no migration, no backup, no WAL pragma and no commit.
    A missing file is a ``FileNotFoundError`` (never a newly created
    empty database); an incompatible schema surfaces later as the
    ``sqlite3`` error it already is, from the exporter's own reads, so
    the caller can report it without having changed anything.

    URI safety: ``Path.as_uri()`` percent-encodes spaces and other
    URI-special characters and normalises backslashes, so Windows
    paths such as ``C:\\Users\\All Digital\\...`` become a valid
    ``file:///C:/Users/All%20Digital/...`` URI instead of a hand-built
    string that could split on a space, ``?`` or ``#``.  The path is
    resolved to absolute first (without creating anything) so a
    relative ``--db`` keeps its ordinary meaning.  ``PRAGMA query_only``
    is a per-connection guard, not a file change: any accidental write
    through this connection fails instead of mutating the database.
    """
    if str(path) == ":memory:":
        raise FileNotFoundError("export-only cannot use an in-memory database: no database file to read")
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database file not found: {resolved}")
    uri = resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, factory=DatabaseConnection)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    except BaseException:
        conn.close()
        raise


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), factory=DatabaseConnection)
    try:
        # Set before any read or write: a contending writer waits instead
        # of failing after the 5 s default (see BUSY_TIMEOUT_MS).
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.row_factory = sqlite3.Row
        existing_db = _has_user_tables(conn)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        backup_path = None
        if existing_db and version < TARGET_VERSION:
            # Take the logical SQLite backup before WAL mode, base-schema DDL, or ALTER TABLE.
            backup_path = backup_database(conn, path, version)

        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        if version < TARGET_VERSION:
            conn.executescript(SCHEMA)
            ensure_columns(conn)
        # Equities feature state: additive tables, created on every
        # connect regardless of user_version (see ensure_equity_tables).
        ensure_equity_tables(conn)
        # Additive, independent tables for direct IME/Energy Exchange datasets.
        from database.market_segments import ensure_market_segment_tables
        ensure_market_segment_tables(conn)

        conn.last_migration = migrate(conn, path, existing_db=existing_db, backup_path=backup_path)
        conn.commit()
        return conn
    except BaseException:
        conn.close()
        raise