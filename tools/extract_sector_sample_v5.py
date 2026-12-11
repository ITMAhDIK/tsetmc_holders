#!/usr/bin/env python3
"""Create a small, schema-preserving Sector Index SQLite sample from a read-only source.

Examples:
  python tools/extract_sector_sample_v5.py --db data/tsetmc_holdings.sqlite --list-groups
  python tools/extract_sector_sample_v5.py --db data/tsetmc_holdings.sqlite --sector-code 27 --sector-code 31 --out /safe/samples/metals-banks.sqlite --keep-raw-json

The source database is attached with SQLite mode=ro. The output is created beside
its destination under a temporary name and published atomically without overwrite.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

INSTRUMENT_TABLES = (
    "equity_universe",
    "companies",
    "trading_days",
    "company_share_counts",
    "instrument_classification_history",
    "instrument_classifications",
    "instrument_adjusted_prices",
    "instrument_adjusted_price_downloads",
    "price_adjustment_observations",
    "dividend_notices",
    "corporate_actions",
    "data_gaps",
    "collection_coverage",
)
BENCHMARK_TABLES = ("market_indices", "market_index_daily")
DEFAULT_BENCHMARKS = ("32097828799138957", "43685683301327984")
ELIGIBLE_MARKETS = ("TSE", "IFB", "IFB_BASE")


class ExtractError(RuntimeError):
    pass


def _exists(conn: sqlite3.Connection, table: str, schema: str = "src") -> bool:
    return conn.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _cols(conn: sqlite3.Connection, table: str, schema: str = "src") -> list[str]:
    return [str(row[1]) for row in conn.execute(f'PRAGMA {schema}.table_info("{table}")')]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _selected_instruments(conn: sqlite3.Connection, sector_codes: list[str],
                          instrument_codes: list[str]) -> list[str]:
    if not _exists(conn, "equity_universe"):
        raise ExtractError("source database has no equity_universe table")
    selected = set(str(x) for x in instrument_codes)
    if sector_codes:
        clauses, args = [], []
        if _exists(conn, "instrument_classification_history"):
            placeholders = ",".join("?" for _ in sector_codes)
            clauses.append(
                f"SELECT h.ins_code FROM instrument_classification_history h "
                f"JOIN equity_universe e ON e.ins_code=h.ins_code "
                f"WHERE h.sector_code IN ({placeholders}) "
                f"AND e.decision='eligible' AND e.kind='ordinary_equity' "
                f"AND e.market IN ('TSE','IFB','IFB_BASE')"
            )
            args.extend(sector_codes)
        if _exists(conn, "instrument_classifications"):
            placeholders = ",".join("?" for _ in sector_codes)
            clauses.append(
                f"SELECT c.ins_code FROM instrument_classifications c "
                f"JOIN equity_universe e ON e.ins_code=c.ins_code "
                f"WHERE c.c_sec_val IN ({placeholders}) "
                f"AND e.decision='eligible' AND e.kind='ordinary_equity' "
                f"AND e.market IN ('TSE','IFB','IFB_BASE')"
            )
            args.extend(sector_codes)
        if not clauses:
            raise ExtractError("sector selection requires instrument_classification_history or instrument_classifications")
        query = " UNION ".join(clauses)
        selected.update(str(row[0]) for row in conn.execute(query, args))
    if not selected:
        raise ExtractError("no instruments matched the requested selectors")
    eligible = set()
    for chunk_start in range(0, len(selected), 400):
        chunk = sorted(selected)[chunk_start:chunk_start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT ins_code FROM equity_universe WHERE ins_code IN ({placeholders}) "
            "AND decision='eligible' AND kind='ordinary_equity' "
            "AND market IN ('TSE','IFB','IFB_BASE')", chunk
        )
        eligible.update(str(row[0]) for row in rows)
    if not eligible:
        raise ExtractError("selectors matched no eligible TSE/IFB ordinary equities")
    return sorted(eligible)


def list_groups(db_path: str) -> dict:
    source = Path(db_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"source database not found: {source}")
    uri = source.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        have_history = _exists(conn, "instrument_classification_history", "main")
        have_current = _exists(conn, "instrument_classifications", "main")
        if not have_history and not have_current:
            raise ExtractError("no classification history or current classification table")
        sources = []
        if have_history:
            sources.append("""
                SELECT h.sector_code AS sector_code, h.sector_name AS sector_name,
                       e.ins_code AS ins_code, e.market AS market
                FROM instrument_classification_history h
                JOIN equity_universe e ON e.ins_code=h.ins_code
                WHERE h.sector_code IS NOT NULL AND TRIM(h.sector_code)<>''
                  AND e.decision='eligible' AND e.kind='ordinary_equity'
                  AND e.market IN ('TSE','IFB','IFB_BASE')
            """)
        if have_current:
            sources.append("""
                SELECT c.c_sec_val AS sector_code, c.l_sec_val AS sector_name,
                       e.ins_code AS ins_code, e.market AS market
                FROM instrument_classifications c
                JOIN equity_universe e ON e.ins_code=c.ins_code
                WHERE c.c_sec_val IS NOT NULL AND TRIM(c.c_sec_val)<>''
                  AND e.decision='eligible' AND e.kind='ordinary_equity'
                  AND e.market IN ('TSE','IFB','IFB_BASE')
            """)
        query = " UNION ".join(sources)
        rows = conn.execute(
            "SELECT sector_code, MAX(sector_name) AS sector_name, market, "
            "COUNT(DISTINCT ins_code) AS instruments FROM (" + query + ") "
            "GROUP BY sector_code, market ORDER BY sector_code, market"
        ).fetchall()
        grouped: dict[str, dict] = {}
        for row in rows:
            code = str(row["sector_code"])
            item = grouped.setdefault(code, {
                "sector_code": code, "sector_name": row["sector_name"],
                "total_instruments": 0, "markets": {}
            })
            item["markets"][str(row["market"])] = int(row["instruments"])
        for item in grouped.values():
            item["total_instruments"] = sum(item["markets"].values())
            item["has_tse_and_ifb"] = bool(
                item["markets"].get("TSE", 0) and
                (item["markets"].get("IFB", 0) or item["markets"].get("IFB_BASE", 0))
            )
        return {
            "source_database": source.name,
            "classification_basis": "union of stored observation history and current classification snapshot",
            "eligible_ordinary_equity_only": True,
            "groups": sorted(grouped.values(), key=lambda x: (x["total_instruments"], x["sector_code"]))
        }
    finally:
        conn.close()


def _clone_table(conn: sqlite3.Connection, table: str, where: str | None = None,
                 args: tuple | list = (), keep_raw_json: bool = False) -> int:
    schema = conn.execute(
        "SELECT sql FROM src.sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if schema is None or not schema[0]:
        raise ExtractError(f"cannot read CREATE TABLE statement for {table}")
    conn.execute(schema[0])
    columns = _cols(conn, table)
    if not columns:
        raise ExtractError(f"table {table} has no columns")
    select = []
    for col in columns:
        if col == "raw_json" and not keep_raw_json:
            select.append("'{}' AS " + _q(col))
        else:
            select.append(_q(col))
    sql = f"INSERT INTO main.{_q(table)} SELECT {','.join(select)} FROM src.{_q(table)}"
    if where:
        sql += " WHERE " + where
    conn.execute(sql, args)
    return int(conn.execute(f"SELECT COUNT(*) FROM main.{_q(table)}").fetchone()[0])


def extract(db_path: str, out_path: str, sector_codes: list[str], instrument_codes: list[str],
            benchmarks: list[str], keep_raw_json: bool) -> dict:
    source = Path(db_path).expanduser().resolve()
    target = Path(out_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"source database not found: {source}")
    if source == target:
        raise ExtractError("source and destination paths must be different")
    if target.exists():
        raise FileExistsError(f"{target} already exists; refusing to overwrite")
    if not (sector_codes or instrument_codes):
        raise ExtractError("give at least one --sector-code or --ins-code")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    if temporary.exists():
        raise FileExistsError(temporary)

    conn = sqlite3.connect(str(temporary))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("ATTACH DATABASE ? AS src", (source.as_uri() + "?mode=ro",))
        conn.execute("BEGIN")
        ids = _selected_instruments(conn, sector_codes, instrument_codes)
        placeholders = ",".join("?" for _ in ids)
        counts: dict[str, int] = {}
        skipped: list[str] = []
        for table in INSTRUMENT_TABLES:
            if not _exists(conn, table):
                skipped.append(table)
                continue
            columns = _cols(conn, table)
            if "ins_code" not in columns:
                skipped.append(table + " (missing ins_code)")
                continue
            counts[table] = _clone_table(
                conn, table, f"{_q('ins_code')} IN ({placeholders})", ids, keep_raw_json
            )
        benchmark_codes = sorted(set(str(x) for x in benchmarks))
        if benchmark_codes:
            bm_placeholders = ",".join("?" for _ in benchmark_codes)
            for table in BENCHMARK_TABLES:
                if not _exists(conn, table):
                    skipped.append(table)
                    continue
                if "index_code" not in _cols(conn, table):
                    skipped.append(table + " (missing index_code)")
                    continue
                counts[table] = _clone_table(
                    conn, table, f"{_q('index_code')} IN ({bm_placeholders})",
                    benchmark_codes, keep_raw_json
                )

        # The extract is a purpose-built analytical handoff. Preserve source
        # IDs and provider keys; never use ticker text as a join key.
        markets = {
            str(row["market"]): int(row["n"])
            for row in conn.execute(
                f"SELECT market,COUNT(*) AS n FROM src.equity_universe "
                f"WHERE ins_code IN ({placeholders}) GROUP BY market", ids
            )
        }
        info = {
            "contract": "tsetmc-holders-sector-sample-v5",
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source_database_basename": source.name,
            "sector_codes": sorted(set(sector_codes)),
            "instrument_codes_explicit": sorted(set(instrument_codes)),
            "selected_eligible_ordinary_equity_count": len(ids),
            "market_counts": markets,
            "benchmark_codes": benchmark_codes,
            "raw_json_blanked": not keep_raw_json,
            "adjusted_price_lineage": {
                "table": "instrument_adjusted_price_downloads",
                "current_rows_must_share_one_download_id_per_instrument_provider": True,
                "legacy_rows_without_download_id_are_unverified": True
            },
            "row_counts": counts,
            "skipped_tables": skipped,
        }
        conn.execute("CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.executemany(
            "INSERT INTO extract_info(key,value) VALUES (?,?)",
            [(key, json.dumps(value, ensure_ascii=False, sort_keys=True))
             for key, value in info.items()]
        )
        conn.commit()
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity != "ok":
            raise ExtractError(f"extract integrity_check failed: {integrity}")
        conn.close()
        # Atomic no-replace publication: never overwrite a prior sample.
        os.link(temporary, target)
        temporary.unlink()
        return {**info, "output": str(target), "integrity_check": integrity}
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="source SQLite database; opened read-only")
    ap.add_argument("--out", help="new output SQLite file; existing files are never overwritten")
    ap.add_argument("--sector-code", action="append", default=[], help="industry code (repeatable)")
    ap.add_argument("--ins-code", action="append", default=[], help="explicit ins_code (repeatable)")
    ap.add_argument("--benchmark", action="append", default=None,
                    help="benchmark index_code (repeatable); defaults to TSE and IFB headline indices")
    ap.add_argument("--keep-raw-json", action="store_true", help="retain raw provider JSON instead of replacing it with {}")
    ap.add_argument("--list-groups", action="store_true",
                    help="list eligible industry groups, counts by market, and groups spanning TSE+IFB")
    args = ap.parse_args(argv)
    if args.list_groups:
        print(json.dumps(list_groups(args.db), ensure_ascii=False, indent=2))
        return 0
    if not args.out:
        ap.error("--out is required unless --list-groups is used")
    try:
        result = extract(args.db, args.out, args.sector_code, args.ins_code,
                         args.benchmark or list(DEFAULT_BENCHMARKS), args.keep_raw_json)
    except (OSError, sqlite3.Error, ExtractError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
