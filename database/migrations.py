"""Safe, additive schema migrations.

* A backup of the database file is written BEFORE any schema setup/migration touches an existing database.
* Migrations only add tables/columns; nothing is dropped or rewritten.
* Rows of tables whose content is regenerated per symbol (holdings, corporate actions) are archived
  into *_v1_archive tables the first time the new schema is applied, so previous results survive.
* DDL is retryable but not atomic: executescript() can commit preceding work before its script runs.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

TARGET_VERSION = 6

V2_TABLES = """
CREATE TABLE IF NOT EXISTS source_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ins_code TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    source_url TEXT NOT NULL,
    request_ref TEXT,
    row_date TEXT,
    raw_holder_id INTEGER,
    raw_share_id INTEGER,
    id_scheme TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    name TEXT,
    shares INTEGER,
    percent NUMERIC,
    change_code INTEGER,
    change_amount NUMERIC,
    raw_json TEXT,
    retrieved_at TEXT,
    UNIQUE (ins_code, endpoint, id_scheme, source_id, row_date)
);
CREATE INDEX IF NOT EXISTS idx_obs_ins_date ON source_observations(ins_code, row_date);

CREATE TABLE IF NOT EXISTS shareholder_id_xref (
    ins_code TEXT NOT NULL,
    source_scheme TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    canonical_scheme TEXT NOT NULL,
    canonical_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    evidence_count INTEGER NOT NULL DEFAULT 0,
    evidence TEXT,
    created_at TEXT,
    PRIMARY KEY (ins_code, source_scheme, source_id)
);

