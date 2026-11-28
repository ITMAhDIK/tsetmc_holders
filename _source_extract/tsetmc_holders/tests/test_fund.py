"""Regression tests for BUG-001: Repository.replace_fund_stats was missing,
so collectors/fund.py:39 raised AttributeError and every fund run failed
before the build stage.  All tests use a tmp_path database (or, for the
collector tests, the same tmp_path database with an in-process
httpx.MockTransport); no live API, no production database.
"""
from __future__ import annotations

import json
from decimal import Decimal

import httpx

from collectors.fund import collect_fund
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from tests.conftest import INS, make_cfg

URL = "https://cdn.tsetmc.com/api/Fund/GetFundInDetail/12345"
REG = 12345


def _rows(repo, ins_code=INS, reg_no=REG):
    return [dict(r) for r in repo.conn.execute(
        "SELECT * FROM fund_stats WHERE ins_code=? AND reg_no=? ORDER BY record_date",
        (ins_code, reg_no))]


def _sample_rows():
    return [
        dict(record_date="2024-05-20", nav_sub=Decimal("100"), nav_red=Decimal("99"),
             nav_stat=Decimal("100"), net_asset=Decimal("100000000"), units_derived=Decimal("1000000")),
        dict(record_date="2024-05-21", nav_sub=Decimal("101.5"), nav_red=Decimal("100.5"),
             nav_stat=Decimal("101"), net_asset=Decimal("101000000"), units_derived=None),
    ]


def _fund_body():
    return {"fund": {
        "regNo": REG, "recordDate": "2024-05-20", "initiationDate": "2020-01-01",
        "units": 1000000, "retInvNo": 0, "insInvNo": 0,
        "stats": [{"recordDate": "2024-05-20", "navSub": 100.0, "navRed": 99.0,
                   "navStat": 100.0, "netAsset": 100000000.0}]}}


def _fund_client(cfg, repo):
    def handler(request):
        if "Fund/GetFundInDetail" in request.url.path:
            return httpx.Response(200, text=json.dumps(_fund_body()))
        return httpx.Response(404, text="not found")
    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)


