"""Per-holder share-count history (daily series) from GetShareHolderHistory / the legacy page.

Evidence from a real extraction: with the stable ids from ``GetInstrumentShareHolderLast`` the
history endpoint returned 99-260 rows per holder starting at the instrument's first day, so the
huge 3rd parameter (default 100000) is accepted and did not truncate.  With the record-level ids
of ``Shareholder/{insCode}/{dEven}`` it returned no rows in 146 of 146 calls, so those ids are not
sent unless ``--probe-record-ids`` is given.  Rows carry no identity: it comes from the request.
"""
from __future__ import annotations

from config import Config
from database.repository import Repository, utcnow
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import ParseError, TsetmcError
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE, HolderKey, IdentityService
from services.validation import check_shares_value
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal


def _persist(repo, ins, endpoint, url, ref, scheme, sid, rows, issue) -> int:
    n = 0
    for r in rows:
        shares, bad = check_shares_value(r.shares)
        if shares is None:
            issue("error", "invalid_shares", bad, date=r.data_date.isoformat(), scheme=scheme, sid=sid, raw=r.raw)
            continue
        res = repo.add_observation(dict(
            ins_code=ins, endpoint=endpoint, source_url=url, request_ref=ref, row_date=r.data_date.isoformat(),
            raw_holder_id=r.holder_id or None, raw_share_id=r.share_id or None, id_scheme=scheme, source_id=sid,
            name=r.name, shares=shares, percent=r.percent, change_code=r.change_code, change_amount=r.change_amount,
            raw=r.raw, retrieved_at=utcnow()))
        if res == "invalid_date":
            issue("error", "observation_invalid_date", f"{endpoint}: observation with no date was rejected",
                  date=r.data_date.isoformat(), scheme=scheme, sid=sid)
            continue
        if res == "conflict":
            issue("error", "observation_conflict", f"{endpoint}: id/date returned a different share count",
                  date=r.data_date.isoformat(), scheme=scheme, sid=sid)
        # 'updated' is deliberately silent: a metadata refresh with
        # unchanged shares is routine, not a conflict.
        n += 1
    return n


def _api_history(client, repo, cfg, company, share_id: int, scheme: str, issue) -> tuple[int, str]:
    """-> (persisted rows, outcome).  Stage 38: the outcome distinguishes
    a 404 ("not_found") from a 200 with zero rows ("empty") instead of
    collapsing both to 0.  "not_found" is only the endpoint's answer
    for this id; it is not, on its own, proof the holder has no history
    anywhere (the legacy fallback may still be tried).  "invalid" means
    rows were parsed but none could be persisted (invalid share values,
    already reported as issues); it is a data failure, not an empty
    series.  Transport and parse errors still raise, as before."""
    ins, sym = company["ins_code"], company["symbol"]
    url = ep.shareholder_history(cfg, ins, share_id, cfg.history_days)
    res = client.get(url, endpoint="shareholder_history", cache="ttl", symbol=sym, ins_code=ins,
                     shareholder_ref=f"{scheme}:{share_id}")
    if not res.found:
        return 0, "not_found"
    parsed = parser.parse_holder_history(loads_decimal(res.body))
    for idx, reason, raw in parsed.bad:
        issue("error", "bad_history_row", f"row {idx}: {reason}", scheme=scheme, sid=share_id, raw=raw)
    if not parsed.items:
        return 0, "empty"
    n = _persist(repo, ins, "shareholder_history", url, f"{scheme}:{share_id}", scheme, share_id, parsed.items, issue)
    return n, "ok" if n else "invalid"


def _legacy_history(client, repo, cfg, company, holder_id: int, issue) -> tuple[int, str | None]:
    """-> (rows, outcome), or (0, None) when the legacy source could not
    even be attempted (no cIsin).  None is "not attempted", not a
    result: callers must not count it as empty or failed.  Otherwise
    the outcomes mirror _api_history."""
    ins, sym = company["ins_code"], company["symbol"]
    cisin = company.get("cisin")
    if not cisin:
        issue("warning", "legacy_history_skipped", "company has no cIsin; legacy endpoint needs it",
              scheme=SCHEME_HOLDER, sid=holder_id)
        return 0, None
    url = ep.legacy_shareholder(cfg, holder_id, cisin)
    res = client.get(url, endpoint="legacy_shareholder", expect="text", cache="ttl", symbol=sym, ins_code=ins,
                     shareholder_ref=f"{SCHEME_HOLDER}:{holder_id}")
    if not res.found:
        return 0, "not_found"
    data = parser.parse_legacy_holder(res.body)
    for chunk, reason in data.bad_rows:
        issue("error", "bad_legacy_row", f"{reason}: {chunk[:80]}", scheme=SCHEME_HOLDER, sid=holder_id)
    if cfg.with_other_holdings and data.other_holdings:
        repo.replace_other_holdings(SCHEME_HOLDER, holder_id, "legacy", [
            dict(held_ins_code=o.ins_code, held_name=o.name, shares=o.shares, percent=o.percent, source_url=url)
            for o in data.other_holdings])
    n = 0
    now = utcnow()
    for d, s in data.history:
        res_ = repo.add_observation(dict(ins_code=ins, endpoint="legacy_shareholder", source_url=url,
                                         request_ref=f"{SCHEME_HOLDER}:{holder_id}", row_date=d.isoformat(),
                                         raw_holder_id=holder_id, id_scheme=SCHEME_HOLDER, source_id=holder_id,
                                         shares=s, raw={"date": d.isoformat(), "shares": s}, retrieved_at=now))
        if res_ != "invalid_date":
            n += 1
    return n, "ok" if n else "empty"


