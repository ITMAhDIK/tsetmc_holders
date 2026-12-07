"""Discover dividend-related CODAL notices without fabricating event economics.

The CODAL search endpoint is the site's first-party search API. This collector stores
notice metadata only. It deliberately does not infer DPS, Ex-date, assembly or payment
dates from titles, TSETMC price adjustments, or unrelated dates in a notice header.
"""
from __future__ import annotations

import datetime as dt
import json
from urllib.parse import quote

from config import Config
from database.repository import Repository
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ParseError, TsetmcError
from utils.numbers import loads_decimal

CODAL_SEARCH_BASE = "https://search.codal.ir/api/search/v2/q"
DIVIDEND_TERMS = ("سود نقدی", "تقسیم سود", "پرداخت سود", "مصوبات مجمع", "تصمیمات مجمع")


def _date(value):
    if not value:
        return None
    text = str(value).strip()
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        try:
            return dt.date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return None


def parse_codal_dividend_notices(payload) -> list[dict]:
    """Parse CODAL search JSON; only title-matched notices are considered candidates."""
    if not isinstance(payload, dict) or not isinstance(payload.get("Letters"), list):
        raise ParseError("CODAL search: expected JSON object with Letters array")
    out, seen = [], set()
    for item in payload["Letters"]:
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
        out.append({
            "source_notice_id": notice_id, "title": title, "announcement_date": _date(published),
            "assembly_date": None, "ex_date": None, "payment_date": None, "dps": None,
            "source_url": source_url, "approval_status": "not_verified",
            "verification_status": "notice_discovered", "revision_of": None, "raw": item,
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
    url = (f"{CODAL_SEARCH_BASE}?Audited=true&AuditorRef=-1&Category=0&Childs=false&CompanyState=0"
           f"&CompanyType=0&Consolidatable=true&IsNotAudited=true&Length=100&LetterType=-1"
           f"&Mains=true&NotAudited=true&NotConsolidatable=true&PageNumber=1&Publisher=false"
           f"&Symbol={quote(symbol, safe='')}&TracingNo=-1&search=true")
    try:
        response = client.get(url, endpoint="codal_dividend_search", cache="ttl",
                              symbol=symbol, ins_code=ins)
        if not response.found:
            repo.set_coverage(ins, "codal_dividend_search", "page:1", "not_found", 0, "CODAL search returned 404")
            return {"status": "not_found", "records": 0}
        payload = loads_decimal(response.body)
        rows = parse_codal_dividend_notices(payload)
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
