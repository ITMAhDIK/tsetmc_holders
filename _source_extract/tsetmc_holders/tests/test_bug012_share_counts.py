"""BUG-012A: safe share-count persistence.

Old behaviour: ``Repository.upsert_share_counts`` deleted the instrument's
whole series before inserting, and ``collect_dated_share_counts`` collapsed
every failure mode into an unavailable ``None`` row, so a failed, skipped,
or not-fetched date overwrote a previously observed total with ``None``.

New behaviour: the repository method is a true upsert (INSERT OR REPLACE
per (ins_code, date), no DELETE, empty input is a no-op), and the collector
only writes dates that are eligible -- observed totals, bracketed fills for
dates with no stored observed total, and confirmed-empty rows for dates
with no stored non-None total.  Failed, skipped, cached-500, unparseable,
and not-requested dates are not written, and a bracketed or confirmed-empty
value that contradicts a stored observed total is preserved and reported
instead of overwriting it.

All tests use tmp databases and mocked transport; no live requests.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from collectors.total_shares import (BASIS_BRACKETED, BASIS_OBSERVED, BASIS_UNAVAILABLE,
                                     COVERAGE_ENDPOINT_DOWN, COVERAGE_HTTP_500_EXHAUSTED,
                                     ENDPOINT_REQUEST_KEY, collect_dated_share_counts)
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from tests.conftest import INS, make_cfg
from utils.dates import date_to_deven

COMPANY = {"ins_code": INS, "symbol": "تست"}
D1, D2, D3 = dt.date(2019, 11, 5), dt.date(2019, 11, 6), dt.date(2019, 11, 7)


def _row(date, total, basis=BASIS_OBSERVED, available=True):
    return dict(date=date.isoformat(), total_shares=total, previous_total_shares=None,
                total_shares_change=None, basis=basis, data_available=available,
                source="TSETMC Instrument/GetInstrumentHistory", note=None,
                source_url="https://example.com", retrieved_at="2026-01-01T00:00:00Z")


def _seed(repo, mapping):
    repo.upsert_share_counts(INS, [_row(dt.date.fromisoformat(d), t) for d, t in mapping.items()])
    repo.conn.commit()


def _counts(repo):
    return {r["date"]: r for r in repo.get_share_counts(INS)}


def _client(cfg, repo, handler):
    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)


def _history_handler(by_deven):
    """by_deven: deven string -> httpx.Response or total int."""
    def h(req):
        deven = str(req.url).rsplit("/", 1)[-1]
        # Keys in by_deven are ints from date_to_deven; the URL carries a string.
        v = by_deven.get(deven, by_deven.get(int(deven)))
        if isinstance(v, httpx.Response):
            return v
        total = v if v is not None else 1000
        return httpx.Response(200, text=json.dumps(
            {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": total}}))
    return h


def _run(cfg, repo, handler, dates, issues):
    client = _client(cfg, repo, handler)
    try:
        return collect_dated_share_counts(client, repo, cfg, COMPANY, dates,
                                          lambda *a, **k: issues.append((a, k)))
    finally:
        client.close()


# ------------------------------------------------------- repository level
def test_upsert_empty_preserves_existing_rows(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed(repo, {"2019-11-05": 1000, "2019-11-06": 2000})
    repo.upsert_share_counts(INS, [])
    assert _counts(repo)["2019-11-05"]["total_shares"] == 1000
    assert _counts(repo)["2019-11-06"]["total_shares"] == 2000


def test_upsert_updates_supplied_date_and_preserves_omitted_dates(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed(repo, {"2019-11-05": 1000, "2019-11-06": 2000})
    repo.upsert_share_counts(INS, [_row(D1, 1500)])
    counts = _counts(repo)
    assert counts["2019-11-05"]["total_shares"] == 1500
    assert counts["2019-11-06"]["total_shares"] == 2000


def test_insert_failure_rolls_back_without_partial_writes(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed(repo, {"2019-11-05": 1000})
    good = _row(D2, 2000)
    bad = _row(D3, 3000)
    del bad["basis"]  # basis is NOT NULL: the second INSERT must fail
    with pytest.raises(Exception):
        repo.upsert_share_counts(INS, [good, bad])
    counts = _counts(repo)
    assert counts["2019-11-05"]["total_shares"] == 1000
    assert "2019-11-06" not in counts
    assert "2019-11-07" not in counts


# ------------------------------------------------------- collector level
def test_endpoint_down_cooldown_preserves_known_totals(tmp_path):
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, {"2019-11-05": 1000, "2019-11-06": 2000})
    repo.set_coverage(INS, "instrument_history", ENDPOINT_REQUEST_KEY,
                      COVERAGE_ENDPOINT_DOWN, 0, "all probes 500")
    repo.conn.commit()
    calls = []

    def h(req):
        calls.append(str(req.url))
        return httpx.Response(200, text=json.dumps(
            {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 9999}}))

    issues = []
    _run(cfg, repo, h, [D1, D2], issues)
    assert calls == []  # endpoint-down skip must not fetch at all
    counts = _counts(repo)
    assert counts["2019-11-05"]["total_shares"] == 1000
    assert counts["2019-11-06"]["total_shares"] == 2000


def test_cached_http500_preserves_known_total(tmp_path):
    cfg = make_cfg(tmp_path, http_500_cooldown_s=3600, http_500_max_retries=1, max_retries=1,
                   backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, {"2019-11-05": 1000})
    repo.set_coverage(INS, "instrument_history", f"dEven:{date_to_deven(D1)}",
                      COVERAGE_HTTP_500_EXHAUSTED, 0, "HTTP 500")
    repo.conn.commit()
    calls = []

    def h(req):
        calls.append(str(req.url).rsplit("/", 1)[-1])
        return httpx.Response(200, text=json.dumps(
            {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 2000}}))

    issues = []
    _run(cfg, repo, h, [D1, D2], issues)
    assert str(date_to_deven(D1)) not in calls  # cached-failed date must not be re-fetched
    counts = _counts(repo)
    assert counts["2019-11-05"]["total_shares"] == 1000  # not overwritten with None
    assert counts["2019-11-06"]["total_shares"] == 2000


def test_failed_and_unparseable_dates_do_not_overwrite_stored_totals(tmp_path):
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, {"2019-11-05": 1000, "2019-11-06": 2000})
    handler = _history_handler({
        date_to_deven(D1): httpx.Response(500, text="boom"),
        date_to_deven(D2): httpx.Response(200, text=json.dumps({"instrumentHistory": "bad"})),
    })
    issues = []
    _run(cfg, repo, handler, [D1, D2], issues)
    counts = _counts(repo)
    assert counts["2019-11-05"]["total_shares"] == 1000
    assert counts["2019-11-06"]["total_shares"] == 2000


def test_failed_date_with_no_stored_total_is_recorded_as_unavailable(tmp_path):
    """Refinement found by an existing pipeline test: a failed date with no
    stored non-None total may still be written as an unavailable row (it
    erases nothing and records the failure note); only a stored non-None
    total is protected from being overwritten with None."""
    cfg = make_cfg(tmp_path, http_500_max_retries=1, max_retries=1, backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    handler = _history_handler({date_to_deven(D1): httpx.Response(500, text="boom")})
    issues = []
    _run(cfg, repo, handler, [D1], issues)
    row = _counts(repo)["2019-11-05"]
    assert row["total_shares"] is None and row["data_available"] == 0
    assert "issued shares not retrievable" in (row["note"] or "")


def test_narrowed_date_list_leaves_outside_dates_unchanged(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, {"2019-11-05": 1000, "2019-11-06": 2000, "2019-11-07": 3000})
    handler = _history_handler({date_to_deven(D1): 1500, date_to_deven(D2): 2500})
    issues = []
    _run(cfg, repo, handler, [D1, D2], issues)
    counts = _counts(repo)
    assert counts["2019-11-05"]["total_shares"] == 1500
    assert counts["2019-11-06"]["total_shares"] == 2500
    assert counts["2019-11-07"]["total_shares"] == 3000


def _adaptive_dates():
    return [dt.date(2019, 11, 1) + dt.timedelta(days=i) for i in range(21)]


def test_bracketed_value_fills_date_with_no_stored_total(tmp_path):
    cfg = make_cfg(tmp_path, total_shares_mode="adaptive", total_shares_step=2)
    repo = Repository(connect(cfg.db_path))
    handler = _history_handler({})
    issues = []
    _run(cfg, repo, handler, _adaptive_dates(), issues)
    counts = _counts(repo)
    # Index 1 (2019-11-02) is neither sampled (step 2) nor a probe index
    # (probes are 0, 5, 10, 15, 20), so it must be bracketed, not observed.
    row = counts["2019-11-02"]
    assert row["total_shares"] == 1000 and row["basis"] == BASIS_BRACKETED


def test_bracketed_value_differing_from_stored_total_is_preserved_and_reported(tmp_path):
    cfg = make_cfg(tmp_path, total_shares_mode="adaptive", total_shares_step=2)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, {"2019-11-02": 2000})
    handler = _history_handler({})
    issues = []
    _run(cfg, repo, handler, _adaptive_dates(), issues)
    counts = _counts(repo)
    assert counts["2019-11-02"]["total_shares"] == 2000
    assert counts["2019-11-02"]["basis"] == BASIS_OBSERVED  # stored row untouched
    assert any(a[1] == "share_count_bracketed_conflict" for a, _ in issues)


def test_confirmed_empty_is_distinguished_from_failed_request(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    # Empty: valid response, zTitad 0 -> status "empty", not a failure.
    handler = _history_handler({date_to_deven(D1): httpx.Response(200, text=json.dumps(
        {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 0}}))})
    issues = []
    points = _run(cfg, repo, handler, [D1], issues)
    assert points[D1] == (None, BASIS_UNAVAILABLE)
    row = _counts(repo)["2019-11-05"]
    assert row["total_shares"] is None and row["data_available"] == 0
    # No failure issue for this date: the empty status is not a transport failure.
    assert not any(a[1] in ("instrument_history_failed", "instrument_history_http_500")
                   for a, _ in issues)


def test_confirmed_empty_does_not_erase_stored_total(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, {"2019-11-05": 1000})
    handler = _history_handler({date_to_deven(D1): httpx.Response(200, text=json.dumps(
        {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 0}}))})
    issues = []
    _run(cfg, repo, handler, [D1], issues)
    assert _counts(repo)["2019-11-05"]["total_shares"] == 1000
    assert any(a[1] == "share_count_confirmed_empty_conflicts_stored" for a, _ in issues)


def test_confirmed_missing_can_be_represented_without_prior_total(tmp_path):
    # Same scenario as the distinguished-empty test, stated as the positive
    # representation case: a date with no prior non-None total gets a row
    # with total None and data_available False, which is the existing
    # documented representation for a confirmed missing value.
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    handler = _history_handler({date_to_deven(D1): httpx.Response(200, text=json.dumps(
        {"instrumentHistory": {"insCode": "0", "cIsin": "X", "zTitad": 0}}))})
    issues = []
    _run(cfg, repo, handler, [D1], issues)
    row = _counts(repo)["2019-11-05"]
    assert row["total_shares"] is None and row["data_available"] == 0 and row["basis"] == BASIS_UNAVAILABLE
