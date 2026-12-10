from decimal import Decimal
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.instrument_analytics import (
    build_group_rotation, build_instrument_returns, build_relative_strength,
)


def test_price_returns_exclude_no_trade_rows_and_keep_total_return_unverified():
    prices = [
        {"ins_code":"A","date":"2024-01-01","is_trading_day":True,"p_closing":"100"},
        {"ins_code":"A","date":"2024-01-02","is_trading_day":False,"p_closing":"500"},
        {"ins_code":"A","date":"2024-01-03","is_trading_day":True,"p_closing":"110"},
    ]
    rows = build_instrument_returns(prices)
    assert len(rows) == 2
    assert rows[0]["price_return"] is None
    assert rows[1]["price_return"] == Decimal("0.1")
    assert rows[1]["total_return"] is None


def test_price_return_gap_does_not_forward_fill_or_bridge():
    rows = build_instrument_returns([
        {"ins_code":"A","date":"1","is_trading_day":True,"p_closing":"100"},
        {"ins_code":"A","date":"2","is_trading_day":True,"p_closing":None},
        {"ins_code":"A","date":"3","is_trading_day":True,"p_closing":"120"},
        {"ins_code":"A","date":"4","is_trading_day":True,"p_closing":"132"},
    ])
    assert rows[1]["quality_status"] == "unavailable"
    assert rows[2]["price_return"] is None
    assert rows[3]["price_return"] == Decimal("0.1")


def test_relative_strength_compounds_aligned_stock_and_benchmark_returns():
    stock = [
        {"ins_code":"A","date":"1","price_return":Decimal("0.10")},
        {"ins_code":"A","date":"2","price_return":Decimal("0.10")},
    ]
    benchmark = [{"date":"1","daily_return":Decimal("0.05")},
                 {"date":"2","daily_return":Decimal("0.05")}]
    rows = build_relative_strength(stock, benchmark, horizons=(2,))
    expected = (Decimal("1.1")**2 / Decimal("1.05")**2) - 1
    assert rows[0]["quality_status"] == "complete"
    assert rows[0]["relative_strength"] == expected
    assert rows[0]["relative_strength_rank"] == 1


def test_relative_strength_is_unavailable_without_complete_benchmark():
    stock = [{"ins_code":"A","date":"1","price_return":Decimal("0.1")}]
    rows = build_relative_strength(stock, [], horizons=(1,))
    assert rows[0]["relative_strength"] is None
    assert rows[0]["quality_notes"] == "missing_benchmark_sessions"


def test_group_rotation_uses_date_specific_membership_and_marks_partial_denominator():
    rs = [
        {"ins_code":"A","date":"1","horizon_sessions":1,"benchmark_id":"M","relative_strength":Decimal("0.1")},
        {"ins_code":"B","date":"1","horizon_sessions":1,"benchmark_id":"M","relative_strength":Decimal("0.2")},
    ]
    members = {
        ("A","1"):{"sector_code":"10","sector_name":"Auto"},
        ("B","1"):{"sector_code":"10","sector_name":"Auto"},
    }
    rows=build_group_rotation(rs,members)
    assert len(rows)==1
    assert rows[0]["relative_strength"]==Decimal("0.15")
    assert rows[0]["constituents_expected"] is None
    assert rows[0]["quality_status"]=="partial"


def test_classification_history_is_insert_only_and_never_invents_effective_dates(tmp_path):
    from database.sqlite import connect
    from database.repository import Repository
    repo=Repository(connect(tmp_path/"history.sqlite"))
    ins="12345678901234567"
    row={"observed_at":"2026-12-10T10:00:00Z","sector_code":"27","sector_name":"Metals",
         "membership_basis":"first_observed","quality_status":"current_identity_observation",
         "source_endpoint":"Instrument/GetInstrumentIdentity","source_url":"fixture://identity"}
    repo.append_classification_observation(ins,row)
    repo.append_classification_observation(ins,row)
    stored=repo.get_classification_history(ins)
    assert len(stored)==1
    assert stored[0]["effective_from"] is None
    assert stored[0]["membership_basis"]=="first_observed"
    repo.conn.close()


def test_schema_v5_upgrade_keeps_existing_v3_data(tmp_path):
    from database.sqlite import connect
    path=tmp_path/"v3.sqlite"
    conn=connect(path)
    conn.execute("INSERT INTO companies(ins_code,symbol) VALUES (?,?)",("12345678901234567","TEST"))
    conn.execute("PRAGMA user_version=3")
    conn.commit()
    conn.close()
    upgraded=connect(path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0]==5
        assert upgraded.execute("SELECT symbol FROM companies WHERE ins_code=?",
                                ("12345678901234567",)).fetchone()[0]=="TEST"
        tables={r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"instrument_classification_history","instrument_return_daily",
                "instrument_relative_strength_daily","group_rotation_daily",
                "instrument_adjusted_prices","instrument_investor_flow_daily",
                "market_indices","market_index_daily","brsapi_index_snapshots",
                "brsapi_request_usage"} <= tables
    finally:
        upgraded.close()


def test_adjusted_candles_produce_total_return_without_adding_codal_dps():
    prices = [
        {"ins_code":"A","date":"2024-01-01","is_trading_day":True,"p_closing":"100"},
        {"ins_code":"A","date":"2024-01-02","is_trading_day":True,"p_closing":"90"},
        {"ins_code":"A","date":"2024-01-03","is_trading_day":True,"p_closing":"95"},
    ]
    adjusted = [{"date":"2024-01-01","close":"100"},
                {"date":"2024-01-02","close":"100"},
                {"date":"2024-01-03","close":"105"}]
    rows = build_instrument_returns(prices, adjusted)
    assert rows[1]["price_return"] == Decimal("-0.1")
    assert rows[1]["total_return"] == Decimal("0")
    assert rows[2]["total_return"] == Decimal("0.05")
    assert rows[2]["total_return_source"] == "brsapi_candlestick_type_3_adjusted"
    assert rows[2]["cash_dividend_per_share"] is None


def test_adjusted_return_chain_breaks_on_missing_candlestick_date():
    prices = [
        {"ins_code":"A","date":"1","is_trading_day":True,"p_closing":"100"},
        {"ins_code":"A","date":"2","is_trading_day":True,"p_closing":"110"},
        {"ins_code":"A","date":"3","is_trading_day":True,"p_closing":"120"}]
    adjusted = [{"date":"1","close":"100"},{"date":"3","close":"120"}]
    rows = build_instrument_returns(prices, adjusted)
    assert rows[1]["total_return"] is None
    assert rows[2]["total_return"] is None
