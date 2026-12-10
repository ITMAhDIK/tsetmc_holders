"""Focused tests for sector-index source acquisition and workbook exports."""
from __future__ import annotations

import json
import sqlite3

from collectors.dividends import collect_dividend_notices, parse_codal_dividend_notices, parse_codal_dividend_report_html, _codal_page_count
from collectors.industry import parse_instrument_classification
from database.sqlite import connect
from exporters.excel import build_workbook
from providers.tsetmc.models import DailyPrice
from providers.tsetmc.client import FetchResult
from decimal import Decimal
import datetime as dt
from pathlib import Path


def test_industry_and_subindustry_fields_are_parsed_without_market_board_confusion():
    parsed = parse_instrument_classification({
        "instrumentIdentity": {
            "sector": {"cSecVal": "27 ", "lSecVal": "فلزات اساسی"},
            "subSector": {"cSecVal": None, "cSoSecVal": 2710, "lSoSecVal": "تولید فلزات"},
            "cgrValCot": "N1",
        }
    })
    assert parsed["c_sec_val"] == "27"
    assert parsed["l_sec_val"] == "فلزات اساسی"
    assert parsed["c_so_sec_val"] == "2710"
    assert parsed["l_so_sec_val"] == "تولید فلزات"
    assert "cgrValCot" in parsed["raw"]
    assert parsed["c_sec_val"] != parsed["raw"].get("cgrValCot")


def test_codal_dividend_notice_parser_keeps_metadata_and_never_invents_dps_or_ex_date():
    payload = {"Letters": [
        {"TracingNo": 123, "Title": "تصمیمات مجمع در خصوص تقسیم سود", "PublishDateTime": "2025-03-01T10:00:00",
         "Url": "/Reports/123"},
        {"TracingNo": 123, "Title": "تصمیمات مجمع در خصوص تقسیم سود", "PublishDateTime": "2025-03-01T10:00:00",
         "Url": "/Reports/123"},
        {"TracingNo": 456, "Title": "گزارش فعالیت ماهانه", "PublishDateTime": "2025-03-02"},
    ]}
    rows = parse_codal_dividend_notices(payload)
    assert len(rows) == 1
    assert rows[0]["source_notice_id"] == "123"
    assert rows[0]["announcement_date"] == "2025-03-01"
    assert rows[0]["source_url"] == "https://codal.ir/Reports/123"
    assert rows[0]["dps"] is None
    assert rows[0]["ex_date"] is None
    assert rows[0]["assembly_date"] is None
    assert rows[0]["verification_status"] == "notice_discovered"




def test_dividend_collector_persists_explicit_excel_fields_from_codals_source(env):
    cfg, repo, client, fake = env
    company = {"ins_code": "12345678901234567", "symbol": "تست"}
    search_payload = {"Letters": [{
        "TracingNo": 987654, "Title": "تصمیمات مجمع در خصوص تقسیم سود نقدی",
        "PublishDateTime": "۱۴۰۵/۰۴/۲۲ ۱۲:۲۶:۳۱",
        "Url": "/Reports/Decision.aspx?LetterSerial=abc",
        "ExcelUrl": "https://excel.codal.ir/service/Excel/GetAll/abc/0", "HasExcel": True,
    }]}
    html = """<html><table>
      <tr><td>سود نقدی هر سهم (ریال)</td><td>۴۸۰</td></tr>
      <tr><td>زمان جلسه</td><td>۱۴۰۵/۰۴/۱۱</td></tr>
      <tr><td>تاریخ پرداخت سود</td><td>۱۴۰۵/۰۶/۰۱</td></tr>
    </table></html>"""
    def fake_get(url, **kwargs):
        if "search.codal.ir" in url:
            import json
            return FetchResult(url, 200, json.dumps(search_payload, ensure_ascii=False), False)
        if "excel.codal.ir" in url:
            return FetchResult(url, 200, html, False)
        return FetchResult(url, 404, None, False)
    client.get = fake_get
    result = collect_dividend_notices(client, repo, cfg, company, lambda *a, **k: None)
    row = repo.get_dividend_notices(company["ins_code"])[0]
    assert result["parsed_documents"] == 1
    assert float(row["dps"]) == 480
    assert row["assembly_date"] is not None
    assert row["payment_date"] is not None
    assert row["ex_date"] is None
    assert row["approval_status"] == "unverified"
    assert row["verification_status"] == "source_document_fields_extracted"
    assert "parsed_evidence" in row["raw_json"]



