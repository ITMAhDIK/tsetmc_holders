"""Optional cross-repository contract test for the real Tloomberg Refresh Worker.

Set TLOOMBERG_SITE_REPO to a checkout of ITMAhDIK/tsetmc_site to enable it.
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


def test_real_site_refresh_worker_reads_collector_source_and_rebuilds_sidecar(tmp_path):
    site_root = Path(os.environ.get("TLOOMBERG_SITE_REPO", ""))
    if not site_root.is_dir() or not (site_root / "site_api" / "refresh_worker.py").is_file():
        pytest.skip("set TLOOMBERG_SITE_REPO to a checkout of ITMAhDIK/tsetmc_site")

    sys.path.insert(0, str(site_root))
    try:
        from server import SiteApi
        from site_api.refresh_worker import main as refresh_worker_main

        source_path = tmp_path / "collector-source.sqlite"
        sidecar_path = tmp_path / "site-sidecar.sqlite"
        conn = connect(source_path)
        repo = Repository(conn)
        ins = "12345678901234567"
        ref = InstrumentRef(ins, "TEST", "Integration Test Company", "IRO1TEST0001", 1_000_000)
        repo.upsert_company(ref, normalize_fa(ref.symbol), "test://instrument-info")
        evidence = Evidence(ins_code=ins, symbol=ref.symbol, name=ref.name,
                            flow_title=None, mw_flow=1, info_status="ok")
        classification = Classification(ins_code=ins, market="TSE", kind="ordinary_equity",
                                         decision="eligible", category="ordinary_equity",
                                         reason="integration fixture")
        repo.upsert_universe(evidence, classification)
        repo.replace_company_daily(ins, [{
            "symbol": ref.symbol, "date": "2026-11-27",
            "total_company_shares": 1_000_000,
            "disclosed_shareholder_count": 0, "total_shareholder_count": 0,
            "disclosed_shares_sum": 0, "disclosed_ownership_percent_sum": 0,
            "data_completeness": "integration_fixture", "source": "test",
        }])
        conn.close()

        result = refresh_worker_main([
            "--db", str(source_path), "--sidecar", str(sidecar_path),
            "--run-once", "--lock-file", str(tmp_path / "refresh-worker.lock"),
        ], api_factory=SiteApi)
        assert result == 0

        sidecar = sqlite3.connect(sidecar_path)
        try:
            row = sidecar.execute("SELECT symbol, market FROM site_watch WHERE ins_code=?", (ins,)).fetchone()
            assert row == ("TEST", "TSE")
            assert sidecar.execute("SELECT value FROM site_meta WHERE key='last_refresh'").fetchone()[0]
        finally:
            sidecar.close()

        ro = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
        try:
            assert ro.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO companies(ins_code,symbol) VALUES ('bad','bad')")
        finally:
            ro.close()
    finally:
        sys.path.remove(str(site_root))
