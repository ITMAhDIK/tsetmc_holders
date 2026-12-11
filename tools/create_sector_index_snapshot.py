"""Create a scoped, WAL-consistent snapshot for Sector Index sample delivery.

The source database is opened read-only. Only the small universe tables and the
eligible ordinary-equity rows needed by classification, raw/adjusted prices, shares and corporate-event analysis are copied. The entire
source database is never cloned. The helper monitors elapsed read time and WAL
growth, and publishes the target file only after the staged snapshot passes an
integrity check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

UNIVERSE_TABLES = (
    "companies", "equity_universe", "instrument_classifications",
    "instrument_classification_history",
)
ELIGIBLE_TABLES = (
    "trading_days",
    "company_share_counts",
    "corporate_actions",
    "price_adjustment_observations",
    "instrument_adjusted_prices",
    "instrument_adjusted_price_downloads",
    "dividend_notices",
    "data_gaps",
    "collection_coverage",
)
GLOBAL_TABLES = ("market_indices", "market_index_daily")
REQUIRED_TABLES = ("companies", "equity_universe", "trading_days", "company_share_counts")
MARKETS = ("TSE", "IFB", "IFB_BASE")


class SnapshotError(RuntimeError):
    pass


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _wal_size(source: Path) -> int:
    wal = source.with_name(source.name + "-wal")
    try:
        return wal.stat().st_size
    except FileNotFoundError:
        return 0


def _copy_table(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    table: str,
    instrument_ids: list[str] | None,
    *,
    started: float,
    max_seconds: float,
    wal_path: Path,
    initial_wal_size: int,
    max_wal_growth_bytes: int,
    batch_size: int = 1000,
) -> int:
    schema = source.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if schema is None or not schema[0]:
        raise SnapshotError(f"table schema is unavailable for {table}")
    target.execute(schema[0])

    columns = [
        str(row[1]) for row in source.execute(f"PRAGMA table_info({_quote(table)})")
    ]
    if not columns:
        raise SnapshotError(f"table {table} has no visible columns")
    quoted_columns = ",".join(_quote(name) for name in columns)
    placeholders = ",".join("?" for _ in columns)
    insert_sql = (
        f"INSERT INTO {_quote(table)} ({quoted_columns}) "
        f"VALUES ({placeholders})"
    )

    if instrument_ids is None:
        cursor = source.execute(
            f"SELECT {quoted_columns} FROM {_quote(table)}"
        )
    else:
        if "ins_code" not in columns:
            raise SnapshotError(f"filtered table {table} has no ins_code column")
        if not instrument_ids:
            return 0
        # Bounded IN lists avoid SQLite builds with a low host-parameter limit.
        total = 0
        for offset in range(0, len(instrument_ids), 400):
            chunk = instrument_ids[offset:offset + 400]
            in_clause = ",".join("?" for _ in chunk)
            cursor = source.execute(
                f"SELECT {quoted_columns} FROM {_quote(table)} "
                f"WHERE ins_code IN ({in_clause})",
                chunk,
            )
            while True:
                rows = cursor.fetchmany(batch_size)
                if not rows:
                    break
                target.executemany(insert_sql, [tuple(row) for row in rows])
                total += len(rows)
                _check_limits(started, max_seconds, wal_path, initial_wal_size, max_wal_growth_bytes)
        return total

    total = 0
    while True:
        rows = cursor.fetchmany(batch_size)
        if not rows:
            break
        target.executemany(insert_sql, [tuple(row) for row in rows])
        total += len(rows)
        _check_limits(started, max_seconds, wal_path, initial_wal_size, max_wal_growth_bytes)
    return total


def _check_limits(
    started: float,
    max_seconds: float,
    wal_path: Path,
    initial_wal_size: int,
    max_wal_growth_bytes: int,
) -> None:
    elapsed = time.monotonic() - started
    if elapsed > max_seconds:
        raise SnapshotError(
            f"read transaction exceeded max-read-seconds ({elapsed:.1f}s > {max_seconds:.1f}s); "
            "the source read transaction will be released"
        )
    wal_size = _wal_size(wal_path)
    growth = max(0, wal_size - initial_wal_size)
    if growth > max_wal_growth_bytes:
        raise SnapshotError(
            f"source WAL grew by {growth} bytes, above the configured limit "
            f"{max_wal_growth_bytes}; the source read transaction will be released"
        )


def create_scoped_snapshot(
    source_db: str | Path,
    destination_db: str | Path,
    *,
    minimum_free_bytes: int = 1024 ** 3,
    max_read_seconds: float = 600,
    max_wal_growth_bytes: int = 256 * 1024 ** 2,
) -> dict:
    source = Path(source_db).expanduser().resolve()
    target = Path(destination_db).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"source database not found: {source}")
    if source == target:
        raise SnapshotError("source and destination paths must be different")
    if target.exists():
        raise FileExistsError(f"refusing to overwrite an existing snapshot: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    free_bytes = shutil.disk_usage(target.parent).free
    if free_bytes < minimum_free_bytes:
        raise SnapshotError(
            f"destination filesystem has {free_bytes} free bytes, below the required "
            f"minimum {minimum_free_bytes}"
        )
    if max_read_seconds <= 0 or max_wal_growth_bytes <= 0:
        raise ValueError("read-time and WAL-growth limits must be positive")

    # Require both sidecars before opening SQLite. A read-only WAL connection
    # can otherwise cause SQLite to create a shared-memory file in the source
    # directory on some builds. Refuse rather than risking any source-side file
    # creation or repair.
    wal_file = source.with_name(source.name + "-wal")
    shm_file = source.with_name(source.name + "-shm")
    for sidecar in (wal_file, shm_file):
        if not sidecar.is_file() or not os.access(sidecar, os.R_OK):
            raise SnapshotError(
                f"read-only WAL snapshot requires an existing readable sidecar: {sidecar.name}; "
                "refusing to open the source in a way that might create or repair sidecars"
            )
    uri = source.as_uri() + "?mode=ro"
    read_conn = sqlite3.connect(uri, uri=True, timeout=5)
    read_conn.row_factory = sqlite3.Row
    started = time.monotonic()
    initial_wal_size = _wal_size(source)
    journal_mode = "unknown"
    temp_path: Path | None = None
    counts: dict[str, int] = {}
    source_page_count = 0
    source_page_size = 0
    source_user_version = 0
    eligible_ids: list[str] = []
    universe_ids: list[str] = []
    try:
        read_conn.execute("PRAGMA query_only=ON")
        journal_mode = str(read_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if journal_mode != "wal":
            raise SnapshotError(
                f"expected source journal_mode=wal, found {journal_mode!r}; "
                "inspect the actual deployment before using this helper"
            )
        # Pin the source snapshot before reading schema/version/count metadata.
        read_conn.execute("BEGIN")
        source_page_count = int(read_conn.execute("PRAGMA page_count").fetchone()[0])
        source_page_size = int(read_conn.execute("PRAGMA page_size").fetchone()[0])
        source_user_version = int(read_conn.execute("PRAGMA user_version").fetchone()[0])
        source_file_stat = source.stat()
        source_schema_rows = read_conn.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
        source_schema_sha = hashlib.sha256(
            json.dumps([tuple(row) for row in source_schema_rows],ensure_ascii=False,separators=(",",":")).encode("utf-8")
        ).hexdigest()
        source_identity_seed = (
            f"{source_file_stat.st_size}:{source_file_stat.st_mtime_ns}:"
            f"{source_page_count}:{source_page_size}:{source_user_version}:"
            f"{source_schema_sha}:{initial_wal_size}"
        )
        source_snapshot_id = hashlib.sha256(source_identity_seed.encode("ascii")).hexdigest()
        missing = [name for name in REQUIRED_TABLES if not _table_exists(read_conn, name)]
        if missing:
            raise SnapshotError(f"source is missing required tables: {', '.join(missing)}")

        eligible_ids = [
            str(row[0]) for row in read_conn.execute("""
                SELECT ins_code FROM equity_universe
                WHERE decision='eligible' AND kind='ordinary_equity'
                  AND market IN ('TSE','IFB','IFB_BASE')
                ORDER BY ins_code
            """)
        ]
        universe_ids = [
            str(row[0]) for row in read_conn.execute(
                "SELECT ins_code FROM equity_universe WHERE ins_code IS NOT NULL ORDER BY ins_code"
            )
        ]
        if not eligible_ids:
            raise SnapshotError("the stored eligible ordinary-equity universe is empty")

        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.scoped-", suffix=".sqlite", dir=target.parent
        )
        os.close(fd)
        temp_path = Path(temporary_name)
        write_conn = sqlite3.connect(temp_path)
        try:
            write_conn.execute("PRAGMA journal_mode=DELETE")
            write_conn.execute("PRAGMA synchronous=FULL")
            for table in UNIVERSE_TABLES:
                if not _table_exists(read_conn, table):
                    if table == "companies":
                        raise SnapshotError("required companies table disappeared")
                    continue
                if table in ("companies", "instrument_classifications", "instrument_classification_history"):
                    ids = universe_ids
                else:
                    ids = None
                counts[table] = _copy_table(
                    read_conn, write_conn, table, ids,
                    started=started, max_seconds=max_read_seconds,
                    wal_path=source, initial_wal_size=initial_wal_size,
                    max_wal_growth_bytes=max_wal_growth_bytes,
                )

            for table in ELIGIBLE_TABLES:
                if not _table_exists(read_conn, table):
                    continue
                counts[table] = _copy_table(
                    read_conn, write_conn, table, eligible_ids,
                    started=started, max_seconds=max_read_seconds,
                    wal_path=source, initial_wal_size=initial_wal_size,
                    max_wal_growth_bytes=max_wal_growth_bytes,
                )

            # Benchmark history is tiny compared with instrument histories; copy
            # the configured headline catalogue/series in full so downstream
            # sector samples can compare TSE and IFB without another live read.
            for table in GLOBAL_TABLES:
                if not _table_exists(read_conn, table):
                    continue
                counts[table] = _copy_table(
                    read_conn, write_conn, table, None,
                    started=started, max_seconds=max_read_seconds,
                    wal_path=source, initial_wal_size=initial_wal_size,
                    max_wal_growth_bytes=max_wal_growth_bytes,
                )

            write_conn.execute(f"PRAGMA user_version={source_user_version}")
            final_wal_size = _wal_size(source)
            wal_growth = max(0, final_wal_size - initial_wal_size)
            source_elapsed = time.monotonic() - started
            if source_elapsed > max_read_seconds or wal_growth > max_wal_growth_bytes:
                raise SnapshotError("read/WAL guard was exceeded before finalizing the scoped snapshot")
            snapshot_meta = {
                "snapshot_type": "scoped_eligible_ordinary_equity",
                "source_snapshot_id": source_snapshot_id,
                "source_filename": source.name,
                "source_file_size_bytes": source_file_stat.st_size,
                "source_file_mtime_ns": source_file_stat.st_mtime_ns,
                "source_schema_sha256": source_schema_sha,
                "source_user_version": source_user_version,
                "source_page_count": source_page_count,
                "source_page_size": source_page_size,
                "source_journal_mode": journal_mode,
                "source_wal_start_bytes": initial_wal_size,
                "source_wal_snapshot_bytes": final_wal_size,
                "source_wal_growth_bytes": wal_growth,
                "source_read_seconds": round(source_elapsed,3),
                "universe_instrument_count": len(universe_ids),
                "eligible_ordinary_equity_count": len(eligible_ids),
                "copied_rows_by_table": counts,
                "snapshot_created_at": datetime.now(timezone.utc).isoformat(),
            }
            write_conn.execute(
                "CREATE TABLE _sector_index_snapshot_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            write_conn.executemany(
                "INSERT INTO _sector_index_snapshot_meta(key,value) VALUES (?,?)",
                [(key,json.dumps(value,ensure_ascii=False,sort_keys=True) if isinstance(value,(dict,list)) else str(value))
                 for key,value in snapshot_meta.items()],
            )
            write_conn.commit()
            integrity = str(write_conn.execute("PRAGMA integrity_check").fetchone()[0])
            if integrity != "ok":
                raise SnapshotError(f"scoped snapshot integrity_check failed: {integrity}")
            target_pages = int(write_conn.execute("PRAGMA page_count").fetchone()[0])
            target_page_size = int(write_conn.execute("PRAGMA page_size").fetchone()[0])
        finally:
            write_conn.close()

        read_conn.commit()
        elapsed = time.monotonic() - started
        final_wal_size = _wal_size(source)
        wal_growth = max(0, final_wal_size - initial_wal_size)
        if elapsed > max_read_seconds or wal_growth > max_wal_growth_bytes:
            raise SnapshotError("read/WAL guard was exceeded before publishing the scoped snapshot")
        # Publish with an atomic no-replace operation. The temporary file is
        # created in target.parent, so a hard link is on the same filesystem.
        # Unlike os.replace(), os.link() cannot overwrite a path that appeared
        # after the earlier existence check.
        try:
            os.link(temp_path, target)
        except FileExistsError:
            raise FileExistsError(f"snapshot target appeared during export: {target}")
        temp_path.unlink()
        temp_path = None
        return {
            "created": True,
            "snapshot_type": "scoped_eligible_ordinary_equity",
            "snapshot_path": str(target),
            "source_filename": source.name,
            "source_journal_mode": journal_mode,
            "source_user_version": source_user_version,
            "source_page_count": source_page_count,
            "source_page_size": source_page_size,
            "universe_instrument_count": len(universe_ids),
            "eligible_ordinary_equity_count": len(eligible_ids),
            "copied_rows_by_table": counts,
            "snapshot_page_count": target_pages,
            "snapshot_page_size": target_page_size,
            "snapshot_size_bytes": target.stat().st_size,
            "source_wal_start_bytes": initial_wal_size,
            "source_wal_end_bytes": final_wal_size,
            "source_wal_growth_bytes": wal_growth,
            "elapsed_seconds": round(elapsed, 3),
            "integrity_check": integrity,
            "source_read_only": True,
        }
    except BaseException:
        try:
            read_conn.rollback()
        except sqlite3.Error:
            pass
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise
    finally:
        read_conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", required=True)
    parser.add_argument("--destination-db", required=True)
    parser.add_argument("--minimum-free-gib", type=float, default=1.0)
    parser.add_argument("--max-read-seconds", type=float, default=600)
    parser.add_argument("--max-wal-growth-mib", type=float, default=256)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = create_scoped_snapshot(
            args.source_db,
            args.destination_db,
            minimum_free_bytes=int(args.minimum_free_gib * 1024 ** 3),
            max_read_seconds=args.max_read_seconds,
            max_wal_growth_bytes=int(args.max_wal_growth_mib * 1024 ** 2),
        )
    except Exception as exc:
        print(f"scoped snapshot failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
