"""TSE / IFB equity universe classification (pure logic, no I/O).

Two independent dimensions, never confused:

A. Market (``market``): where the instrument trades, from the board
   label (``flowTitle``) when the operator has verified it in the
   market mapping file, falling back to the market-watch ``flow``
   only when no board label is available at all.  The label/flow
   correspondence was verified on the full discovered universe
   (2026-11-02: 3,668 instruments carry both, zero disagreements):
   flow 1 = TSE, 2 = IFB, 3 = derivatives/debt, 4 = IFB Base,
   6 = Energy Exchange, 7 = IME, 18 = funds, 19 = professional market.
   The detailed IFB/TSE board code (F1/F2/F3, N1/N2/N3) is checked
   independently; a broad flow is not proof that every submarket is a share board.

B. Instrument type (``kind`` / ``category``): what the instrument
   is, from its title, ETF signals and detailed board title
   (``cgrValCotTitle``).  Market membership never overrides type:
   an option, non-ETF fund or bond on a TSE/IFB board is still excluded.

Precedence (first match wins; conservative throughout -- an
uncertain instrument is ``review``, never silently eligible):

1.  No symbol -> review (cannot be named or processed).
2.  Option title (``اختیارخ``/``اختیار خرید`` -> call,
    ``اختیارف``/``اختیار فروش`` -> put) -> excluded.  Title is the
    primary evidence; the symbol pattern (``ض``/``ط`` + underlying +
    digits) and the derivatives board corroborate but are never the
    only evidence.
3.  Positive ETF units -> exchange-traded fund; eligible on a verified
    listed equity board or the dedicated funds flow (18). A non-zero NAV
    without positive ETF units -> non-ETF fund and remains excluded. (``nav = 0`` is not a
    signal: TSETMC returns it for ordinary shares too.)
4.  Explicit ETF board title (``بازار صندوق های قابل معامله``) on a
    verified listed-equity board -> exchange-traded fund. Other explicit
    fund titles remain excluded.
5.  Bare ``ص.``/``ص `` title with no corroborating fund evidence
    (no units, no NAV, no fund board title) -> review.  Two such
    instruments (``كيميا``/``كيميا3``) carry ordinary-share board
    codes, so title alone cannot settle them.
6.  Debt title (``مرابحه``, ``مشارکت``, ``صکوک``, ``اجاره``,
    ``مراحبه``, ``اسناد`` [treasury bills], ``گواهي اعتبارمولد`` /
    ``گام`` [producer-credit certificates]) or a debt board title
    (``بازار اوراق بدهی``) -> debt security.  Debt also occurs on
    the derivatives board, so ``flow = 3`` alone never implies an
    option and a debt title never implies one either.
7.  Subscription-right title (``ح.``/``ح `` prefix) -> right.  A
    rights-like symbol (trailing ``ح``) without a confirming title
    -> review, never eligible.
8.  Futures title (``آتی`` + space; ``آتیه`` as part of a company
    name does not count) -> future contract.
9.  Commodity title (``سلف`` [salaf], ``زعفران`` certificates,
    electricity load products ``بار پایه``/``كم باري``/``ميان باري``/
    ``پر باري``) or a commodity-exchange board title (``بورس کالا``)
    -> commodity instrument.
10. Housing-loan-privilege title (``امتیاز``) or other certificate
    title (``گواهي`` other than producer-credit) -> other non-equity.
11. Energy flow 6, IME flow 7 and professional flow 19 remain distinct
    universe segments; none is routed into the equity holder pipeline.
    The dedicated funds flow 18 remains excluded unless ETF units prove it is an ETF.
12. Option-like symbol (``ض``/``ط`` + trailing digits) on the
    derivatives board (``flow = 3``) with a title that does not
    confirm an option -> review.  Neither the prefix nor ``flow = 3``
    alone classifies an option.
13. Market stage: an unmapped board label, or a label/flow
    disagreement, -> review.  A missing title -> review.  TSE, IFB
    or IFB Base Market with no non-equity signal -> ordinary equity,
    eligible.  Any other board with no positive type evidence ->
    review.

Eligibility: verified ``ordinary_equity`` and exchange-traded funds with
positive ETF units / the explicit ETF board title on TSE, IFB or IFB Base
Market are ``eligible``. Non-ETF funds, commodity funds and all other
non-equity categories remain excluded; ``unclassified`` is always ``review``.

Titles and symbols are matched after :func:`utils.text.normalize_fa`
(Arabic/Persian letter variants unified, invisible characters and
extra whitespace removed, Persian/Arabic digits converted), so the
rules do not depend on which script variant the source used.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from utils.text import normalize_fa

MARKETS = ("TSE", "IFB", "IFB_BASE", "OTHER", "ENERGY", "COMMODITY", "FUNDS", "PROFESSIONAL", "UNKNOWN")
CATEGORIES = ("ordinary_equity", "exchange_traded_fund", "call_option", "put_option", "investment_fund", "debt_security",
              "subscription_right", "future_contract", "other_derivative", "commodity_instrument",
              "energy_instrument", "other_non_equity", "unclassified")
DECISIONS = ("eligible", "excluded", "review")

_FLOW_MARKETS = {"1": "TSE", "2": "IFB", "3": "OTHER", "4": "IFB_BASE",
                  "6": "ENERGY", "7": "COMMODITY", "18": "FUNDS", "19": "PROFESSIONAL"}
_FUND_BOARD_TITLES = {"بازار صندوق های قابل معامله", "صندوق های کالایی"}
_DEBT_BOARD_TITLE = "بازار اوراق بدهی"
_COMMODITY_BOARD_TITLE = "بورس کالا"
_ENERGY_BOARD_TITLE = "بورس انرژی"
_IFB_ELIGIBLE_CGR_CODES = {"F1", "F2"}
_TSE_ELIGIBLE_CGR_CODES = {"N1", "N2"}
_IFB_ELIGIBLE_BOARD_TITLE_KEYS = {
    "بازاراولفرابورس", "بازاردومفرابورس",
    "بازارشرکتهایکوچکومتوسط", "بازارنوآفرین",
    # 2026 transfer notices confirm ordinary listed companies can move
    # from the Base Market into the Agreement Market.
    "بازارتوافقی",
}
_IFB_NON_SHARE_BOARD_TITLE_KEYS = {
    "بازارسومفرابورس",       # one-off issuance/placement board
    "بازارابزارهاینوینمالی",  # bonds, sukuk and other financial instruments
}


@dataclass(frozen=True)
class Evidence:
    """Classification evidence for one instrument, exactly as observed."""

    ins_code: str
    symbol: str | None
    name: str | None = None
    cisin: str | None = None
    flow_title: str | None = None
    flow_title_source: str | None = None  # "instrument_info" | "instrument_identity" | None
    cgr_val_cot: str | None = None
    cgr_val_cot_title: str | None = None
    mw_flow: object = None  # market-watch flow (int or str); the board the watch lists
    etf_issued_units: int | None = None
    nav: object = None  # Decimal or None; kept untyped to stay dependency-free
    info_status: str = "missing"  # ok | not_found | failed | unparseable | missing


@dataclass(frozen=True)
class Classification:
    ins_code: str
    market: str
    kind: str  # instrument category; same value as `category` (kept for the DB column name)
    decision: str
    category: str  # instrument category (see CATEGORIES)
    reason: str


def _title(ev: Evidence) -> str:
    return normalize_fa(ev.name)


def _symbol(ev: Evidence) -> str:
    return normalize_fa(ev.symbol)


def _is_call_title(t: str) -> bool:
    return t.startswith("اختیارخ") or "اختیار خرید" in t or t.startswith("اختیار خ")


def _is_put_title(t: str) -> bool:
    return t.startswith("اختیارف") or "اختیار فروش" in t or t.startswith("اختیار ف")


def _is_fund_title_strong(t: str) -> bool:
    return (t.startswith("صندوق") or t.startswith("ص.س") or t.startswith("ص.ج")
            or t.startswith("ص.خ"))


def _is_fund_title_weak(t: str) -> bool:
    # Bare "ص." / "ص " prefix: plausibly a fund abbreviation, but not
    # an explicit fund word -- needs corroboration (units, NAV, or a
    # fund board title) or it stays in review.
    return (t.startswith("ص.") or t.startswith("ص ")) and not _is_fund_title_strong(t)


def _is_debt_title(t: str) -> bool:
    return (t.startswith(("مرابحه", "مشارکت", "صکوک", "اجاره", "مراحبه", "اسناد"))
            or t.startswith("گواهی اعتبارمولد") or t.startswith("گام"))


def _is_right_title(t: str) -> bool:
    # "ح." / "ح " prefix.  The separator after ح is required: company
    # names such as "حمل ..." or "حفاری ..." start with ح but are not
    # rights.
    return re.match(r"^ح[.\s]", t) is not None


def _is_future_title(t: str) -> bool:
    # "آتی " with a space: futures contracts.  "آتیه" inside a company
    # name (e.g. "سرمایه گذاری آتیه دماوند") is not a future.
    return re.match(r"^آتی\s", t) is not None


def _is_commodity_title(t: str) -> bool:
    return (t.startswith("سلف") or t.startswith("زعفران")
            or t.startswith(("بار پایه", "کم باری", "میان باری", "پر باری")))


def _is_option_like_symbol(s: str, mw_flow: object) -> bool:
    return (len(s) >= 2 and s[0] in ("ض", "ط") and s[-1].isdigit()
            and mw_flow is not None and str(mw_flow) == "3")


def _determine_market(ev: Evidence, flow_title_markets: Mapping[str, str]):
    """Return (market, unmapped_label, label_flow_conflict).

    A present-but-unmapped board label blocks the market-watch flow
    fallback: the label is the primary market evidence, and an
    unverified board must stay in review.  An absent or empty label
    falls back to the market-watch flow.  A mapped label that
    disagrees with the flow is a conflict.
    """
    label = ev.flow_title or None
    label_market = flow_title_markets.get(label) if label else None
    if label and label_market is None:
        return "UNKNOWN", True, False
    flow_market = _FLOW_MARKETS.get(str(ev.mw_flow)) if ev.mw_flow is not None else None
    if label_market and flow_market and label_market != flow_market:
        return "UNKNOWN", False, True
    if label_market:
        return label_market, False, False
    if flow_market:
        return flow_market, False, False
    return "UNKNOWN", False, False


def classify(ev: Evidence, flow_title_markets: Mapping[str, str]) -> Classification:
    """Classify one instrument.  Pure: no I/O, no mutation."""
    ins = ev.ins_code
    if not ev.symbol:
        return Classification(ins, "UNKNOWN", "unclassified", "review", "unclassified",
                              "no symbol could be established from market watch, info or identity; "
                              "the instrument cannot be processed or named")
    t = _title(ev)
    s = _symbol(ev)
    # Board titles come from raw payloads and may use Arabic ي/ك; normalise
    # them the same way as titles before comparing with the constants.
    cgrt = normalize_fa(ev.cgr_val_cot_title)
    cgrt_key = "".join(cgrt.replace("\u200c", " ").split())
    market, unmapped, conflict = _determine_market(ev, flow_title_markets)

    # 2. Options: title is primary evidence.
    if _is_call_title(t):
        extra = ""
        if _is_option_like_symbol(s, ev.mw_flow):
            extra = f"; symbol {s} on the derivatives board corroborates"
        return Classification(ins, market, "call_option", "excluded", "call_option",
                              f"option title {t!r} (اختیارخ / اختیار خرید = call){extra}")
    if _is_put_title(t):
        extra = ""
        if _is_option_like_symbol(s, ev.mw_flow):
            extra = f"; symbol {s} on the derivatives board corroborates"
        return Classification(ins, market, "put_option", "excluded", "put_option",
                              f"option title {t!r} (اختیارف / اختیار فروش = put){extra}")

    # 3. Positive ETF units are a direct ETF signal. Listed ETFs on the
    # verified TSE/IFB/Base boards can use the existing daily-price and
    # shareholder-history pipeline; other fund products remain excluded.
    if ev.etf_issued_units is not None and ev.etf_issued_units > 0:
        decision = "eligible" if market in ("TSE", "IFB", "IFB_BASE", "FUNDS") else ("review" if market == "UNKNOWN" else "excluded")
        return Classification(ins, market, "exchange_traded_fund", decision, "exchange_traded_fund",
                              "GetInstrumentInfo reports positive ETF issued units; "
                              "eligible only on a verified TSE/IFB/IFB Base board")
    # A non-zero NAV alone is a fund signal, not proof of an exchange-traded
    # fund. NAV=0 remains the ordinary-share default.
    if ev.nav is not None and ev.nav != 0:
        return Classification(ins, market, "investment_fund", "excluded", "investment_fund",
                              "GetInstrumentInfo carries non-zero NAV without positive ETF units")
    # An explicit listed-ETF board title is sufficient on verified TSE/IFB/Base.
    if cgrt == "بازار صندوق های قابل معامله":
        decision = "eligible" if market in ("TSE", "IFB", "IFB_BASE", "FUNDS") else ("review" if market == "UNKNOWN" else "excluded")
        return Classification(ins, market, "exchange_traded_fund", decision, "exchange_traded_fund",
                              "explicit exchange-traded-fund board title; requires verified TSE/IFB board")
    # 4. Explicit non-ETF fund title.
    if _is_fund_title_strong(t):
        return Classification(ins, market, "investment_fund", "excluded", "investment_fund",
                              f"explicit fund title {t!r} (صندوق / ص.س / ص.ج / ص.خ)")
    # Flow 18 is the dedicated funds market. A row that has no positive
    # ETF-unit evidence is not eligible, regardless of its title abbreviation.
    if market == "FUNDS":
        return Classification(ins, market, "investment_fund", "excluded", "investment_fund",
                              "TSETMC flow 18: fund instrument without verified positive ETF units")
    # 5. Bare fund abbreviation without corroboration -> review, never
    # eligible and never silently a fund.
    if _is_fund_title_weak(t):
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              f"bare fund abbreviation in title {t!r} with no corroborating "
                              "fund evidence (no units, no NAV, no fund board title); "
                              "conflicts with ordinary-share board codes, needs manual review")

    # 6. Debt.
    if _is_debt_title(t) or cgrt == _DEBT_BOARD_TITLE:
        why = f"debt title {t!r}" if _is_debt_title(t) else "debt board title بازار اوراق بدهی"
        return Classification(ins, market, "debt_security", "excluded", "debt_security", why)

    # 7. Subscription rights.
    if _is_right_title(t):
        return Classification(ins, market, "subscription_right", "excluded", "subscription_right",
                              f"subscription-right title {t!r} (ح. = حق تقدم)")
    if s.endswith("ح"):
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              f"rights-like symbol {s} (trailing ح) without a confirming "
                              "subscription-right title; needs manual review")

    # 8. Futures.
    if _is_future_title(t):
        return Classification(ins, market, "future_contract", "excluded", "future_contract",
                              f"futures title {t!r} (آتی contract, not a share)")

    # 9. Exchange-specific instruments are kept in their own universe
    # segments. Flow 6 = Energy Exchange; flow 7 = IME (commodity).
    if market == "ENERGY" or cgrt == _ENERGY_BOARD_TITLE:
        return Classification(ins, "ENERGY", "energy_instrument", "excluded", "energy_instrument",
                              "TSETMC flow 6 / Energy Exchange board; use the energy-market collector")
    if market == "COMMODITY" or _is_commodity_title(t) or cgrt == _COMMODITY_BOARD_TITLE:
        why = f"commodity title {t!r}" if _is_commodity_title(t) else "TSETMC flow 7 / IME board"
        return Classification(ins, "COMMODITY", "commodity_instrument", "excluded", "commodity_instrument", why)

    # 11. Other non-equity: housing-loan privileges, other certificates.
    if t.startswith("امتیاز"):
        return Classification(ins, market, "other_non_equity", "excluded", "other_non_equity",
                              f"housing-loan-privilege title {t!r} (امتیاز تسهیلات, not a share)")
    if t.startswith("گواهی"):
        return Classification(ins, market, "other_non_equity", "excluded", "other_non_equity",
                              f"certificate title {t!r} (گواهی, not a share)")

    # 12. Keep verified commodity and energy exchange flows as distinct
    # non-equity universe segments after more specific instrument titles.
    if market == "ENERGY" or cgrt == "بورس انرژی":
        return Classification(ins, "ENERGY", "energy_instrument", "excluded", "energy_instrument",
                              "energy-exchange instrument; requires its own product-specific collector")
    if market == "COMMODITY":
        return Classification(ins, "COMMODITY", "commodity_instrument", "excluded", "commodity_instrument",
                              "commodity-exchange instrument; requires its own product-specific collector")

    # 13. Board-title safety nets for titles that gave no type.
    if cgrt in _FUND_BOARD_TITLES:
        return Classification(ins, market, "investment_fund", "excluded", "investment_fund",
                              f"fund board title {ev.cgr_val_cot_title!r} with a non-fund title")

    # 14. Option-like symbol without a confirming title -> review.
    if _is_option_like_symbol(s, ev.mw_flow):
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              f"option-like symbol {s} on the derivatives board (flow 3) but "
                              f"title {t!r} does not confirm an option; prefix and flow alone "
                              "never classify an option")

    # 15. Detailed board eligibility. TSE N1/N2 and IFB F1/F2 are
    # confirmed listed-share sections. TSE N3 / IFB F3, agreements and
    # new-financial-instrument markets stay in review. The official IFB
    # admission rules distinguish these markets; flow=2 alone is not enough.
    board_code = (ev.cgr_val_cot or "").strip().upper()
    if market == "TSE" and board_code and board_code not in _TSE_ELIGIBLE_CGR_CODES:
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              f"unverified TSE board code {board_code!r}")
    if market == "IFB":
        # These IFB sections do not form a continuous ordinary-share listing
        # universe. Third-market issuance and the new financial-instruments
        # market are explicitly excluded, rather than mixed into the stock
        # collector or silently treated as ordinary shares.
        if cgrt_key in _IFB_NON_SHARE_BOARD_TITLE_KEYS or board_code == "F3":
            return Classification(ins, market, "other_non_equity", "excluded", "other_non_equity",
                                  f"IFB non-continuous/non-share board {ev.cgr_val_cot_title or board_code!r}")
        # cgrValCot F1/F2 identify first/second IFB. Newer SME/Novafarin
        # share boards and the Agreement Market may expose different short
        # codes; their explicit cgrValCotTitle is the verified evidence.
        # Unknown codes/titles remain review (fail-closed).
        if cgrt_key in _IFB_ELIGIBLE_BOARD_TITLE_KEYS:
            pass
        elif board_code in _IFB_ELIGIBLE_CGR_CODES:
            pass
        elif board_code:
            return Classification(ins, market, "unclassified", "review", "unclassified",
                                  f"IFB board code {board_code!r} has no verified share-market title")
        else:
            return Classification(ins, market, "unclassified", "review", "unclassified",
                                  "IFB submarket code/title is missing or not a verified share board")
    if market == "PROFESSIONAL":
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              "TSETMC flow 19 professional market is kept separate pending admission verification")
    if unmapped:
        return Classification(ins, "UNKNOWN", "unclassified", "review", "unclassified",
                              f"board label {ev.flow_title!r} has no operator-verified mapping")
    if conflict:
        return Classification(ins, "UNKNOWN", "unclassified", "review", "unclassified",
                              f"board label {ev.flow_title!r} disagrees with market-watch "
                              f"flow {ev.mw_flow}; conflicting market evidence")
    if not t:
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              "no instrument title in market watch, info or identity; "
                              "ordinary-equity status cannot be verified")
    if market in ("TSE", "IFB", "IFB_BASE"):
        if ev.flow_title:
            basis = f"board label {ev.flow_title!r} is operator-mapped to {market}"
        else:
            basis = (f"no board label; market-watch flow {ev.mw_flow} indicates {market} "
                     f"(info {ev.info_status})")
        return Classification(ins, market, "ordinary_equity", "eligible", "ordinary_equity", basis)
    if market == "OTHER":
        return Classification(ins, market, "unclassified", "review", "unclassified",
                              "non-equity board with no positive instrument-type evidence; "
                              "ordinary-equity status cannot be verified")
    if ev.info_status in ("not_found", "failed", "unparseable"):
        return Classification(ins, "UNKNOWN", "unclassified", "review", "unclassified",
                              f"GetInstrumentInfo unavailable ({ev.info_status}) and no "
                              "market-watch flow; market cannot be established")
    return Classification(ins, "UNKNOWN", "unclassified", "review", "unclassified",
                          "no board label in the instrument payloads and no market-watch "
                          "flow; market cannot be established")


@dataclass
class UniverseResult:
    eligible: list[Classification]
    excluded: list[Classification]
    review: list[Classification]
    duplicates_removed: int
    ambiguous_symbols: int
    flow_title_values: dict[str, int]

    @property
    def counts(self) -> dict:
        decisions = {
            "eligible": self.eligible,
            "excluded": self.excluded,
            "review": self.review,
        }
        category_counts = {
            decision: dict(Counter(c.category for c in rows))
            for decision, rows in decisions.items()
        }
        market_counts = {
            decision: dict(Counter(c.market for c in rows))
            for decision, rows in decisions.items()
        }
        return {
            "total_discovered": sum(len(rows) for rows in decisions.values()),
            "eligible_tse": sum(1 for c in self.eligible if c.market == "TSE"),
            "eligible_ifb": sum(1 for c in self.eligible if c.market == "IFB"),
            "eligible_ifb_base": sum(1 for c in self.eligible if c.market == "IFB_BASE"),
            "eligible_etf": sum(1 for c in self.eligible if c.kind == "exchange_traded_fund"),
            "eligible_total": len(self.eligible),
            "eligible_by_market": market_counts["eligible"],
            "excluded_by_market": market_counts["excluded"],
            "review_by_market": market_counts["review"],
            "eligible_by_category": category_counts["eligible"],
            "excluded_by_category": category_counts["excluded"],
            "review_by_category": category_counts["review"],
            "review": len(self.review),
            "duplicates_removed": self.duplicates_removed,
            "ambiguous_symbols": self.ambiguous_symbols,
        }


def select_universe(evidences: list[Evidence], flow_title_markets: Mapping[str, str]) -> UniverseResult:
    """Classify a discovery batch.  Order-preserving; first row per
    ins_code wins, later duplicates are counted, never merged."""
    seen: set[str] = set()
    eligible, excluded, review = [], [], []
    flow_values: Counter = Counter()
    by_symbol: dict[str, set[str]] = {}
    duplicates = 0
    for ev in evidences:
        if ev.ins_code in seen:
            duplicates += 1
            continue
        seen.add(ev.ins_code)
        if ev.flow_title:
            flow_values[ev.flow_title] += 1
        if ev.symbol:
            by_symbol.setdefault(normalize_fa(ev.symbol), set()).add(ev.ins_code)
        c = classify(ev, flow_title_markets)
        {"eligible": eligible, "excluded": excluded, "review": review}[c.decision].append(c)
    ambiguous = sum(1 for codes in by_symbol.values() if len(codes) > 1)
    return UniverseResult(eligible, excluded, review, duplicates, ambiguous, dict(flow_values))


def load_market_mapping(path: str | Path | None) -> dict[str, str]:
    """Load the operator-verified board-label mapping.

    File format (JSON)::

        {"flow_title_markets": {"<board label>": "TSE" | "IFB" | "IFB_BASE" | "OTHER"}}

    A missing file means an empty mapping (every board label is
    unmapped, hence review).  A present but invalid file is a
    loud error: a half-read mapping must never silently narrow the
    universe.  Note: with an empty mapping, an instrument with no
    board label at all can still be eligible via its market-watch
    flow (the flow/label correspondence is verified evidence); every
    instrument that carries a label stays in review until that label
    is mapped.
    """
    if path is None:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"equity market mapping {p} is not readable JSON: {e}") from e
    raw = data.get("flow_title_markets") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        raise ValueError(f"equity market mapping {p} must contain an object 'flow_title_markets'")
    mapping = {}
    for label, market in raw.items():
        if market not in ("TSE", "IFB", "IFB_BASE", "OTHER", "COMMODITY", "ENERGY",
                      "FUNDS", "PROFESSIONAL"):
            raise ValueError(f"equity market mapping {p}: label {label!r} maps to {market!r}, "
                             "expected TSE, IFB, IFB_BASE, OTHER, COMMODITY, ENERGY, FUNDS or PROFESSIONAL")
        mapping[str(label)] = market
    return mapping
