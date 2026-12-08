"""Discover CODAL dividend notices and extract only explicit fields from official Excel tables.

No DPS, Ex-date, assembly or payment dates are inferred from titles, TSETMC price
adjustments, or unrelated date fields. Unknown values remain NULL.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
from urllib.parse import quote

from config import Config
from database.repository import Repository
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ParseError, TsetmcError
from utils.dates import parse_user_date
from utils.text import to_ascii_digits

CODAL_SEARCH_BASE = "https://search.codal.ir/api/search/v2/q"
DIVIDEND_TERMS = ("سود نقدی", "تقسیم سود", "پرداخت سود", "مصوبات مجمع", "تصمیمات مجمع")


def _date(value):
    if not value:
        return None
    text = to_ascii_digits(str(value).strip())
    # CODAL publication dates are Jalali YYYY/MM/DD HH:MM:SS.
    date_part = text.replace("T", " ").split()[0]
    try:
        return parse_user_date(date_part).isoformat()
    except ValueError:
        return None


def _codal_letters(payload) -> list[dict]:
    if isinstance(payload, dict) and isinstance(payload.get("Letters"), list):
        return payload["Letters"]
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8-sig", errors="replace")
    if not isinstance(payload, str):
        raise ParseError("CODAL search: expected JSON object or XML response")
    try:
        parsed = json.loads(payload)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("Letters"), list):
        return parsed["Letters"]
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ParseError(f"CODAL search: unrecognised JSON/XML response: {exc}") from exc
    letters = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "CodalLetterHeaderDto":
            continue
        row = {}
        for child in element.iter():
            if child is element:
                continue
            key = child.tag.rsplit("}", 1)[-1]
            if len(child) == 0 and child.text is not None:
                row[key] = child.text
        row["_raw_xml"] = ET.tostring(element, encoding="unicode")
        letters.append(row)
    if not letters:
        raise ParseError("CODAL XML search response contains no CodalLetterHeaderDto records")
    return letters



def _codal_page_count(payload) -> int | None:
    """Return a positive CODAL total-page count, or None when metadata is unknown."""
    if isinstance(payload, dict):
        value = payload.get("Page", payload.get("page"))
    else:
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8-sig", errors="replace")
        try:
            parsed = json.loads(payload) if isinstance(payload, str) else None
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            value = parsed.get("Page", parsed.get("page"))
        else:
            value = None
            try:
                root = ET.fromstring(payload)
                for element in root.iter():
                    if element.tag.rsplit("}", 1)[-1].lower() == "page" and element.text:
                        value = element.text
                        break
            except (ET.ParseError, TypeError):
                pass
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not number.is_finite() or number < 1 or number != number.to_integral_value():
        return None
    return int(number)


MAX_CODAL_DIVIDEND_PAGES = 50

def parse_codal_dividend_notices(payload) -> list[dict]:
    """Parse CODAL search JSON/XML; retain only dividend-related notice metadata."""
    letters = _codal_letters(payload)
    out, seen = [], set()
    for item in letters:
        if not isinstance(item, dict):
            continue
        title = str(item.get("Title") or "").strip()
        if not title or not any(term in title for term in DIVIDEND_TERMS):
            continue
        tracing = item.get("TracingNo") or item.get("tracingNo")
        if tracing is None:
            continue
        notice_id = str(tracing).strip()
        if not notice_id or notice_id in seen:
            continue
        seen.add(notice_id)
        raw_url = item.get("Url") or item.get("URL") or item.get("url") or ""
        if raw_url.startswith("/"):
            source_url = "https://codal.ir" + raw_url
        elif raw_url.startswith("http"):
            source_url = raw_url
        else:
            source_url = f"https://codal.ir/ReportList.aspx?LetterSerial={notice_id}"
        published = item.get("PublishDateTime") or item.get("publishDateTime") or item.get("PublishDate")
        raw = {"xml": item.get("_raw_xml"), "source_record": {k: v for k, v in item.items() if k != "_raw_xml"}} if item.get("_raw_xml") else item
        excel_url = item.get("ExcelUrl") or item.get("excelUrl")
        out.append({
            "source_notice_id": notice_id, "title": title, "announcement_date": _date(published),
            "assembly_date": None, "ex_date": None, "payment_date": None, "dps": None,
            "source_url": source_url, "excel_url": excel_url,
            "has_excel": str(item.get("HasExcel", "")).lower() == "true" or item.get("HasExcel") is True,
            "approval_status": "unverified",
            "verification_status": "notice_discovered", "revision_of": None, "raw": raw,
        })
    return out


class _TableRows(HTMLParser):
    """Small stdlib-only HTML table reader; preserves row/cell boundaries."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join(" ".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


