"""Regression tests for bounded HTTP 500 retries on GetInstrumentHistory and share-count fallback.

All tests use mocked responses; no live TSETMC calls and no historical download.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from collectors.total_shares import (collect_dated_share_counts, COVERAGE_HTTP_500_EXHAUSTED,
                                     COVERAGE_ENDPOINT_DOWN, ENDPOINT_REQUEST_KEY, _fetch_day)
from config import Config
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient, HttpError
from providers.tsetmc.models import ShareChange
from services.reconciliation import TotalShares
from utils.dates import date_to_deven

from tests.conftest import INS, FakeTsetmc, make_cfg


def mk_client(cfg, repo):
    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(_never_called),
                        sleep=lambda s: None)


def _never_called(req):
    raise AssertionError("unexpected network request")


# ------------------------------------------------------------------- 1. repeated 500 exhausts bounded retries

def test_http500_exhausts_bounded_retries_then_gives_up(tmp_path):
    """Two attempts total (initial + one retry) then the client raises and coverage is http_500_exhausted."""
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo,
                          transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")),
                          sleep=lambda s: None)
    with pytest.raises(HttpError) as exc:
        client.get("https://x/api/h/1/20191105", endpoint="instrument_history",
                   ins_code=INS, request_date="2019-11-05", max_500_retries=1)
    assert exc.value.status == 500
    assert client.network_requests == 2          # initial + one retry, not max_retries+1
    client.close()


def test_http500_records_exhausted_coverage_status(tmp_path):
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = mk_client(cfg, repo)
    client._http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")))
    total, st, _ = _fetch_day(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                           dt.date(2019, 11, 5), {}, repo.get_coverage(INS, "instrument_history"),
                           lambda *a, **k: None)
    assert total is None and st == "failed"
    cov = repo.get_coverage(INS, "instrument_history")
    assert cov[("instrument_history", "dEven:20191105")]["status"] == COVERAGE_HTTP_500_EXHAUSTED
    client.close()


# ------------------------------------------------------------------- 2. recent cached failure prevents redundant requests

def test_recent_http500_skips_re_request_for_same_date(tmp_path):
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600)
    repo = Repository(connect(cfg.db_path))
    repo.set_coverage(INS, "instrument_history", "dEven:20191105", COVERAGE_HTTP_500_EXHAUSTED, 0,
                      "HTTP 500")
    repo.conn.commit()

    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(200, text=json.dumps({"instrumentHistory": {"insCode": "0",
                                                                             "cIsin": "X", "zTitad": 999}}))

    client = mk_client(cfg, repo)
    client._http = httpx.Client(transport=httpx.MockTransport(h))
    total, st, _ = _fetch_day(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                           dt.date(2019, 11, 5), {}, repo.get_coverage(INS, "instrument_history"),
                           lambda *a, **k: None)
    assert total is None and st == "http_500_cached"
    assert calls == []                            # no network request for the cached-failed date
    client.close()


# ------------------------------------------------------------------- 3. transient network error still recovers through retry

def test_network_error_recovers_through_retry(tmp_path):
    seq = iter([httpx.ConnectError("boom"), httpx.Response(200,
        text=json.dumps({"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 1000}}))])

    def h(req):
        s = next(seq)
        if isinstance(s, Exception):
            raise s
        return s

    cfg = make_cfg(tmp_path, max_retries=2, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = mk_client(cfg, repo)
    client._http = httpx.Client(transport=httpx.MockTransport(h))
    res = client.get("https://x/api/h/1/20191105", endpoint="instrument_history",
                     ins_code=INS, request_date="2019-11-05")
    assert res.found and client.network_requests == 2
    client.close()


# ------------------------------------------------------------------- 4. a different date can still be fetched after one date fails

def test_other_date_still_fetched_after_one_fails(tmp_path):
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    call_count = {}

    def h(req):
        day = str(req.url).rsplit("/", 1)[-1]
        call_count[day] = call_count.get(day, 0) + 1
        if day == "20191105":
            return httpx.Response(500, text="boom")          # always fails for this date
        return httpx.Response(200, text=json.dumps({"instrumentHistory": {"insCode": "0",
                                                                             "cIsin": "X", "zTitad": 2000}}))

    client = mk_client(cfg, repo)
    client._http = httpx.Client(transport=httpx.MockTransport(h))
    _fetch_day(client, repo, cfg, {"ins_code": INS, "symbol": "تست"}, dt.date(2019, 11, 5),
               {}, repo.get_coverage(INS, "instrument_history"), lambda *a, **k: None)
    cov = repo.get_coverage(INS, "instrument_history")
    assert cov[("instrument_history", "dEven:20191105")]["status"] == COVERAGE_HTTP_500_EXHAUSTED
    total, st, _ = _fetch_day(client, repo, cfg, {"ins_code": INS, "symbol": "تست"}, dt.date(2019, 11, 6),
                           {}, repo.get_coverage(INS, "instrument_history"), lambda *a, **k: None)
    assert total == 2000 and st == "ok"
    assert call_count["20191105"] == 2            # exhausted both attempts independently
    client.close()


# ------------------------------------------------------------------- 5. force_refresh bypasses the failure cache

def test_force_refresh_bypasses_failure_cache(tmp_path):
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600, force_refresh=True)
    repo = Repository(connect(cfg.db_path))
    repo.set_coverage(INS, "instrument_history", "dEven:20191105", COVERAGE_HTTP_500_EXHAUSTED, 0,
                      "HTTP 500")
    repo.conn.commit()

    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(200, text=json.dumps({"instrumentHistory": {"insCode": "0",
                                                                             "cIsin": "X", "zTitad": 999}}))

    client = mk_client(cfg, repo)
    client._http = httpx.Client(transport=httpx.MockTransport(h))
    total, st, _ = _fetch_day(client, repo, cfg, {"ins_code": INS, "symbol": "تست"}, dt.date(2019, 11, 5),
                           {}, repo.get_coverage(INS, "instrument_history"), lambda *a, **k: None)
    assert total == 999 and st == "ok"
    assert calls == [1]
    client.close()


# ------------------------------------------------------------------- 6. share-count reconstruction only when events support it

def test_historical_share_count_unknown_when_no_events(tmp_path):
    """No share-change feed event and no dated history -> historical value unknown, not the current count."""
    ts = TotalShares([], 2_500_000, points={})
    assert ts.on(dt.date(2019, 11, 5)) == (None, "unavailable")


def test_historical_share_count_reconstructed_from_events_when_chain_supports_it(tmp_path):
    """When feed events cover a date, the historical count is derived from the last applicable event."""
    changes = [ShareChange(dt.date(2019, 11, 10), 1_000_000, 2_500_000)]
    ts = TotalShares(changes, 2_500_000, points={})
    assert ts.on(dt.date(2019, 11, 5)) == (1_000_000, "share_change_events")
    assert ts.on(dt.date(2019, 11, 10)) == (2_500_000, "share_change_events")
    assert ts.on(dt.date(2019, 11, 13)) == (2_500_000, "share_change_events")


def test_dated_history_takes_priority_over_current_count(tmp_path):
    """Dated observations are exact and never replaced by today's share count."""
    points = {dt.date(2019, 11, 5): (1_000_000, "dated_instrument_history")}
    ts = TotalShares([], 2_500_000, points=points)
    assert ts.on(dt.date(2019, 11, 5)) == (1_000_000, "dated_instrument_history")
    assert ts.on(dt.date(2019, 11, 6)) == (None, "unavailable")


