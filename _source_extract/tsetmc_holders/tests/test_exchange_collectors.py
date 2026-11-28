from __future__ import annotations

import json
import sqlite3
from datetime import date

import httpx
import pytest

from collectors.commodity_market import CommodityMarketCollector
from collectors.energy_market import EnergyMarketCollector, EnergyCollectorError
from database.market_segments import MarketSegmentsRepository
from database.sqlite import connect
from providers.exchanges import ExchangeHTTPClient


def _ime_row(key="IME-1"):
    return {
        "xTalarReportPK": key,
        "Symbol": "COPPER",
        "GoodsName": "Copper Cathode",
        "ProducerName": "Producer A",
        "ArzehKonandeh": "Supplier A",
        "Talar": "Metal Hall",
        "ContractType": "cash",
        "Tasvieh": "cash",
        "DeliveryDate": "1404/01/20",
        "Unit": "ton",
        "Currency": "Rial",
        "Price": "120000",
        "MinPrice": "119000",
        "MaxPrice": "121000",
        "ArzeBasePrice": "118000",
        "arze": "10",
        "taghaza": "15",
        "Quantity": "10",
        "TotalPrice": "1200000",
        "Category": "industrial",
    }


@pytest.fixture
def store(tmp_path):
    conn = connect(tmp_path / "exchange.sqlite")
    repo = MarketSegmentsRepository(conn)
    try:
        yield conn, repo
    finally:
        conn.close()


def test_ime_main_and_submarket_are_stored_as_distinct_resumable_streams(store):
    conn, repo = store
    requests = []

    def handler(request):
        assert request.method == "POST"
        assert request.headers["content-type"].startswith("application/json")
        payload = json.loads(request.content.decode("utf-8"))
        requests.append(payload)
        rows = [_ime_row("MAIN-1")] if payload["fari"] is False else [_ime_row("SUB-1")]
        return httpx.Response(200, json={"d": json.dumps(rows, ensure_ascii=False)})

    with ExchangeHTTPClient(transport=httpx.MockTransport(handler), max_retries=0) as client:
        collector = CommodityMarketCollector(repo, client)
        first = collector.collect_day(date(2025, 3, 21), include_submarket=True)
        second = collector.collect_day(date(2025, 3, 21), include_submarket=True)

    assert first == {
        "date": "2025-03-21", "main_rows": 1, "submarket_rows": 1,
        "skipped": 0, "pending": 0
    }
    assert second["skipped"] == 2
    assert len(requests) == 2
    assert {x["fari"] for x in requests} == {False, True}
    assert {x["GregorianFromDate"] for x in requests} == {"1404/01/01"}
    assert {x["GregorianToDate"] for x in requests} == {"1404/01/01"}
    assert all(x["Language"] == 8 for x in requests)

    stored = conn.execute(
        "SELECT segment,record_key,price,total_price_thousand_rial,raw_json "
        "FROM ime_market_records ORDER BY segment"
    ).fetchall()
    assert [(r["segment"], r["record_key"]) for r in stored] == [
        ("main", "MAIN-1"), ("submarket", "SUB-1")
    ]
    assert stored[0]["price"] == "120000"
    assert stored[0]["total_price_thousand_rial"] == "1200000"
    assert json.loads(stored[0]["raw_json"])["GoodsName"] == "Copper Cathode"


def test_ime_empty_success_does_not_delete_previous_historical_rows(store):
    conn, repo = store
    state = {"empty": False}

    def handler(request):
        if state["empty"]:
            rows = []
        else:
            rows = [_ime_row("KEEP-ME")]
        return httpx.Response(200, json={"d": json.dumps(rows, ensure_ascii=False)})

    with ExchangeHTTPClient(transport=httpx.MockTransport(handler), max_retries=0) as client:
        collector = CommodityMarketCollector(repo, client)
        collector.collect_day(date(2025, 3, 21), include_submarket=False)
        state["empty"] = True
        # Force is a recovery action; even then an empty source response is
        # not proof that an earlier persisted trade row should be deleted.
        collector.collect_day(date(2025, 3, 21), include_submarket=False, force=True)

    assert conn.execute("SELECT record_key FROM ime_market_records").fetchall()[0][0] == "KEEP-ME"
    checkpoint = repo.checkpoint("ime", "trades_main", "2025-03-21")
    assert checkpoint["status"] == "completed"
    assert "valid_empty_response" in checkpoint["detail"]


