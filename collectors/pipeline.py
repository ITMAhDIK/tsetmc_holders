"""Orchestrates one symbol (or all symbols) end-to-end with checkpoints.

Stages: resolve -> prices -> current issued shares -> share-change feed -> holder discovery
-> per-holder history -> dated issued shares -> corporate actions -> identity xref -> build.
The BUILD stage reads only what is persisted in ``source_observations`` (so it can be re-run
offline, and so reprocessing never needs new network traffic)."""
from __future__ import annotations

import datetime as dt
import json
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from collectors.companies import list_all_instruments, resolve_symbol
from collectors.industry import collect_instrument_classification
from collectors.brsapi import collect_brsapi_instrument, collect_brsapi_index_snapshots
from collectors.market_indices import collect_market_index_histories
from collectors.dividends import collect_dividend_notices
from collectors.corporate_actions import collect_feed, finalize_actions, to_corp_actions
from collectors.fund import collect_fund
from collectors.prices import collect_prices, cross_check_price_depth
from collectors.shareholder_history import collect_holder_histories, collect_other_holdings_api
from collectors.shareholders import discover_holders, select_snapshot_dates
from collectors.total_shares import collect_dated_share_counts, collect_instrument_info, derive_events_from_points
from config import Config
from database.repository import Repository, utcnow
from providers.tsetmc.client import TsetmcClient
from services.company_history import build_company_daily, build_reconciliation
from services.history import (BuildContext, Observation, build_holder_rows, compute_removed_markers,
                              dedupe_observations)
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE, HolderKey, IdentityService
from services.reconciliation import (TotalShares, check_implied_total_shares, check_percent_range,
                                     check_percent_sum, find_link_candidates)
from services.xref import RECORD_ENDPOINT, STABLE_ENDPOINTS, Canonicalizer, build_xref, merge_same_row_links
from providers.tsetmc.models import ShareChange
from utils.logging_setup import get_logger
from utils.text import normalize_fa

ENDPOINT_SOURCE = {"shareholder_history": "api_history", "legacy_shareholder": "legacy_history",
                   "shareholders_on_date": "snapshot"}


@dataclass
class SymbolResult:
    symbol: str
    ins_code: str | None = None
    status: str = "pending"           # completed | skipped | failed
    holdings_rows: int = 0
    holders: int = 0
    error: str | None = None
    stats: dict = field(default_factory=dict)
    # Download-eligibility gate outcome (services/eligibility.py).
    # gate_skipped results must never be exported: they are instruments
    # the gate refused, not symbols whose workbook is merely missing.
    # gate_category/gate_market/gate_reason are set for every gated
    # result (eligible ones too) so batch summaries can aggregate them.
    gate_skipped: bool = False
    gate_category: str | None = None
    gate_market: str | None = None
    gate_reason: str | None = None
    # Set only when an export callback raised for this result.  The
    # processing status above is deliberately left untouched: an export
    # failure is not a processing failure, and a missing workbook must
    # remain recoverable by the skipped-symbol re-export path.
    export_error: str | None = None


def count_holders_with_history(xref_rows: list[dict], current_holder_keys: set[tuple[str, int]],
                               holdings_rows: list[dict]) -> int:
    """BUG-009: count distinct canonical identities among current holders with holdings rows.

    Current-holder keys are stable share IDs (or holder IDs when no share ID exists), while
    holdings rows are keyed by canonical IDs after the build's xref canonicalization.  Comparing
    the two directly undercounts every current holder whose verified same-source-row link maps
    its share ID to a different holder ID.  Canonicalizing through the stored xref rows (the
    same rows the build just wrote) is the only mapping that agrees with the holdings rows:
    a conflicted link that the stored xref rejects keeps its stable-ID fallback instead of
    being mapped to a first target by some other identity table, and several stable IDs mapping
    to one canonical holder collapse to a single count.
    """
    canon = Canonicalizer(xref_rows)
    canonical_keys = {canon.canonical(scheme, sid)[:2] for scheme, sid in current_holder_keys}
    holdings_keys = {(r["id_scheme"], r["shareholder_id"]) for r in holdings_rows}
    return len(canonical_keys & holdings_keys)


