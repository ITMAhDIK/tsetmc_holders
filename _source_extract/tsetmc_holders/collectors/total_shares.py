"""Issued shares (stocks) / issued units (funds): current value and the dated history.

Findings that drive this module
-------------------------------
* ``GetInstrumentIdentity.zTitad`` is always 0.0 (recorded samples) - it was the only field the
  first version read, which is why ``total_company_shares`` was empty.
* ``GetInstrumentInfo`` carries the CURRENT ``zTitad`` (and ``etfIssuedUnit`` + ``etfUnitDeven`` for ETFs).
* ``GetInstrumentHistory/{insCode}/{dEven}`` carries ``zTitad`` AS OF that date -> a dated series.
  Querying it per date is the only way to know the capital structure on each date; today's value is
  never projected backwards.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
from decimal import Decimal

from config import Config
from database.repository import Repository, utcnow
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import HttpError, ParseError, TsetmcError
from utils.dates import date_to_deven
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal

BASIS_OBSERVED = "dated_instrument_history"
BASIS_BRACKETED = "bracketed_equal_samples"
BASIS_UNAVAILABLE = "unavailable"

# Distinct coverage statuses.
# Generic network failures keep the plain "failed" status and are NOT cached this way.
COVERAGE_HTTP_500_EXHAUSTED = "http_500_exhausted"
# Instrument-level: every representative probe returned HTTP 500 -> endpoint broadly down.
COVERAGE_ENDPOINT_DOWN = "http_500_endpoint_down"
ENDPOINT_REQUEST_KEY = "__endpoint__"

# Representative preflight probe positions across the historical calendar.
PROBE_QUANTILES = (0.0, 0.25, 0.5, 0.75, 1.0)
# Max extra probes spent locating a failing/succeeding boundary in Case B.
MAX_BOUNDARY_PROBES = 15


def _recently(updated_at: str | None, cooldown_s: int) -> bool:
    """True if ``updated_at`` falls within ``cooldown_s`` seconds of now."""
    if not updated_at or cooldown_s <= 0:
        return False
    try:
        fetched = dt.datetime.strptime(updated_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return False
    return (dt.datetime.now(dt.timezone.utc) - fetched).total_seconds() <= cooldown_s


def _endpoint_down(cov: dict, cfg: Config, force_refresh: bool) -> bool:
    """True if the instrument-level endpoint-down cooldown is active."""
    if force_refresh:
        return False
    c = cov.get(("instrument_history", ENDPOINT_REQUEST_KEY))
    return bool(c and c["status"] == COVERAGE_ENDPOINT_DOWN
                and _recently(c.get("updated_at"), cfg.http_500_cooldown_s))


def _representative_indices(n: int) -> list[int]:
    """Bounded set of representative date indices across the calendar."""
    if n <= len(PROBE_QUANTILES):
        return list(range(n))
    return sorted({max(0, min(n - 1, int(round(q * (n - 1))))) for q in PROBE_QUANTILES})


def collect_instrument_info(client: TsetmcClient, repo: Repository, cfg: Config, company: dict, issue) -> dict | None:
    ins, sym = company["ins_code"], company["symbol"]
    url = ep.instrument_info(cfg, ins)
    try:
        res = client.get(url, endpoint="instrument_info", cache="ttl", symbol=sym, ins_code=ins)
        if not res.found:
            # Stage 41: previously a 404 (and any failure below) left
            # no coverage row at all, so the failure was visible only
            # as an issue -- not in the exported data_gaps sheet, and
            # indistinguishable in metadata (current_issued_shares is
            # None both when Info fails and when it succeeds with no
            # usable total).  Coverage is reporting-only for this
            # endpoint (nothing reads it as a skip gate), and the
            # sheet derives its row from coverage, so no direct gap
            # row is added (that would duplicate the coverage row).
            # The issue codes are unchanged.
            repo.set_coverage(ins, "instrument_info", "current", "not_found", 0, "HTTP 404")
            issue("warning", "instrument_info_404", "GetInstrumentInfo returned 404")
            return None
        info = parser.parse_instrument_info(loads_decimal(res.body))
    except ParseError as e:
        repo.set_coverage(ins, "instrument_info", "current", "unparseable", 0, str(e)[:200])
        issue("warning", "instrument_info_failed", str(e))
        return None
    except TsetmcError as e:
        repo.set_coverage(ins, "instrument_info", "current", "failed", 0, str(e)[:200])
        issue("warning", "instrument_info_failed", str(e))
        return None
    repo.set_coverage(ins, "instrument_info", "current", "ok", 1)
    total, src, when = info.issued_shares, "GetInstrumentInfo.zTitad", None
    if info.etf_issued_units:
        total, src, when = info.etf_issued_units, "GetInstrumentInfo.etfIssuedUnit", info.etf_units_date
    # BUG-005: when the info response carries no usable total (both fields
    # are zero/absent, so the parsers already mapped them to None),
    # update_company would otherwise overwrite a previously valid positive
    # total with NULL.  The total, its source, its date and the kind derived
    # from it form one block: omit the whole block when there is no total,
    # so the stored value survives, and keep the independent cisin update.
    # A positive total updates exactly as before.
    fields: dict = {"cisin": info.cisin or company.get("cisin")}
    if total is not None:
        fields.update(total_shares_current=total, total_shares_source=src,
                      total_shares_date=when.isoformat() if when else None,
                      instrument_kind="etf" if info.etf_issued_units else None)
    repo.update_company(ins, **fields)
    get_logger().info("Current issued shares/units: %s (%s)", f"{total:,}" if total else "unavailable", src)
    return {"total": total, "source": src, "date": when, "url": url, "info": info}


def _is_final(day: dt.date) -> bool:
    return day < dt.date.today() - dt.timedelta(days=2)


def _fetch_day(client, repo, cfg, company, day: dt.date, existing: dict, cov: dict, issue):
    """-> (total | None, status, is_http500).  Re-fetches only missing/failed dates unless force_refresh.

    A date whose GetInstrumentHistory recently exhausted its bounded HTTP 500 retries is
    skipped (cooldown) unless ``force_refresh``; one failed date never blocks another date.
    Generic network failures stay "failed" and are not cached as permanent.
    """
    ins, sym = company["ins_code"], company["symbol"]
    key = f"dEven:{date_to_deven(day)}"
    c = cov.get(("instrument_history", key))
    if not cfg.force_refresh and c:
        if c["status"] == COVERAGE_HTTP_500_EXHAUSTED and _recently(c.get("updated_at"), cfg.http_500_cooldown_s):
            return None, "http_500_cached", False
        if c["status"] == COVERAGE_ENDPOINT_DOWN and _recently(c.get("updated_at"), cfg.http_500_cooldown_s):
            return None, "http_500_cached_endpoint", False
        if c["status"] in ("ok", "empty") and _is_final(day):
            stored = existing.get(day.isoformat())
            if c["status"] == "ok" and stored and stored["total_shares"]:
                return stored["total_shares"], "ok", False
            if c["status"] == "empty":
                return None, "empty", False
    url = ep.instrument_history(cfg, ins, date_to_deven(day))
    try:
        res = client.get(url, endpoint="instrument_history",
                         cache="forever" if _is_final(day) else "ttl",
                         symbol=sym, ins_code=ins, request_date=day.isoformat(),
                         max_500_retries=cfg.http_500_max_retries)
        if not res.found:
            repo.set_coverage(ins, "instrument_history", key, "not_found", 0, "HTTP 404")
            return None, "not_found", False
        ds = parser.parse_instrument_history(loads_decimal(res.body))
    except ParseError as e:
        repo.set_coverage(ins, "instrument_history", key, "unparseable", 0, str(e)[:200])
        issue("error", "instrument_history_unparseable", str(e), date=day.isoformat())
        return None, "unparseable", False
    except TsetmcError as e:
        is_500 = isinstance(e, HttpError) and e.status == 500
        if is_500:
            repo.set_coverage(ins, "instrument_history", key, COVERAGE_HTTP_500_EXHAUSTED, 0,
                              str(e)[:200])
            issue("error", "instrument_history_http_500", str(e), date=day.isoformat())
        else:
            repo.set_coverage(ins, "instrument_history", key, "failed", 0, str(e)[:200])
            issue("error", "instrument_history_failed", str(e), date=day.isoformat())
        return None, "failed", is_500
    if ds.issued_shares is None:
        repo.set_coverage(ins, "instrument_history", key, "empty", 0, "valid response, zTitad is 0/absent")
        return None, "empty", False
    repo.set_coverage(ins, "instrument_history", key, "ok", 1)
    return ds.issued_shares, "ok", False


def collect_dated_share_counts(client: TsetmcClient, repo: Repository, cfg: Config, company: dict,
                               dates: list[dt.date], issue) -> dict[dt.date, tuple[int | None, str]]:
    """Dated issued-share series for ``dates``.  Returns {date: (total | None, basis)}."""
    log = get_logger()
    ins = company["ins_code"]
    dates = sorted(set(dates))
    mode = cfg.total_shares_mode
    if mode == "none" or not dates:
        return {}
    if mode == "auto":
        mode = "full" if len(dates) <= 600 else "adaptive"
    existing = {r["date"]: r for r in repo.get_share_counts(ins)}
    cov = repo.get_coverage(ins, "instrument_history")
    values: dict[int, tuple[int | None, str]] = {}
    statuses: dict[int, str] = {}
    probe_results: dict[int, tuple[int | None, str]] = {}

    def fetch(i: int):
        if i not in values:
            v, st, _ = _fetch_day(client, repo, cfg, company, dates[i], existing, cov, issue)
            values[i], statuses[i] = (v, BASIS_OBSERVED if v else BASIS_UNAVAILABLE), st
        return values[i][0]

    # ------------------------------------------------------------------ preflight health check
    n = len(dates)
    probe_kind: dict[int, str] = {}  # Stage 41: defined here (not only
    # inside the probe branch) so the main loops can tell, for a date
    # already resolved by a probe, whether that probe was an HTTP 500.
    skip_count = 0  # leading dates to skip without fetching; set by preflight
    if mode != "none" and n:
        if _endpoint_down(cov, cfg, cfg.force_refresh):
            # Endpoint already known down within cooldown -> skip every date.
            skip_count = n
            log.info("GetInstrumentHistory endpoint down (cached); skipping %d dates", n)
        else:
            probe_indices = _representative_indices(n)
            probe_kind: dict[int, str] = {}
            for i in probe_indices:
                v, st, is_500 = _fetch_day(client, repo, cfg, company, dates[i], existing, cov, issue)
                probe_results[i] = (v, st)
                probe_kind[i] = "http500" if is_500 else st
                values[i], statuses[i] = (v, BASIS_OBSERVED if v else BASIS_UNAVAILABLE), st

            if all(k == "http500" for k in probe_kind.values()) and probe_kind:
                # Case A: every representative probe returned HTTP 500 -> endpoint broadly down.
                repo.set_coverage(ins, "instrument_history", ENDPOINT_REQUEST_KEY,
                                  COVERAGE_ENDPOINT_DOWN, 0,
                                  f"all {len(probe_indices)} representative probes HTTP 500")
                skip_count = n
                log.info("GetInstrumentHistory endpoint down: all %d probes HTTP 500; skipping %d dates",
                         len(probe_indices), n)
            else:
                # Case B / mixed: some probes failed but not all.
                first_ok = next((i for i in sorted(probe_kind) if probe_kind[i] != "http500"), None)
                first_fail = next((i for i in sorted(probe_kind) if probe_kind[i] == "http500"), None)
                if first_fail is not None and first_ok is not None and first_fail < first_ok:
                    # Clear fail-before-ok pattern: potential failing prefix.
                    # Binary search in DATE INDEX space between the first failing probe and the
                    # first succeeding probe to find the exact transition boundary.
                    lo, hi = first_fail, first_ok
                    probes = 0
                    while hi - lo > 1 and probes < MAX_BOUNDARY_PROBES:
                        mid = (lo + hi) // 2
                        if mid not in values:
                            v, st, is_500 = _fetch_day(client, repo, cfg, company, dates[mid],
                                                       existing, cov, issue)
                            probe_results[mid] = (v, st)
                            probe_kind[mid] = "http500" if is_500 else st
                            values[mid], statuses[mid] = (v, BASIS_OBSERVED if v else BASIS_UNAVAILABLE), st
                        probes += 1
                        if probe_kind.get(mid) == "http500":
                            lo = mid
                        else:
                            hi = mid
                    # Validate the boundary: dates[hi] works, dates[lo] fails, they are adjacent.
                    boundary = hi
                    if probe_kind.get(boundary) != "http500" and (boundary == 0
                                                                  or probe_kind.get(boundary - 1) == "http500"):
                        # Boundary confirmed by direct tests, but do NOT skip untested dates
                        # in the prefix based on inferred monotonicity.  Only dates explicitly
                        # tested as HTTP 500 are marked as failures; untested dates will be
                        # retried by the main loop with bounded retries.
                        log.info("GetInstrumentHistory failing prefix [0, %d): boundary confirmed "
                                 "by direct tests; not skipping untested dates", boundary)
                        # skip_count stays 0; the main loop will try each date with retries.
                    else:
                        # Pattern not cleanly monotonic -> proceed normally; the
                        # consecutive-failure budget in the main loop bounds further requests.
                        log.info("GetInstrumentHistory failure pattern inconsistent; proceeding "
                                 "with bounded retries instead of skipping a range")

    # Mark skipped dates so the main loop's fetch() never hits the network for them.
    for i in range(skip_count):
        if i not in values:
            values[i] = (None, BASIS_UNAVAILABLE)
            statuses[i] = statuses.get(i, "http_500_skipped")

    # Main collection loop.  fetch() is a no-op for dates already in `values`.
    consecutive_failures = 0
    MAX_CONSECUTIVE_FAILURES = 5

    if mode == "full":
        for i in range(n):
            if i < skip_count:
                fetch(i)  # returns cached None without a network request
                if (i + 1) % 50 == 0:
                    log.info("Issued-share lookups: %d/%d", i + 1, n)
                continue
            if i in values:
                # Stage 41: a date already resolved by a preflight
                # probe must NOT be fetched again here.  The old code
                # called _fetch_day unconditionally, which re-requested
                # a probed 500 date (4 requests instead of 2) because
                # _fetch_day's coverage snapshot predates the probe's
                # cooldown row -- and, worse, re-derived a probed ok
                # date from the stale `existing` snapshot, discarding
                # the probe's fresh value for the pre-run one (this
                # broke test_narrowed_date_list_leaves_outside_dates_
                # unchanged).  Reusing the probe's result is identical
                # in outcome and costs no request; probe_kind still
                # tells us whether the probe was an HTTP 500, so the
                # consecutive-failure counting below is preserved.
                v, _basis = values[i]
                st = statuses[i]
                is_500 = probe_kind.get(i) == "http500"
            else:
                v, st, is_500 = _fetch_day(client, repo, cfg, company, dates[i], existing, cov, issue)
                values[i], statuses[i] = (v, BASIS_OBSERVED if v else BASIS_UNAVAILABLE), st
            if is_500:
                consecutive_failures += 1
                # Record and continue - do NOT stop the whole collection on a run of 500s.
                # Each failure is already persisted as COVERAGE_HTTP_500_EXHAUSTED in _fetch_day,
                # so subsequent runs (within cooldown) will skip it via the coverage check.
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    log.info("GetInstrumentHistory: %d consecutive failures after date %s; "
                             "continuing with remaining dates instead of stopping",
                             consecutive_failures, dates[i].isoformat())
                    consecutive_failures = 0  # reset to keep trying subsequent dates
            else:
                consecutive_failures = 0
            if (i + 1) % 50 == 0:
                log.info("Issued-share lookups: %d/%d", i + 1, n)
    else:                                              # adaptive: sample, then bisect where the count changes
        step = max(2, cfg.total_shares_step)
        sampled = sorted(set(range(0, n, step)) | {n - 1})
        for i in sampled:
            if i < skip_count:
                fetch(i)
                continue
            if i in values:
                # Stage 41: same probe-reuse rule as the full loop
                # above -- a sampled date that a probe already
                # resolved must not be fetched again.
                v, _basis = values[i]
                st = statuses[i]
                is_500 = probe_kind.get(i) == "http500"
            else:
                v, st, is_500 = _fetch_day(client, repo, cfg, company, dates[i], existing, cov, issue)
                values[i], statuses[i] = (v, BASIS_OBSERVED if v else BASIS_UNAVAILABLE), st
            if is_500:
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    log.info("GetInstrumentHistory: %d consecutive failures after date %s; "
                             "continuing with remaining sampled dates",
                             consecutive_failures, dates[i].isoformat())
                    consecutive_failures = 0
            else:
                consecutive_failures = 0

        def refine(lo: int, hi: int) -> None:
            if hi - lo <= 1:
                return
            vlo = fetch(lo)
            vhi = fetch(hi)
            if vlo is not None and vlo == vhi:
                for j in range(lo + 1, hi):            # equal end points: interior is bracketed, NOT observed
                    values.setdefault(j, (vlo, BASIS_BRACKETED))
                    statuses.setdefault(j, "bracketed")
                return
            mid = (lo + hi) // 2
            if mid < skip_count:
                fetch(mid)
                refine(lo, mid)
                refine(mid, hi)
                return
            v, st, is_500 = _fetch_day(client, repo, cfg, company, dates[mid], existing, cov, issue)
            values[mid], statuses[mid] = (v, BASIS_OBSERVED if v else BASIS_UNAVAILABLE), st
            if is_500:
                # A 500 during refinement: mark this date and continue refining the left half.
                # Do NOT treat the right half as unavailable based on a single failure.
                refine(lo, mid)
            else:
                refine(lo, mid)
                refine(mid, hi)
        known = sorted(i for i in values if values[i][1] != BASIS_BRACKETED)
        for a, b in zip(known, known[1:]):
            refine(a, b)

    # BUG-012A: per-date write eligibility.  ``points`` (the output contract,
    # used for derived events) still reports this run's collection result for
    # every date, but ``rows`` -- what is actually persisted -- only contains
    # dates whose value this run may legitimately write.  A failed, skipped,
    # not-fetched, or unparseable date must not overwrite a stored non-None
    # total with None (it may still be written as an unavailable row when
    # there is no stored non-None total to erase), and an inferred
    # (bracketed) or confirmed-empty value must not overwrite a stored
    # observed total that differs.  When a date is skipped, prev_total falls
    # back to its stored total (if any), so the next written row's change is
    # computed against the history that will actually remain in the database,
    # not against the discarded value.
    points: dict[dt.date, tuple[int | None, str]] = {}
    rows, prev_total, prev_date = [], None, None
    for i, day in enumerate(dates):
        total, basis = values.get(i, (None, BASIS_UNAVAILABLE))
        st = statuses.get(i, "not_requested")
        points[day] = (total, basis)
        stored = existing.get(day.isoformat())
        stored_total = stored["total_shares"] if stored else None
        eligible = True
        if total is None:
            if st == "empty":
                # Confirmed-empty: a valid response whose zTitad is 0/absent.
                # It is not a transport failure, so it may represent a date
                # with no prior non-None total -- but it is not, on its own,
                # proof that a previously observed total was wrong, and a
                # transient empty response for a non-final date is possible.
                # Preserve a stored non-None total and report the ambiguity
                # rather than silently erasing it (no final-date exception:
                # _is_final only says the date is old enough to be stable,
                # not that this response supersedes an earlier observation).
                if stored_total is not None:
                    issue("warning", "share_count_confirmed_empty_conflicts_stored",
                          f"valid response reports no issued shares for this date, but a total "
                          f"of {stored_total:,} was previously stored; preserving the stored total",
                          date=day.isoformat())
                    eligible = False
            else:
                # Failed, skipped (endpoint-down / cached 500), not-fetched,
                # unparseable, or not-requested: no observation was made, so
                # a stored non-None total must survive.  But a date with no
                # stored non-None total (no row, or a row already None) may
                # still be written as an unavailable row: that records the
                # attempt and its failure note without erasing anything, and
                # it is the representation existing pipeline tests pin for
                # a run whose units endpoint is down from the start.
                eligible = stored_total is None
        elif basis == BASIS_BRACKETED and stored_total is not None and stored_total != total:
            # Adaptive inference must fill gaps, never contradict an
            # observation: the bracketed value is inferred from neighbouring
            # samples, the stored value was observed for this date.
            issue("error", "share_count_bracketed_conflict",
                  f"adaptive bracketed total {total:,} differs from stored observed total "
                  f"{stored_total:,} for this date; preserving the stored total",
                  date=day.isoformat())
            eligible = False
        if not eligible:
            if stored_total is not None:
                prev_total, prev_date = stored_total, day
            continue
        change = (total - prev_total) if (total is not None and prev_total is not None) else None
        note = None
        if total is None:
            note = f"issued shares not retrievable for this date ({st})"
        elif basis == BASIS_BRACKETED:
            note = "not observed: both neighbouring samples report the same count (adaptive mode)"
        rows.append(dict(date=day.isoformat(), total_shares=total, previous_total_shares=prev_total,
                         total_shares_change=change, basis=basis, data_available=total is not None,
                         source="TSETMC Instrument/GetInstrumentHistory", note=note,
                         source_url=ep.instrument_history(cfg, ins, date_to_deven(day)), retrieved_at=utcnow()))
        if total is not None:
            prev_total, prev_date = total, day
    repo.upsert_share_counts(ins, rows)
    # Log availability over the requested dates (points), not over the
    # written rows: a preserved-but-unwritten date is still unavailable
    # from this run's collection, even though its stored total survives.
    ok = sum(1 for total, _ in points.values() if total is not None)
    log.info("Issued-share series: %d/%d dates available (mode=%s)", ok, len(dates), mode)
    return points


# ------------------------------------------------------------------ Stage 47
# History-only recovery.
#
# Problem (Stage 46 evidence): 2,161 GetInstrumentHistory dates failed
# (2,151 http_500_exhausted, 10 failed) across 7 instruments, every one
# of them on a COMPLETED symbol.  A normal re-run skips completed symbols
# outright, so it retries none of those dates; --force-refresh would
# re-fetch prices, snapshots and holder history as well, which is not
# an acceptable recovery.  This section is the narrow alternative: it
# retries exactly the eligible History dates for one explicitly selected
# instrument, and nothing else.  It never touches prices, snapshots,
# holder history, symbol_progress, or unrelated coverage, and it never
# sets force_refresh (the caller refuses that combination outright).
#
# Selection follows the existing rules, it does not invent new ones:
# a date is eligible when its instrument_history coverage row says it
# failed transiently and no existing skip rule protects it.  "ok" and
# "empty" dates are never retried; dates with no coverage row are never
# treated as failures (adaptive mode intentionally leaves such dates
# unobserved) -- EXCEPT on an instrument whose endpoint-down cooldown
# has expired, where the stored trading-day calendar enumerates exactly
# the dates a previous endpoint-down run skipped.  A 404 (not_found) is
# definitive, not a failure, and is not selected.
#
# "unparseable" IS selected: _fetch_day applies no cooldown or skip
# rule to it, so under the existing rules it is re-attempted on the
# next run like any other failed date.  (Stage 46 found zero such dates
# in production; the category is included for completeness, not for
# the current inventory.)
RECOVERY_ELIGIBLE_STATUSES = (COVERAGE_HTTP_500_EXHAUSTED, "failed", "unparseable")


def _coverage_history_date(key: str) -> dt.date | None:
    """The calendar date for an instrument_history coverage key, or None."""
    if not key.startswith("dEven:"):
        return None
    deven = key[6:]  # "dEven:" is six characters; key[5:] would keep the colon
    if len(deven) != 8 or not deven.isdigit():
        return None
    try:
        return dt.date(int(deven[0:4]), int(deven[4:6]), int(deven[6:8]))
    except ValueError:
        return None


def select_history_recovery(repo: Repository, ins: str, cooldown_s: int) -> dict:
    """Select the History dates eligible for recovery for one instrument.

    Pure reads (coverage + stored trading days).  Returns dates sorted,
    plus the counts the dry-run report needs.  ``eligible`` is the exact
    list a live recovery passes to ``collect_dated_share_counts``.
    """
    cov = repo.get_coverage(ins, "instrument_history")
    ed = cov.get(("instrument_history", ENDPOINT_REQUEST_KEY))
    ed_active = bool(ed and ed["status"] == COVERAGE_ENDPOINT_DOWN
                     and _recently(ed.get("updated_at"), cooldown_s))
    ed_expired = bool(ed and ed["status"] == COVERAGE_ENDPOINT_DOWN
                      and not _recently(ed.get("updated_at"), cooldown_s))
    per_date: dict[dt.date, tuple[str, str | None]] = {}
    for (_endpoint, key), row in cov.items():
        day = _coverage_history_date(key)
        if day is not None:
            per_date[day] = (row["status"], row.get("updated_at"))
    eligible: set[dt.date] = set()
    excluded_cooldown: list[dt.date] = []
    skipped_ok_empty: set[dt.date] = set()
    for day, (status, updated_at) in per_date.items():
        if status in ("ok", "empty"):
            skipped_ok_empty.add(day)
        elif status == COVERAGE_HTTP_500_EXHAUSTED and _recently(updated_at, cooldown_s):
            excluded_cooldown.append(day)
        elif status in RECOVERY_ELIGIBLE_STATUSES:
            eligible.add(day)
        # "not_found" and any unknown status: definitive or unrecognised,
        # never selected, never counted as skipped-ok/empty.
    scope_unavailable = False
    if ed_expired:
        # The expired endpoint-down run skipped this instrument's whole
        # calendar, so the stored trading days ARE the skipped set (minus
        # dates already resolved ok/empty or still inside a per-date
        # cooldown).  Without stored trading days the skipped set cannot
        # be enumerated, and only the per-date failed rows are recovered.
        trading_days = repo.get_trading_days(ins)
        if not trading_days:
            scope_unavailable = True
        for td in trading_days:
            try:
                day = dt.date.fromisoformat(td["date"])
            except (KeyError, TypeError, ValueError):
                continue
            status, updated_at = per_date.get(day, (None, None))
            if status in ("ok", "empty"):
                skipped_ok_empty.add(day)
            elif status == COVERAGE_HTTP_500_EXHAUSTED and _recently(updated_at, cooldown_s):
                if day not in excluded_cooldown:
                    excluded_cooldown.append(day)
            elif status in RECOVERY_ELIGIBLE_STATUSES:
                eligible.add(day)
            elif status is None:
                eligible.add(day)  # skipped by the endpoint-down run
    return {
        "eligible": sorted(eligible),
        "excluded_cooldown": sorted(excluded_cooldown),
        "skipped_ok_empty_count": len(skipped_ok_empty),
        "endpoint_down_active": ed_active,
        "endpoint_down_expired": ed_expired,
        "scope_unavailable": scope_unavailable,
    }


def history_recovery_budget(n_dates: int) -> dict:
    """Request budget for recovering ``n_dates`` History dates.

    Proven from the Stage 41 code, not estimated: in the fixed client
    each date is fetched at most once (preflight probes are reused by
    the main loop, and full mode has no refinement pass), and each
    fetch costs at most 1 + max_500_retries requests for a 500 outcome
    (2 under production defaults) or 1 + max_retries for any other
    exhausting outcome (6 under production defaults).  Probe counts
    are informational only: probed dates are members of the date list,
    so they are already inside these bounds, never on top of them.
    """
    n_probes = len(_representative_indices(n_dates)) if n_dates else 0
    return {
        "dates": n_dates,
        "representative_probes_at_most": n_probes,
        "boundary_probes_at_most": MAX_BOUNDARY_PROBES,
        "max_requests_if_all_500_or_ok": 2 * n_dates,
        "max_requests_absolute": 6 * n_dates,
    }


def recover_instrument_history(client, repo: Repository, cfg: Config, company: dict, issue,
                               *, dry_run: bool = False) -> dict:
    """Recover eligible History dates for one instrument (Stage 47).

    ``company`` must come from the local companies table (the caller
    resolves it without network); the instrument must therefore already
    have been collected once.  ``issue`` is the usual
    (severity, code, message, *, date) callback.  With ``dry_run`` the
    client is never touched (it may be None) and nothing is written;
    the returned plan is the whole result.  Otherwise exactly the
    selected dates are passed to ``collect_dated_share_counts`` in full
    mode -- full mode is forced here because adaptive sampling would
    bracket, rather than attempt, some eligible dates.  The caller's
    ``force_refresh`` must be False (refused by the CLI and re-checked
    here); recovery never clears progress, never resets coverage, and
    never calls the prices, snapshots, or holder-history collectors.
    Share-count persistence inside the collection call is per-date
    (Stage 22 eligibility), so interruption loses nothing already
    written and a rerun re-selects only what is still failed.
    """
    if cfg.force_refresh:
        raise ValueError("history recovery must not run with force-refresh")
    ins = company["ins_code"]
    sel = select_history_recovery(repo, ins, cfg.http_500_cooldown_s)
    budget = history_recovery_budget(len(sel["eligible"]))
    base = {
        "symbol": company.get("symbol"),
        "eligible_count": len(sel["eligible"]),
        "excluded_cooldown_count": len(sel["excluded_cooldown"]),
        "excluded_cooldown": [d.isoformat() for d in sel["excluded_cooldown"]],
        "skipped_ok_empty_count": sel["skipped_ok_empty_count"],
        "endpoint_down_active": sel["endpoint_down_active"],
        "endpoint_down_expired": sel["endpoint_down_expired"],
        "scope_unavailable": sel["scope_unavailable"],
        "budget": budget,
    }
    if sel["endpoint_down_active"]:
        # The existing preflight would skip every date while this
        # cooldown runs, so attempting nothing is both cheaper and
        # exactly what the policy requires; the caller reports this as
        # blocked rather than silently succeeding with zero attempts.
        return {**base, "status": "blocked", "reason": "endpoint-down cooldown active"}
    if dry_run:
        return {**base, "status": "dry_run",
                "eligible": [d.isoformat() for d in sel["eligible"]]}
    if not sel["eligible"]:
        return {**base, "status": "no_eligible", "requests": 0, "outcomes": []}
    cov_before = repo.get_coverage(ins, "instrument_history")
    before = {}
    for day in sel["eligible"]:
        row = cov_before.get(("instrument_history", f"dEven:{date_to_deven(day)}"))
        before[day] = row["status"] if row else None
    cfg_full = dataclasses.replace(cfg, total_shares_mode="full")
    requests_before = client.network_requests
    collect_dated_share_counts(client, repo, cfg_full, company, sel["eligible"], issue)
    cov_after = repo.get_coverage(ins, "instrument_history")
    counts_after = {r["date"]: r for r in repo.get_share_counts(ins)}
    outcomes = []
    for day in sel["eligible"]:
        key = ("instrument_history", f"dEven:{date_to_deven(day)}")
        after_row = cov_after.get(key, {})
        stored = counts_after.get(day.isoformat())
        outcomes.append({
            "date": day.isoformat(),
            "before": before.get(day),
            "after": after_row.get("status"),
            "total_shares": stored["total_shares"] if stored else None,
        })
    return {**base, "status": "recovered", "requests": client.network_requests - requests_before,
            "outcomes": outcomes}


def derive_events_from_points(points: dict[dt.date, tuple[int | None, str]]) -> list[dict]:
    """Capital-structure events visible in the dated series (effective date = first date with the new count)."""
    out: list[dict] = []
    prev_day, prev_total = None, None
    unobserved_since = False
    for day in sorted(points):
        total, basis = points[day]
        if total is None:
            unobserved_since = True
            continue
        if prev_total is not None and total != prev_total:
            amount = total - prev_total
            inc = amount > 0
            bracketed = unobserved_since or basis == BASIS_BRACKETED
            ratio = Decimal(total) / Decimal(prev_total)
            out.append(dict(
                date=day.isoformat(), event_date=day.isoformat(), effective_date=day.isoformat(),
                action_type="issued_shares_increase" if inc else "issued_shares_decrease",
                old_total_shares=prev_total, new_total_shares=total, share_change_amount=amount, ratio=ratio,
                source="TSETMC Instrument/GetInstrumentHistory",
                source_endpoint="Instrument/GetInstrumentHistory",
                verification_status=("derived_effective_date_bracketed" if bracketed else "derived_from_dated_issued_shares"),
                detail=("issued shares/units changed; the source does not say whether this is a capital increase, bonus issue, "
                        "split or (for funds) unit issuance/redemption"),
                notes=f"old count last observed {prev_day.isoformat()}; new count first observed {day.isoformat()}"
                      + ("; effective date lies within that interval (unobserved dates between)" if bracketed else "")))
        prev_day, prev_total, unobserved_since = day, total, False
    return out