def test_energy_trade_pagination_and_offer_snapshot_replacement(store):
    conn, repo = store
    calls = []

    def response(request):
        path = request.url.path
        page = int(request.url.params.get("PageNumber", "1"))
        calls.append((path, page, dict(request.url.params)))
        if path.endswith("GetTradesStatistics") or path.endswith("GetPowerTradesStatistics"):
            if "PhysicalMarket" in path:
                rows = [
                    {"auctionIdn": "P-1", "energySymbol": "COPPER", "totalValueRials": "1000"},
                    {"auctionIdn": "P-2", "energySymbol": "STEEL", "totalValueRials": "2000"},
                ] if page == 1 else [
                    {"auctionIdn": "P-3", "energySymbol": "CEMENT", "totalValueRials": "3000"},
                ]
                has_next = page == 1
            else:
                rows, has_next = [
                    {"auctionIdn": "W-1", "energySymbol": "POWER", "kiloWattHours": "500"}
                ], False
            return httpx.Response(200, json={
                "isSuccess": True, "results": rows,
                "pagedMetaData": [{"totalCount": 3 if "PhysicalMarket" in path else 1,
                                   "hasNext": has_next}],
            })
        if path.endswith("GetPhysicalMarketOffersAuction"):
            rows, has_next = [{
                "auctionIdn": "O-P", "instrumentDisplayName": "Copper cathode",
                "auctionVolume": "50", "basePrice": "120"
            }], False
        elif path.endswith("GetPowerMarketAuctionAnnouncements"):
            # This endpoint is a 9k+ row archive, newest first. The collector
            # must save the newest page as the current offers snapshot only.
            rows, has_next = [{
                "auctionIdn": "O-W", "instrumentDisplayName": "Power",
                "auctionVolume": "100", "basePrice": "80"
            }], True
        else:
            raise AssertionError(path)
        return httpx.Response(200, json={
            "isSuccess": True, "results": rows,
            "pagedMetaData": [{"totalCount": 9626 if has_next else len(rows),
                               "hasNext": has_next}],
        })

    with ExchangeHTTPClient(transport=httpx.MockTransport(response), max_retries=0) as client:
        collector = EnergyMarketCollector(repo, client, page_size=2, max_pages=10)
        result = collector.collect_trade_day(date(2025, 3, 21))
        offers = collector.collect_offers(date(2025, 3, 21))

    assert result["physical_rows"] == 3
    assert result["power_rows"] == 1
    assert result["pages"] == 3
    assert offers == {
        "snapshot_date": "2025-03-21", "physical_offers": 1,
        "power_offers": 1, "skipped": 0, "pending": 0
    }
    assert conn.execute("SELECT COUNT(*) FROM energy_market_trades WHERE market='physical'").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM energy_market_trades WHERE market='power'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM energy_market_offers").fetchone()[0] == 2
    power_offer_calls = [x for x in calls if x[0].endswith("GetPowerMarketAuctionAnnouncements")]
    assert len(power_offer_calls) == 1 and power_offer_calls[0][1] == 1
    physical_call = next(x for x in calls if x[0].endswith("PhysicalMarket/GetTradesStatistics"))
    assert physical_call[2]["FromDate"] == "1404/01/01"
    assert physical_call[2]["ToDate"] == "1404/01/01"
    assert physical_call[2]["PageSize"] == "2"
    assert conn.execute(
        "SELECT total_value_rials FROM energy_market_trades WHERE record_key='P-1'"
    ).fetchone()[0] == "1000"


