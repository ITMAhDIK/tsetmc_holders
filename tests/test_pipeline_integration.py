"""End-to-end runs against the in-process fake TSETMC (synthetic data, structure taken from a real extraction)."""
import datetime as dt
import json
import re

import httpx
import pytest
from openpyxl import load_workbook

from collectors.pipeline import Pipeline
from collectors.shareholders import select_snapshot_dates
from database.repository import Repository
from database.sqlite import connect
from exporters.excel import HOLDING_COLUMNS, excel_id, export_symbol
from providers.tsetmc.client import TsetmcClient
from services.history import CorpAction
from tests.conftest import (A_SHARES, B_SHARES, D, INS, NO_TRADE, FakeTsetmc, make_cfg)


def run(env, symbol="تست"):
    cfg, repo, client, fake = env
    return Pipeline(cfg, repo, client).process(symbol)


def rows_for(repo, scheme, sid):
    return [r for r in repo.get_holdings(INS) if r["id_scheme"] == scheme and r["shareholder_id"] == sid]


def is_ondate(u):
    return bool(re.search(r"/api/Shareholder/\d+/\d{8}$", u))


def iso(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


# ----------------------------------------------------------------------------- 1 total shares
def test_total_company_shares_come_from_dated_issued_shares_not_identity(env):
    cfg, repo, client, fake = env
    res = run(env)
    assert res.status == "completed", res.error
    company = repo.get_company(INS)
    # GetInstrumentIdentity.zTitad is 0.0 in the fake exactly like in recorded samples; GetInstrumentInfo supplies the units
    assert company["total_shares_current"] == 2_500_000 and "etfIssuedUnit" in company["total_shares_source"]
    counts = {r["date"]: r for r in repo.get_share_counts(INS)}
    assert len(counts) == len(D) and all(r["data_available"] for r in counts.values())
    assert counts["2019-11-11"]["total_shares"] == 1_000_000 and counts["2019-11-13"]["total_shares"] == 2_500_000
    assert counts["2019-11-13"]["previous_total_shares"] == 1_000_000 and counts["2019-11-13"]["total_shares_change"] == 1_500_000
    assert counts["2019-11-13"]["basis"] == "dated_instrument_history" and counts["2019-11-13"]["source_url"].endswith("/20191113")
    a = {r["date"]: r for r in rows_for(repo, "share_id", 555001)}
    assert a["2019-11-11"]["total_company_shares"] == 1_000_000      # the denominator is NOT today's count
    assert a["2019-11-13"]["total_company_shares"] == 2_500_000


def test_issued_shares_unavailable_is_reported_not_guessed(env):
    cfg, repo, client, fake = env
    fake.units_endpoint_ok = False
    res = run(env)
    assert res.status == "completed"
    assert all(r["total_shares"] is None and not r["data_available"] for r in repo.get_share_counts(INS))
    assert all(r["total_company_shares"] is None and r["ownership_percent_calc"] is None for r in repo.get_holdings(INS))
    assert any("issued shares not retrievable" in (r["note"] or "") for r in repo.get_share_counts(INS))
    assert any(c["status"] == "not_found" for (e, _), c in repo.get_coverage(INS, "instrument_history").items())


# ----------------------------------------------------------------------------- 2 corporate actions
def test_empty_feed_but_changed_units_creates_a_derived_event_and_a_warning(env):
    cfg, repo, client, fake = env
    run(env)
    ev = [a for a in repo.get_corporate_actions(INS) if a["action_type"] != "price_adjustment"]
    assert len(ev) == 1
    e = ev[0]
    assert (e["action_type"], e["old_total_shares"], e["new_total_shares"], e["share_change_amount"]) == ("issued_shares_increase", 1_000_000, 2_500_000, 1_500_000)
    assert e["effective_date"] == "2019-11-13" and e["verification_status"] == "derived_from_dated_issued_shares"
    assert "single date" not in (e["notes"] or "") and "2019-11-11" in e["notes"]
    codes = {i["code"] for i in repo.get_issues(INS)}
    assert "feed_misses_event" in codes
    cov = repo.get_coverage(INS, "instrument_share_change")
    assert cov[("instrument_share_change", "all")]["status"] == "ok_empty_list"      # valid but empty: documented, not assumed


def test_feed_event_is_parsed_persisted_and_confirmed_by_dated_counts(tmp_path):
    fake = FakeTsetmc(feed_has_event=True)
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(fake.handler), sleep=lambda s: None)
    assert Pipeline(cfg, repo, client).process("تست").status == "completed"
    ev = [a for a in repo.get_corporate_actions(INS) if a["action_type"] != "price_adjustment"]
    assert len(ev) == 1 and ev[0]["action_type"] == "capital_increase"
    assert ev[0]["verification_status"] == "source_feed+confirmed_by_dated_counts"
    assert ev[0]["source_endpoint"] == "Instrument/GetInstrumentShareChange"
    assert "feed_misses_event" not in {i["code"] for i in repo.get_issues(INS)}
    client.close()


