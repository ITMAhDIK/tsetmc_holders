from __future__ import annotations

import datetime as dt
from decimal import Decimal

import httpx
import pytest

from collectors.brsapi import collect_brsapi_instrument
from database.repository import Repository
from database.sqlite import connect
from providers.brsapi import parser
from providers.brsapi.client import BrsApiClient, BrsApiQuotaExceeded
from providers.brsapi.endpoints import candlestick, history, indices, symbol
from providers.tsetmc.models import DailyPrice


def test_brsapi_endpoint_builders_and_documented_response_parsers():
    assert symbol("فملی") == ("Symbol.php", {"l18": "فملی"})
    assert candlestick("فملی", 3) == ("Candlestick.php", {"type": 3, "l18": "فملی"})
    assert history("فملی", 1) == ("History.php", {"type": 1, "l18": "فملی"})
    assert indices(2) == ("Index.php", {"type": 2})
    with pytest.raises(ValueError):
        candlestick("فملی", 9)

    master = parser.single_symbol({
        "l18":"فملی","l30":"ملی صنایع مس ایران","id":"12345678901234567",
        "isin":"IRO1MSMI0001","cs":"فلزات اساسی","cs_id":27,"cs_sub":"تولید فلزات","cs_sub_id":2710,
        "date":"1404-02-24",
    })
    assert master["ins_code"] == "12345678901234567"
    assert master["sector_code"] == "27" and master["subsector_code"] == "2710"
    assert master["observed_date"] == "2025-05-14"

    candles = parser.adjusted_candles({
        "type":3,"candle_daily_adjusted":[
            {"date":"1404-02-24","open":100,"high":110,"low":95,"close":105,"volume":1000},
            {"date":"1404-02-25","open":105,"high":120,"low":104,"close":115,"volume":1200},
        ],
    })
    assert len(candles) == 2 and candles[1]["close"] == Decimal("115")

    flows = parser.investor_flows([{
        "date":"1404-02-24","Buy_CountI":10,"Buy_CountN":2,"Sell_CountI":8,"Sell_CountN":3,
        "Buy_I_Volume":1000,"Buy_N_Volume":500,"Sell_I_Volume":800,"Sell_N_Volume":600,
        "Buy_I_Value":120000,"Buy_N_Value":70000,"Sell_I_Value":90000,"Sell_N_Value":80000,
    }])
    assert flows[0]["net_individual_flow_value"] == 30000
    assert flows[0]["net_legal_flow_value"] == -10000
    assert flows[0]["net_individual_flow_volume"] == 200

    snapshots = parser.index_snapshots([{
        "date":"1404-02-24","time":"12:30:00","name":"شاخص کل","index":3000000,
        "index_change":1200,"index_change_percent":0.04,"index_equalWeight":900000,"tno":100000,
    }],1)
    assert snapshots[0]["index_value"] == Decimal("3000000")
    assert snapshots[0]["index_equal_weight"] == Decimal("900000")


def test_tsetmc_benchmark_history_parser():
    rows = parser.tsetmc_index_history({
        "indexB2":[{
            "insCode":"32097828799138957","dEven":20261209,"xNivInuClMresIbs":3200000,
            "xNivInuPbMresIbs":3190000,"xNivInuPhMresIbs":3210000,
        }]
    },"32097828799138957")
    assert rows[0]["date"] == "2026-12-09"
    assert rows[0]["index_close"] == Decimal("3200000")


def test_brsapi_client_requires_key_redacts_secret_and_enforces_daily_budget(env):
    cfg, repo, *_ = env
    secret = "local-only-test-api-key"
    cfg.brsapi_api_key = secret
    cfg.brsapi_daily_request_limit = 1
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200,json={"ok":True})

    client = BrsApiClient(cfg,repo,transport=httpx.MockTransport(handler),sleep=lambda _:None)
    try:
        result = client.get_json("Symbol.php",{"l18":"TEST"},endpoint="brsapi_test")
        assert result.data == {"ok":True}
        assert seen[0].url.params["key"] == secret
        assert "REDACTED" in result.safe_url
        with pytest.raises(BrsApiQuotaExceeded):
            client.get_json("History.php",{"type":1,"l18":"TEST"},endpoint="brsapi_test_flow")
        assert len(seen) == 1
        assert repo.get_brsapi_request_usage() == 1
        log_urls = [row[0] for row in repo.conn.execute("SELECT url FROM fetch_log")]
        cache_urls = [row[0] for row in repo.conn.execute("SELECT url FROM http_cache")]
        assert log_urls and all(secret not in url for url in log_urls)
        assert cache_urls and all(secret not in url for url in cache_urls)
        assert all("REDACTED" in url for url in log_urls)
    finally:
        client.close()