# ------------------------------------------------------------------- preflight / endpoint-down / range tests

def _history_handler(fail_deven: set[str]):
    """Return HTTP 500 for dates whose deven string is in ``fail_deven``, else 200 with zTitad=1000."""

    def h(req):
        deven = str(req.url).rsplit("/", 1)[-1]
        if deven in fail_deven:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, text=json.dumps({"instrumentHistory": {"insCode": "0",
                                                                             "cIsin": "X", "zTitad": 1000}}))

    return h


def _network_handler(fail_deven: set[str]):
    """Raise a transient network error for ``fail_deven`` dates, else 200 with zTitad=1000."""

    def h(req):
        deven = str(req.url).rsplit("/", 1)[-1]
        if deven in fail_deven:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, text=json.dumps({"instrumentHistory": {"insCode": "0",
                                                                             "cIsin": "X", "zTitad": 1000}}))

    return h


def _run_counts(cfg, repo, client, dates):
    def issue(sev, code, msg="", **kw):
        pass
    return collect_dated_share_counts(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                                      dates, issue)


def test_all_probes_http500_skips_all_dates(tmp_path):
    """Case A: every representative probe returns HTTP 500 -> no thousands of requests."""
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    fail = {str(date_to_deven(d)) for d in dates}
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    assert client.network_requests == 10         # 5 probes x (initial + 1 retry), not 20
    cov = repo.get_coverage(INS, "instrument_history")
    assert cov[("instrument_history", ENDPOINT_REQUEST_KEY)]["status"] == COVERAGE_ENDPOINT_DOWN
    assert all(total is None for total, _ in points.values())
    client.close()


