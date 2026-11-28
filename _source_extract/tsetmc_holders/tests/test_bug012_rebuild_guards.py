"""BUG-012D: safe holdings and company-daily rebuilds.

Old behaviour: ``replace_holdings`` and ``replace_company_daily`` both
DELETE the instrument's table and INSERT the new rows, unconditionally.
An empty rebuild therefore silently cleared populated history.

New behaviour: an empty rebuild is refused (ValueError, before any
DELETE) when stored rows exist, and allowed only when nothing is stored
yet (a first run).  This is not an unconditional "empty always fails"
rule, and it is not a blanket preservation rule -- a non-empty rebuild
still replaces, so a genuinely departed holder is removed.

Why zero rows is not evidence of zero holders (holdings): holdings
rows are derived from ALL stored observations, and a holder who
genuinely exits still produces a departure row (shares=None, via
``compute_removed_markers``), never zero rows.  Zero rows therefore
means the observation input vanished or was entirely invalid.
Holder-set containment is deliberately NOT checked: identity merges
legitimately change canonical keys, so a stored holder key disappearing
from a new build is not by itself proof of loss.

Why zero rows is not evidence of no daily data (company-daily):
daily rows are one per calendar date union holdings date, so an empty
rebuild with stored daily rows means the calendar and holdings inputs
vanished.  Unavailable share counts do NOT trigger the guard: the
builder already produces honest rows with total_company_shares=None
and data_completeness=holders_only_total_shares_unavailable for them,
so a None total is never read as a confirmed zero.

All tests use tmp databases; the build-level test drives
``build_from_observations`` directly on stored observations.
"""

from __future__ import annotations

import pytest

from collectors.pipeline import build_from_observations
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.models import InstrumentRef
from services.company_history import build_company_daily
from tests.conftest import CISIN, INS, make_cfg

COMPANY = {"ins_code": INS, "symbol": "تست"}


def _holding(date, sid, shares):
    return {"ins_code": INS, "symbol": "تست", "id_scheme": "holder_id", "shareholder_id": sid,
            "date": date, "jalali_date": "1398-08-14", "shares": shares, "change_type": "increase",
            "data_available": 1, "source": "TSETMC"}


def _daily(date, total=None):
    return {"symbol": "تست", "date": date, "total_company_shares": total,
            "data_completeness": "holders_only_total_shares_unavailable" if total is None else "partial_major_holders_only"}


def _setup(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", CISIN, 1_000_000), "تست", "test")
    return cfg, repo


# ------------------------------------------------------------ holdings
def test_valid_holdings_rebuild_updates_stored_rows(tmp_path):
    _, repo = _setup(tmp_path)
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1000)])
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1500), _holding("2019-11-06", 111, 1500)])
    rows = repo.get_holdings(INS)
    assert len(rows) == 2
    assert rows[0]["shares"] == 1500


def test_valid_holdings_rebuild_removes_genuinely_departed_holder(tmp_path):
    # Non-empty rebuild still replaces: the departed holder's rows are gone.
    _, repo = _setup(tmp_path)
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1000), _holding("2019-11-05", 222, 2000)])
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1000)])
    assert {r["shareholder_id"] for r in repo.get_holdings(INS)} == {111}


def test_empty_holdings_rebuild_with_prior_rows_is_refused(tmp_path):
    _, repo = _setup(tmp_path)
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1000)])
    with pytest.raises(ValueError, match="refusing to replace populated holdings"):
        repo.replace_holdings(INS, [])
    assert len(repo.get_holdings(INS)) == 1
    assert repo.get_holdings(INS)[0]["shares"] == 1000


def test_empty_holdings_rebuild_on_empty_database_is_allowed(tmp_path):
    _, repo = _setup(tmp_path)
    assert repo.replace_holdings(INS, []) == 0
    assert repo.get_holdings(INS) == []


