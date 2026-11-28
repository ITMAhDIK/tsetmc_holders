"""Data-quality checks.  Problems are recorded in validation_issues, never hidden."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Callable

from providers.tsetmc.models import DailyPrice
from utils.numbers import to_int_exact

Issue = Callable[..., None]


def check_shares_value(value: Decimal) -> tuple[int | None, str | None]:
    """Return (int shares, None) or (None, reason).  Never rounds, never coerces."""
    shares = to_int_exact(value)
    if shares is None:
        return None, f"non-integral shares {value}"
    if shares < 0:
        return None, f"negative shares {shares}"
    return shares, None


def validate_prices(prices: list[DailyPrice], issue: Issue) -> list[DailyPrice]:
    """Drop duplicate dates (first wins, conflicts reported) and report unusable prices."""
    seen: dict = {}
    out: list[DailyPrice] = []
    for p in prices:
        if p.date in seen:
            same = seen[p.date] == p
            issue("info" if same else "error", "duplicate_price_date" if same else "duplicate_price_conflict",
                  f"price list contains {p.date} more than once", date=p.date.isoformat())
            continue
        seen[p.date] = p
        out.append(p)
        if p.is_trading_day and (p.p_closing is None or p.p_closing <= 0):
            issue("warning", "invalid_closing_price", f"trading day without usable pClosing ({p.p_closing})",
                  date=p.date.isoformat())
        if p.is_trading_day and (p.p_last is None or p.p_last <= 0):
            issue("info", "invalid_last_price", f"trading day without usable pDrCotVal ({p.p_last})",
                  date=p.date.isoformat())
    out.sort(key=lambda p: p.date)
    return out
