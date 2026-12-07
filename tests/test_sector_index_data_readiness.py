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
    assert row["approval_status"] == "assembly_decision_disclosed"
    assert row["verification_status"] == "source_document_fields_extracted"
    assert "parsed_evidence" in row["raw_json"]



def test_codal_collector_walks_all_reported_pages_and_persists_each_notice(env):
    cfg, repo, client, fake = env
    company = {"ins_code": "12345678901234567", "symbol": "تست"}
    requested_pages = []
    def fake_get(url, **kwargs):
        import re
        page = int(re.search(r"PageNumber=(\\d+)", url).group(1))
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
    assert _codal_page_count({"Letters": []}) == 1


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
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 3
        assert upgraded.execute("SELECT symbol FROM companies WHERE ins_code=?",
                                ("12345678901234567",)).fetchone()[0] == "TEST"
        tables = {r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"instrument_classifications", "dividend_notices", "price_adjustment_observations"} <= tables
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
        "payment_date": "2025-03-15", "approval_status": "assembly_decision_disclosed",
        "verification_status": "source_document_fields_extracted",
    }])
    # A later metadata-only search refresh must not erase parsed source-document values.
    repo.upsert_dividend_notices("12345678901234567", [notice])
    stored_notice = repo.get_dividend_notices("12345678901234567")[0]
    assert float(stored_notice["dps"]) == 480
    assert stored_notice["assembly_date"] == "2025-02-20"
    assert stored_notice["payment_date"] == "2025-03-15"
    assert stored_notice["verification_status"] == "source_document_fields_extracted"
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
            "instrument_metadata", "metadata", "corporate_actions"} <= set(wb.sheetnames)
    shares = list(wb["issued_shares_history"].values)
    assert shares[1][7] == "observed"
    assert shares[2][7] == "sampled"
    assert shares[3][7] == "unavailable"
    assert shares[4][7] == "missing_not_collected"
    assert wb["dividend_history"].max_row == 2
    assert wb["price_adjustments"].max_row == 2
    assert wb["instrument_metadata"].cell(2, 3).value == "27"