def collect_holder_histories(client: TsetmcClient, repo: Repository, cfg: Config, company: dict,
                             identity: IdentityService, keys: set[HolderKey], issue) -> dict[HolderKey, int]:
    """Fetch + persist daily series.  Returns {key: rows}.  Each failure becomes a recorded gap.

    Stage 38 (reporting only): the coverage status for a holder with no
    rows now distinguishes what was actually established, in precedence
    order -- "failed" (a transport or parse error after retries, or
    parsed rows that could not be persisted), "not_found" (an attempted
    endpoint answered 404 for this id), "no_history_id" (no source could
    even be attempted with an id: no history-capable share id for the
    API, and the legacy source not applicable or without a cIsin),
    "empty" (an attempted endpoint answered 200 with zero rows).  A
    404 is reported as "not_found" only; it is not claimed to prove the
    holder has no history, since another source may still be tried.
    Snapshot-only (ONDATE) holders skipped because --probe-record-ids
    is disabled are recorded as "skipped_ondate" instead of being
    silently absent, so the summary denominator is explainable.  No
    source order, fallback, retry, or --probe-record-ids behaviour
    changes: sources are tried in cfg order, the first source with
    rows wins, and the default (disabled) probe behaviour is kept."""
    log = get_logger()
    ins = company["ins_code"]
    result: dict[HolderKey, int] = {}
    todo = sorted({identity.canonical(k) for k in keys})
    skipped_ondate = 0
    for n, key in enumerate(todo, 1):
        if key.scheme == SCHEME_ONDATE and not cfg.probe_record_ids:
            # Explicitly recorded, not silently skipped: this holder was
            # never attempted, so it must not count as "attempted" and
            # must not get a data gap (nothing was tried and failed).
            skipped_ondate += 1
            repo.set_coverage(ins, "holder_history", key.ref(), "skipped_ondate", 0,
                              "snapshot-only holder not probed (probe_record_ids disabled)")
            continue
        attempts: list[str] = []
        outcomes: list[str] = []   # one entry per attempted source/id, in try order
        api_had_no_id = False
        rows = 0
        for source in cfg.holder_history_sources:
            if rows:
                break
            try:
                if source == "api":
                    ids = identity.share_ids_for(key) if key.scheme != SCHEME_ONDATE else [key.id]
                    if not ids:
                        api_had_no_id = True
                        attempts.append("api: no history-capable shareHolderShareID known for this holder")
                        continue
                    api_outcomes: list[str] = []
                    for sid in ids:
                        n_rows, outcome = _api_history(client, repo, cfg, company, sid,
                                                       SCHEME_ONDATE if key.scheme == SCHEME_ONDATE else SCHEME_SHARE, issue)
                        rows += n_rows
                        outcomes.append(outcome)
                        api_outcomes.append(outcome)
                    if not rows:
                        # Stage 40: the attempt text must match the
                        # outcome.  The old code always said "returned
                        # no rows", even when every tried id answered
                        # 404 -- which both misdescribed the gap and
                        # hid the 404 from anyone reading the gap
                        # reason.  Status precedence below is
                        # unchanged; only the recorded reason is fixed.
                        if api_outcomes and all(o == "not_found" for o in api_outcomes):
                            attempts.append("api: endpoint returned 404 for the tried id(s)")
                        elif "not_found" in api_outcomes:
                            attempts.append("api: endpoint returned 404 for some tried ids and no rows for the rest")
                        elif "invalid" in api_outcomes:
                            attempts.append("api: parsed rows could not be persisted (invalid share values)")
                        else:
                            attempts.append("api: endpoint returned no rows")
                elif source == "legacy":
                    if key.scheme != SCHEME_HOLDER:
                        attempts.append("legacy: needs shareHolderID")
                        continue
                    n_rows, outcome = _legacy_history(client, repo, cfg, company, key.id, issue)
                    if outcome is None:
                        attempts.append("legacy: skipped (company has no cIsin)")
                        continue
                    rows = n_rows
                    outcomes.append(outcome)
                    if not rows:
                        # Stage 40: same outcome-specific reason as the
                        # API branch -- a 404 is not "no rows".
                        if outcome == "not_found":
                            attempts.append("legacy: endpoint returned 404 for this holder id")
                        else:
                            attempts.append("legacy: endpoint returned no rows")
            except ParseError as e:
                outcomes.append("failed")
                attempts.append(f"{source}: unparseable response ({e})")
                issue("error", "history_parse_failed", str(e), scheme=key.scheme, sid=key.id)
            except TsetmcError as e:
                outcomes.append("failed")
                attempts.append(f"{source}: fetch failed ({e})")
                issue("error", "history_fetch_failed", str(e), scheme=key.scheme, sid=key.id)
        if rows:
            result[key] = rows
            repo.set_coverage(ins, "holder_history", key.ref(), "ok", rows)
        else:
            # Stage 40 audit note (no behaviour change): holder_history
            # coverage is reporting only -- unlike snapshots and dated
            # share counts, no code consults it to skip a holder on the
            # next run, so every outcome here is re-evaluated on a
            # later run.  That is the pre-existing policy, preserved
            # as-is, with one cache nuance: a 200 outcome (ok, empty,
            # not_found) is cached for the 12 h TTL, so re-evaluation
            # within the TTL is cache-served and costs no network
            # request, while a transport failure is never cached and
            # therefore hits the network again immediately on the next
            # run -- which is what makes failed retrievals
            # retry-eligible by construction.  Adding a skip gate for
            # empty/not_found would be a separate, behaviour-changing
            # stage and is not done here.  Coverage is written once
            # per holder after all sources, so no source can overwrite
            # another source's status within a run; across runs the
            # latest outcome replaces the previous one, while stored
            # observations are never deleted by a later failure
            # (add_observation only inserts, updates in place on
            # identical shares, or keeps the old row on conflict).
            reason = " | ".join(attempts or ["no source configured"])
            if "failed" in outcomes or "invalid" in outcomes:
                status = "failed"
            elif "not_found" in outcomes:
                status = "not_found"
            elif not outcomes and api_had_no_id:
                # No source produced a result: the API had no id to try
                # and the legacy source was not applicable (wrong scheme
                # or no cIsin).  This is a missing-identifier outcome,
                # not an empty series.
                status = "no_history_id"
            else:
                status = "empty"
            repo.set_coverage(ins, "holder_history", key.ref(), status, 0, reason)
            repo.add_gap(ins_code=ins, scheme=key.scheme, sid=key.id,
                         reason="no per-holder history available: " + reason, endpoint="shareholder_history")
        if n % 10 == 0:
            log.info("Holder histories: %d/%d", n, len(todo))
    attempted = len(todo) - skipped_ondate
    log.info("Holders with a daily history: %d of %d attempted, %d total (%d skipped_ondate)",
             len(result), attempted, len(todo), skipped_ondate)
    return result


