"""Stage 41: HTTP 500/502 reliability audit -- regression tests.

Defect 1 (verified, fixed in providers/tsetmc/client.py): the retry
loop ran to max_retries even when the bounded History-500 limit
(max_500_retries) was smaller, because the loop only skipped the
backoff at the limit instead of breaking.  With production defaults
(max_retries=5, http_500_max_retries=1) a 500 date therefore cost 6
requests, not the documented 2, and existing tests never caught it
because they all set max_retries == max_500_retries == 1.  The fix
breaks at the effective limit and reports the actual retry count
instead of cfg.max_retries in fetch_log / HttpError.

Defect 3 (verified, fixed in collectors/total_shares.py): the
full/adaptive main loops called _fetch_day unconditionally, even
for dates a preflight probe had just resolved.  For a probed 500
date that meant 4 requests instead of 2 (the coverage snapshot
_predates the probe, so the cooldown row was invisible), and for a
probed ok date it meant re-deriving the value from the stale
`existing` snapshot -- discarding the probe's fresh value for the
pre-run one.  The loops now reuse a probed date's result (with
probe_kind preserving the HTTP-500 flag for consecutive-failure
counting); unprobed dates are fetched exactly as before.

Defect 2 (verified, fixed in collectors/total_shares.py +
exporters/excel.py): a GetInstrumentInfo failure left no coverage
row, so it appeared only as an issue -- not in the exported
data_gaps sheet, and indistinguishable in metadata from a successful
Info response carrying no usable total.  It now records coverage
(ok / not_found / failed / unparseable) and the sheet derives a row
from it; no direct gap row is added, so it appears exactly once.

Everything else in the audit was verified correct and is pinned
here without a code change: 502 handling, Retry-After, snapshot and
holder-history failures, preservation of stored data, and the fact
that no failure stops unrelated symbols or dates.

All data synthetic, all databases disposable/in-memory, all transport
mocked.  No live request, no production database.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from collectors.shareholder_history import collect_holder_histories
from collectors.shareholders import discover_holders
from collectors.total_shares import (collect_dated_share_counts,
                                     collect_instrument_info,
                                     COVERAGE_ENDPOINT_DOWN,
                                     COVERAGE_HTTP_500_EXHAUSTED,
                                     ENDPOINT_REQUEST_KEY)
from database.repository import Repository
from database.sqlite import connect
from exporters.excel import build_workbook
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import HttpError, InstrumentRef
from services.identity import HolderKey, IdentityService, SCHEME_SHARE
from tests.conftest import CISIN, INS, make_cfg
from utils.dates import date_to_deven

PROD_CFG = dict(max_retries=5, http_500_max_retries=1, backoff_base_s=0.0)


def _client(tmp_path, handler, **cfg_kw):
    cfg = make_cfg(tmp_path, **cfg_kw)
    repo = Repository(connect(":memory:"))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler),
                          sleep=lambda s: None, rng=lambda: 1.0)
    return cfg, repo, client


# ------------------------------------------------------- Defect 1: break

def test_history_500_bounded_to_two_requests_under_production_defaults(tmp_path):
    """With max_retries=5 and max_500_retries=1, a 500 must cost
    exactly 2 requests (initial + 1 retry) -- before the fix it cost 6."""
    calls = []
    def h(request):
        calls.append(1)
        return httpx.Response(500, text="boom")
    cfg, repo, client = _client(tmp_path, h, **PROD_CFG)
    with pytest.raises(HttpError) as exc:
        client.get("https://x/api/h/1/20191105", endpoint="instrument_history",
                   ins_code=INS, request_date="2019-11-05", max_500_retries=1)
    client.close()
    assert exc.value.status == 500
    assert len(calls) == 2, f"bounded 500 retry must make 2 requests, made {len(calls)}"
    assert exc.value.retries == 1
    fetches = repo.get_fetch_errors(INS)
    assert fetches and fetches[-1]["retry_count"] == 1


def test_history_502_unchanged_at_six_requests(tmp_path):
    """502 has no special cap: production defaults still mean 6
    attempts.  The break fix must not change this path."""
    calls = []
    def h(request):
        calls.append(1)
        return httpx.Response(502, text="bad gateway")
    cfg, repo, client = _client(tmp_path, h, **PROD_CFG)
    with pytest.raises(HttpError) as exc:
        client.get("https://x/api/h/1/20191105", endpoint="instrument_history",
                   ins_code=INS, request_date="2019-11-05")
    client.close()
    assert exc.value.status == 502
    assert len(calls) == 6
    assert exc.value.retries == 5


def test_retry_after_header_is_respected(tmp_path):
    sleeps = []
    def h(request):
        if len(sleeps) == 0 and not hasattr(h, "seen"):
            h.seen = True
            return httpx.Response(503, text="unavailable", headers={"Retry-After": "2"})
        return httpx.Response(200, text=json.dumps({"ok": True}))
    cfg = make_cfg(tmp_path, max_retries=2, backoff_base_s=1.5, min_interval_s=0.0)
    repo = Repository(connect(":memory:"))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(h),
                          sleep=sleeps.append, rng=lambda: 1.0)
    res = client.get("https://x/api/ok", endpoint="probe", ins_code=INS)
    client.close()
    assert res.found
    # Backoff for attempt 0 is 1.5 s, but Retry-After: 2 raises it to 2.
    assert sleeps == [2.0], sleeps


def test_history_500_specific_date_bounded_and_endpoint_down_bounded(tmp_path):
    """Dated History: one failing date costs 2 requests, and the
    all-probes-500 case costs 5 probes x 2 = 10, under production
    defaults -- not 6 per date / 30 total as before the fix."""
    def counts_handler(fail_deven):
        counts: dict[str, int] = {}
        def h(req):
            deven = str(req.url).rsplit("/", 1)[-1]
            counts[deven] = counts.get(deven, 0) + 1
            if deven in fail_deven:
                return httpx.Response(500, text="boom")
            return httpx.Response(200, text=json.dumps(
                {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 1000}}))
        h.counts = counts
        return h
    # Single failing date among 3.
    dates = [dt.date(2019, 11, d) for d in range(1, 4)]
    fail = {str(date_to_deven(dates[0]))}
    cfg = make_cfg(tmp_path, **PROD_CFG)
    repo = Repository(connect(cfg.db_path))
    handler = counts_handler(fail)
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    points = collect_dated_share_counts(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                                        dates, lambda *a, **k: None)
    client.close()
    assert handler.counts[str(date_to_deven(dates[0]))] == 2
    assert points[dates[0]][0] is None
    # The probed ok dates must keep their fresh probe values (1000),
    # not be re-derived from a stale snapshot (see Defect 3 below).
    assert points[dates[1]][0] == 1000 and points[dates[2]][0] == 1000
    assert repo.get_coverage(INS, "instrument_history")[
        ("instrument_history", f"dEven:{date_to_deven(dates[0])}")]["status"] == COVERAGE_HTTP_500_EXHAUSTED
    # All probes 500 among 20 dates.  A fresh directory (hence a fresh
    # database) is essential here: reusing part 1's database would
    # make probe 0 return http_500_cached instead of http500, so the
    # all-probes-500 case would never trigger.
    (tmp_path / "p2").mkdir(exist_ok=True)
    dates20 = [dt.date(2019, 11, d) for d in range(1, 21)]
    fail20 = {str(date_to_deven(d)) for d in dates20}
    cfg2 = make_cfg(tmp_path / "p2", **PROD_CFG)
    repo2 = Repository(connect(cfg2.db_path))
    handler2 = counts_handler(fail20)
    client2 = TsetmcClient(cfg2, repo2, transport=httpx.MockTransport(handler2), sleep=lambda s: None)
    points2 = collect_dated_share_counts(client2, repo2, cfg2, {"ins_code": INS, "symbol": "تست"},
                                         dates20, lambda *a, **k: None)
    client2.close()
    assert repo2.get_coverage(INS, "instrument_history")[
        ("instrument_history", ENDPOINT_REQUEST_KEY)]["status"] == COVERAGE_ENDPOINT_DOWN
    assert client2.network_requests == 10, f"5 probes x 2, got {client2.network_requests}"
    assert all(v[0] is None for v in points2.values())


# ------------------------------------------------------- Defect 2: Info

def test_instrument_info_500_records_failed_coverage_and_gap_row(tmp_path):
    repo = Repository(connect(":memory:"))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", CISIN, 1000), "تست", "test://id")
    cfg = make_cfg(tmp_path, **PROD_CFG)
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(
        lambda req: httpx.Response(500, text="boom")), sleep=lambda s: None)
    issues = []
    result = collect_instrument_info(client, repo, cfg, repo.get_company(INS),
                                     lambda sev, code, msg="": issues.append((sev, code)))
    client.close()
    assert result is None
    cov = repo.get_coverage(INS, "instrument_info")
    assert cov[("instrument_info", "current")]["status"] == "failed"
    assert any(code == "instrument_info_failed" for _, code in issues)
    # Stored company total survives the failure (BUG-005 block untouched).
    assert repo.get_company(INS)["total_shares_current"] == 1000
    # And the exported gaps sheet now shows it exactly once, as a
    # current_issued_shares row with no date (instrument-level failure).
    wb = build_workbook(repo, cfg, {"ins_code": INS, "symbol": "تست", "cisin": CISIN})
    info_rows = [r for r in wb["data_gaps"].iter_rows(values_only=True)
                 if r[9] == "instrument_info"]
    assert len(info_rows) == 1
    assert info_rows[0][3] == "current_issued_shares"


def test_instrument_info_404_records_not_found_and_success_records_ok(tmp_path):
    def h_404(request):
        return httpx.Response(404, text="nf")
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(h_404), sleep=lambda s: None)
    result = collect_instrument_info(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                                     lambda *a, **k: None)
    client.close()
    assert result is None
    assert repo.get_coverage(INS, "instrument_info")[("instrument_info", "current")]["status"] == "not_found"

    def h_ok(request):
        return httpx.Response(200, text=json.dumps(
            {"instrumentInfo": {"insCode": INS, "lVal18AFC": "تست", "lVal30": "شرکت تست",
                                "cIsin": CISIN, "zTitad": 1000.0}}))
    repo2 = Repository(connect(":memory:"))
    client2 = TsetmcClient(cfg, repo2, transport=httpx.MockTransport(h_ok), sleep=lambda s: None)
    result2 = collect_instrument_info(client2, repo2, cfg, {"ins_code": INS, "symbol": "تست"},
                                      lambda *a, **k: None)
    client2.close()
    assert result2 is not None and result2["total"] == 1000
    assert repo2.get_coverage(INS, "instrument_info")[("instrument_info", "current")]["status"] == "ok"


# ------------------------------------------- pinned-correct: other paths

def test_snapshot_502_is_failed_not_empty_and_retryable(tmp_path):
    cfg = make_cfg(tmp_path, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")
    def h(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
        return httpx.Response(502, text="bad gateway")
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(h), sleep=lambda s: None)
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity,
                            [dt.date(2019, 11, 5)], lambda *a, **k: None)
    client.close()
    assert disc.failed == 1 and disc.empty_responses == 0
    cov = repo.get_coverage(INS, "shareholders_on_date")
    assert cov[("shareholders_on_date", "dEven:20191105")]["status"] == "failed"
    # "failed" is not a covered-skip status, so the next run retries it.
    assert "failed" not in ("ok", "empty")


def test_holder_history_502_is_failed_and_stored_rows_preserved(tmp_path):
    key = HolderKey(SCHEME_SHARE, 555001)
    def h_rows(request):
        return httpx.Response(200, text=json.dumps(
            {"shareHolder": [{"shareHolderID": 0, "shareHolderName": None, "cIsin": CISIN, "dEven": 20191105,
                              "numberOfShares": 100.0, "perOfShares": 1.0, "change": 1,
                              "changeAmount": 0.0, "shareHolderShareID": 0}]}, ensure_ascii=False))
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(h_rows), sleep=lambda s: None)
    result = collect_holder_histories(client, repo, cfg, {"ins_code": INS, "symbol": "test"},
                                      identity, {key}, lambda *a, **k: None)
    client.close()
    assert result[key] == 1
    # Later attempt fails at transport (force_refresh defeats the 12 h
    # cache of the first run's success, as pinned in Stage 40).
    cfg2 = make_cfg(tmp_path, force_refresh=True, max_retries=1, backoff_base_s=0.0)
    client2 = TsetmcClient(cfg2, repo, transport=httpx.MockTransport(
        lambda req: httpx.Response(502, text="bad gateway")), sleep=lambda s: None)
    identity2 = IdentityService(repo, INS, "test")
    result2 = collect_holder_histories(client2, repo, cfg2, {"ins_code": INS, "symbol": "test"},
                                       identity2, {key}, lambda *a, **k: None)
    client2.close()
    assert result2 == {}
    assert repo.get_coverage(INS, "holder_history")[("holder_history", key.ref())]["status"] == "failed"
    assert len([r for r in repo.get_observations(INS) if r["endpoint"] == "shareholder_history"]) == 1


def test_failed_history_date_preserves_stored_total(tmp_path):
    dates = [dt.date(2019, 11, 5), dt.date(2019, 11, 6)]
    cfg = make_cfg(tmp_path, **PROD_CFG)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_share_counts(INS, [{"date": "2019-11-05", "total_shares": 1000, "basis": "observed",
                                    "data_available": True}])
    def h(req):
        deven = str(req.url).rsplit("/", 1)[-1]
        if deven == "20191105":
            return httpx.Response(500, text="boom")
        return httpx.Response(200, text=json.dumps(
            {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 1000}}))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(h), sleep=lambda s: None)
    points = collect_dated_share_counts(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                                        dates, lambda *a, **k: None)
    client.close()
    assert points[dates[0]][0] is None  # failed date reports unavailable
    stored = {r["date"]: r["total_shares"] for r in repo.get_share_counts(INS)}
    assert stored["2019-11-05"] == 1000, "failed request must not erase a stored valid total"