def test_brsapi_client_refuses_to_start_without_key(env):
    cfg, repo, *_ = env
    cfg.brsapi_api_key = None
    with pytest.raises(ValueError,match="BRSAPI_API_KEY"):
        BrsApiClient(cfg,repo)


def test_brsapi_collector_persists_all_three_dataset_types_and_skips_fresh_coverage(env):
    cfg, repo, *_ = env
    cfg.brsapi_api_key = "test-key"
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/Symbol.php"):
            data = [{
                "l18":"فملی","l30":"ملی صنایع مس ایران","id":"12345678901234567",
                "isin":"IRO1MSMI0001","cs":"فلزات اساسی","cs_id":27,
                "cs_sub":"تولید فلزات","cs_sub_id":2710,"date":"1404-02-24",
            }]
        elif request.url.path.endswith("/Candlestick.php"):
            data = {
                "type":3,
                "candle_daily_adjusted":[
                    {"date":"1404-02-24","open":100,"high":110,"low":95,"close":105,"volume":1000},
                    {"date":"1404-02-25","open":105,"high":120,"low":104,"close":115,"volume":1200},
                ],
            }
        elif request.url.path.endswith("/History.php"):
            data = [{
                "date":"1404-02-24","Buy_CountI":10,"Buy_CountN":2,"Sell_CountI":8,"Sell_CountN":3,
                "Buy_I_Volume":1000,"Buy_N_Volume":500,"Sell_I_Volume":800,"Sell_N_Volume":600,
                "Buy_I_Value":120000,"Buy_N_Value":70000,"Sell_I_Value":90000,"Sell_N_Value":80000,
            }]
        else:
            return httpx.Response(404)
        return httpx.Response(200,json=data)

    client = BrsApiClient(cfg,repo,transport=httpx.MockTransport(handler),sleep=lambda _:None)
    company={"ins_code":"12345678901234567","symbol":"فملی"}
    issue=lambda *args,**kwargs:None
    try:
        result=collect_brsapi_instrument(client,repo,company,issue)
        assert result["status"] == "complete"
        assert result["adjusted_prices"] == 2 and result["investor_flows"] == 1
        assert repo.get_brsapi_request_usage() == 3
        classification=repo.get_classification_history(company["ins_code"])
        assert len(classification)==1
        assert classification[0]["provider"]=="brsapi"
        assert classification[0]["effective_from"] is None
        assert classification[0]["membership_basis"]=="brsapi_observed_snapshot"
        assert len(repo.get_adjusted_prices(company["ins_code"])) == 2
        flow=repo.get_investor_flows(company["ins_code"])[0]
        assert flow["net_individual_flow_value"] == 30000
        assert flow["net_legal_flow_value"] == -10000

        # Fresh endpoint coverage is skipped, even when no more daily requests remain.
        second=collect_brsapi_instrument(client,repo,company,issue)
        assert second["status"] == "complete"
        assert len(calls) == 3
        assert repo.get_brsapi_request_usage() == 3
    finally:
        client.close()


def test_v0_database_migrates_to_v5_without_losing_preexisting_tables(tmp_path):
    path=tmp_path/"old-extract.sqlite"
    conn=connect(path)
    conn.execute("INSERT INTO companies(ins_code,symbol) VALUES (?,?)",("12345678901234567","TEST"))
    conn.execute("CREATE TABLE legacy_meta (key TEXT PRIMARY KEY,value TEXT)")
    conn.execute("INSERT INTO legacy_meta VALUES ('state','preserve')")
    conn.execute("PRAGMA user_version=0")
    conn.commit()
    conn.close()

    upgraded=connect(path)
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 6
        assert upgraded.execute("SELECT symbol FROM companies").fetchone()[0] == "TEST"
        assert upgraded.execute("SELECT value FROM legacy_meta WHERE key='state'").fetchone()[0] == "preserve"
        tables={r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"instrument_adjusted_prices","instrument_investor_flow_daily","market_indices",
                "market_index_daily","brsapi_index_snapshots","brsapi_request_usage",
                "instrument_adjusted_price_batches","instrument_adjusted_price_batch_state"} <= tables
    finally:
        upgraded.close()


