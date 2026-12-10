"""BrsApi.ir endpoint builders."""
from __future__ import annotations

from urllib.parse import urlencode

BASE_URL = "https://api.brsapi.ir/Tsetmc/"


def build_url(path: str, params: dict | None = None) -> str:
    if path.startswith("/") or ".." in path.split("/"):
        raise ValueError("unsafe BrsApi endpoint path")
    query = urlencode(params or {}, doseq=True)
    return BASE_URL + path + ("?" + query if query else "")


def symbol(symbol: str) -> tuple[str, dict]:
    return "Symbol.php", {"l18": symbol}


def candlestick(symbol: str, kind: int = 3) -> tuple[str, dict]:
    if kind not in (1, 2, 3):
        raise ValueError("Candlestick type must be 1, 2 or 3")
    return "Candlestick.php", {"type": kind, "l18": symbol}


def history(symbol: str, kind: int = 1) -> tuple[str, dict]:
    if kind not in (0, 1):
        raise ValueError("History type must be 0 or 1")
    return "History.php", {"type": kind, "l18": symbol}


def indices(kind: int) -> tuple[str, dict]:
    if kind not in (1, 2, 3):
        raise ValueError("Index type must be 1, 2 or 3")
    return "Index.php", {"type": kind}
