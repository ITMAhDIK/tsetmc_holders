"""Live 1,000-symbol TSETMC crash/restart test on a disposable SQLite copy.

Uses the production CLI, actual network collectors, bounded worker pool and
central SQLite writer. The original database is only opened read-only for a
consistent SQLite Backup-API copy. All collection writes target the copy.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc import endpoints as tsetmc_endpoints
from providers.tsetmc.models import InstrumentRef
from services.eligibility import is_eligible_decision
from utils.text import normalize_fa


def backup_read_only(source: Path, destination: Path) -> None:
    source_uri = source.resolve().as_uri() + "?mode=ro"
    src = sqlite3.connect(source_uri, uri=True, timeout=60)
    dst = sqlite3.connect(str(destination), timeout=60)
    try:
        src.backup(dst, pages=4096, sleep=0.05)
        dst.commit()
    finally:
        dst.close()
        src.close()


def prepare_copy(db_path: Path, symbol_count: int) -> list[str]:
    conn = connect(db_path)
    try:
        repo = Repository(conn)
        selected = []
        for row in repo.get_universe("eligible"):
            if not is_eligible_decision(row["market"], row["kind"], row["decision"]):
                continue
            # Company rows are rehydrated by the production run_equities
            # path from verified equity_universe metadata. Do not shrink the
            # live-test selection merely because an older source DB is missing
            # those derived company rows.
            selected.append(row)
            if len(selected) == symbol_count:
                break
        if len(selected) != symbol_count:
            raise RuntimeError(
                f"need {symbol_count} eligible instruments in equity_universe; "
                f"found {len(selected)}. Run discovery first or lower --symbols."
            )
        ins_codes = [row["ins_code"] for row in selected]

        # run_equities expects a companies row for every selected instrument.
        # Rehydrate missing derived rows from the already-verified universe
        # metadata, on this disposable copy only; this requires no provider
        # request and never changes the original source database.
        cfg = Config(db_path=db_path)
        for row in selected:
            if repo.get_company(row["ins_code"]) is not None:
                continue
            symbol = (row["symbol"] or "").strip()
            if not symbol:
                raise RuntimeError(
                    f"eligible instrument {row['ins_code']} has no symbol in equity_universe"
                )
            ref = InstrumentRef(
                ins_code=row["ins_code"],
                symbol=symbol,
                name=row["name"],
                cisin=row["cisin"],
            )
            repo.upsert_company(
                ref,
                normalize_fa(symbol),
                tsetmc_endpoints.instrument_info(cfg, row["ins_code"]),
            )

        # Only the disposable copy is narrowed to this exact set.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS _stress_live_keep (
                ins_code TEXT PRIMARY KEY
            )"""
        )
        conn.execute("DELETE FROM _stress_live_keep")
        conn.executemany("INSERT INTO _stress_live_keep(ins_code) VALUES (?)",
                         [(value,) for value in ins_codes])
        conn.execute(
            """UPDATE equity_universe
               SET decision='review',
                   exclusion_category=COALESCE(exclusion_category, 'outside live stress selection')
               WHERE decision='eligible'
                 AND ins_code NOT IN (SELECT ins_code FROM _stress_live_keep)"""
        )
        # Delete prior checkpoints only in the disposable copy to force a
        # fresh request for all selected instruments.
        conn.execute(
            """DELETE FROM symbol_progress
               WHERE ins_code IN (SELECT ins_code FROM _stress_live_keep)"""
        )
        # Preserve collection_coverage in the disposable copy: those
        # per-date checkpoints are part of the real incremental workload.
        # Clear only the transient HTTP response cache so fresh/volatile
        # endpoint requests actually reach TSETMC during the test.
        conn.execute("DELETE FROM http_cache")
        conn.execute("DELETE FROM fetch_log")
        conn.commit()
        return ins_codes
    finally:
        conn.close()


def count_completed(db_path: Path) -> tuple[int, int]:
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        completed, failed = conn.execute(
            """SELECT
                 SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),
                 SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END)
               FROM symbol_progress
               WHERE ins_code IN (SELECT ins_code FROM _stress_live_keep)"""
        ).fetchone()
        return int(completed or 0), int(failed or 0)
    finally:
        conn.close()


def integrity_check(db_path: Path) -> tuple[str, tuple | None]:
    conn = sqlite3.connect(str(db_path), timeout=60)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return result, checkpoint
    finally:
        conn.close()


