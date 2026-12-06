"""Exact numeric helpers.  All money/share maths uses Decimal/int, never float."""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

_MULT = {
    "K": Decimal(10) ** 3,
    "M": Decimal(10) ** 6,
    "B": Decimal(10) ** 9,
    "T": Decimal(10) ** 12,
}
_COMPACT_RE = re.compile(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([KMBT])?\s*$", re.I)


def loads_decimal(text: str) -> Any:
    """json.loads with floats parsed as Decimal (no binary-float rounding)."""
    return json.loads(text, parse_float=Decimal)


def to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        d = Decimal(repr(value))
        return d if d.is_finite() else None
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        if not s or s in {"-", "null", "None"}:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


def to_int_exact(value: Any) -> int | None:
    """int if the value is an exact integer, otherwise None (never rounds)."""
    d = to_decimal(value)
    if d is None or d != d.to_integral_value():
        return None
    return int(d)


def parse_compact_number(text: str) -> int:
    """'241.481 B' -> 241481000000 (display strings only; raw data is authoritative)."""
    m = _COMPACT_RE.match(text or "")
    if not m:
        raise ValueError(f"not a compact number: {text!r}")
    num = Decimal(m.group(1).replace(",", ""))
    mult = _MULT[m.group(2).upper()] if m.group(2) else Decimal(1)
    val = num * mult
    if val != val.to_integral_value():
        raise ValueError(f"compact number is not integral: {text!r}")
    return int(val)


def format_compact(n: int | Decimal) -> str:
    """Presentation only: 241481000000 -> '241.481 B'."""
    d = Decimal(n)
    sign = "-" if d < 0 else ""
    a = abs(d)
    for suffix, m in (("T", 10**12), ("B", 10**9), ("M", 10**6), ("K", 10**3)):
        if a >= m:
            v = (a / m).quantize(Decimal("0.001")).normalize()
            return f"{sign}{format(v, 'f')} {suffix}"
    return f"{sign}{format(a.normalize(), 'f')}"


def pct_change(current: Decimal | int, previous: Decimal | int | None) -> Decimal | None:
    """((cur-prev)/prev)*100, or None when prev is missing/zero (no ZeroDivision)."""
    if previous is None:
        return None
    prev = Decimal(previous)
    if prev == 0:
        return None
    return (Decimal(current) - prev) / prev * Decimal(100)


def db_num(value: Decimal | int | float | None) -> int | float | None:
    """Convert to what SQLite should store: int when exact, else float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if value == value.to_integral_value():
        return int(value)
    return float(value)