def test_build_with_only_invalid_observations_does_not_clear_holdings(tmp_path):
    # Observations with shares=None are skipped by the build (they never
    # produced rows), so a build over only such observations produces
    # zero rows -- and must not clear previously stored holdings.
    cfg, repo = _setup(tmp_path)
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1000)])
    repo.conn.execute(
        "INSERT INTO source_observations(ins_code,endpoint,id_scheme,source_id,row_date,shares,source_url,raw_json,retrieved_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (INS, "shareholder_history", "holder_id", 111, "2019-11-05", None, "test", "{}", "2026-01-01T00:00:00Z"))
    repo.conn.commit()
    company = repo.get_company(INS)
    with pytest.raises(ValueError, match="refusing to replace populated holdings"):
        build_from_observations(cfg, repo, company, {}, [], [], [], True, {}, lambda *a, **k: None, [], "x")
    assert len(repo.get_holdings(INS)) == 1


# --------------------------------------------------------- company-daily
def test_valid_company_daily_rebuild_updates_existing_rows(tmp_path):
    _, repo = _setup(tmp_path)
    repo.replace_company_daily(INS, [_daily("2019-11-05", 1000)])
    repo.replace_company_daily(INS, [_daily("2019-11-05", 1500), _daily("2019-11-06", 1500)])
    rows = repo.get_company_daily(INS)
    assert len(rows) == 2
    assert rows[0]["total_company_shares"] == 1500


def test_empty_calendar_and_empty_holdings_cannot_clear_populated_daily(tmp_path):
    _, repo = _setup(tmp_path)
    repo.replace_company_daily(INS, [_daily("2019-11-05", 1000)])
    with pytest.raises(ValueError, match="refusing to replace populated company_daily"):
        repo.replace_company_daily(INS, [])
    assert len(repo.get_company_daily(INS)) == 1


def test_missing_inputs_do_not_produce_a_silent_daily_clear(tmp_path):
    # Same guard, stated as the missing-input case: an empty daily list
    # (no calendar, no holdings) with stored daily rows is refused, not
    # treated as a successful empty rebuild.
    _, repo = _setup(tmp_path)
    repo.replace_company_daily(INS, [_daily("2019-11-05")])
    with pytest.raises(ValueError):
        repo.replace_company_daily(INS, [])
    assert repo.get_company_daily(INS)[0]["date"] == "2019-11-05"


def test_legitimate_empty_daily_on_empty_database_is_allowed(tmp_path):
    _, repo = _setup(tmp_path)
    repo.replace_company_daily(INS, [])
    assert repo.get_company_daily(INS) == []


def test_unavailable_share_count_is_not_a_confirmed_zero_in_daily(tmp_path):
    # build_company_daily with a share-count row whose total is None
    # (unavailable, not confirmed missing) still produces a daily row
    # with total None -- it is not dropped, and it is not read as zero.
    import datetime as dt
    rows = [_holding("2019-11-05", 111, 1000)]
    rows[0]["ownership_percent"] = 5.0
    daily = build_company_daily(INS, "تست", [dt.date(2019, 11, 5)], rows,
                                [{"date": "2019-11-05", "total_shares": None, "data_available": 0,
                                  "previous_total_shares": None, "total_shares_change": None, "basis": "unavailable"}],
                                [])
    assert len(daily) == 1
    assert daily[0]["total_company_shares"] is None
    assert daily[0]["data_completeness"] == "holders_only_total_shares_unavailable"


# --------------------------------------------------------------- rollback
def test_replacement_write_failure_rolls_back_without_partial_changes(tmp_path):
    _, repo = _setup(tmp_path)
    repo.replace_holdings(INS, [_holding("2019-11-05", 111, 1000)])
    repo.conn.execute(
        "CREATE TRIGGER fail_holdings BEFORE INSERT ON shareholder_holdings "
        "WHEN NEW.date='2019-11-07' BEGIN SELECT RAISE(ABORT, 'boom'); END")
    repo.conn.commit()
    with pytest.raises(Exception):
        repo.replace_holdings(INS, [_holding("2019-11-06", 111, 1200), _holding("2019-11-07", 111, 1300)])
    rows = repo.get_holdings(INS)
    assert len(rows) == 1 and rows[0]["date"] == "2019-11-05"