def test_capital_event_flags_holdings_and_keeps_observed_counts(env):
    cfg, repo, client, fake = env
    run(env)
    r = {x["date"]: x for x in rows_for(repo, "share_id", 555001)}["2019-11-13"]
    assert r["shares"] == 375000 and r["previous_shares"] == 150000 and r["shares_change"] == 225000
    assert r["change_type"] == "increase" and r["corporate_action"] == "issued_shares_increase"
    assert r["corporate_action_date"] == "2019-11-13" and "do not read as a trade" in r["note"]
    b = {x["date"]: x for x in rows_for(repo, "share_id", 555002)}["2019-11-13"]
    assert b["shares"] == 200000 and b["shares_change"] == 0       # observed values are never adjusted


# ----------------------------------------------------------------------------- 3 history coverage
def test_default_collection_is_daily_not_sparse(env):
    cfg, repo, client, fake = env
    assert cfg.snapshot_mode == "full"
    res = run(env)
    ondate = [u for u in fake.calls if is_ondate(u)]
    assert len(ondate) == 5                                      # one request per TWO dates (a response labels two dates)
    cov = repo.get_coverage(INS, "shareholders_on_date")
    assert {k for (_, k), c in cov.items() if c["status"] == "ok"} == {f"dEven:{d}" for d in D}
    assert res.stats["snapshot_skipped_covered"] == 4 and res.stats["snapshot_dates_in_scope"] == len(D)
    dates = {r["row_date"] for r in repo.get_observations(INS) if r["endpoint"] == "shareholders_on_date"}
    assert dates == {iso(d) for d in D}


def test_history_parameter_is_sent_and_no_rows_are_dropped(env):
    cfg, repo, client, fake = env
    run(env)
    hist_urls = [u for u in fake.calls if "GetShareHolderHistory" in u]
    assert hist_urls and all(u.endswith(f"/{cfg.history_days}") for u in hist_urls)
    obs = [o for o in repo.get_observations(INS) if o["endpoint"] == "shareholder_history" and o["source_id"] == 555001]
    assert len(obs) == len(D) and {o["row_date"] for o in obs} == {iso(d) for d in D}
    assert "history_shorter_than_dated_lists" not in {i["code"] for i in repo.get_issues(INS)}


def test_truncated_history_is_detected(env):
    cfg, repo, client, fake = env
    fake.history_rows_limit = 3                                  # the endpoint silently returns only the last 3 rows
    run(env)
    assert "history_shorter_than_dated_lists" in {i["code"] for i in repo.get_issues(INS)}


def test_record_ids_are_not_sent_to_the_history_endpoint(env):
    cfg, repo, client, fake = env
    run(env)
    sent = {u.rsplit("/", 2)[-2] for u in fake.calls if "GetShareHolderHistory" in u}
    assert sent == {"555001", "555002"}                          # 146/146 record-id calls were empty in the real run