def build_from_observations(cfg: Config, repo: Repository, company: dict, price_map: dict, calendar: list[dt.date],
                            actions, share_changes: list[ShareChange], feed_ok: bool, points: dict, issue,
                            action_records: list[dict], feed_structure: str, total_count: dict | None = None) -> dict:
    """The deterministic, network-free build stage.  Returns summary stats."""
    ins, sym = company["ins_code"], company["symbol"]
    observations = repo.get_observations(ins)
    names: dict[tuple[str, int], str | None] = {}
    for sh in repo.conn.execute(
            "SELECT s.id_scheme, s.shareholder_id, s.name FROM shareholders s JOIN shareholder_company c "
            "ON c.id_scheme=s.id_scheme AND c.shareholder_id=s.shareholder_id WHERE c.ins_code=?", (ins,)):
        names[(sh["id_scheme"], sh["shareholder_id"])] = sh["name"]
    # names of stable ids come from the current list (registered in identity); fall back to all known
    for sh in repo.conn.execute("SELECT id_scheme, shareholder_id, name FROM shareholders"):
        names.setdefault((sh["id_scheme"], sh["shareholder_id"]), sh["name"])

    # Same-source-row links are rebuilt from the stored observations as well
    # as from the links table (BUG-002): a resumed run skips covered snapshot
    # dates, so it never re-registers the links those dates carried, and an
    # earlier run may already have deleted them.  The observations are the
    # authoritative evidence and survive every run, so the build no longer
    # depends on whether a snapshot date was re-fetched.  Conflicts keep the
    # first target and are reported, never silently promoted.
    def _link_conflict(source, kept, rejected):
        issue("error", "conflicting_id_link",
              f"{source[0]}:{source[1]} already linked to {kept[0]}:{kept[1]}, "
              f"stored observation says {rejected[0]}:{rejected[1]}; keeping the first",
              scheme=source[0], sid=source[1])

    same_row_links = merge_same_row_links(observations, repo.get_links(ins), on_conflict=_link_conflict)
    xref_rows, xref_findings = build_xref(observations, names, same_row_links)
    repo.replace_xref(ins, xref_rows)
    canon = Canonicalizer(xref_rows)
    status_of = {}
    for r in xref_rows:
        status_of.setdefault((r["canonical_scheme"], r["canonical_id"]), set()).add(r["status"])

    def identity_status(key: HolderKey) -> str:
        st = status_of.get((key.scheme, key.id), {"source_id"})
        for pref in ("verified_same_source_row", "inferred_exact_match", "unlinked_record_id", "ambiguous_not_linked"):
            if pref in st:
                return pref if pref != "unlinked_record_id" or len(st) == 1 else "inferred_exact_match"
        return "source_id"

    obs_by_key: dict[HolderKey, list[Observation]] = defaultdict(list)
    presence: dict[dt.date, set] = defaultdict(set)
    snapshot_dates: set[dt.date] = set()
    for o in observations:
        if o["shares"] is None or o["row_date"] is None:
            continue
        cs, cid, _ = canon.canonical(o["id_scheme"], o["source_id"])
        key = HolderKey(cs, cid)
        day = dt.date.fromisoformat(o["row_date"])
        obs_by_key[key].append(Observation(
            date=day, shares=o["shares"], source=ENDPOINT_SOURCE.get(o["endpoint"], o["endpoint"]),
            source_endpoint={"shareholder_history": f"Shareholder/GetShareHolderHistory ({o['id_scheme']}={o['source_id']})",
                             "legacy_shareholder": f"ShareHolder.aspx ({o['id_scheme']}={o['source_id']})",
                             "shareholders_on_date": "Shareholder/{insCode}/{dEven}"}.get(o["endpoint"], o["endpoint"]),
            source_url=o["source_url"], retrieved_at=o["retrieved_at"] or "",
            percent=Decimal_or_none(o["percent"]), change_code=o["change_code"],
            change_amount=Decimal_or_none(o["change_amount"]), raw_id=o["source_id"], raw_scheme=o["id_scheme"]))
        if o["endpoint"] == RECORD_ENDPOINT:
            presence[day].add(key)
            snapshot_dates.add(day)

    obs_dates = {k: {o.date for o in lst} for k, lst in obs_by_key.items()}
    removed = compute_removed_markers(presence, obs_dates, sorted(snapshot_dates))
    all_obs_dates = {d for s in obs_dates.values() for d in s}
    calendar_all = sorted(set(calendar) | all_obs_dates)
    ctx = BuildContext(ins_code=ins, symbol=sym, cfg=cfg, prices=price_map, trading_days=calendar_all, actions=actions,
                       total_shares=TotalShares(share_changes, company.get("total_shares_current"), feed_ok, points),
                       retrieved_at=utcnow())

    def keyed(key: HolderKey):
        def f(sev, code, msg="", **kw):
            kw.setdefault("scheme", key.scheme)
            kw.setdefault("sid", key.id)
            issue(sev, code, msg, **kw)
        return f

    rows: list[dict] = []
    series: dict[HolderKey, dict[str, int]] = {}
    with repo.conn:
        for key in sorted(obs_by_key):
            deduped = dedupe_observations(obs_by_key[key], keyed(key))
            series[key] = {o.date.isoformat(): o.shares for o in deduped}
            key_rows = build_holder_rows(ctx, key.scheme, key.id, deduped, removed.get(key, []), keyed(key), identity_status(key))
            rows.extend(key_rows)
            raw_ids = ",".join(f"{s}:{i2}" for s, i2 in canon.sources_of(key.scheme, key.id))
            repo.upsert_shareholder(key.scheme, key.id, names.get((key.scheme, key.id)), None, commit=False)
            status = identity_status(key)
            repo.set_shareholder_identity(key.scheme, key.id, raw_ids, status, commit=False)
            for s, i2 in canon.sources_of(key.scheme, key.id):
                if (s, i2) != (key.scheme, key.id):
                    repo.set_shareholder_identity(s, i2, raw_ids, status, commit=False)
            if key_rows:
                repo.touch_seen(ins, key.scheme, key.id, min(r["date"] for r in key_rows),
                                max(r["date"] for r in key_rows), commit=False)
    rows.sort(key=lambda r: (r["date"], r["id_scheme"], r["shareholder_id"]))

    # truncation detector: a daily history must reach back at least as far as the dated lists that mention the holder
    for key, lst in obs_by_key.items():
        hist = [o.date for o in lst if o.source == "api_history"]
        snap = [o.date for o in lst if o.source == "snapshot"]
        if hist and snap and min(snap) < min(hist):
            issue("warning", "history_shorter_than_dated_lists",
                  f"GetShareHolderHistory starts {min(hist)} but the dated list shows this holder on {min(snap)}: "
                  "the history parameter/endpoint may be truncating", date=min(snap).isoformat(), scheme=key.scheme, sid=key.id)

    check_percent_range(rows, issue)
    check_percent_sum(rows, issue)
    check_implied_total_shares(rows, share_changes + [ShareChange(a.date, a.old_total, a.new_total) for a in actions], issue)
    cands = []
    nm = {k: normalize_fa(names.get((k.scheme, k.id))) for k in series}
    for a, b, evidence in find_link_candidates(series, nm):
        repo.add_link_candidate(ins, (a.scheme, a.id), (b.scheme, b.id), evidence)
        cands.append(dict(scheme_a=a.scheme, id_a=a.id, scheme_b=b.scheme, id_b=b.id, evidence=evidence))
    n = repo.replace_holdings(ins, rows)

    daily = build_company_daily(ins, sym, calendar_all, rows, repo.get_share_counts(ins), action_records, total_count)
    repo.replace_company_daily(ins, daily)
    recon = build_reconciliation(ins, sym, rows, daily, action_records, xref_rows, xref_findings, cands, feed_structure,
                                 cfg.percent_tolerance)
    repo.replace_reconciliation(ins, recon)
    return dict(holdings_rows=n, holders_total=len(series), observations=len(observations),
                xref_inferred=sum(1 for r in xref_rows if r["status"] == "inferred_exact_match"),
                xref_unlinked=sum(1 for r in xref_rows if r["status"] == "unlinked_record_id"),
                reconciliation_items=len(recon), calendar_dates=len(calendar_all))