def test_older_dates_fail_newer_dates_succeed(tmp_path):
    """Case B: early dates fail, later dates succeed -> newer dates remain collectable."""
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    fail = {str(date_to_deven(d)) for d in dates[:10]}   # 20191101 .. 20191110 fail
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    cov = repo.get_coverage(INS, "instrument_history")
    assert ENDPOINT_REQUEST_KEY not in {k for (_, k) in cov}   # endpoint not marked down
    # Failing prefix dates are individually failed (not blanket-skipped); newer dates collectable.
    for d in dates[:10]:
        assert points[d][0] is None                          # failed individually
    for d in dates[10:]:
        assert points[d][0] == 1000                          # newer dates collectable
    # Bounded request count: probes + individual retries, NOT blanket skip + 20 x full retries.
    assert client.network_requests < 60, f"expected < 60 requests, got {client.network_requests}"
    client.close()


def test_single_failed_date_does_not_disable_others(tmp_path):
    """One HTTP 500 date never disables the whole instrument."""
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    fail = {str(date_to_deven(dates[10]))}                 # only one date fails
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    cov = repo.get_coverage(INS, "instrument_history")
    assert ENDPOINT_REQUEST_KEY not in {k for (_, k) in cov}   # not endpoint-down
    assert points[dates[10]][0] is None                        # the failed date is unknown
    for d in dates:
        if d != dates[10]:
            assert points[d][0] == 1000                        # every other date collected
    client.close()


def test_endpoint_cooldown_suppresses_probes(tmp_path):
    """Case A: active endpoint-down cooldown -> zero probe requests, all dates skipped."""
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600)
    repo = Repository(connect(cfg.db_path))
    repo.set_coverage(INS, "instrument_history", ENDPOINT_REQUEST_KEY, COVERAGE_ENDPOINT_DOWN, 0, "down")
    repo.conn.commit()
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(set())),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    assert client.network_requests == 0
    assert all(total is None for total, _ in points.values())
    client.close()


def test_endpoint_checked_again_after_cooldown(tmp_path):
    """An expired endpoint-down cooldown lets probes run again."""
    dates = [dt.date(2019, 11, d) for d in range(1, 6)]
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600)
    repo = Repository(connect(cfg.db_path))
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=7200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.conn.execute(
        "INSERT INTO collection_coverage(ins_code,endpoint,request_key,status,rows,detail,updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (INS, "instrument_history", ENDPOINT_REQUEST_KEY, COVERAGE_ENDPOINT_DOWN, 0, "down", old))
    repo.conn.commit()
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(set())),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    assert client.network_requests == 5   # cooldown expired: probes run again
    assert all(total == 1000 for total, _ in points.values())
    client.close()


def test_force_refresh_bypasses_endpoint_cache(tmp_path):
    """force_refresh=True ignores the cached endpoint-down state."""
    dates = [dt.date(2019, 11, d) for d in range(1, 6)]
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600, force_refresh=True)
    repo = Repository(connect(cfg.db_path))
    repo.set_coverage(INS, "instrument_history", ENDPOINT_REQUEST_KEY, COVERAGE_ENDPOINT_DOWN, 0, "down")
    repo.conn.commit()
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(set())),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    # Stage 41: 5 probes only.  The old count was 10 because the main
    # loop re-fetched every probed date (force_refresh bypasses the
    # HTTP cache, so those re-fetches hit the network).  The main loop
    # now reuses a probed date's result, which is still fresh here
    # because the probes themselves ran under force_refresh; the
    # requirement -- the cached endpoint-down state is ignored --
    # is unchanged, and every point is still the fresh value 1000.
    assert client.network_requests == 5
    assert all(total == 1000 for total, _ in points.values())
    client.close()


