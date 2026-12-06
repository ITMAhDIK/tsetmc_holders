"""Stage 47: History-only recovery for failed GetInstrumentHistory dates.

Stage 46 evidence: 2,161 failed History dates sit on 7 COMPLETED
instruments, so a normal re-run retries none of them, and
--force-refresh would re-fetch prices, snapshots and holder history.
The recovery path implemented here retries exactly the eligible
History dates for one explicitly selected instrument: no prices, no
snapshots, no holder history, no progress reset, no force-refresh.

All data synthetic, all databases disposable/in-memory, all transport
mocked.  No live request, no production database.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import subprocess
import sys

import httpx
import pytest

from collectors.total_shares import (
    COVERAGE_ENDPOINT_DOWN,
    COVERAGE_HTTP_500_EXHAUSTED,
    ENDPOINT_REQUEST_KEY,
    history_recovery_budget,
    recover_instrument_history,
    select_history_recovery,
)
from database.repository import Repository
from database.sqlite import connect
from main import build_parser, main
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from tests.conftest import CISIN, INS, make_cfg
from utils.dates import date_to_deven
from utils.text import normalize_fa

PROD_CFG = dict(max_retries=5, http_500_max_retries=1, backoff_base_s=0.0)
COMPANY = {"ins_code": INS, "symbol": "تست"}
OLD_TS = "2020-01-01T00:00:00Z"


def _client(tmp_path, handler, **cfg_kw):
    cfg = make_cfg(tmp_path, **cfg_kw)
    repo = Repository(connect(":memory:"))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler),
                          sleep=lambda s: None, rng=lambda: 1.0)
    return cfg, repo, client


def _history_handler(responses, calls):
    """responses: {deven: (status, zTitad)}; records every request URL."""
    def h(request):
        calls.append(str(request.url))
        path = request.url.path
        if "GetInstrumentHistory" in path:
            day = path.rsplit("/", 1)[-1]
            status, total = responses.get(day, (200, 1000.0))
            if status != 200:
                return httpx.Response(status, text="err")
            return httpx.Response(200, text=json.dumps(
                {"instrumentHistory": {"insCode": "0", "cIsin": CISIN, "zTitad": total}}))
        return httpx.Response(404, text="not found")
    return h


def _seed_cov(repo, day_iso, status, old=True):
    deven = date_to_deven(dt.date.fromisoformat(day_iso))
    repo.set_coverage(INS, "instrument_history", f"dEven:{deven}", status, 0, "seeded")
    if old:
        repo.conn.execute(
            "UPDATE collection_coverage SET updated_at=? "
            "WHERE ins_code=? AND endpoint='instrument_history' AND request_key=?",
            (OLD_TS, INS, f"dEven:{deven}"))
        repo.conn.commit()


def _seed_trading_day(repo, day_iso):
    repo.conn.execute(
        "INSERT INTO trading_days(ins_code,date,jalali_date,is_trading_day,source_url,retrieved_at) "
        "VALUES (?,?,?,1,'u','t')", (INS, day_iso, "1398/01/01"))
    repo.conn.commit()


def _issue(repo):
    def issue(severity, code, message="", *, date=None, scheme=None, sid=None, raw=None):
        repo.add_issue(ins_code=INS, symbol="تست", date=date, scheme=scheme, sid=sid,
                       severity=severity, code=code, message=message, raw=raw)
    return issue


def _cov_status(repo, day_iso):
    cov = repo.get_coverage(INS, "instrument_history")
    row = cov.get(("instrument_history", f"dEven:{date_to_deven(dt.date.fromisoformat(day_iso))}"))
    return row["status"] if row else None


def _total(repo, day_iso):
    rows = {r["date"]: r for r in repo.get_share_counts(INS)}
    row = rows.get(day_iso)
    return row["total_shares"] if row else None


# ------------------------------------------------------- selection rules

def test_selection_only_eligible_dates(tmp_path):
    _, repo, client = _client(tmp_path, lambda r: httpx.Response(404, text="x"))
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    _seed_cov(repo, "2019-11-06", "failed", old=True)
    _seed_cov(repo, "2019-11-07", "unparseable", old=True)
    _seed_cov(repo, "2019-11-08", "ok", old=True)
    _seed_cov(repo, "2019-11-10", "empty", old=True)
    _seed_cov(repo, "2019-11-11", "not_found", old=True)
    sel = select_history_recovery(repo, INS, 3600)
    assert [d.isoformat() for d in sel["eligible"]] == ["2019-11-05", "2019-11-06", "2019-11-07"]
    assert sel["skipped_ok_empty_count"] == 2
    assert sel["excluded_cooldown"] == []
    assert not sel["endpoint_down_active"] and not sel["endpoint_down_expired"]
    client.close()


def test_selection_cooldown_active_500_skipped(tmp_path):
    _, repo, client = _client(tmp_path, lambda r: httpx.Response(404, text="x"))
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=False)  # stamped now
    _seed_cov(repo, "2019-11-06", "failed", old=True)
    sel = select_history_recovery(repo, INS, 3600)
    assert [d.isoformat() for d in sel["eligible"]] == ["2019-11-06"]
    assert [d.isoformat() for d in sel["excluded_cooldown"]] == ["2019-11-05"]
    client.close()


def test_selection_adaptive_unattempted_dates_not_selected(tmp_path):
    _, repo, client = _client(tmp_path, lambda r: httpx.Response(404, text="x"))
    _seed_trading_day(repo, "2019-11-05")
    _seed_trading_day(repo, "2019-11-06")
    _seed_cov(repo, "2019-11-06", "failed", old=True)
    # 2019-11-05 has a trading day but no coverage row: adaptive sampling
    # gap, not a failure -- it must NOT be selected without endpoint-down.
    sel = select_history_recovery(repo, INS, 3600)
    assert [d.isoformat() for d in sel["eligible"]] == ["2019-11-06"]
    client.close()


def test_budget_bounds(tmp_path):
    b = history_recovery_budget(40)
    assert b["dates"] == 40
    assert b["representative_probes_at_most"] == 5
    assert b["boundary_probes_at_most"] == 15
    assert b["max_requests_if_all_500_or_ok"] == 80
    assert b["max_requests_absolute"] == 240
    assert history_recovery_budget(0)["max_requests_absolute"] == 0


# ------------------------------------------------------- live recovery

def test_completed_symbol_recovers_without_progress_reset(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (200, 7000.0), "20191106": (200, 8000.0)}, calls), **PROD_CFG)
    repo.set_progress(INS, "تست", "done", "completed", params_hash="abc", detail='{"x": 1}')
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    _seed_cov(repo, "2019-11-06", "failed", old=True)
    result = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert result["status"] == "recovered"
    assert _total(repo, "2019-11-05") == 7000
    assert _total(repo, "2019-11-06") == 8000
    assert _cov_status(repo, "2019-11-05") == "ok"
    prog = repo.get_progress(INS)
    assert prog["status"] == "completed" and prog["params_hash"] == "abc"
    assert prog["detail"] == '{"x": 1}'
    client.close()


def test_history_500_bounded_to_two_requests(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (500, None), "20191106": (200, 8000.0)}, calls), **PROD_CFG)
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    _seed_cov(repo, "2019-11-06", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    result = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert result["status"] == "recovered"
    n500 = sum(1 for u in calls if u.endswith("/20191105"))
    assert n500 == 2, f"bounded 500 retry must make 2 requests, made {n500}"
    assert _cov_status(repo, "2019-11-05") == COVERAGE_HTTP_500_EXHAUSTED
    assert _total(repo, "2019-11-06") == 8000
    client.close()


def test_history_502_retains_full_retry_behavior(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (502, None)}, calls), **PROD_CFG)
    _seed_cov(repo, "2019-11-05", "failed", old=True)
    result = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert result["status"] == "recovered"
    assert sum(1 for u in calls if u.endswith("/20191105")) == 6
    assert _cov_status(repo, "2019-11-05") == "failed"
    client.close()


def test_failed_retry_preserves_stored_total(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (500, None)}, calls), **PROD_CFG)
    repo.upsert_share_counts(INS, [dict(date="2019-11-05", total_shares=5000,
                                        previous_total_shares=None, total_shares_change=None,
                                        basis="dated_instrument_history", data_available=1,
                                        source="seed", note=None, source_url="u",
                                        retrieved_at="t", effective_date=None)])
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    result = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert result["status"] == "recovered"
    assert _total(repo, "2019-11-05") == 5000
    assert _cov_status(repo, "2019-11-05") == COVERAGE_HTTP_500_EXHAUSTED
    client.close()


def test_no_unrelated_endpoints_called(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (200, 7000.0), "20191106": (500, None)}, calls), **PROD_CFG)
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    _seed_cov(repo, "2019-11-06", "failed", old=True)
    recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert calls, "recovery must make History requests"
    assert all("GetInstrumentHistory" in u for u in calls), calls
    client.close()


def test_interruption_and_rerun_lose_nothing(tmp_path):
    calls = []
    responses = {"20191105": (200, 7000.0), "20191106": (500, None)}
    cfg, repo, client = _client(tmp_path, _history_handler(responses, calls), **PROD_CFG)
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    _seed_cov(repo, "2019-11-06", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    first = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert first["status"] == "recovered"
    assert _total(repo, "2019-11-05") == 7000
    assert _cov_status(repo, "2019-11-06") == COVERAGE_HTTP_500_EXHAUSTED
    # Second run: clear the HTTP cache so a re-request of 2019-11-05
    # would be observable, age the failed date past its cooldown (as a
    # later run after expiry would see it), then make it succeed.
    repo.conn.execute("DELETE FROM http_cache")
    repo.conn.execute(
        "UPDATE collection_coverage SET updated_at=? "
        "WHERE ins_code=? AND endpoint='instrument_history' AND request_key=?",
        (OLD_TS, INS, f"dEven:{date_to_deven(dt.date(2019, 11, 6))}"))
    repo.conn.commit()
    responses["20191106"] = (200, 9000.0)
    responses["20191105"] = (200, 1111.0)
    calls.clear()
    second = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert second["status"] == "recovered"
    assert not any(u.endswith("/20191105") for u in calls), "recovered date must not be re-requested"
    assert _total(repo, "2019-11-05") == 7000, "recovered total must survive the rerun"
    assert _total(repo, "2019-11-06") == 9000
    client.close()


# ------------------------------------------------------- endpoint-down

def test_endpoint_down_active_blocks_with_zero_requests(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler({}, calls), **PROD_CFG)
    repo.set_coverage(INS, "instrument_history", ENDPOINT_REQUEST_KEY,
                      COVERAGE_ENDPOINT_DOWN, 0, "all probes 500")
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    result = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert result["status"] == "blocked"
    assert calls == [] and client.network_requests == 0
    client.close()


def test_endpoint_down_expired_recovers_skipped_scope(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (200, 7000.0), "20191107": (200, 9000.0)}, calls), **PROD_CFG)
    repo.set_coverage(INS, "instrument_history", ENDPOINT_REQUEST_KEY,
                      COVERAGE_ENDPOINT_DOWN, 0, "all probes 500")
    repo.conn.execute(
        "UPDATE collection_coverage SET updated_at=? WHERE request_key=?", (OLD_TS, ENDPOINT_REQUEST_KEY))
    repo.conn.commit()
    _seed_trading_day(repo, "2019-11-05")  # skipped, no per-date row
    _seed_trading_day(repo, "2019-11-06")  # already ok
    _seed_trading_day(repo, "2019-11-07")  # failed row
    _seed_cov(repo, "2019-11-06", "ok", old=True)
    _seed_cov(repo, "2019-11-07", "failed", old=True)
    result = recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    assert result["status"] == "recovered"
    assert result["endpoint_down_expired"] is True
    assert _total(repo, "2019-11-05") == 7000
    assert _total(repo, "2019-11-07") == 9000
    assert not any(u.endswith("/20191106") for u in calls), "ok date must not be re-requested"
    client.close()


# ------------------------------------------------------- dry-run purity

def test_dry_run_makes_no_requests_or_writes(tmp_path):
    calls = []
    cfg, repo, client = _client(tmp_path, _history_handler(
        {"20191105": (200, 7000.0)}, calls), **PROD_CFG)
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    _seed_cov(repo, "2019-11-06", "ok", old=True)
    cov_before = repo.get_coverage(INS, "instrument_history")
    counts_before = repo.get_share_counts(INS)
    result = recover_instrument_history(None, repo, cfg, COMPANY, _issue(repo), dry_run=True)
    assert result["status"] == "dry_run"
    assert result["eligible"] == ["2019-11-05"]
    assert result["skipped_ok_empty_count"] == 1
    assert result["budget"]["max_requests_if_all_500_or_ok"] == 2
    assert result["budget"]["max_requests_absolute"] == 6
    assert calls == [] and client.network_requests == 0
    assert repo.get_coverage(INS, "instrument_history") == cov_before
    assert repo.get_share_counts(INS) == counts_before
    client.close()


def test_recover_refuses_force_refresh(tmp_path):
    cfg, repo, client = _client(tmp_path, lambda r: httpx.Response(404, text="x"), **PROD_CFG)
    cfg.force_refresh = True
    with pytest.raises(ValueError, match="force-refresh"):
        recover_instrument_history(client, repo, cfg, COMPANY, _issue(repo))
    client.close()


# ------------------------------------------------------- CLI wiring

def test_parser_defaults_unchanged(tmp_path):
    args = build_parser().parse_args(["--symbol", "تست"])
    assert args.recover_history is False
    assert args.dry_run is False
    assert args.force_refresh is False
    assert args.symbol == "تست"


def test_cli_usage_errors_return_2_without_touching_db(tmp_path):
    db = tmp_path / "cli.sqlite"
    assert main(["--recover-history", "--all", "--db", str(db)]) == 2
    assert main(["--recover-history", "--force-refresh", "--symbol", "تست", "--db", str(db)]) == 2
    assert main(["--dry-run", "--symbol", "تست", "--db", str(db)]) == 2
    assert not db.exists()


def test_cli_dry_run_end_to_end(tmp_path):
    """Seed a disposable DB, run main() --recover-history --dry-run in
    a subprocess, and prove the plan is reported with zero DB change."""
    import os
    from pathlib import Path
    from database.sqlite import connect as sqlite_connect
    db = tmp_path / "dry.sqlite"
    logdir = tmp_path / "log"
    repo = Repository(sqlite_connect(db))
    repo.upsert_company(InstrumentRef(ins_code=INS, symbol="تست", name="شرکت تست", cisin=CISIN),
                        normalize_fa("تست"), "http://seed")
    _seed_cov(repo, "2019-11-05", COVERAGE_HTTP_500_EXHAUSTED, old=True)
    # Download-eligibility gate: dry-run recovery is a collection path,
    # so it needs a valid mapping and a stored eligible classification.
    # Dry-run uses stored classification only (zero network), so the
    # row must already exist here.
    from services.universe import Evidence, classify
    _mapping = {"BOARD_TSE": "TSE", "BOARD_IFB": "IFB",
                "BOARD_BASE": "IFB_BASE", "BOARD_OTHER": "OTHER"}
    _ev = Evidence(ins_code=INS, symbol="تست", name="شرکت تست", flow_title="BOARD_TSE",
                   mw_flow=1, info_status="ok")
    repo.upsert_universe(_ev, classify(_ev, _mapping))
    mapping_file = tmp_path / "markets.json"
    mapping_file.write_text(json.dumps({"flow_title_markets": _mapping}), encoding="utf-8")
    repo.conn.close()
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    # PYTHONUTF8=1: without it, the Windows console encoding (cp1252)
    # drops log lines containing the Persian symbol, exactly the
    # Stage 42 CLI-help failure mode.
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "main.py", "--symbol", "تست", "--recover-history", "--dry-run",
         "--db", str(db), "--log-dir", str(logdir),
         "--equity-markets", str(mapping_file)],
        cwd=str(repo_root), capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "eligible=1" in proc.stdout
    assert "2019-11-05" in proc.stdout
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
