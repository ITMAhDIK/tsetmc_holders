from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from database.migrations import migrate
from database.repository import Repository
from database.sqlite import connect


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extract_tool():
    path = Path(__file__).resolve().parents[1] / "tools" / "extract_sector_sample_v5.py"
    spec = importlib.util.spec_from_file_location("extract_sector_sample_v5", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_v5_to_v6_migration_keeps_legacy_adjusted_rows_unverified(tmp_path):
    db = tmp_path / "legacy-v5.sqlite"
    # Start with a current database, then model a v5 file that predates both
    # the batch receipt table and download_id column.
    current = connect(db)
    current.execute(
        """INSERT INTO instrument_adjusted_prices(
           ins_code,date,close,provider,source_endpoint,source_url,retrieved_at,download_id)
           VALUES ('1','2026-01-01',1000,'brsapi_candlestick_type_3',
                   'Candlestick.php?type=3','fixture://legacy','2026-01-02T00:00:00Z',NULL)"""
    )
    current.execute("DROP INDEX IF EXISTS idx_adjusted_prices_download_id")
    current.execute("DROP TABLE instrument_adjusted_price_downloads")
    current.execute("ALTER TABLE instrument_adjusted_prices DROP COLUMN download_id")
    current.execute("PRAGMA user_version=5")
    current.commit()
    current.close()

    raw = sqlite3.connect(db)
    result = migrate(raw, db, existing_db=False)
    assert result["from"] == 5 and result["to"] == 6
    columns = {r[1] for r in raw.execute("PRAGMA table_info(instrument_adjusted_prices)")}
    assert "download_id" in columns
    assert raw.execute("SELECT download_id FROM instrument_adjusted_prices").fetchone()[0] is None
    assert raw.execute("SELECT COUNT(*) FROM instrument_adjusted_price_downloads").fetchone()[0] == 0
    assert raw.execute("SELECT close FROM instrument_adjusted_prices").fetchone()[0] == 1000
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 6
    raw.close()


def test_adjusted_price_refresh_replaces_entire_series_atomically_and_records_batch(tmp_path):
    conn = connect(tmp_path / "snapshots.sqlite")
    repo = Repository(conn)
    first = [
        {"date": "2026-01-01", "close": Decimal("1000"), "raw": {"c": 1000}},
        {"date": "2026-01-02", "close": Decimal("1010"), "raw": {"c": 1010}},
    ]
    second = [
        {"date": "2026-01-02", "close": Decimal("2010"), "raw": {"c": 2010}},
        {"date": "2026-01-03", "close": Decimal("2020"), "raw": {"c": 2020}},
    ]
    assert repo.upsert_adjusted_prices("1", first, "fixture://first") == 2
    old_rows = repo.get_adjusted_prices("1")
    old_batch = {row["download_id"] for row in old_rows}
    assert len(old_batch) == 1 and None not in old_batch

    assert repo.upsert_adjusted_prices("1", second, "fixture://second") == 2
    current_rows = repo.get_adjusted_prices("1")
    new_batch = {row["download_id"] for row in current_rows}
    assert len(new_batch) == 1 and None not in new_batch and new_batch != old_batch
    assert [row["date"] for row in current_rows] == ["2026-01-02", "2026-01-03"]
    assert [row["close"] for row in current_rows] == [2010, 2020]
    assert repo.conn.execute(
        "SELECT COUNT(*) FROM instrument_adjusted_price_downloads WHERE ins_code='1'"
    ).fetchone()[0] == 2

    # An empty or invalid provider response must not erase the last good snapshot.
    assert repo.upsert_adjusted_prices("1", [], "fixture://empty") == 0
    assert repo.get_adjusted_prices("1") == current_rows
    conn.close()


def test_group_inventory_and_sample_extraction_include_history_type3_and_both_benchmarks(tmp_path):
    db = tmp_path / "source.sqlite"
    conn = connect(db)
    repo = Repository(conn)
    instruments = [
        ("10000000000000001", "TSE1", "TSE", "27"),
        ("10000000000000002", "IFB1", "IFB", "27"),
        ("10000000000000003", "BANK", "TSE", "28"),
    ]
    for ins, symbol, market, sector in instruments:
        conn.execute("INSERT INTO companies(ins_code,symbol) VALUES (?,?)", (ins, symbol))
        conn.execute(
            """INSERT INTO equity_universe(ins_code,symbol,market,kind,decision)
               VALUES (?,?,?,'ordinary_equity','eligible')""", (ins, symbol, market)
        )
        repo.append_classification_observation(ins, {
            "observed_at": "2026-01-01T08:00:00.000Z",
            "effective_from": None, "effective_to": None,
            "sector_code": sector, "sector_name": "فلزات اساسی" if sector == "27" else "بانک‌ها",
            "subsector_code": None, "subsector_name": None,
            "membership_basis": "first_observed",
            "quality_status": "test_observation",
            "provider": "test", "source_endpoint": "fixture",
            "source_url": "fixture://classification", "raw": {"sector": sector},
        })
        conn.execute(
            """INSERT INTO instrument_classifications(
               ins_code,c_sec_val,l_sec_val,source_endpoint,source_url,retrieved_at)
               VALUES (?,?,?,'fixture','fixture://identity','2026-01-01T08:00:00Z')""",
            (ins, sector, "فلزات اساسی" if sector == "27" else "بانک‌ها")
        )
        repo.upsert_adjusted_prices(ins, [
            {"date": "2026-01-02", "close": Decimal("1000"), "raw": {"type": 3}},
            {"date": "2026-01-03", "close": Decimal("1010"), "raw": {"type": 3}},
        ], "fixture://type3")
    for code, market, name in (
        ("32097828799138957", "TSE", "TSE headline"),
        ("43685683301327984", "IFB", "IFB headline"),
    ):
        repo.upsert_market_index(code, market, name)
        repo.upsert_market_index_history(code, [
            {"date": "2026-01-02", "index_close": Decimal("100000"), "index_low": None,
             "index_high": None, "raw": {"source": "fixture"}},
            {"date": "2026-01-03", "index_close": Decimal("101000"), "index_low": None,
             "index_high": None, "raw": {"source": "fixture"}},
        ], "fixture://benchmark")
    conn.commit()
    conn.close()

    before = _sha(db)
    tool = _extract_tool()
    inventory = tool.list_groups(str(db))
    g27 = next(x for x in inventory["groups"] if x["sector_code"] == "27")
    assert g27["total_instruments"] == 2
    assert g27["has_tse_and_ifb"] is True
    assert g27["markets"] == {"IFB": 1, "TSE": 1}

    out = tmp_path / "sector-27.sqlite"
    assert tool.main([
        "--db", str(db), "--out", str(out), "--sector-code", "27"
    ]) == 0
    assert _sha(db) == before  # the source remains byte-for-byte unchanged

    sample = sqlite3.connect(out)
    try:
        assert {r[0] for r in sample.execute(
            "SELECT DISTINCT ins_code FROM equity_universe"
        )} == {"10000000000000001", "10000000000000002"}
        assert sample.execute("SELECT COUNT(*) FROM instrument_classification_history").fetchone()[0] == 2
        assert sample.execute("SELECT COUNT(*) FROM instrument_adjusted_prices").fetchone()[0] == 4
        assert sample.execute(
            "SELECT COUNT(DISTINCT download_id) FROM instrument_adjusted_prices"
        ).fetchone()[0] == 2
        assert sample.execute("SELECT COUNT(*) FROM instrument_adjusted_price_downloads").fetchone()[0] == 2
        assert sample.execute("SELECT COUNT(*) FROM market_index_daily").fetchone()[0] == 4
        assert {r[0] for r in sample.execute("SELECT index_code FROM market_indices")} == {
            "32097828799138957", "43685683301327984"
        }
        extract_info = {k: json.loads(v) for k, v in sample.execute("SELECT key,value FROM extract_info")}
        assert extract_info["selected_eligible_ordinary_equity_count"] == 2
        assert extract_info["market_counts"] == {"IFB": 1, "TSE": 1}
        assert sample.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        sample.close()