def test_energy_failed_later_page_never_marks_checkpoint_completed_or_writes_partial_rows(store):
    conn, repo = store

    def response(request):
        page = int(request.url.params["PageNumber"])
        if page == 1:
            return httpx.Response(200, json={
                "isSuccess": True, "results": [{"auctionIdn": "P-1"}],
                "pagedMetaData": [{"hasNext": True, "totalCount": 2}],
            })
        return httpx.Response(200, json={
            "isFailed": True, "isSuccess": False, "errors": ["provider unavailable"],
            "results": [],
        })

    with ExchangeHTTPClient(transport=httpx.MockTransport(response), max_retries=0) as client:
        collector = EnergyMarketCollector(repo, client, page_size=1, max_pages=10)
        with pytest.raises(EnergyCollectorError):
            collector.collect_trade_day(date(2025, 3, 21))

    checkpoint = repo.checkpoint("energy", "trades_physical", "2025-03-21")
    assert checkpoint["status"] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM energy_market_trades").fetchone()[0] == 0


def test_repeated_energy_page_is_rejected_to_prevent_infinite_pagination(store):
    _, repo = store

    def response(request):
        return httpx.Response(200, json={
            "isSuccess": True, "results": [{"auctionIdn": "DUPLICATE-PAGE"}],
            "pagedMetaData": [{"hasNext": True}],
        })

    with ExchangeHTTPClient(transport=httpx.MockTransport(response), max_retries=0) as client:
        collector = EnergyMarketCollector(repo, client, page_size=1, max_pages=5)
        with pytest.raises(EnergyCollectorError):
            collector.collect_trade_day(date(2025, 3, 21))


def test_exchange_collectors_persist_via_the_central_sqlite_writer(tmp_path):
    from database.sqlite import connect
    from database.writer import CentralSQLiteWriter
    from database.writer_connection import WriterConnection

    db_path = tmp_path / "writer-exchanges.sqlite"
    bootstrap = connect(db_path)
    bootstrap.close()
    writer = CentralSQLiteWriter(
        lambda: connect(db_path), queue_size=16, batch_size=8,
        flush_interval_s=0.001,
    )
    writer_connection = WriterConnection(writer)
    repo = MarketSegmentsRepository(writer_connection)
    try:
        repo.mark_checkpoint("ime", "trades_main", "2025-03-21", "running")
        assert repo.upsert_ime_records("2025-03-21", "main", [{
            "record_key": "IME-WRITER-1",
            "symbol": "COPPER",
            "price": "120000",
            "total_price_thousand_rial": "1200000",
            "raw": {"GoodsName": "Copper cathode"},
        }]) == 1
        repo.mark_checkpoint("ime", "trades_main", "2025-03-21", "completed",
                             row_count=1, page_count=1)
        assert repo.upsert_energy_trades("2025-03-21", "physical", [{
            "record_key": "ENERGY-WRITER-1",
            "auctionIdn": 76543,
            "energySymbol": "POWER",
            "totalValueRials": "1000000",
            "raw": {"auctionIdn": 76543},
        }]) == 1

        assert repo.checkpoint_done("ime", "trades_main", "2025-03-21")
        ime = writer_connection.execute(
            "SELECT symbol,price,total_price_thousand_rial FROM ime_market_records"
        ).fetchone()
        energy = writer_connection.execute(
            "SELECT auction_idn,energy_symbol,total_value_rials FROM energy_market_trades"
        ).fetchone()
        assert tuple(ime) == ("COPPER", "120000", "1200000")
        assert tuple(energy) == ("76543", "POWER", "1000000")
    finally:
        writer_connection.close()


def test_current_ime_day_remains_provisional_and_is_retried(store):
    _, repo = store
    calls = []

    def handler(request):
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"d": "[]"})

    today = date.today()
    with ExchangeHTTPClient(transport=httpx.MockTransport(handler), max_retries=0) as client:
        collector = CommodityMarketCollector(repo, client)
        first = collector.collect_day(today, include_submarket=True)
        main_checkpoint = repo.checkpoint("ime", "trades_main", today.isoformat())
        sub_checkpoint = repo.checkpoint("ime", "trades_submarket", today.isoformat())
        second = collector.collect_day(today, include_submarket=True)

    assert first["pending"] == 2
    assert second["pending"] == 2 and second["skipped"] == 0
    assert len(calls) == 4
    assert main_checkpoint["status"] == sub_checkpoint["status"] == "running"
    assert "current_day_provisional" in main_checkpoint["detail"]
    assert not repo.checkpoint_done("ime", "trades_main", today.isoformat())


