"""Show the RAW responses your earlier runs cached (data/…sqlite -> http_cache), no network needed.

Use it to see exactly what TSETMC answered, e.g. why the share-change feed produced zero events:

  python tools/inspect_cache.py 16817885126368964 share_change
  python tools/inspect_cache.py 16817885126368964 GetInstrumentInfo --full
  python tools/inspect_cache.py 16817885126368964                    # list everything cached for the instrument
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from pathlib import Path

ALIASES = {"share_change": "GetInstrumentShareChange", "info": "GetInstrumentInfo", "identity": "GetInstrumentIdentity",
           "last": "GetInstrumentShareHolderLast", "prices": "GetClosingPriceDailyList", "adjust": "GetPriceAdjustList",
           "history": "GetShareHolderHistory", "dated_shares": "GetInstrumentHistory", "legacy_prices": "InstTradeHistory"}


def summarize(body: str) -> str:
    try:
        obj = json.loads(body)
    except ValueError:
        return f"(not JSON) {body[:200]!r}"
    if isinstance(obj, dict):
        parts = []
        for k, v in obj.items():
            if isinstance(v, list):
                parts.append(f"{k}: list[{len(v)}]" + (f" first={json.dumps(v[0], ensure_ascii=False)[:300]}" if v else " (EMPTY LIST)"))
            elif isinstance(v, dict):
                parts.append(f"{k}: object keys={sorted(v)[:25]}")
            else:
                parts.append(f"{k}: {json.dumps(v, ensure_ascii=False)[:80]}")
        return "\n      ".join(parts) or "(empty object)"
    return f"{type(obj).__name__}: {json.dumps(obj, ensure_ascii=False)[:300]}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ins_code")
    ap.add_argument("filter", nargs="?", default="")
    # BUG-003: None means the project-root database (anchored from this
    # file's location, since this tool does not import Config); an
    # explicitly supplied path is used as given.
    ap.add_argument("--db", default=None)
    ap.add_argument("--full", action="store_true", help="print the complete body")
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args()
    db_path = Path(a.db) if a.db is not None else Path(__file__).resolve().parent.parent / "data/tsetmc_holdings.sqlite"
    if not db_path.exists():
        print(f"database not found: {db_path}")
        return 1
    a = argparse.Namespace(**{**vars(a), "db": str(db_path)})
    flt = ALIASES.get(a.filter, a.filter)
    con = sqlite3.connect(a.db)
    rows = con.execute("SELECT url, http_status, body, fetched_at FROM http_cache WHERE url LIKE ? AND url LIKE ? ORDER BY url",
                       (f"%{a.ins_code}%", f"%{flt}%")).fetchall()
    # endpoints keyed by shareholder id etc. also carry the insCode; Instrument-level ones may not: fall back to the filter alone
    if not rows and flt:
        rows = con.execute("SELECT url, http_status, body, fetched_at FROM http_cache WHERE url LIKE ? ORDER BY url", (f"%{flt}%",)).fetchall()
    print(f"{len(rows)} cached response(s) match")
    for url, status, body, fetched in rows[: a.limit]:
        text = zlib.decompress(body).decode("utf-8")
        print(f"\n--- {url}\n    HTTP {status}, {len(text)} bytes, fetched {fetched}\n      {summarize(text)}")
        if a.full:
            print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
