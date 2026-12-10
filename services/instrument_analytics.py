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


def build_instrument_returns(
    price_rows: list[dict],
    adjusted_price_rows: list[dict] | None = None,
    *,
    methodology_version: str = METHOD_VERSION,
) -> list[dict]:
    """Calculate raw price and adjusted total returns without dividend double counting."""
    sessions = sorted((r for r in price_rows if r.get("is_trading_day")), key=lambda r: r["date"])
    adjusted = {r["date"]: _d(r.get("close")) for r in (adjusted_price_rows or [])}
    out, previous_close, previous_adjusted = [], None, None
    price_level = total_level = Decimal("1000")
    for row in sessions:
        close = _d(row.get("p_closing"))
        valid_close = close is not None and close > 0
        price_return = close / previous_close - Decimal(1) if valid_close and previous_close else None
        adjusted_close = adjusted.get(row["date"])
        valid_adjusted = adjusted_close is not None and adjusted_close > 0
        total_return = adjusted_close / previous_adjusted - Decimal(1) if valid_adjusted and previous_adjusted else None
        price_index = total_index = None
        notes = []
        if valid_close:
            if previous_close is None:
                price_level = Decimal("1000")
                price_index = price_level
                notes.append("price_index_base_or_gap_restart")
            else:
                price_level *= Decimal(1) + price_return
                price_index = price_level
        else:
            notes.append("raw_close_missing")
        if valid_adjusted:
            if previous_adjusted is None:
                total_level = Decimal("1000")
                total_index = total_level
                notes.append("adjusted_index_base_or_gap_restart")
            else:
                total_level *= Decimal(1) + total_return
                total_index = total_level
        else:
            notes.append("adjusted_close_missing_or_not_collected")
        quality = "complete" if total_return is not None else ("partial" if valid_adjusted else "unavailable")
        out.append({
            "ins_code": row["ins_code"], "date": row["date"], "price_close": close,
            "previous_price_close": previous_close, "price_return": price_return,
            "price_return_index": price_index, "adjusted_close": adjusted_close,
            "cash_dividend_per_share": None, "dividend_event_count": 0,
            "corporate_action_factor": None, "total_return": total_return,
            "total_return_index": total_index, "total_return_source": "brsapi_candlestick_type_3_adjusted",
            "quality_status": quality, "quality_notes": ";".join(notes),
            "methodology_version": methodology_version,
        })
        previous_close = close if valid_close else None
        previous_adjusted = adjusted_close if valid_adjusted else None
    return out

def build_relative_strength(price_returns: list[dict], benchmark_rows: list[dict], *,
                            horizons: Iterable[int] = DEFAULT_HORIZONS,
                            benchmark_id: str = "market", benchmark_type: str = "market",
                            methodology_version: str = METHOD_VERSION,
                            return_basis: str = "raw_price_vs_official_index",
                            return_field: str = "price_return") -> list[dict]:
    """Compute compounded relative performance with no gap-bridging or forward-fill."""
    benchmark = {r["date"]: _d(r.get("daily_return")) for r in benchmark_rows}
    sessions = sorted(price_returns, key=lambda r: r["date"])
    out = []
    for i, row in enumerate(sessions):
        for horizon in horizons:
            window = sessions[i - horizon + 1:i + 1]
            quality, note, ir, br, rs = "complete", None, Decimal(1), Decimal(1), None
            if len(window) != horizon:
                quality, note = "unavailable", "insufficient_instrument_history"
            else:
                stock_returns = [_d(x.get(return_field)) for x in window]
                if any(x is None for x in stock_returns):
                    quality, note = "unavailable", "missing_instrument_return_sessions"
                else:
                    aligned = [benchmark.get(x["date"]) for x in window]
                    if any(x is None for x in aligned):
                        quality, note = "unavailable", "missing_benchmark_sessions"
                    else:
                        for stock_ret, bench_ret in zip(stock_returns, aligned):
                            if Decimal(1) + stock_ret <= 0 or Decimal(1) + bench_ret <= 0:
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
                "return_basis": return_basis,
            })
    rank_groups = {}
    for row in out:
        if row["relative_strength"] is not None:
            rank_groups.setdefault((row["date"], row["benchmark_id"], row["horizon_sessions"]), []).append(row)
    for members in rank_groups.values():
        for rank, member in enumerate(sorted(members, key=lambda x: x["relative_strength"], reverse=True), 1):
            member["relative_strength_rank"] = rank
    return out


