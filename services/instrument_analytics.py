from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from typing import Iterable

METHOD_VERSION = "instrument-analytics-v1"
DEFAULT_HORIZONS = (21, 63, 126, 252)


def _d(value):
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def build_instrument_returns(price_rows: list[dict], *, methodology_version: str = METHOD_VERSION) -> list[dict]:
    """Build deterministic per-instrument price returns from stored source prices.

    Only executed trading sessions participate. Missing/zero closes break the chain:
    no forward-fill and no artificial zero return. TR remains NULL until verified
    dividend/corporate-action events are explicitly provided by a future validated
    event-normalization layer. This is intentional, not a silent price-only fallback.
    """
    sessions = sorted((r for r in price_rows if r.get("is_trading_day")), key=lambda r: r["date"])
    out = []
    previous = None
    index_level = Decimal("1000")
    index_available = False
    for row in sessions:
        close = _d(row.get("p_closing"))
        price_return = None
        price_index = None
        quality = "complete"
        notes = []
        if close is None or close <= 0:
            quality = "unavailable"
            notes.append("missing_or_nonpositive_close")
            previous = None
            index_available = False
        elif previous is None:
            quality = "partial"
            notes.append("base_or_gap_restart_no_previous_close")
            index_level = Decimal("1000")
            index_available = False
        else:
            previous_close = _d(previous.get("p_closing"))
            if previous_close is None or previous_close <= 0:
                quality = "unavailable"
                notes.append("invalid_previous_close")
                index_available = False
            else:
                price_return = close / previous_close - Decimal(1)
                if index_available:
                    index_level *= (Decimal(1) + price_return)
                    price_index = index_level
                else:
                    quality = "partial"
                    notes.append("index_chain_restarted_after_gap")
        out.append({
            "ins_code": row["ins_code"], "date": row["date"],
            "price_close": close,
            "previous_price_close": _d(previous.get("p_closing")) if previous else None,
            "price_return": price_return,
            "price_return_index": price_index,
            "cash_dividend_per_share": None, "dividend_event_count": 0,
            "corporate_action_factor": None,
            "total_return": None, "total_return_index": None,
            "quality_status": quality,
            "quality_notes": ";".join(notes) if notes else "price_only;verified_total_return_events_not_normalized",
            "methodology_version": methodology_version,
        })
        if close is not None and close > 0:
            if previous is None:
                index_available = True
                index_level = Decimal("1000")
            elif price_return is not None:
                if price_index is not None:
                    index_available = True
                elif not notes:
                    index_available = True
        previous = row if close is not None and close > 0 else None
    return out


def build_relative_strength(price_returns: list[dict], benchmark_rows: list[dict], *,
                            horizons: Iterable[int] = DEFAULT_HORIZONS,
                            benchmark_id: str = "market", benchmark_type: str = "market",
                            methodology_version: str = METHOD_VERSION) -> list[dict]:
    """Build RS only when both instrument and benchmark have full horizon coverage."""
    by_date = {r["date"]: r for r in benchmark_rows if r.get("is_trading_day", True)}
    sessions = sorted((r for r in price_returns if r.get("price_return") is not None), key=lambda r: r["date"])
    out = []
    for i, row in enumerate(sessions):
        ins = row.get("ins_code")
        for horizon in horizons:
            window = sessions[max(0, i - horizon + 1):i + 1]
            if len(window) != horizon:
                out.append(_rs_row(ins, row["date"], benchmark_id, benchmark_type, horizon, methodology_version,
                                   None, None, None, len(window), "unavailable", "insufficient_instrument_history"))
                continue
            benchmark_window = [by_date.get(x["date"]) for x in window]
            if any(x is None or _d(x.get("daily_return")) is None for x in benchmark_window):
                out.append(_rs_row(ins, row["date"], benchmark_id, benchmark_type, horizon, methodology_version,
                                   None, None, None, len(window), "unavailable", "missing_benchmark_sessions"))
                continue
            ins_cum = Decimal(1)
            bench_cum = Decimal(1)
            valid = True
            for x, b in zip(window, benchmark_window):
                ir, br = _d(x.get("price_return")), _d(b.get("daily_return"))
                if ir is None or br is None or Decimal(1) + ir <= 0 or Decimal(1) + br <= 0:
                    valid = False
                    break
                ins_cum *= Decimal(1) + ir
                bench_cum *= Decimal(1) + br
            if not valid or bench_cum == 0:
                rs, quality, note = None, "unavailable", "invalid_return_factor"
            else:
                rs = ins_cum / bench_cum - Decimal(1)
                quality, note = "complete", None
            out.append(_rs_row(ins, row["date"], benchmark_id, benchmark_type, horizon,
                               methodology_version, ins_cum - 1 if valid else None,
                               bench_cum - 1 if valid else None, rs, len(window), quality, note))
    # Daily cross-sectional rank is a separate field: ranking only within each date/benchmark/horizon.
    groups = {}
    for row in out:
        if row["relative_strength"] is not None:
            groups.setdefault((row["date"], row["benchmark_id"], row["horizon_sessions"]), []).append(row)
    for rows in groups.values():
        for rank, item in enumerate(sorted(rows, key=lambda x: x["relative_strength"], reverse=True), 1):
            item["relative_strength_rank"] = rank
    return out


