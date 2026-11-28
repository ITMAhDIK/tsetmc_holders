"""Rebuild a corrected report from a workbook produced by an earlier run (OFFLINE, no network).

Why this exists: the corrected collectors need live access to TSETMC.  When you only have the
workbook of an earlier run, its rows are still REAL observations (source url, date label, shares,
reported percentage, name).  This tool stores them unchanged as ``source_observations`` and runs
the same deterministic build stage as the live pipeline: identity cross-reference, de-duplication,
daily changes, distinct-identity counts, reconciliation, Excel export.

What it cannot do (and does not pretend to): obtain authoritative issued shares, prices or
corporate actions - those need a live run.  Where the workbook allows an *inference* (total shares
implied by reported percentages) it is shown in the reconciliation sheet and, for capital-structure
events, in corporate_actions with verification_status 'inferred_from_reported_percent_unverified'.

  python tools/import_workbook.py "<file>.xlsx" --symbol زرگر --ins-code 16817885126368964
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from decimal import Decimal
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import load_workbook  # noqa: E402

from collectors.corporate_actions import to_corp_actions  # noqa: E402
from collectors.pipeline import build_from_observations  # noqa: E402
from config import Config  # noqa: E402
from database.repository import Repository, utcnow  # noqa: E402
from database.sqlite import connect  # noqa: E402
from exporters.excel import export_symbol  # noqa: E402
from providers.tsetmc.models import InstrumentRef  # noqa: E402
from services.xref import SCHEME_ONDATE  # noqa: E402
from utils.logging_setup import setup_logging  # noqa: E402
from utils.text import normalize_fa  # noqa: E402


def read_sheet(wb, name):
    ws = wb[name]
    rows = list(ws.iter_rows(values_only=True))
    head = [str(h) for h in rows[0]]
    return [dict(zip(head, r)) for r in rows[1:]]


def import_date(value) -> str | None:
    """BUG-016: validate a workbook observation date at the import boundary.

    Returns an ISO date string, or None if the date is missing, empty,
    or not a recognisable ISO date.  A missing date is NEVER converted
    to today, the fetch date, or any other date — it is rejected, and
    the caller reports and skips the row.  A datetime/date cell (as
    Excel may produce for an edited workbook) is converted to its ISO
    date, which is the same date, not a fabrication."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        try:
            return dt.date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            return None
    return None


