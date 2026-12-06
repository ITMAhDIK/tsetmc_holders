import datetime as dt
from decimal import Decimal

import pytest

from providers.tsetmc import parser
from providers.tsetmc.models import ParseError
from utils.numbers import loads_decimal


def J(s):
    return loads_decimal(s)


# shape recorded for Shareholder/{insCode}/{dEven}: two dates in one response
ON_DATE = J('''{"shareShareholder":[
 {"shareHolderID":21790,"shareHolderName":"ETFكدرزروصندوقهاي سرمايه گذاري قابل معامله","cIsin":"IRT3FDKF0008","dEven":20220223,"numberOfShares":29413170.0,"perOfShares":29.410,"change":1,"changeAmount":0.0,"shareHolderShareID":0},
 {"shareHolderID":70066,"shareHolderName":"BFMصندوق","cIsin":"IRT3FDKF0008","dEven":20220223,"numberOfShares":26652946.0,"perOfShares":26.650,"change":2,"changeAmount":0.0,"shareHolderShareID":0},
 {"shareHolderID":70066,"shareHolderName":"BFMصندوق","cIsin":"IRT3FDKF0008","dEven":20220222,"numberOfShares":26646136.0,"perOfShares":26.640,"change":2,"changeAmount":0.0,"shareHolderShareID":0}]}''')

LAST = J('''{"shareHolder":[{"shareHolderID":0,"shareHolderName":"ETFx","cIsin":"IRT3AVAF0003","dEven":0,"numberOfShares":430910258.0,"perOfShares":86.180,"change":1,"changeAmount":0.0,"shareHolderShareID":18259690}]}''')

HIST = J('''{"shareHolder":[{"shareHolderID":0,"shareHolderName":null,"cIsin":"IRT3AVAF0003","dEven":20230626,"numberOfShares":430910258.0,"perOfShares":86.180,"change":1,"changeAmount":0.0,"shareHolderShareID":0}]}''')


def test_on_date_keeps_both_ids_separate_and_groups_by_row_date():
    p = parser.parse_holders_on_date(ON_DATE)
    assert not p.bad and len(p.items) == 3
    r = p.items[0]
    assert r.holder_id == 21790 and r.share_id == 0
    assert r.shares == Decimal("29413170") and r.percent == Decimal("29.41")
    assert {x.data_date for x in p.items} == {dt.date(2022, 2, 23), dt.date(2022, 2, 22)}


def test_last_row_has_share_id_but_no_holder_id():
    r = parser.parse_holders_last(LAST).items[0]
    assert r.holder_id == 0 and r.share_id == 18259690 and r.data_date is None


def test_history_rows_carry_no_identity():
    r = parser.parse_holder_history(HIST).items[0]
    assert r.holder_id == 0 and r.share_id == 0 and r.name is None
    assert r.data_date == dt.date(2023, 6, 26)


def test_history_row_without_date_is_rejected_not_dropped_silently():
    bad = J('{"shareHolder":[{"shareHolderID":0,"dEven":0,"numberOfShares":5.0,"perOfShares":1.0,"shareHolderShareID":0}]}')
    p = parser.parse_holder_history(bad)
    assert p.items == [] and len(p.bad) == 1


def test_structure_change_is_loud():
    with pytest.raises(ParseError):
        parser.parse_holders_on_date(J('{"somethingElse": []}'))
    with pytest.raises(ParseError):
        parser.parse_holders_on_date(J('{"shareHolder": []}'))   # wrong wrapper key for this endpoint


def test_bad_row_reported_missing_shares():
    p = parser.parse_holders_last(J('{"shareHolder":[{"shareHolderID":1,"dEven":0}]}'))
    assert p.items == [] and "numberOfShares" in p.bad[0][1]


def test_daily_prices():
    p = parser.parse_daily_prices(J('{"closingPriceDaily":[{"insCode":"1","dEven":20230524,"hEven":150000,"pClosing":24652.00,"pDrCotVal":24510.00,"priceFirst":24461.00,"priceMax":25000.00,"priceMin":24400.00,"priceYesterday":24417.00,"zTotTran":477.0,"qTotTran5J":3187168.0,"qTotCap":78570811689.00},{"dEven":0}]}'))
    assert len(p.items) == 1 and len(p.bad) == 1
    d = p.items[0]
    assert d.date == dt.date(2023, 5, 24) and d.p_closing == Decimal("24652.00") and d.is_trading_day
    zero = parser.parse_daily_prices(J('{"closingPriceDaily":[{"dEven":20230525,"pClosing":0.0,"zTotTran":0.0}]}')).items[0]
    assert not zero.is_trading_day


def test_price_adjust_and_share_change():
    pa = parser.parse_price_adjustments(J('{"priceAdjust":[{"insCode":35425587644337450,"dEven":20220723,"pClosing":5350.0,"pClosingNotAdjusted":6050.0,"corporateTypeCode":null,"instrument":null}]}'))
    assert pa.items[0].p_closing_not_adjusted == Decimal("6050.0")
    sc = parser.parse_share_changes(J('{"instrumentShareChange":[{"DEven":20191112,"NumberOfShareOld":1000000,"NumberOfShareNew":2500000}]}'))
    assert sc.items[0].old_shares == 1_000_000 and sc.items[0].new_shares == 2_500_000
    with pytest.raises(ParseError):
        parser.parse_share_changes(J('{"a":[1],"b":[2]}'))        # ambiguous: refuse to guess


def test_legacy_holder_text():
    d = parser.parse_legacy_holder("20230131,442010186;20230201,442010186;broken;#18259690,شرکت الف, ب,1000,2.5;")
    assert d.history == [(dt.date(2023, 1, 31), 442010186), (dt.date(2023, 2, 1), 442010186)]
    assert len(d.bad_rows) == 1
    assert d.other_holdings[0].ins_code == "18259690" and d.other_holdings[0].name == "شرکت الف, ب"
    assert d.other_holdings[0].shares == 1000 and d.other_holdings[0].percent == Decimal("2.5")


def test_holder_companies():
    c = parser.parse_holder_companies(J('{"shareHolderShare":[{"instrument":{"insCode":"26780282166315918","lVal18AFC":"ثبات","lVal30":"x"},"numberOfShares":5502300000.0,"perOfShares":68.770}]}'))
    assert c[0].ins_code == "26780282166315918" and c[0].symbol == "ثبات"
