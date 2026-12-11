"""CLI entry point.

  python main.py --symbol فملی
  python main.py --symbol فملی --from-date 1398-01-01 --to-date 1405-07-05
  python main.py --symbol فملی --force-refresh
  python main.py --all [--limit 50]
  python main.py --symbol فملی --export-only        # rebuild the Excel from the local DB (no network)
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

import sqlite3

from collectors.companies import AmbiguousSymbol, resolve_symbol
from collectors.brsapi import collect_brsapi_index_snapshots
from collectors.market_indices import collect_market_index_histories
from collectors.pipeline import Pipeline
from collectors.total_shares import recover_instrument_history
from config import PRICE_FIELDS, PROJECT_ROOT, SNAPSHOT_MODES, Config
from database.repository import Repository
from database.sqlite import connect, connect_readonly
from exporters.excel import export_symbol, safe_filename
from providers.tsetmc.client import TsetmcClient
from providers.brsapi.client import BrsApiClient
from services.eligibility import EligibilityGate, MappingRefusal, require_mapping
from services.equities import counts_summary, discover_equities, export_pending, run_equities
from services.universe import load_market_mapping
from utils.dates import parse_user_date
from utils.logging_setup import setup_logging
from utils.text import normalize_fa


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="TSETMC shareholder holdings history (Phase 1)")
    g = p.add_mutually_exclusive_group(required=False)
    g.add_argument("--symbol", help="symbol (e.g. فملی) or 14-17 digit insCode")
    g.add_argument("--all", action="store_true", help="process every instrument in the market watch")
    # Equities workflow (TSE/IFB listed shares only): discovery stores
    # the classified universe; download/resume process exactly that
    # universe with immediate per-stock export; export-pending retries
    # failed exports with no network.  See services/equities.py.
    g.add_argument("--discover-equities", action="store_true",
                   help="classify the market-watch universe (TSE/IFB equities vs excluded/review) and store it")
    g.add_argument("--download-equities", action="store_true",
                   help="download the stored eligible universe, exporting each stock immediately on completion")
    g.add_argument("--resume-equities", action="store_true",
                   help="same as --download-equities; completed symbols are skipped, missing workbooks re-exported")
    g.add_argument("--export-pending", action="store_true",
                   help="no network: export completed-but-unexported eligible stocks only")
    p.add_argument("--equity-markets", default=None,
                   help="operator-verified board-label mapping JSON (default: <project>/equity_markets.json). "
                        "REQUIRED for --all/--symbol/--recover-history/--download-equities/--resume-equities: "
                        "a missing, empty, or invalid mapping refuses collection instead of falling back "
                        "to the unrestricted universe. Only --discover-equities and the network-free "
                        "export paths run without it.")
    p.add_argument("--limit", type=int, help="with --all: only the first N instruments")
    # Parallel download REMOVED 2026-11-11 (user request): --workers > 1
    # used to split --all across worker processes, but concurrent writers
    # on one SQLite database kept failing with "database is locked" (a
    # sibling holding the write lock through a multi-thousand-row
    # transaction outlasts the 30 s busy timeout), so downloads are
    # sequential again.  --workers is kept only so an old command line
    # fails with a clear message instead of a bare argparse error; 1 is
    # the only accepted value.  The per-symbol "[i/N]" lines in the
    # single log are the progress display.
    p.add_argument("--workers", type=int, default=1,
                   help="accepted for compatibility; only 1 is allowed (parallel download removed 2026-11-11)")
    p.add_argument("--from-date", help="Jalali (1398-01-01) or Gregorian date")
    p.add_argument("--to-date")
    p.add_argument("--force-refresh", action="store_true", help="ignore cache + checkpoints")
    # Stage 39: targeted recovery only.  Re-fetches dated shareholder
    # snapshots currently covered as "empty" and in this run's snapshot
    # scope, bypassing the cache for exactly those requests.  It does
    # not refetch "ok" dates, other endpoints, or anything outside the
    # snapshot scope, and it does not change --force-refresh semantics.
    p.add_argument("--refetch-empty-snapshots", action="store_true",
                   help="re-fetch dated shareholder snapshots currently covered as empty (in-scope dates only)")
    # Incremental update: re-enter a completed symbol and request only
    # what is not yet covered (plus recent non-final dates).  It
    # changes no per-stage rule: covered final snapshot/History dates
    # are still skipped without a request, prices still arrive as one
    # whole list, holder history is still re-requested per current
    # holder (full-series endpoint), and the build/export still cover
    # the full history.  See Config.incremental_update.  It must not
    # be combined with --force-refresh (which ignores checkpoints) or
    # --recover-history / --export-only (separate modes); main()
    # rejects those combinations.
    p.add_argument("--update", dest="update", action="store_true", default=None,
                   help="update completed symbols: re-enter them and fetch only uncovered and recent dates, "
                        "instead of skipping them entirely (applies to --symbol/--all/--download-equities/--resume-equities). "
                        "On by default since 2026-12-01; use --no-update for the old skip behaviour.")
    p.add_argument("--no-update", dest="update", action="store_false",
                   help="skip completed symbols entirely (the pre-2026-12-01 behaviour)")
    p.add_argument("--export-only", action="store_true", help="no network: export from the local database")
    p.add_argument("--export-sector-index-data", action="store_true",
                   help="export sector-index source datasets from an explicitly prepared read-only SQLite snapshot")
    p.add_argument("--sector-index-snapshot-db", default=None,
                   help="pre-created WAL-consistent SQLite snapshot for sector-index export; never the live DB")
    p.add_argument("--sector-index-output-dir", default="output/sector_index_export/v1",
                   help="sector-index export bundle output directory")
    p.add_argument("--sector-index-from-date", default=None, help="optional Gregorian YYYY-MM-DD lower bound")
    p.add_argument("--sector-index-to-date", default=None, help="optional Gregorian YYYY-MM-DD upper bound")
    p.add_argument("--sector-index-group-code", action="append", default=[], help="exact sector code; repeatable")
    p.add_argument("--sector-index-ins-code", action="append", default=[], help="exact instrument ins_code; repeatable")
    p.add_argument("--sector-index-incremental", action="store_true", help="write immutable date-scoped delta bundle")
    p.add_argument("--sector-index-full-refresh", action="store_true", help="allow atomic replacement of existing output")
    p.add_argument("--sector-index-dry-run", action="store_true", help="validate source and report export plan only")
    p.add_argument("--verify-sector-index-export", action="store_true", help="verify bundle manifest and checksums")
    p.add_argument("--rebuild-analytics", action="store_true", help="rebuild per-instrument price return analytics from stored data; no network")
    # Stage 47: History-only recovery.  Retries exactly the eligible
    # GetInstrumentHistory dates (see collectors/total_shares.py) for
    # one explicitly selected instrument, without prices, snapshots,
    # holder history, progress resets, or --force-refresh.  --dry-run
    # prints the plan from a read-only connection and makes zero
    # network requests and zero database writes.
    p.add_argument("--recover-history", action="store_true",
                   help="recover eligible GetInstrumentHistory dates for --symbol only (no prices, snapshots, or holder history)")
    p.add_argument("--dry-run", action="store_true",
                   help="with --recover-history: report the recovery plan without network requests or database writes")
    # BUG-003: defaults are None, meaning "use the Config default", which is
    # anchored to the project root.  An explicitly supplied relative path
    # keeps its ordinary meaning: it is resolved against the current
    # working directory, not silently re-anchored to the project root.
    p.add_argument("--db", default=None,
                   help="database path (default: <project>/data/tsetmc_holdings.sqlite; "
                        "an explicit relative path is resolved against the working directory)")
    p.add_argument("--output-dir", default=None,
                   help="export directory (default: <project>/output; "
                        "an explicit relative path is resolved against the working directory)")
    # Stage 30: same convention as --db/--output-dir (BUG-003 policy).
    # The log directory had no CLI override, so an isolated run always
    # appended to <project>/data/logs/pipeline.log.  Supplying --log-dir
    # routes logging setup to that directory instead; omitting it keeps
    # the Config default (PROJECT_ROOT / "data/logs") exactly.
    p.add_argument("--log-dir", default=None,
                   help="log directory (default: <project>/data/logs; "
                        "an explicit relative path is resolved against the working directory)")
    p.add_argument("--price-field", default="pClosing", choices=sorted(PRICE_FIELDS))
    p.add_argument("--snapshot-mode", default="full", choices=SNAPSHOT_MODES,
                   help="full = every exchange day (default, resumable); sparse = sampled; none = current holders only")
    p.add_argument("--snapshot-step", type=int, default=60)
    p.add_argument("--history-days", type=int, default=100000)
    p.add_argument("--total-shares-mode", default="auto", choices=("none", "auto", "full", "adaptive"),
                   help="dated issued-share lookups (GetInstrumentHistory); auto = full when <= 600 dates")
    p.add_argument("--total-shares-step", type=int, default=10)
    p.add_argument("--no-price-crosscheck", action="store_true", help="skip the legacy price-depth cross-check")
    p.add_argument("--probe-record-ids", action="store_true", help="also try GetShareHolderHistory with on-date record ids")
    p.add_argument("--fund-reg-no", type=int, help="Fund/GetFundInDetail regNo (the source does not link it to insCode)")
    p.add_argument("--sources", default="api,legacy", help="holder history sources in fallback order")
    p.add_argument("--with-other-holdings", action="store_true")
    p.add_argument("--proxy", help="e.g. http://host:port (cdn.tsetmc.com may reject foreign IPs)")
    p.add_argument("--min-interval", type=float, default=0.3, help="seconds between network requests")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def make_config(a: argparse.Namespace) -> Config:
    # Only pass db_path / output_dir when the user actually supplied them;
    # otherwise Config's project-root-anchored defaults apply (BUG-003).
    # Passing the old string defaults here would have reintroduced the
    # CWD-relative behaviour for every invocation without --db.
    supplied: dict = {}
    if a.db is not None:
        supplied["db_path"] = Path(a.db)
    if a.output_dir is not None:
        supplied["output_dir"] = Path(a.output_dir)
    if a.log_dir is not None:
        supplied["log_dir"] = Path(a.log_dir)
    return Config(
        force_refresh=a.force_refresh, refetch_empty_snapshots=a.refetch_empty_snapshots,
        incremental_update=True if a.update is None else a.update, **supplied,
                        price_field=a.price_field, snapshot_mode=a.snapshot_mode, snapshot_step=a.snapshot_step,
        history_days=a.history_days, total_shares_mode=a.total_shares_mode, total_shares_step=a.total_shares_step,
        price_crosscheck=not a.no_price_crosscheck, probe_record_ids=a.probe_record_ids, fund_reg_no=a.fund_reg_no, holder_history_sources=tuple(s.strip() for s in a.sources.split(",") if s.strip()),
        with_other_holdings=a.with_other_holdings, proxy=a.proxy, min_interval_s=a.min_interval,
        from_date=parse_user_date(a.from_date) if a.from_date else None,
        to_date=parse_user_date(a.to_date) if a.to_date else None)


def export_result(repo, cfg, log, r) -> None:
    """Per-symbol export, used as the process_all callback and for the
    single-symbol path.  Semantics are exactly the old post-batch
    loop's: failed results are never exported; completed results
    always are; skipped results are exported only when their workbook
    does not already exist (the resume-recovery path).  An export
    exception propagates to the caller: in the batch path
    Pipeline.process_all records it on r.export_error and continues
    with the next symbol; in the single-symbol path it propagates from
    main, as before, rather than being silently swallowed.
    """
    if r.status == "failed":
        return
    if getattr(r, "gate_skipped", False):
        # A refused instrument never gains a workbook, even when an
        # earlier ungated run completed it and the workbook is missing.
        return
    company = repo.get_company(r.ins_code) if r.ins_code else None
    if not company:
        return
    out = Path(cfg.output_dir) / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    if r.status == "completed" or not out.exists():
        log.info("Excel written: %s", export_symbol(repo, cfg, company))


def prepare_analytics_sources(cfg, repo, tsetmc_client, log):
    """Create the optional BRSAPI client without making a request before eligibility is checked."""
    if cfg.brsapi_api_key:
        return BrsApiClient(cfg, repo)
    log.info("BRSAPI collection is disabled; set BRSAPI_API_KEY to enable adjusted candles and investor flows")
    return None

def finalize_analytics(repo, log):
    rank_count = repo.rank_instrument_relative_strength()
    rotation = repo.rebuild_group_rotation()
    log.info("Analytics rebuild: cross-sectional RS ranks=%d; group rotation rows=%d; groups=%d; "
             "membership observations=%d",
             rank_count, rotation["rotation_rows"], rotation["groups"], rotation["membership_observations"])
    return rotation


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # Sector-index export is a standalone, read-only workflow. It never opens
    # the live DB, runs migrations, starts collectors, or touches TSETMC.
    if args.verify_sector_index_export:
        from sector_index_export import verify_bundle
        import json
        try:
            result = verify_bundle(args.sector_index_output_dir)
        except Exception as exc:
            print(f"sector-index export verification failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.export_sector_index_data:
        from sector_index_export import export_bundle
        import json
        if not args.sector_index_snapshot_db:
            print("error: --export-sector-index-data requires --sector-index-snapshot-db; live DB access is not implicit", file=sys.stderr)
            return 2
        try:
            result = export_bundle(args.sector_index_snapshot_db, args.sector_index_output_dir,
                start_date=args.sector_index_from_date, end_date=args.sector_index_to_date,
                group_codes=args.sector_index_group_code, instrument_ids=args.sector_index_ins_code,
                incremental=args.sector_index_incremental, full_refresh=args.sector_index_full_refresh,
                dry_run=args.sector_index_dry_run)
        except Exception as exc:
            print(f"sector-index export failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    cfg = make_config(args)
    import logging

    # Stage 47: recovery combination checks come first, before any
    # logging setup, connection, or export-only branch, so a misuse
    # can never silently become a different mode.
    if args.dry_run and not args.recover_history:
        print("error: --dry-run requires --recover-history", file=sys.stderr)
        return 2
    if args.recover_history and args.export_only:
        print("error: --recover-history cannot be combined with --export-only", file=sys.stderr)
        return 2
    if args.recover_history and args.all:
        print("error: --recover-history requires one explicit --symbol, never --all", file=sys.stderr)
        return 2
    if args.recover_history and args.force_refresh:
        print("error: --recover-history must not be combined with --force-refresh", file=sys.stderr)
        return 2
    if args.recover_history and not args.symbol:
        print("error: --recover-history requires --symbol", file=sys.stderr)
        return 2

    # Incremental update: contradictory or separate-mode combinations
    # are rejected here, before any logging setup, connection, or
    # collection, so a misuse can never silently become a different
    # mode (same placement policy as the recovery checks above).
    if args.update is True and args.force_refresh:
        print("error: --update must not be combined with --force-refresh "
              "(update respects checkpoints; refresh ignores them)", file=sys.stderr)
        return 2
    if args.update is True and args.recover_history:
        print("error: --update cannot be combined with --recover-history", file=sys.stderr)
        return 2
    if args.update is True and args.export_only:
        print("error: --update cannot be combined with --export-only", file=sys.stderr)
        return 2

    # Parallel download was removed 2026-11-11 (user request): --workers
    # > 1 is rejected here, before any logging setup, connection, or
    # collection, so a misuse can never silently become a different mode
    # (same placement policy as the recovery checks above).  --shard-file
    # no longer exists as an argument, so argparse rejects it with exit 2.
    if args.workers < 1:
        print("error: --workers must be >= 1", file=sys.stderr)
        return 2
    if args.workers > 1:
        print("error: parallel download was removed on 2026-11-11 (concurrent writers kept "
              "locking the database); run without --workers", file=sys.stderr)
        return 2

    # Equities mode selection (mutually exclusive with the classic modes;
    # the old required --symbol/--all group is now validated here so the
    # new modes can run without them).
    equities_flags = [args.discover_equities, args.download_equities,
                      args.resume_equities, args.export_pending]
    if sum(1 for f in equities_flags if f) > 1:
        print("error: only one equities mode may be given", file=sys.stderr)
        return 2
    equities_mode = (args.discover_equities or args.download_equities
                     or args.resume_equities or args.export_pending)
    if equities_mode and (args.symbol or args.all or args.export_only or args.recover_history):
        print("error: an equities mode cannot be combined with --symbol/--all/--export-only/--recover-history",
              file=sys.stderr)
        return 2
    if args.rebuild_analytics and (args.symbol or args.all or args.export_only or args.recover_history or equities_mode):
        print("error: --rebuild-analytics is a standalone local-database mode", file=sys.stderr)
        return 2
    if args.rebuild_analytics:
        log = setup_logging(cfg.log_dir, logging.DEBUG if args.verbose else logging.INFO)
        conn = connect(cfg.db_path)
        repo = Repository(conn)
        try:
            rows = repo.conn.execute("SELECT ins_code,symbol FROM companies ORDER BY symbol").fetchall()
            if args.limit is not None:
                rows = rows[:args.limit]
            for item in rows:
                summary = repo.rebuild_instrument_analytics(item["ins_code"])
                log.info("Analytics %s: raw_returns=%d adjusted_total_returns=%d RS_rows=%d benchmark=%s",
                         item["symbol"], summary["price_return_rows"], summary["adjusted_return_rows"],
                         summary["relative_strength_rows"], summary.get("benchmark_id"))
            finalize_analytics(repo, log)
            return 0
        finally:
            conn.close()

    if args.export_only and not args.symbol:
        print("error: --export-only requires --symbol", file=sys.stderr)
        return 2
    if not (args.symbol or args.all or equities_mode or args.export_only or args.recover_history or args.rebuild_analytics):
        print("error: one of --symbol, --all, --discover-equities, --download-equities, "
              "--resume-equities, --export-pending is required", file=sys.stderr)
        return 2

    if args.export_only:
        # BUG-014: export-only must never create, migrate or modify the
        # database, so it does NOT use connect().  It opens the existing
        # file read-only, and it does not log to the project log file
        # either (setup_logging(None) = stdout only): the only intended
        # file write of this command is the Excel workbook itself.
        # A missing file, an unreadable file, or an incompatible (v1)
        # schema is a clear nonzero failure, not a silent migration:
        # the user is told to run the normal workflow separately, which
        # is the only path that may migrate a database.
        log = setup_logging(None, logging.DEBUG if args.verbose else logging.INFO)
        log.info("Starting (export-only, read-only database)")
        try:
            conn = connect_readonly(cfg.db_path)
        except FileNotFoundError as e:
            log.error("export-only: %s", e)
            return 1
        except sqlite3.Error as e:
            log.error("export-only: cannot open database read-only: %s", e)
            return 1
        repo = Repository(conn)
        try:
            # BUG-004: an ambiguous normalized symbol must not fall through to an
            # arbitrary company.  Report it and stop; re-running with an explicit
            # insCode resolves through the unique get_company lookup below.
            try:
                company = repo.find_company_by_symbol(normalize_fa(args.symbol or ""))
            except AmbiguousSymbol as e:
                log.error("ambiguous symbol: %s", e)
                return 1
            company = company or repo.get_company(args.symbol or "")
            if not company:
                log.error("symbol not in local database; run without --export-only first")
                return 1
            try:
                out = export_symbol(repo, cfg, company)
            except sqlite3.Error as e:
                log.error("export-only: database schema is incompatible (older schema?): %s; "
                          "export-only does not migrate databases — run the normal workflow "
                          "on a copy first if a migration is needed", e)
                return 1
            log.info("Excel written: %s", out)
            return 0
        finally:
            conn.close()

    if args.recover_history:
        # Stage 47: History-only recovery.  The company is resolved
        # from the local database only (no network resolution), so the
        # instrument must already have been collected once.  Dry-run
        # uses a read-only connection (BUG-014) and no client at all,
        # which makes zero-network / zero-write structural, not just
        # a property of the code path.  Live recovery uses the normal
        # writable connection but never constructs a Pipeline, so no
        # prices, snapshots, holder history, progress write, or export
        # can happen on this path.  Only the symbol as typed by the
        # user is logged, never the insCode.
        if args.dry_run:
            log = setup_logging(None, logging.DEBUG if args.verbose else logging.INFO)
            log.info("Starting (history recovery dry-run, read-only database)")
        else:
            log = setup_logging(cfg.log_dir, logging.DEBUG if args.verbose else logging.INFO)
            log.info("Starting (history recovery)")
        try:
            conn = connect_readonly(cfg.db_path) if args.dry_run else connect(cfg.db_path)
        except FileNotFoundError as e:
            log.error("history recovery: %s", e)
            return 1
        except sqlite3.Error as e:
            log.error("history recovery: cannot open database: %s", e)
            return 1
        repo = Repository(conn)
        try:
            try:
                company = repo.find_company_by_symbol(normalize_fa(args.symbol or ""))
            except AmbiguousSymbol as e:
                log.error("ambiguous symbol: %s", e)
                return 1
            company = company or repo.get_company(args.symbol or "")
            if not company:
                log.error("symbol not in local database; run a normal collection first")
                return 1
            ins = company["ins_code"]

            # Download-eligibility gate: history recovery is a collection
            # path, so it is gated like every other one.  Dry-run keeps
            # its zero-network promise: the gate uses stored
            # classification only and refuses anything unclassified
            # instead of fetching metadata.
            mapping_path = Path(args.equity_markets) if args.equity_markets else PROJECT_ROOT / "equity_markets.json"
            try:
                mapping = require_mapping(mapping_path)
            except MappingRefusal as e:
                log.error("%s", e)
                print(f"error: {e}", file=sys.stderr)
                return 1
            client = None if args.dry_run else TsetmcClient(cfg, repo)
            try:
                gate = EligibilityGate(repo, client, cfg, mapping)
                decision = gate.check(ins, metadata_allowed=not args.dry_run)
                if not decision.eligible:
                    log.error("history recovery refused for %s: %s", args.symbol, decision.reason)
                    print(f"error: history recovery refused for {args.symbol}: {decision.reason}",
                          file=sys.stderr)
                    return 1

                def _issue(severity, code, message="", *, date=None, scheme=None, sid=None, raw=None):
                    repo.add_issue(ins_code=ins, symbol=company["symbol"], date=date, scheme=scheme,
                                   sid=sid, severity=severity, code=code, message=message, raw=raw)

                if args.dry_run:
                    result = recover_instrument_history(None, repo, cfg, company, _issue, dry_run=True)
                else:
                    result = recover_instrument_history(client, repo, cfg, company, _issue)
            finally:
                if client is not None:
                    client.close()
            status = result["status"]
            budget = result["budget"]
            log.info("history recovery %s: status=%s eligible=%d excluded_cooldown=%d "
                     "skipped_ok_empty=%d endpoint_down_active=%s endpoint_down_expired=%s "
                     "budget_500_case_max=%d budget_absolute_max=%d",
                     args.symbol, status, result["eligible_count"], result["excluded_cooldown_count"],
                     result["skipped_ok_empty_count"], result["endpoint_down_active"],
                     result["endpoint_down_expired"], budget["max_requests_if_all_500_or_ok"],
                     budget["max_requests_absolute"])
            if status == "dry_run":
                for day in result["eligible"]:
                    log.info("history recovery %s: would retry %s", args.symbol, day)
            elif status == "recovered":
                log.info("history recovery %s: requests=%d", args.symbol, result["requests"])
                for outcome in result["outcomes"]:
                    log.info("history recovery %s: %s %s -> %s total=%s", args.symbol,
                             outcome["date"], outcome["before"], outcome["after"],
                             outcome["total_shares"])
            elif status == "blocked":
                log.error("history recovery %s: blocked: %s", args.symbol, result["reason"])
                return 1
            return 0
        finally:
            conn.close()

    if equities_mode:
        mapping_path = Path(args.equity_markets) if args.equity_markets else PROJECT_ROOT / "equity_markets.json"
        log = setup_logging(cfg.log_dir, logging.DEBUG if args.verbose else logging.INFO)
        conn = connect(cfg.db_path)
        repo = Repository(conn)
        try:
            if args.discover_equities:
                # Discovery is a metadata census, not collection: it runs
                # with a lenient mapping load (an empty mapping simply
                # yields zero eligible and prints the observed labels
                # for the operator to verify).
                try:
                    mapping = load_market_mapping(mapping_path)
                except ValueError as e:
                    print(f"error: {e}", file=sys.stderr)
                    return 1
                log.info("Starting (equities discovery; mapping: %s, %d board labels)",
                         mapping_path, len(mapping))
                client = TsetmcClient(cfg, repo)
                try:
                    report = discover_equities(client, repo, cfg, mapping)
                finally:
                    client.close()
                log.info("Discovery: market-watch rows=%d duplicates_removed=%d candidates=%d",
                         report["market_watch_rows"], report["duplicates_removed"], report["candidates"])
                log.info("Discovery: eligible TSE=%d IFB=%d IFB Base=%d; excluded=%s; review=%d; ambiguous_symbols=%d",
                         report["eligible_tse"], report["eligible_ifb"], report["eligible_ifb_base"],
                         report["excluded_by_category"], report["review"], report["ambiguous_symbols"])
                log.info("Discovery: info_status=%s flow_title_sources=%s",
                         report["info_status"], report["flow_title_sources"])
                for value, n in sorted(report["flow_title_values"].items(), key=lambda kv: -kv[1]):
                    log.info("Discovery: observed board label %r: %d instruments", value, n)
                if report["eligible_total"] == 0:
                    log.warning("Discovery: zero eligible instruments. With an empty board-label mapping "
                                "this is expected: verify the observed board labels above, record the "
                                "TSE/IFB ones in %s, and re-run --discover-equities (stored evidence "
                                "is re-classified locally; no re-fetch is needed inside the cache TTL).",
                                mapping_path)
                return 0
            if args.export_pending:
                # No client is constructed here by design: export reads
                # only the local database, so this path cannot touch the
                # network even by accident.
                log.info("Starting (equities export-pending, no network)")
                summary = export_pending(repo, cfg, log)
                log.info("Export-pending: candidates=%d exported=%d failed=%d",
                         summary["candidates"], summary["exported"], len(summary["failed"]))
                return 1 if summary["failed"] else 0
            # --download-equities / --resume-equities (same engine;
            # resume is automatic: completed symbols are skipped).
            # Download is collection, so the mapping is required and
            # the pipeline is gated: run_equities iterates the stored
            # eligible universe, and Pipeline.process re-verifies each
            # instrument through the same gate before any request.
            try:
                mapping = require_mapping(mapping_path)
            except MappingRefusal as e:
                log.error("%s", e)
                print(f"error: {e}", file=sys.stderr)
                return 1
            log.info("Starting (equities download; limit=%s)", args.limit)
            client = TsetmcClient(cfg, repo)
            brs_client = prepare_analytics_sources(cfg, repo, client, log)
            pipeline = Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, mapping),
                                brs_client=brs_client)
            try:
                summary = run_equities(repo, cfg, pipeline.process, log, args.limit)
            except KeyboardInterrupt:
                log.warning("Interrupted - progress is checkpointed; re-run the same command to resume")
                return 130
            finally:
                client.close()
                if brs_client is not None:
                    brs_client.close()
            finalize_analytics(repo, log)
            log.info("Equities: eligible=%d downloaded=%d skipped=%d failed=%d exported=%d export_failed=%d "
                     "remaining_download=%d remaining_export=%d",
                     summary["eligible"], summary["downloaded"], summary["skipped"], len(summary["failed"]),
                     summary["exported"], len(summary["export_failed"]),
                     summary["remaining_download"], summary["remaining_export"])
            if summary["failed"]:
                log.error("Equities: failed downloads: %s", summary["failed"])
            if summary["export_failed"]:
                log.error("Equities: failed exports (retry with --export-pending): %s", summary["export_failed"])
            return 1 if (summary["failed"] or summary["export_failed"]) else 0
        finally:
            conn.close()

    log = setup_logging(cfg.log_dir, logging.DEBUG if args.verbose else logging.INFO)
    log.info("Starting")
    # Download-eligibility gate: --all/--symbol are collection, so a
    # missing, empty, or invalid mapping refuses to start instead of
    # falling back to the unrestricted market watch.
    mapping_path = Path(args.equity_markets) if args.equity_markets else PROJECT_ROOT / "equity_markets.json"
    try:
        mapping = require_mapping(mapping_path)
    except MappingRefusal as e:
        log.error("%s", e)
        print(f"error: {e}", file=sys.stderr)
        return 1
    conn = connect(cfg.db_path)
    repo = Repository(conn)

    client = TsetmcClient(cfg, repo)
    brs_client = prepare_analytics_sources(cfg, repo, client, log)
    pipeline = Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, mapping),
                        brs_client=brs_client)
    failed = 0
    try:
        if args.all:
            # The callback runs inside process_all, immediately after
            # each symbol finishes, so a completed symbol's workbook is
            # available before the next symbol starts -- and survives a
            # later KeyboardInterrupt, which previously discarded every
            # pending export by exiting before the post-batch loop.
            # Gate-skipped results never reach the callback (see
            # Pipeline.process_all), so a refused instrument gains no
            # workbook from a rerun.
            # Sequential --all (parallel download was removed 2026-11-11):
            # the per-symbol "[i/N]" lines in the single log are the
            # progress display.
            results = pipeline.process_all(args.limit, on_complete=lambda r: export_result(repo, cfg, log, r))
        else:
            result = pipeline.process(args.symbol)
            if result.gate_skipped:
                log.error("refused: %s is %s (market %s), not an eligible ordinary equity; "
                          "no data requested", result.symbol, result.gate_category, result.gate_market)
                print(f"error: refused: {result.symbol} is {result.gate_category} "
                      f"(market {result.gate_market}), not an eligible ordinary equity; "
                      f"no data requested: {result.gate_reason}", file=sys.stderr)
                return 1
            export_result(repo, cfg, log, result)
            results = [result]
        for r in results:
            if r.status == "failed":
                failed += 1
    except KeyboardInterrupt:
        log.warning("Interrupted - progress is checkpointed; re-run the same command to resume")
        return 130
    finally:
        client.close()
        if brs_client is not None:
            brs_client.close()
    finalize_analytics(repo, log)
    done = sum(1 for r in results if r.status == "completed")
    skipped = sum(1 for r in results if r.status == "skipped")
    log.info("Finished: %d completed, %d skipped, %d failed", done, skipped, failed)
    if args.all:
        gate_skipped = [r for r in results if r.gate_skipped]
        by_cat = Counter(r.gate_category for r in gate_skipped)
        elig = Counter(r.gate_market for r in results
                       if not r.gate_skipped and r.gate_market in ("TSE", "IFB", "IFB_BASE"))
        log.info("Gate: %d instruments considered, %d skipped as ineligible: %s; "
                 "eligible ordinary equities: TSE=%d IFB=%d IFB Base=%d",
                 len(results), len(gate_skipped), dict(by_cat),
                 elig.get("TSE", 0), elig.get("IFB", 0), elig.get("IFB_BASE", 0))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