# ----------------------------------------------------------------------------- 4/5 identity + counts
def test_record_ids_do_not_create_duplicate_identities(env):
    cfg, repo, client, fake = env
    run(env)
    xr = {(x["source_scheme"], x["source_id"]): x for x in repo.get_xref(INS)}
    for rid in (24000010, 24000011):                              # same holder, id changed on 2019-11-10
        assert xr[("ondate_share_id", rid)]["canonical_id"] == 555001 and xr[("ondate_share_id", rid)]["status"] == "inferred_exact_match"
    assert xr[("ondate_share_id", 24000020)]["canonical_id"] == 555002
    assert xr[("ondate_share_id", 24000030)]["status"] == "unlinked_record_id"
    assert not rows_for(repo, "ondate_share_id", 24000010) and not rows_for(repo, "ondate_share_id", 24000011)
    identities = {(r["id_scheme"], r["shareholder_id"]) for r in repo.get_holdings(INS)}
    assert identities == {("share_id", 555001), ("share_id", 555002), ("holder_id", 62457), ("ondate_share_id", 24000030)}
    sh = {s["shareholder_id"]: s for s in repo.get_company_shareholders(INS)}
    assert "ondate_share_id:24000010" in sh[555001]["raw_source_ids"] and sh[555001]["identity_status"] == "inferred_exact_match"
    assert sh[24000030]["identity_status"] == "unlinked_record_id"


def test_shareholder_counts_use_distinct_identities_and_total_count_is_null(env):
    cfg, repo, client, fake = env
    run(env)
    daily = {d["date"]: d for d in repo.get_company_daily(INS)}
    assert daily["2019-11-05"]["disclosed_shareholder_count"] == 4          # A, B, C, D (not 7 raw ids/rows)
    assert daily["2019-11-07"]["disclosed_shareholder_count"] == 3          # C not disclosed that day
    assert daily["2019-11-10"]["disclosed_shareholder_count"] == 2
    raw_rows = [o for o in repo.get_observations(INS) if o["row_date"] == "2019-11-05"]
    assert len(raw_rows) > daily["2019-11-05"]["disclosed_shareholder_count"] or len(raw_rows) == 6
    assert all(d["total_shareholder_count"] is None for d in daily.values())
    assert "do not expose" in daily["2019-11-05"]["total_shareholder_count_note"]
    assert daily["2019-11-05"]["disclosed_ownership_percent_sum"] == 47 and daily["2019-11-05"]["data_completeness"] == "partial_major_holders_only"
    assert max(d["disclosed_ownership_percent_sum"] for d in daily.values() if d["disclosed_ownership_percent_sum"]) <= 100


# ----------------------------------------------------------------------------- 6/7 changes
def test_daily_changes_use_aligned_consecutive_observations(env):
    cfg, repo, client, fake = env
    run(env)
    a = rows_for(repo, "share_id", 555001)
    assert [r["date"] for r in a] == [iso(d) for d in D]
    first, second = a[0], a[1]
    assert (first["change_type"], first["entry_status"], first["change_calculation_status"]) == ("new", "first_observed_unconfirmed", "first_observation_no_previous")
    assert (second["change_type"], second["shares_change"], second["shares_change_percent"], second["previous_date"]) == ("unchanged", 0, 0, "2019-11-05")
    inc = {r["date"]: r for r in a}["2019-11-10"]
    assert inc["change_type"] == "increase" and inc["shares_change"] == 10000 and inc["previous_date"] == "2019-11-08"
    assert inc["change_calculation_status"] == "consecutive_observations" and inc["gap_trading_days"] == 0
    assert float(inc["shares_change_percent"]) == pytest.approx(10000 / 140000 * 100)


def test_missing_observation_is_unknown_never_zero_or_a_sale(env):
    cfg, repo, client, fake = env
    run(env)
    c = {r["date"]: r for r in rows_for(repo, "holder_id", 62457)}
    assert c["2019-11-07"]["change_type"] == "unknown" and c["2019-11-07"]["change_calculation_status"] == "not_disclosed_on_date"
    assert c["2019-11-07"]["shares"] is None and c["2019-11-07"]["market_value"] is None and c["2019-11-07"]["data_available"] == 0
    assert "NOT zero" in c["2019-11-07"]["note"] and "NOT a sale" in c["2019-11-07"]["note"]
    assert not any(r["shares"] == 0 for r in repo.get_holdings(INS))
    assert not any(r["change_type"] == "removed" for r in repo.get_holdings(INS))
    d = {r["date"]: r for r in rows_for(repo, "ondate_share_id", 24000030)}
    assert d["2019-11-08"]["change_type"] == "unknown"


