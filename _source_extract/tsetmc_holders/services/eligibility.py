"""Centralized download eligibility gate (fail-closed).

One authoritative check every collection entry point must pass BEFORE
any price, issued-share, shareholder, or historical API request:

    eligible = market in (TSE, IFB, IFB_BASE) AND kind in (ordinary_equity, exchange_traded_fund)

Anything else -- a call or put option, a non-ETF fund, a debt security, a right,
a future, a commodity instrument, an unclassified or ambiguous instrument,
or an instrument with no classification evidence at all -- is refused.
Unknown means ineligible: the gate never assumes an unclassified
instrument is an ordinary share.

Evidence order for one instrument:
  1. The stored ``equity_universe`` row (no network).  This is the normal
     path: discovery already classified the market watch.
  2. Metadata-only classification (market watch + GetInstrumentInfo,
     plus a conditional GetInstrumentIdentity label when info carries
     none).  No historical endpoint is touched.  The fresh
     classification is stored in ``equity_universe`` so later runs use
     path 1.  This path is allowed only when the caller permits metadata
     requests (live collection); the history-recovery dry-run passes
     ``metadata_allowed=False`` and stays zero-network.

The mapping itself is load-bearing: :func:`require_mapping` refuses to
start collection when ``equity_markets.json`` is missing, empty, or
invalid, instead of falling back to the unrestricted universe.  Only
``--discover-equities`` (a metadata census, not collection) and the
network-free export paths are exempt from that refusal.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ParseError, TsetmcError
from services.universe import Evidence, classify, load_market_mapping
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal
from utils.text import normalize_fa, to_ascii_digits

ELIGIBLE_EQUITY_MARKETS = ("TSE", "IFB", "IFB_BASE")
ELIGIBLE_ETF_MARKETS = ("TSE", "IFB", "IFB_BASE", "FUNDS")


class MappingRefusal(ValueError):
    """The board-label mapping cannot support collection: refuse to start."""


def require_mapping(mapping_path) -> dict:
    """Load the operator-verified mapping, or refuse collection.

    Missing file, empty mapping, and invalid content are all fatal:
    without a verified mapping there is no way to tell a TSE/IFB share
    from an option or a bond, so starting would mean silently falling
    back to the unrestricted universe -- exactly what the gate exists
    to prevent.
    """
    path = Path(mapping_path)
    if not path.is_file():
        raise MappingRefusal(
            f"market mapping file is missing: {path} -- refusing to start collection; "
            "record the verified board labels in equity_markets.json first")
    try:
        mapping = load_market_mapping(path)
    except ValueError as e:
        raise MappingRefusal(
            f"market mapping file is invalid: {path}: {e} -- refusing to start collection") from e
    if not mapping:
        raise MappingRefusal(
            f"market mapping file is empty: {path} -- refusing to start collection; "
            "an empty mapping classifies every labelled instrument as review, so no "
            "instrument could pass the gate")
    return mapping


def is_eligible_decision(market: str | None, kind: str | None, decision: str | None) -> bool:
    """Use separate verified market rules for ordinary shares and ETFs."""
    if decision != "eligible":
        return False
    if kind == "ordinary_equity":
        return market in ELIGIBLE_EQUITY_MARKETS
    if kind == "exchange_traded_fund":
        return market in ELIGIBLE_ETF_MARKETS
    return False


@dataclass
class GateDecision:
    ins_code: str | None
    symbol: str | None
    eligible: bool
    market: str
    category: str
    reason: str
    source: str  # "universe" | "metadata" | "unresolved"


def _ci(d: dict, name: str):
    """Case-insensitive dict read (mirrors services/equities._ci)."""
    for k, v in d.items():
        if k.lower() == name.lower():
            return v
    return None


class EligibilityGate:
    """The one gate.  Constructed once per run from a validated mapping
    and shared by every collection entry point in that run."""

    def __init__(self, repo, client, cfg, mapping: dict):
        self.repo = repo
        self.client = client
        self.cfg = cfg
        self.mapping = mapping
        self.log = get_logger()
        self._by_ins: dict[str, dict] | None = None
        self._by_symbol: dict[str, list[dict]] | None = None

    # ------------------------------------------------------------ universe
    def _universe_maps(self):
        if self._by_ins is None:
            by_ins: dict[str, dict] = {}
            by_symbol: dict[str, list[dict]] = {}
            for row in self.repo.get_universe():
                by_ins[row["ins_code"]] = row
                if row["symbol"]:
                    by_symbol.setdefault(normalize_fa(row["symbol"]), []).append(row)
            self._by_ins, self._by_symbol = by_ins, by_symbol
        return self._by_ins, self._by_symbol

    def _from_row(self, row: dict) -> GateDecision:
        market, kind, decision = row["market"], row["kind"], row["decision"]
        eligible = is_eligible_decision(market, kind, decision)
        reason = row.get("classification_reason") or (
            f"stored classification: market={market} kind={kind} decision={decision}")
        if not eligible:
            reason = f"not an eligible listed equity/ETF: {reason}"
        return GateDecision(row["ins_code"], row["symbol"], eligible, market, kind,
                            reason, "universe")

    # ------------------------------------------------------------ metadata
    def _fetch_market_watch_refs(self):
        res = self.client.get(ep.market_watch(self.cfg), endpoint="market_watch", cache="ttl")
        if not res.found:
            return None
        return parser.parse_market_watch(loads_decimal(res.body))

    def _fetch_info(self, ins: str, symbol: str | None):
        """Mirror of discovery's _fetch_info: (info_or_None, status)."""
        try:
            res = self.client.get(ep.instrument_info(self.cfg, ins), endpoint="instrument_info",
                                  cache="ttl", symbol=symbol, ins_code=ins)
            if not res.found:
                return None, "not_found"
            return parser.parse_instrument_info(loads_decimal(res.body)), "ok"
        except ParseError:
            return None, "unparseable"
        except TsetmcError:
            return None, "failed"

    def _fetch_identity_label(self, ins: str, symbol: str | None):
        try:
            res = self.client.get(ep.instrument_identity(self.cfg, ins),
                                  endpoint="instrument_identity", cache="ttl",
                                  symbol=symbol, ins_code=ins)
            if not res.found:
                return None, None
            body = loads_decimal(res.body)
            d = body.get("instrumentIdentity") if isinstance(body, dict) else None
            if not isinstance(d, dict):
                return None, None
            return _ci(d, "flowTitle"), _ci(d, "cgrValCot")
        except (ParseError, TsetmcError):
            return None, None

    def _from_metadata(self, symbol_or_ins, ins: str | None, mw_ref) -> GateDecision:
        ref = mw_ref
        if ref is None:
            try:
                refs = self._fetch_market_watch_refs()
            except (ParseError, TsetmcError) as e:
                return GateDecision(ins, str(symbol_or_ins), False, "UNKNOWN", "unclassified",
                                    f"market-watch lookup failed ({e}); no classification evidence (fail-closed)",
                                    "unresolved")
            if refs is None:
                return GateDecision(ins, str(symbol_or_ins), False, "UNKNOWN", "unclassified",
                                    "market watch unavailable; no classification evidence (fail-closed)",
                                    "unresolved")
            norm = normalize_fa(str(symbol_or_ins))
            matches = [r for r in refs
                       if (ins and r.ins_code == ins)
                       or (not ins and normalize_fa(r.symbol or "") == norm)]
            if len({r.ins_code for r in matches}) != 1:
                return GateDecision(ins, str(symbol_or_ins), False, "UNKNOWN", "unclassified",
                                    "no unique market-watch match; ambiguous or unknown instrument (fail-closed)",
                                    "unresolved")
            ref = matches[0]
            ins = ref.ins_code
        elif ins is None:
            ins = ref.ins_code
        info, status = self._fetch_info(ins, ref.symbol)
        flow_title = info.flow_title if info else None
        cgr = info.cgr_val_cot if info else None
        if info is not None and flow_title is None:
            flow_title, cgr2 = self._fetch_identity_label(ins, ref.symbol)
            cgr = cgr if cgr is not None else cgr2
        ev = Evidence(
            ins_code=ins, symbol=(info.symbol if info and info.symbol else None) or ref.symbol,
            name=(info.name if info and info.name else None) or ref.name,
            cisin=(info.cisin if info and info.cisin else None) or ref.cisin,
            flow_title=flow_title, cgr_val_cot=cgr,
            cgr_val_cot_title=info.cgr_val_cot_title if info else None,
            mw_flow=ref.flow,
            etf_issued_units=info.etf_issued_units if info else None,
            nav=info.nav if info else None, info_status=status)
        cls = classify(ev, self.mapping)
        self.repo.upsert_universe(ev, cls)
        self._by_ins = self._by_symbol = None  # fresh row; rebuild maps on next check
        self.log.info("Gate: %s classified from metadata and stored: %s/%s (%s)",
                      ev.symbol or ins, cls.market, cls.category, cls.decision)
        eligible = is_eligible_decision(cls.market, cls.category, cls.decision)
        reason = cls.reason if eligible else f"not an eligible ordinary equity: {cls.reason}"
        return GateDecision(ins, ev.symbol, eligible, cls.market, cls.category, reason, "metadata")

    # ------------------------------------------------------------ entry point
    def check(self, symbol_or_ins, mw_ref=None, metadata_allowed: bool = True) -> GateDecision:
        """Classify one instrument and apply the eligibility rule.

        No historical endpoint is ever touched here: the universe path
        is local, and the metadata path uses only the market watch,
        GetInstrumentInfo, and (conditionally) GetInstrumentIdentity.
        """
        text = to_ascii_digits(str(symbol_or_ins).strip())
        norm = normalize_fa(text)
        by_ins, by_symbol = self._universe_maps()
        ins: str | None = None
        row = None
        if text.isdigit() and len(text) >= 10:
            ins = text
            row = by_ins.get(text)
        else:
            cands = by_symbol.get(norm, [])
            if len({c["ins_code"] for c in cands}) == 1:
                row = cands[0]
                ins = row["ins_code"]
            elif len(cands) > 1:
                return GateDecision(None, str(symbol_or_ins), False, "UNKNOWN", "unclassified",
                                    f"symbol {symbol_or_ins} matches several instruments; "
                                    "pass an insCode instead (fail-closed)", "unresolved")
        if row is not None:
            return self._from_row(row)
        if not metadata_allowed or self.client is None:
            return GateDecision(ins, str(symbol_or_ins), False, "UNKNOWN", "unclassified",
                                "no stored classification and metadata lookup is not allowed here; "
                                "run --discover-equities first (fail-closed)", "unresolved")
        return self._from_metadata(symbol_or_ins, ins, mw_ref)
