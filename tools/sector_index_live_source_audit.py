"""Read-only operational audit for TSETMC sector-index source databases.

The tool never runs migrations, writes to SQLite, checkpoints WAL, or fetches
market data. Expensive integrity checks are opt-in. Output files are written
only to the caller-selected report path.
"""
from __future__ import annotations

import argparse
import json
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

    return {
        "universe_row_count": int(conn.execute(f"SELECT COUNT(*) FROM {table_q}").fetchone()[0]),
        "market_kind_decision_counts": rows,
        "eligible_ordinary_equity_count": eligible_count,
        "eligibility_policy": ELIGIBLE_WHERE,
        "classification": classification,
        "unresolved_current_classification_sample": unresolved,
        "unresolved_sample_limit": sample_limit,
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="explicit SQLite source path; opened with mode=ro")
    parser.add_argument("--reference", action="append", default=[], metavar="[LABEL=]PATH",
                        help="instrument reference JSON; repeat for base and enriched references")
    parser.add_argument("--output", default=None, help="optional JSON report path (only this output file is written)")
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
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).expanduser().write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