def Decimal_or_none(v):
    from decimal import Decimal
    return None if v is None else Decimal(str(v))


class Pipeline:
    def __init__(self, cfg: Config, repo: Repository, client: TsetmcClient, gate=None, brs_client=None):
        self.cfg, self.repo, self.client = cfg, repo, client
        self.gate = gate
        self.brs_client = brs_client
        self._market_indices_ready = False
        self.log = get_logger()

    def _gate_skipped_result(self, symbol: str, decision) -> SymbolResult:
        """Build the result for a gate refusal, with the required log line.

        This is the ONLY way an ineligible instrument leaves the pipeline:
        before resolve, before prices, before any historical request.
        """
        res = SymbolResult(symbol=decision.symbol or symbol, ins_code=decision.ins_code)
        res.status = "skipped"
        res.gate_skipped = True
        res.gate_category, res.gate_market, res.gate_reason = (
            decision.category, decision.market, decision.reason)
        self.log.info("SKIPPED | %s | %s | %s | %s | %s",
                      res.symbol, res.ins_code, res.gate_category, res.gate_market, res.gate_reason)
        return res

    def process(self, symbol: str) -> SymbolResult:
        res = SymbolResult(symbol=symbol)
        cfg, repo, log = self.cfg, self.repo, self.log
        ins = None
        try:
            # The eligibility gate runs BEFORE resolve_symbol: resolve
            # itself issues search/identity requests and upserts a
            # company row, so it is already part of collection.  An
            # ineligible instrument never gets that far.
            # getattr: the per-symbol-export tests build Pipelines via
            # __new__ (a stubbed process), bypassing __init__; a missing
            # gate there means the legacy ungated path, not a crash.
            gate = getattr(self, "gate", None)
            if gate is not None:
                decision = gate.check(symbol)
                res.ins_code = decision.ins_code
                if decision.symbol:
                    res.symbol = decision.symbol
                res.gate_category, res.gate_market, res.gate_reason = (
                    decision.category, decision.market, decision.reason)
                if not decision.eligible:
                    return self._gate_skipped_result(symbol, decision)
            else:
                log.warning("Pipeline running without an eligibility gate "
                            "(direct construction; production entry points always attach one)")
            log.info("Symbol %s", symbol)
            company = resolve_symbol(self.client, repo, cfg, symbol)
            ins, sym = company["ins_code"], company["symbol"]
            res.ins_code, res.symbol = ins, sym
            prog = repo.get_progress(ins)
            # Stage 39: --refetch-empty-snapshots re-enters a completed
            # symbol for exactly its empty-covered snapshot dates.  It is
            # not part of params_hash (it is a recovery action, not an
            # output-determining option), so without this exception a
            # completed symbol would be returned as "skipped" and the
            # refetch would never run.  The default path is unchanged:
            # with the flag off, the condition is exactly as before.
            # Incremental update (--update) is the same kind of
            # exception: it is not part of params_hash either, and it
            # re-enters a completed symbol so only uncovered, failed,
            # cooldown-expired, and non-final dates are requested.
            # Every per-stage coverage rule stays intact; the flag
            # changes only whether a completed symbol is skipped.
            if (prog and prog["status"] == "completed" and prog["params_hash"] == cfg.params_hash()
                    and not cfg.force_refresh and not cfg.refetch_empty_snapshots
                    and not getattr(cfg, "incremental_update", False)):
                log.info("Skipping %s (%s): already completed with identical parameters (use --force-refresh)", sym, ins)
                res.status = "skipped"
                res.stats = json.loads(prog["detail"] or "{}")
                res.holdings_rows = res.stats.get("holdings_rows", 0)
                return res
            if (getattr(cfg, "incremental_update", False) and prog and prog["status"] == "completed"
                    and prog["params_hash"] == cfg.params_hash()):
                log.info("Incremental update %s (%s): re-entering completed symbol; "
                         "only uncovered, failed, and recent dates will be requested", sym, ins)

            repo.clear_run_artifacts(ins)

            def issue(severity, code, message="", *, date=None, scheme=None, sid=None, raw=None):
                repo.add_issue(ins_code=ins, symbol=sym, date=date, scheme=scheme, sid=sid,
                               severity=severity, code=code, message=message, raw=raw)

            params = cfg.params_hash()
            stats: dict = {"started_at": utcnow(),
                         "incremental_update": bool(getattr(cfg, "incremental_update", False))}
            requests0 = self.client.network_requests

            # Market benchmark sources are refreshed only after this instrument passes
            # the mandatory eligibility gate. Refused options/funds therefore trigger
            # no benchmark requests and cannot bypass the gate's no-network contract.
            if gate is not None and not getattr(self, "_market_indices_ready", False):
                index_summary = collect_market_index_histories(self.client, repo, cfg, issue)
                for market, index_result in index_summary.items():
                    log.info("Market benchmark %s: status=%s rows=%s",
                             market, index_result.get("status"), index_result.get("rows"))
                brs_client = getattr(self, "brs_client", None)
                if brs_client is not None:
                    snapshot_summary = collect_brsapi_index_snapshots(brs_client, repo, issue)
                    log.info("BRSAPI index snapshots: status=%s rows=%s",
                             snapshot_summary.get("status"), snapshot_summary.get("rows"))
                self._market_indices_ready = True

            repo.set_progress(ins, sym, "prices", "running", params)
            prices = collect_prices(self.client, repo, cfg, company, issue)
            stats["price_depth_check"] = cross_check_price_depth(self.client, repo, cfg, company, prices, issue)
            stats.update(price_records=len(prices), trading_days=sum(1 for p in prices if p.is_trading_day),
                         earliest_price_date=prices[0].date.isoformat() if prices else None,
                         latest_price_date=prices[-1].date.isoformat() if prices else None)

            repo.set_progress(ins, sym, "issued_shares", "running", params)
            info = collect_instrument_info(self.client, repo, cfg, company, issue)
            company = repo.get_company(ins)
            classification = collect_instrument_classification(self.client, repo, cfg, company, issue)
            brsapi_result = collect_brsapi_instrument(getattr(self, "brs_client", None), repo, company, issue)
            dividend_result = collect_dividend_notices(self.client, repo, cfg, company, issue)
            stats["industry_classification_status"] = "available" if classification and (classification.get("c_sec_val") or classification.get("c_so_sec_val")) else "unavailable"
            stats["brsapi_instrument_data"] = brsapi_result
            stats["codal_dividend_notice_search"] = dividend_result
            stats["current_issued_shares"] = info["total"] if info else None
            feed = collect_feed(self.client, repo, cfg, company, issue)
            stats.update(share_change_events=len(feed.changes), share_change_feed=feed.structure)

            day_rows = repo.get_trading_days(ins)
            price_map = {r["date"]: r for r in day_rows}
            exchange_days = sorted(dt.date.fromisoformat(r["date"]) for r in day_rows)
            trading = sorted(dt.date.fromisoformat(r["date"]) for r in day_rows if r["is_trading_day"])
            snap_basis = exchange_days if cfg.snapshot_mode == "full" else trading

            repo.set_progress(ins, sym, "holder_discovery", "running", params)
            identity = IdentityService(repo, ins, sym)
            pre_actions = to_corp_actions([dict(action_type=("capital_increase" if (c.new_shares or 0) > (c.old_shares or 0) else "capital_decrease"),
                                                effective_date=c.date.isoformat(), old_total_shares=c.old_shares,
                                                new_total_shares=c.new_shares) for c in feed.changes if c.old_shares and c.new_shares])
            dates = select_snapshot_dates(snap_basis, pre_actions, cfg.snapshot_mode, cfg.snapshot_step, cfg.from_date, cfg.to_date)
            log.info("Snapshot mode=%s: %d dates in scope", cfg.snapshot_mode, len(dates))
            # Stage 38 reporting only: the trading-day map comes from the
            # calendar the pipeline already built; it is passed to
            # discover_holders solely to split empty counts by trading
            # status.  It changes no request, skip, cache or coverage
            # rule, and snapshot scope is unchanged (full mode still
            # requests every exchange day).
            trading_map = {dt.date.fromisoformat(r["date"]): bool(r["is_trading_day"]) for r in day_rows}
            disc = discover_holders(self.client, repo, cfg, company, identity, dates, issue,
                                    trading_days=trading_map)
            stats.update(current_holders=len(disc.last_rows), snapshot_dates_in_scope=len(dates),
                         snapshot_requests=disc.requested, snapshot_skipped_covered=disc.skipped_covered,
                         snapshot_empty=disc.empty_responses, snapshot_empty_trading=disc.empty_trading,
                         snapshot_empty_nontrading=disc.empty_nontrading,
                         snapshot_empty_unknown=disc.empty_unknown,
                         snapshot_refetch_empty_selected=disc.refetch_empty_selected,
                         snapshot_refetch_empty_requested=disc.refetch_empty_requested,
                         snapshot_failed=disc.failed, snapshot_mode=cfg.snapshot_mode)

            repo.set_progress(ins, sym, "holder_history", "running", params)
            hist = collect_holder_histories(self.client, repo, cfg, company, identity, disc.keys, issue)
            if cfg.with_other_holdings:
                stats["other_holdings"] = collect_other_holdings_api(self.client, repo, cfg, company, identity, disc.keys, issue)
            # Stage 38 reporting only: holder-history coverage is
            # restricted to this run's canonical todo set (the same set
            # collect_holder_histories canonicalised), so rows left over
            # from an earlier run's different holder set cannot inflate
            # the counts.  These stats flow into the exported metadata
            # via the run.* keys, like every other stats entry.
            todo_refs = {identity.canonical(k).ref() for k in disc.keys}
            hh_cov = repo.get_coverage(ins, "holder_history")
            hh_counts: dict[str, int] = {}
            for (ep_, ref), c in hh_cov.items():
                if ref in todo_refs:
                    hh_counts[c["status"]] = hh_counts.get(c["status"], 0) + 1
            stats.update(holder_history_total=len(todo_refs),
                         holder_history_attempted=len(todo_refs) - hh_counts.get("skipped_ondate", 0),
                         holder_history_ok=hh_counts.get("ok", 0),
                         holder_history_empty=hh_counts.get("empty", 0),
                         holder_history_not_found=hh_counts.get("not_found", 0),
                         holder_history_no_history_id=hh_counts.get("no_history_id", 0),
                         holder_history_failed=hh_counts.get("failed", 0),
                         holder_history_skipped_ondate=hh_counts.get("skipped_ondate", 0))

            repo.set_progress(ins, sym, "dated_issued_shares", "running", params)
            obs_dates = {dt.date.fromisoformat(r["row_date"]) for r in repo.get_observations(ins) if r["row_date"]}
            calendar = sorted(set(exchange_days) | obs_dates)
            points = collect_dated_share_counts(self.client, repo, cfg, company, calendar, issue)
            derived = derive_events_from_points(points)
            records = finalize_actions(repo, company, feed, derived, issue)
            actions = to_corp_actions(records)
            avail = [d for d, (t, _) in points.items() if t is not None]
            # Stage 38 reporting only: per-symbol breakdown of the dated
            # issued-share outcomes, read from post-run coverage state.
            # These are the dates currently in each state after this
            # run (a date exhausted in an earlier run and still inside
            # its cooldown counts as currently 500-affected, because it
            # is still missing for that reason); they are not a strict
            # per-run delta, and no retry, cooldown or eligibility rule
            # is changed to produce them.  The endpoint_down key is a
            # single run-level marker, not a per-date row, so it is
            # reported as a boolean.
            ih_cov = repo.get_coverage(ins, "instrument_history")
            ih_counts: dict[str, int] = {}
            for (ep_, key), c in ih_cov.items():
                if key.startswith("dEven:"):
                    ih_counts[c["status"]] = ih_counts.get(c["status"], 0) + 1
            stats.update(issued_shares_dates_available=len(avail), issued_shares_dates_requested=len(points),
                         issued_shares_earliest=min(avail).isoformat() if avail else None,
                         issued_shares_latest=max(avail).isoformat() if avail else None,
                         issued_shares_http500_exhausted_dates=ih_counts.get("http_500_exhausted", 0),
                         issued_shares_http500_endpoint_down=any(
                             c["status"] == "http_500_endpoint_down" for c in ih_cov.values()),
                         issued_shares_empty_dates=ih_counts.get("empty", 0),
                         issued_shares_not_found_dates=ih_counts.get("not_found", 0),
                         issued_shares_failed_dates=ih_counts.get("failed", 0),
                         issued_shares_unparseable_dates=ih_counts.get("unparseable", 0),
                         corporate_action_events=len([r for r in records if r["action_type"] != "price_adjustment"]))

            fund = collect_fund(self.client, repo, cfg, company, issue)
            repo.set_progress(ins, sym, "build", "running", params)
            company = repo.get_company(ins)
            b = build_from_observations(cfg, repo, company, price_map, calendar, actions, feed.changes, feed.ok, points,
                                        issue, records, feed.structure, fund)
            stats.update(b)
            analytics = repo.rebuild_instrument_analytics(ins)
            stats["instrument_analytics"] = analytics
            res.holdings_rows, res.holders = b["holdings_rows"], b["holders_total"]
            rows = repo.get_holdings(ins)
            # Count current holders that actually have holdings rows after xref canonicalization.
            # Using len(hist) from collect_holder_histories is insufficient because the
            # GetShareHolderHistory API may return no rows while snapshot data exists for the holder.
            # BUG-009: canonicalize current-holder keys through the stored xref (written by
            # build_from_observations above) before comparing with the canonical holdings rows.
            current_holder_keys = {(k.scheme, k.id) for k, _ in disc.last_rows}
            holders_with_history = count_holders_with_history(repo.get_xref(ins), current_holder_keys, rows)
            stats.update(holders_with_history=holders_with_history,
                         earliest_holding_date=min((r["date"] for r in rows), default=None),
                         latest_holding_date=max((r["date"] for r in rows), default=None),
                         issues=len(repo.get_issues(ins)), gaps=len(repo.get_gaps(ins)),
                         network_requests=self.client.network_requests - requests0, finished_at=utcnow())
            repo.set_progress(ins, sym, "done", "completed", params, json.dumps(stats))
            log.info("Shareholders found: %d", res.holders)
            log.info("Historical records: %d", res.holdings_rows)
            log.info("Completed %s", sym)
            res.status, res.stats = "completed", stats
        except Exception as e:                    # keep batch runs alive; the failure is recorded
            res.status, res.error = "failed", f"{type(e).__name__}: {e}"
            log.error("FAILED %s: %s", symbol, res.error)
            log.error(traceback.format_exc())
            if ins:
                repo.set_progress(ins, res.symbol, "failed", "failed", self.cfg.params_hash(), res.error)
                repo.add_issue(ins_code=ins, symbol=res.symbol, severity="error", code="symbol_failed", message=res.error)
        return res

    def eligible_refs(self, refs):
        """Return only the refs the eligibility gate approves, dropping
        everything else before any processing starts.

        Options, funds, debt, rights, futures, commodities and anything
        unclassified never enter the run at all: they are not counted in
        the run total, never appear in the run, and never get a
        gate-skipped result. The gate check is the same one process_all
        applies per symbol (stored universe row first, metadata-only
        classification for unknown instruments, which is then stored), so
        a newly listed eligible equity is still discovered. With no gate
        attached (direct construction; production entry points always
        attach one) the list is returned unchanged.
        """
        gate = getattr(self, "gate", None)
        if gate is None:
            self.log.warning("Pipeline running without an eligibility gate "
                             "(direct construction; production entry points always attach one)")
            return list(refs)
        kept = []
        dropped = Counter()
        for ref in refs:
            decision = gate.check(ref.ins_code, mw_ref=ref)
            if decision.eligible:
                kept.append(ref)
            else:
                dropped[(decision.category, decision.market)] += 1
        self.log.info("Eligibility filter: kept %d of %d instruments; dropped %s",
                      len(kept), len(refs), dict(dropped))
        return kept

    def process_all(self, limit: int | None = None, on_complete=None,
                    refs: list | None = None) -> list[SymbolResult]:
        """Process every instrument in order, optionally notifying a
        caller after each individual symbol finishes.

        ``refs`` supplies an explicit instrument list instead of fetching
        the market watch (used by tests and by callers that already
        resolved the list); ``limit`` still slices it.  With ``refs=None``
        behaviour is exactly as before.

        ``on_complete`` (when given) is called with the SymbolResult
        immediately after that symbol's ``process()`` returns -- and, for
        a symbol skipped as already completed, immediately after the
        skipped result is created -- so the caller can export that
        symbol's workbook without waiting for the whole batch.  It is
        NOT called for failed results (a failed symbol must never be
        exported as if it had succeeded).  If the callback raises, the
        exception is logged, recorded on ``result.export_error``, and
        processing continues with the next symbol: an export failure
        must not falsely mark a successfully processed symbol as
        failed, and the missing workbook remains recoverable because
        a later run still treats the symbol as skipped-with-missing-
        output.  With no callback, behaviour is exactly as before.
        """
        if refs is None:
            self.log.info("Loading symbols")
            refs = list_all_instruments(self.client, self.cfg)
        else:
            self.log.info("Processing %d given instruments", len(refs))
        if limit:
            refs = refs[:limit]
        # Drop everything the gate refuses before the run starts, so the
        # run total counts eligible instruments only (see eligible_refs).
        # The per-symbol gate check in the loop below stays as defence in
        # depth: it always passes for pre-filtered refs.
        refs = self.eligible_refs(refs)
        self.log.info("Instruments to process: %d", len(refs))
        gate = getattr(self, "gate", None)
        if gate is None:
            self.log.warning("Pipeline running without an eligibility gate "
                             "(direct construction; production entry points always attach one)")
        results = []

        def _notify(result: SymbolResult) -> None:
            # Gate-skipped results are never exported: a refused
            # instrument must not gain a workbook from a rerun, even
            # when it was completed by an earlier ungated run.
            if result.gate_skipped:
                return
            if on_complete is None or result.status == "failed":
                return
            try:
                on_complete(result)
            except Exception as e:  # export failure, not processing failure
                result.export_error = f"{type(e).__name__}: {e}"
                self.log.error("Export failed for %s (%s): %s", result.symbol, result.ins_code,
                               result.export_error)

        for i, ref in enumerate(refs, 1):
            self.log.info("[%d/%d] %s", i, len(refs), ref.symbol)
            # Gate first, before the completed-skip: an instrument
            # completed by an earlier ungated run must still be refused
            # (and never re-exported) once it is known to be ineligible.
            if gate is not None:
                decision = gate.check(ref.ins_code, mw_ref=ref)
                if not decision.eligible:
                    results.append(self._gate_skipped_result(ref.symbol or "", decision))
                    continue
            prog = self.repo.get_progress(ref.ins_code)
            # Incremental update (--update) re-enters a completed
            # symbol here exactly as in process(): the gate above has
            # already approved it, and process() applies the same
            # exception before any request.
            if (prog and prog["status"] == "completed" and prog["params_hash"] == self.cfg.params_hash()
                    and not self.cfg.force_refresh
                    and not getattr(self.cfg, "incremental_update", False)):
                skipped = SymbolResult(ref.symbol or "", ref.ins_code, "skipped")
                if gate is not None:
                    # The gate already approved this instrument above;
                    # record its decision so batch summaries can count
                    # eligible instruments by market.
                    skipped.gate_category, skipped.gate_market, skipped.gate_reason = (
                        decision.category, decision.market, decision.reason)
                results.append(skipped)
                self.log.info("Skipping %s: completed earlier", ref.symbol)
                _notify(skipped)
                continue
            result = self.process(ref.ins_code)
            results.append(result)
            _notify(result)
        return results