# ----------------------------------------------------------------------------- 8/9 percent + price alignment
def test_reported_and_calculated_percent_reconcile(env):
    cfg, repo, client, fake = env
    run(env)
    live = [r for r in repo.get_holdings(INS) if r["shares"] is not None]
    assert live and all(r["ownership_percent_calc"] is not None for r in live)
    assert all(abs(r["ownership_diff"]) < 0.01 for r in live)
    a = {r["date"]: r for r in rows_for(repo, "share_id", 555001)}
    assert a["2019-11-11"]["ownership_percent_calc"] == pytest.approx(15.0) and a["2019-11-13"]["ownership_percent_calc"] == pytest.approx(15.0)
    assert not [i for i in repo.get_reconciliation(INS) if i["category"] == "reported_vs_calculated"]


def test_holdings_and_prices_use_the_same_date_and_label_exceptions(env):
    cfg, repo, client, fake = env
    run(env)
    a = {r["date"]: r for r in rows_for(repo, "share_id", 555001)}
    assert a["2019-11-05"]["price"] == 245 and a["2019-11-05"]["market_value"] == 140000 * 245 == 34_300_000
    assert a["2019-11-05"]["price_date"] == "2019-11-05" and a["2019-11-05"]["valuation_status"] == "ok"
    nt = a["2019-11-08"]                                          # exchange day without a trade
    assert nt["valuation_status"] == "reference_price_no_trade_on_date" and nt["price_date"] == "2019-11-08" and nt["is_exchange_day"] == 1
    assert nt["prev_close_price"] == 255 and nt["prev_close_date"] == "2019-11-07"      # separate, explicit
    assert a["2019-11-10"]["prev_close_date"] == "2019-11-07"                           # skips the no-trade day
    assert a["2019-11-10"]["price"] == 260


def test_no_price_record_is_not_filled_from_another_date(env):
    cfg, repo, client, fake = env
    # a holder row dated on a day that has no price record at all
    run(env)
    repo.add_observation(dict(ins_code=INS, endpoint="shareholder_history", source_url="u", row_date="2019-11-16", id_scheme="share_id",
                              source_id=555002, shares=200000, percent=8.0, raw={}))
    from collectors.pipeline import build_from_observations
    company = repo.get_company(INS)
    price_map = {r["date"]: r for r in repo.get_trading_days(INS)}
    build_from_observations(cfg, repo, company, price_map, [dt.date.fromisoformat(d) for d in price_map], [], [], False, {}, lambda *a, **k: None, [], "x")
    r = {x["date"]: x for x in rows_for(repo, "share_id", 555002)}["2019-11-16"]
    assert r["price"] is None and r["market_value"] is None and r["valuation_status"] == "no_price_record_for_date"
    assert r["prev_close_price"] == 270 and r["prev_close_date"] == "2019-11-14"


# ----------------------------------------------------------------------------- 11 resume
def test_resume_after_interruption_does_not_duplicate(tmp_path):
    cfg = make_cfg(tmp_path)
    fake = FakeTsetmc()
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(fake.handler), sleep=lambda s: None)
    orig, n = client.get, {"v": 0}

    def flaky(url, **kw):
        if is_ondate(url):
            n["v"] += 1
            if n["v"] == 3:
                raise KeyboardInterrupt()
        return orig(url, **kw)
    client.get = flaky
    with pytest.raises(KeyboardInterrupt):
        Pipeline(cfg, repo, client).process("تست")
    assert repo.get_progress(INS)["status"] == "running"
    done = [k for (_, k), c in repo.get_coverage(INS, "shareholders_on_date").items() if c["status"] == "ok"]
    assert 0 < len(done) < len(D)
    client.get = orig
    before_calls = len(fake.calls)
    assert Pipeline(cfg, repo, client).process("تست").status == "completed"
    # reference: uninterrupted run into a fresh database
    cfg2 = make_cfg(tmp_path / "ref")
    repo2 = Repository(connect(cfg2.db_path))
    client2 = TsetmcClient(cfg2, repo2, transport=httpx.MockTransport(FakeTsetmc().handler), sleep=lambda s: None)
    Pipeline(cfg2, repo2, client2).process("تست")
    key = lambda o: (o["endpoint"], o["id_scheme"], o["source_id"], o["row_date"], o["shares"])
    assert sorted(map(key, repo.get_observations(INS))) == sorted(map(key, repo2.get_observations(INS)))
    assert len(repo.get_observations(INS)) == len({key(o) for o in repo.get_observations(INS)})   # no duplicates
    # already-collected dates were not requested again
    ondate_again = [u for u in fake.calls[before_calls:] if is_ondate(u)]
    assert len(ondate_again) < 5
    client.close()
    client2.close()


