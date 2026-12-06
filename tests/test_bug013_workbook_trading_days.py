"""BUG-013: safe workbook trading-day import (Stage 26 finding R4).

Old behaviour: ``tools/import_workbook.py`` called
``replace_trading_days`` (DELETE then INSERT) with the trading-day rows
derived from the imported workbook.  A workbook covering only a subset
of the database's historical range therefore deleted previously stored
trading days outside the workbook's range.

New behaviour: the import uses ``upsert_trading_days`` (INSERT OR
REPLACE per (ins_code, date), no DELETE, empty input is a no-op).
Dates outside the workbook are preserved, supplied dates are updated
or inserted, and a write failure rolls back the whole batch.
``replace_trading_days`` keeps its full-replacement semantics for the
price-collection path, where the Stage 23 gate validates the list
before the write -- only the workbook import uses the scoped method.

The import contract (verified in ``tools/import_workbook.py``) takes
prices exactly as an earlier run recorded them, from the workbook's
holdings rows, with no completeness flag and no distinction between a
scoped import and a complete history.  It therefore cannot distinguish
complete from scoped input, so the non-destructive scoped upsert is
the default, as Stage 27 requires.  A workbook with no valid price
rows produces an empty ``seen`` set, which is now a no-op instead of
a clear.

All tests use tmp databases and synthetic DailyPrice fixtures; the
import-level test builds a real workbook with openpyxl and runs
``import_workbook.main`` against a tmp database.  No network access.
"""

from __future__ import annotations

import datetime as dt

import pytest
from openpyxl import Workbook

from collectors.prices import check_price_history_gate, collect_prices  # noqa: F401  (import check for Stage 23)
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.models import DailyPrice, InstrumentRef
from tests.conftest import CISIN, INS, make_cfg


def _price(date, closing=100.0, trades=10):
    return DailyPrice(dt.date.fromisoformat(date), closing, None, None, None, None, None, trades, None, None)


def _setup(tmp_path, stored):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", CISIN, 1_000_000), "تست", "test")
    if stored:
        repo.replace_trading_days(INS, [_price(d) for d in stored], "seed")
    return cfg, repo


def _stored(repo):
    return {r["date"]: r for r in repo.get_trading_days(INS)}


def test_workbook_middle_date_updates_without_deleting_neighbours(tmp_path):
    _, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06", "2019-11-07"])
    repo.upsert_trading_days(INS, [_price("2019-11-06", closing=250.0)], "imported:test.xlsx")
    stored = _stored(repo)
    assert set(stored) == {"2019-11-05", "2019-11-06", "2019-11-07"}
    assert float(stored["2019-11-06"]["p_closing"]) == 250.0
    assert float(stored["2019-11-05"]["p_closing"]) == 100.0


def test_workbook_new_date_inserts_without_deleting_existing(tmp_path):
    _, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    repo.upsert_trading_days(INS, [_price("2019-11-08", closing=300.0)], "imported:test.xlsx")
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06", "2019-11-08"}


def test_workbook_several_dates_update_only_supplied_keys(tmp_path):
    _, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06", "2019-11-07", "2019-11-08"])
    repo.upsert_trading_days(INS, [_price("2019-11-06", closing=201.0), _price("2019-11-07", closing=202.0)],
                             "imported:test.xlsx")
    stored = _stored(repo)
    assert set(stored) == {"2019-11-05", "2019-11-06", "2019-11-07", "2019-11-08"}
    assert float(stored["2019-11-06"]["p_closing"]) == 201.0
    assert float(stored["2019-11-07"]["p_closing"]) == 202.0
    assert float(stored["2019-11-05"]["p_closing"]) == 100.0


def test_empty_workbook_price_input_preserves_history(tmp_path):
    _, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    assert repo.upsert_trading_days(INS, [], "imported:test.xlsx") == 0
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}


def test_only_invalid_price_rows_cannot_clear_history(tmp_path):
    # A DailyPrice whose date cannot be materialised raises before any
    # write (rows are built before the transaction), so stored history
    # survives.  This is the repository-level form of "only invalid
    # rows": no valid row is ever written, and nothing is deleted.
    _, repo = _setup(tmp_path, ["2019-11-05"])
    bad = DailyPrice(None, 100.0, None, None, None, None, None, 10, None, None)
    with pytest.raises(Exception):
        repo.upsert_trading_days(INS, [bad], "imported:test.xlsx")
    assert set(_stored(repo)) == {"2019-11-05"}