def _normalise_label(value: str) -> str:
    return to_ascii_digits(value or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").strip()


def _cell_date(value: str) -> str | None:
    match = re.search(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}", to_ascii_digits(value or ""))
    return _date(match.group(0)) if match else None


def _cell_number(value: str) -> Decimal | None:
    text = to_ascii_digits(value or "").replace("٬", "").replace(",", "").replace("،", "")
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return Decimal(match.group(0))
    except InvalidOperation:
        return None


def parse_codal_dividend_report_html(html: str) -> dict:
    """Extract DPS and named meeting/payment dates from explicit CODAL table labels.

    This parser intentionally does not treat EPS as DPS and never calculates Ex-date.
    """
    parser = _TableRows()
    parser.feed(html or "")
    dps = assembly_date = payment_date = None
    evidence = []
    for row in parser.rows:
        cells = [_normalise_label(cell) for cell in row]
        joined = " | ".join(cells)
        if any(label in joined for label in ("سود نقدی هر سهم", "سود تقسیمی هر سهم")):
            for index, cell in enumerate(cells):
                if "سود نقدی هر سهم" in cell or "سود تقسیمی هر سهم" in cell:
                    candidates = cells[index + 1:] + [cell]
                    dps = next((v for v in (_cell_number(x) for x in candidates) if v is not None), None)
                    if dps is not None:
                        evidence.append({"field": "dps", "row": row})
                    break
        if any(label in joined for label in ("زمان جلسه", "تاریخ برگزاری مجمع", "تاریخ تشکیل مجمع")):
            assembly_date = next((v for v in (_cell_date(x) for x in cells) if v), assembly_date)
            if assembly_date:
                evidence.append({"field": "assembly_date", "row": row})
        if any(label in joined for label in ("تاریخ پرداخت سود", "زمان بندی پرداخت سود", "زمان‌بندی پرداخت سود",
                                              "تاریخ شروع پرداخت سود")):
            payment_date = next((v for v in (_cell_date(x) for x in cells) if v), payment_date)
            if payment_date:
                evidence.append({"field": "payment_date", "row": row})
    return {"dps": dps, "assembly_date": assembly_date, "payment_date": payment_date,
            "ex_date": None, "evidence": evidence}


def _excel_url(value: str | None) -> str | None:
    if not value:
        return None
    if value.startswith("/"):
        value = "https://excel.codal.ir" + value
    elif value.startswith("service/"):
        value = "https://excel.codal.ir/" + value
    parsed = urlparse(value)
    return value if parsed.scheme == "https" and parsed.hostname == "excel.codal.ir" else None


def collect_dividend_notices(client: TsetmcClient, repo: Repository, cfg: Config,
                             company: dict, issue) -> dict:
    """Collect CODAL dividend notices across reported pages, preserving partial results.

    Page 1 is refreshed on each invocation so a changed CODAL page count is
    discovered immediately. Other pages use the existing URL-keyed HTTP TTL
    cache, allowing an interrupted run to reuse already fetched pages.
    """
    symbol = company["symbol"]
    ins = company["ins_code"]
    base_params = ("Audited=true&AuditorRef=-1&Category=-1&Childs=true&CompanyState=-1"
                   "&CompanyType=-1&Consolidatable=true&IsNotAudited=false&Length=-1&LetterType=-1"
                   "&Mains=true&NotAudited=true&NotConsolidatable=true&Publisher=false"
                   f"&Subject={quote('سود', safe='')}&Symbol={quote(symbol, safe='')}"
                   "&TracingNo=-1&search=true")

    def page_url(page: int) -> str:
        return f"{CODAL_SEARCH_BASE}?{base_params}&PageNumber={page}"

    def result(status: str, *, records: int = 0, pages_collected: int = 0,
               reported_pages: int | None = None, complete: bool = False,
               partial: bool = False, truncated: bool = False,
               page_failure: str | None = None, parsed_documents: int = 0) -> dict:
        return {
            "status": status, "records": records, "pages_collected": pages_collected,
            "reported_pages": reported_pages, "complete": complete, "partial": partial,
            "truncated": truncated, "page_failure": page_failure,
            "parsed_documents": parsed_documents, "url": page_url(1),
        }

    def set_summary(status: str, records: int, detail: str) -> None:
        # Keep the aggregate separate from page:1; page-level evidence must not
        # be overwritten by the symbol-level coverage outcome.
        repo.set_coverage(ins, "codal_dividend_search", "summary", status, records, detail)

    coverage = repo.get_coverage(ins, "codal_dividend_search")
    previous = coverage.get(("codal_dividend_search", "page:1"))
    # Keep the existing negative-lookup TTL behavior, but never let it mask an
    # explicit force refresh. A page-1 404 is not a successful empty search.
    if previous and not cfg.force_refresh and previous.get("status") == "not_found":
        try:
            updated = dt.datetime.strptime(previous["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            if (dt.datetime.now(dt.timezone.utc) - updated).total_seconds() < cfg.cache_ttl_s:
                set_summary("not_found", previous.get("rows") or 0,
                            "cached page:1 not_found result; force_refresh bypasses this coverage shortcut")
                return result("cached_coverage", records=previous.get("rows") or 0)
        except (TypeError, ValueError):
            pass

    # Clear only the HTTP cache entry for page 1. Its response controls how many
    # pages exist, so serving a stale page-1 count could hide newly added pages.
    # This never touches persisted notices or page-specific coverage history.
    first_url = page_url(1)
    repo.cache_delete(first_url)
    set_summary("running", 0, "CODAL paginated search in progress")

    all_rows: dict[str, dict] = {}
    parsed_documents = 0
    reported_total_pages: int | None = None
    target_pages = 1
    page_count_unknown = False
    page_failure_status = None
    page_results: list[tuple[int, int]] = []

    for page in range(1, MAX_CODAL_DIVIDEND_PAGES + 1):
        url = page_url(page)
        try:
            # CODAL throttles aggressively by source IP; the HTTP client's own
            # throttle is applied in addition to this deliberate page delay.
            getattr(client, "_sleep", lambda _seconds: None)(3.0)
            response = client.get(url, endpoint="codal_dividend_search", expect="text", cache="ttl",
                                  symbol=symbol, ins_code=ins)
            if not response.found:
                page_failure_status = "not_found"
                repo.set_coverage(ins, "codal_dividend_search", f"page:{page}", "not_found", 0,
                                  "CODAL search page returned HTTP 404")
                if page == 1:
                    set_summary("not_found", 0, "page:1 returned HTTP 404; no successful search page")
                    return result("not_found", page_failure="not_found")
                break
            try:
                page_rows = parse_codal_dividend_notices(response.body)
            except ParseError as exc:
                # The generic HTTP layer caches any non-empty text response.
                # A malformed page must be evicted so a later run can retry it.
                repo.cache_delete(url)
                page_failure_status = "unparseable"
                repo.set_coverage(ins, "codal_dividend_search", f"page:{page}", "unparseable", 0,
                                  str(exc)[:200])
                issue("warning", "codal_dividend_search_unparseable", str(exc))
                if page == 1:
                    set_summary("unparseable", 0, f"page:1 could not be parsed: {str(exc)[:180]}")
                    return result("unparseable", page_failure="unparseable")
                break

            if page == 1:
                reported_total_pages = _codal_page_count(response.body)
                if reported_total_pages is None:
                    page_count_unknown = True
                    target_pages = 1
                    issue("warning", "codal_dividend_page_count_unknown",
                          "CODAL page-1 response did not contain a valid positive Page count")
                else:
                    target_pages = min(reported_total_pages, MAX_CODAL_DIVIDEND_PAGES)

            for row in page_rows:
                # A source notice may appear on adjacent pages during CODAL
                # pagination shifts. Keep one deterministic copy per TracingNo.
                all_rows.setdefault(row["source_notice_id"], row)
            page_results.append((page, len(page_rows)))
            detail_pages = reported_total_pages if reported_total_pages is not None else "unknown"
            repo.set_coverage(ins, "codal_dividend_search", f"page:{page}", "ok", len(page_rows),
                              f"page parsed successfully; page_count_reported={detail_pages}")
        except TsetmcError as exc:
            page_failure_status = "failed"
            repo.set_coverage(ins, "codal_dividend_search", f"page:{page}", "failed", 0, str(exc)[:200])
            issue("warning", "codal_dividend_search_failed", str(exc))
            if page == 1:
                set_summary("failed", 0, f"page:1 request failed: {str(exc)[:180]}")
                return result("failed", page_failure="failed")
            break

        if page >= target_pages:
            break

    # Upsert only what was successfully parsed in this invocation. This is
    # intentionally additive: a partial or shorter result never deletes notices.
    count = repo.upsert_dividend_notices(ins, list(all_rows.values()))
    for row in all_rows.values():
        excel_url = _excel_url(row.get("excel_url")) if row.get("has_excel") else None
        if not excel_url:
            continue
        try:
            document = client.get(excel_url, endpoint="codal_dividend_excel", expect="text", cache="ttl",
                                  symbol=symbol, ins_code=ins)
            if not document.found:
                continue
            extracted = parse_codal_dividend_report_html(document.body)
        except (TsetmcError, ParseError) as exc:
            issue("info", "codal_dividend_document_unavailable", str(exc))
            continue
        if not extracted["evidence"]:
            continue
        row.update({key: extracted[key] for key in ("dps", "assembly_date", "payment_date")})
        row["verification_status"] = "source_document_fields_extracted"
        # Extracting fields from the official report does not change the
        # approval state: it stays "unverified" (contract enum) until an
        # explicit verification step assigns verified / rejected /
        # corrected / cancelled. The extraction itself is recorded in
        # verification_status, not in approval_status.
        row["raw"] = {**row["raw"], "excel_url": excel_url, "parsed_evidence": extracted["evidence"]}
        repo.upsert_dividend_notices(ins, [row])
        parsed_documents += 1

    truncated = reported_total_pages is not None and reported_total_pages > MAX_CODAL_DIVIDEND_PAGES
    complete = (reported_total_pages is not None and not page_count_unknown and not truncated
                and len(page_results) == reported_total_pages and page_failure_status is None)
    partial = bool(page_results) and not complete
    if page_failure_status is not None and not page_results:
        summary_status = page_failure_status
    else:
        summary_status = "ok" if complete else "partial"
    detail = (f"pages_collected={len(page_results)}; reported_pages="
              f"{reported_total_pages if reported_total_pages is not None else 'unknown'}; "
              f"page_cap={MAX_CODAL_DIVIDEND_PAGES}; truncated={str(truncated).lower()}; "
              f"page_count_unknown={str(page_count_unknown).lower()}; "
              f"complete={str(complete).lower()}; page_failure={page_failure_status or 'none'}; "
              f"{parsed_documents} report tables yielded explicit DPS/date fields; Ex-date never inferred")
    set_summary(summary_status, count, detail)
    if truncated:
        issue("warning", "codal_dividend_search_truncated",
              f"CODAL reported {reported_total_pages} pages; only the first {MAX_CODAL_DIVIDEND_PAGES} were collected")
    return result(summary_status, records=count, pages_collected=len(page_results),
                  reported_pages=reported_total_pages, complete=complete, partial=partial,
                  truncated=truncated, page_failure=page_failure_status,
                  parsed_documents=parsed_documents)
