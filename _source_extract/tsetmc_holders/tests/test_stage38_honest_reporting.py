"""Stage 38 (Stage A of the Stage 37 diagnosis): honest error reporting
without changing collection behaviour.

Reporting-only changes under test:
  WS1: snapshot empty responses split by trading status (trading /
       non-trading / unknown), with the coverage status still "empty"
       and no change to which dates are requested, skipped or cached.
  WS2: holder-history coverage statuses distinguish 200-with-zero-rows
       ("empty"), 404 ("not_found"), no history-capable id
       ("no_history_id"), transport/parse failure after retries
       ("failed"), and unprobed snapshot-only holders
       ("skipped_ondate").  Source order, fallback and the default
       --probe-record-ids behaviour are unchanged.
  WS3: dated share-count outcomes are exposed per symbol: post-run
       coverage counts for http_500_exhausted / endpoint_down /
       empty / not_found / failed / unparseable, surfaced through the
       pipeline stats (which the Excel metadata sheet already mirrors
       as run.* keys).  Retry counts and cooldowns are unchanged.

All data synthetic, all databases disposable/in-memory, all transport
mocked.  No live request, no production database.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from collectors.pipeline import Pipeline
from collectors.shareholder_history import collect_holder_histories
from collectors.shareholders import discover_holders
from collectors.total_shares import (collect_dated_share_counts,
                                     COVERAGE_HTTP_500_EXHAUSTED,
                                     COVERAGE_ENDPOINT_DOWN,
                                     ENDPOINT_REQUEST_KEY)
from database.repository import Repository
from database.sqlite import connect
from exporters.excel import build_workbook
from providers.tsetmc.client import TsetmcClient
from services.identity import (SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE,
                               HolderKey, IdentityService)
from tests.conftest import CISIN, INS, make_cfg
from utils.dates import date_to_deven

TRADING = dt.date(2019, 11, 17)
NONTRADING = dt.date(2019, 11, 8)


def _issues():
    seen = []
    return seen, lambda *a, **k: seen.append((a, k))


def _discover(tmp_path, snapshot_dates, trading_days, handler):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    issues, issue = _issues()
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity,
                            snapshot_dates, issue, trading_days=trading_days)
    client.close()
    return disc, repo


def _snapshot_handler(empty_dates):
    """shareholder_last returns no holders; dated snapshots are empty
    exactly for the dates in ``empty_dates`` (as deven strings)."""
    def h(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
        if p.startswith("Shareholder/"):
            day = p.split("/")[-1]
            if day in empty_dates:
                return httpx.Response(200, text=json.dumps({"shareShareholder": []}, ensure_ascii=False))
            return httpx.Response(200, text=json.dumps(
                {"shareShareholder": [{"shareHolderID": 0, "shareHolderName": "H",
                                       "cIsin": CISIN, "dEven": int(day), "numberOfShares": 100.0,
                                       "perOfShares": 1.0, "change": 1, "changeAmount": 0.0,
                                       "shareHolderShareID": 777001}]}, ensure_ascii=False))
        return httpx.Response(404, text="nf")
    return h


def _cov(repo, endpoint, key):
    return repo.get_coverage(INS, endpoint).get((endpoint, key), {}).get("status")


# ------------------------------------------------------------------ WS1

def test_empty_snapshot_on_trading_day_is_split(tmp_path):
    disc, repo = _discover(tmp_path, [TRADING], {TRADING: True},
                           _snapshot_handler({"20191117"}))
    assert disc.empty_responses == 1 and disc.empty_trading == 1
    assert disc.empty_nontrading == 0 and disc.empty_unknown == 0 and disc.failed == 0
    cov = repo.get_coverage(INS, "shareholders_on_date")
    assert cov[("shareholders_on_date", "dEven:20191117")]["status"] == "empty"
    assert "(trading day)" in cov[("shareholders_on_date", "dEven:20191117")]["detail"]
    gaps = repo.get_gaps(INS)
    assert any("trading day" in g["reason"] for g in gaps)


def test_empty_snapshot_on_nontrading_day_is_split(tmp_path):
    disc, repo = _discover(tmp_path, [NONTRADING], {NONTRADING: False},
                           _snapshot_handler({"20191108"}))
    assert disc.empty_responses == 1 and disc.empty_nontrading == 1
    assert disc.empty_trading == 0 and disc.empty_unknown == 0
    cov = repo.get_coverage(INS, "shareholders_on_date")
    assert "(non-trading day)" in cov[("shareholders_on_date", "dEven:20191108")]["detail"]


def test_empty_snapshot_without_trading_map_is_unknown(tmp_path):
    disc, repo = _discover(tmp_path, [TRADING], None, _snapshot_handler({"20191117"}))
    assert disc.empty_responses == 1 and disc.empty_unknown == 1
    assert disc.empty_trading == 0 and disc.empty_nontrading == 0
    cov = repo.get_coverage(INS, "shareholders_on_date")
    assert cov[("shareholders_on_date", "dEven:20191117")]["detail"] == "HTTP 200 with zero holders"


def test_snapshot_transport_error_is_failure_not_empty(tmp_path):
    def h(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
        return httpx.Response(502, text="bad gateway")
    disc, repo = _discover(tmp_path, [TRADING], {TRADING: True}, h)
    assert disc.failed == 1 and disc.empty_responses == 0
    assert disc.empty_trading == 0 and disc.empty_nontrading == 0
    assert _cov(repo, "shareholders_on_date", "dEven:20191117") == "failed"


# ------------------------------------------------------------------ WS2

def _history_client(tmp_path, handler, **cfg_kw):
    cfg = make_cfg(tmp_path, **cfg_kw)
    repo = Repository(connect(":memory:"))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    return cfg, repo, client


def _history_result(cfg, repo, client, key, company=None):
    identity = IdentityService(repo, INS, "test")
    issues, issue = _issues()
    result = collect_holder_histories(client, repo, cfg,
                                      company or {"ins_code": INS, "symbol": "test"},
                                      identity, {key}, issue)
    client.close()
    return result, repo


def _hist_handler(mode):
    def h(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetShareHolderHistory/"):
            if mode == "empty":
                return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
            if mode == "not_found":
                return httpx.Response(404, text="nf")
            if mode == "transport":
                return httpx.Response(502, text="bad gateway")
            raise AssertionError(f"unexpected history mode {mode}")
        return httpx.Response(404, text="nf")
    return h


def test_holder_history_api_empty_is_empty(tmp_path):
    cfg, repo, client = _history_client(tmp_path, _hist_handler("empty"))
    result, repo = _history_result(cfg, repo, client, HolderKey(SCHEME_SHARE, 555001))
    assert result == {}
    assert _cov(repo, "holder_history", "share_id:555001") == "empty"
    assert any(g["endpoint"] == "shareholder_history" for g in repo.get_gaps(INS))


def test_holder_history_api_404_is_not_found_not_empty(tmp_path):
    cfg, repo, client = _history_client(tmp_path, _hist_handler("not_found"))
    result, repo = _history_result(cfg, repo, client, HolderKey(SCHEME_SHARE, 555001))
    assert result == {}
    # A 404 for this id is reported as not_found only; it is not claimed
    # to prove the holder has no history anywhere.
    assert _cov(repo, "holder_history", "share_id:555001") == "not_found"


def test_holder_history_transport_failure_is_failed_not_empty(tmp_path):
    cfg, repo, client = _history_client(tmp_path, _hist_handler("transport"))
    result, repo = _history_result(cfg, repo, client, HolderKey(SCHEME_SHARE, 555001))
    assert result == {}
    assert _cov(repo, "holder_history", "share_id:555001") == "failed"


def test_holder_with_no_history_capable_id_is_no_history_id(tmp_path):
    # SCHEME_HOLDER with no stored link: the API has no share id to try,
    # and the legacy source cannot run without a cIsin (company has none).
    cfg, repo, client = _history_client(tmp_path, _hist_handler("empty"))
    result, repo = _history_result(cfg, repo, client, HolderKey(SCHEME_HOLDER, 27549509))
    assert result == {}
    assert _cov(repo, "holder_history", "holder_id:27549509") == "no_history_id"


def test_ondate_holder_skipped_without_probe_is_recorded(tmp_path):
    cfg, repo, client = _history_client(tmp_path, _hist_handler("empty"))
    assert cfg.probe_record_ids is False  # default preserved
    result, repo = _history_result(cfg, repo, client, HolderKey(SCHEME_ONDATE, 888001))
    assert result == {}
    assert _cov(repo, "holder_history", "ondate_share_id:888001") == "skipped_ondate"
    # A skip is not a failure: no data gap is recorded for a holder that
    # was never attempted.
    assert not [g for g in repo.get_gaps(INS) if g["shareholder_id"] == 888001]


def test_ondate_holder_probed_when_flag_enabled(tmp_path):
    def h(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetShareHolderHistory/"):
            return httpx.Response(200, text=json.dumps(
                {"shareHolder": [{"shareHolderID": 0, "shareHolderName": "H", "cIsin": CISIN,
                                  "dEven": 20191117, "numberOfShares": 100.0, "perOfShares": 1.0,
                                  "change": 1, "changeAmount": 0.0, "shareHolderShareID": 888001}]},
                ensure_ascii=False))
        return httpx.Response(404, text="nf")
    cfg, repo, client = _history_client(tmp_path, h, probe_record_ids=True)
    result, repo = _history_result(cfg, repo, client, HolderKey(SCHEME_ONDATE, 888001))
    assert result[HolderKey(SCHEME_ONDATE, 888001)] == 1
    assert _cov(repo, "holder_history", "ondate_share_id:888001") == "ok"


# ------------------------------------------------------------------ WS3

def _counts_handler(fail_deven):
    def h(req):
        deven = str(req.url).rsplit("/", 1)[-1]
        if deven in fail_deven:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, text=json.dumps(
            {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 1000}}))
    return h


def test_http500_exhausted_specific_dates_and_stored_total_preserved(tmp_path):
    dates = [dt.date(2019, 11, d) for d in range(1, 8)]
    fail = {str(date_to_deven(d)) for d in dates[:2]}
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    # A previously stored valid total for a date that now 500s must survive.
    repo.upsert_share_counts(INS, [{"date": "2019-11-01", "total_shares": 1000, "basis": "observed", "data_available": True}])
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_counts_handler(fail)),
                          sleep=lambda s: None)
    points = collect_dated_share_counts(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                                        dates, lambda *a, **k: None)
    client.close()
    cov = repo.get_coverage(INS, "instrument_history")
    assert cov[("instrument_history", "dEven:20191101")]["status"] == COVERAGE_HTTP_500_EXHAUSTED
    assert cov[("instrument_history", "dEven:20191102")]["status"] == COVERAGE_HTTP_500_EXHAUSTED
    assert all(points[d][0] == 1000 for d in dates[2:])
    stored = {r["date"]: r["total_shares"] for r in repo.get_share_counts(INS)}
    assert stored["2019-11-01"] == 1000, "failed request must not erase a stored valid total"
    assert "http_500_endpoint_down" not in {c["status"] for c in cov.values()}


def test_all_probes_http500_marks_endpoint_down(tmp_path):
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    fail = {str(date_to_deven(d)) for d in dates}
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_counts_handler(fail)),
                          sleep=lambda s: None)
    points = collect_dated_share_counts(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                                        dates, lambda *a, **k: None)
    client.close()
    cov = repo.get_coverage(INS, "instrument_history")
    assert cov[("instrument_history", ENDPOINT_REQUEST_KEY)]["status"] == COVERAGE_ENDPOINT_DOWN
    assert all(total is None for total, _ in points.values())


# ------------------------------------------------- pipeline stats + export

def test_pipeline_stats_and_workbook_distinguish_outcomes(env):
    """End-to-end through Pipeline with the shared fake: force one
    trading-day and one non-trading-day snapshot empty, and History 500
    for the earliest dates.  Stats (and the exported metadata sheet)
    must show the split; the atomic export path is unchanged."""
    cfg, repo, _env_client, fake = env
    original = fake.handler

    def handler(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/") and not p.startswith("Shareholder/Get"):
            day = p.split("/")[-1]
            # NOTE: the fake's ondate responses label rows for the
            # requested day AND the next day, and discover_holders
            # counts a labelled date as covered, so 20191108 (the
            # non-trading day) is only requested itself if the
            # 20191107 response does not already label it.  Emptying
            # 20191107 as well is therefore required to exercise the
            # non-trading empty path end to end.
            if day in ("20191107", "20191108", "20191117"):
                return httpx.Response(200, text=json.dumps({"shareShareholder": []}, ensure_ascii=False))
        if p.startswith("Instrument/GetInstrumentHistory/"):
            day = p.split("/")[-1]
            if day in ("20191105", "20191106"):
                return httpx.Response(500, text="boom")
        return original(request)

    # NOTE: do NOT reassign fake.handler here.  The env fixture's
    # MockTransport already captured the original bound method, so
    # reassigning the attribute would silently leave the old handler in
    # place and this test would pass/fail for the wrong reasons.  Build
    # a fresh client around the wrapping handler instead.
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    res = Pipeline(cfg, repo, client).process("تست")
    client.close()
    assert res.status == "completed", res.error
    stats = json.loads(repo.get_progress(INS)["detail"] or "{}")
    assert stats["snapshot_empty"] == stats["snapshot_empty_trading"] + stats["snapshot_empty_nontrading"] + stats["snapshot_empty_unknown"]
    assert stats["snapshot_empty_nontrading"] >= 1, stats
    assert stats["snapshot_empty_trading"] >= 1, stats
    assert stats["issued_shares_http500_exhausted_dates"] >= 1, stats
    assert stats["issued_shares_http500_endpoint_down"] is False
    assert stats["holder_history_total"] >= 1
    assert stats["holder_history_attempted"] + stats["holder_history_skipped_ondate"] == stats["holder_history_total"]
    # Exported metadata mirrors the run stats (run.* keys).
    wb = build_workbook(repo, cfg, {"ins_code": INS, "symbol": "تست", "cisin": CISIN})
    meta = {row[0]: row[1] for row in wb["metadata"].iter_rows(values_only=True) if row[0]}
    assert "run.snapshot_empty_trading" in meta and "run.snapshot_empty_nontrading" in meta
    assert "run.issued_shares_http500_exhausted_dates" in meta
    assert "run.holder_history_attempted" in meta and "run.holder_history_total" in meta
    # Exported gaps distinguish the trading status via the coverage detail.
    gap_text = " ".join(str(row) for row in wb["data_gaps"].iter_rows(values_only=True))
    assert "non-trading day" in gap_text and "trading day" in gap_text
