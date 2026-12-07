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
            "approval_status": "not_verified",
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
    symbol = company["symbol"]
    ins = company["ins_code"]
    # Reuse a recent search outcome, including a failed/404 outcome, for the cache TTL.
    # This avoids repeating a blocked CODAL request on every local rebuild; force-refresh retries.
    previous = repo.get_coverage(ins, "codal_dividend_search").get(("codal_dividend_search", "page:1"))
    if previous and not cfg.force_refresh:
        try:
            updated = dt.datetime.strptime(previous["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            if (dt.datetime.now(dt.timezone.utc) - updated).total_seconds() < cfg.cache_ttl_s:
                return {"status": "cached_coverage", "records": previous.get("rows") or 0}
        except (TypeError, ValueError):
            pass
    # One bounded first-page search per update. Existing notices are upserted, never deleted.
    url = (f"{CODAL_SEARCH_BASE}?Audited=true&AuditorRef=-1&Category=-1&Childs=true&CompanyState=-1"
           f"&CompanyType=-1&Consolidatable=true&IsNotAudited=false&Length=-1&LetterType=-1"
           f"&Mains=true&NotAudited=true&NotConsolidatable=true&PageNumber=1&Publisher=false"
           f"&Subject={quote('سود', safe='')}&Symbol={quote(symbol, safe='')}&TracingNo=-1&search=true")
    try:
        # CODAL search throttles aggressively by source IP. Keep this dedicated
        # first-party request below the observed request-rate threshold.
        getattr(client, "_sleep", lambda _seconds: None)(3.0)
        response = client.get(url, endpoint="codal_dividend_search", expect="text", cache="ttl",
                              symbol=symbol, ins_code=ins)
        if not response.found:
            repo.set_coverage(ins, "codal_dividend_search", "page:1", "not_found", 0, "CODAL search returned 404")
            return {"status": "not_found", "records": 0}
        rows = parse_codal_dividend_notices(response.body)
    except ParseError as exc:
        repo.set_coverage(ins, "codal_dividend_search", "page:1", "unparseable", 0, str(exc)[:200])
        issue("warning", "codal_dividend_search_unparseable", str(exc))
        return {"status": "unparseable", "records": 0}
    except TsetmcError as exc:
        repo.set_coverage(ins, "codal_dividend_search", "page:1", "failed", 0, str(exc)[:200])
        issue("warning", "codal_dividend_search_failed", str(exc))
        return {"status": "failed", "records": 0}
    count = repo.upsert_dividend_notices(ins, rows)
    parsed_documents = 0
    for row in rows:
        excel_url = _excel_url(row.get("excel_url")) if row.get("has_excel") else None
        if not excel_url:
            continue
        try:
            document = client.get(excel_url, endpoint="codal_dividend_excel", expect="text", cache="ttl",
                                  symbol=symbol, ins_code=ins)
            if not document.found:
                continue
            extracted = parse_codal_dividend_report_html(document.body)
        except TsetmcError as exc:
            issue("info", "codal_dividend_document_unavailable", str(exc))
            continue
        if not extracted["evidence"]:
            continue
        row.update({key: extracted[key] for key in ("dps", "assembly_date", "payment_date")})
        row["verification_status"] = "source_document_fields_extracted"
        if row.get("dps") is not None:
            row["approval_status"] = "assembly_decision_disclosed"
        row["raw"] = {**row["raw"], "excel_url": excel_url, "parsed_evidence": extracted["evidence"]}
        repo.upsert_dividend_notices(ins, [row])
        parsed_documents += 1
    repo.set_coverage(ins, "codal_dividend_search", "page:1", "ok", count,
                      f"first page only; {parsed_documents} report tables yielded explicit DPS/date fields; Ex-date never inferred")
    return {"status": "ok", "records": count, "parsed_documents": parsed_documents, "url": url}
