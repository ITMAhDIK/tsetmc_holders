"""Regression tests for BUG-006: malformed instrument/fund dates crash the
whole symbol instead of degrading.

Root cause (Phase 1 audit): ``deven_to_date`` raises ``ValueError`` on a
malformed ``dEven``, and ``parse_fund_detail``'s ``_iso_date`` raises
``ValueError`` on a non-ISO date.  Neither is a ``TsetmcError``, so the
``except TsetmcError`` "warning and continue" handlers in
``collect_instrument_info`` and ``collect_fund`` do not catch them, and the
error escapes to the pipeline as a symbol failure.

Fix contract, deliberately stage-level, not per-row silent dropping:
``parse_instrument_info`` and ``parse_fund_detail`` must convert a malformed
date into ``ParseError`` (a ``TsetmcError``), so the existing collectors
warn (``instrument_info_failed`` / ``fund_detail_failed``) and return
``None``, the pipeline continues with the other stages, and no stored
rows are deleted or overwritten.  ``FundDetail`` has no ``Parsed.bad``
list, so dropping a single bad stat row silently would violate the
parser's own "row-level problems are never silently dropped" rule; a
malformed date therefore fails that one fetch, not the whole symbol.

All databases are in-memory or tmp_path, all data synthetic, no live
API: collector tests use ``httpx.MockTransport``.
"""
from __future__ import annotations

import json

import httpx
import pytest

from collectors.fund import collect_fund
from collectors.total_shares import collect_instrument_info
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef, ParseError
from tests.conftest import INS, make_cfg
from utils.numbers import loads_decimal

REG = 12345
URL = "https://cdn.tsetmc.com/api/Fund/GetFundInDetail/12345"
POSITIVE = 2_500_000


def _info_body(etf_deven):
    return {"instrumentInfo": {"insCode": INS, "lVal18AFC": "تست", "lVal30": "شرکت تست",
                               "cIsin": "IRO1TEST0001", "zTitad": 1000000.0,
                               "etfIssuedUnit": 4500000000.0, "etfUnitDeven": etf_deven,
                               "nav": 12345.0}}


def _fund_body(record_date="2024-05-20", initiation_date="2020-01-01", stats=None):
    return {"fund": {"regNo": REG, "recordDate": record_date,
                     "initiationDate": initiation_date, "units": 1000000,
                     "retInvNo": 0, "insInvNo": 0,
                     "stats": stats if stats is not None else [
                         {"recordDate": "2024-05-20", "navSub": 100.0, "navRed": 99.0,
                          "navStat": 100.0, "netAsset": 100000000.0}]}}


# ------------------------------------------------------- parser: instrument info
@pytest.mark.parametrize("bad", ["20261399", "not-a-date", 20220230, "2026-13-01"])
def test_parse_instrument_info_malformed_etf_date_raises_parse_error(bad):
    with pytest.raises(ParseError):
        parser.parse_instrument_info(loads_decimal(json.dumps(_info_body(bad), ensure_ascii=False)))


def test_parse_instrument_info_valid_and_absent_etf_dates_still_work():
    info = parser.parse_instrument_info(loads_decimal(json.dumps(_info_body(20261010), ensure_ascii=False)))
    assert info.etf_units_date.isoformat() == "2026-10-10"
    for absent in (0, None, ""):
        info = parser.parse_instrument_info(loads_decimal(json.dumps(_info_body(absent), ensure_ascii=False)))
        assert info.etf_units_date is None


# ------------------------------------------------------- parser: fund detail
@pytest.mark.parametrize("field,value", [
    ("recordDate", "not-iso"), ("recordDate", "2026-13-99"),
    ("initiationDate", "2025-02-30"), ("initiationDate", "garbage"),
])
def test_parse_fund_detail_malformed_header_date_raises_parse_error(field, value):
    body = _fund_body()
    body["fund"][field] = value
    with pytest.raises(ParseError):
        parser.parse_fund_detail(loads_decimal(json.dumps(body)))


def test_parse_fund_detail_malformed_stat_date_raises_parse_error():
    body = _fund_body(stats=[{"recordDate": "2024-13-01", "navSub": 100.0,
                              "navRed": 99.0, "navStat": 100.0, "netAsset": 100000000.0}])
    with pytest.raises(ParseError):
        parser.parse_fund_detail(loads_decimal(json.dumps(body)))


def test_parse_fund_detail_absent_dates_still_work():
    fd = parser.parse_fund_detail(loads_decimal(json.dumps(_fund_body(
        record_date=None, initiation_date=None,
        stats=[{"recordDate": None, "navSub": 100.0}]))))
    assert fd.record_date is None and fd.initiation_date is None
    assert fd.stats == []  # dateless stats are dropped, as before (BUG-001 guard)


# ------------------------------------------------------- collector: instrument info
def _seed_repo_with_total():
    repo = Repository(connect(":memory:"))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001"), "تست", "test://id")
    repo.update_company(INS, total_shares_current=POSITIVE, total_shares_source="seed")
    return repo


def _info_client(cfg, repo, body):
    def handler(request):
        if "GetInstrumentInfo" in request.url.path:
            return httpx.Response(200, text=json.dumps(body, ensure_ascii=False))
        return httpx.Response(404, text="nf")
    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_collect_instrument_info_malformed_etf_date_warns_and_preserves_total(tmp_path):
    repo = _seed_repo_with_total()
    cfg = make_cfg(tmp_path)
    client = _info_client(cfg, repo, _info_body("20261399"))
    issues = []
    result = collect_instrument_info(client, repo, cfg, repo.get_company(INS),
                                     lambda sev, code, msg="": issues.append((sev, code)))
    client.close()
    assert result is None  # stage degraded, not a symbol-crashing exception
    assert repo.get_company(INS)["total_shares_current"] == POSITIVE
    assert any(code == "instrument_info_failed" for _, code in issues)


# ------------------------------------------------------- collector: fund
def _fund_rows(repo):
    return [dict(r) for r in repo.conn.execute(
        "SELECT * FROM fund_stats WHERE ins_code=? AND reg_no=? ORDER BY record_date", (INS, REG))]


def _collect_fund_with_body(tmp_path, body):
    cfg = make_cfg(tmp_path, fund_reg_no=REG)
    repo = Repository(connect(cfg.db_path))
    repo.replace_fund_stats(INS, REG, [
        dict(record_date="2024-05-20", nav_sub=100, nav_red=99, nav_stat=100,
             net_asset=100000000, units_derived=1000000)], URL)

    def handler(request):
        return httpx.Response(200, text=json.dumps(body))

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    issues = []
    result = collect_fund(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                          lambda *a, **k: issues.append((a, k)))
    client.close()
    return result, issues, _fund_rows(repo)


def test_collect_fund_malformed_stat_date_warns_and_preserves_rows(tmp_path):
    body = _fund_body(stats=[{"recordDate": "not-iso", "navSub": 100.0,
                              "navRed": 99.0, "navStat": 100.0, "netAsset": 100000000.0}])
    result, issues, rows = _collect_fund_with_body(tmp_path, body)
    assert result is None  # stage degraded, not a symbol-crashing exception
    assert len(rows) == 1  # previously stored rows were NOT deleted
    assert rows[0]["record_date"] == "2024-05-20"
    assert any(a[1] == "fund_detail_failed" for a, _ in issues)


def test_collect_fund_malformed_header_date_warns_and_preserves_rows(tmp_path):
    result, issues, rows = _collect_fund_with_body(tmp_path, _fund_body(record_date="2026-13-99"))
    assert result is None
    assert len(rows) == 1
    assert any(a[1] == "fund_detail_failed" for a, _ in issues)
