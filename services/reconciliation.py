"""Company total shares over time, ownership % and source-vs-calculated reconciliation."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal
from statistics import median
from typing import Callable

from providers.tsetmc.models import ShareChange


class TotalShares:
    """Issued shares AS OF a date.

    Source priority (never today's count blindly applied to the past):
      1. ``points``: dated observations from Instrument/GetInstrumentHistory (exact date only);
      2. capital events from the share-change feed (old/new counts, event applies from its date);
      3. otherwise unavailable.
    """

    def __init__(self, changes: list[ShareChange], current_total: int | None, feed_ok: bool = True,
                 points: dict[dt.date, tuple[int | None, str]] | None = None):
        self.events = sorted((c for c in changes if c.new_shares is not None), key=lambda c: c.date)
        self.current_total = current_total      # informational only - never used as a historical denominator
        self.feed_ok = feed_ok
        self.points = dict(points or {})

    def on(self, day: dt.date) -> tuple[int | None, str]:
        if self.points:
            if day in self.points:
                return self.points[day]
            return None, "unavailable"
        if not self.feed_ok or not self.events:
            return None, "unavailable"
        applicable = [e for e in self.events if e.date <= day]
        if applicable:
            return applicable[-1].new_shares, "share_change_events"
        first = self.events[0]
        if first.old_shares:
            return first.old_shares, "share_change_events"
        return None, "unavailable"


def ownership_percent(shares: int | None, total: int | None) -> Decimal | None:
    if shares is None or not total:
        return None
    return Decimal(shares) / Decimal(total) * Decimal(100)


Issue = Callable[..., None]


def check_percent_range(rows: list[dict], issue: Issue) -> None:
    for r in rows:
        p = r.get("ownership_percent")
        if p is not None and (p < 0 or p > 100):
            issue("error", "impossible_ownership_percent", f"source ownership_percent={p}", date=r["date"])


def check_percent_sum(rows: list[dict], issue: Issue, tol: float = 0.5) -> None:
    """Sum of source percentages per date must not exceed 100 (double counting => unlinked ids)."""
    by_date: dict[str, Decimal] = defaultdict(Decimal)
    for r in rows:
        if r.get("ownership_percent") is not None:
            by_date[r["date"]] += Decimal(str(r["ownership_percent"]))
    for d, total in sorted(by_date.items()):
        if total > Decimal(100) + Decimal(str(tol)):
            issue("warning", "ownership_sum_exceeds_100",
                  f"sum of listed holders = {total}% (same holder under two id schemes?)", date=d)


def check_implied_total_shares(rows: list[dict], changes: list[ShareChange], issue: Issue,
                               rel_tol: float = 0.02) -> None:
    """Corporate-action reconciliation: shares/percent implies the company total.  A jump in the
    implied total with no capital event in between means an event is missing from the feed."""
    by_date: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r.get("shares") and r.get("ownership_percent") and float(r["ownership_percent"]) >= 1.0:
            by_date[r["date"]].append(r["shares"] / float(r["ownership_percent"]) * 100.0)
    dates = sorted(by_date)
    ev_dates = sorted(c.date.isoformat() for c in changes)
    for a, b in zip(dates, dates[1:]):
        ta, tb = median(by_date[a]), median(by_date[b])
        if ta and abs(tb - ta) / ta > rel_tol and not any(a < e <= b for e in ev_dates):
            issue("warning", "unexplained_total_shares_change",
                  f"implied total shares {ta:,.0f} -> {tb:,.0f} between {a} and {b} without a capital event in the feed",
                  date=b)


def find_link_candidates(series: dict, names: dict, min_overlap: int = 2) -> list[tuple]:
    """Suspected duplicates across id schemes (same normalised name AND identical shares on
    >= min_overlap shared dates).  Returned for human review - NEVER merged automatically.
    Masked natural persons ("شخص حقیقی") are skipped: the label carries no information."""
    from utils.text import INDIVIDUAL_NAME
    keys = sorted(series)
    out = []
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if a.scheme == b.scheme:
                continue
            na, nb = names.get(a), names.get(b)
            if not na or na != nb or na == INDIVIDUAL_NAME:
                continue
            common = [d for d in series[a] if d in series[b] and series[a][d] == series[b][d]]
            if len(common) >= min_overlap:
                out.append((a, b, f"same normalised name and identical shares on {len(common)} dates"))
    return out
