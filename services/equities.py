"""TSE / IFB equities workflow: discovery, universe-gated download with
immediate per-stock export, and export-only retry.

This module orchestrates; it does not change collection semantics.
``Pipeline.process`` still does the downloading (prices, snapshots,
holder history, dated issued shares, build) with all of its existing
rules (HTTP 500 handling, cooldowns, checkpoints, per-instrument
failure isolation).  What this module adds:

* discovery: market watch + one GetInstrumentInfo per candidate (plus
  a conditional identity fetch when info carries no board label),
  classified by :mod:`services.universe` and stored in
  ``equity_universe``;
* download: iterate the stored eligible universe only (never the raw
  market watch), and export each stock's workbook into
  ``output/TSE/`` or ``output/IFB/`` immediately after that stock
  completes -- never waiting for the batch;
* export state: ``equity_exports`` records per-stock export status and
  path, so a restart can find completed-but-unexported stocks and
  ``--export-pending`` can retry them with no network at all
  (export reads only the local database).

An export failure never fails the symbol's collection and never stops
the batch: it is recorded as ``failed`` and retried later.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from config import Config
from database.repository import Repository, utcnow
from exporters.excel import export_symbol, safe_filename
from providers.tsetmc import endpoints as ep
from providers.tsetmc import parser
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef, ParseError, TsetmcError
from services.universe import Evidence, UniverseResult, classify, select_universe
from utils.logging_setup import get_logger
from utils.numbers import loads_decimal
from utils.text import normalize_fa

EXPECTED_SHEETS = ("company_history", "shareholders", "holdings_history", "corporate_actions",
                   "reconciliation", "data_gaps", "errors", "metadata")


def _ci(d: dict, name: str):
    low = name.lower()
    for k, v in d.items():
        if k.lower() == low:
            return v
    return None


def export_path(cfg: Config, market: str, company: dict) -> Path:
    """Market-subdirectory workbook path.  The insCode in the filename
    keeps workbooks distinct even when two instruments share a symbol."""
    return Path(cfg.output_dir) / market / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"


def validate_workbook(path: Path) -> bool:
    """A workbook counts as exported only if it exists, is non-empty,
    opens, and carries all eight sheets.  Never raises."""
    try:
        from openpyxl import load_workbook
        if not path.is_file() or path.stat().st_size == 0:
            return False
        wb = load_workbook(path, read_only=True)
        try:
            return all(s in wb.sheetnames for s in EXPECTED_SHEETS)
        finally:
            wb.close()
    except Exception:
        return False


def export_one(repo: Repository, cfg: Config, company: dict, market: str) -> tuple[Path | None, bool, str | None]:
    """Export one completed stock and persist the outcome.  Returns
    (path, ok, error); never raises for an export failure."""
    ins = company["ins_code"]
    path = export_path(cfg, market, company)
    try:
        written = export_symbol(repo, cfg, company, out_dir=path.parent)
        if written != path:
            raise RuntimeError(f"exporter wrote {written}, expected {path}")
        if not validate_workbook(path):
            raise RuntimeError("workbook failed validation (missing sheets or unreadable)")
    except Exception as e:  # export failure is recorded, not fatal
        repo.set_export_status(ins, company["symbol"], market, "failed", str(path), f"{type(e).__name__}: {e}")
        return path, False, f"{type(e).__name__}: {e}"
    repo.set_export_status(ins, company["symbol"], market, "exported", str(path), None)
    return path, True, None


def _fetch_info(client: TsetmcClient, cfg: Config, ins: str, symbol: str | None):
    """One GetInstrumentInfo; returns (info_or_None, status, raw_dict_or_None)."""
    url = ep.instrument_info(cfg, ins)
    try:
        res = client.get(url, endpoint="instrument_info", cache="ttl", symbol=symbol, ins_code=ins)
        if not res.found:
            return None, "not_found", None
        body = loads_decimal(res.body)
        info = parser.parse_instrument_info(body)
        raw = body.get("instrumentInfo") if isinstance(body, dict) else None
        return info, "ok", raw if isinstance(raw, dict) else None
    except ParseError:
        return None, "unparseable", None
    except TsetmcError:
        return None, "failed", None


def _fetch_identity_label(client: TsetmcClient, cfg: Config, ins: str, symbol: str | None):
    """Board label from GetInstrumentIdentity, or None.  Failures are
    ignored: identity is helpful evidence, never fatal to discovery."""
    try:
        res = client.get(ep.instrument_identity(cfg, ins), endpoint="instrument_identity",
                         cache="ttl", symbol=symbol, ins_code=ins)
        if not res.found:
            return None, None
        body = loads_decimal(res.body)
        d = body.get("instrumentIdentity") if isinstance(body, dict) else None
        if not isinstance(d, dict):
            return None, None
        return _ci(d, "flowTitle"), _ci(d, "cgrValCot")
    except (ParseError, TsetmcError):
        return None, None


def discover_equities(client: TsetmcClient, repo: Repository, cfg: Config,
                      flow_title_markets: dict) -> dict:
    """Fetch the market watch, classify every candidate from its
    instrument-info evidence, store the universe, and report counts.

    No collection happens here: discovery only reads the candidate
    list and one info payload per candidate (plus a conditional
    identity fetch when info carries no board label).  Requests go
    through the normal client, so throttling, retries and the TTL
    cache all apply; a re-run inside the cache TTL costs no network.
    """
    log = get_logger()
    res = client.get(ep.market_watch(cfg), endpoint="market_watch", cache="ttl")
    if not res.found:
        raise TsetmcError("market watch returned 404")
    raw_refs = parser.parse_market_watch(loads_decimal(res.body))
    seen: set[str] = set()
    candidates: list[InstrumentRef] = []
    duplicates = 0
    for r in raw_refs:
        if r.ins_code in seen:
            duplicates += 1
            continue
        seen.add(r.ins_code)
        candidates.append(r)
    log.info("Discovery: %d market-watch rows, %d unique candidates (%d duplicates removed)",
             len(raw_refs), len(candidates), duplicates)

    evidences: list[Evidence] = []
    info_status: Counter = Counter()
    label_source: Counter = Counter()
    for i, ref in enumerate(candidates, 1):
        if i % 500 == 0:
            log.info("Discovery: %d/%d candidates classified", i, len(candidates))
        info, status, _raw = _fetch_info(client, cfg, ref.ins_code, ref.symbol)
        info_status[status] += 1
        flow_title = info.flow_title if info else None
        cgr = info.cgr_val_cot if info else None
        source = "instrument_info" if flow_title else None
        if info is not None and flow_title is None:
            flow_title, cgr2 = _fetch_identity_label(client, cfg, ref.ins_code, ref.symbol)
            if flow_title:
                source = "instrument_identity"
                cgr = cgr if cgr is not None else cgr2
        label_source[source or "none"] += 1
        symbol = (info.symbol if info and info.symbol else None) or ref.symbol
        name = (info.name if info and info.name else None) or ref.name
        cisin = (info.cisin if info and info.cisin else None) or ref.cisin
        evidences.append(Evidence(
            ins_code=ref.ins_code, symbol=symbol, name=name, cisin=cisin,
            flow_title=flow_title, flow_title_source=source, cgr_val_cot=cgr,
            cgr_val_cot_title=info.cgr_val_cot_title if info else None,
            mw_flow=ref.flow,
            etf_issued_units=info.etf_issued_units if info else None,
            nav=info.nav if info else None, info_status=status))

    result: UniverseResult = select_universe(evidences, flow_title_markets)
    by_ins = {e.ins_code: e for e in evidences}
    for c in result.eligible + result.excluded + result.review:
        repo.upsert_universe(by_ins[c.ins_code], c)
    for ev in evidences:
        if ev.symbol and repo.get_company(ev.ins_code) is None:
            # New candidate only: never overwrite an existing company
            # row's stored identity with market-watch data.
            url = ep.instrument_info(cfg, ev.ins_code)
            repo.upsert_company(InstrumentRef(ev.ins_code, ev.symbol, ev.name, ev.cisin),
                                normalize_fa(ev.symbol), url)
    report = {
        **result.counts,
        "market_watch_rows": len(raw_refs),
        "duplicates_removed": duplicates,
        "candidates": len(candidates),
        "info_status": dict(info_status),
        "flow_title_sources": dict(label_source),
        "flow_title_values": result.flow_title_values,
        "discovered_at": utcnow(),
    }
    log.info("Discovery complete: %d eligible (TSE %d, IFB %d, IFB Base %d), %d excluded, %d review",
             report["eligible_total"], report["eligible_tse"],
             report["eligible_ifb"], report["eligible_ifb_base"],
             sum(report["excluded_by_category"].values()), report["review"])
    return report


def counts_summary(repo: Repository) -> dict:
    """Progress snapshot over the stored eligible universe."""
    eligible = repo.get_universe("eligible")
    completed = exported = export_failed = 0
    for row in eligible:
        prog = repo.get_progress(row["ins_code"])
        if prog and prog["status"] == "completed":
            completed += 1
            ex = repo.get_export_status(row["ins_code"])
            if ex and ex["status"] == "exported" and ex["output_path"] and Path(ex["output_path"]).is_file():
                exported += 1
            elif ex and ex["status"] == "failed":
                export_failed += 1
    return {
        "eligible": len(eligible),
        "download_completed": completed,
        "exported": exported,
        "export_failed": export_failed,
        "remaining_download": len(eligible) - completed,
        "remaining_export": completed - exported,
    }


def run_equities(repo: Repository, cfg: Config, process_fn, log=None, limit: int | None = None) -> dict:
    """Download the eligible universe with immediate per-stock export.

    ``process_fn(ins_code)`` is ``Pipeline.process`` in production and
    a stub in tests; it must return an object with ``status``,
    ``symbol`` and ``ins_code`` attributes (``SymbolResult``).
    A symbol already completed (same params) is not reprocessed: its
    workbook is exported only when missing, which is also how a
    restart recovers completed-but-unexported stocks.  Under
    --update (cfg.incremental_update) a completed symbol IS
    reprocessed, with every per-stage coverage rule intact, so only
    uncovered, failed, and recent dates are requested.
    """
    log = log or get_logger()
    eligible = repo.get_universe("eligible")
    # Defense in depth for the gate: the download loop trusts stored
    # rows, so re-apply the eligibility rule here.  A row whose kind or
    # market disagrees with its decision (stale, hand-edited, or written
    # by an older classifier) is dropped, never downloaded -- and
    # Pipeline.process re-verifies each survivor through the gate
    # before any request anyway.
    from services.eligibility import ELIGIBLE_MARKETS, is_eligible_decision
    kept = []
    for row in eligible:
        if is_eligible_decision(row["market"], row["kind"], row["decision"]):
            kept.append(row)
        else:
            log.error("Equities: dropping stored row that fails the eligibility gate: "
                      "%s %s market=%s kind=%s decision=%s",
                      row["symbol"], row["ins_code"], row["market"], row["kind"], row["decision"])
    eligible = kept
    if limit:
        eligible = eligible[:limit]
    summary = {"eligible": len(eligible), "downloaded": 0, "skipped": 0, "failed": [],
               "exported": 0, "export_failed": [], "remaining_download": 0, "remaining_export": 0}
    for row in eligible:
        ins, market = row["ins_code"], row["market"]
        company = repo.get_company(ins)
        if company is None:
            summary["failed"].append(row["symbol"] or ins)
            log.error("Equities: %s has no company row; skipping", row["symbol"] or ins)
            continue
        prog = repo.get_progress(ins)
        completed = (prog and prog["status"] == "completed"
                     and prog["params_hash"] == cfg.params_hash() and not cfg.force_refresh
                     and not getattr(cfg, "incremental_update", False))
        result = None
        if not completed:
            result = process_fn(ins)
            if result.status == "completed":
                summary["downloaded"] += 1
            elif result.status == "skipped":
                summary["skipped"] += 1
                completed = True
            else:
                summary["failed"].append(getattr(result, "symbol", None) or row["symbol"] or ins)
                log.error("Equities: download failed for %s: %s",
                          getattr(result, "symbol", None) or row["symbol"], getattr(result, "error", None))
                continue
        else:
            summary["skipped"] += 1
        ex = repo.get_export_status(ins)
        need_export = not (ex and ex["status"] == "exported" and ex["output_path"]
                           and Path(ex["output_path"]).is_file())
        if need_export:
            _path, ok, err = export_one(repo, cfg, company, market)
            if ok:
                summary["exported"] += 1
                log.info("Equities: exported %s -> %s", company["symbol"], _path)
            else:
                summary["export_failed"].append(company["symbol"])
                log.error("Equities: export failed for %s: %s (download stands; retry with --export-pending)",
                          company["symbol"], err)
    rest = counts_summary(repo)
    summary["remaining_download"] = rest["remaining_download"]
    summary["remaining_export"] = rest["remaining_export"]
    return summary


def export_pending(repo: Repository, cfg: Config, log=None) -> dict:
    """Export every completed-but-unexported eligible stock.  Takes no
    client and performs no network I/O by construction: ``export_symbol``
    reads only the local database."""
    log = log or get_logger()
    summary = {"candidates": 0, "exported": 0, "failed": []}
    for row in repo.get_export_candidates():
        need_export = not (row["export_status"] == "exported" and row["output_path"]
                           and Path(row["output_path"]).is_file())
        if not need_export:
            continue
        summary["candidates"] += 1
        company = repo.get_company(row["ins_code"])
        if company is None:
            summary["failed"].append(row["symbol"] or row["ins_code"])
            log.error("Equities: export-pending: %s has no company row", row["symbol"] or row["ins_code"])
            continue
        _path, ok, err = export_one(repo, cfg, company, row["market"])
        if ok:
            summary["exported"] += 1
            log.info("Equities: export-pending exported %s -> %s", company["symbol"], _path)
        else:
            summary["failed"].append(company["symbol"])
            log.error("Equities: export-pending failed for %s: %s", company["symbol"], err)
    return summary
