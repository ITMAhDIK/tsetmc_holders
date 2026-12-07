"""Pure parsers: raw TSETMC payloads -> typed records.

Rules
-----
* Wrapper keys are checked; a missing key raises ParseError (structure change
  must be loud, never "zero rows").
* Row-level problems are returned in ``Parsed.bad`` - never silently dropped.
* Shareholder ids are copied verbatim.  Nothing here derives an id from a name.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from providers.tsetmc.models import (
    DailyPrice, DatedShares, FundDetail, FundStat, HolderCompany, HolderRow, InstrumentInfo,
    InstrumentRef, LegacyHolderData, LegacyTradeDay, OtherHolding, ParseError, Parsed,
    PriceAdjustment, ShareChange,
)
from utils.dates import deven_to_date
from utils.numbers import to_decimal, to_int_exact


def _list(obj: Any, key: str, endpoint: str) -> list:
    if not isinstance(obj, dict) or key not in obj:
        keys = sorted(obj) if isinstance(obj, dict) else type(obj).__name__
        raise ParseError(f"{endpoint}: expected key {key!r}, got {keys}")
    val = obj[key]
    if val is None:
        return []
    if not isinstance(val, list):
        raise ParseError(f"{endpoint}: key {key!r} is not a list")
    return val


def _ins_code(v: Any) -> str | None:
    i = to_int_exact(v)
    return str(i) if i is not None else None


def _ci(d: dict, name: str) -> Any:
    """Case-insensitive field lookup (for endpoints whose casing we have not seen)."""
    low = name.lower()
    for k, v in d.items():
        if k.lower() == low:
            return v
    return None


# --------------------------------------------------------------------- instruments
def parse_search(obj: Any) -> list[InstrumentRef]:
    out = []
    for d in _list(obj, "instrumentSearch", "instrument_search"):
        code = _ins_code(d.get("insCode"))
        if code:
            out.append(InstrumentRef(code, d.get("lVal18AFC"), d.get("lVal30"),
                                     d.get("cIsin"), to_int_exact(d.get("zTitad"))))
    return out


def parse_market_watch(obj: Any) -> list[InstrumentRef]:
    out = []
    for d in _list(obj, "marketwatch", "market_watch"):
        code = _ins_code(d.get("insCode"))
        if code:
            out.append(InstrumentRef(code, d.get("lva"), d.get("lvc"), d.get("insID"),
                                     flow=d.get("flow")))
    return out


def parse_identity(obj: Any) -> InstrumentRef:
    if not isinstance(obj, dict) or not isinstance(obj.get("instrumentIdentity"), dict):
        raise ParseError("instrument_identity: expected object 'instrumentIdentity'")
    d = obj["instrumentIdentity"]
    return InstrumentRef(_ins_code(d.get("insCode")) or "", d.get("lVal18AFC"),
                         d.get("lVal30"), d.get("cIsin"), to_int_exact(d.get("zTitad")))


# --------------------------------------------------------------------- prices
def parse_daily_prices(obj: Any) -> Parsed:
    items, bad = [], []
    for i, d in enumerate(_list(obj, "closingPriceDaily", "closing_price_daily_list")):
        try:
            day = deven_to_date(d.get("dEven"))
        except ValueError as e:
            bad.append((i, str(e), d))
            continue
        if day is None:
            bad.append((i, "dEven missing/0", d))
            continue
        items.append(DailyPrice(
            date=day, p_closing=to_decimal(d.get("pClosing")), p_last=to_decimal(d.get("pDrCotVal")),
            p_first=to_decimal(d.get("priceFirst")), p_min=to_decimal(d.get("priceMin")),
            p_max=to_decimal(d.get("priceMax")), p_yesterday=to_decimal(d.get("priceYesterday")),
            trades=to_int_exact(d.get("zTotTran")), volume=to_decimal(d.get("qTotTran5J")),
            value=to_decimal(d.get("qTotCap"))))
    return Parsed(items, bad)


def parse_price_adjustments(obj: Any) -> Parsed:
    items, bad = [], []
    for i, d in enumerate(_list(obj, "priceAdjust", "price_adjust_list")):
        try:
            day = deven_to_date(d.get("dEven"))
        except ValueError as e:
            bad.append((i, str(e), d))
            continue
        if day is None:
            bad.append((i, "dEven missing/0", d))
            continue
        items.append(PriceAdjustment(day, to_decimal(d.get("pClosing")),
                                     to_decimal(d.get("pClosingNotAdjusted")),
                                     d.get("corporateTypeCode"), d))
    return Parsed(items, bad)


def parse_share_changes(obj: Any) -> Parsed:
    """Capital events.  The REST wrapper key was NOT seen in a recorded sample, so the first
    list-valued key is accepted and DEven/NumberOfShareOld/NumberOfShareNew are read
    case-insensitively.  Anything that is not clearly "a list of events" or "an explicitly
    empty/null known wrapper" raises ParseError - an unrecognised structure is never reported
    as "zero events"."""
    rows = None
    structure = "list"
    known = ("instrumentShareChange", "shareChange", "instrumentShareChangeList")
    if isinstance(obj, dict):
        for key in known:
            if isinstance(obj.get(key), list):
                rows = obj[key]
                break
            if key in obj and obj[key] is None:
                rows, structure = [], "null_wrapper"
                break
        if rows is None:
            lists = [v for v in obj.values() if isinstance(v, list)]
            if len(lists) == 1:
                rows = lists[0]
    elif isinstance(obj, list):
        rows = obj
    if rows is None:
        raise ParseError(f"instrument_share_change: unrecognised structure "
                         f"{sorted(obj) if isinstance(obj, dict) else type(obj).__name__}")
    if not rows and structure == "list":
        structure = "empty_list"
    items, bad = [], []
    for i, d in enumerate(rows):
        try:
            day = deven_to_date(_ci(d, "dEven"))
        except ValueError as e:
            bad.append((i, str(e), d))
            continue
        old, new = to_int_exact(_ci(d, "numberOfShareOld")), to_int_exact(_ci(d, "numberOfShareNew"))
        if day is None or (old is None and new is None):
            bad.append((i, "missing date or share counts", d))
            continue
        items.append(ShareChange(day, old, new))
    return Parsed(items, bad, structure)


def parse_instrument_info(obj: Any) -> InstrumentInfo:
    if not isinstance(obj, dict) or not isinstance(obj.get("instrumentInfo"), dict):
        raise ParseError("instrument_info: expected object 'instrumentInfo'")
    d = obj["instrumentInfo"]
    zt, units = to_int_exact(d.get("zTitad")), to_int_exact(d.get("etfIssuedUnit"))
    # BUG-006: deven_to_date raises ValueError on a malformed etfUnitDeven,
    # which is not a TsetmcError, so it escaped collect_instrument_info's
    # "warning and continue" handler and failed the whole symbol.  Convert
    # it to ParseError (a TsetmcError) here, so the collector warns and
    # returns None while the pipeline continues with the other stages.
    try:
        etf_units_date = deven_to_date(d.get("etfUnitDeven"))
    except ValueError as e:
        raise ParseError(f"instrument_info: malformed etfUnitDeven: {d.get('etfUnitDeven')!r}") from e
    return InstrumentInfo(
        ins_code=_ins_code(d.get("insCode")) or "", symbol=d.get("lVal18AFC"), name=d.get("lVal30"),
        cisin=d.get("cIsin"), issued_shares=zt if zt else None, etf_issued_units=units if units else None,
        etf_units_date=etf_units_date, nav=to_decimal(d.get("nav")) or None,
        flow_title=_ci(d, "flowTitle"), cgr_val_cot=_ci(d, "cgrValCot"),
        cgr_val_cot_title=_ci(d, "cgrValCotTitle"))


def parse_instrument_history(obj: Any) -> DatedShares:
    if not isinstance(obj, dict) or not isinstance(obj.get("instrumentHistory"), dict):
        raise ParseError(f"instrument_history: expected object 'instrumentHistory', got "
                         f"{sorted(obj) if isinstance(obj, dict) else type(obj).__name__}")
    d = obj["instrumentHistory"]
    zt = to_int_exact(d.get("zTitad"))
    return DatedShares(d.get("cIsin"), zt if zt else None)


def _iso_date(v: Any) -> dt.date | None:
    if not v:
        return None
    # BUG-006: fromisoformat raises ValueError on a non-ISO date, which is
    # not a TsetmcError, so it escaped collect_fund's "warning and continue"
    # handler and failed the whole symbol.  Convert it to ParseError (a
    # TsetmcError) here, so the collector warns and returns None while the
    # pipeline continues, and previously stored fund rows are preserved.
    # This is stage-level degradation: FundDetail has no Parsed.bad list,
    # so a malformed date must not be silently dropped row by row.
    try:
        return dt.datetime.fromisoformat(str(v)).date()
    except ValueError as e:
        raise ParseError(f"fund: malformed ISO date: {v!r}") from e


def parse_fund_detail(obj: Any) -> FundDetail:
    if not isinstance(obj, dict) or not isinstance(obj.get("fund"), dict):
        raise ParseError("fund_in_detail: expected object 'fund'")
    f = obj["fund"]
    stats = []
    for s_ in f.get("stats") or []:
        day = _iso_date(s_.get("recordDate"))
        if day:
            stats.append(FundStat(day, to_decimal(s_.get("navSub")), to_decimal(s_.get("navRed")),
                                  to_decimal(s_.get("navStat")), to_decimal(s_.get("netAsset"))))
    ret, ins = to_int_exact(f.get("retInvNo")), to_int_exact(f.get("insInvNo"))
    return FundDetail(
        reg_no=to_int_exact(f.get("regNo")), record_date=_iso_date(f.get("recordDate")),
        initiation_date=_iso_date(f.get("initiationDate")), units=to_int_exact(f.get("units")) or None,
        retail_investors=ret or None, institutional_investors=ins or None,      # 0 == "not provided"
        stats=sorted(stats, key=lambda x: x.record_date))


def parse_legacy_trade_history(text: str) -> Parsed:
    items, bad = [], []
    for i, chunk in enumerate((text or "").strip().split(";")):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split("@")
        try:
            if len(parts) < 10:
                raise ValueError("expected 10 '@' fields")
            day = deven_to_date(parts[0])
            if day is None:
                raise ValueError("no date")
            items.append(LegacyTradeDay(day, to_decimal(parts[3]), to_decimal(parts[4]), to_int_exact(parts[9])))
        except ValueError as e:
            bad.append((i, str(e), chunk))
    return Parsed(items, bad)


# --------------------------------------------------------------------- holders
_KNOWN_ID_FIELDS = {"shareholderid", "shareholdershareid"}


def _holder_row(d: dict) -> HolderRow:
    shares = to_decimal(_ci(d, "numberOfShares"))
    if shares is None:
        raise ValueError("numberOfShares missing/invalid")
    extra = {k: v for k, v in d.items()
             if ("id" in k.lower() or "code" in k.lower()) and k.lower() not in _KNOWN_ID_FIELDS
             and v not in (None, 0, "", "0")}
    return HolderRow(
        holder_id=to_int_exact(_ci(d, "shareHolderID")) or 0,
        share_id=to_int_exact(_ci(d, "shareHolderShareID")) or 0,
        name=_ci(d, "shareHolderName"), cisin=_ci(d, "cIsin"),
        data_date=deven_to_date(_ci(d, "dEven")), shares=shares,
        percent=to_decimal(_ci(d, "perOfShares")), change_code=to_int_exact(_ci(d, "change")),
        change_amount=to_decimal(_ci(d, "changeAmount")), raw=d, extra_ids=extra)


def _holders(obj: Any, key: str, endpoint: str) -> Parsed:
    items, bad = [], []
    for i, d in enumerate(_list(obj, key, endpoint)):
        try:
            items.append(_holder_row(d))
        except (ValueError, AttributeError) as e:
            bad.append((i, str(e), d))
    return Parsed(items, bad)


def parse_holders_last(obj: Any) -> Parsed:
    return _holders(obj, "shareHolder", "shareholder_last")


def parse_holders_on_date(obj: Any) -> Parsed:
    # NB: this endpoint's wrapper key is 'shareShareholder' (lower-case h) in the sample.
    return _holders(obj, "shareShareholder", "shareholders_on_date")


def parse_holder_history(obj: Any) -> Parsed:
    parsed = _holders(obj, "shareHolder", "shareholder_history")
    good = []
    for i, r in enumerate(parsed.items):
        if r.data_date is None:
            parsed.bad.append((i, "history row without dEven", r.raw))
        else:
            good.append(r)
    parsed.items = good
    return parsed


def parse_holder_companies(obj: Any) -> list[HolderCompany]:
    out = []
    for d in _list(obj, "shareHolderShare", "shareholder_companies"):
        ins = d.get("instrument") or {}
        out.append(HolderCompany(_ins_code(ins.get("insCode")) or "", ins.get("lVal18AFC"),
                                 ins.get("lVal30"), to_decimal(d.get("numberOfShares")),
                                 to_decimal(d.get("perOfShares"))))
    return out


def parse_legacy_holder(text: str) -> LegacyHolderData:
    hist_part, _, other_part = (text or "").strip().partition("#")
    history, others, bad = [], [], []
    for chunk in hist_part.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(",")
        try:
            if len(parts) != 2:
                raise ValueError("expected 'date,shares'")
            day, shares = deven_to_date(parts[0]), to_int_exact(parts[1])
            if day is None or shares is None or shares < 0:
                raise ValueError("invalid date/shares")
            history.append((day, shares))
        except ValueError as e:
            bad.append((chunk, str(e)))
    for chunk in other_part.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(",")
        if len(parts) < 4:
            bad.append((chunk, "other-holding row needs 4 fields"))
            continue
        others.append(OtherHolding(parts[0].strip(), ",".join(parts[1:-2]).strip(),
                                   to_int_exact(parts[-2]), to_decimal(parts[-1])))
    return LegacyHolderData(history, others, bad)
