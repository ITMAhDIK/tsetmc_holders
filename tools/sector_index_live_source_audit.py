"""Read-only operational audit for TSETMC sector-index source databases.

The tool never runs migrations, writes to SQLite, checkpoints WAL, or fetches
market data. Expensive integrity checks are opt-in. Output files are written
only to the caller-selected report path.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

TABLES = {
    "companies": {
        "id": "ins_code", "date": None, "keys": ("ins_code",),
        "nulls": ("ins_code", "symbol", "name", "cisin", "total_shares_current"),
        "numeric": ("total_shares_current",),
    },
    "equity_universe": {
        "id": "ins_code", "date": None, "keys": ("ins_code",),
        "nulls": ("ins_code", "market", "kind", "decision", "symbol", "cisin"),
        "numeric": (),
    },
    "trading_days": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date"),
        "nulls": ("ins_code", "date", "p_closing", "p_last", "p_first", "p_min",
                  "p_max", "p_yesterday", "volume", "value", "trades_count"),
        "numeric": ("p_closing", "p_last", "p_first", "p_min", "p_max",
                    "volume", "value", "trades_count"),
    },
    "company_share_counts": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date"),
        "nulls": ("ins_code", "date", "total_shares", "basis", "data_available",
                  "effective_date", "source_url"),
        "numeric": ("total_shares", "previous_total_shares", "total_shares_change"),
    },
    "company_daily": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date"),
        "nulls": ("ins_code", "date", "total_company_shares", "total_shares_basis"),
        "numeric": ("total_company_shares", "previous_total_company_shares"),
    },
    "instrument_classifications": {
        "id": "ins_code", "date": "retrieved_at", "keys": ("ins_code",),
        "nulls": ("ins_code", "c_sec_val", "l_sec_val", "c_so_sec_val",
                  "l_so_sec_val", "source_endpoint", "source_url", "retrieved_at"),
        "numeric": (),
    },
    "instrument_classification_history": {
        "id": "ins_code", "date": "observed_at", "keys": ("ins_code", "observed_at"),
        "nulls": ("ins_code", "observed_at", "membership_basis", "quality_status",
                  "source_endpoint", "source_url"),
        "numeric": (),
    },
    "instrument_adjusted_prices": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date", "provider"),
        "nulls": ("ins_code", "date", "close", "provider", "source_endpoint", "source_url"),
        "numeric": ("open", "high", "low", "close", "volume"),
    },
    "instrument_adjusted_price_batches": {
        "id": "ins_code", "date": "retrieved_at", "keys": ("batch_id",),
        "nulls": ("batch_id", "ins_code", "provider", "source_endpoint", "source_url",
                  "retrieved_at", "content_sha256", "semantics_status", "snapshot_status"),
        "numeric": ("row_count", "overlap_compared_rows", "overlap_changed_rows",
                    "history_revision_detected"),
    },
    "instrument_investor_flow_daily": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date", "provider"),
        "nulls": ("ins_code", "date", "provider", "source_endpoint", "source_url"),
        "numeric": ("buy_count_individual", "buy_count_legal", "sell_count_individual",
                    "sell_count_legal", "buy_volume_individual", "buy_volume_legal",
                    "sell_volume_individual", "sell_volume_legal", "buy_value_individual",
                    "buy_value_legal", "sell_value_individual", "sell_value_legal",
                    "net_individual_flow_value", "net_legal_flow_value"),
    },
    "instrument_return_daily": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date", "methodology_version"),
        "nulls": ("ins_code", "date", "methodology_version", "quality_status", "calculated_at"),
        "numeric": ("price_close", "previous_price_close", "price_return",
                    "price_return_index", "cash_dividend_per_share", "dividend_event_count",
                    "corporate_action_factor", "total_return", "total_return_index", "adjusted_close"),
    },
    "instrument_relative_strength_daily": {
        "id": "ins_code", "date": "date",
        "keys": ("ins_code", "date", "benchmark_id", "horizon_sessions", "methodology_version"),
        "nulls": ("ins_code", "date", "benchmark_id", "benchmark_type",
                  "horizon_sessions", "methodology_version", "quality_status"),
        "numeric": ("horizon_sessions", "instrument_cumulative_return",
                    "benchmark_cumulative_return", "relative_strength",
                    "relative_strength_rank", "observations_count"),
    },
    "group_rotation_daily": {
        "id": "group_code", "date": "date",
        "keys": ("group_level", "group_code", "date", "horizon_sessions",
                 "benchmark_id", "methodology_version"),
        "nulls": ("group_level", "group_code", "date", "benchmark_id",
                  "methodology_version", "quality_status"),
        "numeric": ("horizon_sessions", "relative_strength", "rank", "rank_change",
                    "constituents_expected", "constituents_with_data", "coverage_ratio",
                    "group_total_return", "cap_weighted_return", "net_individual_flow_value",
                    "net_legal_flow_value", "flow_coverage_ratio", "advance_count",
                    "decline_count", "flat_count"),
    },
    "market_indices": {
        "id": "index_code", "date": "retrieved_at", "keys": ("index_code",),
        "nulls": ("index_code", "market", "index_name", "index_kind", "provider"),
        "numeric": ("active",),
    },
    "market_index_daily": {
        "id": "index_code", "date": "date", "keys": ("index_code", "date", "provider"),
        "nulls": ("index_code", "date", "index_close", "provider", "source_url", "quality_status"),
        "numeric": ("index_close", "index_low", "index_high"),
    },
    "corporate_actions": {
        "id": "ins_code", "date": "effective_date",
        "keys": ("ins_code", "date", "action_type", "source_endpoint"),
        "nulls": ("ins_code", "date", "event_date", "effective_date", "action_type",
                  "old_total_shares", "new_total_shares", "ratio",
                  "source_endpoint", "source_url", "verification_status"),
        "numeric": ("old_total_shares", "new_total_shares",
                    "share_change_amount", "ratio"),
    },
    "price_adjustment_observations": {
        "id": "ins_code", "date": "date", "keys": ("ins_code", "date"),
        "nulls": ("ins_code", "date", "p_closing_adjusted",
                  "p_closing_not_adjusted", "source_url", "raw_json"),
        "numeric": ("p_closing_adjusted", "p_closing_not_adjusted"),
    },
    "dividend_notices": {
        "id": "ins_code", "date": "announcement_date",
        "keys": ("ins_code", "source_notice_id"),
        "nulls": ("ins_code", "source_notice_id", "announcement_date",
                  "assembly_date", "ex_date", "payment_date", "dps",
                  "approval_status", "verification_status", "source_url"),
        "numeric": ("dps",),
    },
    "collection_coverage": {
        "id": "ins_code", "date": "updated_at",
        "keys": ("ins_code", "endpoint", "request_key"),
        "nulls": ("ins_code", "endpoint", "request_key", "status", "updated_at"),
        "numeric": ("rows",),
    },
    "data_gaps": {
        "id": "ins_code", "date": "date_from", "keys": ("id",),
        "nulls": ("id", "ins_code", "date_from", "date_to", "data_available", "reason"),
        "numeric": ("shareholder_id",),
    },
    "source_observations": {
        "id": "ins_code", "date": "row_date",
        "keys": ("ins_code", "endpoint", "id_scheme", "source_id", "row_date"),
        "nulls": ("ins_code", "endpoint", "id_scheme", "source_id", "row_date",
                  "shares", "percent", "raw_json"),
        "numeric": ("shares", "percent", "change_amount"),
    },
}
ELIGIBLE_WHERE = (
    "decision='eligible' AND kind='ordinary_equity' "
    "AND market IN ('TSE','IFB','IFB_BASE')"
)
INS_CODE_SQL = (
    "NOT (length(CAST({col} AS TEXT)) BETWEEN 14 AND 17 "
    "AND CAST({col} AS TEXT) NOT GLOB '*[^0-9]*')"
)


def qident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def open_readonly(path: str | Path) -> sqlite3.Connection:
    absolute = Path(path).expanduser().resolve()
    if not absolute.is_file():
        raise FileNotFoundError(str(absolute))
    connection = sqlite3.connect(absolute.as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _schema(conn: sqlite3.Connection, table: str) -> dict[str, Any]:
    table_q = qident(table)
    columns = [dict(row) for row in conn.execute(f"PRAGMA table_info({table_q})")]
    indexes = []
    for index in conn.execute(f"PRAGMA index_list({table_q})"):
        index_item = dict(index)
        index_item["columns"] = [
            str(item[2]) for item in conn.execute(
                f"PRAGMA index_info({qident(str(index['name']))})"
            )
        ]
        indexes.append(index_item)
    foreign_keys = [
        dict(row) for row in conn.execute(f"PRAGMA foreign_key_list({table_q})")
    ]
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return {
        "create_sql": ddl_row[0] if ddl_row else None,
        "columns": columns,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }


def _table_metrics(
    conn: sqlite3.Connection,
    table: str,
    config: dict[str, Any],
    *,
    sample_limit: int,
) -> dict[str, Any]:
    table_q = qident(table)
    columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table_q})")}
    id_col = config["id"] if config["id"] in columns else None
    date_col = config["date"] if config["date"] in columns else None

    date_expr = qident(date_col) if date_col else None
    if table == "corporate_actions":
        candidates = [name for name in ("effective_date", "event_date", "date") if name in columns]
        date_expr = "COALESCE(" + ",".join(qident(name) for name in candidates) + ")" if candidates else None

    select = ["COUNT(*) AS row_count"]
    if id_col:
        select.append(f"COUNT(DISTINCT {qident(id_col)}) AS instrument_count")
    if date_expr:
        select.append(f"COUNT(DISTINCT {date_expr}) AS distinct_date_count")
        select.append(f"MIN({date_expr}) AS first_date")
        select.append(f"MAX({date_expr}) AS last_date")
    base = conn.execute(f"SELECT {', '.join(select)} FROM {table_q}").fetchone()
    row_count = int(base["row_count"])

    null_columns = [name for name in config["nulls"] if name in columns]
    nulls: dict[str, Any] = {}
    if null_columns:
        expressions = [
            f"SUM(CASE WHEN {qident(name)} IS NULL THEN 1 ELSE 0 END) AS {qident(name)}"
            for name in null_columns
        ]
        row = conn.execute(f"SELECT {', '.join(expressions)} FROM {table_q}").fetchone()
        for name in null_columns:
            count = int(row[name] or 0)
            nulls[name] = {
                "count": count,
                "percent": (100.0 * count / row_count) if row_count else None,
            }

    nonpositive: dict[str, int] = {}
    for name in config["numeric"]:
        if name in columns:
            value = conn.execute(
                f"SELECT COUNT(*) FROM {table_q} "
                f"WHERE {qident(name)} IS NOT NULL AND CAST({qident(name)} AS REAL)<=0"
            ).fetchone()[0]
            nonpositive[name] = int(value)

    invalid_date_count = None
    if date_expr:
        value = conn.execute(
            f"SELECT COUNT(*) FROM {table_q} WHERE {date_expr} IS NOT NULL "
            f"AND date({date_expr}) IS NULL"
        ).fetchone()[0]
        invalid_date_count = int(value)

    invalid_id_count = None
    if id_col:
        value = conn.execute(
            f"SELECT COUNT(*) FROM {table_q} WHERE {qident(id_col)} IS NOT NULL "
            f"AND {INS_CODE_SQL.format(col=qident(id_col))}"
        ).fetchone()[0]
        invalid_id_count = int(value)

    keys = tuple(key for key in config["keys"] if key in columns)
    duplicate_info: dict[str, Any] = {
        "logical_key": list(keys),
        "duplicate_group_count": None,
        "duplicate_extra_row_count": None,
        "examples": [],
    }
    if keys:
        group_cols = ",".join(qident(key) for key in keys)
        duplicate_info["duplicate_group_count"] = int(conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM {table_q} GROUP BY {group_cols} HAVING COUNT(*)>1)"
        ).fetchone()[0])
        duplicate_info["duplicate_extra_row_count"] = int(conn.execute(
            f"SELECT COALESCE(SUM(n-1),0) FROM "
            f"(SELECT COUNT(*) AS n FROM {table_q} GROUP BY {group_cols} HAVING COUNT(*)>1)"
        ).fetchone()[0])
        duplicate_info["examples"] = [
            dict(row) for row in conn.execute(
                f"SELECT {group_cols},COUNT(*) AS duplicate_count FROM {table_q} "
                f"GROUP BY {group_cols} HAVING COUNT(*)>1 LIMIT ?", (sample_limit,)
            )
        ]

    index_prefix_coverage = False
    if keys:
        for index in conn.execute(f"PRAGMA index_list({table_q})"):
            index_cols = [
                str(row[2]) for row in conn.execute(
                    f"PRAGMA index_info({qident(str(index['name']))})"
                )
            ]
            if tuple(index_cols[:len(keys)]) == keys:
                index_prefix_coverage = True
                break

    return {
        "row_count": row_count,
        "distinct_instrument_count": int(base["instrument_count"]) if id_col else None,
        "distinct_date_count": int(base["distinct_date_count"]) if date_expr else None,
        "first_date": base["first_date"] if date_expr else None,
        "last_date": base["last_date"] if date_expr else None,
        "nulls": nulls,
        "nonpositive_numeric_counts": nonpositive,
        "invalid_date_count": invalid_date_count,
        "invalid_ins_code_count": invalid_id_count,
        "duplicate_logical_keys": duplicate_info,
        "logical_key_index_covered": index_prefix_coverage if keys else None,
    }


def _load_reference(path_text: str) -> tuple[str, set[str]]:
    if "=" in path_text:
        label, path = path_text.split("=", 1)
    else:
        label, path = Path(path_text).stem, path_text
    payload = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    instruments = payload.get("instruments", {})
    if not isinstance(instruments, dict):
        raise ValueError(f"reference {label!r} must contain an instruments object")
    ids: set[str] = set()
    for key, row in instruments.items():
        ins_code = str(row.get("ins_code") or key).strip() if isinstance(row, dict) else str(key).strip()
        if ins_code:
            ids.add(ins_code)
    return label, ids


def _universe_report(
    conn: sqlite3.Connection,
    tables: set[str],
    reference_args: Iterable[str],
    sample_limit: int,
) -> dict[str, Any]:
    if "equity_universe" not in tables:
        return {"status": "missing_equity_universe"}
    table_q = qident("equity_universe")
    rows = [
        dict(row) for row in conn.execute(
            f"SELECT market,kind,decision,COUNT(*) AS instruments FROM {table_q} "
            "GROUP BY market,kind,decision ORDER BY market,kind,decision"
        )
    ]
    eligible_count = int(conn.execute(
        f"SELECT COUNT(*) FROM {table_q} WHERE {ELIGIBLE_WHERE}"
    ).fetchone()[0])
    classification = {
        "status": "classification_table_missing",
        "total_rows": 0,
        "eligible_with_sector_code": 0,
        "eligible_missing_sector_code": eligible_count,
        "eligible_distinct_group_count": 0,
    }
    unresolved = []
    if "instrument_classifications" in tables:
        class_q = qident("instrument_classifications")
        classification["status"] = "available"
        classification["total_rows"] = int(conn.execute(
            f"SELECT COUNT(*) FROM {class_q}"
        ).fetchone()[0])
        classification["eligible_with_sector_code"] = int(conn.execute(f"""
            SELECT COUNT(*) FROM {table_q} e
            JOIN {class_q} c ON c.ins_code=e.ins_code
            WHERE {ELIGIBLE_WHERE}
              AND c.c_sec_val IS NOT NULL AND TRIM(c.c_sec_val)<>''
        """).fetchone()[0])
        classification["eligible_missing_sector_code"] = max(
            0, eligible_count - classification["eligible_with_sector_code"]
        )
        classification["eligible_distinct_group_count"] = int(conn.execute(f"""
            SELECT COUNT(DISTINCT c.c_sec_val) FROM {table_q} e
            JOIN {class_q} c ON c.ins_code=e.ins_code
            WHERE {ELIGIBLE_WHERE}
              AND c.c_sec_val IS NOT NULL AND TRIM(c.c_sec_val)<>''
        """).fetchone()[0])
        unresolved = [
            dict(row) for row in conn.execute(f"""
                SELECT e.ins_code,e.symbol,e.name,e.cisin,e.market,e.kind,e.decision,
                       e.classification_reason
                FROM {table_q} e LEFT JOIN {class_q} c ON c.ins_code=e.ins_code
                WHERE {ELIGIBLE_WHERE}
                  AND (c.ins_code IS NULL OR c.c_sec_val IS NULL OR TRIM(c.c_sec_val)='')
                ORDER BY e.ins_code LIMIT ?
            """, (sample_limit,))
        ]
    else:
        unresolved = [
            dict(row) for row in conn.execute(f"""
                SELECT ins_code,symbol,name,cisin,market,kind,decision,classification_reason
                FROM {table_q} WHERE {ELIGIBLE_WHERE} ORDER BY ins_code LIMIT ?
            """, (sample_limit,))
        ]

    eligible_ids = {
        str(row[0]) for row in conn.execute(
            f"SELECT ins_code FROM {table_q} WHERE {ELIGIBLE_WHERE}"
        ) if row[0] is not None
    }
    comparisons = []
    for reference_arg in reference_args:
        label, reference_ids = _load_reference(reference_arg)
        matched = eligible_ids & reference_ids
        missing = eligible_ids - reference_ids
        extra = reference_ids - eligible_ids
        comparisons.append({
            "reference": label,
            "reference_count": len(reference_ids),
            "eligible_count": len(eligible_ids),
            "matched_count": len(matched),
            "eligible_missing_from_reference_count": len(missing),
            "reference_not_in_eligible_count": len(extra),
            "matched_ins_codes": sorted(matched),
            "eligible_missing_ins_codes": sorted(missing),
            "reference_not_in_eligible_ins_codes": sorted(extra),
        })

    # Full audit registers: keep each instrument keyed by ins_code. Current
    # cSecVal/lSecVal is explicitly a snapshot, not effective-dated membership.
    price_register = []
    if "trading_days" in tables:
        trade_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(trading_days)")}
        close_expr = "t.p_closing" if "p_closing" in trade_cols else "NULL"
        class_join = (
            f"LEFT JOIN {qident('instrument_classifications')} c ON c.ins_code=e.ins_code"
            if "instrument_classifications" in tables else ""
        )
        sector_expr = "c.c_sec_val" if "instrument_classifications" in tables else "NULL"
        sector_name_expr = "c.l_sec_val" if "instrument_classifications" in tables else "NULL"
        price_register = [
            dict(row) for row in conn.execute(f"""
                SELECT e.ins_code,e.symbol,e.market,{sector_expr} AS current_group_code,
                       {sector_name_expr} AS current_group_name,
                       COUNT(t.date) AS price_row_count,MIN(t.date) AS first_price_date,
                       MAX(t.date) AS last_price_date,
                       SUM(CASE WHEN t.date IS NOT NULL AND (
                                    {close_expr} IS NULL OR CAST({close_expr} AS REAL)<=0
                                ) THEN 1 ELSE 0 END) AS invalid_close_count
                FROM {table_q} e {class_join}
                LEFT JOIN trading_days t ON t.ins_code=e.ins_code
                WHERE {ELIGIBLE_WHERE}
                GROUP BY e.ins_code,e.symbol,e.market,{sector_expr},{sector_name_expr}
                ORDER BY e.ins_code
            """)
        ]

    group_register = []
    classification_conflicts = []
    if "instrument_classifications" in tables:
        class_q = qident("instrument_classifications")
        group_register = [
            dict(row) for row in conn.execute(f"""
                SELECT c.c_sec_val AS group_code,c.l_sec_val AS group_name,
                       COUNT(DISTINCT e.ins_code) AS eligible_instrument_count,
                       COUNT(DISTINCT CASE WHEN e.market='TSE' THEN e.ins_code END) AS tse_instrument_count,
                       COUNT(DISTINCT CASE WHEN e.market='IFB' THEN e.ins_code END) AS ifb_instrument_count,
                       COUNT(DISTINCT CASE WHEN e.market='IFB_BASE' THEN e.ins_code END) AS ifb_base_instrument_count
                FROM {table_q} e JOIN {class_q} c ON c.ins_code=e.ins_code
                WHERE {ELIGIBLE_WHERE} AND c.c_sec_val IS NOT NULL AND TRIM(c.c_sec_val)<>''
                GROUP BY c.c_sec_val,c.l_sec_val ORDER BY c.c_sec_val,c.l_sec_val
            """)
        ]
        universe_cols = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table_q})")}
        universe_group_code_expr = "e.cSecVal" if "cSecVal" in universe_cols else "NULL"
        universe_group_name_expr = "e.lSecVal" if "lSecVal" in universe_cols else "NULL"
        if {"cSecVal", "lSecVal"}.issubset(universe_cols):
            conflict_predicate = (
                "COALESCE(TRIM(e.cSecVal),'')<>COALESCE(TRIM(c.c_sec_val),'') "
                "OR COALESCE(TRIM(e.lSecVal),'')<>COALESCE(TRIM(c.l_sec_val),'')"
            )
        elif "cSecVal" in universe_cols:
            conflict_predicate = "COALESCE(TRIM(e.cSecVal),'')<>COALESCE(TRIM(c.c_sec_val),'')"
        else:
            conflict_predicate = "0"
        classification_conflicts = [
            dict(row) for row in conn.execute(f"""
                SELECT e.ins_code,e.symbol,{universe_group_code_expr} AS universe_group_code,
                       c.c_sec_val AS classification_group_code,
                       {universe_group_name_expr} AS universe_group_name,
                       c.l_sec_val AS classification_group_name
                FROM {table_q} e JOIN {class_q} c ON c.ins_code=e.ins_code
                WHERE {ELIGIBLE_WHERE} AND ({conflict_predicate})
                ORDER BY e.ins_code
            """)
        ]

    share_history = {}
    if "company_share_counts" in tables:
        share_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(company_share_counts)")}
        basis_expr = "COALESCE(basis,'NULL')" if "basis" in share_cols else "'basis_column_missing'"
        available_expr = "COALESCE(CAST(data_available AS TEXT),'NULL')" if "data_available" in share_cols else "'availability_column_missing'"
        share_history["raw_company_share_counts_by_basis"] = [
            dict(row) for row in conn.execute(f"""
                SELECT {basis_expr} AS basis,{available_expr} AS data_available,
                       COUNT(*) AS rows,COUNT(DISTINCT ins_code) AS instruments,
                       MIN(date) AS first_date,MAX(date) AS last_date
                FROM company_share_counts GROUP BY {basis_expr},{available_expr}
                ORDER BY basis,data_available
            """)
        ]
    if "company_daily" in tables:
        daily_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(company_daily)")}
        basis_expr = "COALESCE(total_shares_basis,'NULL')" if "total_shares_basis" in daily_cols else "'basis_column_missing'"
        age_expr = "age_trading_sessions" if "age_trading_sessions" in daily_cols else "NULL"
        share_history["engine_facing_company_daily_by_basis"] = [
            dict(row) for row in conn.execute(f"""
                SELECT {basis_expr} AS basis,COUNT(*) AS rows,
                       COUNT(DISTINCT ins_code) AS instruments,MIN(date) AS first_date,
                       MAX(date) AS last_date,MIN({age_expr}) AS min_age_trading_sessions,
                       MAX({age_expr}) AS max_age_trading_sessions
                FROM company_daily GROUP BY {basis_expr} ORDER BY basis
            """)
        ]
        if "trading_days" in tables:
            share_history["price_date_point_in_time_share_join"] = dict(conn.execute(f"""
                SELECT COUNT(*) AS eligible_price_rows,
                       SUM(CASE WHEN d.ins_code IS NOT NULL THEN 1 ELSE 0 END) AS price_rows_with_share_record,
                       SUM(CASE WHEN d.ins_code IS NULL THEN 1 ELSE 0 END) AS price_rows_without_share_record,
                       SUM(CASE WHEN d.total_shares_basis='dated_instrument_history'
                                 AND d.total_company_shares>0 THEN 1 ELSE 0 END) AS directly_observed_share_rows,
                       SUM(CASE WHEN d.total_shares_basis<>'dated_instrument_history'
                                 OR d.total_shares_basis IS NULL THEN 1 ELSE 0 END) AS non_direct_or_unlabelled_share_rows
                FROM trading_days t JOIN {table_q} e ON e.ins_code=t.ins_code
                LEFT JOIN company_daily d ON d.ins_code=t.ins_code AND d.date=t.date
                WHERE {ELIGIBLE_WHERE}
            """).fetchone()) if "ins_code" in daily_cols and "date" in daily_cols else {}
    action_evidence = {}
    if "corporate_actions" in tables:
        action_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(corporate_actions)")}
        source_expr = "COALESCE(source_endpoint,'NULL')" if "source_endpoint" in action_cols else "'source_column_missing'"
        verify_expr = "COALESCE(verification_status,'NULL')" if "verification_status" in action_cols else "'verification_column_missing'"
        event_date_cols = [name for name in ("effective_date", "event_date", "date") if name in action_cols]
        event_date_expr = (
            "COALESCE(" + ",".join(qident(name) for name in event_date_cols) + ")"
            if event_date_cols else "NULL"
        )
        action_evidence["corporate_actions_by_source_and_verification"] = [
            dict(row) for row in conn.execute(f"""
                SELECT {source_expr} AS source,{verify_expr} AS verification_status,
                       COUNT(*) AS rows,COUNT(DISTINCT ins_code) AS instruments,
                       MIN({event_date_expr}) AS first_effective_or_event_date,
                       MAX({event_date_expr}) AS last_effective_or_event_date
                FROM corporate_actions GROUP BY {source_expr},{verify_expr}
                ORDER BY source,verification_status
            """)
        ]
    if "price_adjustment_observations" in tables:
        action_evidence["price_adjustment_observations"] = dict(conn.execute("""
            SELECT COUNT(*) AS rows,COUNT(DISTINCT ins_code) AS instruments,
                   MIN(date) AS first_date,MAX(date) AS last_date
            FROM price_adjustment_observations
        """).fetchone())
    dividend_evidence = {}
    if "dividend_notices" in tables:
        dividend_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(dividend_notices)")}
        verification_expr = "COALESCE(verification_status,'NULL')" if "verification_status" in dividend_cols else "'verification_column_missing'"
        ex_expr = "ex_date" if "ex_date" in dividend_cols else "NULL"
        dps_expr = "dps" if "dps" in dividend_cols else "NULL"
        dividend_evidence = {
            "notice_counts_by_verification": [
                dict(row) for row in conn.execute(f"""
                    SELECT {verification_expr} AS verification_status,COUNT(*) AS rows,
                           COUNT(DISTINCT ins_code) AS instruments,
                           SUM(CASE WHEN {ex_expr} IS NOT NULL AND TRIM(CAST({ex_expr} AS TEXT))<>'' THEN 1 ELSE 0 END) AS rows_with_ex_date,
                           SUM(CASE WHEN {dps_expr} IS NOT NULL AND CAST({dps_expr} AS REAL)>0 THEN 1 ELSE 0 END) AS rows_with_positive_dps
                    FROM dividend_notices GROUP BY {verification_expr}
                    ORDER BY verification_status
                """)
            ],
            "verified_cash_dividend_event_count": 0,
            "limitation": "dividend_notices are not automatically verified cash-dividend events",
        }
    excluded_register = [
        dict(row) for row in conn.execute(f"""
            SELECT ins_code,symbol,name,market,kind,decision,classification_reason
            FROM {table_q}
            WHERE NOT ({ELIGIBLE_WHERE})
            ORDER BY decision,market,kind,ins_code
        """)
    ]

    return {
        "universe_row_count": int(conn.execute(f"SELECT COUNT(*) FROM {table_q}").fetchone()[0]),
        "market_kind_decision_counts": rows,
        "eligible_ordinary_equity_count": eligible_count,
        "eligibility_policy": ELIGIBLE_WHERE,
        "classification": classification,
        "unresolved_current_classification_sample": unresolved,
        "unresolved_sample_limit": sample_limit,
        "unresolved_current_classification_ids": [
            str(row[0]) for row in conn.execute(f"""
                SELECT e.ins_code FROM {table_q} e
                LEFT JOIN {qident('instrument_classifications')} c ON c.ins_code=e.ins_code
                WHERE {ELIGIBLE_WHERE}
                  AND (c.ins_code IS NULL OR c.c_sec_val IS NULL OR TRIM(c.c_sec_val)='')
                ORDER BY e.ins_code
            """)
        ] if "instrument_classifications" in tables else sorted(eligible_ids),
        "current_group_register": group_register,
        "current_classification_conflicts": classification_conflicts,
        "price_coverage_by_eligible_instrument": price_register,
        "issued_share_history": share_history,
        "corporate_action_evidence": action_evidence,
        "dividend_evidence": dividend_evidence,
        "excluded_instrument_register": excluded_register,
        "reference_comparisons": comparisons,
    }


def audit_database(
    database: str | Path,
    *,
    reference_args: Iterable[str] = (),
    include_quick_check: bool = False,
    include_integrity_check: bool = False,
    sample_limit: int = 100,
) -> dict[str, Any]:
    absolute = Path(database).expanduser().resolve()
    conn = open_readonly(absolute)
    try:
        tables = _table_names(conn)
        db_list = [dict(row) for row in conn.execute("PRAGMA database_list")]
        pragma = {
            "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
            "page_count": int(conn.execute("PRAGMA page_count").fetchone()[0]),
            "page_size": int(conn.execute("PRAGMA page_size").fetchone()[0]),
            "freelist_count": int(conn.execute("PRAGMA freelist_count").fetchone()[0]),
            "user_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
            "database_list": db_list,
        }
        table_reports = {}
        schemas = {}
        for table in TABLES:
            if table in tables:
                schemas[table] = _schema(conn, table)
                table_reports[table] = _table_metrics(
                    conn, table, TABLES[table], sample_limit=sample_limit
                )

        checks = {
            "quick_check": None,
            "integrity_check": None,
            "not_run_reason": "expensive full-database scans are opt-in to protect production load",
        }
        if include_quick_check:
            checks["quick_check"] = [row[0] for row in conn.execute("PRAGMA quick_check")]
        if include_integrity_check:
            checks["integrity_check"] = [row[0] for row in conn.execute("PRAGMA integrity_check")]

        stat = absolute.stat()
        sidecars = {}
        for suffix in ("-wal", "-shm"):
            candidate = Path(str(absolute) + suffix)
            sidecars[suffix.lstrip("-")] = {
                "exists": candidate.exists(),
                "size_bytes": candidate.stat().st_size if candidate.exists() else 0,
            }
        return {
            "audit_created_at": datetime.now(timezone.utc).isoformat(),
            "audit_kind": "read_only_sqlite_schema_and_quality_audit",
            "read_only": True,
            "database_file": {
                "path": str(absolute),
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                "wal_shm": sidecars,
            },
            "sqlite": pragma,
            "schema": schemas,
            "tables": table_reports,
            "universe": _universe_report(conn, tables, reference_args, sample_limit),
            "integrity_checks": checks,
            "limitations": [
                "This report is a snapshot of one file opened read-only; confirm the path against active container mounts and process configuration.",
                "No online backup is created and no WAL checkpoint is requested.",
                "Full integrity_check is not run unless explicitly requested.",
                "Tables outside the sector-index input scope are listed in schema only when present in TABLES.",
            ],
        }
    finally:
        conn.close()



def render_markdown(report: dict[str, Any]) -> str:
    db = report.get("database_file", {})
    sqlite_meta = report.get("sqlite", {})
    universe = report.get("universe", {})
    lines = [
        "# Read-only Sector Index Source Audit",
        "",
        f"- Generated: {report.get('audit_created_at')}",
        f"- Database: {db.get('path')}",
        f"- Size: {db.get('size_bytes')} bytes",
        f"- Journal mode: {sqlite_meta.get('journal_mode')}",
        f"- Page count / size: {sqlite_meta.get('page_count')} / {sqlite_meta.get('page_size')}",
        f"- Read-only: {report.get('read_only')}",
        "",
        "## Instrument universe",
        "",
        f"- Rows: {universe.get('universe_row_count')}",
        f"- Eligible ordinary equities: {universe.get('eligible_ordinary_equity_count')}",
        f"- Unresolved current classifications: {len(universe.get('unresolved_current_classification_ids', []))}",
        f"- Current groups: {len(universe.get('current_group_register', []))}",
        f"- Classification conflicts: {len(universe.get('current_classification_conflicts', []))}",
        "",
        "## Current group register",
        "",
        "| Group code | Group name | Eligible | TSE | IFB | IFB base |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for row in universe.get("current_group_register", []):
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            row.get("group_code"), row.get("group_name"), row.get("eligible_instrument_count"),
            row.get("tse_instrument_count"), row.get("ifb_instrument_count"), row.get("ifb_base_instrument_count")
        ))
    lines.extend([
        "",
        "## Table inventory",
        "",
        "| Table | Rows | Instruments | First date | Last date | Duplicate extra rows |",
        "|---|---:|---:|---|---|---:|",
    ])
    for table, metrics in report.get("tables", {}).items():
        duplicate = metrics.get("duplicate_logical_keys", {})
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            table, metrics.get("row_count"), metrics.get("distinct_instrument_count"),
            metrics.get("first_date"), metrics.get("last_date"),
            duplicate.get("duplicate_extra_row_count"),
        ))
    lines.extend(["", "## Share history evidence", ""])
    for label, rows in universe.get("issued_share_history", {}).items():
        lines.append(f"### {label}")
        if isinstance(rows, list):
            lines.extend(["", "| Basis | Availability | Rows | Instruments | First date | Last date |",
                          "|---|---|---:|---:|---|---|"])
            for row in rows:
                lines.append("| %s | %s | %s | %s | %s | %s |" % (
                    row.get("basis"), row.get("data_available", "—"), row.get("rows"),
                    row.get("instruments"), row.get("first_date"), row.get("last_date"),
                ))
        else:
            lines.extend(["", json.dumps(rows, ensure_ascii=False, sort_keys=True)])
        lines.append("")
    dividend = universe.get("dividend_evidence", {})
    lines.extend(["## Dividend evidence", "",
                  f"- Verified cash-dividend events: {dividend.get('verified_cash_dividend_event_count', 0)}",
                  f"- Limitation: {dividend.get('limitation', 'not reported')}", "",
                  "## Limitations", ""])
    lines.extend(f"- {item}" for item in report.get("limitations", []))
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="explicit SQLite source path; opened with mode=ro")
    parser.add_argument("--reference", action="append", default=[], metavar="[LABEL=]PATH",
                        help="instrument reference JSON; repeat for base and enriched references")
    parser.add_argument("--output", default=None, help="optional JSON report path; must not exist")
    parser.add_argument("--output-md", default=None, help="optional Markdown summary path; must not exist")
    parser.add_argument("--sample-limit", type=int, default=100)
    parser.add_argument("--quick-check", action="store_true", help="run PRAGMA quick_check")
    parser.add_argument("--integrity-check", action="store_true",
                        help="run full PRAGMA integrity_check (potentially expensive on large databases)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.sample_limit < 1:
        print("sample-limit must be positive", file=sys.stderr)
        return 2
    outputs = []
    for value in (args.output, args.output_md):
        if value:
            target = Path(value).expanduser().absolute()
            if target in outputs:
                print("output paths must be different", file=sys.stderr)
                return 2
            if target.exists():
                print(f"refusing to overwrite existing output: {target}", file=sys.stderr)
                return 2
            if not target.parent.is_dir():
                print(f"output directory does not exist: {target.parent}", file=sys.stderr)
                return 2
            outputs.append(target)
    try:
        report = audit_database(
            args.database,
            reference_args=args.reference,
            include_quick_check=args.quick_check,
            include_integrity_check=args.integrity_check,
            sample_limit=args.sample_limit,
        )
    except Exception as exc:
        print(f"read-only source audit failed: {exc}", file=sys.stderr)
        return 1
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    markdown = render_markdown(report)
    created = []
    try:
        if args.output:
            target = Path(args.output).expanduser().absolute()
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created.append(target)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(rendered)
        else:
            print(rendered)
        if args.output_md:
            target = Path(args.output_md).expanduser().absolute()
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created.append(target)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(markdown)
    except BaseException:
        for target in created:
            try:
                target.unlink()
            except OSError:
                pass
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
