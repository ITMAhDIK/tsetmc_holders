"""Persian/Arabic text helpers.

IMPORTANT: normalisation here is for *display, search and rule-based
classification only*.  It is never used to decide shareholder identity.
"""
from __future__ import annotations

import re

_CHAR_MAP = str.maketrans(
    {
        "\u0643": "\u06a9",  # ك -> ک
        "\u064a": "\u06cc",  # ي -> ی
        "\u0649": "\u06cc",  # ى -> ی
        "\u06c0": "\u0647",  # ۀ -> ه
        "\u0629": "\u0647",  # ة -> ه
    }
)
_DIGIT_MAP = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"
)
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u200e\u200f\u202a-\u202e\ufeff]")
_WS = re.compile(r"\s+")

INDIVIDUAL_NAME = "شخص حقیقی"  # TSETMC masks natural persons with this label


def to_ascii_digits(text: str) -> str:
    return text.translate(_DIGIT_MAP)


def normalize_fa(text: str | None) -> str:
    if not text:
        return ""
    t = _INVISIBLE.sub("", text)
    t = t.translate(_CHAR_MAP).translate(_DIGIT_MAP)
    return _WS.sub(" ", t).strip()


def classify_shareholder(name: str | None) -> tuple[str, str]:
    """Return (type, basis).

    TSETMC does not expose a natural/legal flag in the endpoints we use.  The
    only signal is the masked label "شخص حقیقی" used for natural persons.  This
    is a documented *derived* attribute, never an identity key.
    """
    norm = normalize_fa(name)
    if not norm:
        return "unknown", "no_name_in_source"
    if norm == INDIVIDUAL_NAME:
        return "individual", "derived_from_name_label"
    return "legal", "derived_from_name_label"