def infer_events(observations: list[dict], tol: float = 0.02) -> list[dict]:
    """Capital-structure changes visible in reported percentages (NOT authoritative).

    implied total on a date = median(shares / percent * 100) over holders with >= 1% reported."""
    by_date: dict[str, list[float]] = {}
    for o in observations:
        if o["shares"] and o["percent"] and float(o["percent"]) >= 1.0:
            by_date.setdefault(o["row_date"], []).append(o["shares"] / float(o["percent"]) * 100.0)
    implied = {d: median(v) for d, v in by_date.items() if len(v) >= 2}
    segs: list[list] = []
    for d in sorted(implied):
        if segs and abs(implied[d] - segs[-1][1]) / segs[-1][1] <= tol:
            segs[-1][2].append(implied[d])
        else:
            segs.append([d, implied[d], [implied[d]], d])
    events = []
    for prev, cur in zip(segs, segs[1:]):
        old, new = median(prev[2]), median(cur[2])
        last_old = max(d for d in implied if d < cur[0])
        events.append(dict(
            date=cur[0], event_date=cur[0], effective_date=cur[0],
            action_type="issued_shares_increase" if new > old else "issued_shares_decrease",
            old_total_shares=round(old), new_total_shares=round(new), share_change_amount=round(new - old),
            ratio=Decimal(str(new / old)), source="derived from reported ownership percentages",
            source_endpoint="(workbook) reported percent / shares", source_url=None,
            verification_status="inferred_from_reported_percent_unverified",
            detail="APPROXIMATE and NOT authoritative: total implied by shares / reported percent (3-decimal percentages => about +-0.01%..0.1%)",
            notes=f"implied total last seen at the old level on {last_old}; first at the new level on {cur[0]}; "
                  "run the live pipeline to replace this with Instrument/GetInstrumentHistory values"))
    return events


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("workbook")
    ap.add_argument("--symbol", required=True)
    ap.add_argument("--ins-code", required=True)
    # BUG-003: None means "use the Config default", anchored to the project
    # root; an explicitly supplied path is used as given (relative paths
    # resolve against the working directory, as before).
    ap.add_argument("--db", default=None)
    ap.add_argument("--output-dir", default=None)
    ap.add_argument("--no-infer-events", action="store_true")
    a = ap.parse_args(argv)
    log = setup_logging(None)
    supplied: dict = {}
    if a.db is not None:
        supplied["db_path"] = Path(a.db)
    if a.output_dir is not None:
        supplied["output_dir"] = Path(a.output_dir)
    cfg = Config(**supplied)
    conn = connect(cfg.db_path)
    if conn.last_migration and conn.last_migration["backup"]:
        log.info("Database backed up before migration: %s", conn.last_migration["backup"])
    repo = Repository(conn)

    wb = load_workbook(a.workbook)
    holdings = read_sheet(wb, "holdings_history")
    shareholders = read_sheet(wb, "shareholders")
    meta = {r["key"]: r["value"] for r in read_sheet(wb, "metadata")}
    ins = a.ins_code
    repo.upsert_company(InstrumentRef(ins, a.symbol, meta.get("company_name"), meta.get("cisin")), normalize_fa(a.symbol),
                        f"imported:{Path(a.workbook).name}")
    company = repo.get_company(ins)

    # prices exactly as the earlier run recorded them (per date); zero-trade exchange days kept as such
    from providers.tsetmc.models import DailyPrice
    seen: dict[str, DailyPrice] = {}
    for h in holdings:
        d = h["date_gregorian"]
        if d in seen:
            continue
        note = h.get("note") or ""
        no_trade = "not a trading day" in note          # earlier run: price record present but zero trades
        if h.get("price") is not None:
            seen[d] = DailyPrice(dt.date.fromisoformat(d), Decimal(str(h["price"])), None, None, None, None, None,
                                 0 if no_trade else 1, None, None)
        elif no_trade or "no usable" in note:
            seen[d] = DailyPrice(dt.date.fromisoformat(d), None, None, None, None, None, None, 0, None, None)
    # BUG-013: a workbook covers only the dates its holdings rows carry
    # and carries no completeness flag, so it must not delete trading
    # days outside its range.  Upsert the supplied dates only; dates
    # absent from the workbook (and an empty ``seen``) leave stored
    # history untouched.  The price_map built below from the database
    # therefore now includes preserved dates as well as workbook dates,
    # instead of only workbook dates.
    repo.upsert_trading_days(ins, list(seen.values()), f"imported:{Path(a.workbook).name}")

    names = {s["shareholder_id"]: s["shareholder_name"] for s in shareholders}
    hist_ids = {h["shareholder_id"] for h in holdings if "History" in (h.get("source_endpoint") or "")}
    n_obs = 0
    n_invalid_dates = 0
    for h in holdings:
        if h["shares"] is None:            # derived 'removed' rows of the earlier build are not observations
            continue
        # BUG-016: validate the date BEFORE any persistence.  A row with
        # a missing or invalid date is skipped entirely (not even its
        # shareholder row is upserted from it) and counted, so it can
        # never reach add_observation as NULL and multiply there.
        row_date = import_date(h.get("date_gregorian"))
        if row_date is None:
            n_invalid_dates += 1
            log.warning("Skipping holdings row with invalid/missing date: shareholder_id=%s shares=%s",
                        h.get("shareholder_id"), h.get("shares"))
            continue
        is_hist = "History" in (h["source_endpoint"] or "")
        sid = int(h["shareholder_id"])
        scheme = "share_id" if is_hist else SCHEME_ONDATE
        repo.upsert_shareholder(scheme, sid, names.get(sid), None)
        r = repo.add_observation(dict(
            ins_code=ins, endpoint="shareholder_history" if is_hist else "shareholders_on_date",
            source_url=h["source_url"] or f"imported:{Path(a.workbook).name}", request_ref="imported_workbook",
            row_date=row_date, raw_share_id=sid, id_scheme=scheme, source_id=sid, name=None if is_hist else names.get(sid),
            shares=int(h["shares"]), percent=h.get("ownership_percent"), change_code=h.get("source_change_code"),
            change_amount=h.get("source_change_amount"), raw={"imported_row": {k: h[k] for k in ("date_gregorian", "shares", "ownership_percent", "source_endpoint")}},
            retrieved_at=h.get("retrieved_at")))
        if r == "invalid_date":
            # Defensive: import_date already rejected NULL/invalid dates,
            # so this should not happen; if it does, count it, never hide it.
            n_invalid_dates += 1
            log.warning("Skipping holdings row rejected for invalid date: shareholder_id=%s", h.get("shareholder_id"))
        n_obs += r == "inserted"
    # stable ids (current list) keep their names for the cross-reference consistency check
    for s in shareholders:
        sid = int(s["shareholder_id"])
        scheme = "share_id" if sid in hist_ids else SCHEME_ONDATE
        repo.upsert_shareholder(scheme, sid, s["shareholder_name"], None)
    log.info("Imported %d raw observations from %s; skipped %d rows with invalid/missing dates",
             n_obs, a.workbook, n_invalid_dates)

    obs = repo.get_observations(ins)
    records = [] if a.no_infer_events else infer_events(obs)
    # BUG-012C: inferred actions are only one category (source_endpoint
    # "(workbook) reported percent / shares", explicitly NOT authoritative).
    # Upsert them only, so a workbook import never deletes feed-sourced,
    # derived, or price-adjustment records it did not re-collect -- and
    # with --no-infer-events (records=[]) it deletes nothing at all.
    repo.upsert_corporate_actions(ins, records)
    actions = to_corp_actions(records)

    price_map = {r["date"]: r for r in repo.get_trading_days(ins)}
    calendar = sorted(dt.date.fromisoformat(d) for d in price_map)

    def issue(severity, code, message="", *, date=None, scheme=None, sid=None, raw=None):
        repo.add_issue(ins_code=ins, symbol=a.symbol, date=date, scheme=scheme, sid=sid, severity=severity, code=code,
                       message=message, raw=raw)

    repo.clear_run_artifacts(ins)
    repo.add_issue(ins_code=ins, symbol=a.symbol, severity="info", code="offline_reprocess",
                   message=f"rebuilt offline from {Path(a.workbook).name}; issued shares, prices before/after the workbook range and "
                           "capital-event feeds were NOT re-collected (no network)")
    stats = build_from_observations(cfg, repo, company, price_map, calendar, actions, [], False, {}, issue, records,
                                    "not_collected_offline")
    stats.update(imported_from=Path(a.workbook).name, imported_observations=n_obs,
                 imported_invalid_dates=n_invalid_dates, inferred_events=len(records),
                 earliest_price_date=min(price_map) if price_map else None, latest_price_date=max(price_map) if price_map else None,
                 price_records="reconstructed from the workbook (dates that had holder rows)", finished_at=utcnow())
    repo.set_progress(ins, a.symbol, "done", "completed", cfg.params_hash(), json.dumps(stats, default=str))
    out = export_symbol(repo, cfg, repo.get_company(ins))
    log.info("Corrected workbook: %s", out)
    print(json.dumps(stats, ensure_ascii=False, default=str, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
