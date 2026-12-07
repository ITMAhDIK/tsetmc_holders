"""Capital events: the share-change feed, price adjustments and events derived from dated issued shares.

Why events can be missing from the feed
---------------------------------------
For the regression instrument (an exchange-traded fund) the issued-unit count tripled and
then grew 1.5x on three dates, yet the feed returned zero events.  The feed carries company
capital events; fund unit issuance is not reported there.  The dated issued-share series
(``collectors/total_shares.py``) is therefore used as an independent authoritative source, and
every discrepancy between the two is reported instead of hidden.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from config import Config
from database.repository import Repository
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ShareChange, TsetmcError
from services.history import CorpAction, derive_corporate_actions
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal

SHARE_COUNT_TYPES = {"capital_increase", "capital_decrease", "share_count_change",
                     "issued_shares_increase", "issued_shares_decrease"}


@dataclass
class FeedResult:
    changes: list[ShareChange] = field(default_factory=list)
    ok: bool = False
    structure: str = "not_requested"       # list | empty_list | null_wrapper | unrecognised | http_404 | failed
    url: str = ""
    adjustments: list[dict] = field(default_factory=list)
    # BUG-012C: the price-adjustment fetch had no success flag at all -- a
    # failure was only an ``info`` issue, so finalize could not tell a
    # successful empty adjustment list from a failed fetch.  True only when
    # the price-adjustment endpoint returned a parseable response.
    price_adjust_ok: bool = False


def collect_feed(client: TsetmcClient, repo: Repository, cfg: Config, company: dict, issue) -> FeedResult:
    ins, sym = company["ins_code"], company["symbol"]
    out = FeedResult(url=ep.instrument_share_change(cfg, ins))
    try:
        res = client.get(out.url, endpoint="instrument_share_change", cache="ttl", symbol=sym, ins_code=ins)
        if not res.found:
            out.structure = "http_404"
            repo.set_coverage(ins, "instrument_share_change", "all", "http_404", 0)
        else:
            parsed = parser.parse_share_changes(loads_decimal(res.body))
            for idx, reason, raw in parsed.bad:
                issue("warning", "bad_share_change_row", f"row {idx}: {reason}", raw=raw)
            out.changes, out.ok, out.structure = parsed.items, True, parsed.structure
            repo.set_coverage(ins, "instrument_share_change", "all", "ok_" + parsed.structure, len(parsed.items),
                              f"{len(res.body)} bytes")
    except TsetmcError as e:
        out.structure = "unrecognised" if e.__class__.__name__ == "ParseError" else "failed"
        repo.set_coverage(ins, "instrument_share_change", "all", out.structure, 0, str(e)[:200])
        issue("warning", "share_change_feed_" + out.structure, str(e))

    purl = ep.price_adjust_list(cfg, ins)
    try:
        res = client.get(purl, endpoint="price_adjust_list", cache="ttl", symbol=sym, ins_code=ins)
        if res.found:
            out.price_adjust_ok = True
            parsed = parser.parse_price_adjustments(loads_decimal(res.body))
            for idx, reason, raw in parsed.bad:
                issue("warning", "bad_price_adjust_row", f"row {idx}: {reason}", raw=raw)
            repo.upsert_price_adjustments(ins, [dict(date=p.date.isoformat(),
                p_closing_adjusted=p.p_closing_adjusted, p_closing_not_adjusted=p.p_closing_not_adjusted,
                corporate_type_code=p.corporate_type_code, raw=p.raw) for p in parsed.items], purl)
            for p in parsed.items:
                ratio = (p.p_closing_adjusted / p.p_closing_not_adjusted
                         if p.p_closing_adjusted and p.p_closing_not_adjusted else None)
                out.adjustments.append(dict(
                    date=p.date.isoformat(), action_type="price_adjustment", source_endpoint="ClosingPrice/GetPriceAdjustList",
                    source_url=purl, ratio=ratio.quantize(Decimal("0.000001")) if ratio else None,
                    verification_status="source_feed",
                    detail=(f"closing {p.p_closing_not_adjusted} -> adjusted {p.p_closing_adjusted}; "
                            f"corporateTypeCode={p.corporate_type_code}"),
                    notes="price event only (dividends/rights also appear here); does not change holders' share counts"))
    except TsetmcError as e:
        issue("info", "price_adjust_feed_failed", str(e))
    get_logger().info("Share-change feed: %s (%d events); price adjustments: %d", out.structure, len(out.changes), len(out.adjustments))
    return out


def finalize_actions(repo: Repository, company: dict, feed: FeedResult, derived: list[dict], issue,
                     window_days: int = 7) -> list[dict]:
    """Merge feed events and derived events; store them; return the records.

    BUG-012C: persistence is category-scoped, never a whole-table replace.
    Each category is upserted only when it was successfully collected, and
    other categories are left untouched:

    * feed records (source_endpoint Instrument/GetInstrumentShareChange):
      written only when ``feed.ok`` is True.  A failed, 404, or
      unrecognised feed therefore preserves previously stored feed events,
      and a successful empty feed (list/empty_list/null_wrapper) writes
      nothing instead of deleting them -- empty is not treated as
      authoritative deletion, because the feed is documented incomplete
      for some instruments (funds) even when it succeeds.
    * derived records (source_endpoint Instrument/GetInstrumentHistory):
      always upserted, never deleted here.  A derived list recomputed
      from unavailable share-count data may omit a previously derived
      event (its date was unobserved this run); upsert-only preserves it.
      A valid derived update still corrects its own row by primary key.
      A derived event that is genuinely contradicted by later observed
      data therefore lingers and needs a manual correction path -- the
      same deliberate tradeoff as the Stage 22 share-count upsert.
    * price adjustments (source_endpoint ClosingPrice/GetPriceAdjustList):
      written only when ``feed.price_adjust_ok`` is True.  A failed or
      404 adjustment fetch preserves prior adjustment records.
    """
    ins = company["ins_code"]
    records: list[dict] = []
    unmatched = list(derived)
    for a in derive_corporate_actions(feed.changes):
        match = next((d for d in unmatched if d["new_total_shares"] == a.new_total
                      and abs((dt.date.fromisoformat(d["date"]) - a.date).days) <= window_days), None)
        if match:
            unmatched.remove(match)
        inc = (a.new_total or 0) > (a.old_total or 0)
        amount = (a.new_total - a.old_total) if (a.new_total and a.old_total) else None
        records.append(dict(
            date=a.date.isoformat(), event_date=a.date.isoformat(), effective_date=a.date.isoformat(),
            action_type=a.action_type, old_total_shares=a.old_total, new_total_shares=a.new_total,
            share_change_amount=amount, ratio=a.ratio,
            source="TSETMC Instrument/GetInstrumentShareChange", source_endpoint="Instrument/GetInstrumentShareChange",
            source_url=feed.url,
            verification_status="source_feed+confirmed_by_dated_counts" if match else "source_feed",
            detail=("total share count changed; the feed does not say whether this is a capital increase, bonus issue or split"
                    if inc or a.action_type == "capital_decrease" else None),
            notes=("the feed supplies one date; treated as the effective date (announcement date not provided)"
                   + ("; matches the dated issued-share series" if match else ""))))
    for d in unmatched:
        records.append(d)
        if feed.ok:
            issue("warning", "feed_misses_event",
                  f"dated issued shares changed {d['old_total_shares']:,} -> {d['new_total_shares']:,} effective {d['effective_date']} "
                  f"but the share-change feed ({feed.structure}, {len(feed.changes)} events) does not list it", date=d["date"])
    for adj in feed.adjustments:
        adj.setdefault("event_date", adj["date"])
        adj.setdefault("effective_date", adj["date"])
        records.append(adj)
    # Category-scoped persistence: split the merged records by their
    # source_endpoint and upsert only the categories that were actually
    # collected successfully in this run.  Records from any other category
    # (including a failed category in this same run) are never touched.
    feed_records = [r for r in records if r["source_endpoint"] == "Instrument/GetInstrumentShareChange"]
    derived_records = [r for r in records if r["source_endpoint"] == "Instrument/GetInstrumentHistory"]
    adj_records = [r for r in records if r["source_endpoint"] == "ClosingPrice/GetPriceAdjustList"]
    other_records = [r for r in records if r["source_endpoint"] not in
                     ("Instrument/GetInstrumentShareChange", "Instrument/GetInstrumentHistory",
                      "ClosingPrice/GetPriceAdjustList")]
    if feed.ok:
        repo.upsert_corporate_actions(ins, feed_records)
    repo.upsert_corporate_actions(ins, derived_records)
    if feed.price_adjust_ok:
        repo.upsert_corporate_actions(ins, adj_records)
    # Defensive: finalize currently produces only the three categories
    # above, so this is a no-op; it prevents a future category from being
    # silently dropped by the split.
    repo.upsert_corporate_actions(ins, other_records)
    return records


def to_corp_actions(records: list[dict]) -> list[CorpAction]:
    """Share-count-changing records -> CorpAction objects used to flag holdings rows."""
    out = []
    for r in records:
        if r["action_type"] not in SHARE_COUNT_TYPES:
            continue
        old, new = r.get("old_total_shares"), r.get("new_total_shares")
        ratio = Decimal(new) / Decimal(old) if old and new else None
        out.append(CorpAction(dt.date.fromisoformat(r["effective_date"]), r["action_type"], old, new, ratio))
    return sorted(out, key=lambda a: a.date)
