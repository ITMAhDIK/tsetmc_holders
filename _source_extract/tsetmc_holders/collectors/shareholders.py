"""Holder discovery: current holders + a dated snapshot of EVERY exchange day (resumable).

Sources
-------
* ``GetInstrumentShareHolderLast``  -> current holders with their STABLE id (scheme ``share_id``)
  and name; this is the key ``GetShareHolderHistory`` accepts.
* ``Shareholder/{insCode}/{dEven}`` -> the list for date D.  In recorded samples a response holds
  rows labelled with two dates (D and a neighbouring one); every row is stored under its OWN date
  label and the neighbouring date is marked as covered, so a full-history run needs about one
  request per two exchange days.  Its ids are record-level (scheme ``ondate_share_id``).

Every source row is persisted unchanged (``source_observations``) with its raw JSON, ids and date
label.  Coverage per requested date is recorded in ``collection_coverage``: a date is "done" only
when the response contained rows - HTTP 200 alone proves nothing.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from config import Config
from database.repository import Repository, utcnow
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import HolderRow, ParseError, TsetmcError
from services.history import CorpAction
from services.identity import SCHEME_ONDATE, SCHEME_SHARE, HolderKey, IdentityService
from services.validation import check_shares_value
from utils.dates import date_to_deven
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal

ENDPOINT_ON_DATE = "shareholders_on_date"


@dataclass
class Discovery:
    last_rows: list[tuple[HolderKey, HolderRow]] = field(default_factory=list)
    keys: set[HolderKey] = field(default_factory=set)          # stable keys from the current list
    requested: int = 0
    skipped_covered: int = 0
    empty_responses: int = 0
    # Stage 38 (reporting only): empty responses split by the trading status
    # of the requested date.  The split changes no request, skip, cache or
    # coverage rule: status stays "empty" for all three, and the three
    # counters always sum to empty_responses.  "unknown" is used when the
    # caller did not supply a trading-day map (existing direct callers and
    # older tests), so an absent map is never silently counted as trading.
    empty_trading: int = 0
    empty_nontrading: int = 0
    empty_unknown: int = 0
    # Stage 39: dates selected for targeted empty refetch (in-scope
    # dates whose coverage was "empty" when the run started) and how
    # many of them were actually requested.  Both are 0 on a normal run.
    refetch_empty_selected: int = 0
    refetch_empty_requested: int = 0
    failed: int = 0
    dates_with_rows: set[dt.date] = field(default_factory=set)


def select_snapshot_dates(days: list[dt.date], actions: list[CorpAction], mode: str, step: int,
                          lo: dt.date | None = None, hi: dt.date | None = None) -> list[dt.date]:
    td = sorted(d for d in days if (lo is None or d >= lo) and (hi is None or d <= hi))
    if mode == "none" or not td:
        return []
    if mode == "full":
        return td
    chosen = {td[0], td[-1]} | set(td[::step])
    for a in actions:
        before = [d for d in td if d < a.date]
        after = [d for d in td if d >= a.date]
        if before:
            chosen.add(before[-1])
        if after:
            chosen.add(after[0])
    return sorted(chosen)


def _is_final(day: dt.date) -> bool:
    return day < dt.date.today() - dt.timedelta(days=5)


def _store(repo: Repository, ins: str, endpoint: str, url: str, request_ref: str, key: HolderKey, row: HolderRow,
          row_day: dt.date, shares: int, retrieved: str, issue) -> None:
    res = repo.add_observation(dict(
        ins_code=ins, endpoint=endpoint, source_url=url, request_ref=request_ref, row_date=row_day.isoformat(),
        raw_holder_id=row.holder_id or None, raw_share_id=row.share_id or None, id_scheme=key.scheme, source_id=key.id,
        name=row.name, shares=shares, percent=row.percent, change_code=row.change_code,
        change_amount=row.change_amount, raw={**row.raw, "_extra_ids": row.extra_ids}, retrieved_at=retrieved))
    if res == "conflict":
        issue("error", "observation_conflict",
              f"{endpoint}: same id/date returned different share counts in two responses", date=row_day.isoformat(),
              scheme=key.scheme, sid=key.id, raw=row.raw)
    elif res == "invalid_date":
        # Unreachable for live callers (row_day is always a date), but
        # reported explicitly rather than silently dropped if it ever occurs.
        issue("error", "observation_invalid_date",
              f"{endpoint}: observation with no date was rejected", date=row_day.isoformat(),
              scheme=key.scheme, sid=key.id, raw=row.raw)
    # 'updated' is deliberately silent here: a metadata refresh (percent,
    # name, change, raw payload) with unchanged shares is routine, not
    # a conflict, and must not create a noisy error record.


def discover_holders(client: TsetmcClient, repo: Repository, cfg: Config, company: dict,
                     identity: IdentityService, snapshot_dates: list[dt.date], issue,
                     trading_days: dict[dt.date, bool] | None = None) -> Discovery:
    """Fetch dated snapshots.  ``trading_days`` is reporting-only: when
    supplied it maps each snapshot date to its is_trading_day flag (from
    the trading-day calendar the pipeline already built) so empty
    responses can be reported separately for trading and non-trading
    dates.  It never changes which dates are requested, skipped or
    cached, and an empty response is still an HTTP 200 with zero parsed
    holders, never a transport failure."""
    log = get_logger()
    ins, sym = company["ins_code"], company["symbol"]
    disc = Discovery()

    # ---- current holders (stable ids + names) ---------------------------------------------
    url = ep.shareholder_last(cfg, ins)
    try:
        res = client.get(url, endpoint="shareholder_last", cache="ttl", symbol=sym, ins_code=ins)
        if res.found:
            parsed = parser.parse_holders_last(loads_decimal(res.body))
            for idx, reason, raw in parsed.bad:
                issue("error", "bad_holder_row", f"shareholder_last row {idx}: {reason}", raw=raw)
            for row in parsed.items:
                key = identity.register(row, None, SCHEME_SHARE)
                if key:
                    disc.last_rows.append((key, row))
                    disc.keys.add(key)
                if row.extra_ids:
                    issue("info", "unrecognised_id_fields", f"row carries additional id fields {row.extra_ids}",
                          scheme=getattr(key, "scheme", None), sid=getattr(key, "id", None))
            repo.set_coverage(ins, "shareholder_last", "current", "ok", len(parsed.items))
        else:
            repo.set_coverage(ins, "shareholder_last", "current", "http_404", 0)
            repo.add_gap(ins_code=ins, reason="current-holders endpoint returned 404", endpoint="shareholder_last")
    except TsetmcError as e:
        repo.set_coverage(ins, "shareholder_last", "current", "failed", 0, str(e)[:200])
        issue("error", "shareholder_last_failed", str(e))
        repo.add_gap(ins_code=ins, reason=f"current-holders endpoint failed: {e}", endpoint="shareholder_last")
    log.info("Current holders found: %d", len(disc.last_rows))

    # Persist current holders as source observations so they serve as stable
    # anchors for identity cross-referencing with dated snapshot records.
    # Without these, share_id observations do not exist in source_observations,
    # the xref cannot link ondate_share_id -> share_id, and current holders
    # appear to have no daily history even when snapshot data exists for them.
    #
    # BUG-008: store one observation per distinct source row, with NO
    # deduplication by (normalised name, shares).  The old dedup dropped a
    # second masked individual ("شخص حقیقی") whose share count happened to
    # equal the first's, even though the two rows carry distinct
    # shareHolderShareID values and are therefore distinct holders under
    # the identity rules (identity is never derived from names; two ids
    # under one name stay separate unless one source row carried both).
    # This is safe, not merely loss-avoiding, for three reasons:
    # (1) persistence already dedupes on the right key: add_observation
    # keys a row by (ins_code, endpoint, id_scheme, source_id, row_date),
    # so a repeated listing of the same source id still stores once;
    # (2) xref already refuses an ambiguous match: build_xref counts a
    # record that matches several stable ids on (date, shares, name) as
    # ambiguous and links it to none of them, rather than picking one;
    # (3) a verified same-source-row link still overrides inference, so
    # independently supported links are unaffected.  Dropping a row to
    # hide an ambiguity only replaced an honest unlinked record with a
    # false unique match.
    #
    # BUG-010/011: the anchor date is the source row's own date, and the
    # anchor is stored regardless of snapshot_dates.  The old code used
    # snapshot_dates[-1] (the latest *historical* snapshot date), which
    # falsely backdated a current list whenever --to-date was in the past
    # or shares changed after the last snapshot, and it stored nothing at
    # all when snapshot_dates was empty (snapshot_mode=none), so a holder
    # known only from shareholder_last vanished from the build (which
    # iterates observations only, and whose shareholders sheet comes from
    # shareholder_company rows created by touch_seen in that loop).
    # Every other collector trusts the source row's date (history rows
    # use r.data_date; snapshot rows use row.data_date or the requested
    # day), and GetInstrumentShareHolderLast takes no date parameter, so
    # its rows are current as of the list itself: row.data_date (its
    # dEven) is the anchor date.  cfg.to_date is NOT used: it is a user
    # filter bound, not a source date, and may be None.  Only when
    # data_date is None (dEven missing/0) is the retrieval date (UTC,
    # matching retrieved_at) used, because a current list is current as
    # of retrieval and no snapshot date is involved.  Storing the anchor
    # gives a snapshot-free holder exactly one dated holdings row on its
    # source date plus a shareholders-sheet entry; no historical series
    # is manufactured, and no build change is needed for that.
    if disc.last_rows:
        now = utcnow()
        retrieval_date = dt.datetime.now(dt.timezone.utc).date()
        for key, row in disc.last_rows:
            anchor_date = row.data_date or retrieval_date
            shares, bad = check_shares_value(row.shares)
            if shares is None:
                issue("error", "invalid_shares", bad, date=anchor_date.isoformat(),
                      scheme=key.scheme, sid=key.id, raw=row.raw)
                continue
            _store(repo, ins, "shareholder_last", url, "current", key, row,
                   anchor_date, shares, now, issue)

    # ---- dated snapshots, resumable ---------------------------------------------------------
    # Stage 39 targeted recovery (opt-in, default off):
    #   * Selection = snapshot_dates (this run's scope, unchanged) that
    #     already carry coverage "empty" for THIS endpoint.  "ok" dates
    #     are never selected, other endpoints are never touched, and
    #     empty dates outside this run's scope are not selected either
    #     (scope is not changed by this mode).
    #   * Skip rule: on a normal run a final empty date is covered and
    #     skipped, exactly as before.  With refetch enabled, final empty
    #     dates are NOT added to `covered`, so they are requested again.
    #     Final "ok" dates are still skipped, and --force-refresh still
    #     skips nothing (its semantics are unchanged).
    #   * Cache: a selected date is fetched with cache="none", the
    #     existing client policy that skips both the cache read and the
    #     cache write.  No cache row is deleted or rewritten for any
    #     URL: the stale cached body for a selected date simply stays in
    #     http_cache, unused, because the next normal run will skip the
    #     date via its new coverage (ok or empty) rather than via cache.
    #     Unselected dates keep their existing forever/ttl policy.
    #   * No deletion: this function never deletes observations.  A
    #     successful refetch stores rows through the ordinary _store
    #     path (BUG-016 natural-key handling) and only then sets
    #     coverage to "ok"; a failed refetch sets coverage to
    #     "failed"/"unparseable" (distinct from "empty") and leaves
    #     every stored record untouched; an empty-again refetch keeps
    #     coverage "empty" and re-adds its gap.
    cov = repo.get_coverage(ins, ENDPOINT_ON_DATE)
    covered: set[dt.date] = set()
    refetch_dates: set[dt.date] = set()
    if not cfg.force_refresh:
        for (_, k), c in cov.items():
            if not k.startswith("dEven:"):
                continue
            d = dt.datetime.strptime(k[6:], "%Y%m%d").date()
            if c["status"] == "empty":
                refetch_dates.add(d)
                if _is_final(d) and not cfg.refetch_empty_snapshots:
                    covered.add(d)
            elif c["status"] == "ok" and _is_final(d):
                covered.add(d)
    if cfg.refetch_empty_snapshots:
        disc.refetch_empty_selected = len([d for d in snapshot_dates if d in refetch_dates])
    now = utcnow()
    for n, day in enumerate(snapshot_dates, 1):
        if day in covered:
            disc.skipped_covered += 1
            continue
        key_s = f"dEven:{date_to_deven(day)}"
        url = ep.shareholders_on_date(cfg, ins, date_to_deven(day))
        is_refetch = cfg.refetch_empty_snapshots and day in refetch_dates
        if is_refetch:
            disc.refetch_empty_requested += 1
        try:
            res = client.get(url, endpoint=ENDPOINT_ON_DATE,
                             cache="none" if is_refetch else ("forever" if _is_final(day) else "ttl"),
                             symbol=sym, ins_code=ins, request_date=day.isoformat())
            disc.requested += 1
            if not res.found:
                repo.set_coverage(ins, ENDPOINT_ON_DATE, key_s, "not_found", 0, "HTTP 404")
                repo.add_gap(ins_code=ins, date_from=day.isoformat(), date_to=day.isoformat(),
                             reason="snapshot endpoint returned 404", endpoint=ENDPOINT_ON_DATE)
                disc.failed += 1
                continue
            parsed = parser.parse_holders_on_date(loads_decimal(res.body))
        except (ParseError, TsetmcError) as e:
            status = "unparseable" if isinstance(e, ParseError) else "failed"
            repo.set_coverage(ins, ENDPOINT_ON_DATE, key_s, status, 0, str(e)[:200])
            issue("error", f"snapshot_{status}", str(e), date=day.isoformat())
            repo.add_gap(ins_code=ins, date_from=day.isoformat(), date_to=day.isoformat(),
                         reason=f"snapshot {status}: {e}", endpoint=ENDPOINT_ON_DATE)
            disc.failed += 1
            continue
        for idx, reason, raw in parsed.bad:
            issue("error", "bad_holder_row", f"snapshot {day} row {idx}: {reason}", date=day.isoformat(), raw=raw)
        if not parsed.items:
            # Stage 38 reporting split only: the coverage status stays
            # "empty" and the skip/cache rules are untouched.  The label
            # records whether the date had any trades; it does not claim
            # a reason for the empty list (a non-trading date legitimately
            # has no published list, but a trading date can also be
            # empty for other reasons, e.g. pre-disclosure history).
            disc.empty_responses += 1
            is_trading = trading_days.get(day) if trading_days is not None else None
            if is_trading is True:
                disc.empty_trading += 1
                label = "trading day"
            elif is_trading is False:
                disc.empty_nontrading += 1
                label = "non-trading day"
            else:
                disc.empty_unknown += 1
                label = None
            detail = "HTTP 200 with zero holders" + (f" ({label})" if label else "")
            reason = ("snapshot returned no holders (data not available for this date"
                      + (f"; {label})" if label else ")"))
            repo.set_coverage(ins, ENDPOINT_ON_DATE, key_s, "empty", 0, detail)
            repo.add_gap(ins_code=ins, date_from=day.isoformat(), date_to=day.isoformat(),
                         reason=reason, endpoint=ENDPOINT_ON_DATE)
            continue
        per_date: dict[dt.date, int] = {}
        for row in parsed.items:
            row_day = row.data_date or day
            key = identity.register(row, row_day.isoformat(), SCHEME_ONDATE)
            if key is None:
                continue
            shares, bad = check_shares_value(row.shares)
            if shares is None:
                issue("error", "invalid_shares", bad, date=row_day.isoformat(), scheme=key.scheme, sid=key.id, raw=row.raw)
                continue
            _store(repo, ins, ENDPOINT_ON_DATE, url, key_s, key, row, row_day, shares, now, issue)
            per_date[row_day] = per_date.get(row_day, 0) + 1
            if row.extra_ids:
                issue("info", "unrecognised_id_fields", f"row carries additional id fields {row.extra_ids}",
                      date=row_day.isoformat(), scheme=key.scheme, sid=key.id)
        for d, cnt in per_date.items():
            disc.dates_with_rows.add(d)
            covered.add(d)
            if d != day:
                repo.set_coverage(ins, ENDPOINT_ON_DATE, f"dEven:{date_to_deven(d)}", "ok", cnt, f"rows labelled {d} inside the response for {day}")
        if day in per_date:
            repo.set_coverage(ins, ENDPOINT_ON_DATE, key_s, "ok", per_date[day])
        else:
            repo.set_coverage(ins, ENDPOINT_ON_DATE, key_s, "no_rows_for_requested_date", sum(per_date.values()),
                              f"response labelled {sorted(d.isoformat() for d in per_date)}")
        covered.add(day) if day in per_date else None
        if n % 25 == 0:
            log.info("Snapshots processed: %d/%d (requests=%d)", n, len(snapshot_dates), disc.requested)
    log.info("Snapshot requests: %d, skipped as already covered: %d, empty: %d (trading: %d, non-trading: %d, unknown: %d), failed: %d",
             disc.requested, disc.skipped_covered, disc.empty_responses,
             disc.empty_trading, disc.empty_nontrading, disc.empty_unknown, disc.failed)
    return disc