def fetch_metrics(db_path: Path) -> dict:
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        row = conn.execute(
            """SELECT COUNT(*),
                      SUM(CASE WHEN from_cache=0 THEN 1 ELSE 0 END),
                      SUM(CASE WHEN outcome='ok' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN outcome='error' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN outcome='not_found' THEN 1 ELSE 0 END),
                      COUNT(DISTINCT CASE WHEN outcome='ok' AND from_cache=0 THEN ins_code END)
               FROM fetch_log
               WHERE ins_code IN (SELECT ins_code FROM _stress_live_keep)"""
        ).fetchone()
        return {
            "fetch_log_rows": int(row[0] or 0),
            "network_requests_not_from_cache": int(row[1] or 0),
            "successful_fetches": int(row[2] or 0),
            "failed_fetches": int(row[3] or 0),
            "not_found_fetches": int(row[4] or 0),
            "symbols_with_successful_network_fetch": int(row[5] or 0),
        }
    finally:
        conn.close()


def tail_text(path: Path, max_bytes: int = 10000) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - max_bytes))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def build_command(db_path: Path, workdir: Path, args) -> list[str]:
    mapping = Path(args.equity_markets).expanduser().resolve() if args.equity_markets else (
        PROJECT_ROOT / "equity_markets.json"
    )
    if not mapping.is_file():
        raise FileNotFoundError(f"equity board mapping is missing: {mapping}")
    command = [
        sys.executable, str(PROJECT_ROOT / "main.py"),
        "--resume-equities",
        "--db", str(db_path),
        "--output-dir", str(workdir / "output"),
        "--log-dir", str(workdir / "logs"),
        "--equity-markets", str(mapping),
        "--limit", str(args.symbols),
        "--workers", str(args.workers),
        "--worker-queue", str(args.worker_queue),
        "--writer-queue", str(args.writer_queue),
        "--writer-batch-size", str(args.writer_batch_size),
        "--min-interval", str(args.min_interval),
    ]
    if args.proxy:
        command.extend(["--proxy", args.proxy])
    return command


