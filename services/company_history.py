"""Company/date level rollups (company_history sheet) and the reconciliation register."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal
from statistics import median

from services.reconciliation import TotalShares

SHARE_COUNT_TYPES = {"capital_increase", "capital_decrease", "share_count_change",
                     "issued_shares_increase", "issued_shares_decrease"}
TOTAL_COUNT_NOTE = ("TSETMC's public endpoints used here do not expose the company's total shareholder count; "
                    "NULL (not equal to the disclosed count, which only covers published major holders)")


def build_company_daily(ins: str, symbol: str, calendar: list[dt.date], rows: list[dict], share_counts: list[dict],
                        action_records: list[dict], total_count: dict | None = None) -> list[dict]:
    sc = {r["date"]: r for r in share_counts}
    by_date: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("data_available") and r.get("shares") is not None and r["shares"] > 0:
            by_date[r["date"]].append(r)
    acts: dict[str, list[dict]] = defaultdict(list)
    for a in action_records:
        acts[a["effective_date"] or a["date"]].append(a)
    days = sorted({d.isoformat() for d in calendar} | set(by_date))
    out = []
    for iso in days:
        holders = by_date.get(iso, [])
        distinct = {(h["id_scheme"], h["shareholder_id"]) for h in holders}
        pcts = [Decimal(str(h["ownership_percent"])) for h in holders if h.get("ownership_percent") is not None]
        psum = sum(pcts, Decimal(0)) if pcts else None
        s = sc.get(iso)
        total = s["total_shares"] if s and s["data_available"] else None
        if not holders:
            comp = "no_holder_observations"
        elif total is None:
            comp = "holders_only_total_shares_unavailable"
        elif psum is None:
            comp = "reported_percent_unavailable"
        elif psum > Decimal("100.5"):
            comp = "inconsistent_sum_over_100_percent"
        elif psum >= Decimal("99.9"):
            comp = "complete_by_reported_percent"
        else:
            comp = "partial_major_holders_only"
        day_acts = acts.get(iso, [])
        count, note = None, TOTAL_COUNT_NOTE
        if total_count and total_count.get("date") == iso and total_count.get("count"):
            count, note = total_count["count"], f"TSETMC Fund/GetFundInDetail retail+institutional investors (regNo {total_count['reg_no']})"
        out.append(dict(
            ins_code=ins, symbol=symbol, date=iso, total_company_shares=total,
            previous_total_company_shares=s["previous_total_shares"] if s else None,
            total_shares_change=s["total_shares_change"] if s else None,
            total_shares_basis=s["basis"] if s else "unavailable",
            disclosed_shareholder_count=len(distinct), total_shareholder_count=count, total_shareholder_count_note=note,
            disclosed_shares_sum=sum(h["shares"] for h in holders) if holders else None,
            disclosed_ownership_percent_sum=psum,
            corporate_action="+".join(a["action_type"] for a in day_acts) or None,
            corporate_action_date=iso if day_acts else None, data_completeness=comp,
            source="TSETMC (holders: GetShareHolderHistory + Shareholder/{insCode}/{dEven}; issued shares: GetInstrumentHistory)"))
    return out


def build_reconciliation(ins: str, symbol: str, rows: list[dict], daily: list[dict], action_records: list[dict],
                         xref_rows: list[dict], xref_findings: list[dict], candidates: list[dict], feed_structure: str,
                         tolerance: float = 0.05) -> list[dict]:
    items: list[dict] = []

    def add(category, severity, description, **kw):
        items.append(dict(symbol=symbol, category=category, severity=severity, description=description, **kw))

    # 1) total company shares vs the total implied by reported percentages
    by_date: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r.get("shares") and r.get("ownership_percent") and float(r["ownership_percent"]) >= 1.0 and r.get("data_available"):
            by_date[r["date"]].append(r["shares"] / float(r["ownership_percent"]) * 100.0)
    daily_by = {d["date"]: d for d in daily}
    prev_implied = None
    for iso in sorted(by_date):
        implied = median(by_date[iso])
        d = daily_by.get(iso, {})
        total = d.get("total_company_shares")
        if total is None:
            if prev_implied is None or abs(implied - prev_implied) / prev_implied > 0.02:
                add("total_shares", "info", "authoritative total unavailable; total implied by reported percentages "
                    "(NOT authoritative, shown for cross-checking only)", date=iso, value_a=f"{implied:,.0f}")
        elif abs(implied - total) / total > 0.02:
            add("total_shares", "warning", "dated issued shares disagree with the total implied by reported percentages",
                date=iso, value_a=total, value_b=f"{implied:,.0f}")
        prev_implied = implied
    # 2) sum of disclosed holdings
    below = 0
    for d in daily:
        ps = d["disclosed_ownership_percent_sum"]
        if ps is not None and ps > Decimal("100.5"):
            add("disclosed_sum", "error", "sum of reported percentages of distinct identities exceeds 100% "
                "(unlinked duplicate identities or wrong source mixture)", date=d["date"], value_a=ps)
        elif ps is not None and ps < Decimal("99.9"):
            below += 1
    if below:
        add("disclosed_sum", "info", f"{below} date(s) have a disclosed sum below 100%: legitimate incomplete (major-holders-only) disclosure")
    # 3) reported vs calculated percentage
    for r in rows:
        diff = r.get("ownership_diff")
        if diff is not None and abs(float(diff)) > tolerance:
            add("reported_vs_calculated", "warning", "reported and calculated ownership percentages disagree",
                date=r["date"], id_scheme=r["id_scheme"], shareholder_id=r["shareholder_id"],
                value_a=r["ownership_percent"], value_b=r["ownership_percent_calc"])
    # 4) identities
    for f in xref_findings:
        add(f["category"], f["severity"], f["description"], id_scheme=f.get("id_scheme"), shareholder_id=f.get("shareholder_id"))
    for c in candidates:
        add("possible_duplicate_identity", "warning", f"{c['scheme_a']}:{c['id_a']} ~ {c['scheme_b']}:{c['id_b']}: {c['evidence']} (unconfirmed)",
            id_scheme=c["scheme_a"], shareholder_id=c["id_a"])
    for x in xref_rows:
        if x["status"] == "inferred_exact_match":
            add("identity_link", "info", f"record id {x['source_id']} linked to stable id {x['canonical_id']} "
                f"({x['evidence_count']} exact (date, shares, name) match(es), no contradiction)",
                id_scheme=x["source_scheme"], shareholder_id=x["source_id"])
        elif x["status"] == "unlinked_record_id":
            add("identity_link", "info", "record id has no matching stable id (holder not in the current list); "
                "kept as its own identity, no changes computed across different ids",
                id_scheme=x["source_scheme"], shareholder_id=x["source_id"])
    # 5) corporate actions
    for r in rows:
        if r.get("corporate_action") and r.get("shares_change"):
            add("corporate_action_adjustment", "info", f"shares changed {r['shares_change']:+,} in a window containing {r['corporate_action']} "
                f"({r['corporate_action_date']}); observed counts kept unadjusted",
                date=r["date"], id_scheme=r["id_scheme"], shareholder_id=r["shareholder_id"], value_a=r["previous_shares"], value_b=r["shares"])
    for a in action_records:
        if a["verification_status"] and a["verification_status"].startswith("derived"):
            add("corporate_action_adjustment", "warning" if feed_structure not in ("http_404", "failed", "unrecognised") else "info",
                f"{a['action_type']} found only in the dated issued-share series, not in the share-change feed "
                f"(feed: {feed_structure})", date=a["effective_date"], value_a=a["old_total_shares"], value_b=a["new_total_shares"])
    # 6) missing / incomplete observations
    for r in rows:
        if r["change_calculation_status"] == "not_disclosed_on_date":
            add("missing_observation", "info", "holder not disclosed on this date; balance unknown (not zero)",
                date=r["date"], id_scheme=r["id_scheme"], shareholder_id=r["shareholder_id"], value_a=r["previous_shares"])
        elif r["change_calculation_status"] == "spans_gap":
            add("missing_observation", "info", f"change computed across {r['gap_trading_days']} unobserved date(s)",
                date=r["date"], id_scheme=r["id_scheme"], shareholder_id=r["shareholder_id"], value_a=r["previous_shares"], value_b=r["shares"])
    return items