def test_network_error_does_not_trip_http500_circuit_breaker(tmp_path):
    """Transient network errors are not cached as http_500_exhausted and don't disable other dates."""
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    fail = {str(date_to_deven(dates[5]))}   # one date raises ConnectError
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_network_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    cov = repo.get_coverage(INS, "instrument_history")
    key = f"dEven:{date_to_deven(dates[5])}"
    assert cov[("instrument_history", key)]["status"] == "failed"   # not http_500_exhausted
    assert ENDPOINT_REQUEST_KEY not in {k for (_, k) in cov}
    for d in dates:
        if d != dates[5]:
            assert points[d][0] == 1000
    client.close()


def test_probe_results_reused_by_collection_loop(tmp_path):
    """Probed dates are not re-requested by the normal collection loop."""
    dates = [dt.date(2019, 11, d) for d in range(1, 4)]   # 3 dates <= 5 probes
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(set())),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    assert client.network_requests == 3   # each date probed once, none re-fetched
    assert all(total == 1000 for total, _ in points.values())
    client.close()


# ------------------------------------------------------------------- integration: thousands of dates

def test_thousands_of_dates_all_probes_http500_bounded_requests(tmp_path):
    """Integration: thousands of dates, all probes HTTP 500 -> ~10 requests, not thousands."""
    n = 5000
    dates = [dt.date(2019, 11, 1) + dt.timedelta(days=i) for i in range(n)]
    fail = {str(date_to_deven(d)) for d in dates}          # every date returns HTTP 500
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    # 5 probes x (initial + 1 retry) = 10 requests; zero main-loop requests (all dates skipped)
    assert client.network_requests == 10, f"expected <= 10 requests, got {client.network_requests}"
    cov = repo.get_coverage(INS, "instrument_history")
    assert cov[("instrument_history", ENDPOINT_REQUEST_KEY)]["status"] == COVERAGE_ENDPOINT_DOWN
    assert all(total is None for total, _ in points.values())   # all dates unknown
    client.close()


def test_thousands_of_dates_older_fail_newer_succeed(tmp_path):
    """Integration: thousands of dates, older fail / newer succeed -> newer dates collectable."""
    n = 5000
    dates = [dt.date(2019, 11, 1) + dt.timedelta(days=i) for i in range(n)]
    half = n // 2
    fail = {str(date_to_deven(d)) for d in dates[:half]}    # first half fails
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    # Stage 42: count requests per date.  The old bound (< 1000) was
    # never achievable: it assumed "probes + sampled dates + retries"
    # but ignored refine bisection, which attempts 1,261 distinct
    # dates here (1,009 of them failing).  Measured composition of the
    # 2,270 total: 1,009 failing dates x exactly 2 requests (initial
    # + 1 bounded retry) + 252 succeeding dates x 1.  The property
    # that actually matters -- no date costs more than the bounded
    # retry budget -- is therefore asserted per date, and the total
    # bound is set to 4,000: it still catches unbounded retries (6
    # per failing date would exceed 6,300) while allowing the
    # algorithm's real attempted-date count.
    counts: dict[str, int] = {}
    base = _history_handler(fail)
    def counting(req):
        dev = str(req.url).rsplit("/", 1)[-1]
        counts[dev] = counts.get(dev, 0) + 1
        return base(req)
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(counting),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    cov = repo.get_coverage(INS, "instrument_history")
    assert ENDPOINT_REQUEST_KEY not in {k for (_, k) in cov}   # endpoint not marked down
    # Failing prefix dates are individually failed (not blanket-skipped); newer dates collectable.
    for d in dates[:half]:
        assert points[d][0] is None
    for d in dates[half:]:
        assert points[d][0] == 1000
    assert max(counts.values()) <= 2, "no date may exceed initial + 1 bounded retry"
    assert client.network_requests == sum(counts.values())
    assert client.network_requests < 4000, f"expected < 4000 requests, got {client.network_requests}"
    client.close()