def test_current_energy_trade_day_and_offer_snapshots_are_retried(store):
    _, repo = store
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={
            "isSuccess": True,
            "results": [],
            "pagedMetaData": [{"totalCount": 0, "hasNext": False}],
        })

    today = date.today()
    with ExchangeHTTPClient(transport=httpx.MockTransport(handler), max_retries=0) as client:
        collector = EnergyMarketCollector(repo, client)
        trades1 = collector.collect_trade_day(today)
        trades2 = collector.collect_trade_day(today)
        offers1 = collector.collect_offers(today)
        offers2 = collector.collect_offers(today)

    assert trades1["pending"] == trades2["pending"] == 2
    assert trades2["skipped"] == 0
    assert offers1["pending"] == offers2["pending"] == 2
    assert offers2["skipped"] == 0
    assert len(calls) == 8  # physical + power trades and physical + power offers, twice
    assert repo.checkpoint("energy", "trades_physical", today.isoformat())["status"] == "running"
    assert repo.checkpoint("energy", "trades_power", today.isoformat())["status"] == "running"
    assert repo.checkpoint("energy", "offers_physical", today.isoformat())["status"] == "running"
    assert repo.checkpoint("energy", "offers_power", today.isoformat())["status"] == "running"


def test_market_segment_checkpoint_accepts_pending_and_never_marks_it_completed(store):
    _, repo = store
    key = "2026-11-28"
    repo.mark_checkpoint("energy", "offers_physical", key, "running")
    repo.mark_checkpoint(
        "energy", "offers_physical", key, "pending",
        detail="current_offer_snapshot_provisional",
    )
    checkpoint = repo.checkpoint("energy", "offers_physical", key)
    assert checkpoint["status"] == "pending"
    assert checkpoint["completed_at"] is None
    assert not repo.checkpoint_done("energy", "offers_physical", key)


def test_nonempty_daily_exchange_snapshot_replaces_stale_records_but_empty_does_not(store):
    conn, repo = store
    first = [{"record_key": "A", "symbol": "COPPER", "raw": {"id": "A"}},
             {"record_key": "B", "symbol": "STEEL", "raw": {"id": "B"}}]
    second = [{"record_key": "A", "symbol": "COPPER", "raw": {"id": "A2"}}]
    assert repo.upsert_ime_records("2025-03-21", "main", first, replace=True) == 2
    # Empty provider snapshots do not delete the last known non-empty data.
    assert repo.upsert_ime_records("2025-03-21", "main", [], replace=True) == 0
    assert repo.upsert_ime_records("2025-03-21", "main", second, replace=True) == 1
    assert conn.execute(
        "SELECT record_key,raw_json FROM ime_market_records ORDER BY record_key"
    ).fetchall()[0]["record_key"] == "A"
    assert json.loads(conn.execute(
        "SELECT raw_json FROM ime_market_records WHERE record_key='A'"
    ).fetchone()[0])["id"] == "A2"

    energy_first = [{"record_key": "E1", "auctionIdn": "E1", "raw": {"id": "E1"}},
                    {"record_key": "E2", "auctionIdn": "E2", "raw": {"id": "E2"}}]
    energy_second = [{"record_key": "E1", "auctionIdn": "E1", "raw": {"id": "E1-updated"}}]
    assert repo.upsert_energy_trades("2025-03-21", "physical", energy_first, replace=True) == 2
    assert repo.upsert_energy_trades("2025-03-21", "physical", energy_second, replace=True) == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM energy_market_trades WHERE trade_date='2025-03-21' AND market='physical'"
    ).fetchone()[0] == 1
