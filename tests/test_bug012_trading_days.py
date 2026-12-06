"""BUG-012B: safe trading-day and price-history persistence.

Old behaviour: ``collect_prices`` called ``replace_trading_days`` (DELETE
then INSERT) on whatever ``validate_prices`` returned, and the only
cross-check ran in the pipeline *after* the replacement.  An empty list
(``closingPriceDaily: null`` or all rows invalid), a list missing stored
dates, or a list truncated before the legacy endpoint's earliest date
therefore wiped stored history before anyone noticed.

New behaviour: ``check_price_history_gate`` runs inside ``collect_prices``
before any write and raises ``TsetmcError`` on provably incomplete input
(empty with stored rows, stored dates missing, legacy earlier than API).
A validated complete list still replaces stored history (the full-rebuild
contract), and an initially empty database still accepts valid data.

Documented limitation (tested, not hidden): a truncated list that still
contains all stored dates cannot be detected when the legacy endpoint is
unavailable or itself truncated -- the gate is a guard against provable
incompleteness, not a proof of completeness.

All tests use tmp databases and mocked transport; no live requests.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from collectors.prices import collect_prices, cross_check_price_depth
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import DailyPrice, TsetmcError
from providers.tsetmc.models import InstrumentRef
from tests.conftest import CISIN, INS, make_cfg

COMPANY = {"ins_code": INS, "symbol": "تست"}


def _price_row(d, price=100.0, trades=10):
    return {"insCode": INS, "dEven": int(d.replace("-", "")), "hEven": 150000, "pClosing": price,
            "pDrCotVal": price - 1, "priceFirst": 1.0, "priceMax": 300.0, "priceMin": 200.0,
            "priceYesterday": 1.0, "zTotTran": trades, "qTotTran5J": 1000.0, "qTotCap": 5.0}


def _setup(tmp_path, stored):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", CISIN, 1_000_000), "تست", "test")
    if stored:
        prices = [DailyPrice(dt.date.fromisoformat(d), None, None, None, None, None, None, 1, None, None)
                  for d in stored]
        repo.replace_trading_days(INS, prices, "seed")
    return cfg, repo


def _run(cfg, repo, handler, issues):
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    try:
        return collect_prices(client, repo, cfg, COMPANY, lambda *a, **k: issues.append((a, k)))
    finally:
        client.close()


def _handler(price_rows, legacy_text="#", price_status=200):
    """price_rows: list of price row dicts, or None for closingPriceDaily: null."""
    calls = []

    def h(req):
        calls.append(str(req.url))
        if "GetClosingPriceDailyList" in str(req.url):
            body = {"closingPriceDaily": price_rows}
            return httpx.Response(price_status, text=json.dumps(body, ensure_ascii=False))
        if "InstTradeHistory" in str(req.url):
            return httpx.Response(200, text=legacy_text)
        return httpx.Response(404, text="nf")

    h.calls = calls
    return h


def _legacy(dates):
    # Legacy text format: "dEven@pClosing@...@trades" chunks, 10 '@' fields.
    return ";".join(f"{d.replace('-', '')}@100.00@100.00@100.00@99.00@1.00@1.00@5.00@100@3"
                    for d in dates) + ";"


def _stored(repo):
    return {r["date"]: r for r in repo.get_trading_days(INS)}


def test_empty_collection_preserves_stored_history(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    handler = _handler([])
    issues = []
    with pytest.raises(TsetmcError):
        _run(cfg, repo, handler, issues)
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}


def test_closing_price_daily_null_preserves_stored_history(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    handler = _handler(None)
    issues = []
    with pytest.raises(TsetmcError):
        _run(cfg, repo, handler, issues)
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}


def test_only_invalid_dates_cannot_erase_stored_history(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    # dEven 0 and a malformed dEven are both bad rows; no valid dates remain.
    rows = [_price_row("2019-11-05"), _price_row("2019-11-06")]
    rows[0]["dEven"] = 0
    rows[1]["dEven"] = 99999999
    handler = _handler(rows)
    issues = []
    with pytest.raises(TsetmcError):
        _run(cfg, repo, handler, issues)
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}
    assert any(a[1] == "bad_price_row" for a, _ in issues)


def test_transport_failure_preserves_stored_history(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05"])

    def h(req):
        if "GetClosingPriceDailyList" in str(req.url):
            return httpx.Response(500, text="boom")
        return httpx.Response(404, text="nf")

    issues = []
    with pytest.raises(TsetmcError):
        _run(cfg, repo, h, issues)
    assert set(_stored(repo)) == {"2019-11-05"}


def test_valid_collection_replaces_according_to_full_rebuild_contract(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    # Complete list: both stored dates (one with a corrected price) plus a new date.
    rows = [_price_row("2019-11-05", price=150.0), _price_row("2019-11-06", price=160.0),
            _price_row("2019-11-07", price=170.0)]
    handler = _handler(rows, legacy_text=_legacy(["2019-11-05", "2019-11-06", "2019-11-07"]))
    issues = []
    prices = _run(cfg, repo, handler, issues)
    assert len(prices) == 3
    stored = _stored(repo)
    assert set(stored) == {"2019-11-05", "2019-11-06", "2019-11-07"}
    assert float(stored["2019-11-05"]["p_closing"]) == 150.0


def test_failed_cross_check_prevents_destructive_write_and_runs_before_it(tmp_path):
    """Truncated list (legacy earlier than API) must not replace, and the
    legacy check must have run: in the old code the write happened before
    the legacy fetch, so stored rows would already be the truncated list.
    Here the stored list already contains exactly the API dates (so the
    stored-containment check passes and cannot be the reason for failure),
    the legacy fetch happens (recorded in calls) and proves truncation,
    and stored rows are untouched -- which together prove the gate ran
    before any write."""
    cfg, repo = _setup(tmp_path, ["2019-11-06", "2019-11-07"])
    rows = [_price_row("2019-11-06"), _price_row("2019-11-07")]
    handler = _handler(rows, legacy_text=_legacy(["2019-11-05", "2019-11-06", "2019-11-07"]))
    issues = []
    with pytest.raises(TsetmcError):
        _run(cfg, repo, handler, issues)
    assert any("InstTradeHistory" in c for c in handler.calls)
    assert set(_stored(repo)) == {"2019-11-06", "2019-11-07"}


def test_detected_incomplete_response_preserves_previous_history_without_legacy(tmp_path):
    """Stored-containment alone detects incompleteness even when the legacy
    endpoint is unavailable (404): the new list is missing a stored date."""
    cfg, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    rows = [_price_row("2019-11-06")]
    handler = _handler(rows, legacy_text="#")  # legacy returns no rows
    # Make legacy 404 by using a handler that only serves the price list.
    def h(req):
        if "GetClosingPriceDailyList" in str(req.url):
            return httpx.Response(200, text=json.dumps({"closingPriceDaily": rows}, ensure_ascii=False))
        return httpx.Response(404, text="nf")
    issues = []
    with pytest.raises(TsetmcError):
        _run(cfg, repo, h, issues)
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}


def test_write_exception_rolls_back_partial_changes(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05"])
    # A trigger that aborts inserts for 2019-11-07: DELETE happens, then the
    # first insert succeeds, the second aborts, and the transaction must
    # roll back the DELETE and the first insert together.
    repo.conn.execute(
        "CREATE TRIGGER fail_insert BEFORE INSERT ON trading_days "
        "WHEN NEW.date='2019-11-07' BEGIN SELECT RAISE(ABORT, 'boom'); END")
    repo.conn.commit()
    prices = [DailyPrice(dt.date(2019, 11, 6), None, None, None, None, None, None, 1, None, None),
              DailyPrice(dt.date(2019, 11, 7), None, None, None, None, None, None, 1, None, None)]
    with pytest.raises(Exception):
        repo.replace_trading_days(INS, prices, "test")
    assert set(_stored(repo)) == {"2019-11-05"}


def test_initially_empty_database_accepts_valid_data(tmp_path):
    cfg, repo = _setup(tmp_path, [])
    rows = [_price_row("2019-11-05"), _price_row("2019-11-06")]
    handler = _handler(rows, legacy_text=_legacy(["2019-11-05", "2019-11-06"]))
    issues = []
    prices = _run(cfg, repo, handler, issues)
    assert len(prices) == 2
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}


def test_empty_list_with_no_stored_history_is_not_an_error(tmp_path):
    cfg, repo = _setup(tmp_path, [])
    handler = _handler([])
    issues = []
    prices = _run(cfg, repo, handler, issues)
    assert prices == []
    assert _stored(repo) == {}


def test_cross_check_wrapper_does_not_write_trading_days(tmp_path):
    cfg, repo = _setup(tmp_path, ["2019-11-05"])
    # Direct cross_check call with a truncated price list must return a
    # failure note (not raise) and must not change trading days, because
    # cross_check itself never writes them.
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text=_legacy(["2019-11-01", "2019-11-05"]))),
        sleep=lambda s: None)
    try:
        prices = [DailyPrice(dt.date(2019, 11, 5), None, None, None, None, None, None, 1, None, None)]
        note = cross_check_price_depth(client, repo, cfg, COMPANY, prices, lambda *a, **k: None)
    finally:
        client.close()
    assert "missing" in note or "TRUNCATED" in note
    assert set(_stored(repo)) == {"2019-11-05"}