def _rs_row(ins, date, benchmark_id, benchmark_type, horizon, version, ins_ret, bench_ret, rs, n, quality, notes):
    return {
        "ins_code": ins, "date": date, "benchmark_id": benchmark_id, "benchmark_type": benchmark_type,
        "horizon_sessions": horizon, "instrument_cumulative_return": ins_ret,
        "benchmark_cumulative_return": bench_ret, "relative_strength": rs,
        "relative_strength_rank": None, "observations_count": n, "quality_status": quality,
        "quality_notes": notes, "methodology_version": version,
    }


def build_group_rotation(rs_rows: list[dict], membership_by_instrument_date: dict[tuple[str, str], dict],
                         *, methodology_version: str = METHOD_VERSION) -> list[dict]:
    """Aggregate performance RS by point-in-time group membership; never imply cash flow."""
    grouped = {}
    for row in rs_rows:
        member = membership_by_instrument_date.get((row["ins_code"], row["date"]))
        if not member or not member.get("sector_code") or row.get("relative_strength") is None:
            continue
        key = (row["date"], row["horizon_sessions"], row["benchmark_id"], member["sector_code"])
        grouped.setdefault(key, []).append((row, member))
    out = []
    by_rank = {}
    for (date, horizon, benchmark_id, code), members in sorted(grouped.items()):
        vals = [x[0]["relative_strength"] for x in members]
        mean_rs = sum(vals, Decimal(0)) / Decimal(len(vals))
        names = [m.get("sector_name") for _, m in members if m.get("sector_name")]
        out.append({
            "group_level": "sector", "group_code": code, "group_name": names[0] if names else None,
            "date": date, "horizon_sessions": horizon, "benchmark_id": benchmark_id,
            "relative_strength": mean_rs, "rank": None, "rank_change": None,
            "constituents_with_data": len(members), "constituents_expected": None,
            "coverage_ratio": None, "quality_status": "partial",
            "quality_notes": "performance_rotation_only;expected_constituent_denominator_unavailable",
            "methodology_version": methodology_version,
        })
    daily = {}
    for row in out:
        daily.setdefault((row["date"], row["horizon_sessions"], row["benchmark_id"]), []).append(row)
    for rows in daily.values():
        for rank, item in enumerate(sorted(rows, key=lambda x: x["relative_strength"], reverse=True), 1):
            item["rank"] = rank
    # rank change only where the previous date for same group/horizon/benchmark is available
    prior = {}
    for row in sorted(out, key=lambda x: (x["horizon_sessions"], x["benchmark_id"], x["group_code"], x["date"])):
        k = (row["horizon_sessions"], row["benchmark_id"], row["group_code"])
        if k in prior:
            row["rank_change"] = prior[k] - row["rank"]
        prior[k] = row["rank"]
    return out
