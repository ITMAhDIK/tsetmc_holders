"""Daily prices -> trading-day calendar (real trading days only)."""
from __future__ import annotations

from config import Config
from database.repository import Repository
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import DailyPrice, TsetmcError
from services.validation import validate_prices
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal


def check_price_history_gate(client: TsetmcClient, repo: Repository, cfg: Config, company: dict,
                             prices: list[DailyPrice], issue) -> str:
    """BUG-012B: validate a price list BEFORE it may replace stored history.

    Returns a human note (also stored in companies.price_depth_note by the
    caller-facing ``cross_check_price_depth`` wrapper).  Raises TsetmcError
    -- before any write -- when the new list is provably incomplete:

    * empty list with stored trading days: ``closingPriceDaily: null`` and
      all-rows-invalid both produce an empty validated list, and neither is
      evidence that a listed instrument's history vanished;
    * stored dates missing from the new list: trading days are immutable
      history, so a complete new list must contain every previously stored
      date for the instrument, regardless of API pagination (no row-count
      threshold is used, and ``top=0`` completeness is never assumed);
    * legacy earliest earlier than the API earliest: the independent
      InstTradeHistory endpoint proves truncation, even when the new list
      still contains all stored dates (e.g. stored history was itself
      previously truncated).

    What this gate does NOT prove (documented limitation): a truncated list
    that still contains all stored dates cannot be detected when the legacy
    endpoint is unavailable or itself truncated, and a bad row for a date
    that was never stored is invisible to the stored-containment check
    (it is still reported as a ``bad_price_row`` issue by the caller).
    In those cases the gate passes and the replacement proceeds -- it is a
    conservative guard against provable incompleteness, not a proof of
    completeness.  Legacy unavailability alone never blocks a write, or a
    legacy outage would block all price collection.
    """
    ins = company["ins_code"]
    stored_dates = {r["date"] for r in repo.get_trading_days(ins)}
    new_dates = {p.date.isoformat() for p in prices}
    if not prices:
        if stored_dates:
            raise TsetmcError(
                f"empty daily price list for {company['symbol']} with {len(stored_dates)} stored "
                f"trading days; refusing to clear history")
        return "empty price list, no stored history"
    missing = sorted(stored_dates - new_dates)
    if missing:
        raise TsetmcError(
            f"daily price list is missing {len(missing)} previously stored dates "
            f"(earliest {missing[0]}); refusing to replace history")
    if not cfg.price_crosscheck:
        return "cross-check disabled"
    url = ep.legacy_trade_history(cfg, ins)
    try:
        res = client.get(url, endpoint="legacy_trade_history", expect="text", cache="ttl",
                         symbol=company["symbol"], ins_code=ins)
        legacy = parser.parse_legacy_trade_history(res.body).items if res.found else []
    except TsetmcError as e:
        note = f"legacy cross-check unavailable ({e})"
        issue("info", "price_depth_crosscheck_unavailable", str(e))
        return note
    if not legacy:
        return "legacy cross-check returned no rows"
    l_first = min(x.date for x in legacy)
    api_first = prices[0].date
    if l_first < api_first:
        raise TsetmcError(
            f"TRUNCATED: legacy endpoint has data from {l_first} ({len(legacy)} rows) but the daily-price API "
            f"starts {api_first} ({len(prices)} rows)")
    return (f"consistent: earliest {api_first} (API, {len(prices)} rows) vs {l_first} (legacy, {len(legacy)} rows)")


def collect_prices(client: TsetmcClient, repo: Repository, cfg: Config, company: dict, issue) -> list[DailyPrice]:
    url = ep.closing_price_daily_list(cfg, company["ins_code"], 0)
    res = client.get(url, endpoint="closing_price_daily_list", cache="ttl",
                     symbol=company["symbol"], ins_code=company["ins_code"])
    if not res.found:
        raise TsetmcError(f"no daily price list for {company['symbol']} (404)")
    parsed = parser.parse_daily_prices(loads_decimal(res.body))
    for idx, reason, raw in parsed.bad:
        issue("error", "bad_price_row", f"row {idx}: {reason}", raw=raw)
    prices = validate_prices(parsed.items, issue)
    # BUG-012B: the gate runs BEFORE replace_trading_days, so a provably
    # incomplete list raises here and stored history is never touched.
    # Previously the only cross-check ran in the pipeline after the replace.
    note = check_price_history_gate(client, repo, cfg, company, prices, issue)
    repo.replace_trading_days(company["ins_code"], prices, url)
    repo.update_company(company["ins_code"], price_depth_note=note)
    n_trading = sum(1 for p in prices if p.is_trading_day)
    get_logger().info("Prices: %d records, %d trading days, %s .. %s", len(prices), n_trading,
                      prices[0].date if prices else "-", prices[-1].date if prices else "-")
    return prices


def cross_check_price_depth(client: TsetmcClient, repo: Repository, cfg: Config, company: dict,
                            prices: list[DailyPrice], issue) -> str:
    """Independent check that the daily price list is not truncated.

    Kept for the pipeline call path and for direct callers: it runs the
    same gate as ``collect_prices`` but, instead of raising, returns the
    failure as a note and an error issue.  It never writes trading days
    itself.  When called from the pipeline after ``collect_prices``, the
    gate has already passed, so this re-check is diagnostic only and will
    pass against the just-written history.
    """
    try:
        note = check_price_history_gate(client, repo, cfg, company, prices, issue)
    except TsetmcError as e:
        note = str(e)
        issue("error", "price_history_truncated", note)
    repo.update_company(company["ins_code"], price_depth_note=note)
    get_logger().info("Price depth check: %s", note)
    return note