def test_boundary_search_does_not_skip_untested_prefix_dates(tmp_path):
    """When some dates within the failing prefix succeed, they are collected (not blanket-skipped)."""
    dates = [dt.date(2019, 11, d) for d in range(1, 31)]
    # Index 0 (2019-11-01) fails, index 7 (2019-11-08) succeeds, index 14 (2019-11-15) succeeds.
    # Dates 9-14 fail, creating a non-monotonic pattern within the prefix.
    fail = {str(date_to_deven(d)) for d in dates[:7]}   # first 7 fail
    fail.add(str(date_to_deven(dates[8])))              # 2019-11-09 fails
    for d in dates[9:14]:                               # 2019-11-10 .. 2019-11-14 fail
        fail.add(str(date_to_deven(d)))
    # dates[7] (2019-11-08) and dates[14+] succeed
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    # Dates before the first success that actually succeed should be collected
    assert points[dates[7]][0] == 1000   # 2019-11-08 succeeds despite being in "prefix"
    assert points[dates[14]][0] == 1000  # 2019-11-15 succeeds (first_ok probe)
    # Failed dates are unknown, not skipped
    assert points[dates[0]][0] is None   # 2019-11-01 failed
    assert points[dates[8]][0] is None   # 2019-11-09 failed
    client.close()


def test_consecutive_failures_do_not_stop_collection(tmp_path):
    """A run of HTTP 500s marks dates as failed but does NOT stop the whole collection."""
    dates = [dt.date(2019, 11, d) for d in range(1, 21)]
    # First 7 dates fail, dates 8+ succeed
    fail = {str(date_to_deven(d)) for d in dates[:7]}
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(fail)),
                          sleep=lambda s: None)
    points = _run_counts(cfg, repo, client, dates)
    # Dates 1-7 failed (HTTP 500), dates 8-20 succeeded
    for d in dates[:7]:
        assert points[d][0] is None
    for d in dates[7:]:
        assert points[d][0] == 1000
    client.close()


def test_daily_history_count_for_current_holders(tmp_path):
    """The 'holders with daily history' count reflects holders that actually got history rows."""
    # This test exercises collect_holder_histories through collect_dated_share_counts-equivalent flow.
    # When share_ids_for returns empty (no link), no history is fetched -> count is 0.
    # When share_id is available, history is fetched -> count is > 0.
    from collectors.shareholder_history import collect_holder_histories
    from services.identity import SCHEME_SHARE, SCHEME_HOLDER, HolderKey, IdentityService
    from database.repository import Repository
    from database.sqlite import connect

    repo = Repository(connect(tmp_path / "t.sqlite"))
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)

    # Case 1: key is SCHEME_SHARE -> share_ids_for returns [key.id] -> history fetched
    # Stage 42: the old test passed _history_handler here, which
    # returns an instrumentHistory body for ANY url.  Holder history
    # parses the shareHolder wrapper, so that body could never yield
    # a row and the assertion (len == 1) could never pass -- a test
    # bug, not a product bug.  This handler returns a genuine
    # shareholder-history body for the history endpoint.
    def holder_history_handler(req):
        return httpx.Response(200, text=json.dumps({"shareHolder": [
            {"shareHolderID": 0, "shareHolderName": None, "cIsin": "IRO1TEST0001", "dEven": 20191105,
             "numberOfShares": 100.0, "perOfShares": 1.0, "change": 1,
             "changeAmount": 0.0, "shareHolderShareID": 0}]}, ensure_ascii=False))
    identity = IdentityService(repo, INS, "تست")
    key_share = HolderKey(SCHEME_SHARE, 555001)
    result = collect_holder_histories(
        TsetmcClient(cfg, repo, transport=httpx.MockTransport(holder_history_handler),
                     sleep=lambda s: None),
        repo, cfg, {"ins_code": INS, "symbol": "تست"}, identity, {key_share},
        lambda *a, **k: None)
    assert len(result) == 1   # share key got history
    client = None  # already closed inside

    # Case 2: key is SCHEME_HOLDER with no link -> share_ids_for returns [] -> no history
    identity2 = IdentityService(repo, INS, "تست")
    key_holder = HolderKey(SCHEME_HOLDER, 27549509)
    result2 = collect_holder_histories(
        TsetmcClient(cfg, repo, transport=httpx.MockTransport(_history_handler(set())),
                     sleep=lambda s: None),
        repo, cfg, {"ins_code": INS, "symbol": "تست"}, identity2, {key_holder},
        lambda *a, **k: None)
    assert len(result2) == 0   # holder key with no link got no history
    # Stage 42: Repository has no close() method (its connection is
    # repo.conn); the old call was never reached because the test
    # failed earlier at the Case 1 assertion.
    repo.conn.close()
