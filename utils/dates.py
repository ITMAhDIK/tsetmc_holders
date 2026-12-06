"""Date helpers.  Backend stores Gregorian ISO dates; Jalali is presentation."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

import jdatetime

from utils.text import to_ascii_digits

_SEP_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


def to_jalali_str(d: dt.date) -> str:
    j = jdatetime.date.fromgregorian(date=d)
    return f"{j.year:04d}/{j.month:02d}/{j.day:02d}"


def jalali_to_date(y: int, m: int, d: int) -> dt.date:
    return jdatetime.date(y, m, d).togregorian()


def parse_user_date(text: str) -> dt.date:
    """Accept 1398-08-14 / 1398/08/14 / 13980814 (Jalali) or 2019-11-05 (Gregorian).

    Years < 1700 are interpreted as Jalali.
    """
    t = to_ascii_digits((text or "").strip())
    m = _SEP_RE.match(t) or _COMPACT_RE.match(t)
    if not m:
        raise ValueError(f"unrecognised date: {text!r}")
    y, mo, d = (int(g) for g in m.groups())
    if y < 1700:
        return jalali_to_date(y, mo, d)
    return dt.date(y, mo, d)


def deven_to_date(value: Any) -> dt.date | None:
    """TSETMC 'dEven' (YYYYMMDD int/str). 0/None/'' -> None; malformed -> ValueError."""
    if value is None or value == "" or value == 0:
        return None
    s = str(int(value)) if not isinstance(value, str) else value.strip()
    if s in ("0", ""):
        return None
    m = _COMPACT_RE.match(s)
    if not m:
        raise ValueError(f"malformed dEven: {value!r}")
    y, mo, d = (int(g) for g in m.groups())
    return dt.date(y, mo, d)


def date_to_deven(d: dt.date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def parse_iso(text: str) -> dt.date:
    return dt.date.fromisoformat(text)
