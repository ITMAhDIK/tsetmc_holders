"""Market value = shares x price, using ONE explicitly configured daily price field.

Default: ``pClosing`` (official closing price of that trading day).  The price is the
raw (unadjusted) price of that day.  No price is carried forward or interpolated: if
the day has no usable price the value is NULL and the reason is noted.
"""
from __future__ import annotations

from decimal import Decimal

from utils.numbers import to_decimal

FIELD_TO_COLUMN = {"pClosing": "p_closing", "pDrCotVal": "p_last"}


def select_price(day_row: dict | None, price_field: str) -> Decimal | None:
    if not day_row:
        return None
    price = to_decimal(day_row.get(FIELD_TO_COLUMN[price_field]))
    if price is None or price <= 0:
        return None
    return price


def market_value(shares: int | Decimal | None, price: Decimal | None) -> Decimal | None:
    if shares is None or price is None:
        return None
    return Decimal(shares) * price
