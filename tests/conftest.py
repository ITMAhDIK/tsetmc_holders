"""Shared test helpers: an in-process fake TSETMC (httpx.MockTransport).

The fake serves SYNTHETIC data, but its STRUCTURE mirrors what a real extraction of the regression
instrument (زرگر, an ETF) showed:

* GetInstrumentIdentity.zTitad is 0.0 (the field the first version read);
* GetInstrumentInfo carries the current issued units; GetInstrumentHistory carries them per date;
* the current-holders list and the history endpoint use STABLE ids, while the dated list
  (Shareholder/{insCode}/{dEven}) uses RECORD ids that change over time and answers with rows for
  two dates per request;
* one holder is known only by record ids; one only by a legacy holder code;
* a zero-trade exchange day; an empty share-change feed although the unit count changes.
The fake proves the code's logic; it cannot prove that the live site still answers this way.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import Config  # noqa: E402
from database.repository import Repository  # noqa: E402
from database.sqlite import connect  # noqa: E402
from providers.tsetmc.client import TsetmcClient  # noqa: E402

INS = "12345678901234567"
CISIN = "IRO1TEST0001"
# exchange days (price list); 20191108 is an exchange day on which the instrument did not trade
D = ["20191105", "20191106", "20191107", "20191108", "20191110", "20191111", "20191113", "20191114", "20191117"]
NO_TRADE = {"20191108"}                                    # exchange day, no trade: pClosing = reference price
PRICES = {"20191105": 245, "20191106": 250, "20191107": 255, "20191108": 255, "20191110": 260, "20191111": 258,
          "20191113": 262, "20191114": 270, "20191117": 275}
LAST_TRADE = {d: (p - 1 if d not in NO_TRADE else 0) for d, p in PRICES.items()}
A_SHARES = dict(zip(D, [140000, 140000, 140000, 140000, 150000, 150000, 375000, 375000, 375000]))
B_SHARES = {d: 200000 for d in D}
C_SHARES = {"20191105": 60000, "20191106": 60000}          # holder_id 62457 (legacy page), then not disclosed
D_SHARES = {"20191105": 70000, "20191106": 70000, "20191107": 70000}   # record ids only, never a stable id
TOTAL_BEFORE, TOTAL_AFTER = 1_000_000, 2_500_000
UNITS_CHANGE_DATE = "20191113"                              # first date with the new unit count


def total(day: str) -> int:
    return TOTAL_BEFORE if day < UNITS_CHANGE_DATE else TOTAL_AFTER


def pct(shares: int, day: str) -> float:
    return round(shares / total(day) * 100, 3)


def row(hid, name, shares, day, sid=0, change=1):
    return {"shareHolderID": hid, "shareHolderName": name, "cIsin": CISIN, "dEven": int(day),
            "numberOfShares": float(shares), "perOfShares": pct(shares, day), "change": change, "changeAmount": 0.0,
            "shareHolderShareID": sid}


A_NAME, B_NAME, C_NAME, D_NAME = "بانك صادرات ايران", "شرکت بی‌شناسه ب", "شخص حقيقي", "صندوق دی"


def record_id_a(day):      # changes at 20191110 -> same holder, two different record ids
    return 24000010 if day < "20191110" else 24000011


class FakeTsetmc:
    def __init__(self, feed_has_event: bool = False):
        self.calls: list[str] = []
        self.feed_has_event = feed_has_event
        self.fail_history_for: set[str] = set()
        self.history_rows_limit: int | None = None
        self.units_endpoint_ok = True

    def ondate_rows(self, day: str):
        rows = []
        if day in A_SHARES:
            rows.append(row(0, A_NAME, A_SHARES[day], day, record_id_a(day)))
            rows.append(row(0, B_NAME, B_SHARES[day], day, 24000020))
        if day in C_SHARES:
            rows.append(row(62457, C_NAME, C_SHARES[day], day, 0))
        if day in D_SHARES:
            rows.append(row(0, D_NAME, D_SHARES[day], day, 24000030))
        return rows

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        j = lambda obj, status=200: httpx.Response(status, text=json.dumps(obj, ensure_ascii=False))  # noqa: E731
        if request.url.host == "old.tsetmc.com":
            if "InstTradeHistory" in request.url.path:
                text = ";".join(f"{d}@{PRICES[d]}.00@{PRICES[d]}.00@{PRICES[d]}.00@{LAST_TRADE[d]}.00@1.00@1.00@5.00@100@{0 if d in NO_TRADE else 3}"
                                for d in reversed(D)) + ";"
                return httpx.Response(200, text=text)
            i = request.url.params.get("i", "")
            if i == f"62457,{CISIN}":
                return httpx.Response(200, text=";".join(f"{d},{s}" for d, s in C_SHARES.items()) + "#99999999999,شرکت دیگر,5000,1.5;")
            return httpx.Response(200, text="#")
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Instrument/GetInstrumentSearch/"):
            q = p.split("/", 2)[2]
            if q == "تست":
                return j({"instrumentSearch": [{"insCode": INS, "lVal18AFC": "تست", "lVal30": "شرکت تست", "cIsin": CISIN, "zTitad": 0.0},
                                               {"insCode": "999", "lVal18AFC": "تست2", "lVal30": "دیگر"}]})
            return j({"instrumentSearch": []})
        if p.startswith("Instrument/GetInstrumentIdentity/"):
            return j({"instrumentIdentity": {"insCode": "0", "lVal18AFC": "تست", "lVal30": "شرکت تست", "cIsin": CISIN, "zTitad": 0.0}})
        if p.startswith("Instrument/GetInstrumentInfo/"):
            return j({"instrumentInfo": {"insCode": INS, "lVal18AFC": "تست", "lVal30": "شرکت تست", "cIsin": CISIN,
                                         "zTitad": 0.0, "etfIssuedUnit": float(TOTAL_AFTER), "etfUnitDeven": 20191117, "nav": 100.0}})
        if p.startswith("Instrument/GetInstrumentHistory/"):
            if not self.units_endpoint_ok:
                return httpx.Response(404, text="nf")
            day = p.split("/")[-1]
            return j({"instrumentHistory": {"insCode": "0", "cIsin": CISIN, "zTitad": float(total(day)) if day in PRICES else 0.0}})
        if p.startswith("ClosingPrice/GetClosingPriceDailyList/"):
            rows = [{"insCode": INS, "dEven": int(d), "hEven": 150000, "pClosing": float(PRICES[d]), "pDrCotVal": float(LAST_TRADE[d]),
                     "priceFirst": 1.0, "priceMax": 300.0, "priceMin": 200.0, "priceYesterday": 1.0,
                     "zTotTran": 0.0 if d in NO_TRADE else 100.0, "qTotTran5J": 1000.0, "qTotCap": 5.0} for d in D]
            return j({"closingPriceDaily": list(reversed(rows))})
        if p.startswith("Instrument/GetInstrumentShareChange/"):
            ev = [{"insCode": INS, "dEven": int(UNITS_CHANGE_DATE), "numberOfShareOld": float(TOTAL_BEFORE),
                   "numberOfShareNew": float(TOTAL_AFTER)}] if self.feed_has_event else []
            return j({"instrumentShareChange": ev})
        if p.startswith("ClosingPrice/GetPriceAdjustList/"):
            return j({"priceAdjust": [{"insCode": int(INS), "dEven": 20191113, "pClosing": 250.0, "pClosingNotAdjusted": 262.0,
                                       "corporateTypeCode": None, "instrument": None}]})
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            return j({"shareHolder": [row(0, A_NAME, A_SHARES["20191117"], "20191117", 555001),
                                      row(0, B_NAME, B_SHARES["20191117"], "20191117", 555002)]})
        if p.startswith("Shareholder/GetShareHolderHistory/"):
            _, _, ins, sid, days = p.split("/")
            if sid in self.fail_history_for:
                return httpx.Response(500, text="boom")
            series = {"555001": A_SHARES, "555002": B_SHARES}.get(sid)
            if series is None:
                return j({"shareHolder": []})        # record ids -> no rows (as in the real extraction)
            ds = D if self.history_rows_limit is None else D[-self.history_rows_limit:]
            rows = [{"shareHolderID": 0, "shareHolderName": None, "cIsin": CISIN, "dEven": int(d), "numberOfShares": float(series[d]),
                     "perOfShares": pct(series[d], d), "change": 1, "changeAmount": 0.0, "shareHolderShareID": 0} for d in ds]
            return j({"shareHolder": list(reversed(rows))})
        if p.startswith("Shareholder/"):
            _, ins, day = p.split("/")
            rows = self.ondate_rows(day)
            if day in D and D.index(day) + 1 < len(D):            # two dates per response, as in the recorded sample
                rows += self.ondate_rows(D[D.index(day) + 1])
            return j({"shareShareholder": rows})
        return httpx.Response(404, text="not found")


@pytest.fixture
def fake():
    return FakeTsetmc()


def make_cfg(tmp_path: Path, **kw) -> Config:
    base = dict(db_path=tmp_path / "t.sqlite", output_dir=tmp_path / "out", log_dir=tmp_path / "log",
                min_interval_s=0.0, max_retries=2, backoff_base_s=0.0, snapshot_mode="full")
    base.update(kw)
    return Config(**base)


@pytest.fixture
def env(tmp_path, fake):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(fake.handler), sleep=lambda s: None)
    yield cfg, repo, client, fake
    client.close()
