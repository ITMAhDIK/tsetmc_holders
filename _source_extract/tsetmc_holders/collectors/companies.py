"""Symbol resolution (symbol / insCode -> company) and the full instrument list."""
from __future__ import annotations

from config import Config
from database.repository import Repository
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef, TsetmcError
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal
from utils.text import normalize_fa, to_ascii_digits


class SymbolNotFound(TsetmcError):
    pass


class AmbiguousSymbol(TsetmcError):
    pass


def _arabic_form(s: str) -> str:
    return s.replace("\u06cc", "\u064a").replace("\u06a9", "\u0643")


def resolve_symbol(client: TsetmcClient, repo: Repository, cfg: Config, symbol: str) -> dict:
    log = get_logger()
    text = to_ascii_digits(symbol.strip())
    norm = normalize_fa(text)
    if text.isdigit() and len(text) >= 10:            # an insCode was given directly
        ins_code = text
        cached = repo.get_company(ins_code)
        if cached and not cfg.force_refresh:
            return cached
        ref = InstrumentRef(ins_code, None, None)
    else:
        # BUG-004: find_company_by_symbol raises AmbiguousSymbol when several
        # distinct companies share this normalized symbol, so the cached path
        # can no longer silently return an arbitrary first row -- and the
        # check runs before the force_refresh branch below, so a refresh
        # cannot bypass it either.  A unique match still returns here, and a
        # missing match falls through to the live search, which has its own
        # ambiguity check.
        cached = repo.find_company_by_symbol(norm)
        if cached and not cfg.force_refresh:
            return cached
        refs: list[InstrumentRef] = []
        for q in dict.fromkeys([text, _arabic_form(text)]):
            res = client.get(ep.instrument_search(cfg, q), endpoint="instrument_search", cache="ttl", symbol=symbol)
            if res.found:
                refs = parser.parse_search(loads_decimal(res.body))
            exact = [r for r in refs if normalize_fa(r.symbol) == norm]
            if exact:
                break
        else:
            exact = []
        if not exact:
            raise SymbolNotFound(f"no exact symbol match for {symbol!r} (candidates: "
                                 f"{[ (r.symbol, r.ins_code) for r in refs][:5]})")
        if len({r.ins_code for r in exact}) > 1:
            raise AmbiguousSymbol(f"{symbol!r} matches several instruments: "
                                  f"{[(r.symbol, r.name, r.ins_code) for r in exact]} - pass the insCode instead")
        ref = exact[0]

    identity_url = ep.instrument_identity(cfg, ref.ins_code)
    try:
        res = client.get(identity_url, endpoint="instrument_identity", cache="ttl", symbol=symbol, ins_code=ref.ins_code)
        if res.found:
            ident = parser.parse_identity(loads_decimal(res.body))
            ref = InstrumentRef(ref.ins_code, ident.symbol or ref.symbol, ident.name or ref.name,
                                ident.cisin or ref.cisin, ident.total_shares or ref.total_shares)
    except TsetmcError as e:                           # identity is helpful, not fatal
        log.warning("identity lookup failed for %s: %s", ref.ins_code, e)
    if not ref.symbol:
        raise SymbolNotFound(f"could not determine the symbol of insCode {ref.ins_code}")
    repo.upsert_company(ref, normalize_fa(ref.symbol), identity_url)
    return repo.get_company(ref.ins_code)


def list_all_instruments(client: TsetmcClient, cfg: Config) -> list[InstrumentRef]:
    res = client.get(ep.market_watch(cfg), endpoint="market_watch", cache="ttl")
    if not res.found:
        raise TsetmcError("market watch returned 404")
    refs = parser.parse_market_watch(loads_decimal(res.body))
    seen, out = set(), []
    for r in refs:
        if r.symbol and r.ins_code not in seen:
            seen.add(r.ins_code)
            out.append(r)
    return out