def test_integrated_rebuild_creates_adjusted_returns_rs_and_sector_rotation(tmp_path):
    conn=connect(tmp_path/"integrated.sqlite")
    repo=Repository(conn)
    ins="12345678901234567"
    repo.conn.execute("INSERT INTO companies(ins_code,symbol) VALUES (?,?)",(ins,"TEST"))
    repo.conn.execute(
        "INSERT INTO equity_universe(ins_code,symbol,market,kind,decision) VALUES (?,?,?,?,?)",
        (ins,"TEST","TSE","ordinary_equity","eligible"),
    )
    days=[dt.date(2026,1,1)+dt.timedelta(days=i) for i in range(22)]
    prices=[]; adjusted=[]; index_rows=[]
    for idx,day in enumerate(days):
        p=Decimal("100")+idx
        a=Decimal("1000")+Decimal(idx*10)
        ix=Decimal("1000")+Decimal(idx*5)
        prices.append(DailyPrice(day,p,p,p,p,p,p,10,Decimal("1000"),p*1000))
        adjusted.append({"date":day.isoformat(),"close":a,"raw":{"close":str(a)}})
        index_rows.append({"date":day.isoformat(),"index_close":ix,"index_low":ix,
                           "index_high":ix,"raw":{}})
    repo.replace_trading_days(ins,prices,"fixture://prices")
    repo.upsert_adjusted_prices(ins,adjusted,"fixture://adjusted")
    index_code="32097828799138957"
    repo.upsert_market_index(index_code,"TSE","شاخص کل بورس")
    repo.upsert_market_index_history(index_code,index_rows,"fixture://index")
    repo.conn.execute(
        """INSERT INTO company_share_counts(ins_code,date,total_shares,basis,data_available,source,source_url,retrieved_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (ins,days[-2].isoformat(),1_000_000,"dated_instrument_history",1,"fixture","fixture://shares","2026-01-01T00:00:00Z"),
    )
    repo.append_classification_observation(ins,{
        "observed_at":"2026-01-01T00:00:00.000001Z","effective_from":days[0].isoformat(),
        "effective_to":days[-1].isoformat(),"sector_code":"27","sector_name":"فلزات اساسی",
        "subsector_code":"2710","subsector_name":"تولید فلزات","membership_basis":"backfilled_verified",
        "quality_status":"test_verified_interval","provider":"test","source_endpoint":"fixture",
        "source_url":"fixture://classification",
    })
    repo.upsert_investor_flows(ins,[{
        "date":days[-1].isoformat(),"Buy_I_Value":120000,"Sell_I_Value":90000,
        "Buy_N_Value":70000,"Sell_N_Value":80000,"net_individual_flow_value":30000,
        "net_legal_flow_value":-10000,"net_individual_flow_volume":200,"net_legal_flow_volume":-100,
        "raw":{"date":days[-1].isoformat()},
    }],"fixture://flows")

    result=repo.rebuild_instrument_analytics(ins,horizons=(21,))
    assert result["adjusted_return_rows"] == 21
    assert result["relative_strength_rows"] > 0
    assert result["benchmark_id"] == index_code
    assert repo.rank_instrument_relative_strength() > 0
    rotation=repo.rebuild_group_rotation()
    assert rotation["rotation_rows"] == 2
    latest=repo.get_group_rotation(date=days[-1].isoformat(),horizon_sessions=21)
    assert {x["group_level"] for x in latest} == {"sector","subsector"}
    sector=next(x for x in latest if x["group_level"]=="sector")
    assert sector["group_total_return"] > 0
    assert sector["cap_weighted_return"] > 0
    assert sector["net_individual_flow_value"] == 30000
    assert sector["net_legal_flow_value"] == -10000
    assert sector["flow_coverage_ratio"] == 1
    assert sector["advance_count"] == 1
    assert sector["rotation_state"] == "leading_positive_flow"
    conn.close()


def test_adjusted_price_snapshot_replaces_active_rows_and_detects_overlap_revision(tmp_path):
    conn = connect(tmp_path / "adjusted-batches.sqlite")
    repo = Repository(conn)
    ins = "12345678901234567"
    try:
        first = repo.replace_adjusted_price_snapshot(ins, [
            {"date": "2026-12-01", "close": Decimal("1000"), "raw": {"close": "1000"}},
            {"date": "2026-12-02", "close": Decimal("1010"), "raw": {"close": "1010"}},
        ], "fixture://first")
        assert first["row_count"] == 2
        assert first["batch_id"]
        assert first["history_revision_detected"] is False
        assert [r["date"] for r in repo.get_adjusted_prices(ins)] == ["2026-12-01", "2026-12-02"]

        second = repo.replace_adjusted_price_snapshot(ins, [
            {"date": "2026-12-02", "close": Decimal("1020"), "raw": {"close": "1020"}},
            {"date": "2026-12-03", "close": Decimal("1030"), "raw": {"close": "1030"}},
        ], "fixture://second")
        active_rows = repo.get_adjusted_prices(ins)
        assert [r["date"] for r in active_rows] == ["2026-12-02", "2026-12-03"]
        assert second["previous_batch_id"] == first["batch_id"]
        assert second["overlap_compared_rows"] == 1
        assert second["overlap_changed_rows"] == 1
        assert second["history_revision_detected"] is True
        active = repo.get_active_adjusted_price_batch(ins)
        assert active["batch_id"] == second["batch_id"]
        assert active["history_revision_detected"] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM instrument_adjusted_price_batches WHERE ins_code=?", (ins,)
        ).fetchone()[0] == 2
    finally:
        conn.close()
