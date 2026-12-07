"""Typed records produced by the TSETMC parser (pure data, no I/O)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


class TsetmcError(Exception):
    """Base error for provider problems."""


class HttpError(TsetmcError):
    def __init__(self, url: str, status: int | None, message: str, retries: int = 0):
        super().__init__(f"{message} (status={status}, url={url})")
        self.url, self.status, self.retries = url, status, retries


class ParseError(TsetmcError):
    """Response did not have the structure we recorded (structure change?)."""


@dataclass(frozen=True)
class InstrumentRef:
    ins_code: str
    symbol: str | None
    name: str | None
    cisin: str | None = None
    total_shares: int | None = None
    flow: int | None = None  # market-watch flow (board indicator), when the row carries it


@dataclass(frozen=True)
class DailyPrice:
    date: dt.date
    p_closing: Decimal | None
    p_last: Decimal | None
    p_first: Decimal | None
    p_min: Decimal | None
    p_max: Decimal | None
    p_yesterday: Decimal | None
    trades: int | None
    volume: Decimal | None
    value: Decimal | None

    @property
    def is_trading_day(self) -> bool:
        """A day with at least one executed trade (zero-trade rows are not trading days)."""
        if self.trades is not None:
            return self.trades > 0
        return bool(self.p_closing and self.p_closing > 0)


@dataclass(frozen=True)
class ShareChange:
    date: dt.date
    old_shares: int | None
    new_shares: int | None


@dataclass(frozen=True)
class PriceAdjustment:
    date: dt.date
    p_closing_adjusted: Decimal | None
    p_closing_not_adjusted: Decimal | None
    corporate_type_code: Any
    raw: dict = field(default_factory=dict, compare=False, hash=False)


@dataclass(frozen=True)
class HolderRow:
    """One shareholder row exactly as TSETMC returned it (ids kept separate!)."""

    holder_id: int            # 'shareHolderID'      (0 = not provided)
    share_id: int             # 'shareHolderShareID' (0 = not provided)
    name: str | None
    cisin: str | None
    data_date: dt.date | None  # 'dEven' (None when the source sends 0)
    shares: Decimal
    percent: Decimal | None
    change_code: int | None    # raw 'change' code (meaning not documented by TSETMC)
    change_amount: Decimal | None
    raw: dict = field(default_factory=dict, compare=False, hash=False)
    extra_ids: dict = field(default_factory=dict, compare=False, hash=False)   # any other *id* field found in the row


@dataclass(frozen=True)
class OtherHolding:
    ins_code: str
    name: str
    shares: int | None
    percent: Decimal | None


@dataclass(frozen=True)
class HolderCompany:
    ins_code: str
    symbol: str | None
    name: str | None
    shares: Decimal | None
    percent: Decimal | None


@dataclass
class LegacyHolderData:
    history: list[tuple[dt.date, int]]
    other_holdings: list[OtherHolding]
    bad_rows: list[tuple[str, str]]


@dataclass
class Parsed:
    """Parse result: good items + rows that were rejected (never silently dropped).

    ``structure`` documents what the response looked like: 'list' (rows), 'empty_list'
    (valid, zero rows) or 'null_wrapper' (the wrapper key was present but null)."""

    items: list
    bad: list[tuple[int, str, Any]] = field(default_factory=list)
    structure: str = "list"


@dataclass(frozen=True)
class InstrumentInfo:
    """GetInstrumentInfo: the authoritative CURRENT issued shares / ETF units."""

    ins_code: str
    symbol: str | None
    name: str | None
    cisin: str | None
    issued_shares: int | None          # zTitad (None when 0/absent)
    etf_issued_units: int | None       # etfIssuedUnit (None when 0/absent)
    etf_units_date: dt.date | None     # etfUnitDeven
    nav: Decimal | None
    # Classification evidence (equities universe).  These fields are
    # carried verbatim, never interpreted here: flowTitle is a board
    # label whose meaning only the operator-verified mapping assigns.
    flow_title: str | None = None
    cgr_val_cot: str | None = None
    cgr_val_cot_title: str | None = None


@dataclass(frozen=True)
class DatedShares:
    """GetInstrumentHistory/{insCode}/{dEven}: issued shares AS OF the requested date."""

    cisin: str | None
    issued_shares: int | None


@dataclass(frozen=True)
class FundStat:
    record_date: dt.date
    nav_sub: Decimal | None
    nav_red: Decimal | None
    nav_stat: Decimal | None
    net_asset: Decimal | None


@dataclass
class FundDetail:
    reg_no: int | None
    record_date: dt.date | None
    initiation_date: dt.date | None
    units: int | None
    retail_investors: int | None
    institutional_investors: int | None
    stats: list[FundStat]


@dataclass(frozen=True)
class LegacyTradeDay:
    date: dt.date
    p_closing: Decimal | None
    p_last: Decimal | None
    trades: int | None