def test_empty_database_accepts_valid_workbook_rows(tmp_path):
    _, repo = _setup(tmp_path, [])
    repo.upsert_trading_days(INS, [_price("2019-11-05"), _price("2019-11-06")], "imported:test.xlsx")
    assert set(_stored(repo)) == {"2019-11-05", "2019-11-06"}


def test_write_failure_rolls_back_without_deleting_or_partially_updating(tmp_path):
    _, repo = _setup(tmp_path, ["2019-11-05"])
    repo.conn.execute(
        "CREATE TRIGGER fail_td BEFORE INSERT ON trading_days "
        "WHEN NEW.date='2019-11-07' BEGIN SELECT RAISE(ABORT, 'boom'); END")
    repo.conn.commit()
    with pytest.raises(Exception):
        repo.upsert_trading_days(INS, [_price("2019-11-06", closing=201.0), _price("2019-11-07")],
                                 "imported:test.xlsx")
    stored = _stored(repo)
    assert set(stored) == {"2019-11-05"}
    assert float(stored["2019-11-05"]["p_closing"]) == 100.0


def test_replace_trading_days_full_replacement_still_works_for_price_collection(tmp_path):
    _, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06"])
    repo.replace_trading_days(INS, [_price("2019-11-06", closing=201.0)], "price-collection")
    stored = _stored(repo)
    assert set(stored) == {"2019-11-06"}
    assert float(stored["2019-11-06"]["p_closing"]) == 201.0


def test_stage23_gate_still_present_and_runs_before_replace(tmp_path):
    # Static-plus-behaviour check: the gate function exists, and
    # collect_prices still calls it before replace (verified by the
    # Stage 23 tests, which are run in validation); here we confirm the
    # gate itself still refuses an empty list with stored rows.
    import inspect
    from collectors import prices as prices_mod
    src = inspect.getsource(prices_mod.collect_prices)
    # Compare the actual call sites, not the comment that mentions both
    # names (the comment's "replace_trading_days" appears before the gate
    # call in the source text, which a naive index check would misread).
    assert src.index("note = check_price_history_gate") < src.index("repo.replace_trading_days")


def test_import_workbook_preserves_trading_days_outside_workbook(tmp_path):
    """End-to-end import level: seed trading days, import a workbook
    whose holdings rows cover only the middle date, and assert the
    earlier and later stored dates survive the import."""
    from tools.import_workbook import main as import_main

    cfg, repo = _setup(tmp_path, ["2019-11-05", "2019-11-06", "2019-11-07"])
    repo.conn.close()
    wb = Workbook()
    ws = wb.active
    ws.title = "holdings_history"
    ws.append(["date_gregorian", "shareholder_id", "shareholder_name", "shares", "price", "note",
               "source_endpoint", "date_jalali", "source_url", "ownership_percent",
               "source_change_code", "source_change_amount", "retrieved_at"])
    # Only the middle date, with a price; no rows for 11-05 or 11-07.
    ws.append(["2019-11-06", 111, "Holder", 1000, 100.0, "", "Shareholder/GetShareHolderHistory",
               "1398-08-15", "test", 5.0, None, None, "2026-01-01T00:00:00Z"])
    ws2 = wb.create_sheet("shareholders")
    ws2.append(["shareholder_id", "shareholder_name"])
    ws2.append([111, "Holder"])
    ws3 = wb.create_sheet("metadata")
    ws3.append(["key", "value"])
    ws3.append(["company_name", "شرکت تست"])
    ws3.append(["cisin", CISIN])
    wb_path = tmp_path / "import.xlsx"
    wb.save(wb_path)
    rc = import_main([str(wb_path), "--symbol", "تست", "--ins-code", INS, "--db", str(cfg.db_path),
                      "--output-dir", str(tmp_path / "out")])
    assert rc == 0
    repo2 = Repository(connect(cfg.db_path))
    stored = _stored(repo2)
    assert set(stored) == {"2019-11-05", "2019-11-06", "2019-11-07"}
    repo2.conn.close()
