"""Pure, deterministic per-instrument return and relative-strength calculations."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Iterable

METHOD_VERSION = "instrument-analytics-v1"
DEFAULT_HORIZONS = (21, 63, 126, 252)


def _d(value):
    if value is None or value == "":
        return None
    try:
        value = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return value if value.is_finite() else None


def build_instrument_returns(price_rows: list[dict], *, methodology_version: str = METHOD_VERSION) -> list[dict]:
    """Calculate simple price returns and an index; total return awaits verified cash-event inputs."""
    sessions = sorted((r for r in price_rows if r.get("is_trading_day")), key=lambda r: r["date"])
    out, previous_close, index_level = [], None, Decimal("1000")
    for row in sessions:
        close = _d(row.get("p_closing"))
        valid_close = close is not None and close > 0
        price_return = (close / previous_close - Decimal(1)
                        if valid_close and previous_close is not None and previous_close > 0 else None)
        if not valid_close:
            quality, notes, index_value = "unavailable", "missing_or_nonpositive_close", None
            previous_close = None
        elif previous_close is None or previous_close <= 0:
            quality, notes, index_value = "partial", "base_or_gap_restart_no_previous_close", index_level
        else:
            quality, notes = "complete", "total_return_pending_verified_ex_date_and_event_normalization"
            index_level *= Decimal(1) + price_return
            index_value = index_level
        out.append({
            "ins_code": row["ins_code"], "date": row["date"], "price_close": close,
            "previous_price_close": previous_close, "price_return": price_return,
            "price_return_index": index_value, "cash_dividend_per_share": None,
            "dividend_event_count": 0, "corporate_action_factor": None,
            "total_return": None, "total_return_index": None,
            "quality_status": quality, "quality_notes": notes,
            "methodology_version": methodology_version,
        })
        previous_close = close if valid_close else None
    return out

def build_relative_strength(price_returns: list[dict], benchmark_rows: list[dict], *,
                            horizons: Iterable[int] = DEFAULT_HORIZONS,
                            benchmark_id: str = "market", benchmark_type: str = "market",
                            methodology_version: str = METHOD_VERSION) -> list[dict]:
    """Compute relative compounded performance using only aligned observed sessions."""
    benchmark = {r["date"]: _d(r.get("daily_return")) for r in benchmark_rows}
    sessions = sorted((r for r in price_returns if r.get("price_return") is not None), key=lambda r: r["date"])
    out = []
    for i, row in enumerate(sessions):
        for horizon in horizons:
            window = sessions[i - horizon + 1:i + 1]
            quality, note, ir, br, rs = "complete", None, Decimal(1), Decimal(1), None
            if len(window) != horizon:
                quality, note = "unavailable", "insufficient_instrument_history"
            else:
                aligned = [benchmark.get(x["date"]) for x in window]
                if any(x is None for x in aligned):
                    quality, note = "unavailable", "missing_benchmark_sessions"
                else:
                    for stock_row, bench_ret in zip(window, aligned):
                        stock_ret = _d(stock_row.get("price_return"))
                        if stock_ret is None or Decimal(1) + stock_ret <= 0 or Decimal(1) + bench_ret <= 0:
                            quality, note = "unavailable", "invalid_return_factor"
                            break
                        ir *= Decimal(1) + stock_ret
                        br *= Decimal(1) + bench_ret
                    if quality == "complete":
                        rs = ir / br - Decimal(1)
            out.append({
                "ins_code": row["ins_code"], "date": row["date"], "benchmark_id": benchmark_id,
                "benchmark_type": benchmark_type, "horizon_sessions": horizon,
                "instrument_cumulative_return": ir - 1 if quality == "complete" else None,
                "benchmark_cumulative_return": br - 1 if quality == "complete" else None,
                "relative_strength": rs, "relative_strength_rank": None,
                "observations_count": len(window), "quality_status": quality,
                "quality_notes": note, "methodology_version": methodology_version,
            })
    rank_groups = {}
    for row in out:
        if row["relative_strength"] is not None:
            rank_groups.setdefault((row["date"], row["benchmark_id"], row["horizon_sessions"]), []).append(row)
    for members in rank_groups.values():
        for rank, member in enumerate(sorted(members, key=lambda x: x["relative_strength"], reverse=True), 1):
            member["relative_strength_rank"] = rank
    return out


def build_group_rotation(rs_rows: list[dict], membership_by_instrument_date: dict[tuple[str, str], dict], *,
                         methodology_version: str = METHOD_VERSION) -> list[dict]:
    """Aggregate stock relative-strength diagnostics by point-in-time sector membership."""
    groups = {}
    for row in rs_rows:
        member = membership_by_instrument_date.get((row["ins_code"], row["date"]))
        if not member or not member.get("sector_code") or row.get("relative_strength") is None:
            continue
        key = (row["date"], row["horizon_sessions"], row["benchmark_id"], member["sector_code"])
        groups.setdefault(key, []).append((row, member))
    out = []
    for (date, horizon, benchmark_id, code), members in sorted(groups.items()):
        values = [x[0]["relative_strength"] for x in members]
        names = [m.get("sector_name") for _, m in members if m.get("sector_name")]
        out.append({
            "group_level": "sector", "group_code": code, "group_name": names[0] if names else None,
            "date": date, "horizon_sessions": horizon, "benchmark_id": benchmark_id,
            "relative_strength": sum(values, Decimal(0)) / Decimal(len(values)),
            "rank": None, "rank_change": None, "constituents_expected": None,
            "constituents_with_data": len(members), "coverage_ratio": None,
            "quality_status": "partial",
            "quality_notes": "performance_rotation_only;expected_constituent_denominator_unavailable",
            "methodology_version": methodology_version,
        })
    by_date = {}
    for row in out:
        by_date.setdefault((row["date"], row["horizon_sessions"], row["benchmark_id"]), []).append(row)
    for members in by_date.values():
        for rank, member in enumerate(sorted(members, key=lambda x: x["relative_strength"], reverse=True), 1):
            member["rank"] = rank
    previous = {}
    for row in sorted(out, key=lambda x: (x["horizon_sessions"], x["benchmark_id"], x["group_code"], x["date"])):
        key = (row["horizon_sessions"], row["benchmark_id"], row["group_code"])
        if key in previous:
            row["rank_change"] = previous[key] - row["rank"]
        previous[key] = row["rank"]
    return out
