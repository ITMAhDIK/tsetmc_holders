"""Reverse-engineering / verification helper.  RUN THIS ON YOUR MACHINE (needs access to TSETMC).

  python tools/discover.py فملی
  python tools/discover.py فملی --date 2024-05-20
  python tools/discover.py فملی --check-url "https://old.tsetmc.com/Loader.aspx?ParTree=151311&i=30714151942396396"

It saves every raw response under <project>/data/raw/discovery/<symbol>/ (cfg.raw_dir) and prints, per endpoint: HTTP
outcome, top-level keys, row counts, date range and the first row.  It also answers the question
"is the i= value of a TSETMC page URL an instrument code or a shareholder id?".
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collectors.companies import resolve_symbol  # noqa: E402
from config import Config  # noqa: E402
from database.repository import Repository  # noqa: E402
from database.sqlite import connect  # noqa: E402
from providers.tsetmc import endpoints as ep  # noqa: E402
from providers.tsetmc import parser  # noqa: E402
from providers.tsetmc.client import TsetmcClient  # noqa: E402
from providers.tsetmc.models import TsetmcError  # noqa: E402
from utils.dates import date_to_deven, parse_user_date  # noqa: E402
from utils.numbers import loads_decimal  # noqa: E402


def brief(obj, limit=500):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + " ..."


class Discover:
    def __init__(self, cfg: Config, out: Path):
        self.cfg, self.out = cfg, out
        out.mkdir(parents=True, exist_ok=True)
        self.repo = Repository(connect(":memory:"))
        self.client = TsetmcClient(cfg, self.repo)
        self.lines: list[str] = []

    def say(self, text=""):
        print(text)
        self.lines.append(text)

    def fetch(self, name, url, expect="json"):
        self.say(f"\n=== {name}\n    GET {url}")
        try:
            res = self.client.get(url, endpoint=name, expect=expect, cache="none")
        except TsetmcError as e:
            self.say(f"    FAILED: {e}")
            return None
        if not res.found:
            self.say("    HTTP 404")
            return None
        (self.out / f"{name}.{'json' if expect == 'json' else 'txt'}").write_text(res.body, encoding="utf-8")
        self.say(f"    HTTP {res.status}, {len(res.body)} bytes -> saved")
        if expect == "json":
            obj = loads_decimal(res.body)
            if isinstance(obj, dict):
                self.say(f"    top-level keys: {sorted(obj)}")
                for k, v in obj.items():
                    if isinstance(v, list):
                        self.say(f"    {k}: {len(v)} rows; first: {brief(v[0]) if v else '-'}")
            return obj
        self.say(f"    head: {res.body[:300]!r}")
        return res.body

    def check_url(self, url: str):
        q = parse_qs(urlparse(url).query)
        i = (q.get("i") or q.get("I") or [None])[0]
        self.say(f"\n### i= check for {url}\n    ParTree={q.get('ParTree') or q.get('Partree')}  i={i}  (length {len(i) if i else '-'})")
        if not i:
            return
        obj = self.fetch("check_i_as_instrument", ep.instrument_identity(self.cfg, i))
        try:
            ident = parser.parse_identity(obj) if obj else None
        except TsetmcError:
            ident = None
        if ident and ident.symbol:
            self.say(f"    RESULT: i={i} is an INSTRUMENT insCode -> symbol {ident.symbol} / {ident.name}. It is NOT a shareholder id.")
        else:
            self.say("    RESULT: instrument lookup did not return an identity; compare i with the shareholder ids printed below.")

    def run(self, symbol: str, date: dt.date | None, check_url: str | None):
        if check_url:
            self.check_url(check_url)
        company = resolve_symbol(self.client, self.repo, self.cfg, symbol)
        ins = company["ins_code"]
        self.say(f"\nCompany: {company['symbol']} insCode={ins} cIsin={company['cisin']} total_shares={company['total_shares_current']}")
        prices = self.fetch("closing_price_daily_list", ep.closing_price_daily_list(self.cfg, ins, 0))
        days = []
        if prices:
            days = sorted(p.date for p in parser.parse_daily_prices(prices).items if p.is_trading_day)
            if days:
                self.say(f"    price history depth: {days[0]} .. {days[-1]} ({len(days)} trading days)  <- earliest date available")
        self.fetch("instrument_info", ep.instrument_info(self.cfg, ins))
        self.say("    ^ zTitad = CURRENT issued shares; etfIssuedUnit/etfUnitDeven for ETFs (GetInstrumentIdentity.zTitad is always 0)")
        if days:
            for label, d_ in (("first", days[0]), ("last", days[-1])):
                o = self.fetch(f"instrument_history_{label}_{d_}", ep.instrument_history(self.cfg, ins, date_to_deven(d_)))
                if o and isinstance(o.get("instrumentHistory"), dict):
                    self.say(f"    dated issued shares on {d_}: {o['instrumentHistory'].get('zTitad')}")
        self.fetch("legacy_trade_history", ep.legacy_trade_history(self.cfg, ins), expect="text")
        self.fetch("instrument_share_change", ep.instrument_share_change(self.cfg, ins))
        self.fetch("price_adjust_list", ep.price_adjust_list(self.cfg, ins))
        last = self.fetch("shareholder_last", ep.shareholder_last(self.cfg, ins))
        d = date or (days[-1] if days else None)
        snap = self.fetch(f"shareholders_on_date_{d}", ep.shareholders_on_date(self.cfg, ins, date_to_deven(d))) if d else None

        def table(title, obj, key):
            if not obj or not obj.get(key):
                return []
            self.say(f"\n--- {title}: id fields side by side (this is what decides the shareholder_id scheme)")
            self.say("    shareHolderID | shareHolderShareID | dEven | shares | % | name")
            rows = parser._holders(obj, key, title).items
            for r in rows[:15]:
                self.say(f"    {r.holder_id:>13} | {r.share_id:>18} | {r.data_date} | {r.shares} | {r.percent} | {r.name}")
            return rows
        last_rows = table("GetInstrumentShareHolderLast", last, "shareHolder")
        table("Shareholder/{insCode}/{dEven}", snap, "shareShareholder")
        for r in last_rows[:3]:
            if r.share_id and r is last_rows[0]:
                self.say("\n--- history parameter probe (3rd parameter of GetShareHolderHistory): rows returned per value")
                for val in (1, 2, 5, 100, 1000, 100000):
                    o = self.fetch(f"history_probe_{r.share_id}_{val}", ep.shareholder_history(self.cfg, ins, r.share_id, val))
                    n_ = len(o.get("shareHolder", [])) if o else None
                    self.say(f"    parameter={val}: {n_} rows")
            if r.share_id:
                h = self.fetch(f"shareholder_history_shareid_{r.share_id}", ep.shareholder_history(self.cfg, ins, r.share_id, self.cfg.history_days))
                if h and h.get("shareHolder"):
                    ds = sorted(parser.parse_holder_history(h).items, key=lambda x: x.data_date)
                    self.say(f"    history depth for share_id {r.share_id}: {ds[0].data_date} .. {ds[-1].data_date} ({len(ds)} rows)")
                self.fetch(f"shareholder_companies_{r.share_id}", ep.shareholder_companies(self.cfg, r.share_id))
            if r.holder_id and company["cisin"]:
                self.fetch(f"legacy_shareholder_{r.holder_id}", ep.legacy_shareholder(self.cfg, r.holder_id, company["cisin"]), expect="text")
        (self.out / "discovery_report.txt").write_text("\n".join(self.lines), encoding="utf-8")
        self.say(f"\nReport + raw responses saved in {self.out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--date", help="date for the per-day snapshot (default: last trading day)")
    ap.add_argument("--check-url")
    ap.add_argument("--proxy")
    ap.add_argument("--history-days", type=int, default=100000)
    a = ap.parse_args()
    cfg = Config(proxy=a.proxy, history_days=a.history_days)
    # BUG-003: raw output follows cfg.raw_dir, which is anchored to the
    # project root by default, instead of a bare CWD-relative path.
    d = Discover(cfg, cfg.raw_dir / "discovery" / a.symbol)
    try:
        d.run(a.symbol, parse_user_date(a.date) if a.date else None, a.check_url)
    finally:
        d.client.close()


if __name__ == "__main__":
    main()
