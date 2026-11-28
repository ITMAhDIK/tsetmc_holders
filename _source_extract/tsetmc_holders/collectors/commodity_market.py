"""Incremental collector for the IME physical commodity market.

IME trade statistics are kept separate from TSETMC listed-instrument and
shareholder data. The main physical market and IME submarket (fari=true) are
stored as distinct streams and must never be summed together.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Iterable

from database.market_segments import MarketSegmentsRepository
from providers.exchanges import ExchangeHTTPClient, ExchangePayloadError
from utils.dates import to_jalali_str


class CommodityCollectorError(RuntimeError):
    pass


def _stable_key(row: dict) -> str:
    for field in ("xTalarReportPK", "arzehPk", "arzehPK", "id", "ID"):
        value = row.get(field)
        if value not in (None, "", 0, "0"):
            return str(value)
    encoded = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _text(row: dict, *fields: str):
    for field in fields:
        if field in row and row[field] is not None:
            return str(row[field])
    return None


def normalize_ime_row(row: dict) -> dict:
    """Preserve provider numeric strings exactly; units are not converted."""
    return {
        "record_key": _stable_key(row),
        "symbol": _text(row, "Symbol", "symbol"),
        "goods_name": _text(row, "GoodsName", "goodsName"),
        "producer_name": _text(row, "ProducerName", "producerName"),
        "supplier_name": _text(row, "ArzehKonandeh", "SupplierName", "supplierName"),
        "hall": _text(row, "Talar", "talar"),
        "contract_type": _text(row, "ContractType", "contractType"),
        "settlement": _text(row, "Tasvieh", "tasvieh"),
        "delivery_date": _text(row, "DeliveryDate", "deliveryDate"),
        "unit": _text(row, "Unit", "unit"),
        "currency": _text(row, "Currency", "currency"),
        "price": _text(row, "Price", "price"),
        "min_price": _text(row, "MinPrice", "minPrice"),
        "max_price": _text(row, "MaxPrice", "maxPrice"),
        "base_price": _text(row, "ArzeBasePrice", "arzeBasePrice"),
        "offered_volume": _text(row, "arze", "Arze"),
        "demand_volume": _text(row, "taghaza", "Taghaza"),
        "traded_volume": _text(row, "Quantity", "quantity"),
        # IME labels this field as thousand Rial. Keep its source unit explicit.
        "total_price_thousand_rial": _text(row, "TotalPrice", "totalPrice"),
        "category": _text(row, "Category", "category"),
        "raw": row,
    }


def _days(start_date: date, end_date: date) -> Iterable[date]:
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    cursor = start_date
    while cursor <= end_date:
        yield cursor
        cursor += timedelta(days=1)


class CommodityMarketCollector:
    def __init__(self, repository: MarketSegmentsRepository, client: ExchangeHTTPClient):
        self.repository = repository
        self.client = client

    def collect_day(self, day: date, *, include_submarket: bool = True,
                    force: bool = False) -> dict:
        day_key = day.isoformat()
        jalali = to_jalali_str(day)
        summary = {"date": day_key, "main_rows": 0, "submarket_rows": 0,
                   "skipped": 0, "pending": 0}
        is_current_day = day_key == date.today().isoformat()
        streams = (("main", False), ("submarket", True)) if include_submarket else (("main", False),)
        for segment, fari in streams:
            dataset = f"trades_{segment}"
            if not force and self.repository.checkpoint_done("ime", dataset, day_key):
                summary["skipped"] += 1
                continue
            self.repository.mark_checkpoint("ime", dataset, day_key, "running")
            body = {
                "Language": 8,
                "fari": fari,
                # Despite the parameter names, the provider requires Jalali dates.
                "GregorianFromDate": jalali,
                "GregorianToDate": jalali,
                "MainCat": 0,
                "Cat": 0,
                "SubCat": 0,
                "Producer": 0,
            }
            try:
                rows = self.client.post_ime("GetAmareMoamelatList", body)
                normalized = [normalize_ime_row(row) for row in rows]
                # A non-empty response is the provider's current complete
                # snapshot for this day/segment: replace atomically so removed
                # source records do not remain stale. An empty response never
                # deletes existing records.
                written = self.repository.upsert_ime_records(
                    day_key, segment, normalized, replace=bool(normalized)
                )
                if is_current_day:
                    # The exchange can publish intraday/partial data or an
                    # empty response before the session is final. Keep the
                    # checkpoint pending so the next daemon cycle re-fetches
                    # this date; only a historical date is final.
                    status = "running"
                    detail = "current_day_provisional; will be refreshed on the next cycle"
                    summary["pending"] += 1
                else:
                    status = "completed"
                    detail = ("valid_empty_response; existing rows retained" if not rows else None)
                self.repository.mark_checkpoint(
                    "ime", dataset, day_key, status,
                    row_count=len(rows), page_count=1, detail=detail,
                )
                summary[f"{segment}_rows"] = written
            except Exception as exc:
                self.repository.mark_checkpoint(
                    "ime", dataset, day_key, "failed", detail=f"{type(exc).__name__}: {exc}",
                )
                raise CommodityCollectorError(
                    f"IME {segment} stream failed for {day_key}: {exc}"
                ) from exc
        return summary

    def collect_range(self, start_date: date, end_date: date, *,
                      include_submarket: bool = True, force: bool = False) -> dict:
        result = {
            "exchange": "ime", "from_date": start_date.isoformat(), "to_date": end_date.isoformat(),
            "days": 0, "skipped_days": 0, "pending_streams": 0,
            "main_rows": 0, "submarket_rows": 0, "failed": [],
        }
        for day in _days(start_date, end_date):
            try:
                row = self.collect_day(day, include_submarket=include_submarket, force=force)
            except Exception as exc:
                result["failed"].append({"date": day.isoformat(), "error": f"{type(exc).__name__}: {exc}"})
                continue
            result["days"] += 1
            result["skipped_days"] += row["skipped"] // (2 if include_submarket else 1)
            result["pending_streams"] += row["pending"]
            result["main_rows"] += row["main_rows"]
            result["submarket_rows"] += row["submarket_rows"]
        return result
