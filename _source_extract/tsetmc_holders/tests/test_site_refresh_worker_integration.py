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
from database.writer import CentralSQLiteWriter
from database.writer_connection import WriterConnection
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


def test_real_site_refresh_worker_refreshes_collector_wal_writes_and_serves_api(tmp_path):
    """Exercise the real collector writer -> site worker -> site API contract.

    This is a cross-repository integration test, not a mock of SiteApi.refresh:
    the actual standalone worker is run against the source DB produced by the
    collector schema. All files are disposable and live under pytest's tmp_path.
    """
    site_root = Path(os.environ.get("TLOOMBERG_SITE_REPO", ""))
    if not site_root.is_dir() or not (site_root / "site_api" / "refresh_worker.py").is_file():
        pytest.skip("set TLOOMBERG_SITE_REPO to a checkout of ITMAhDIK/tsetmc_site")

    sys.path.insert(0, str(site_root))
    writer_connection = None
    try:
        from server import SiteApi
        from site_api.refresh_worker import main as refresh_worker_main

        source_path = tmp_path / "collector-source.sqlite"
        sidecar_path = tmp_path / "site-sidecar.sqlite"
        lock_path = tmp_path / "refresh-worker.lock"

        # The collector's normal DB bootstrap and repositories create source
        # rows; no hand-written copy of the site's projection logic is used.
        conn = connect(source_path)
        try:
            _seed_company(Repository(conn), "12345678901234567", "TEST",
                          "Integration Test Company", "2026-11-27")
        finally:
            conn.close()

        api = SiteApi(str(source_path), str(sidecar_path), str(tmp_path), str(tmp_path))

        # First one-shot run builds a complete Sidecar from the collector DB.
        assert _run_site_refresh(
            refresh_worker_main, SiteApi, source_path, sidecar_path, lock_path
        ) == 0
        sidecar = sqlite3.connect(sidecar_path)
        try:
            row = sidecar.execute(
                "SELECT symbol, market FROM site_watch WHERE ins_code=?",
                ("12345678901234567",),
            ).fetchone()
            assert row == ("TEST", "TSE")
            first_fingerprint = sidecar.execute(
                "SELECT value FROM site_meta WHERE key='db_fingerprint'"
            ).fetchone()[0]
            # The worker may close SQLite's final read connection and cause an
            # empty/header-only WAL to disappear. SiteApi canonicalizes that
            # state to wal:empty, so the persisted and post-run fingerprints
            # must still match.
            assert first_fingerprint == api._source_fingerprint()
            assert sidecar.execute(
                "SELECT value FROM site_meta WHERE key='last_refresh'"
            ).fetchone()[0]
            assert sidecar.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_holder_history'"
            ).fetchone()
        finally:
            sidecar.close()

        # The public market-watch service must read the projection produced by
        # the worker, not a collector-private or stale in-memory data structure.
        first_api_result = api.market_watch({"q": ["TEST"], "limit": ["10"]})
        assert first_api_result["total"] == 1
        assert first_api_result["rows"][0]["symbol"] == "TEST"

        # Prove the worker's unchanged-source short-circuit. A sentinel edit
        # to the disposable Sidecar must survive a second run when the source
        # fingerprint is identical; otherwise the worker rebuilt needlessly.
        sidecar = sqlite3.connect(sidecar_path)
        try:
            sidecar.execute(
                "UPDATE site_watch SET symbol='NO_REBUILD_EXPECTED' WHERE ins_code=?",
                ("12345678901234567",),
            )
            sidecar.execute(
                "UPDATE site_meta SET value='NO_REBUILD_EXPECTED' WHERE key='last_refresh'"
            )
            sidecar.commit()
        finally:
            sidecar.close()
        assert _run_site_refresh(
            refresh_worker_main, SiteApi, source_path, sidecar_path, lock_path
        ) == 0
        sidecar = sqlite3.connect(sidecar_path)
        try:
            assert sidecar.execute(
                "SELECT symbol FROM site_watch WHERE ins_code=?",
                ("12345678901234567",),
            ).fetchone()[0] == "NO_REBUILD_EXPECTED"
            assert sidecar.execute(
                "SELECT value FROM site_meta WHERE key='last_refresh'"
            ).fetchone()[0] == "NO_REBUILD_EXPECTED"
            assert sidecar.execute(
                "SELECT value FROM site_meta WHERE key='db_fingerprint'"
            ).fetchone()[0] == first_fingerprint
        finally:
            sidecar.close()

        # Use the same single-owner writer adapter as production collection.
        # Disable WAL auto-checkpoint so the next committed write is guaranteed
        # to remain in -wal while the site worker reads it.
        writer = CentralSQLiteWriter(
            lambda: connect(source_path),
            queue_size=16,
            batch_size=8,
            flush_interval_s=0.001,
            thread_name="integration-collector-writer",
        )
        writer_connection = WriterConnection(writer)
        writer_connection.execute("PRAGMA wal_autocheckpoint=0")

        main_before = source_path.stat()
        _seed_company(Repository(writer_connection), "22345678901234567", "TEST2",
                      "Second WAL-only Company", "2026-11-28")
        main_after = source_path.stat()
        wal_path = Path(str(source_path) + "-wal")
        assert (main_after.st_size, main_after.st_mtime_ns) == (
            main_before.st_size, main_before.st_mtime_ns
        )
        assert wal_path.is_file() and wal_path.stat().st_size > 0

        # The real standalone worker must notice the WAL-only source change,
        # rebuild the Sidecar, and refresh the fingerprint marker.
        assert _run_site_refresh(
            refresh_worker_main, SiteApi, source_path, sidecar_path, lock_path
        ) == 0
        sidecar = sqlite3.connect(sidecar_path)
        try:
            rows = sidecar.execute(
                "SELECT symbol, market FROM site_watch ORDER BY symbol"
            ).fetchall()
            assert rows == [("TEST", "TSE"), ("TEST2", "TSE")]
            refreshed_fingerprint = sidecar.execute(
                "SELECT value FROM site_meta WHERE key='db_fingerprint'"
            ).fetchone()[0]
            assert refreshed_fingerprint != first_fingerprint
            assert refreshed_fingerprint == api._source_fingerprint()
            assert sidecar.execute(
                "SELECT value FROM site_meta WHERE key='last_refresh'"
            ).fetchone()[0] != "NO_REBUILD_EXPECTED"
        finally:
            sidecar.close()

        # The website's market-watch API sees the second collector commit only
        # after the Refresh Worker has projected it into the Sidecar.
        second_api_result = api.market_watch({"q": ["TEST2"], "limit": ["10"]})
        assert second_api_result["total"] == 1
        assert second_api_result["rows"][0]["symbol"] == "TEST2"

        # The worker did not checkpoint or otherwise mutate the collector's
        # source DB. The WAL-only write remains visible to read-only readers.
        main_after_refresh = source_path.stat()
        assert (main_after_refresh.st_size, main_after_refresh.st_mtime_ns) == (
            main_before.st_size, main_before.st_mtime_ns
        )
        ro = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
        try:
            assert ro.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert ro.execute(
                "SELECT COUNT(*) FROM companies WHERE ins_code IN (?,?)",
                ("12345678901234567", "22345678901234567"),
            ).fetchone()[0] == 2
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO companies(ins_code,symbol) VALUES ('bad','bad')")
        finally:
            ro.close()
    finally:
        if writer_connection is not None:
            writer_connection.close()
        sys.path.remove(str(site_root))
