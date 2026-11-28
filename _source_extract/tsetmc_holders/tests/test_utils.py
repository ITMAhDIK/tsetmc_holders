import datetime as dt
from decimal import Decimal

import pytest

from utils.dates import (date_to_deven, deven_to_date, jalali_to_date, parse_user_date, to_jalali_str)
from utils.numbers import (db_num, format_compact, parse_compact_number, pct_change, to_decimal, to_int_exact)
from utils.text import classify_shareholder, normalize_fa
from services.valuation import market_value


def test_compact_numbers_roundtrip():
    assert parse_compact_number("241.481 B") == 241_481_000_000
    assert parse_compact_number("243 B") == 243_000_000_000
    assert parse_compact_number("242.081 B") == 242_081_000_000
    assert parse_compact_number("1,234") == 1234
    assert parse_compact_number("5 K") == 5000
    assert format_compact(241_481_000_000) == "241.481 B"
    assert format_compact(243_000_000_000) == "243 B"
    with pytest.raises(ValueError):
        parse_compact_number("abc")
    with pytest.raises(ValueError):
        parse_compact_number("1.0001 K")        # not integral -> refuse to guess


def test_raw_shares_are_integers_not_display_strings():
    v = parse_compact_number("241.481 B")
    assert isinstance(v, int) and v == 241481000000


def test_market_value_user_example():
    assert market_value(140000, Decimal(245)) == Decimal(34_300_000)
    assert market_value(140000, Decimal(250)) == Decimal(35_000_000)
    assert market_value(None, Decimal(250)) is None
    assert market_value(10, None) is None


def test_pct_change_and_zero_division():
    assert pct_change(140000, 140000) == 0
    assert pct_change(150000, 100000) == Decimal(50)
    assert pct_change(5, 0) is None
    assert pct_change(5, None) is None


def test_to_int_exact_refuses_to_round():
    assert to_int_exact(Decimal("12.0")) == 12
    assert to_int_exact(12.5) is None
    assert to_int_exact("1,000") == 1000
    assert to_int_exact(None) is None
    assert db_num(Decimal("5")) == 5 and isinstance(db_num(Decimal("5")), int)
    assert db_num(Decimal("5.5")) == 5.5


def test_jalali_conversions():
    assert to_jalali_str(dt.date(2019, 11, 5)) == "1398/08/14"
    assert to_jalali_str(dt.date(2022, 2, 22)) == "1400/12/03"
    assert jalali_to_date(1398, 8, 15) == dt.date(2019, 11, 6)
    assert parse_user_date("1398-08-14") == dt.date(2019, 11, 5)
    assert parse_user_date("1398/08/14") == dt.date(2019, 11, 5)
    assert parse_user_date("۱۳۹۸-۰۸-۱۴") == dt.date(2019, 11, 5)
    assert parse_user_date("2019-11-05") == dt.date(2019, 11, 5)
    with pytest.raises(ValueError):
        parse_user_date("garbage")


def test_deven():
    assert deven_to_date(0) is None and deven_to_date(None) is None
    assert deven_to_date(20220222) == dt.date(2022, 2, 22)
    assert date_to_deven(dt.date(2022, 2, 22)) == 20220222
    with pytest.raises(ValueError):
        deven_to_date(20221399)


def test_dates_sort_chronologically_not_lexically():
    ds = [dt.date(2020, 1, 10), dt.date(2019, 11, 5), dt.date(2020, 1, 2)]
    assert [d.isoformat() for d in sorted(ds)] == ["2019-11-05", "2020-01-02", "2020-01-10"]


def test_text_normalisation_and_classification():
    assert normalize_fa("بانك صادرات ايران") == normalize_fa("بانک صادرات ایران") == "بانک صادرات ایران"
    assert classify_shareholder("شخص حقيقي")[0] == "individual"
    assert classify_shareholder("بانك صادرات ايران")[0] == "legal"
    assert classify_shareholder(None)[0] == "unknown"