CREATE TABLE IF NOT EXISTS company_share_counts (
    ins_code TEXT NOT NULL,
    date TEXT NOT NULL,
    total_shares INTEGER,
    previous_total_shares INTEGER,
    total_shares_change INTEGER,
    basis TEXT NOT NULL,
    data_available INTEGER NOT NULL DEFAULT 1,
    effective_date TEXT,
    source TEXT,
    source_url TEXT,
    retrieved_at TEXT,
    note TEXT,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS collection_coverage (
    ins_code TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    request_key TEXT NOT NULL,
    status TEXT NOT NULL,
    rows INTEGER,
    detail TEXT,
    updated_at TEXT,
    PRIMARY KEY (ins_code, endpoint, request_key)
);

CREATE TABLE IF NOT EXISTS company_daily (
    ins_code TEXT NOT NULL,
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    total_company_shares INTEGER,
    previous_total_company_shares INTEGER,
    total_shares_change INTEGER,
    total_shares_basis TEXT,
    disclosed_shareholder_count INTEGER,
    total_shareholder_count INTEGER,
    total_shareholder_count_note TEXT,
    disclosed_shares_sum INTEGER,
    disclosed_ownership_percent_sum NUMERIC,
    corporate_action TEXT,
    corporate_action_date TEXT,
    data_completeness TEXT,
    source TEXT,
    PRIMARY KEY (ins_code, date)
);

CREATE TABLE IF NOT EXISTS reconciliation_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ins_code TEXT NOT NULL,
    symbol TEXT,
    category TEXT NOT NULL,
    date TEXT,
    id_scheme TEXT,
    shareholder_id INTEGER,
    severity TEXT NOT NULL,
    description TEXT,
    value_a TEXT,
    value_b TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_recon_ins ON reconciliation_items(ins_code);

CREATE TABLE IF NOT EXISTS fund_stats (
    ins_code TEXT NOT NULL,
    reg_no INTEGER NOT NULL,
    record_date TEXT NOT NULL,
    nav_sub NUMERIC, nav_red NUMERIC, nav_stat NUMERIC, net_asset NUMERIC,
    units_derived NUMERIC,
    source_url TEXT, retrieved_at TEXT,
    PRIMARY KEY (ins_code, reg_no, record_date)
);
"""

# table -> [(column, ddl type)]
V2_COLUMNS = {
    "companies": [("total_shares_source", "TEXT"), ("total_shares_date", "TEXT"), ("instrument_kind", "TEXT"),
                  ("fund_reg_no", "INTEGER"), ("initiation_date", "TEXT"), ("price_depth_note", "TEXT")],
    "trading_days": [("is_exchange_day", "INTEGER NOT NULL DEFAULT 1")],
    "corporate_actions": [("event_date", "TEXT"), ("effective_date", "TEXT"), ("share_change_amount", "INTEGER"),
                          ("source", "TEXT"), ("verification_status", "TEXT"), ("notes", "TEXT")],
    "shareholders": [("raw_source_ids", "TEXT"), ("identity_status", "TEXT")],
    "shareholder_holdings": [("raw_source_id", "INTEGER"), ("raw_id_scheme", "TEXT"), ("identity_status", "TEXT"),
                             ("change_calculation_status", "TEXT"), ("entry_status", "TEXT"),
                             ("valuation_status", "TEXT"), ("price_date", "TEXT"), ("is_exchange_day", "INTEGER"),
                             ("prev_close_price", "NUMERIC"), ("prev_close_date", "TEXT"),
                             ("previous_total_company_shares", "INTEGER")],
}



V3_TABLES = """
CREATE TABLE IF NOT EXISTS instrument_classifications (
 ins_code TEXT PRIMARY KEY, c_sec_val TEXT, l_sec_val TEXT, c_so_sec_val TEXT, l_so_sec_val TEXT,
 source_endpoint TEXT NOT NULL, source_url TEXT NOT NULL, raw_json TEXT, retrieved_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_instrument_classifications_sector ON instrument_classifications(c_sec_val,c_so_sec_val);
CREATE TABLE IF NOT EXISTS dividend_notices (
 ins_code TEXT NOT NULL, source_notice_id TEXT NOT NULL, title TEXT NOT NULL, announcement_date TEXT,
 assembly_date TEXT, ex_date TEXT, payment_date TEXT, dps NUMERIC, source_url TEXT NOT NULL,
 approval_status TEXT NOT NULL DEFAULT 'unverified',
 verification_status TEXT NOT NULL DEFAULT 'notice_discovered', revision_of TEXT, raw_json TEXT, retrieved_at TEXT NOT NULL,
 PRIMARY KEY(ins_code,source_notice_id)
);
CREATE INDEX IF NOT EXISTS idx_dividend_notices_date ON dividend_notices(ins_code,announcement_date);
CREATE TABLE IF NOT EXISTS price_adjustment_observations (
 ins_code TEXT NOT NULL, date TEXT NOT NULL, p_closing_adjusted NUMERIC, p_closing_not_adjusted NUMERIC,
 corporate_type_code TEXT, source_url TEXT NOT NULL, raw_json TEXT NOT NULL, retrieved_at TEXT NOT NULL,
 PRIMARY KEY(ins_code,date)
);
"""

def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
    ).fetchone() is not None


def backup_database(conn: sqlite3.Connection, path: str | Path, from_version: int) -> Path | None:
    if str(path) == ":memory:" or not Path(path).exists() or Path(path).stat().st_size == 0:
        return None
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest_dir = Path(path).parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    base = f"{Path(path).stem}.v{from_version}.{stamp}"
    dest = dest_dir / f"{base}.sqlite"
    suffix = 1
    while dest.exists():
        dest = dest_dir / f"{base}-{suffix}.sqlite"
        suffix += 1
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def migrate(conn: sqlite3.Connection, path: str | Path, existing_db: bool,
            backup_path: Path | None = None) -> dict:
    """Bring an open connection to TARGET_VERSION and return its migration report.

    ``backup_path`` is supplied by ``database.sqlite.connect`` when it backed up the
    database before any schema setup. Direct callers may omit it; in that case this
    function takes the backup itself before it changes the schema.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    report = {"from": version, "to": version if version >= TARGET_VERSION else TARGET_VERSION,
              "backup": None, "archived": []}
    if version >= TARGET_VERSION:
        return report
    if existing_db:
        b = backup_path if backup_path is not None else backup_database(conn, path, version)
        report["backup"] = str(b) if b else None
    with conn:
        for table in ("shareholder_holdings", "corporate_actions"):
            archive = f"{table}_v1_archive"
            if existing_db and conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0 \
                    and not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (archive,)).fetchone():
                conn.execute(f"CREATE TABLE {archive} AS SELECT * FROM {table}")
                report["archived"].append(archive)
        conn.executescript(V2_TABLES)
        for table, cols in V2_COLUMNS.items():
            have = _columns(conn, table)
            for name, ddl in cols:
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        conn.executescript(V3_TABLES)
        conn.executescript(ANALYTICS_TABLES)
        for table, cols in V5_COLUMNS.items():
            have = _columns(conn, table)
            for name, ddl in cols:
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        conn.executescript(V5_TABLES)
        conn.executescript(V6_TABLES)
        conn.execute(f"PRAGMA user_version={TARGET_VERSION}")
    return report


ANALYTICS_TABLES = """
CREATE TABLE IF NOT EXISTS instrument_classification_history (
 ins_code TEXT NOT NULL, observed_at TEXT NOT NULL, effective_from TEXT, effective_to TEXT,
 sector_code TEXT, sector_name TEXT, subsector_code TEXT, subsector_name TEXT,
 membership_basis TEXT NOT NULL, quality_status TEXT NOT NULL,
 source_endpoint TEXT NOT NULL, source_url TEXT NOT NULL, raw_json TEXT,
 PRIMARY KEY(ins_code, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_class_hist_sector_observed ON instrument_classification_history(sector_code, observed_at);
CREATE INDEX IF NOT EXISTS idx_class_hist_ins_effective ON instrument_classification_history(ins_code, effective_from, effective_to);

CREATE TABLE IF NOT EXISTS instrument_return_daily (
 ins_code TEXT NOT NULL, date TEXT NOT NULL, methodology_version TEXT NOT NULL,
 price_close NUMERIC, previous_price_close NUMERIC, price_return NUMERIC, price_return_index NUMERIC,
 cash_dividend_per_share NUMERIC, dividend_event_count INTEGER NOT NULL DEFAULT 0,
 corporate_action_factor NUMERIC, total_return NUMERIC, total_return_index NUMERIC,
 quality_status TEXT NOT NULL, quality_notes TEXT, calculated_at TEXT NOT NULL,
 PRIMARY KEY(ins_code, date, methodology_version)
);
CREATE INDEX IF NOT EXISTS idx_instrument_return_date ON instrument_return_daily(date, methodology_version);

CREATE TABLE IF NOT EXISTS instrument_relative_strength_daily (
 ins_code TEXT NOT NULL, date TEXT NOT NULL, benchmark_id TEXT NOT NULL, benchmark_type TEXT NOT NULL,
 horizon_sessions INTEGER NOT NULL, methodology_version TEXT NOT NULL,
 instrument_cumulative_return NUMERIC, benchmark_cumulative_return NUMERIC, relative_strength NUMERIC,
 relative_strength_rank INTEGER, observations_count INTEGER NOT NULL,
 quality_status TEXT NOT NULL, quality_notes TEXT, calculated_at TEXT NOT NULL,
 PRIMARY KEY(ins_code,date,benchmark_id,horizon_sessions,methodology_version)
);
CREATE INDEX IF NOT EXISTS idx_instrument_rs_rank ON instrument_relative_strength_daily(date,benchmark_id,horizon_sessions,relative_strength_rank);

CREATE TABLE IF NOT EXISTS group_rotation_daily (
 group_level TEXT NOT NULL, group_code TEXT NOT NULL, date TEXT NOT NULL,
 horizon_sessions INTEGER NOT NULL, benchmark_id TEXT NOT NULL, methodology_version TEXT NOT NULL,
 group_name TEXT, relative_strength NUMERIC, rank INTEGER, rank_change INTEGER,
 constituents_expected INTEGER, constituents_with_data INTEGER, coverage_ratio NUMERIC,
 quality_status TEXT NOT NULL, quality_notes TEXT, calculated_at TEXT NOT NULL,
 PRIMARY KEY(group_level,group_code,date,horizon_sessions,benchmark_id,methodology_version)
);
CREATE INDEX IF NOT EXISTS idx_group_rotation_rank ON group_rotation_daily(date,horizon_sessions,benchmark_id,rank);
"""

V5_COLUMNS = {
    "instrument_classification_history": [("observed_date", "TEXT"), ("provider", "TEXT NOT NULL DEFAULT 'tsetmc'")],
    "instrument_return_daily": [("adjusted_close", "NUMERIC"), ("total_return_source", "TEXT")],
    "instrument_relative_strength_daily": [("return_basis", "TEXT")],
    "group_rotation_daily": [
        ("group_total_return", "NUMERIC"), ("cap_weighted_return", "NUMERIC"),
        ("net_individual_flow_value", "NUMERIC"), ("net_legal_flow_value", "NUMERIC"),
        ("flow_coverage_ratio", "NUMERIC"), ("advance_count", "INTEGER"),
        ("decline_count", "INTEGER"), ("flat_count", "INTEGER"), ("rotation_state", "TEXT"),
    ],
}

V5_TABLES = """
CREATE TABLE IF NOT EXISTS instrument_adjusted_prices (
 ins_code TEXT NOT NULL, date TEXT NOT NULL, open NUMERIC, high NUMERIC, low NUMERIC,
 close NUMERIC NOT NULL, volume INTEGER, provider TEXT NOT NULL, source_endpoint TEXT NOT NULL,
 source_url TEXT NOT NULL, raw_json TEXT, retrieved_at TEXT NOT NULL,
 PRIMARY KEY(ins_code,date,provider)
);
CREATE INDEX IF NOT EXISTS idx_adjusted_prices_date ON instrument_adjusted_prices(date,provider);

CREATE TABLE IF NOT EXISTS instrument_investor_flow_daily (
 ins_code TEXT NOT NULL, date TEXT NOT NULL,
 buy_count_individual INTEGER, buy_count_legal INTEGER,
 sell_count_individual INTEGER, sell_count_legal INTEGER,
 buy_volume_individual INTEGER, buy_volume_legal INTEGER,
 sell_volume_individual INTEGER, sell_volume_legal INTEGER,
 buy_value_individual NUMERIC, buy_value_legal NUMERIC,
 sell_value_individual NUMERIC, sell_value_legal NUMERIC,
 net_individual_flow_value NUMERIC, net_legal_flow_value NUMERIC,
 net_individual_flow_volume INTEGER, net_legal_flow_volume INTEGER,
 provider TEXT NOT NULL, source_endpoint TEXT NOT NULL, source_url TEXT NOT NULL,
 raw_json TEXT, retrieved_at TEXT NOT NULL,
 PRIMARY KEY(ins_code,date,provider)
);
CREATE INDEX IF NOT EXISTS idx_investor_flow_date ON instrument_investor_flow_daily(date,provider);

CREATE TABLE IF NOT EXISTS market_indices (
 index_code TEXT PRIMARY KEY, market TEXT NOT NULL, index_name TEXT NOT NULL,
 index_kind TEXT NOT NULL, provider TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 source_url TEXT, retrieved_at TEXT
);
CREATE TABLE IF NOT EXISTS market_index_daily (
 index_code TEXT NOT NULL, date TEXT NOT NULL, index_close NUMERIC NOT NULL,
 index_low NUMERIC, index_high NUMERIC, provider TEXT NOT NULL,
 source_endpoint TEXT NOT NULL, source_url TEXT NOT NULL, raw_json TEXT,
 retrieved_at TEXT NOT NULL, quality_status TEXT NOT NULL DEFAULT 'observed',
 PRIMARY KEY(index_code,date,provider)
);

CREATE INDEX IF NOT EXISTS idx_market_index_daily_date ON market_index_daily(date,index_code);
"""

V6_TABLES = """
-- Each successful type=3 response is recorded as a distinct source snapshot.
-- The legacy instrument_adjusted_prices table remains the active read model,
-- but it is replaced atomically from one response rather than row-wise merged.
CREATE TABLE IF NOT EXISTS instrument_adjusted_price_batches (
 batch_id TEXT PRIMARY KEY,
 ins_code TEXT NOT NULL,
 provider TEXT NOT NULL,
 source_endpoint TEXT NOT NULL,
 source_url TEXT NOT NULL,
 retrieved_at TEXT NOT NULL,
 first_date TEXT,
 last_date TEXT,
 row_count INTEGER NOT NULL,
 content_sha256 TEXT NOT NULL,
 previous_batch_id TEXT,
 overlap_compared_rows INTEGER NOT NULL DEFAULT 0,
 overlap_changed_rows INTEGER NOT NULL DEFAULT 0,
 history_revision_detected INTEGER NOT NULL DEFAULT 0,
 semantics_status TEXT NOT NULL DEFAULT 'vendor_type3_components_unverified',
 snapshot_status TEXT NOT NULL DEFAULT 'single_response_snapshot'
);
CREATE INDEX IF NOT EXISTS idx_adjusted_price_batches_instrument
 ON instrument_adjusted_price_batches(ins_code,provider,retrieved_at);
CREATE TABLE IF NOT EXISTS instrument_adjusted_price_batch_state (
 ins_code TEXT NOT NULL,
 provider TEXT NOT NULL,
 active_batch_id TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(ins_code,provider),
 FOREIGN KEY(active_batch_id) REFERENCES instrument_adjusted_price_batches(batch_id)
);
CREATE INDEX IF NOT EXISTS idx_adjusted_price_batch_state_active
 ON instrument_adjusted_price_batch_state(active_batch_id);
"""


CREATE TABLE IF NOT EXISTS brsapi_index_snapshots (
 index_type INTEGER NOT NULL, index_name TEXT NOT NULL, observed_at TEXT NOT NULL,
 observed_date TEXT, observed_time TEXT, state TEXT, index_value NUMERIC,
 index_change NUMERIC, index_change_percent NUMERIC, index_equal_weight NUMERIC,
 index_equal_weight_change NUMERIC, market_value NUMERIC, market_value_main NUMERIC,
 market_value_base NUMERIC, trades_count INTEGER, volume INTEGER, value NUMERIC,
 source_url TEXT NOT NULL, raw_json TEXT, retrieved_at TEXT NOT NULL,
 PRIMARY KEY(index_type,index_name,observed_at)
);

CREATE TABLE IF NOT EXISTS brsapi_request_usage (
 request_date TEXT PRIMARY KEY, request_count INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL
);
"""
