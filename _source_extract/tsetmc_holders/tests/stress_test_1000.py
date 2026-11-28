"""Crash/restart stress test for the bounded Pipeline + central SQLite writer.

With --db, a consistent SQLite Backup-API copy of the supplied database is
made first. All probe writes occur only in that disposable copy. The original
source file is opened read-only and is never modified.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

# Running this as a standalone script sets sys.path[0] to tests/, so add the
# collector project root explicitly for package imports.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from collectors.pipeline import Pipeline, SymbolResult
from database.repository import Repository
from database.sqlite import connect
from database.writer import CentralSQLiteWriter
from database.writer_connection import WriterConnection
from providers.tsetmc.models import InstrumentRef
from utils.logging_setup import get_logger


PARAMS_HASH = "collector-load-probe-v1"
CRASH_EXIT = 86


def _consistent_backup(source: Path, destination: Path) -> None:
    source_uri = source.resolve().as_uri() + "?mode=ro"
    src = sqlite3.connect(source_uri, uri=True, timeout=30)
    dst = sqlite3.connect(str(destination), timeout=30)
    try:
        src.backup(dst, pages=4096, sleep=0.05)
        dst.commit()
    finally:
        dst.close()
        src.close()


def _synthetic_refs(count: int) -> list[InstrumentRef]:
    return [
        InstrumentRef(f"{90000000000000000 + i}", f"LOAD{i:04d}", f"Load Test Instrument {i}")
        for i in range(count)
    ]


def _refs_from_database(db_path: Path, count: int) -> list[InstrumentRef]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """SELECT ins_code,symbol,name,cisin FROM equity_universe
               WHERE decision='eligible' AND symbol IS NOT NULL
               ORDER BY market,symbol,ins_code LIMIT ?""",
            (count,),
        ).fetchall()
        if len(rows) < count:
            raise RuntimeError(
                f"database contains only {len(rows)} eligible classified instruments; "
                f"{count} required. Run discovery or lower --symbols."
            )
        return [InstrumentRef(r["ins_code"], r["symbol"], r["name"], r["cisin"]) for r in rows]
    finally:
        conn.close()


def _ensure_probe_table(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS collector_load_probe (
                run_id TEXT NOT NULL,
                ins_code TEXT NOT NULL,
                symbol TEXT NOT NULL,
                result_rows INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(run_id,ins_code)
            )"""
        )
        conn.commit()
    finally:
        conn.close()


def _run_pipeline(db_path: str, refs: list[InstrumentRef], *, workers: int, max_queue: int,
                  force_refresh: bool, crash_after: int | None, counter) -> dict:
    """Run the actual Pipeline.process_all scheduler with deterministic fake I/O."""
    writer = CentralSQLiteWriter(
        lambda: connect(db_path), queue_size=max(16, workers * 8), batch_size=64,
        flush_interval_s=0.01, thread_name="load-test-sqlite-writer",
    )
    repo = Repository(WriterConnection(writer))
    cfg = SimpleNamespace(
        force_refresh=force_refresh,
        incremental_update=False,
        params_hash=lambda: PARAMS_HASH,
    )
    pipe = Pipeline.__new__(Pipeline)
    pipe.cfg, pipe.repo, pipe.client, pipe.gate = cfg, repo, None, None
    pipe.log = get_logger()
    names = {ref.ins_code: ref.symbol or ref.ins_code for ref in refs}

    def fake_symbol_processing(ins_code: str) -> SymbolResult:
        # Simulate an overlapping network wait before each symbol's bounded,
        # single-writer persistence section. This stresses backpressure and
        # the concurrent scheduler without reaching TSETMC from the test.
        time.sleep(0.002)
        symbol = names[ins_code]
        with repo.conn:
            repo.conn.execute(
                """INSERT INTO collector_load_probe(run_id,ins_code,symbol,result_rows,updated_at)
                   VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(run_id,ins_code) DO UPDATE SET
                     symbol=excluded.symbol,result_rows=excluded.result_rows,updated_at=excluded.updated_at""",
                (PARAMS_HASH, ins_code, symbol, 3),
            )
            repo.set_progress(
                ins_code, symbol, "stress_probe", "completed", PARAMS_HASH,
                json.dumps({"probe_rows": 3, "mode": "crash-resume"}),
            )
        with counter.get_lock():
            counter.value += 1
            completed = counter.value
        if crash_after is not None and completed >= crash_after:
            # Exit only after the writer future has returned and the symbol
            # transaction has committed. Other workers may be inside SQL;
            # this deliberately tests SQLite recovery of an abrupt process exit.
            os._exit(CRASH_EXIT)
        return SymbolResult(symbol=symbol, ins_code=ins_code, status="completed", holdings_rows=3)

    pipe.process = fake_symbol_processing
    try:
        results = pipe.process_all(refs=refs, workers=workers, max_queue=max_queue)
        counts = {
            "completed": sum(1 for row in results if row.status == "completed"),
            "skipped": sum(1 for row in results if row.status == "skipped"),
            "failed": sum(1 for row in results if row.status == "failed"),
        }
        return counts
    finally:
        writer.close()