def collect_other_holdings_api(client, repo, cfg, company, identity, keys, issue) -> int:
    """Optional: 'other companies of this holder' via GetShareHolderCompanyList (needs stable share ids).

    BUG-007: the stored row's shareholder_id is the *canonical* id, not the
    per-share-id loop variable (which is only used for the request URL),
    and other_holdings has no share-id column, so the correct stored set
    for a holder is the union of its share ids' lists.  The old code
    called replace_other_holdings per share id, so each call deleted the
    previous id's rows.  Now all share ids for one canonical holder are
    fetched first and accumulated (by held_ins_code, last fetched wins,
    as INSERT OR REPLACE did before), and only then written, once:
    - every share id succeeded: replace_other_holdings, so a complete
      refresh still removes companies that are no longer listed;
    - some share id failed (or 404): upsert_other_holdings, so the
      failed id's previously valid rows are not destroyed by data that
      was never fetched;
    - no share id succeeded: nothing is written, as before.
    """
    n = 0
    for key in sorted({identity.canonical(k) for k in keys}):
        sids = identity.share_ids_for(key)
        by_company: dict[str, dict] = {}
        succeeded = 0
        for sid in sids:
            url = ep.shareholder_companies(cfg, sid)
            try:
                res = client.get(url, endpoint="shareholder_companies", cache="ttl", symbol=company["symbol"],
                                 ins_code=company["ins_code"], shareholder_ref=f"{SCHEME_SHARE}:{sid}")
                if not res.found:
                    continue
                comps = parser.parse_holder_companies(loads_decimal(res.body))
            except TsetmcError as e:
                issue("warning", "other_holdings_failed", str(e), scheme=key.scheme, sid=key.id)
                continue
            succeeded += 1
            for c in comps:
                by_company[c.ins_code] = dict(
                    held_ins_code=c.ins_code, held_symbol=c.symbol, held_name=c.name, shares=c.shares,
                    percent=c.percent, source_url=url)
                n += 1
        if succeeded == 0:
            continue
        rows = list(by_company.values())
        if succeeded == len(sids):
            repo.replace_other_holdings(key.scheme, key.id, "api", rows)
        else:
            repo.upsert_other_holdings(key.scheme, key.id, "api", rows)
    return n
