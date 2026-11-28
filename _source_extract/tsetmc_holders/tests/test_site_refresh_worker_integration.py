"""Cross-repository contract test for the actual Tloomberg Refresh Worker.

Set TLOOMBERG_SITE_REPO to a checkout of ITMAhDIK/tsetmc_site. The test
uses only a disposable source SQLite database and a disposable Sidecar.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.models import InstrumentRef
from services.universe import Classification, Evidence
from utils.text import normalize_fa


def _seed_company(repo, ins: str, symbol: str, name: str, day: str) -> None:
    ref = InstrumentRef(ins, symbol, name, f"IRO1{ins[-8:]}", 1_000_000)
    repo.upsert_company(ref, normalize_fa(ref.symbol), "test://instrument-info")
    evidence = Evidence(ins_code=ins, symbol=ref.symbol, name=ref.name,
                        flow_title=None, mw_flow=1, info_status="ok")
    classification = Classification(ins_code=ins, market="TSE", kind="ordinary_equity",
                                     decision="eligible", category="ordinary_equity",
                                     reason="integration fixture")
    repo.upsert_universe(evidence, classification)
    repo.replace_company_daily(ins, [{
        "symbol": ref.symbol, "date": day,
        "total_company_shares": 1_000_000,
        "disclosed_shareholder_count": 0, "total_shareholder_count": 0,
        "disclosed_shares_sum": 0, "disclosed_ownership_percent_sum": 0,
        "data_completeness": "integration_fixture", "source": "test",
    }])


def _run_site_refresh(refresh_worker_main, SiteApi, source_path, sidecar_path, lock_path) -> int:
    return refresh_worker_main([
        "--db", str(source_path), "--sidecar", str(sidecar_path),
        "--run-once", "--lock-file", str(lock_path),
    ], api_factory=SiteApi)


def test_real_site_refresh_worker_refreshes_source_rows_committed_only_to_wal(tmp_path):
    site_root = Path(os.environ.get("TLOOMBERG_SITE_REPO", ""))
    if not site_root.is_dir() or not (site_root / "site_api" / "refresh_worker.py").is_file():
        pytest.skip("set TLOOMBERG_SITE_REPO to a checkout of ITMAhDIK/tsetmc_site")

    sys.path.insert(0, str(site_root))
    try:
        from server import SiteApi
        from site_api.refresh_worker import main as refresh_worker_main

        source_path = tmp_path / "collector-source.sqlite"
        sidecar_path = tmp_path / "site-sidecar.sqlite"
        lock_path = tmp_path / "refresh-worker.lock"

        conn = connect(source_path)
        try:
            _seed_company(Repository(conn), "12345678901234567", "TEST",
                          "Integration Test Company", "2026-11-27")
        finally:
            conn.close()

        # First refresh materializes the initial source snapshot.
        assert _run_site_refresh(refresh_worker_main, SiteApi, source_path, sidecar_path, lock_path) == 0
        sidecar = sqlite3.connect(sidecar_path)
        try:
            row = sidecar.execute(
                "SELECT symbol, market FROM site_watch WHERE ins_code=?",
                ("12345678901234567",),
            ).fetchone()
            assert row == ("TEST", "TSE")
            assert sidecar.execute(
                "SELECT value FROM site_meta WHERE key='last_refresh'"
            ).fetchone()[0]
        finally:
            sidecar.close()

        # Keep a WAL-mode writer connection open and disable auto-checkpoint.
        # The second insert is committed and visible to read-only connections,
        # but the main database file's stat fingerprint does not change.
        writer_conn = connect(source_path)
        try:
            writer_conn.execute("PRAGMA wal_autocheckpoint=0")
            main_before = source_path.stat()
            _seed_company(Repository(writer_conn), "22345678901234567", "TEST2",
                          "Second WAL-only Company", "2026-11-28")
            main_after = source_path.stat()
            wal_path = Path(str(source_path) + "-wal")
            assert (main_after.st_size, main_after.st_mtime_ns) == (
                main_before.st_size, main_before.st_mtime_ns
            )
            assert wal_path.is_file() and wal_path.stat().st_size > 0

            # The actual standalone worker must notice the WAL-only source
            # change and rebuild the separate Sidecar projection.
            assert _run_site_refresh(
                refresh_worker_main, SiteApi, source_path, sidecar_path, lock_path
            ) == 0
            sidecar = sqlite3.connect(sidecar_path)
            try:
                rows = sidecar.execute(
                    "SELECT symbol, market FROM site_watch ORDER BY symbol"
                ).fetchall()
                assert rows == [("TEST", "TSE"), ("TEST2", "TSE")]
            finally:
                sidecar.close()
        finally:
            writer_conn.close()

        ro = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
        try:
            assert ro.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO companies(ins_code,symbol) VALUES ('bad','bad')")
        finally:
            ro.close()
    finally:
        sys.path.remove(str(site_root))