def _integrity(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path), timeout=60)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def run(args) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix="tsetmc-collector-stress-"))
    disposable_db = workdir / "collector-stress-copy.sqlite"
    source_label = "synthetic schema/database"
    try:
        if args.db:
            source = Path(args.db).expanduser().resolve()
            if not source.is_file():
                raise FileNotFoundError(f"source DB does not exist: {source}")
            if source == disposable_db.resolve():
                raise ValueError("source DB cannot be the disposable destination")
            _consistent_backup(source, disposable_db)
            source_label = str(source)
            refs = _refs_from_database(disposable_db, args.symbols)
        else:
            # CI/local fallback. It still uses the actual project SQLite
            # schema, Repository, Pipeline.process_all and central Writer.
            bootstrap = connect(disposable_db)
            bootstrap.close()
            refs = _synthetic_refs(args.symbols)

        _ensure_probe_table(disposable_db)
        ctx = mp.get_context("spawn")
        counter = ctx.Value("i", 0)
        child = ctx.Process(
            target=_run_pipeline,
            args=(str(disposable_db), refs),
            kwargs=dict(
                workers=args.workers,
                max_queue=args.worker_queue,
                force_refresh=True,
                crash_after=(args.crash_after or None),
                counter=counter,
            ),
            name="tsetmc-stress-crash-worker",
        )
        child.start()
        child.join()
        crash_code = child.exitcode
        if args.crash_after and crash_code != CRASH_EXIT:
            raise RuntimeError(
                f"crash simulation did not reach the expected exit code {CRASH_EXIT}; got {crash_code}"
            )
        if not args.crash_after and crash_code != 0:
            raise RuntimeError(f"first pass exited unexpectedly with code {crash_code}")

        integrity_after_crash = _integrity(disposable_db)
        if integrity_after_crash != "ok":
            raise RuntimeError(f"SQLite integrity_check after crash: {integrity_after_crash}")

        # Reopen after the abrupt exit. Completed per-symbol checkpoints must
        # be skipped; uncompleted symbols are resumed and written exactly once.
        resume_counter = ctx.Value("i", 0)
        resumed = _run_pipeline(
            str(disposable_db), refs, workers=args.workers, max_queue=args.worker_queue,
            force_refresh=False, crash_after=None, counter=resume_counter,
        )
        conn = sqlite3.connect(str(disposable_db), timeout=60)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT COUNT(*),COUNT(DISTINCT ins_code) FROM collector_load_probe WHERE run_id=?",
                (PARAMS_HASH,),
            ).fetchone()
            progress = conn.execute(
                """SELECT COUNT(*) FROM symbol_progress
                   WHERE ins_code IN (%s) AND status='completed' AND params_hash=?"""
                % ",".join("?" for _ in refs),
                [ref.ins_code for ref in refs] + [PARAMS_HASH],
            ).fetchone()[0]
            integrity_final = conn.execute("PRAGMA integrity_check").fetchone()[0]
            wal_checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.close()

        if rows[0] != args.symbols or rows[1] != args.symbols:
            raise RuntimeError(f"expected {args.symbols} unique probe rows, got {tuple(rows)}")
        if progress != args.symbols:
            raise RuntimeError(f"expected {args.symbols} completed symbol checkpoints, got {progress}")
        if integrity_final != "ok":
            raise RuntimeError(f"final SQLite integrity_check: {integrity_final}")

        result = {
            "status": "passed",
            "source_database": source_label,
            "disposable_database": str(disposable_db),
            "symbols": args.symbols,
            "workers": args.workers,
            "max_queued_workers": args.worker_queue,
            "crash_exit_code": crash_code,
            "completed_before_crash": counter.value,
            "resumed_process_results": resumed,
            "unique_probe_rows": rows[1],
            "completed_checkpoints": progress,
            "integrity_after_crash": integrity_after_crash,
            "integrity_final": integrity_final,
            "wal_checkpoint": list(wal_checkpoint),
            "original_database_touched": False,
        }
        if args.keep_workdir:
            result["kept_workdir"] = str(workdir)
        else:
            shutil.rmtree(workdir, ignore_errors=True)
            result["disposable_copy_removed"] = True
        return result
    except BaseException:
        if args.keep_workdir:
            raise
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="source SQLite DB; the script first creates a consistent disposable copy")
    parser.add_argument("--symbols", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--worker-queue", type=int, default=16)
    parser.add_argument("--crash-after", type=int, default=250,
                        help="terminate the first pass after this many committed symbol checkpoints; 0 disables crash")
    parser.add_argument("--keep-workdir", action="store_true")
    args = parser.parse_args(argv)
    if args.symbols < 1 or args.workers < 1 or args.worker_queue < 0:
        parser.error("--symbols and --workers must be positive; --worker-queue cannot be negative")
    if args.crash_after < 0 or args.crash_after >= args.symbols:
        if args.crash_after != 0:
            parser.error("--crash-after must be 0 or less than --symbols")
    try:
        result = run(args)
    except Exception as exc:
        print(json.dumps({"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
