"""Excel export (openpyxl): eight sheets.  Raw quantities stay numeric; dates are Jalali (+ Gregorian)."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import uuid
from collections import Counter
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from config import PRICE_FIELDS, Config
from database.repository import Repository, utcnow
from providers.tsetmc.endpoints import ENDPOINTS
from utils.dates import to_jalali_str

MAX_ROWS_PER_SHEET = 1_000_000
INT_FMT, PCT_FMT = "#,##0", "0.000"

COMPANY_COLUMNS = ["symbol", "date", "total_company_shares", "previous_total_company_shares", "total_shares_change",
                   "disclosed_shareholder_count", "total_shareholder_count", "disclosed_shares_sum",
                   "disclosed_ownership_percent_sum", "corporate_action", "corporate_action_date", "data_completeness",
                   "source", "date_gregorian", "total_shares_basis", "total_shareholder_count_note"]
SHAREHOLDER_COLUMNS = ["symbol", "shareholder_id", "raw_source_id", "id_scheme", "shareholder_name", "shareholder_type",
                       "first_observed_date", "last_observed_date", "identity_verification_status",
                       "first_observed_date_gregorian", "last_observed_date_gregorian"]
HOLDING_COLUMNS = [
    "symbol", "date", "shareholder_id", "shareholder_name", "shareholder_type", "shares", "price", "market_value",
    "ownership_percent_reported", "ownership_percent_calculated", "ownership_percent_difference", "total_company_shares",
    "previous_shares", "shares_change", "shares_change_percent", "change_type", "previous_observation_date",
    "corporate_action", "corporate_action_date", "data_availability_status", "source", "source_url",
    # ---- additional audit columns ----
    "id_scheme", "raw_source_id", "raw_id_scheme", "identity_status", "date_gregorian", "price_field", "price_date",
    "valuation_status", "is_exchange_day", "prev_close_price", "prev_close_date", "change_calculation_status",
    "entry_status", "gap_exchange_days", "total_shares_basis", "previous_total_company_shares", "corporate_action_ratio",
    "anomaly_flags", "note", "source_endpoint", "retrieved_at"]
ACTION_COLUMNS = ["symbol", "event_date", "action_type", "old_total_shares", "new_total_shares", "share_change_amount",
                  "capital_increase_ratio", "effective_date", "source", "source_url", "verification_status", "notes",
                  "event_date_gregorian", "effective_date_gregorian", "share_ratio_new_over_old", "detail", "source_endpoint"]
RECON_COLUMNS = ["symbol", "category", "severity", "date", "id_scheme", "shareholder_id", "description", "value_a", "value_b"]
GAP_COLUMNS = ["symbol", "date_from", "date_to", "field", "id_scheme", "shareholder_id", "reason", "attempted_resolution",
               "data_available", "endpoint"]
ERROR_COLUMNS = ["kind", "severity", "symbol", "shareholder_ref", "endpoint", "date", "code", "message", "retry_count", "url",
                 "created_at"]

FORMATS = {"shares": INT_FMT, "market_value": INT_FMT, "previous_shares": INT_FMT, "shares_change": INT_FMT,
           "total_company_shares": INT_FMT, "previous_total_company_shares": INT_FMT, "total_shares_change": INT_FMT,
           "disclosed_shares_sum": INT_FMT, "old_total_shares": INT_FMT, "new_total_shares": INT_FMT,
           "share_change_amount": INT_FMT, "price": "#,##0.##", "prev_close_price": "#,##0.##",
           "ownership_percent_reported": PCT_FMT, "ownership_percent_calculated": PCT_FMT, "ownership_percent_difference": PCT_FMT,
           "disclosed_ownership_percent_sum": PCT_FMT, "shares_change_percent": "0.0000", "corporate_action_ratio": "0.0000",
           "capital_increase_ratio": "0.0000", "share_ratio_new_over_old": "0.0000", "disclosed_shareholder_count": INT_FMT}

ATTEMPTS = {
    "shareholder_history": "tried GetShareHolderHistory with the stable id, then the legacy ShareHolder.aspx page when a shareHolderID exists",
    "shareholders_on_date": "requested Shareholder/{insCode}/{dEven} (retries with exponential backoff)",
    "instrument_history": "requested GetInstrumentHistory/{insCode}/{dEven} (retries with exponential backoff)",
    "instrument_share_change": "requested GetInstrumentShareChange; structure checked; dated issued shares used as independent source",
    "shareholder_last": "requested GetInstrumentShareHolderLast",
    "instrument_info": "requested GetInstrumentInfo (retries with exponential backoff)",
}


def excel_id(value):
    """Excel doubles hold 15 exact digits; longer ids are written as text so no digit is lost."""
    if value is None:
        return None
    return str(value) if isinstance(value, int) and abs(value) >= 10 ** 15 else value


def _jal(iso: str | None) -> str | None:
    return to_jalali_str(dt.date.fromisoformat(iso)) if iso else None


def _write_table(wb: Workbook, name: str, columns: list[str], rows: list[list]) -> None:
    chunks = [rows[i:i + MAX_ROWS_PER_SHEET] for i in range(0, max(len(rows), 1), MAX_ROWS_PER_SHEET)] or [[]]
    for n, chunk in enumerate(chunks, 1):
        ws = wb.create_sheet(name if n == 1 else f"{name}_{n}")
        ws.append(columns)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="305496")
            c.alignment = Alignment(horizontal="center")
        for r in chunk:
            ws.append(r)
        ws.freeze_panes = "A2"
        if chunk:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(chunk) + 1}"
        for i, col in enumerate(columns, 1):
            ws.column_dimensions[get_column_letter(i)].width = min(max(len(col) + 2, 12), 60)
            fmt = FORMATS.get(col)
            if fmt:
                for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i, max_row=len(chunk) + 1):
                    cell.number_format = fmt


def _gap_rows(repo: Repository, ins: str, sym: str, holdings: list[dict], share_counts: list[dict]) -> list[list]:
    rows: list[list] = []
    # Stage 39 (Phase C): direct gap rows are per-run (clear_run_artifacts
    # deletes them at the next run's start), while coverage rows persist.
    # That is why a skipped-covered empty date still appears in this
    # sheet after a resumed run: the coverage-derived row below covers
    # it, even though no per-run gap row exists for it.  Conversely, a
    # date requested (and found empty/failed) in THIS run would otherwise
    # appear twice -- once as a direct gap row and once as a coverage
    # row -- so coverage rows whose (endpoint, date) already has a
    # direct gap row are skipped.  This corrects the Stage 37 diagnosis,
    # which conflated the per-run data_gaps table with this sheet: the
    # table does omit skipped empties, but this sheet did not, and now
    # it also does not duplicate them.
    seen_direct: set[tuple] = set()
    for g in repo.get_gaps(ins):
        rows.append([sym, _jal(g["date_from"]), _jal(g["date_to"]), g["endpoint"] or "holdings", g["id_scheme"], g["shareholder_id"],
                     g["reason"], ATTEMPTS.get(g["endpoint"], "see errors sheet / fetch_log"), False, g["endpoint"]])
        if g["endpoint"] and g["date_from"]:
            seen_direct.add((g["endpoint"], g["date_from"]))
    for (ep_, key), c in sorted(repo.get_coverage(ins).items()):
        if c["status"] in ("failed", "unparseable", "not_found", "empty", "no_rows_for_requested_date") and ep_ in (
                "instrument_history", "shareholders_on_date", "instrument_share_change", "instrument_info"):
            d = None
            iso = None
            if key.startswith("dEven:"):
                iso = dt.datetime.strptime(key[6:], "%Y%m%d").date().isoformat()
                d = _jal(iso)
            if iso is not None and (ep_, iso) in seen_direct:
                continue
            field = {"instrument_history": "total_company_shares", "shareholders_on_date": "holder list",
                     "instrument_share_change": "corporate_actions",
                     "instrument_info": "current_issued_shares"}[ep_]
            rows.append([sym, d, d, field, None, None, f"{c['status']}: {c['detail'] or ''}".strip(), ATTEMPTS.get(ep_, ""), False, ep_])
    for s in share_counts:
        if not s["data_available"]:
            rows.append([sym, _jal(s["date"]), _jal(s["date"]), "total_company_shares", None, None, s["note"],
                         ATTEMPTS["instrument_history"], False, "instrument_history"])
    missing = ("no_price_record_for_date", "no_usable_price")
    bad_val = Counter(h["date"] for h in holdings if h["valuation_status"] in missing)
    status = {h["date"]: h["valuation_status"] for h in holdings if h["valuation_status"] in missing}
    for d in sorted(bad_val):
        rows.append([sym, _jal(d), _jal(d), "price/market_value", None, None, status[d],
                     "no price record for this exact date; no price from another date is substituted "
                     "(prev_close_price is provided separately)", False, "closing_price_daily_list"])
    for h in holdings:
        if h["change_calculation_status"] == "not_disclosed_on_date":
            rows.append([sym, _jal(h["date"]), _jal(h["date"]), "shares", h["id_scheme"], h["shareholder_id"],
                         "holder not disclosed on this date (balance unknown, not zero)",
                         "none possible: the published list does not contain the holder", False, "shareholders_on_date"])
    rows.append([sym, None, None, "total_shareholder_count", None, None,
                 "TSETMC public endpoints used do not expose the total number of shareholders",
                 "searched the instrument, shareholder and fund endpoints; fund investor counts are 0 (= not provided) in recorded samples",
                 False, None])
    return rows


def build_workbook(repo: Repository, cfg: Config, company: dict) -> Workbook:
    ins, sym = company["ins_code"], company["symbol"]
    wb = Workbook()
    wb.remove(wb.active)
    holdings = repo.get_holdings(ins)
    share_counts = repo.get_share_counts(ins)
    daily = repo.get_company_daily(ins)

    _write_table(wb, "company_history", COMPANY_COLUMNS, [
        [sym, _jal(d["date"]), d["total_company_shares"], d["previous_total_company_shares"], d["total_shares_change"],
         d["disclosed_shareholder_count"], d["total_shareholder_count"], d["disclosed_shares_sum"],
         d["disclosed_ownership_percent_sum"], d["corporate_action"], _jal(d["corporate_action_date"]),
         d["data_completeness"], d["source"], d["date"], d["total_shares_basis"], d["total_shareholder_count_note"]]
        for d in daily])

    _write_table(wb, "shareholders", SHAREHOLDER_COLUMNS, [
        [sym, excel_id(s["shareholder_id"]), s["raw_source_ids"] or f"{s['id_scheme']}:{s['shareholder_id']}", s["id_scheme"],
         s["name"], s["shareholder_type"], _jal(s["first_seen_date"]), _jal(s["last_seen_date"]),
         s["identity_status"] or "source_id", s["first_seen_date"], s["last_seen_date"]]
        for s in repo.get_company_shareholders(ins)])

    hrows = []
    for h in holdings:
        r = dict(h)
        r.update(symbol=sym, date_gregorian=h["date"], date=h["jalali_date"], shareholder_id=excel_id(h["shareholder_id"]),
                 ownership_percent_reported=h["ownership_percent"], ownership_percent_calculated=h["ownership_percent_calc"],
                 ownership_percent_difference=h["ownership_diff"], previous_observation_date=_jal(h["previous_date"]),
                 corporate_action_date=_jal(h["corporate_action_date"]), gap_exchange_days=h["gap_trading_days"],
                 data_availability_status="observed" if h["data_available"] else "not_disclosed_on_date",
                 is_exchange_day=bool(h["is_exchange_day"]) if h["is_exchange_day"] is not None else None,
                 raw_source_id=excel_id(h["raw_source_id"]))
        hrows.append([r.get(c) for c in HOLDING_COLUMNS])
    _write_table(wb, "holdings_history", HOLDING_COLUMNS, hrows)

    arows = []
    for a in repo.get_corporate_actions(ins):
        old, new = a["old_total_shares"], a["new_total_shares"]
        ratio = (new / old) if old and new else None
        cir = (new - old) / old if (old and new and new > old) else None
        arows.append([sym, _jal(a["event_date"] or a["date"]), a["action_type"], old, new, a["share_change_amount"], cir,
                      _jal(a["effective_date"] or a["date"]), a["source"], a["source_url"], a["verification_status"], a["notes"],
                      a["event_date"] or a["date"], a["effective_date"] or a["date"], ratio, a["detail"], a["source_endpoint"]])
    _write_table(wb, "corporate_actions", ACTION_COLUMNS, arows)

    _write_table(wb, "reconciliation", RECON_COLUMNS, [
        [sym, i["category"], i["severity"], _jal(i["date"]), i["id_scheme"], i["shareholder_id"], i["description"], i["value_a"], i["value_b"]]
        for i in repo.get_reconciliation(ins)])
    gap_rows = _gap_rows(repo, ins, sym, holdings, share_counts)
    _write_table(wb, "data_gaps", GAP_COLUMNS, gap_rows)

    err = []
    for f in repo.get_fetch_errors(ins):
        err.append(["fetch", "error" if f["outcome"] == "error" else "warning", f["symbol"], f["shareholder_ref"], f["endpoint"],
                    f["request_date"], f["outcome"], f["error"] or f"HTTP {f['http_status']}", f["retry_count"], f["url"], f["ts"]])
    for i in repo.get_issues(ins):
        ref = f"{i['id_scheme']}:{i['shareholder_id']}" if i["id_scheme"] else None
        err.append(["validation", i["severity"], i["symbol"], ref, None, i["date"], i["code"], i["message"], None, None, i["created_at"]])
    _write_table(wb, "errors", ERROR_COLUMNS, err)


    # Sector-index source exports. These are direct projections of persisted source
    # observations; no forward-fill, interpolation, or inferred dividend economics.
    # Column names and order follow the TSETMC index data contract exactly
    # (docs/SECTOR_INDEX_DATA_READINESS.md); ins_code is the join key in every sheet.
    price_rows = repo.get_trading_days(ins)
    PRICE_COLUMNS = ["ins_code","symbol","cisin","date_gregorian","date_jalali","p_closing","p_last",
                     "p_first","p_min","p_max","p_yesterday","trades_count","volume","value",
                     "is_trading_day","price_basis","source_endpoint","source_url","retrieved_at","data_status"]
    _write_table(wb, "prices", PRICE_COLUMNS, [
        [ins,sym,company.get("cisin"),r["date"],r.get("jalali_date") or _jal(r["date"]),
         r["p_closing"],r["p_last"],r["p_first"],r["p_min"],r["p_max"],r["p_yesterday"],
         r["trades_count"],r["volume"],r["value"],bool(r["is_trading_day"]),
         "raw_unadjusted_official_close","ClosingPrice/GetClosingPriceDailyList",
         r["source_url"],r["retrieved_at"],
         "observed" if r["is_trading_day"] else "no_trade_reference"]
        for r in price_rows])

    count_by_date = {r["date"]: r for r in share_counts}
    SHARE_COUNT_COLUMNS = ["ins_code","symbol","cisin","date_gregorian","date_jalali","total_shares",
                           "previous_total_shares","total_shares_change","effective_date",
                           "availability_status","basis","source_endpoint","source_url","retrieved_at","note"]
    issued_dates = sorted(set(count_by_date) | {p["date"] for p in price_rows})
    _write_table(wb, "issued_shares_history", SHARE_COUNT_COLUMNS, [
        [ins,sym,company.get("cisin"),day,_jal(day),
         count_by_date[day]["total_shares"] if day in count_by_date else None,
         count_by_date[day]["previous_total_shares"] if day in count_by_date else None,
         count_by_date[day]["total_shares_change"] if day in count_by_date else None,
         count_by_date[day]["effective_date"] if day in count_by_date else None,
         ("missing_not_collected" if day not in count_by_date else
          "unavailable" if not count_by_date[day]["data_available"] else
          "bracketed_equal_samples" if count_by_date[day]["basis"] == "bracketed_equal_samples" else "observed"),
         count_by_date[day]["basis"] if day in count_by_date else None,
         "Instrument/GetInstrumentHistory",
         count_by_date[day]["source_url"] if day in count_by_date else None,
         count_by_date[day]["retrieved_at"] if day in count_by_date else None,
         count_by_date[day]["note"] if day in count_by_date else "No dated issued-share request/record for this exchange date"]
        for day in issued_dates])

    dividend_rows = repo.get_dividend_notices(ins)
    # Contract columns first (contract order); audit extras appended after them.
    # fiscal_year, currency, record_version and notes are genuinely not
    # extracted by the CODAL collector, so they stay NULL (see the status doc).
    DIVIDEND_COLUMNS = ["ins_code","symbol","cisin","fiscal_year","assembly_date","ex_date",
                        "dividend_per_share","currency","payment_date","announcement_date",
                        "approval_status","source","source_url","source_notice_id","retrieved_at",
                        "record_version","notes",
                        "title","verification_status","revision_of","raw_json"]
    _write_table(wb, "dividend_history", DIVIDEND_COLUMNS, [
        [ins,sym,company.get("cisin"),None,r["assembly_date"],r["ex_date"],
         r["dps"],None,r["payment_date"],r["announcement_date"],
         r["approval_status"],"CODAL",r["source_url"],r["source_notice_id"],r["retrieved_at"],
         None,None,
         r["title"],r["verification_status"],r["revision_of"],r["raw_json"]] for r in dividend_rows])

    adjustment_rows = repo.get_price_adjustments(ins)
    ADJUSTMENT_COLUMNS = ["ins_code","symbol","date_gregorian","date_jalali","p_closing_adjusted",
                          "p_closing_not_adjusted","corporate_type_code","adjustment_ratio",
                          "source_endpoint","source_url","verification_status","retrieved_at","notes",
                          "raw_json"]
    def _adjustment_ratio(r):
        # Legacy rows carry a stored ratio; for raw observations the ratio is
        # computed from the two preserved raw closing values (never the reverse).
        if r.get("legacy_ratio") is not None:
            return r["legacy_ratio"]
        adj, not_adj = r.get("p_closing_adjusted"), r.get("p_closing_not_adjusted")
        if adj is not None and not_adj:
            try:
                return float(adj) / float(not_adj)
            except (TypeError, ValueError, ZeroDivisionError):
                return None
        return None
    _write_table(wb, "price_adjustments", ADJUSTMENT_COLUMNS, [
        [ins,sym,r["date"],_jal(r["date"]),r["p_closing_adjusted"],r["p_closing_not_adjusted"],
         r["corporate_type_code"],_adjustment_ratio(r),
         r.get("source_endpoint") or "ClosingPrice/GetPriceAdjustList",
         r["source_url"],r.get("verification_status"),r["retrieved_at"],
         r.get("legacy_detail"),r["raw_json"]] for r in adjustment_rows])

    classification = repo.get_instrument_classification(ins)
    # Market and board label come from the stored equity-universe row when one
    # exists; the export must not fail on a database without that table.
    try:
        universe_row = repo.get_universe_row(ins)
    except Exception:
        universe_row = None
    universe_row = universe_row or {}
    # Contract columns first (contract order); source URL and raw payload appended
    # for audit. listing_date / delisting_date / instrument_status are not
    # collected by any source, so they stay NULL (see the status doc).
    CLASSIFICATION_COLUMNS = ["ins_code","symbol","instrument_name","cisin","market","instrument_kind",
                              "sector_code","sector_name","subsector_code","subsector_name",
                              "flow_title","listing_date","delisting_date","instrument_status",
                              "classification_source","classification_retrieved_at",
                              "source_url","raw_json"]
    if classification:
        classification_rows = [[
            ins,sym,company.get("name"),company.get("cisin"),
            universe_row.get("market"),company.get("instrument_kind"),
            classification["c_sec_val"],classification["l_sec_val"],
            classification["c_so_sec_val"],classification["l_so_sec_val"],
            universe_row.get("flow_title"),None,None,None,
            classification["source_endpoint"],classification["retrieved_at"],
            classification["source_url"],classification["raw_json"]]]
    else:
        classification_rows = [[
            ins,sym,company.get("name"),company.get("cisin"),
            universe_row.get("market"),company.get("instrument_kind"),
            None,None,None,None,
            universe_row.get("flow_title"),None,None,None,
            None,None,None,None]]
    _write_table(wb, "instrument_master", CLASSIFICATION_COLUMNS, classification_rows)


    # Per-instrument analytical outputs are projections of local derived tables.
    # Total return stays NULL until explicit verified ex-date event normalization exists.
    returns = repo.get_instrument_returns(ins)
    RETURN_COLUMNS = ["ins_code","symbol","date","methodology_version","price_close","previous_price_close",
                      "price_return","price_return_index","adjusted_close","cash_dividend_per_share",
                      "dividend_event_count","corporate_action_factor","total_return","total_return_index",
                      "total_return_source","quality_status","quality_notes","calculated_at"]
    _write_table(wb, "instrument_returns", RETURN_COLUMNS, [
        [ins,sym,r["date"],r["methodology_version"],r["price_close"],r["previous_price_close"],
         r["price_return"],r["price_return_index"],r.get("adjusted_close"),r["cash_dividend_per_share"],
         r["dividend_event_count"],r["corporate_action_factor"],r["total_return"],r["total_return_index"],
         r.get("total_return_source"),r["quality_status"],r["quality_notes"],r["calculated_at"]] for r in returns])
    class_history = repo.get_classification_history(ins)
    CLASS_HISTORY_COLUMNS = ["ins_code","observed_at","observed_date","effective_from","effective_to",
                             "sector_code","sector_name","subsector_code","subsector_name",
                             "membership_basis","quality_status","provider","source_endpoint","source_url","raw_json"]
    _write_table(wb, "classification_history", CLASS_HISTORY_COLUMNS, [
        [ins,r["observed_at"],r.get("observed_date"),r["effective_from"],r["effective_to"],
         r["sector_code"],r["sector_name"],r["subsector_code"],r["subsector_name"],
         r["membership_basis"],r["quality_status"],r.get("provider"),r["source_endpoint"],
         r["source_url"],r["raw_json"]] for r in class_history])
    relative = repo.get_instrument_relative_strength(ins)
    RS_COLUMNS = ["ins_code","symbol","date","benchmark_id","benchmark_type","horizon_sessions",
                  "instrument_cumulative_return","benchmark_cumulative_return","relative_strength",
                  "relative_strength_rank","observations_count","quality_status","quality_notes",
                  "return_basis","methodology_version","calculated_at"]
    _write_table(wb, "relative_strength", RS_COLUMNS, [
        [ins,sym,r["date"],r["benchmark_id"],r["benchmark_type"],r["horizon_sessions"],
         r["instrument_cumulative_return"],r["benchmark_cumulative_return"],r["relative_strength"],
         r["relative_strength_rank"],r["observations_count"],r["quality_status"],r["quality_notes"],
         r.get("return_basis"),r["methodology_version"],r["calculated_at"]] for r in relative])

    adjusted_prices = repo.get_adjusted_prices(ins)
    ADJUSTED_COLUMNS = ["ins_code","symbol","date","open","high","low","close","volume","provider",
                        "source_endpoint","source_url","retrieved_at","raw_json"]
    _write_table(wb, "adjusted_prices", ADJUSTED_COLUMNS, [
        [ins,sym,r["date"],r["open"],r["high"],r["low"],r["close"],r["volume"],r["provider"],
         r["source_endpoint"],r["source_url"],r["retrieved_at"],r["raw_json"]] for r in adjusted_prices])

    investor_flows = repo.get_investor_flows(ins)
    FLOW_COLUMNS = ["ins_code","symbol","date","buy_count_individual","buy_count_legal",
                    "sell_count_individual","sell_count_legal","buy_volume_individual","buy_volume_legal",
                    "sell_volume_individual","sell_volume_legal","buy_value_individual","buy_value_legal",
                    "sell_value_individual","sell_value_legal","net_individual_flow_value","net_legal_flow_value",
                    "net_individual_flow_volume","net_legal_flow_volume","provider","source_endpoint","source_url",
                    "retrieved_at","raw_json"]
    _write_table(wb, "investor_flow_history", FLOW_COLUMNS, [
        [ins,sym,r["date"],r["buy_count_individual"],r["buy_count_legal"],r["sell_count_individual"],
         r["sell_count_legal"],r["buy_volume_individual"],r["buy_volume_legal"],r["sell_volume_individual"],
         r["sell_volume_legal"],r["buy_value_individual"],r["buy_value_legal"],r["sell_value_individual"],
         r["sell_value_legal"],r["net_individual_flow_value"],r["net_legal_flow_value"],
         r["net_individual_flow_volume"],r["net_legal_flow_volume"],r["provider"],r["source_endpoint"],
         r["source_url"],r["retrieved_at"],r["raw_json"]] for r in investor_flows])

    universe = repo.get_universe_row(ins) or {}
    market = universe.get("market")
    benchmark_history = repo.get_market_index_history_for_market(market) if market else []
    BENCHMARK_COLUMNS = ["index_code","date","index_close","index_low","index_high","provider",
                         "source_endpoint","source_url","retrieved_at","quality_status","raw_json"]
    _write_table(wb, "benchmark_history", BENCHMARK_COLUMNS, [
        [r["index_code"],r["date"],r["index_close"],r["index_low"],r["index_high"],r["provider"],
         r["source_endpoint"],r["source_url"],r["retrieved_at"],r["quality_status"],r["raw_json"]]
        for r in benchmark_history])

    prog = repo.get_progress(ins) or {}
    stats = json.loads(prog.get("detail") or "{}") if prog.get("status") == "completed" else {}
    obs_dates = [h["date"] for h in holdings if h["data_available"]]
    ok_counts = [s["date"] for s in share_counts if s["data_available"]]
    prices = [p["date"] for p in repo.get_trading_days(ins)]
    by_type = Counter(h["change_type"] for h in holdings)
    xref = Counter(x["status"] for x in repo.get_xref(ins))
    meta = [
        ("report_mode", (f"OFFLINE REPROCESS of {stats['imported_from']}: raw observations of an earlier live run were re-built with the corrected identity/"
                         "change/valuation logic; issued shares, price depth, share-change feed and fund data were NOT re-collected"
                         if stats.get("imported_from") else "LIVE collection by main.py")),
        ("project", "TSETMC shareholder holdings history - sector index data readiness (schema v3)"),
        ("generated_at_utc", utcnow()), ("symbol", sym), ("ins_code", ins), ("cisin", company.get("cisin")),
        ("company_name", company.get("name")), ("instrument_kind", company.get("instrument_kind")),
        ("current_issued_shares", company.get("total_shares_current")),
        ("current_issued_shares_source", company.get("total_shares_source")),
        ("price_used_for_market_value", f"{cfg.price_field}: {PRICE_FIELDS[cfg.price_field]}"),
        ("price_unit", "IRR (Iranian Rial) — TSETMC quotation currency; every price column is in Rial"),
        ("share_quantity_unit", "shares — total_shares counts issued shares"),
        ("dividend_currency", "not extracted by the CODAL collector; NULL in dividend_history until a verified source supplies the unit"),
        ("price_date_rule", "price of the SAME date only; if that date has no official closing price valuation_status says why and market_value is NULL. prev_close_price is a separate, explicitly labelled column"),
        ("coverage.holdings_first_date", min(obs_dates) if obs_dates else None),
        ("coverage.holdings_last_date", max(obs_dates) if obs_dates else None),
        ("coverage.price_first_date", min(prices) if prices else None), ("coverage.price_last_date", max(prices) if prices else None),
        ("coverage.price_rows", len(price_rows)),
        ("coverage.issued_shares_rows", len(share_counts)),
        ("coverage.issued_shares_observed", sum(1 for r in share_counts if r["data_available"] and r["basis"] != "bracketed_equal_samples")),
        ("coverage.issued_shares_sampled", sum(1 for r in share_counts if r["data_available"] and r["basis"] == "bracketed_equal_samples")),
        ("coverage.issued_shares_unavailable", sum(1 for r in share_counts if not r["data_available"])),
        ("coverage.issued_shares_missing_exchange_dates", sum(1 for p in price_rows if p["date"] not in count_by_date)),
        ("coverage.dividend_notice_candidates", len(dividend_rows)),
        ("coverage.dividend_dps_extracted_rows", sum(1 for r in dividend_rows if r["dps"] is not None)),
        ("coverage.dividend_assembly_date_rows", sum(1 for r in dividend_rows if r["assembly_date"] is not None)),
        ("coverage.dividend_payment_date_rows", sum(1 for r in dividend_rows if r["payment_date"] is not None)),
        ("coverage.dividend_ex_date_rows", sum(1 for r in dividend_rows if r["ex_date"] is not None)),
        ("coverage.dividend_source_document_rows", sum(1 for r in dividend_rows if r["verification_status"] == "source_document_fields_extracted")),
        ("coverage.price_adjustment_rows", len(adjustment_rows)),
        ("coverage.industry_classification_available", bool(classification and (classification["c_sec_val"] or classification["c_so_sec_val"]))),
        ("coverage.issued_shares_first_date", min(ok_counts) if ok_counts else None),
        ("coverage.issued_shares_last_date", max(ok_counts) if ok_counts else None),
        ("coverage.price_depth_check", company.get("price_depth_note") or "not performed in this report"),
        ("coverage.distinct_identities", len(repo.get_company_shareholders(ins))),
        ("coverage.holdings_rows", len(holdings)), ("coverage.rows_not_disclosed", sum(1 for h in holdings if not h["data_available"])),
        ("coverage.rows_by_change_type", json.dumps(dict(by_type))), ("coverage.identity_links", json.dumps(dict(xref))),
        ("coverage.dates_without_issued_shares", sum(1 for s in share_counts if not s["data_available"]) if share_counts
         else "not collected in this report (no dated issued-share lookups were stored)"),
        ("coverage.issued_shares_dates_available", len(ok_counts)),
        ("coverage.data_gap_rows", len(gap_rows)), ("coverage.validation_issues", len(repo.get_issues(ins))),
        ("scope", "ONLY holders that TSETMC publishes (major holders). This is NOT the complete shareholder register. disclosed_shareholder_count counts distinct identities in that published data; total_shareholder_count is NULL unless an authoritative source supplied it"),
        ("threshold", "the disclosure threshold is not published by the endpoints used and was not confirmed; absence from a list is never zero"),
        ("identity", "shareholder_id = canonical raw source id; id_scheme tells which TSETMC field/endpoint it came from; raw_source_id lists every raw id mapped to it. 'inferred_exact_match' = same date + same shares + same name (unique, no contradiction); 'verified_same_source_row' = the source put both ids in one row; 'unlinked_record_id' = no evidence of a link, kept separate"),
        ("shareholder_type", "'individual' when TSETMC masks the name as 'شخص حقیقی', otherwise 'legal' (derived from that label; no type flag exists in these endpoints)"),
        ("change_rules", "changes compare consecutive observations of the SAME canonical identity; gaps are reported (change_calculation_status); not-disclosed dates are NULL/unknown, never zero or a sale; first observation is not a confirmed entry (entry_status)"),
        ("corporate_actions", "'source_feed' = Instrument/GetInstrumentShareChange; 'derived_*' = a change of the dated issued shares/units (Instrument/GetInstrumentHistory). The source does not say whether a change is a capital increase, bonus issue, split or fund unit issuance. Observed holdings are never adjusted."),
        ("date_label", "holder rows carry TSETMC's own dEven label. A row labelled with a date that is not yet traded (e.g. the next session) shows that the label denotes the position effective at the start of that date; this is an observation, not a documented guarantee"),
        ("limitations", "the sandbox that produced the code could not reach TSETMC; every request is made by YOUR run of main.py. Total shareholder counts, announcement dates of capital events and holders below the disclosure threshold are not available from the endpoints used"),
        ("snapshot_mode", cfg.snapshot_mode), ("total_shares_mode", cfg.total_shares_mode), ("history_days_param", cfg.history_days),
        ("history_sources", ",".join(cfg.holder_history_sources)),
    ]
    meta += [(f"run.{k}", v) for k, v in stats.items()]
    meta += [(f"endpoint.{e.name}", f"[{e.verification}] {e.base}: {e.template} - {e.notes}") for e in ENDPOINTS.values()]
    _write_table(wb, "metadata", ["key", "value"], [[k, v if not isinstance(v, (dict, list)) else json.dumps(v)] for k, v in meta])
    wb["metadata"].column_dimensions["A"].width = 38
    wb["metadata"].column_dimensions["B"].width = 150
    return wb


def safe_filename(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_") or "symbol"


def export_symbol(repo: Repository, cfg: Config, company: dict, out_dir: Path | None = None) -> Path:
    """Write one symbol's workbook atomically.

    The workbook is built with the existing implementation, then saved
    to a unique temporary file in the SAME directory as the destination
    (so the final step is on the same filesystem), and only then moved
    onto the final path with ``os.replace``.  The temporary name starts
    with a dot and contains ``.tmp-`` plus a UUID, so it can never match
    the final naming convention ``{safe_filename(symbol)}_{insCode}.xlsx``.
    If building, saving, or replacing fails, the exception propagates
    (the caller reports it; success is never claimed for a failed
    export), the temporary file is removed, and any previously existing
    final workbook is left untouched -- no partial file ever appears at
    the final path.  The output directory is created only when an export
    actually reaches the write step (after a successful build).
    Cleanup runs in a ``finally`` block, not an ``except`` block, so it
    also runs for a ``KeyboardInterrupt`` during the save or the
    replacement: interruption is never suppressed or converted into
    success, but it also does not leave a temporary workbook behind.
    Once ``os.replace`` has succeeded, the temporary path no longer
    exists as a separate file, so cleanup must not -- and, via the
    ``installed`` flag, does not -- touch the final file.
    """
    wb = build_workbook(repo, cfg, company)
    out_dir = Path(out_dir or cfg.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{safe_filename(company['symbol'])}_{company['ins_code']}.xlsx"
    tmp = out_dir / f".{path.stem}.tmp-{os.getpid()}-{uuid.uuid4().hex}.xlsx"
    installed = False
    try:
        wb.save(tmp)
        os.replace(tmp, path)
        installed = True
    finally:
        if not installed:
            # Best-effort cleanup; a cleanup failure must not mask the
            # original exception (or interrupt), so it is swallowed.
            # On Windows, unlinking a just-saved (closed) temp file
            # succeeds; missing_ok covers the build-failure case where
            # no temp file was ever created.
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return path
