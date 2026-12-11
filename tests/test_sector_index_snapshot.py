from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from tools.create_sector_index_snapshot import SnapshotError, create_scoped_snapshot


def source_db(path: Path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
    CREATE TABLE companies (ins_code TEXT PRIMARY KEY, symbol TEXT, name TEXT, cisin TEXT);
    CREATE TABLE equity_universe (
        ins_code TEXT PRIMARY KEY, symbol TEXT, market TEXT, kind TEXT, decision TEXT,
        cgr_val_cot TEXT, flow INTEGER
    );
    CREATE TABLE trading_days (
        ins_code TEXT, date TEXT, jalali_date TEXT, is_trading_day INTEGER,
        p_closing NUMERIC, p_last NUMERIC, p_first NUMERIC, p_min NUMERIC, p_max NUMERIC,
        p_yesterday NUMERIC, trades_count INTEGER, volume NUMERIC, value NUMERIC,
        source_url TEXT, retrieved_at TEXT, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE company_share_counts (
        ins_code TEXT, date TEXT, total_shares INTEGER, previous_total_shares INTEGER,
        total_shares_change INTEGER, basis TEXT, data_available INTEGER, effective_date TEXT,
        source TEXT, source_url TEXT, retrieved_at TEXT, note TEXT, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE instrument_classifications (
        ins_code TEXT PRIMARY KEY, c_sec_val TEXT, l_sec_val TEXT,
        c_so_sec_val TEXT, l_so_sec_val TEXT, source_endpoint TEXT,
        source_url TEXT, raw_json TEXT, retrieved_at TEXT
    );
    CREATE TABLE data_gaps (
        id INTEGER PRIMARY KEY, ins_code TEXT, data_available INTEGER, reason TEXT
    );
    CREATE TABLE instrument_investor_flow_daily (
        ins_code TEXT, date TEXT, provider TEXT, net_individual_flow_value NUMERIC
    );
    CREATE TABLE instrument_return_daily (
        ins_code TEXT, date TEXT, methodology_version TEXT, total_return NUMERIC
    );
    CREATE TABLE instrument_relative_strength_daily (
        ins_code TEXT, date TEXT, benchmark_id TEXT, horizon_sessions INTEGER,
        methodology_version TEXT, relative_strength NUMERIC
    );
    CREATE TABLE group_rotation_daily (
        group_level TEXT, group_code TEXT, date TEXT, rank INTEGER, quality_status TEXT
    );
    """)
    conn.executemany(
        "INSERT INTO companies VALUES (?,?,?,?)",
        [("1234567890123456","نماد","شرکت","IR001"),
         ("9999999999999999","اختیار","اختیار خرید","IR999")],
    )
    conn.executemany(
        "INSERT INTO equity_universe VALUES (?,?,?,?,?,?,?)",
        [("1234567890123456","نماد","TSE","ordinary_equity","eligible","10",1),
         ("9999999999999999","اختیار","OTHER","call_option","excluded",None,5)],
    )
    conn.execute(
        "INSERT INTO instrument_classifications VALUES (?,?,?,?,?,?,?,?,?)",
        ("1234567890123456","10","گروه","","","Instrument/GetInstrumentIdentity","https://source","{}","2026-12-01"),
    )
    conn.execute(
        "INSERT INTO trading_days VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("1234567890123456","2026-12-01","1405-09-10",1,100,100,100,99,101,98,1,100,10000,"url","now"),
    )
    conn.execute(
        "INSERT INTO company_share_counts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("1234567890123456","2026-12-01",1000,None,None,"dated_instrument_history",1,None,"TSETMC","url","now",None),
    )
    conn.execute("INSERT INTO data_gaps VALUES (?,?,?,?)",(1,"1234567890123456",0,"gap"))
    conn.execute("INSERT INTO instrument_investor_flow_daily VALUES (?,?,?,?)",
                 ("1234567890123456","2026-12-01","brsapi",1000))
    conn.execute("INSERT INTO instrument_return_daily VALUES (?,?,?,?)",
                 ("1234567890123456","2026-12-01","tr-v1",0.05))
    conn.execute("INSERT INTO instrument_relative_strength_daily VALUES (?,?,?,?,?,?)",
                 ("1234567890123456","2026-12-01","32097828799138957",21,"rs-v1",0.02))
    conn.execute("INSERT INTO group_rotation_daily VALUES (?,?,?,?,?)",
                 ("sector","10","2026-12-01",1,"partial"))
    conn.commit()
    return conn


def test_scoped_snapshot_copies_only_required_universe_rows_and_keeps_source_readonly(tmp_path):
    source=tmp_path/"source.sqlite"
    destination=tmp_path/"snapshot.sqlite"
    source_connection=source_db(source)
    sidecars=[Path(str(source)+"-wal"),Path(str(source)+"-shm")]
    before_sizes={str(path):path.stat().st_size for path in [source,*sidecars]}
    before_durable_hashes={
        "database":hashlib.sha256(source.read_bytes()).hexdigest(),
        "wal":hashlib.sha256(sidecars[0].read_bytes()).hexdigest(),
    }

    report=create_scoped_snapshot(
        source,destination,minimum_free_bytes=1,
        max_read_seconds=30,max_wal_growth_bytes=64*1024*1024,
    )

    assert report["created"] is True
    assert report["snapshot_type"]=="scoped_eligible_ordinary_equity"
    assert report["eligible_ordinary_equity_count"]==1
    assert report["copied_rows_by_table"]["trading_days"]==1
    assert report["copied_rows_by_table"]["company_share_counts"]==1
    assert report["copied_rows_by_table"]["instrument_investor_flow_daily"]==1
    assert report["copied_rows_by_table"]["instrument_return_daily"]==1
    assert report["copied_rows_by_table"]["instrument_relative_strength_daily"]==1
    assert report["copied_rows_by_table"]["group_rotation_daily"]==1
    assert report["copied_rows_by_table"]["companies"]==2
    assert destination.stat().st_size < 256 * 1024
    with sqlite3.connect(destination) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM instrument_return_daily").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM instrument_relative_strength_daily").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM group_rotation_daily").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM equity_universe").fetchone()[0]==2
        assert conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]==2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0]=="delete"
        meta=dict(conn.execute("SELECT key,value FROM _sector_index_snapshot_meta"))
        assert len(meta["source_snapshot_id"])==64
        assert meta["snapshot_type"]=="scoped_eligible_ordinary_equity"
        assert meta["source_schema_sha256"]
    after_sizes={str(path):path.stat().st_size for path in [source,*sidecars]}
    assert after_sizes==before_sizes
    after_durable_hashes={
        "database":hashlib.sha256(source.read_bytes()).hexdigest(),
        "wal":hashlib.sha256(sidecars[0].read_bytes()).hexdigest(),
    }
    assert after_durable_hashes==before_durable_hashes
    source_connection.close()


def test_scoped_snapshot_refuses_existing_destination(tmp_path):
    source=tmp_path/"source.sqlite"
    destination=tmp_path/"existing.sqlite"
    source_connection=source_db(source)
    destination.write_text("keep")
    with pytest.raises(FileExistsError):
        create_scoped_snapshot(source,destination,minimum_free_bytes=1)
    assert destination.read_text()=="keep"
    source_connection.close()


def test_scoped_snapshot_refuses_source_without_readable_wal_sidecars(tmp_path):
    source=tmp_path/"source.sqlite"
    destination=tmp_path/"snapshot.sqlite"
    conn=sqlite3.connect(source)
    conn.executescript("""
    CREATE TABLE companies(ins_code TEXT PRIMARY KEY);
    CREATE TABLE equity_universe(ins_code TEXT PRIMARY KEY,decision TEXT,kind TEXT,market TEXT);
    CREATE TABLE trading_days(ins_code TEXT,date TEXT);
    CREATE TABLE company_share_counts(ins_code TEXT,date TEXT);
    INSERT INTO equity_universe VALUES ('1234567890123456','eligible','ordinary_equity','TSE');
    """)
    conn.commit()
    conn.close()
    with pytest.raises(SnapshotError,match="requires an existing readable sidecar"):
        create_scoped_snapshot(source,destination,minimum_free_bytes=1)
    assert not destination.exists()
