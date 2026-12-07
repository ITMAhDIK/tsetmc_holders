"""Discover dividend-related CODAL notices without fabricating event economics.

The CODAL search endpoint is the site's first-party search API. This collector stores
notice metadata only. It deliberately does not infer DPS, Ex-date, assembly or payment
dates from titles, TSETMC price adjustments, or unrelated dates in a notice header.
"""
from __future__ import annotations

import datetime as dt
import json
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
        raw = {"xml": item.get("_raw_xml")} if item.get("_raw_xml") else item
        out.append({
            "source_notice_id": notice_id, "title": title, "announcement_date": _date(published),
            "assembly_date": None, "ex_date": None, "payment_date": None, "dps": None,
            "source_url": source_url, "approval_status": "not_verified",
            "verification_status": "notice_discovered", "revision_of": None, "raw": raw,
        })
    return out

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
    repo.set_coverage(ins, "codal_dividend_search", "page:1", "ok", count,
                      "first page only; notice metadata; DPS/Ex-date not parsed or inferred")
    return {"status": "ok", "records": count, "url": url}