def test_second_run_is_skipped_and_force_refresh_reprocesses(env):
    cfg, repo, client, fake = env
    run(env)
    before = client.network_requests
    again = run(env)
    assert again.status == "skipped" and client.network_requests == before
    cfg.force_refresh = True
    assert run(env).status == "completed" and client.network_requests > before


def test_changed_parameters_rebuild_from_cache_without_network(env):
    cfg, repo, client, fake = env
    run(env)
    before = client.network_requests
    cfg.from_date = dt.date(2019, 11, 10)
    assert run(env).status == "completed"
    assert client.network_requests == before
    assert min(r["date"] for r in repo.get_holdings(INS)) == "2019-11-10"


def test_failed_holder_history_is_a_recorded_gap_not_fake_data(env):
    cfg, repo, client, fake = env
    fake.fail_history_for.add("555002")
    assert run(env).status == "completed"
    gaps = [g for g in repo.get_gaps(INS) if g["shareholder_id"] == 555002]
    assert gaps and "fetch failed" in gaps[0]["reason"]
    assert any(i["code"] == "history_fetch_failed" for i in repo.get_issues(INS))
    # With the fix, shareholder_last data is stored as a share_id observation and used as a
    # stable anchor for xref. Snapshot data for 555002 (ondate_share_id:24000020) is linked
    # to share_id:555002 via exact (date, shares, name) match, so the holder DOES get holdings
    # rows even though GetShareHolderHistory failed.
    rows = rows_for(repo, "share_id", 555002)
    assert len(rows) > 0, "Holder 555002 should have holdings rows from snapshot data linked via xref"
    # Holdings rows are canonicalized under share_id:555002 (not ondate_share_id:24000020)
    # because xref links the record id to the stable id
    b = rows_for(repo, "share_id", 555002)
    assert len(b) == len(rows)
    assert all(r["source_endpoint"].startswith("Shareholder/{insCode}") for r in b)
    # The ondate_share_id record is now linked (inferred) to share_id:555002
    statuses = {x["status"] for x in repo.get_xref(INS) if x["source_id"] == 24000020}
    assert "inferred_exact_match" in statuses, f"Expected inferred_exact_match, got {statuses}"


def test_snapshot_date_selection():
    td = [dt.date(2020, 1, 1) + dt.timedelta(days=i) for i in range(10)]
    assert select_snapshot_dates(td, [], "none", 3) == [] and select_snapshot_dates(td, [], "full", 3) == td
    sparse = select_snapshot_dates(td, [CorpAction(dt.date(2020, 1, 6), "capital_increase", 1, 2, None)], "sparse", 4)
    assert td[0] in sparse and td[-1] in sparse and dt.date(2020, 1, 5) in sparse and dt.date(2020, 1, 6) in sparse
    assert select_snapshot_dates(td, [], "full", 1, lo=td[3], hi=td[5]) == td[3:6]


