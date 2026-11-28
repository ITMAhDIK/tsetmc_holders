"""Incremental collector for the Iran Energy Exchange physical and power markets."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date, timedelta
from typing import Iterable

from database.market_segments import MarketSegmentsRepository
from providers.exchanges import ExchangeHTTPClient
from utils.dates import to_jalali_str


ENDPOINTS = {
    "physical": "PhysicalMarket/GetTradesStatistics",
    "power": "PowerMarket/GetPowerTradesStatistics",
}
OFFER_ENDPOINTS = {
    "physical": ("PhysicalMarket/GetPhysicalMarketOffersAuction", 50),
    "power": ("PowerMarket/GetPowerMarketAuctionAnnouncements", 10),
}


class EnergyCollectorError(RuntimeError):
    pass


def _stable_key(row: dict) -> str:
    for field in ("auctionIdn", "auctionIDN", "auctionId", "id"):
        value = row.get(field)
        if value not in (None, "", 0, "0"):
            return str(value)
    encoded = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _meta(response: dict) -> dict:
    value = response.get("pagedMetaData")
    if isinstance(value, list):
        return value[0] if value and isinstance(value[0], dict) else {}
    return value if isinstance(value, dict) else {}


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return None


def _has_next(response: dict, page: int, page_size: int, row_count: int) -> bool:
    meta = _meta(response)
    flag = _as_bool(meta.get("hasNext"))
    if flag is not None:
        return flag
    total = meta.get("totalCount")
    try:
        total = int(str(total).replace(",", "")) if total is not None else None
    except (TypeError, ValueError):
        total = None
    if total is not None:
        return page * page_size < total
    # Last-resort fallback for payloads without pagination metadata.
    return row_count == page_size


def _walk_pages(client: ExchangeHTTPClient, endpoint: str, *, page_size: int,
                from_date: str | None = None, to_date: str | None = None,
                max_pages: int = 100, first_page_only: bool = False):
    if max_pages < 1 or page_size < 1:
        raise ValueError("page_size and max_pages must be positive")
    rows = []
    seen_page_signatures = set()
    for page in range(1, max_pages + 1):
        response = client.get_energy_page(
            endpoint, page_number=page, page_size=page_size,
            from_date=from_date, to_date=to_date,
        )
        page_rows = response["results"]
        signature = hashlib.sha256(
            json.dumps(page_rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        if page_rows and signature in seen_page_signatures:
            raise EnergyCollectorError(f"provider repeated a result page at {endpoint} page {page}")
        if page_rows:
            seen_page_signatures.add(signature)
        rows.extend(page_rows)
        # The PowerMarket announcements endpoint is an archive of thousands
        # of past auctions, newest first. The offers view intentionally takes
        # only page 1 as a current/recent announcement snapshot; it must not
        # walk the entire archive just to rebuild today's offers.
        if first_page_only or not _has_next(response, page, page_size, len(page_rows)):
            return rows, page
    raise EnergyCollectorError(f"pagination exceeded safety cap {max_pages} for {endpoint}")


def _dated_days(start_date: date, end_date: date) -> Iterable[date]:
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    cursor = start_date
    while cursor <= end_date:
        yield cursor
        cursor += timedelta(days=1)


class EnergyMarketCollector:
    def __init__(self, repository: MarketSegmentsRepository, client: ExchangeHTTPClient,
                 *, page_size: int = 1000, offer_page_cap: int = 100, max_pages: int = 100):
        if page_size < 1 or offer_page_cap < 1 or max_pages < 1:
            raise ValueError("page sizes and page cap must be positive")
        self.repository = repository
        self.client = client
        self.page_size = page_size
        self.offer_page_cap = offer_page_cap
        self.max_pages = max_pages

    def collect_trade_day(self, day: date, *, force: bool = False) -> dict:
        day_key = day.isoformat()
        jalali = to_jalali_str(day)
        summary = {"date": day_key, "physical_rows": 0, "power_rows": 0,
                   "skipped": 0, "pages": 0, "pending": 0}
        is_current_day = day_key == date.today().isoformat()
        for market, endpoint in ENDPOINTS.items():
            dataset = f"trades_{market}"
            if not force and self.repository.checkpoint_done("energy", dataset, day_key):
                summary["skipped"] += 1
                continue
            self.repository.mark_checkpoint("energy", dataset, day_key, "running")
            try:
                rows, pages = _walk_pages(
                    self.client, endpoint, page_size=self.page_size,
                    from_date=jalali, to_date=jalali, max_pages=self.max_pages,
                )
                normalized = []
                for row in rows:
                    normalized.append({**row, "record_key": _stable_key(row), "raw": row})
                # Replace a daily stream atomically when the API returns rows;
                # this also removes records no longer in the provider snapshot.
                # An empty response never deletes already stored trades.
                written = self.repository.upsert_energy_trades(
                    day_key, market, normalized, replace=bool(normalized)
                )
                if is_current_day:
                    status = "running"
                    detail = "current_day_provisional; will be refreshed on the next cycle"
                    summary["pending"] += 1
                else:
                    status = "completed"
                    detail = "valid_empty_response; existing rows retained" if not rows else None
                self.repository.mark_checkpoint(
                    "energy", dataset, day_key, status,
                    row_count=len(rows), page_count=pages, detail=detail,
                )
                summary[f"{market}_rows"] = written
                summary["pages"] += pages
            except Exception as exc:
                self.repository.mark_checkpoint(
                    "energy", dataset, day_key, "failed",
                    detail=f"{type(exc).__name__}: {exc}",
                )
                raise EnergyCollectorError(
                    f"Energy Exchange {market} trades failed for {day_key}: {exc}"
                ) from exc
        return summary

    def collect_offers(self, snapshot_date: date, *, force: bool = False) -> dict:
        snapshot_key = snapshot_date.isoformat()
        summary = {"snapshot_date": snapshot_key, "physical_offers": 0,
                   "power_offers": 0, "skipped": 0, "pending": 0}
        is_current_snapshot = snapshot_key == date.today().isoformat()
        for market, (endpoint, page_size) in OFFER_ENDPOINTS.items():
            dataset = f"offers_{market}"
            if not force and self.repository.checkpoint_done("energy", dataset, snapshot_key):
                summary["skipped"] += 1
                continue
            self.repository.mark_checkpoint("energy", dataset, snapshot_key, "running")
            try:
                rows, pages = _walk_pages(
                    self.client, endpoint, page_size=page_size, max_pages=self.offer_page_cap,
                    first_page_only=True,
                )
                # Current offer lists are rolling snapshots. Do not clear
                # an existing snapshot on an empty response before publication.
                written = (self.repository.replace_energy_offers(snapshot_key, market, rows)
                           if rows else 0)
                if is_current_snapshot:
                    status = "running"
                    detail = "current_offer_snapshot_provisional; will be refreshed"
                    summary["pending"] += 1
                else:
                    status = "completed"
                    detail = "valid_empty_snapshot; existing rows retained" if not rows else None
                self.repository.mark_checkpoint(
                    "energy", dataset, snapshot_key, status,
                    row_count=written, page_count=pages, detail=detail,
                )
                summary[f"{market}_offers"] = written
            except Exception as exc:
                self.repository.mark_checkpoint(
                    "energy", dataset, snapshot_key, "failed",
                    detail=f"{type(exc).__name__}: {exc}",
                )
                raise EnergyCollectorError(
                    f"Energy Exchange {market} offers failed for {snapshot_key}: {exc}"
                ) from exc
        return summary

    def collect_range(self, start_date: date, end_date: date, *,
                      force: bool = False, include_offers: bool = True,
                      offer_snapshot_date: date | None = None) -> dict:
        result = {
            "exchange": "energy", "from_date": start_date.isoformat(), "to_date": end_date.isoformat(),
            "days": 0, "skipped_days": 0, "pending_streams": 0,
            "physical_rows": 0, "power_rows": 0,
            "pages": 0, "failed": [], "offers": None,
        }
        for day in _dated_days(start_date, end_date):
            try:
                row = self.collect_trade_day(day, force=force)
            except Exception as exc:
                result["failed"].append({"date": day.isoformat(), "dataset": "trades",
                                         "error": f"{type(exc).__name__}: {exc}"})
                continue
            result["days"] += 1
            result["skipped_days"] += row["skipped"] // 2
            result["pending_streams"] += row["pending"]
            result["physical_rows"] += row["physical_rows"]
            result["power_rows"] += row["power_rows"]
            result["pages"] += row["pages"]
        if include_offers:
            snapshot = offer_snapshot_date or date.today()
            try:
                result["offers"] = self.collect_offers(snapshot, force=force)
                result["pending_streams"] += result["offers"]["pending"]
            except Exception as exc:
                result["failed"].append({"date": snapshot.isoformat(), "dataset": "offers",
                                         "error": f"{type(exc).__name__}: {exc}"})
        return result