def test_codal_collector_walks_all_reported_pages_and_persists_each_notice(env):
    cfg, repo, client, fake = env
    company = {"ins_code": "12345678901234567", "symbol": "تست"}
    requested_pages = []
    def fake_get(url, **kwargs):
        import re
        page = int(re.search(r"PageNumber=(\d+)", url).group(1))
        requested_pages.append(page)
        payload = {
            "Page": 2,
            "Letters": [{
                "TracingNo": 7000 + page,
                "Title": "تصمیمات مجمع در خصوص تقسیم سود نقدی",
                "PublishDateTime": "۱۴۰۵/۰۴/۲۲ ۱۲:۲۶:۳۱",
                "Url": f"/Reports/{7000 + page}",
                "HasExcel": False,
            }],
        }
        return FetchResult(url, 200, json.dumps(payload, ensure_ascii=False), False)
    client.get = fake_get
    result = collect_dividend_notices(client, repo, cfg, company, lambda *a, **k: None)
    notices = repo.get_dividend_notices(company["ins_code"])
    assert requested_pages == [1, 2]
    assert result["pages_collected"] == 2
    assert result["reported_pages"] == 2
    assert result["truncated"] is False
    assert {row["source_notice_id"] for row in notices} == {"7001", "7002"}


def test_codal_page_count_supports_json_and_xml():
    assert _codal_page_count({"Page": 7}) == 7
    assert _codal_page_count('{"Page": 3, "Letters": []}') == 3
    assert _codal_page_count("<SearchReportListDto><Page>4</Page></SearchReportListDto>") == 4
    assert _codal_page_count({"Letters": []}) is None
    assert _codal_page_count({"Page": 0, "Letters": []}) is None
    assert _codal_page_count({"Page": "not-a-number", "Letters": []}) is None


def test_codal_xml_response_and_jalali_publication_date_are_parsed():
    xml = """<?xml version="1.0" encoding="utf-8"?>
    <SearchReportListDto>
      <CodalLetterHeaderDto>
        <TracingNo>1563609</TracingNo>
        <Title>تصمیمات مجمع عمومی عادی سالیانه در خصوص تقسیم سود نقدی</Title>
        <PublishDateTime>۱۴۰۵/۰۴/۲۲ ۱۲:۲۶:۳۱</PublishDateTime>
        <Url>/Reports/Decision.aspx?LetterSerial=abc%3d%3d</Url>
      </CodalLetterHeaderDto>
    </SearchReportListDto>"""
    rows = parse_codal_dividend_notices(xml)
    assert len(rows) == 1
    assert rows[0]["source_notice_id"] == "1563609"
    assert rows[0]["announcement_date"] is not None
    assert rows[0]["source_url"].startswith("https://codal.ir/Reports/Decision.aspx")
    assert rows[0]["dps"] is None
    assert "xml" in rows[0]["raw"]



def test_codal_excel_table_extracts_only_explicit_dps_and_dates():
    html = """<html><body><table>
      <tr><td>سود نقدی هر سهم (ریال)</td><td>۴۸۰</td></tr>
      <tr><td>زمان جلسه</td><td>۱۴۰۵/۰۴/۱۱</td></tr>
      <tr><td>تاریخ پرداخت سود</td><td>۱۴۰۵/۰۶/۰۱</td></tr>
      <tr><td>سود هر سهم (EPS)</td><td>۹۳۴</td></tr>
    </table></body></html>"""
    parsed = parse_codal_dividend_report_html(html)
    assert parsed["dps"] == Decimal("480")
    assert parsed["assembly_date"] is not None
    assert parsed["payment_date"] is not None
    assert parsed["ex_date"] is None
    assert {e["field"] for e in parsed["evidence"]} == {"dps", "assembly_date", "payment_date"}


def test_codal_failed_search_is_covered_and_not_retried_on_every_incremental_run(env):
    cfg, repo, client, fake = env
    company = {"ins_code": "12345678901234567", "symbol": "تست"}
    issue = lambda *args, **kwargs: None
    first = collect_dividend_notices(client, repo, cfg, company, issue)
    requests_after_first = client.network_requests
    second = collect_dividend_notices(client, repo, cfg, company, issue)
    assert first["status"] == "not_found"
    assert second["status"] == "cached_coverage"
    assert client.network_requests == requests_after_first


