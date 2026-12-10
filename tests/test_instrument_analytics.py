from decimal import Decimal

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
    assert rows[1]["quality_status"] == "complete"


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
    assert rows[0]["quality_status"] == "complete"
    assert rows[0]["relative_strength"] == (Decimal("1.1")**2 / Decimal("1.05")**2) - 1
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
