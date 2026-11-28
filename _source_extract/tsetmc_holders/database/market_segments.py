"""Durable, isolated persistence for IME and Iran Energy Exchange data.

These are exchange datasets, not shareholder-history rows. New tables are
additive and created on normal database opens; existing source tables remain
unchanged.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Iterable

MARKET_SEGMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS market_segment_checkpoints (
    exchange TEXT NOT NULL, dataset TEXT NOT NULL, period_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','pending','completed','failed')),
    row_count INTEGER NOT NULL DEFAULT 0, page_count INTEGER NOT NULL DEFAULT 0,
    detail TEXT, checksum TEXT, updated_at TEXT NOT NULL, completed_at TEXT,
    PRIMARY KEY(exchange, dataset, period_key)
);
CREATE INDEX IF NOT EXISTS idx_market_segment_checkpoint_status
    ON market_segment_checkpoints(exchange, dataset, status, period_key);

CREATE TABLE IF NOT EXISTS ime_market_records (
    trade_date TEXT NOT NULL, segment TEXT NOT NULL CHECK(segment IN ('main','submarket')),
    record_key TEXT NOT NULL, symbol TEXT, goods_name TEXT, producer_name TEXT,
    supplier_name TEXT, hall TEXT, contract_type TEXT, settlement TEXT, delivery_date TEXT,
    unit TEXT, currency TEXT, price TEXT, min_price TEXT, max_price TEXT, base_price TEXT,
    offered_volume TEXT, demand_volume TEXT, traded_volume TEXT,
    total_price_thousand_rial TEXT, category TEXT, raw_json TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(trade_date, segment, record_key)
);
CREATE INDEX IF NOT EXISTS idx_ime_market_date_symbol ON ime_market_records(trade_date, symbol);

CREATE TABLE IF NOT EXISTS energy_market_trades (
    trade_date TEXT NOT NULL, market TEXT NOT NULL CHECK(market IN ('physical','power')),
    record_key TEXT NOT NULL, auction_idn TEXT, energy_symbol TEXT, instrument_name TEXT,
    auction_description TEXT, target_market TEXT, destination TEXT, supplier TEXT, broker TEXT,
    trade_date_shamsi TEXT, auction_date_shamsi TEXT, total_value_rials TEXT,
    total_traded_volume TEXT, volume_unit_title TEXT, order_buy_traded_volume TEXT,
    auction_volume TEXT, base_price TEXT, average_price TEXT, min_price TEXT, max_price TEXT,
    price_unit_title TEXT, trade_type TEXT, contract_type TEXT, clearing_type TEXT,
    kilo_watt_hours TEXT, raw_json TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(trade_date, market, record_key)
);
CREATE INDEX IF NOT EXISTS idx_energy_market_trade_date_symbol
    ON energy_market_trades(trade_date, market, energy_symbol);

CREATE TABLE IF NOT EXISTS energy_market_offers (
    snapshot_date TEXT NOT NULL, market TEXT NOT NULL CHECK(market IN ('physical','power')),
    auction_idn TEXT NOT NULL, instrument_name TEXT, auction_date_shamsi TEXT, auction_time TEXT,
    supplier TEXT, reference_price TEXT, base_price TEXT, auction_volume TEXT,
    volume_unit_title TEXT, target_market TEXT, trade_type TEXT, step_title TEXT,
    auction_state TEXT, raw_json TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(snapshot_date, market, auction_idn)
);
CREATE INDEX IF NOT EXISTS idx_energy_offers_auction_date
    ON energy_market_offers(snapshot_date, market, auction_date_shamsi);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def ensure_market_segment_tables(conn) -> None:
    """Idempotent additive DDL. Never alters or replaces source tables."""
    conn.executescript(MARKET_SEGMENT_SCHEMA)


def _raw(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class MarketSegmentsRepository:
    """Persistence facade; conn can be a sqlite connection or WriterConnection."""
    def __init__(self, conn):
        self.conn = conn

    def checkpoint(self, exchange: str, dataset: str, period_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM market_segment_checkpoints WHERE exchange=? AND dataset=? AND period_key=?",
            (exchange, dataset, period_key),
        ).fetchone()
        return dict(row) if row else None

    def checkpoint_done(self, exchange: str, dataset: str, period_key: str) -> bool:
        row = self.checkpoint(exchange, dataset, period_key)
        return bool(row and row["status"] == "completed")

    def mark_checkpoint(self, exchange: str, dataset: str, period_key: str, status: str,
                        *, row_count: int = 0, page_count: int = 0,
                        detail: str | None = None, checksum: str | None = None) -> None:
        if status not in ("running", "pending", "completed", "failed"):
            raise ValueError(f"invalid checkpoint status: {status}")
        now = utcnow()
        with self.conn:
            self.conn.execute(
                """INSERT INTO market_segment_checkpoints
                   (exchange,dataset,period_key,status,row_count,page_count,detail,checksum,updated_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(exchange,dataset,period_key) DO UPDATE SET
                     status=excluded.status,row_count=excluded.row_count,page_count=excluded.page_count,
                     detail=excluded.detail,checksum=excluded.checksum,updated_at=excluded.updated_at,
                     completed_at=CASE WHEN excluded.status='completed' THEN excluded.completed_at ELSE NULL END""",
                (exchange, dataset, period_key, status, int(row_count), int(page_count),
                 detail, checksum, now, now if status == "completed" else None),
            )

    def upsert_ime_records(self, trade_date: str, segment: str, rows: Iterable[dict], *, replace: bool = False) -> int:
        values, now = [], utcnow()
        for row in rows:
            values.append((
                trade_date, segment, str(row["record_key"]), row.get("symbol"), row.get("goods_name"),
                row.get("producer_name"), row.get("supplier_name"), row.get("hall"),
                row.get("contract_type"), row.get("settlement"), row.get("delivery_date"),
                row.get("unit"), row.get("currency"), row.get("price"), row.get("min_price"),
                row.get("max_price"), row.get("base_price"), row.get("offered_volume"),
                row.get("demand_volume"), row.get("traded_volume"),
                row.get("total_price_thousand_rial"), row.get("category"), _raw(row.get("raw", row)), now,
            ))
        if not values:
            return 0
        with self.conn:
            if replace:
                self.conn.execute(
                    "DELETE FROM ime_market_records WHERE trade_date=? AND segment=?",
                    (trade_date, segment),
                )
            self.conn.executemany(
                """INSERT INTO ime_market_records
                   (trade_date,segment,record_key,symbol,goods_name,producer_name,supplier_name,hall,
                    contract_type,settlement,delivery_date,unit,currency,price,min_price,max_price,base_price,
                    offered_volume,demand_volume,traded_volume,total_price_thousand_rial,category,raw_json,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(trade_date,segment,record_key) DO UPDATE SET
                    symbol=excluded.symbol,goods_name=excluded.goods_name,producer_name=excluded.producer_name,
                    supplier_name=excluded.supplier_name,hall=excluded.hall,contract_type=excluded.contract_type,
                    settlement=excluded.settlement,delivery_date=excluded.delivery_date,unit=excluded.unit,
                    currency=excluded.currency,price=excluded.price,min_price=excluded.min_price,
                    max_price=excluded.max_price,base_price=excluded.base_price,offered_volume=excluded.offered_volume,
                    demand_volume=excluded.demand_volume,traded_volume=excluded.traded_volume,
                    total_price_thousand_rial=excluded.total_price_thousand_rial,category=excluded.category,
                    raw_json=excluded.raw_json,updated_at=excluded.updated_at""",
                values,
            )
        return len(values)

    def upsert_energy_trades(self, trade_date: str, market: str, rows: Iterable[dict], *, replace: bool = False) -> int:
        values, now = [], utcnow()
        for row in rows:
            values.append((
                trade_date, market, str(row["record_key"]), row.get("auctionIdn"), row.get("energySymbol"),
                row.get("instrumentDisplayName"), row.get("auctionDesc"), row.get("targetMarketName"),
                row.get("destination"), row.get("supplierName"), row.get("brokerName"),
                row.get("tradeDateShamsi"), row.get("auctionDateShamsi"), row.get("totalValueRials"),
                row.get("totalTradedVolume"), row.get("volumeUnitTitle"), row.get("orderBuyTradedVolume"),
                row.get("auctionVolume"), row.get("basePrice"), row.get("tradedAveragePrice"),
                row.get("tradeMinPrice"), row.get("tradeMaxPrice"), row.get("priceUnitTitle"),
                row.get("tradeTypeTitle"), row.get("contractType"), row.get("clearingType"),
                row.get("kiloWattHours"), _raw(row.get("raw", row)), now,
            ))
        if not values:
            return 0
        with self.conn:
            if replace:
                self.conn.execute(
                    "DELETE FROM energy_market_trades WHERE trade_date=? AND market=?",
                    (trade_date, market),
                )
            self.conn.executemany(
                """INSERT INTO energy_market_trades
                   (trade_date,market,record_key,auction_idn,energy_symbol,instrument_name,auction_description,
                    target_market,destination,supplier,broker,trade_date_shamsi,auction_date_shamsi,
                    total_value_rials,total_traded_volume,volume_unit_title,order_buy_traded_volume,
                    auction_volume,base_price,average_price,min_price,max_price,price_unit_title,trade_type,
                    contract_type,clearing_type,kilo_watt_hours,raw_json,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(trade_date,market,record_key) DO UPDATE SET
                    auction_idn=excluded.auction_idn,energy_symbol=excluded.energy_symbol,
                    instrument_name=excluded.instrument_name,auction_description=excluded.auction_description,
                    target_market=excluded.target_market,destination=excluded.destination,
                    supplier=excluded.supplier,broker=excluded.broker,trade_date_shamsi=excluded.trade_date_shamsi,
                    auction_date_shamsi=excluded.auction_date_shamsi,total_value_rials=excluded.total_value_rials,
                    total_traded_volume=excluded.total_traded_volume,volume_unit_title=excluded.volume_unit_title,
                    order_buy_traded_volume=excluded.order_buy_traded_volume,auction_volume=excluded.auction_volume,
                    base_price=excluded.base_price,average_price=excluded.average_price,min_price=excluded.min_price,
                    max_price=excluded.max_price,price_unit_title=excluded.price_unit_title,
                    trade_type=excluded.trade_type,contract_type=excluded.contract_type,
                    clearing_type=excluded.clearing_type,kilo_watt_hours=excluded.kilo_watt_hours,
                    raw_json=excluded.raw_json,updated_at=excluded.updated_at""",
                values,
            )
        return len(values)

    def replace_energy_offers(self, snapshot_date: str, market: str, rows: Iterable[dict]) -> int:
        values, now = [], utcnow()
        for row in rows:
            auction_id = row.get("auctionIdn")
            if auction_id in (None, ""):
                continue
            values.append((
                snapshot_date, market, str(auction_id), row.get("instrumentDisplayName"),
                row.get("auctionDateShamsi"), row.get("auctionTime"), row.get("supplier"),
                row.get("referencePrice"), row.get("basePrice"), row.get("auctionVolume"),
                row.get("volumeUnitTitle"), row.get("targetMarketName"), row.get("tradeType"),
                row.get("stepTitle"), row.get("auctionState"), _raw(row), now,
            ))
        with self.conn:
            self.conn.execute(
                "DELETE FROM energy_market_offers WHERE snapshot_date=? AND market=?",
                (snapshot_date, market),
            )
            if values:
                self.conn.executemany(
                    """INSERT INTO energy_market_offers
                       (snapshot_date,market,auction_idn,instrument_name,auction_date_shamsi,auction_time,
                        supplier,reference_price,base_price,auction_volume,volume_unit_title,target_market,
                        trade_type,step_title,auction_state,raw_json,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    values,
                )
        return len(values)