# ------------------------------------------------------------------ 1. insert
def test_fund_records_are_inserted_correctly(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    n = repo.replace_fund_stats(INS, REG, _sample_rows(), URL)
    assert n == 2
    rows = _rows(repo)
    assert len(rows) == 2
    assert rows[0]["record_date"] == "2024-05-20"
    assert rows[0]["nav_sub"] == 100 and rows[0]["nav_red"] == 99
    assert rows[0]["nav_stat"] == 100 and rows[0]["net_asset"] == 100000000
    assert rows[0]["units_derived"] == 1000000
    assert rows[0]["source_url"] == URL and rows[0]["retrieved_at"]
    # Decimal values are stored as numbers, never as strings (db_num convention).
    assert rows[1]["nav_sub"] == 101.5 and rows[1]["units_derived"] is None


# ------------------------------------------------------- 2. re-fetch, no dupes
def test_refetching_same_fund_data_does_not_duplicate(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    repo.replace_fund_stats(INS, REG, _sample_rows(), URL)
    repo.replace_fund_stats(INS, REG, _sample_rows(), URL)
    assert len(_rows(repo)) == 2


# ------------------------------------------------- 3. update / replace semantics
def test_existing_records_are_replaced_and_other_pairs_untouched(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    repo.replace_fund_stats(INS, REG, _sample_rows(), URL)
    repo.replace_fund_stats(INS, 999, _sample_rows(), URL)   # different reg_no, same ins
    repo.replace_fund_stats("other-ins", REG, _sample_rows(), URL)  # different ins
    updated = [dict(record_date="2024-05-20", nav_sub=Decimal("200"), nav_red=Decimal("199"),
                    nav_stat=Decimal("200"), net_asset=Decimal("200000000"), units_derived=Decimal("1000000")),
               dict(record_date="2024-05-22", nav_sub=Decimal("202"), nav_red=Decimal("201"),
                    nav_stat=Decimal("202"), net_asset=Decimal("202000000"), units_derived=Decimal("1000000"))]
    repo.replace_fund_stats(INS, REG, updated, URL)
    rows = _rows(repo)
    assert [r["record_date"] for r in rows] == ["2024-05-20", "2024-05-22"]  # 2024-05-21 gone
    assert rows[0]["nav_sub"] == 200  # old value replaced, not kept alongside
    assert len(_rows(repo, reg_no=999)) == 2  # other reg_no untouched
    assert len(_rows(repo, ins_code="other-ins")) == 2  # other instrument untouched


# ---------------------------------------------------------------- 4. empty
# Note: this tests replace_fund_stats directly.  An explicit empty list clears
# the pair, by the same replace_* convention as the rest of the repository.
# collect_fund never passes it an empty list from a fetch (see the empty-stats
# guard tests below), so a fetch that yields no usable stats cannot delete
# previously stored rows.
def test_empty_results_clear_the_pair_without_error(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    repo.replace_fund_stats(INS, REG, _sample_rows(), URL)
    assert len(_rows(repo)) == 2
    n = repo.replace_fund_stats(INS, REG, [], URL)
    assert n == 0
    assert _rows(repo) == []
    # Empty on a pair that never had rows is also a no-op, not an error.
    assert repo.replace_fund_stats(INS, 777, [], URL) == 0
    assert _rows(repo, reg_no=777) == []


# ------------------------------------------- 5. collect_fund succeeds end to end
def test_collect_fund_succeeds_with_valid_fund_data_and_reg_no(tmp_path):
    cfg = make_cfg(tmp_path, fund_reg_no=REG)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", "IRO1TEST0001"), "تست", URL)
    client = _fund_client(cfg, repo)
    issues = []
    result = collect_fund(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                          lambda *a, **k: issues.append((a, k)))
    client.close()
    assert result is not None
    assert result["reg_no"] == REG and result["date"] == "2024-05-20"
    assert result["units"] == 1000000
    assert issues == []
    rows = _rows(repo)
    assert len(rows) == 1
    assert rows[0]["record_date"] == "2024-05-20" and rows[0]["units_derived"] == 1000000
    company = repo.get_company(INS)
    assert company["fund_reg_no"] == REG and company["initiation_date"] == "2020-01-01"


# --------------------------------- 6b. empty / failed fetches preserve rows
def _collect_with_body(tmp_path, body, status=200):
    cfg = make_cfg(tmp_path, fund_reg_no=REG)
    repo = Repository(connect(cfg.db_path))
    repo.replace_fund_stats(INS, REG, _sample_rows(), URL)

    def handler(request):
        return httpx.Response(status, text=body if isinstance(body, str) else json.dumps(body))

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    issues = []
    result = collect_fund(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                          lambda *a, **k: issues.append((a, k)))
    client.close()
    return result, issues, _rows(repo)


def test_collect_fund_with_empty_stats_preserves_existing_rows(tmp_path):
    body = {"fund": {"regNo": REG, "recordDate": "2024-05-20", "stats": []}}
    result, issues, rows = _collect_with_body(tmp_path, body)
    assert result is not None and result["reg_no"] == REG  # investor/count data still returned
    assert len(rows) == 2  # previously stored stats were NOT deleted
    assert rows[0]["nav_sub"] == 100
    assert any(a[1] == "fund_detail_empty_stats" for a, _ in issues)


def test_collect_fund_with_dateless_stats_preserves_existing_rows(tmp_path):
    body = {"fund": {"regNo": REG, "recordDate": "2024-05-20",
                     "stats": [{"recordDate": None, "navSub": 100}]}}
    result, issues, rows = _collect_with_body(tmp_path, body)
    assert result is not None
    assert len(rows) == 2
    assert any(a[1] == "fund_detail_empty_stats" for a, _ in issues)


def test_collect_fund_failure_paths_preserve_existing_rows(tmp_path):
    for body, status in [("not found", 404), ("boom", 500), ({"foo": 1}, 200)]:
        result, issues, rows = _collect_with_body(tmp_path, body, status=status)
        assert result is None, (body, status)
        assert len(rows) == 2, (body, status)
        assert issues, (body, status)  # a warning was issued, not a silent delete


# -------------------------------------- 6. collect_fund with no reg_no: no-op
def test_collect_fund_without_reg_no_does_nothing(tmp_path):
    cfg = make_cfg(tmp_path)  # no fund_reg_no, and the company dict has none either
    repo = Repository(connect(cfg.db_path))

    def handler(request):
        raise AssertionError("collect_fund must not make any request without a regNo")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    result = collect_fund(client, repo, cfg, {"ins_code": INS, "symbol": "تست"},
                          lambda *a, **k: None)
    client.close()
    assert result is None
    assert _rows(repo) == []