def build_group_rotation(
    rs_rows: list[dict],
    membership_by_instrument_date: dict[tuple[str, str], dict],
    return_by_instrument_date: dict[tuple[str, str], dict] | None = None,
    flow_by_instrument_date: dict[tuple[str, str], dict] | None = None,
    cap_by_instrument_date: dict[tuple[str, str], Decimal] | None = None,
    *,
    methodology_version: str = METHOD_VERSION,
) -> list[dict]:
    """Build point-in-time sector/subsector rotation diagnostics.

    Performance and flow are distinct signals. Constituents are only those with a
    membership observation/effective interval on that date; no missing members are
    inferred and no expected-universe coverage is fabricated.
    """
    return_by_instrument_date = return_by_instrument_date or {}
    flow_by_instrument_date = flow_by_instrument_date or {}
    cap_by_instrument_date = cap_by_instrument_date or {}
    groups = {}
    for row in rs_rows:
        ins, day = row["ins_code"], row["date"]
        member = membership_by_instrument_date.get((ins, day))
        rs_value = _d(row.get("relative_strength"))
        if not member or rs_value is None:
            continue
        for level, code_field, name_field in (
            ("sector", "sector_code", "sector_name"),
            ("subsector", "subsector_code", "subsector_name"),
        ):
            code = member.get(code_field)
            if not code:
                continue
            key = (level, str(code), day, row["horizon_sessions"], row["benchmark_id"])
            group = groups.setdefault(key, {
                "rs": [], "returns": [], "flows": [], "caps": [], "names": [],
                "members": set(),
            })
            group["members"].add(ins)
            group["rs"].append(rs_value)
            if member.get(name_field):
                group["names"].append(member[name_field])
            daily = return_by_instrument_date.get((ins, day), {})
            daily_return = _d(daily.get("total_return"))
            if daily_return is not None:
                group["returns"].append((ins, daily_return))
                cap = _d(cap_by_instrument_date.get((ins, day)))
                if cap is not None and cap > 0:
                    group["caps"].append((ins, daily_return, cap))
            flow = flow_by_instrument_date.get((ins, day))
            if flow is not None:
                group["flows"].append(flow)

    out = []
    for (level, code, day, horizon, benchmark_id), group in sorted(groups.items()):
        rs_values = group["rs"]
        ret_values = [v for _, v in group["returns"]]
        equal_return = sum(ret_values, Decimal(0)) / Decimal(len(ret_values)) if ret_values else None
        cap_return = None
        if group["caps"] and len(group["caps"]) == len(group["returns"]):
            cap_total = sum((cap for _, _, cap in group["caps"]), Decimal(0))
            if cap_total > 0:
                cap_return = sum((ret * cap for _, ret, cap in group["caps"]), Decimal(0)) / cap_total
        flows = group["flows"]
        individual = [ _d(r.get("net_individual_flow_value")) for r in flows
                       if _d(r.get("net_individual_flow_value")) is not None ]
        legal = [ _d(r.get("net_legal_flow_value")) for r in flows
                  if _d(r.get("net_legal_flow_value")) is not None ]
        changes = [v for _, v in group["returns"]]
        advances = sum(1 for v in changes if v > 0)
        declines = sum(1 for v in changes if v < 0)
        flats = sum(1 for v in changes if v == 0)
        names = group["names"]
        member_count = len(group["members"])
        flow_ratio = Decimal(len(flows)) / Decimal(member_count) if member_count else None
        notes = [
            "performance_rotation_not_a_capital_flow_proxy",
            "membership_is_point_in_time_observation_only",
            "expected_constituent_universe_not_verified",
        ]
        if len(flows) < member_count:
            notes.append("investor_flow_coverage_partial")
        if len(group["returns"]) < member_count:
            notes.append("adjusted_return_coverage_partial")
        out.append({
            "group_level": level, "group_code": code, "group_name": names[0] if names else None,
            "date": day, "horizon_sessions": horizon, "benchmark_id": benchmark_id,
            "relative_strength": sum(rs_values, Decimal(0)) / Decimal(len(rs_values)),
            "group_total_return": equal_return, "cap_weighted_return": cap_return,
            "net_individual_flow_value": sum(individual, Decimal(0)) if individual else None,
            "net_legal_flow_value": sum(legal, Decimal(0)) if legal else None,
            "flow_coverage_ratio": flow_ratio,
            "advance_count": advances, "decline_count": declines, "flat_count": flats,
            "rank": None, "rank_change": None, "constituents_expected": None,
            "constituents_with_data": member_count, "coverage_ratio": None,
            "rotation_state": None, "quality_status": "partial",
            "quality_notes": ";".join(notes), "methodology_version": methodology_version,
        })

    daily_groups = {}
    for row in out:
        daily_groups.setdefault((row["group_level"], row["date"], row["horizon_sessions"],
                                 row["benchmark_id"]), []).append(row)
    for members in daily_groups.values():
        ordered = sorted(members, key=lambda r: r["relative_strength"], reverse=True)
        for rank, member in enumerate(ordered, 1):
            member["rank"] = rank

    previous = {}
    for row in sorted(out, key=lambda r: (
        r["group_level"], r["group_code"], r["horizon_sessions"], r["benchmark_id"], r["date"]
    )):
        key = (row["group_level"], row["group_code"], row["horizon_sessions"], row["benchmark_id"])
        if key in previous:
            row["rank_change"] = previous[key] - row["rank"]
        previous[key] = row["rank"]
        rs = row["relative_strength"]
        flow_net = None
        if row["net_individual_flow_value"] is not None or row["net_legal_flow_value"] is not None:
            flow_net = (row["net_individual_flow_value"] or Decimal(0)) + (row["net_legal_flow_value"] or Decimal(0))
        if rs > 0 and flow_net is not None and flow_net > 0:
            state = "leading_positive_flow"
        elif rs > 0 and flow_net is not None and flow_net < 0:
            state = "leading_negative_flow"
        elif rs < 0 and flow_net is not None and flow_net > 0:
            state = "lagging_positive_flow"
        elif rs < 0 and flow_net is not None and flow_net < 0:
            state = "lagging_negative_flow"
        elif row["rank_change"] is not None and row["rank_change"] > 0:
            state = "improving_relative_strength"
        elif row["rank_change"] is not None and row["rank_change"] < 0:
            state = "weakening_relative_strength"
        else:
            state = "neutral_or_flow_unavailable"
        row["rotation_state"] = state
    return out
