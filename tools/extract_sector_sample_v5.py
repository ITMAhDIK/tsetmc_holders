#!/usr/bin/env python3
"""Create a small, schema-preserving v5/v6 sector-index SQLite sample.

The source must be an operator-prepared SQLite snapshot. It is opened read-only
under one read transaction. The output contains every eligible ordinary equity
ever observed in the selected sector(s), including forward-only membership
history, raw prices, issued shares, type-3 adjusted candles with batch lineage,
corporate-action evidence, and official TSE/IFB index series.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from datetime import datetime, timezone

BENCHMARK_CODES = ("32097828799138957", "43685683301327984")
ELIGIBLE_MARKETS = ("TSE", "IFB", "IFB_BASE")
INSTRUMENT_TABLES = (
    "companies",
    "equity_universe",
    "trading_days",
    "company_share_counts",
    "instrument_classification_history",
    "instrument_classifications",
    "instrument_adjusted_prices",
    "instrument_adjusted_price_batches",
    "instrument_adjusted_price_batch_state",
    "instrument_investor_flow_daily",
    "instrument_return_daily",
    "instrument_relative_strength_daily",
    "group_rotation_daily",
    "price_adjustment_observations",
    "corporate_actions",
    "dividend_notices",
    "data_gaps",
    "collection_coverage",
)
BENCHMARK_TABLES = ("market_indices", "market_index_daily")


class ExtractError(RuntimeError):
    pass


def _quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({_quote(table)})")]


def _create_and_copy(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    table: str,
    *,
    instrument_ids: list[str] | None = None,
    index_codes: tuple[str, ...] | None = None,
    group_codes: tuple[str, ...] | None = None,
    keep_raw_json: bool = False,
    batch_size: int = 1000,
) -> int:
    schema = source.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if schema is None or not schema[0]:
        raise ExtractError(f"table DDL is unavailable for {table}")
    target.execute(schema[0])
    columns = _columns(source, table)
    if not columns:
        raise ExtractError(f"table {table} has no readable columns")
    quoted = ",".join(_quote(name) for name in columns)
    select_expr = [
        "'{}' AS " + _quote(name) if name == "raw_json" and not keep_raw_json
        else _quote(name)
        for name in columns
    ]
    select_list = ",".join(select_expr)
    filters: list[str] = []
    args: list[str] = []
    if instrument_ids is not None:
        if "ins_code" not in columns:
            raise ExtractError(f"instrument-filtered table {table} has no ins_code")
        if not instrument_ids:
            return 0
        filters.append("ins_code IN (" + ",".join("?" for _ in instrument_ids) + ")")
        args.extend(instrument_ids)
    if index_codes is not None:
        if "index_code" not in columns:
            raise ExtractError(f"benchmark-filtered table {table} has no index_code")
        filters.append("index_code IN (" + ",".join("?" for _ in index_codes) + ")")
        args.extend(index_codes)
    if group_codes is not None:
        if "group_code" not in columns:
            raise ExtractError(f"group-filtered table {table} has no group_code")
        if not group_codes:
            return 0
        filters.append("group_code IN (" + ",".join("?" for _ in group_codes) + ")")
        args.extend(group_codes)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    cursor = source.execute(
        f"SELECT {select_list} FROM {_quote(table)}{where}", args
    )
    insert = (
        f"INSERT INTO {_quote(table)} ({quoted}) VALUES ("
        + ",".join("?" for _ in columns) + ")"
    )
    total = 0
    while True:
        rows = cursor.fetchmany(batch_size)
        if not rows:
            break
        target.executemany(insert, [tuple(row) for row in rows])
        total += len(rows)
    return total


def _select_instruments(
    source: sqlite3.Connection,
    *,
    sector_codes: list[str],
    instrument_codes: list[str],
) -> list[str]:
    if not _table_exists(source, "equity_universe"):
        raise ExtractError("source snapshot is missing equity_universe")
    eligible = "e.decision='eligible' AND e.kind='ordinary_equity' AND e.market IN (?,?,?)"
    args: list[str] = list(ELIGIBLE_MARKETS)
    if instrument_codes:
        where = eligible + " AND e.ins_code IN (" + ",".join("?" for _ in instrument_codes) + ")"
        args.extend(instrument_codes)
        rows = source.execute(
            f"SELECT e.ins_code FROM equity_universe e WHERE {where} ORDER BY e.ins_code", args
        )
    elif sector_codes:
        placeholders = ",".join("?" for _ in sector_codes)
        if _table_exists(source, "instrument_classification_history"):
            # Historical observations are the selection source. A member is
            # selected if it was ever observed in one of the requested groups;
            # the builder still applies each observation only from its date.
            args.extend(sector_codes)
            rows = source.execute(
                f"""SELECT DISTINCT e.ins_code
                    FROM equity_universe e
                    JOIN instrument_classification_history h ON h.ins_code=e.ins_code
                    WHERE {eligible} AND h.sector_code IN ({placeholders})
                    ORDER BY e.ins_code""", args
            )
        elif _table_exists(source, "instrument_classifications"):
            args.extend(sector_codes)
            rows = source.execute(
                f"""SELECT DISTINCT e.ins_code
                    FROM equity_universe e
                    JOIN instrument_classifications c ON c.ins_code=e.ins_code
                    WHERE {eligible} AND c.c_sec_val IN ({placeholders})
                    ORDER BY e.ins_code""", args
            )
        else:
            raise ExtractError("no sector classification source exists in the snapshot")
    else:
        raise ExtractError("supply at least one --sector-code or --ins-code")
    ids = [str(row[0]) for row in rows if row[0] is not None]
    if not ids:
        raise ExtractError("the selected filters produced no eligible ordinary equities")
    return ids


def extract_sector_sample(
    source_db: str | Path,
    output_db: str | Path,
    *,
    sector_codes: list[str] | None = None,
    instrument_codes: list[str] | None = None,
    keep_raw_json: bool = False,
) -> dict:
    source_path = Path(source_db).expanduser().resolve()
    output_path = Path(output_db).expanduser().resolve()
    sector_codes = list(sector_codes or [])
    instrument_codes = list(instrument_codes or [])
    if not source_path.is_file():
        raise FileNotFoundError(f"source snapshot not found: {source_path}")
    if source_path == output_path:
        raise ExtractError("source and output paths must be different")
    if output_path.exists():
        raise FileExistsError(f"refusing to overwrite existing output: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    source = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=10)
    source.row_factory = sqlite3.Row
    temp_path: Path | None = None
    try:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        ids = _select_instruments(
            source, sector_codes=sector_codes, instrument_codes=instrument_codes
        )
        placeholders = ",".join("?" for _ in ids)
        market_rows = [
            dict(row) for row in source.execute(
                f"""SELECT market,COUNT(*) AS instruments
                    FROM equity_universe WHERE ins_code IN ({placeholders})
                    GROUP BY market ORDER BY market""", ids
            )
        ]
        selected_groups = []
        if _table_exists(source, "instrument_classification_history"):
            selected_groups = [
                dict(row) for row in source.execute(
                    f"""SELECT h.sector_code AS group_code,MAX(h.sector_name) AS group_name,
                               COUNT(DISTINCT h.ins_code) AS instruments,
                               COUNT(DISTINCT CASE WHEN e.market='TSE' THEN h.ins_code END) AS tse_instruments,
                               COUNT(DISTINCT CASE WHEN e.market='IFB' THEN h.ins_code END) AS ifb_instruments,
                               COUNT(DISTINCT CASE WHEN e.market='IFB_BASE' THEN h.ins_code END) AS ifb_base_instruments,
                               COUNT(DISTINCT CASE WHEN e.market IN ('TSE','IFB','IFB_BASE') THEN e.market END)
                                   AS market_count
                        FROM instrument_classification_history h
                        JOIN equity_universe e ON e.ins_code=h.ins_code
                        WHERE h.ins_code IN ({placeholders}) AND h.sector_code IS NOT NULL
                        GROUP BY h.sector_code ORDER BY h.sector_code""", ids
                )
            ]

        fd, temp_name = tempfile.mkstemp(
            prefix=f".{output_path.name}.staging-", suffix=".sqlite", dir=output_path.parent
        )
        os.close(fd)
        temp_path = Path(temp_name)
        target = sqlite3.connect(temp_path)
        counts: dict[str, int] = {}
        skipped: list[str] = []
        try:
            target.execute("PRAGMA journal_mode=DELETE")
            target.execute("PRAGMA synchronous=FULL")
            for table in INSTRUMENT_TABLES:
                if not _table_exists(source, table):
                    skipped.append(table)
                    continue
                if table == "group_rotation_daily":
                    counts[table] = _create_and_copy(
                        source, target, table,
                        group_codes=tuple(sector_codes) if sector_codes else None,
                        keep_raw_json=keep_raw_json,
                    )
                else:
                    counts[table] = _create_and_copy(
                        source, target, table, instrument_ids=ids, keep_raw_json=keep_raw_json
                    )
            for table in BENCHMARK_TABLES:
                if not _table_exists(source, table):
                    skipped.append(table)
                    continue
                counts[table] = _create_and_copy(
                    source, target, table, index_codes=BENCHMARK_CODES,
                    keep_raw_json=keep_raw_json,
                )

            user_version = int(source.execute("PRAGMA user_version").fetchone()[0])
            target.execute(f"PRAGMA user_version={user_version}")
            info = {
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "contract": "tsetmc_holders_sector_sample_v5_v6",
                "source_snapshot_basename": source_path.name,
                "source_read_only": True,
                "raw_json_blanked": not keep_raw_json,
                "sector_codes_requested": sector_codes,
                "instrument_codes_requested": instrument_codes,
                "selected_instrument_count": len(ids),
                "selected_ins_codes": ids,
                "selected_market_counts": market_rows,
                "selected_group_register": selected_groups,
                "official_benchmark_codes": list(BENCHMARK_CODES),
                "source_user_version": user_version,
                "copied_rows_by_table": counts,
                "skipped_tables": skipped,
            }
            target.execute(
                "CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            target.executemany(
                "INSERT INTO extract_info(key,value) VALUES (?,?)",
                [(key, json.dumps(value, ensure_ascii=False, sort_keys=True))
                 for key, value in info.items()],
            )
            target.commit()
            integrity = str(target.execute("PRAGMA integrity_check").fetchone()[0])
            if integrity != "ok":
                raise ExtractError(f"sample integrity_check failed: {integrity}")
        finally:
            target.close()

        source.commit()
        # Atomic no-overwrite publish. The temporary file is on the same
        # filesystem, so hard-link publication cannot replace an existing file.
        try:
            os.link(temp_path, output_path)
        except FileExistsError:
            raise FileExistsError(f"output target appeared during extraction: {output_path}")
        temp_path.unlink()
        temp_path = None
        return {
            "created": True,
            "output_db": str(output_path),
            "selected_instrument_count": len(ids),
            "selected_market_counts": market_rows,
            "selected_group_register": selected_groups,
            "copied_rows_by_table": counts,
            "skipped_tables": skipped,
            "integrity_check": integrity,
            "source_read_only": True,
            "raw_json_blanked": not keep_raw_json,
        }
    except BaseException:
        try:
            source.rollback()
        except sqlite3.Error:
            pass
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise
    finally:
        source.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="prepared scoped SQLite snapshot; opened read-only")
    parser.add_argument("--out", required=True, help="new sample SQLite path; existing files are never overwritten")
    parser.add_argument("--sector-code", action="append", default=[], help="sector code; repeat for multiple groups")
    parser.add_argument("--ins-code", action="append", default=[], help="explicit ins_code; repeatable")
    parser.add_argument("--keep-raw-json", action="store_true", help="retain vendor raw_json rather than blanking it")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = extract_sector_sample(
            args.db, args.out, sector_codes=args.sector_code,
            instrument_codes=args.ins_code, keep_raw_json=args.keep_raw_json,
        )
    except Exception as exc:
        print(f"sector sample extraction failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