# ----------------------------------------------------------------------------- 10 excel
def test_excel_has_eight_sheets_with_real_values(env, tmp_path):
    cfg, repo, client, fake = env
    run(env)
    path = export_symbol(repo, cfg, repo.get_company(INS), tmp_path / "x")
    wb = load_workbook(path)
    assert wb.sheetnames == ["company_history", "shareholders", "holdings_history", "corporate_actions", "reconciliation",
                             "data_gaps", "errors", "prices", "issued_shares_history", "dividend_history",
                             "price_adjustments", "instrument_master", "instrument_returns",
                             "classification_history", "relative_strength", "adjusted_prices",
                             "investor_flow_history", "benchmark_history", "metadata"]
    # These four sheets depend on optional external sources: BRSAPI adjusted/flow
    # data and the official historical market-index benchmark. This test runs only
    # the FakeTsetmc client, so empty sheets are the correct state without those providers.
    optional_source_sheets = {
        "dividend_history", "relative_strength", "adjusted_prices",
        "investor_flow_history", "benchmark_history",
    }
    for name in wb.sheetnames:
        if name not in optional_source_sheets:
            assert wb[name].max_row >= 2, f"{name} contains only a header"

    def table(n):
        ws = wb[n]
        h = [c.value for c in ws[1]]
        return h, [dict(zip(h, r)) for r in ws.iter_rows(min_row=2, values_only=True)]
    h, ch = table("company_history")
    assert h[:13] == ["symbol", "date", "total_company_shares", "previous_total_company_shares", "total_shares_change",
                      "disclosed_shareholder_count", "total_shareholder_count", "disclosed_shares_sum",
                      "disclosed_ownership_percent_sum", "corporate_action", "corporate_action_date", "data_completeness", "source"]
    row = next(r for r in ch if r["date_gregorian"] == "2019-11-13")
    assert row["total_company_shares"] == 2_500_000 and row["previous_total_company_shares"] == 1_000_000
    assert row["total_shares_change"] == 1_500_000 and "issued_shares_increase" in row["corporate_action"]
    assert isinstance(row["total_company_shares"], int) and row["total_shareholder_count"] is None
    h, sh = table("shareholders")
    assert h[:9] == ["symbol", "shareholder_id", "raw_source_id", "id_scheme", "shareholder_name", "shareholder_type",
                     "first_observed_date", "last_observed_date", "identity_verification_status"]
    assert len(sh) == 4
    h, ho = table("holdings_history")
    assert h[:22] == ["symbol", "date", "shareholder_id", "shareholder_name", "shareholder_type", "shares", "price", "market_value",
                      "ownership_percent_reported", "ownership_percent_calculated", "ownership_percent_difference",
                      "total_company_shares", "previous_shares", "shares_change", "shares_change_percent", "change_type",
                      "previous_observation_date", "corporate_action", "corporate_action_date", "data_availability_status",
                      "source", "source_url"]
    first = next(r for r in ho if r["shareholder_id"] == 555001 and r["date_gregorian"] == "2019-11-05")
    assert first["date"] == "1398/08/14" and first["shares"] == 140000 and isinstance(first["shares"], int)
    assert first["market_value"] == 34_300_000 and first["total_company_shares"] == 1_000_000
    assert first["ownership_percent_reported"] == first["ownership_percent_calculated"] == 14.0
    assert not any(isinstance(r["shares"], str) for r in ho)
    assert any(r["data_availability_status"] == "not_disclosed_on_date" and r["shares"] is None for r in ho)
    h, ca = table("corporate_actions")
    assert h[:12] == ["symbol", "event_date", "action_type", "old_total_shares", "new_total_shares", "share_change_amount",
                      "capital_increase_ratio", "effective_date", "source", "source_url", "verification_status", "notes"]
    e = next(r for r in ca if r["action_type"] == "issued_shares_increase")
    assert e["capital_increase_ratio"] == pytest.approx(1.5) and e["effective_date"] == "1398/08/22"
    h, gp = table("data_gaps")
    assert any(g["field"] == "total_shareholder_count" for g in gp) and any(g["field"] == "shares" for g in gp)
    meta = dict(r for r in wb["metadata"].iter_rows(min_row=2, values_only=True))
    assert "NOT the complete shareholder register" in meta["scope"] and meta["coverage.issued_shares_first_date"] == "2019-11-05"
    assert ws_ok(wb["holdings_history"])


def ws_ok(ws):
    col = [c.value for c in ws[1]].index("shares") + 1
    return ws.cell(2, col).number_format == "#,##0"


def test_excel_long_ids_are_text():
    assert excel_id(27549509) == 27549509 and excel_id(30714151942396396) == "30714151942396396" and excel_id(None) is None
