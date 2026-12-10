"""Strict response parsers for BrsApi.ir market data."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from utils.dates import parse_user_date
from utils.text import to_ascii_digits


class BrsApiParseError(ValueError):
    pass


def decimal_value(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def integer_value(value: Any) -> int | None:
    value = decimal_value(value)
    if value is None or value != value.to_integral_value():
        return None
    return int(value)


def gregorian_date(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BrsApiParseError(f"missing or invalid date: {value!r}")
    try:
        return parse_user_date(to_ascii_digits(value.strip())).isoformat()
    except (ValueError, OverflowError) as exc:
        raise BrsApiParseError(f"invalid date: {value!r}") from exc


def single_symbol(payload: Any) -> dict:
    if isinstance(payload, list):
        if len(payload) != 1 or not isinstance(payload[0], dict):
            raise BrsApiParseError("Symbol.php: expected one symbol object")
        row = payload[0]
    elif isinstance(payload, dict):
        row = payload
    else:
        raise BrsApiParseError("Symbol.php: expected object or one-row array")
    symbol = row.get("l18")
    if not isinstance(symbol, str) or not symbol.strip():
        raise BrsApiParseError("Symbol.php: missing l18")
    ins = integer_value(row.get("id"))
    observed = gregorian_date(str(row["date"])) if row.get("date") else None
    return {
        "symbol": symbol.strip(),
        "ins_code": str(ins) if ins is not None else None,
        "name": row.get("l30"),
        "cisin": row.get("isin"),
        "market": row.get("m"),
        "board": row.get("m_board"),
        "sector_code": str(row.get("cs_id")) if row.get("cs_id") is not None else None,
        "sector_name": row.get("cs"),
        "subsector_code": str(row.get("cs_sub_id")) if row.get("cs_sub_id") is not None else None,
        "subsector_name": row.get("cs_sub"),
        "observed_date": observed,
        "raw": row,
    }


def adjusted_candles(payload: Any) -> list[dict]:
    if not isinstance(payload, dict) or str(payload.get("type")) != "3":
        raise BrsApiParseError("Candlestick.php: expected object with type=3")
    rows = payload.get("candle_daily_adjusted")
    if not isinstance(rows, list):
        raise BrsApiParseError("Candlestick.php: missing candle_daily_adjusted list")
    out, seen = [], set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise BrsApiParseError(f"Candlestick.php row {index} is not an object")
        day = gregorian_date(row.get("date"))
        if day in seen:
            raise BrsApiParseError(f"Candlestick.php has duplicate date {day}")
        seen.add(day)
        close = decimal_value(row.get("close"))
        if close is None or close <= 0:
            continue
        out.append({
            "date": day, "open": decimal_value(row.get("open")),
            "high": decimal_value(row.get("high")), "low": decimal_value(row.get("low")),
            "close": close, "volume": integer_value(row.get("volume")), "raw": row,
        })
    return sorted(out, key=lambda row: row["date"])


FLOW_FIELDS = (
    "Buy_CountI", "Buy_CountN", "Sell_CountI", "Sell_CountN",
    "Buy_I_Volume", "Buy_N_Volume", "Sell_I_Volume", "Sell_N_Volume",
    "Buy_I_Value", "Buy_N_Value", "Sell_I_Value", "Sell_N_Value",
)


def investor_flows(payload: Any) -> list[dict]:
    rows = payload.get("history") or payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise BrsApiParseError("History.php type=1: expected array")
    out, seen = [], set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise BrsApiParseError(f"History.php row {index} is not an object")
        day = gregorian_date(row.get("date"))
        if day in seen:
            raise BrsApiParseError(f"History.php duplicate date {day}")
        seen.add(day)
        values = {field: integer_value(row.get(field)) for field in FLOW_FIELDS}
        if not any(values.get(field) is not None for field in
                   ("Buy_I_Value", "Buy_N_Value", "Sell_I_Value", "Sell_N_Value")):
            raise BrsApiParseError(f"History.php row {day} lacks value fields")
        values["date"] = day
        values["net_individual_flow_value"] = (
            (values.get("Buy_I_Value") or 0) - (values.get("Sell_I_Value") or 0)
        )
        values["net_legal_flow_value"] = (
            (values.get("Buy_N_Value") or 0) - (values.get("Sell_N_Value") or 0)
        )
        values["net_individual_flow_volume"] = (
            (values.get("Buy_I_Volume") or 0) - (values.get("Sell_I_Volume") or 0)
        )
        values["net_legal_flow_volume"] = (
            (values.get("Buy_N_Volume") or 0) - (values.get("Sell_N_Volume") or 0)
        )
        values["raw"] = row
        out.append(values)
    return sorted(out, key=lambda row: row["date"])


def index_snapshots(payload: Any, kind: int) -> list[dict]:
    if isinstance(payload, dict):
        rows = payload.get("indices") or payload.get("index") or [payload]
    else:
        rows = payload
    if not isinstance(rows, list):
        raise BrsApiParseError("Index.php: expected object or array")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        out.append({
            "index_type": kind, "date": gregorian_date(row["date"]) if row.get("date") else None,
            "time": row.get("time"), "name": row.get("name"), "state": row.get("state"),
            "index_value": decimal_value(row.get("index")),
            "index_change": decimal_value(row.get("index_change")),
            "index_change_percent": decimal_value(row.get("index_change_percent")),
            "index_equal_weight": decimal_value(row.get("index_equalWeight")),
            "index_equal_weight_change": decimal_value(row.get("index_equalWeight_change")),
            "market_value": decimal_value(row.get("mv")), "market_value_main": decimal_value(row.get("mv_main")),
            "market_value_base": decimal_value(row.get("mv_base")),
            "trades_count": integer_value(row.get("tno")), "volume": integer_value(row.get("tvol")),
            "value": integer_value(row.get("tval")), "raw": row,
        })
    return out


def tsetmc_index_history(payload: Any, index_code: str) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("indexB2"), list):
        raise BrsApiParseError("TSETMC index history: expected indexB2 list")
    out, seen = [], set()
    for index, row in enumerate(payload["indexB2"]):
        if not isinstance(row, dict):
            raise BrsApiParseError(f"indexB2 row {index} is not an object")
        raw_day = row.get("dEven")
        if raw_day is None:
            raise BrsApiParseError(f"indexB2 row {index} has no dEven")
        try:
            day = gregorian_date(str(raw_day))
        except BrsApiParseError:
            # TSETMC dEven is Gregorian YYYYMMDD, so parse as integer date explicitly.
            value = str(raw_day)
            if len(value) != 8 or not value.isdigit():
                raise
            day = f"{value[:4]}-{value[4:6]}-{value[6:8]}"
            from datetime import date
            date.fromisoformat(day)
        if day in seen:
            raise BrsApiParseError(f"indexB2 has duplicate date {day}")
        seen.add(day)
        close = decimal_value(row.get("xNivInuClMresIbs"))
        if close is None or close <= 0:
            continue
        out.append({
            "index_code": index_code, "date": day, "index_close": close,
            "index_low": decimal_value(row.get("xNivInuPbMresIbs")),
            "index_high": decimal_value(row.get("xNivInuPhMresIbs")),
            "raw": row,
        })
    return sorted(out, key=lambda row: row["date"])