def test_v3_migration_is_additive_and_preserves_existing_company_data(tmp_path):
    path = tmp_path / "upgrade.sqlite"
    conn = connect(path)
    conn.execute("INSERT INTO companies(ins_code,symbol) VALUES (?,?)", ("12345678901234567", "TEST"))
    conn.execute("PRAGMA user_version=2")
    conn.commit()
    conn.close()

    upgraded = connect(path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 5
        assert upgraded.execute("SELECT symbol FROM companies WHERE ins_code=?",
                                ("12345678901234567",)).fetchone()[0] == "TEST"
        tables = {r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"instrument_classifications", "dividend_notices", "price_adjustment_observations",
                "instrument_classification_history", "instrument_return_daily",
                "instrument_relative_strength_daily", "group_rotation_daily",
                "instrument_adjusted_prices", "instrument_investor_flow_daily",
                "market_indices", "market_index_daily", "brsapi_index_snapshots",
                "brsapi_request_usage"} <= tables
    finally:
        upgraded.close()


def test_source_dataset_upserts_are_idempotent_and_keep_raw_payload(env):
    cfg, repo, client, fake = env
    raw = {"sector": {"cSecVal": "27"}}
    repo.upsert_instrument_classification(fake.INS if hasattr(fake, "INS") else "12345678901234567", {
        "c_sec_val": "27", "l_sec_val": "فلزات اساسی", "c_so_sec_val": "2710",
        "l_so_sec_val": "تولید فلزات", "source_endpoint": "Instrument/GetInstrumentIdentity",
        "source_url": "https://cdn.tsetmc.com/api/Instrument/GetInstrumentIdentity/123",
        "raw": raw,
    })
    repo.upsert_price_adjustments("12345678901234567", [{
        "date": "2019-11-13", "p_closing_adjusted": Decimal("250"),
        "p_closing_not_adjusted": Decimal("262"), "corporate_type_code": None,
        "raw": {"dEven": 20191113, "pClosing": Decimal("250")},
    }], "https://cdn.tsetmc.com/api/ClosingPrice/GetPriceAdjustList/123")
    notice = {"source_notice_id": "notice-1", "title": "تقسیم سود", "announcement_date": "2025-03-01",
              "source_url": "https://codal.ir/Reports/notice-1", "raw": {"TracingNo": "notice-1"}}
    repo.upsert_dividend_notices("12345678901234567", [notice, notice])
    repo.upsert_dividend_notices("12345678901234567", [{
        **notice, "dps": Decimal("480"), "assembly_date": "2025-02-20",
        "payment_date": "2025-03-15", "approval_status": "corrected",
        "verification_status": "source_document_fields_extracted",
    }])
    # A later metadata-only search refresh must not erase parsed source-document values.
    repo.upsert_dividend_notices("12345678901234567", [notice])
    stored_notice = repo.get_dividend_notices("12345678901234567")[0]
    assert float(stored_notice["dps"]) == 480
    assert stored_notice["assembly_date"] == "2025-02-20"
    assert stored_notice["payment_date"] == "2025-03-15"
    assert stored_notice["verification_status"] == "source_document_fields_extracted"
    assert stored_notice["approval_status"] == "corrected"
    # Preserve pre-v3 adjustment evidence already recorded in corporate_actions.
    repo.conn.execute(
        """INSERT INTO corporate_actions(ins_code,date,action_type,ratio,detail,source_endpoint,source_url,retrieved_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        ("12345678901234567","2019-11-14","price_adjustment",0.95,"legacy adjustment",
         "ClosingPrice/GetPriceAdjustList","https://cdn.tsetmc.com/legacy","2020-01-01T00:00:00Z"))
    adjustments = repo.get_price_adjustments("12345678901234567")
    assert repo.get_instrument_classification("12345678901234567")["c_sec_val"] == "27"
    assert len(adjustments) == 2
    new_row = next(r for r in adjustments if r["date"] == "2019-11-13")
    legacy_row = next(r for r in adjustments if r["date"] == "2019-11-14")
    assert json.loads(new_row["raw_json"])["dEven"] == 20191113
    assert float(legacy_row["legacy_ratio"]) == 0.95
    assert legacy_row["legacy_detail"] == "legacy adjustment"
    assert len(repo.get_dividend_notices("12345678901234567")) == 1


def test_workbook_contains_sector_index_source_sheets_and_quality_statuses(env):
    cfg, repo, client, fake = env
    ins = "12345678901234567"
    repo.conn.execute("INSERT INTO companies(ins_code,symbol) VALUES (?,?)", (ins, "TEST"))
    prices = [
        DailyPrice(dt.date(2020, 1, 1), Decimal("100"), Decimal("99"), Decimal("98"),
                   Decimal("101"), Decimal("97"), Decimal("95"), 10, Decimal("1000"), Decimal("100000")),
        DailyPrice(dt.date(2020, 1, 2), Decimal("101"), Decimal("100"), Decimal("100"),
                   Decimal("102"), Decimal("99"), Decimal("100"), 0, Decimal("0"), Decimal("0")),
        DailyPrice(dt.date(2020, 1, 3), Decimal("102"), Decimal("101"), Decimal("101"),
                   Decimal("103"), Decimal("100"), Decimal("101"), 10, Decimal("1000"), Decimal("102000")),
        DailyPrice(dt.date(2020, 1, 4), Decimal("103"), Decimal("102"), Decimal("102"),
                   Decimal("104"), Decimal("101"), Decimal("102"), 10, Decimal("1000"), Decimal("103000")),
    ]
    repo.replace_trading_days(ins, prices, "https://cdn.tsetmc.com/api/ClosingPrice/GetClosingPriceDailyList/123/0")
    repo.upsert_share_counts(ins, [
        {"date": "2020-01-01", "total_shares": 1000, "basis": "dated_instrument_history",
         "data_available": True, "source": "TSETMC", "source_url": "https://cdn.tsetmc.com/history"},
        {"date": "2020-01-02", "total_shares": 1000, "basis": "bracketed_equal_samples",
         "data_available": True, "source": "TSETMC", "source_url": "https://cdn.tsetmc.com/history"},
        {"date": "2020-01-03", "total_shares": None, "basis": "unavailable",
         "data_available": False, "source": "TSETMC", "source_url": "https://cdn.tsetmc.com/history"},
    ])
    repo.upsert_price_adjustments(ins, [{"date": "2020-01-02", "p_closing_adjusted": 100,
                                         "p_closing_not_adjusted": 101, "raw": {"dEven": 20200102}}],
                                  "https://cdn.tsetmc.com/adjust")
    repo.upsert_dividend_notices(ins, [{"source_notice_id": "n1", "title": "تقسیم سود",
                                        "source_url": "https://codal.ir/Reports/n1"}])
    repo.upsert_instrument_classification(ins, {"c_sec_val": "27", "l_sec_val": "فلزات",
                                                 "c_so_sec_val": "2710", "l_so_sec_val": "تولید",
                                                 "source_endpoint": "Instrument/GetInstrumentIdentity",
                                                 "source_url": "https://cdn.tsetmc.com/identity",
                                                 "raw": {"sector": {"cSecVal": "27"}}})
    wb = build_workbook(repo, cfg, {"ins_code": ins, "symbol": "TEST"})
    assert {"prices", "issued_shares_history", "dividend_history", "price_adjustments",
            "instrument_master", "metadata", "corporate_actions"} <= set(wb.sheetnames)

    def _headers(sheet):
        return [c.value for c in next(wb[sheet].iter_rows(min_row=1, max_row=1))]

    def _col(sheet, name):
        return _headers(sheet).index(name)

    # Contract column names and order (ins_code is the join key in every sheet).
    assert _headers("prices") == ["ins_code", "symbol", "cisin", "date_gregorian", "date_jalali",
        "p_closing", "p_last", "p_first", "p_min", "p_max", "p_yesterday", "trades_count",
        "volume", "value", "is_trading_day", "price_basis", "source_endpoint", "source_url",
        "retrieved_at", "data_status"]
    assert _headers("issued_shares_history") == ["ins_code", "symbol", "cisin", "date_gregorian",
        "date_jalali", "total_shares", "previous_total_shares", "total_shares_change",
        "effective_date", "availability_status", "basis", "source_endpoint", "source_url",
        "retrieved_at", "note"]
    assert _headers("dividend_history")[:17] == ["ins_code", "symbol", "cisin", "fiscal_year",
        "assembly_date", "ex_date", "dividend_per_share", "currency", "payment_date",
        "announcement_date", "approval_status", "source", "source_url", "source_notice_id",
        "retrieved_at", "record_version", "notes"]
    assert _headers("price_adjustments")[:13] == ["ins_code", "symbol", "date_gregorian", "date_jalali",
        "p_closing_adjusted", "p_closing_not_adjusted", "corporate_type_code", "adjustment_ratio",
        "source_endpoint", "source_url", "verification_status", "retrieved_at", "notes"]
    assert _headers("instrument_master")[:16] == ["ins_code", "symbol", "instrument_name", "cisin",
        "market", "instrument_kind", "sector_code", "sector_name", "subsector_code",
        "subsector_name", "flow_title", "listing_date", "delisting_date", "instrument_status",
        "classification_source", "classification_retrieved_at"]

    shares = list(wb["issued_shares_history"].values)
    status_col = _col("issued_shares_history", "availability_status")
    assert shares[1][status_col] == "observed"
    assert shares[2][status_col] == "bracketed_equal_samples"
    assert shares[3][status_col] == "unavailable"
    assert shares[4][status_col] == "missing_not_collected"
    # ins_code is present on every new-sheet row (the contract join key).
    assert shares[1][_col("issued_shares_history", "ins_code")] == ins
    assert wb["dividend_history"].max_row == 2
    assert wb["price_adjustments"].max_row == 2
    assert wb["instrument_master"].cell(2, _col("instrument_master", "sector_code") + 1).value == "27"
    # Full price history is exported (all 4 rows, not just recent), with the
    # contract data_status and the raw (unadjusted) price basis.
    assert wb["prices"].max_row == 5
    prices_rows = list(wb["prices"].values)
    assert prices_rows[1][_col("prices", "ins_code")] == ins
    assert prices_rows[1][_col("prices", "data_status")] == "observed"
    assert prices_rows[2][_col("prices", "data_status")] == "no_trade_reference"
    assert prices_rows[1][_col("prices", "price_basis")] == "raw_unadjusted_official_close"
    assert prices_rows[1][_col("prices", "source_endpoint")] == "ClosingPrice/GetClosingPriceDailyList"
    # Unavailable contract fields stay NULL, never fabricated.
    div = list(wb["dividend_history"].values)
    assert div[1][_col("dividend_history", "fiscal_year")] is None
    assert div[1][_col("dividend_history", "currency")] is None
    assert div[1][_col("dividend_history", "ex_date")] is None
    assert div[1][_col("dividend_history", "dividend_per_share")] is None
    assert div[1][_col("dividend_history", "source")] == "CODAL"
    meta = list(wb["instrument_master"].values)
    assert meta[1][_col("instrument_master", "listing_date")] is None
    assert meta[1][_col("instrument_master", "delisting_date")] is None
    assert meta[1][_col("instrument_master", "instrument_status")] is None


# Pagination/recovery tests use a real TsetmcClient over httpx.MockTransport so
# request counts, URL cache keys, TTL behavior and force-refresh are exercised.
import httpx
from providers.tsetmc.client import TsetmcClient


def _dividend_letter(tracing_no):
    return {
        "TracingNo": tracing_no,
        "Title": "تصمیمات مجمع در خصوص تقسیم سود نقدی",
        "PublishDateTime": "۱۴۰۵/۰۴/۲۲ ۱۲:۲۶:۳۱",
        "Url": f"/Reports/{tracing_no}",
        "HasExcel": False,
    }


def _codal_json(total_pages, tracing_ids):
    return json.dumps({"Page": total_pages,
                       "Letters": [_dividend_letter(value) for value in tracing_ids]},
                      ensure_ascii=False)


def _paged_client(cfg, repo, handler):
    cfg.max_retries = 0
    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda _seconds: None)


def _coverage(repo, ins, request_key):
    return repo.get_coverage(ins, "codal_dividend_search").get(
        ("codal_dividend_search", request_key))


def _stored_notice_ids(repo, ins):
    return {row["source_notice_id"] for row in repo.get_dividend_notices(ins)}


def test_codal_two_page_collection_has_independent_page_and_summary_coverage(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        return httpx.Response(200, text=_codal_json(2, [8100 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        result = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 2]
        assert client.network_requests == 2
        assert result["complete"] is True
        assert result["partial"] is False
        assert result["truncated"] is False
        assert result["status"] == "ok"
        assert _coverage(repo, ins, "page:1")["status"] == "ok"
        assert _coverage(repo, ins, "page:2")["status"] == "ok"
        assert _coverage(repo, ins, "summary")["status"] == "ok"
        assert "complete=true" in _coverage(repo, ins, "summary")["detail"]
        cache_urls = [row[0] for row in repo.conn.execute(
            "SELECT url FROM http_cache WHERE url LIKE '%PageNumber=%'")]
        assert len(cache_urls) == 2
        assert len(set(cache_urls)) == 2
        assert {int(url.rsplit("PageNumber=", 1)[1]) for url in cache_urls} == {1, 2}
        assert _stored_notice_ids(repo, ins) == {"8101", "8102"}
    finally:
        client.close()


def test_codal_three_pages_and_duplicate_tracing_ids_are_deduplicated(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        ids = {1: [8201], 2: [8201, 8202], 3: [8203]}[page]
        return httpx.Response(200, text=_codal_json(3, ids))

    client = _paged_client(cfg, repo, handler)
    try:
        result = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 2, 3]
        assert result["pages_collected"] == 3
        assert result["records"] == 3
        assert result["complete"] is True
        assert _stored_notice_ids(repo, ins) == {"8201", "8202", "8203"}
        assert len(repo.get_dividend_notices(ins)) == 3
    finally:
        client.close()


def test_page_two_failure_is_partial_and_retains_page_one_notice(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        if page == 1:
            return httpx.Response(200, text=_codal_json(2, [8301]))
        return httpx.Response(503, text="temporarily unavailable")

    client = _paged_client(cfg, repo, handler)
    try:
        result = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 2]
        assert result["status"] == "partial"
        assert result["complete"] is False
        assert result["partial"] is True
        assert result["truncated"] is False
        assert result["page_failure"] == "failed"
        assert _stored_notice_ids(repo, ins) == {"8301"}
        assert _coverage(repo, ins, "page:1")["status"] == "ok"
        assert _coverage(repo, ins, "page:2")["status"] == "failed"
        assert _coverage(repo, ins, "summary")["status"] == "partial"
        assert "complete=false" in _coverage(repo, ins, "summary")["detail"]
        failed_url = next(url for (url,) in repo.conn.execute(
            "SELECT url FROM fetch_log WHERE endpoint='codal_dividend_search' AND outcome='error'"))
        assert repo.cache_get(failed_url) is None
    finally:
        client.close()


def test_partial_run_resumes_without_redownloading_successful_cached_pages(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []
    fail_last = {"value": True}

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        if page == 3 and fail_last["value"]:
            return httpx.Response(503, text="temporary failure")
        return httpx.Response(200, text=_codal_json(3, [8400 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        first = collect_dividend_notices(client, repo, cfg,
                                         {"ins_code": ins, "symbol": "تست"},
                                         lambda *a, **k: None)
        assert first["partial"] is True
        assert calls == [1, 2, 3]
        assert _stored_notice_ids(repo, ins) == {"8401", "8402"}
        fail_last["value"] = False
        second = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        # Page 1 is deliberately refreshed to learn the current page count;
        # successful page 2 comes from the existing HTTP cache, page 3 retries.
        assert calls == [1, 2, 3, 1, 3]
        assert second["complete"] is True
        assert second["partial"] is False
        assert _stored_notice_ids(repo, ins) == {"8401", "8402", "8403"}
    finally:
        client.close()


def test_page_count_increase_between_runs_discovers_new_pages(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []
    reported = {"pages": 1}

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        return httpx.Response(200, text=_codal_json(reported["pages"], [8500 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        first = collect_dividend_notices(client, repo, cfg,
                                         {"ins_code": ins, "symbol": "تست"},
                                         lambda *a, **k: None)
        assert first["complete"] is True
        assert calls == [1]
        reported["pages"] = 3
        second = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 1, 2, 3]
        assert second["reported_pages"] == 3
        assert second["complete"] is True
        assert _stored_notice_ids(repo, ins) == {"8501", "8502", "8503"}
    finally:
        client.close()


def test_page_count_decrease_does_not_delete_notices_from_older_pages(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []
    reported = {"pages": 3}

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append((reported["pages"], page))
        return httpx.Response(200, text=_codal_json(reported["pages"], [8600 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        first = collect_dividend_notices(client, repo, cfg,
                                         {"ins_code": ins, "symbol": "تست"},
                                         lambda *a, **k: None)
        assert first["complete"] is True
        assert _stored_notice_ids(repo, ins) == {"8601", "8602", "8603"}
        reported["pages"] = 1
        second = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert second["complete"] is True
        assert second["reported_pages"] == 1
        assert calls[-1] == (1, 1)
        assert _stored_notice_ids(repo, ins) == {"8601", "8602", "8603"}
    finally:
        client.close()


def test_more_than_fifty_reported_pages_attempts_exactly_fifty_and_marks_truncated(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        return httpx.Response(200, text=_codal_json(57, [8700 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        result = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == list(range(1, 51))
        assert client.network_requests == 50
        assert result["status"] == "partial"
        assert result["complete"] is False
        assert result["partial"] is True
        assert result["truncated"] is True
        assert result["reported_pages"] == 57
        summary = _coverage(repo, ins, "summary")
        assert summary["status"] == "partial"
        assert "truncated=true" in summary["detail"]
        assert len(_stored_notice_ids(repo, ins)) == 50
    finally:
        client.close()


def test_invalid_later_page_is_evicted_and_does_not_erase_prior_notices(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []
    malformed = {"value": True}

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        if page == 2 and malformed["value"]:
            return httpx.Response(200, text="<html>temporary block page")
        return httpx.Response(200, text=_codal_json(2, [8800 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        first = collect_dividend_notices(client, repo, cfg,
                                         {"ins_code": ins, "symbol": "تست"},
                                         lambda *a, **k: None)
        assert first["partial"] is True
        assert first["page_failure"] == "unparseable"
        assert _stored_notice_ids(repo, ins) == {"8801"}
        page2_url = next(url for (url,) in repo.conn.execute(
            "SELECT url FROM fetch_log WHERE endpoint='codal_dividend_search' "
            "AND url LIKE '%PageNumber=2%' ORDER BY id DESC LIMIT 1"))
        assert repo.cache_get(page2_url) is None
        assert _coverage(repo, ins, "page:2")["status"] == "unparseable"
        malformed["value"] = False
        second = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 2, 1, 2]
        assert second["complete"] is True
        assert _stored_notice_ids(repo, ins) == {"8801", "8802"}
    finally:
        client.close()


def test_page_one_request_failure_never_leaves_stale_successful_summary(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []
    fail = {"value": False}

    def handler(request):
        calls.append(int(request.url.params["PageNumber"]))
        if fail["value"]:
            return httpx.Response(503, text="offline")
        return httpx.Response(200, text=_codal_json(1, [9150]))

    client = _paged_client(cfg, repo, handler)
    try:
        initial = collect_dividend_notices(client, repo, cfg,
                                           {"ins_code": ins, "symbol": "تست"},
                                           lambda *a, **k: None)
        assert initial["complete"] is True
        assert _coverage(repo, ins, "summary")["status"] == "ok"
        fail["value"] = True
        result = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 1]
        assert result["status"] == "failed"
        assert result["complete"] is False
        assert result["partial"] is False
        assert _coverage(repo, ins, "page:1")["status"] == "failed"
        assert _coverage(repo, ins, "summary")["status"] == "failed"
        assert _coverage(repo, ins, "summary")["status"] != "ok"
        assert _stored_notice_ids(repo, ins) == {"9150"}
    finally:
        client.close()


def test_force_refresh_bypasses_cached_page_and_prior_failure_coverage(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    company = {"ins_code": ins, "symbol": "تست"}
    calls = []

    def first_handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(("first", page))
        return httpx.Response(200, text=_codal_json(2, [8900 + page]))

    client = _paged_client(cfg, repo, first_handler)
    try:
        first = collect_dividend_notices(client, repo, cfg, company, lambda *a, **k: None)
        assert first["complete"] is True
        # Simulate the recorded page-2 failure coexisting with an older cache
        # entry. force_refresh must bypass both the coverage shortcut and HTTP cache.
        page2_url = next(url for (url,) in repo.conn.execute(
            "SELECT url FROM http_cache WHERE url LIKE '%PageNumber=2%'"))
        repo.set_coverage(ins, "codal_dividend_search", "page:1", "not_found", 0, "previous cached page-1 failure")
        repo.set_coverage(ins, "codal_dividend_search", "page:2", "failed", 0, "previous request failure")
        repo.set_coverage(ins, "codal_dividend_search", "summary", "not_found", 0,
                          "previous cached page-1 failure")
        cfg.force_refresh = True

        def fresh_handler(request):
            page = int(request.url.params["PageNumber"])
            calls.append(("refresh", page))
            return httpx.Response(200, text=_codal_json(2, [9000 + page]))

        client._http.close()
        client._http = httpx.Client(transport=httpx.MockTransport(fresh_handler), follow_redirects=True)
        client.network_requests = 0
        second = collect_dividend_notices(client, repo, cfg, company, lambda *a, **k: None)
        assert calls == [("first", 1), ("first", 2), ("refresh", 1), ("refresh", 2)]
        assert client.network_requests == 2
        assert second["complete"] is True
        assert _coverage(repo, ins, "page:2")["status"] == "ok"
        assert {"8901", "8902", "9001", "9002"} <= _stored_notice_ids(repo, ins)
    finally:
        client.close()


def test_missing_or_invalid_page_count_fails_closed_as_partial(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"

    def handler(request):
        return httpx.Response(200, text=json.dumps({"Letters": [_dividend_letter(9101)]},
                                                   ensure_ascii=False))

    client = _paged_client(cfg, repo, handler)
    try:
        result = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert result["complete"] is False
        assert result["partial"] is True
        assert result["status"] == "partial"
        assert result["reported_pages"] is None
        assert _coverage(repo, ins, "page:1")["status"] == "ok"
        assert _coverage(repo, ins, "summary")["status"] == "partial"
        assert _stored_notice_ids(repo, ins) == {"9101"}
    finally:
        client.close()



def test_page_two_failure_is_retried_and_later_run_completes_without_data_loss(env):
    cfg, repo, _unused, _fake = env
    ins = "12345678901234567"
    calls = []
    fail_second_page = {"value": True}

    def handler(request):
        page = int(request.url.params["PageNumber"])
        calls.append(page)
        if page == 2 and fail_second_page["value"]:
            return httpx.Response(503, text="temporary CODAL failure")
        return httpx.Response(200, text=_codal_json(2, [9200 + page]))

    client = _paged_client(cfg, repo, handler)
    try:
        first = collect_dividend_notices(client, repo, cfg,
                                         {"ins_code": ins, "symbol": "تست"},
                                         lambda *a, **k: None)
        assert first["partial"] is True
        assert _stored_notice_ids(repo, ins) == {"9201"}
        fail_second_page["value"] = False
        second = collect_dividend_notices(client, repo, cfg,
                                          {"ins_code": ins, "symbol": "تست"},
                                          lambda *a, **k: None)
        assert calls == [1, 2, 1, 2]
        assert second["complete"] is True
        assert _stored_notice_ids(repo, ins) == {"9201", "9202"}
        assert _coverage(repo, ins, "page:2")["status"] == "ok"
        assert _coverage(repo, ins, "summary")["status"] == "ok"
    finally:
        client.close()



def test_sector_index_readiness_documentation_matches_codal_pagination_scope():
    documentation = (Path(__file__).resolve().parents[1] /
                     "docs" / "SECTOR_INDEX_DATA_READINESS.md").read_text(encoding="utf-8")
    lowered = documentation.lower()

    # Guard against the obsolete statement that CODAL discovery is page-one-only.
    assert "limited to the first result page" not in lowered
    assert "bounded to page 1" not in lowered
    assert "first page only" not in lowered

    # Keep the actual implementation limits and unresolved data gaps explicit.
    assert "50 pages per instrument per invocation" in lowered
    assert "complete historical coverage" in lowered
    assert "every issuer" in lowered
    assert "ex-date" in lowered
    assert "explicitly verified source" in lowered
    assert "ole2" in lowered
    assert "pdf" in lowered
    assert "truncated=true" in lowered
    assert "summary" in lowered
