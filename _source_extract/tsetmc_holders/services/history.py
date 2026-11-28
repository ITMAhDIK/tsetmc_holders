"""Historical reconstruction: observations -> daily holdings rows with changes.

Principles
----------
* missing != zero.  A holder that is absent on a date is NEVER given 0 shares.  When a
  holder drops out of a snapshot list a ``removed`` row is emitted with shares = NULL.
* No interpolation / carry-forward.  Gaps are reported (``gap_trading_days``).
* Capital events are flagged as ``corporate_action``; the change is kept as observed
  (we do not guess how much of it was "organic").
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Callable

from config import Config
from services.reconciliation import TotalShares, ownership_percent
from services.valuation import market_value, select_price
from utils.dates import to_jalali_str
from utils.numbers import pct_change

SOURCE_PRIORITY = {"api_history": 0, "legacy_history": 1, "snapshot": 2}
Issue = Callable[..., None]


@dataclass(frozen=True)
class Observation:
    date: dt.date
    shares: int
    source: str                    # api_history | legacy_history | snapshot
    source_endpoint: str
    source_url: str
    retrieved_at: str
    percent: Decimal | None = None
    change_code: int | None = None
    change_amount: Decimal | None = None
    alt_sources: tuple[str, ...] = ()
    raw_id: int | None = None          # the id this very observation carried in its source
    raw_scheme: str | None = None


@dataclass(frozen=True)
class CorpAction:
    date: dt.date
    action_type: str               # capital_increase | capital_decrease
    old_total: int | None
    new_total: int | None
    ratio: Decimal | None


def derive_corporate_actions(changes) -> list[CorpAction]:
    out = []
    for c in sorted(changes, key=lambda c: c.date):
        if c.old_shares and c.new_shares and c.new_shares != c.old_shares:
            ratio = Decimal(c.new_shares) / Decimal(c.old_shares)
            out.append(CorpAction(c.date, "capital_increase" if c.new_shares > c.old_shares else "capital_decrease",
                                  c.old_shares, c.new_shares, ratio))
        elif c.new_shares is not None and c.old_shares is None:
            out.append(CorpAction(c.date, "share_count_change", None, c.new_shares, None))
    return out


def dedupe_observations(observations: list[Observation], issue: Issue) -> list[Observation]:
    """One canonical observation per date.

    * same source twice in the SAME response (same url) -> duplicate_record / duplicate_conflict
    * same fact repeated by overlapping snapshot responses -> silently merged
    * different sources disagree -> keep best-priority source, report source_conflict
    """
    by_date: dict[dt.date, list[Observation]] = defaultdict(list)
    for o in observations:
        by_date[o.date].append(o)
    result = []
    for day in sorted(by_date):
        per_source: dict[str, Observation] = {}
        for o in by_date[day]:
            first = per_source.get(o.source)
            if first is None:
                per_source[o.source] = o
                continue
            if first.shares != o.shares:
                issue("error", "duplicate_conflict",
                      f"{o.source}: {first.shares} vs {o.shares} on {day}", date=day.isoformat())
            elif first.source_url == o.source_url:
                issue("info", "duplicate_record", f"{o.source} returned {day} twice in one response", date=day.isoformat())
        ordered = sorted(per_source.values(), key=lambda o: SOURCE_PRIORITY.get(o.source, 9))
        best = ordered[0]
        for other in ordered[1:]:
            if other.shares != best.shares:
                issue("warning", "source_conflict",
                      f"{best.source}={best.shares} vs {other.source}={other.shares} on {day}; kept {best.source}",
                      date=day.isoformat())
        alts = tuple(o.source for o in ordered[1:])
        result.append(replace(best, alt_sources=alts) if alts else best)
    return result


def compute_removed_markers(presence: dict[dt.date, set], obs_dates: dict, snapshot_dates: list[dt.date]):
    """For each holder key: (date_b, date_a) where it was listed on snapshot date a but is absent
    on the next snapshot date b AND no other source has an observation on b."""
    markers: dict = defaultdict(list)
    ordered = sorted(set(snapshot_dates))
    for a, b in zip(ordered, ordered[1:]):
        for key in presence.get(a, ()):
            if key not in presence.get(b, set()) and b not in obs_dates.get(key, set()):
                markers[key].append((b, a))
    return markers


def _actions_between(actions: list[CorpAction], d0: dt.date, d1: dt.date) -> list[CorpAction]:
    return [a for a in actions if d0 < a.date <= d1]


@dataclass
class BuildContext:
    ins_code: str
    symbol: str
    cfg: Config
    prices: dict[str, dict]                  # iso date -> trading_days row
    trading_days: list[dt.date]              # observation calendar (price-list dates + dates with holder rows)
    actions: list[CorpAction]
    total_shares: TotalShares
    retrieved_at: str = ""
    _index: dict = field(default_factory=dict, init=False)
    _priced: list = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self._index = {d: i for i, d in enumerate(sorted(set(self.trading_days)))}
        self._priced = sorted(iso for iso, r in self.prices.items()
                              if r.get("is_trading_day") and select_price(r, self.cfg.price_field) is not None)

    def gap(self, d0: dt.date, d1: dt.date) -> int | None:
        if d0 in self._index and d1 in self._index:
            return self._index[d1] - self._index[d0] - 1
        return None

    def prev_close(self, day: dt.date) -> tuple[Decimal | None, str | None]:
        """Official price of the last priced day strictly before ``day`` (explicitly separate from ``price``)."""
        import bisect
        i = bisect.bisect_left(self._priced, day.isoformat())
        if i == 0:
            return None, None
        iso = self._priced[i - 1]
        return select_price(self.prices[iso], self.cfg.price_field), iso


def _valuation(day_row: dict | None, price) -> str:
    """ok = official closing price of a day with trades.  On a day WITHOUT trades TSETMC still publishes
    pClosing (the reference/base price, 10000 for a new fund); it is the source's figure for that exact
    date, so it is used but labelled, never presented as a traded price."""
    if price is not None:
        return "ok" if day_row and day_row.get("is_trading_day") else "reference_price_no_trade_on_date"
    if day_row is None:
        return "no_price_record_for_date"
    return "no_usable_price"


def build_holder_rows(ctx: BuildContext, scheme: str, sid: int, observations: list[Observation],
                      removed: list[tuple[dt.date, dt.date]], issue: Issue,
                      identity_status: str = "source_id") -> list[dict]:
    cfg = ctx.cfg
    timeline = [(o.date, 1, "obs", o) for o in observations] + [(b, 0, "removed", a) for b, a in removed]
    timeline.sort(key=lambda t: (t[0], t[1]))
    rows: list[dict] = []
    prev: Observation | None = None
    last_known: Observation | None = None
    absent = False

    for day, _, kind, payload in timeline:
        iso = day.isoformat()
        day_row = ctx.prices.get(iso)
        price = select_price(day_row, cfg.price_field)
        notes: list[str] = []
        flags: list[str] = []
        if day_row is None:
            notes.append("no price record for this date")
        elif not day_row["is_trading_day"]:
            notes.append("exchange day without any trade in this instrument: the price is TSETMC's published reference price, not a traded price")
        elif price is None:
            notes.append(f"no usable {cfg.price_field} on this date")
        total, basis = ctx.total_shares.on(day)
        pc, pcd = ctx.prev_close(day)

        base = dict(ins_code=ctx.ins_code, symbol=ctx.symbol, id_scheme=scheme, shareholder_id=sid, date=iso,
                    jalali_date=to_jalali_str(day), price=price, price_field=cfg.price_field if price is not None else None,
                    price_date=iso if price is not None else None, valuation_status=_valuation(day_row, price),
                    is_exchange_day=int(day_row is not None), prev_close_price=pc, prev_close_date=pcd,
                    total_company_shares=total, total_shares_basis=basis, corporate_action=None,
                    corporate_action_date=None, corporate_action_ratio=None, source="TSETMC",
                    retrieved_at=ctx.retrieved_at, identity_status=identity_status)

        if kind == "removed":
            last_seen = payload
            rows.append({**base, "shares": None, "market_value": None, "ownership_percent": None,
                         "ownership_percent_calc": None, "ownership_diff": None,
                         "previous_date": last_seen.isoformat(),
                         "previous_shares": last_known.shares if last_known else None,
                         "previous_total_company_shares": ctx.total_shares.on(last_seen)[0],
                         "shares_change": None, "shares_change_percent": None, "gap_trading_days": None,
                         "change_type": "unknown", "change_calculation_status": "not_disclosed_on_date",
                         "entry_status": None, "valuation_status": "shares_unavailable",
                         "source_change_code": None, "source_change_amount": None, "anomaly_flags": "", "data_available": 0,
                         "raw_source_id": None, "raw_id_scheme": None,
                         "note": (f"not disclosed on this date (last listed {last_seen}); this is NOT zero shares and NOT a sale - "
                                  "the holder may be below the disclosure threshold or the list may be incomplete"),
                         "source_endpoint": "Shareholder/{insCode}/{dEven}", "source_url": None})
            absent = True
            continue

        o: Observation = payload
        shares = o.shares
        calc = ownership_percent(shares, total)
        diff = (calc - o.percent) if (calc is not None and o.percent is not None) else None
        row = {**base, "shares": shares, "market_value": market_value(shares, price),
               "ownership_percent": o.percent, "ownership_percent_calc": calc, "ownership_diff": diff,
               "source_change_code": o.change_code, "source_change_amount": o.change_amount,
               "data_available": 1, "source": "TSETMC", "source_endpoint": o.source_endpoint, "source_url": o.source_url,
               "retrieved_at": o.retrieved_at or ctx.retrieved_at, "raw_source_id": o.raw_id, "raw_id_scheme": o.raw_scheme,
               "entry_status": None, "previous_total_company_shares": None}

        if prev is None or absent:
            row.update(change_type="new", previous_date=None, previous_shares=None, shares_change=None,
                       shares_change_percent=None, gap_trading_days=None)
            if prev is None:
                row.update(change_calculation_status="first_observation_no_previous", entry_status="first_observed_unconfirmed")
                notes.append("first observation in the data returned by TSETMC; the actual entry date cannot be established")
            else:
                row.update(change_calculation_status="previous_unknown_after_not_disclosed",
                           entry_status="reappeared_after_not_disclosed")
                notes.append(f"listed again after not being disclosed (last known {last_known.shares} on {last_known.date}); "
                             "previous state unknown, not zero")
        else:
            change = shares - prev.shares
            gap = ctx.gap(prev.date, day)
            ctype = "increase" if change > 0 else "decrease" if change < 0 else "unchanged"
            status = ("consecutive_observations" if gap == 0 else "spans_gap" if gap else "gap_unknown_date_outside_calendar")
            row.update(change_type=ctype, previous_date=prev.date.isoformat(), previous_shares=prev.shares,
                       shares_change=change, shares_change_percent=pct_change(shares, prev.shares), gap_trading_days=gap,
                       change_calculation_status=status, previous_total_company_shares=ctx.total_shares.on(prev.date)[0])
            if prev.shares == 0:
                row["change_calculation_status"] = "previous_balance_zero_percent_undefined"
            if gap:
                notes.append(f"{gap} calendar day(s) without an observation between {prev.date} and {day}; change spans the gap")
            acts = _actions_between(ctx.actions, prev.date, day)
            if acts:
                row["corporate_action"] = "+".join(a.action_type for a in acts)
                row["corporate_action_date"] = acts[0].date.isoformat()
                ratios = [a.ratio for a in acts if a.ratio]
                if ratios:
                    r = Decimal(1)
                    for x in ratios:
                        r *= x
                    row["corporate_action_ratio"] = r
                notes.append("share count changed in the same window as a change of the issued shares/units; do not read as a trade")
            if prev.shares > 0 and shares > 0:
                ratio = shares / prev.shares
                if ratio >= cfg.anomaly_ratio or ratio <= 1 / cfg.anomaly_ratio:
                    flags.append("large_change_with_corporate_action" if acts else "suspicious_jump")
                    if not acts:
                        issue("warning", "suspicious_jump", f"shares {prev.shares} -> {shares} (x{ratio:.2f}) with no capital event",
                              date=iso, scheme=scheme, sid=sid)
        if o.alt_sources:
            notes.append("also reported by: " + ",".join(o.alt_sources))
        if shares == 0:
            flags.append("source_reports_zero_shares")
        row["anomaly_flags"] = ",".join(flags)
        row["note"] = "; ".join(notes)
        rows.append(row)
        prev = last_known = o
        absent = False

    lo, hi = cfg.from_date, cfg.to_date
    return [r for r in rows if (lo is None or r["date"] >= lo.isoformat()) and (hi is None or r["date"] <= hi.isoformat())]