def run_command(command: list[str], log_path: Path, *, crash_after: int | None,
                db_path: Path, poll_seconds: float) -> dict:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    killed = False
    threshold_count = 0
    with log_path.open("wb") as log_file:
        process = subprocess.Popen(
            command, cwd=PROJECT_ROOT, stdout=log_file, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        while process.poll() is None:
            if crash_after is not None:
                try:
                    completed, _ = count_completed(db_path)
                    threshold_count = completed
                except sqlite3.Error:
                    completed = threshold_count
                if completed >= crash_after and process.poll() is None:
                    # Hard termination after committed per-symbol checkpoints.
                    # This tests restart recovery rather than a graceful Ctrl+C.
                    if os.name == "nt":
                        process.kill()
                    else:
                        os.kill(process.pid, signal.SIGKILL)
                    process.wait(timeout=30)
                    killed = True
                    break
            time.sleep(poll_seconds)
        return_code = process.wait()
        log_file.flush()
    return {
        "return_code": return_code,
        "killed_abruptly": killed,
        "completed_seen_at_kill": threshold_count,
        "log_file": str(log_path),
    }


def run(args) -> dict:
    source = Path(args.db).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"source database does not exist: {source}")
    source_stat_before = source.stat()
    workdir = Path(tempfile.mkdtemp(prefix="tsetmc-live-stress-"))
    copy_path = workdir / "collector-live-copy.sqlite"
    try:
        backup_read_only(source, copy_path)
        selected = prepare_copy(copy_path, args.symbols)
        command = build_command(copy_path, workdir, args)

        first = run_command(
            command, workdir / "logs" / "crash-pass.log",
            crash_after=(args.crash_after or None), db_path=copy_path,
            poll_seconds=args.poll_seconds,
        )
        completed_before, failed_before = count_completed(copy_path)
        integrity_after_crash, wal_after_crash = integrity_check(copy_path)
        if integrity_after_crash != "ok":
            raise RuntimeError(f"SQLite integrity after first pass: {integrity_after_crash}")

        if args.crash_after:
            if not first["killed_abruptly"]:
                raise RuntimeError(
                    "the first collection completed/exited before the requested abrupt-stop threshold; "
                    "no crash-recovery assertion can be made. Inspect crash-pass.log."
                )
        elif first["return_code"] != 0:
            raise RuntimeError(
                f"first collection exited with {first['return_code']} before resume; "
                "inspect crash-pass.log"
            )

        # Restart with exactly the same CLI parameters. Completed symbols are
        # skipped using the persisted checkpoint; unfinished/failed symbols resume.
        second = run_command(
            command, workdir / "resume-pass.log", crash_after=None,
            db_path=copy_path, poll_seconds=args.poll_seconds,
        )
        completed_final, failed_final = count_completed(copy_path)
        metrics = fetch_metrics(copy_path)
        integrity_final, wal_final = integrity_check(copy_path)
        if second["return_code"] != 0:
            raise RuntimeError(
                f"resume collection exited with {second['return_code']}; inspect resume-pass.log"
            )
        if completed_final != args.symbols:
            raise RuntimeError(
                f"expected {args.symbols} completed checkpoints after resume; got {completed_final}. "
                f"failed checkpoints={failed_final}"
            )
        if metrics["symbols_with_successful_network_fetch"] < args.symbols:
            raise RuntimeError(
                f"expected at least one successful non-cache TSETMC fetch per selected symbol; "
                f"only {metrics['symbols_with_successful_network_fetch']} of {args.symbols} symbols "
                "had a successful network fetch"
            )
        if integrity_final != "ok":
            raise RuntimeError(f"SQLite integrity after resume: {integrity_final}")

        source_stat_after = source.stat()
        if (
            source_stat_before.st_size != source_stat_after.st_size
            or source_stat_before.st_mtime_ns != source_stat_after.st_mtime_ns
        ):
            raise RuntimeError("original source database changed during the live stress test")
        result = {
            "status": "passed",
            "mode": "live TSETMC requests + production Pipeline + bounded workers + central SQLite writer",
            "source_database": str(source),
            "disposable_copy": str(copy_path),
            "symbols_selected": len(selected),
            "workers": args.workers,
            "worker_queue": args.worker_queue,
            "crash_threshold": args.crash_after,
            "first_pass": first,
            "completed_before_resume": completed_before,
            "failed_before_resume": failed_before,
            "integrity_after_crash_pass": integrity_after_crash,
            "wal_checkpoint_after_crash_pass": list(wal_after_crash) if wal_after_crash else None,
            "resume_pass": second,
            "completed_after_resume": completed_final,
            "failed_after_resume": failed_final,
            "network_metrics": metrics,
            "integrity_after_resume": integrity_final,
            "wal_checkpoint_after_resume": list(wal_final) if wal_final else None,
            "original_source_file_size_unchanged": source_stat_before.st_size == source_stat_after.st_size,
            "original_source_mtime_ns_unchanged": source_stat_before.st_mtime_ns == source_stat_after.st_mtime_ns,
            "source_database_opened_read_only_for_copy": True,
            "all_test_writes_targeted_disposable_copy": True,
        }
        if args.keep_workdir:
            result["kept_workdir"] = str(workdir)
        else:
            # Logs are copied into the result output before cleanup only when
            # explicitly requested; default cleanup avoids retaining a DB copy.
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
    parser.add_argument("--db", required=True, help="original SQLite database; only a read-only backup is made")
    parser.add_argument("--symbols", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--worker-queue", type=int, default=8)
    parser.add_argument("--writer-queue", type=int, default=256)
    parser.add_argument("--writer-batch-size", type=int, default=500)
    parser.add_argument("--crash-after", type=int, default=250,
                        help="hard-kill after this many completed symbols; use 0 to test uninterrupted collection")
    parser.add_argument("--equity-markets", help="verified board mapping JSON (defaults to the project mapping)")
    parser.add_argument("--proxy", help="optional TSETMC proxy, e.g. http://127.0.0.1:10809")
    parser.add_argument("--min-interval", type=float, default=0.3)
    parser.add_argument("--poll-seconds", type=float, default=0.5)
    parser.add_argument("--keep-workdir", action="store_true")
    args = parser.parse_args(argv)
    if args.symbols < 1 or args.workers < 1 or args.worker_queue < 0:
        parser.error("--symbols and --workers must be positive; worker queue cannot be negative")
    if args.crash_after < 0 or args.crash_after >= args.symbols:
        if args.crash_after != 0:
            parser.error("--crash-after must be 0 or less than --symbols")
    if args.writer_queue < 1 or args.writer_batch_size < 1:
        parser.error("writer queue and batch size must be positive")
    if args.min_interval < 0 or args.poll_seconds <= 0:
        parser.error("min interval cannot be negative and poll interval must be positive")
    try:
        result = run(args)
    except Exception as exc:
        print(json.dumps({
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "logs": "use --keep-workdir to retain the disposable DB and logs for diagnosis",
        }, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
