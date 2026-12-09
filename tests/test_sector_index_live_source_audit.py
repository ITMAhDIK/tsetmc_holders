from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from tools.sector_index_live_source_audit import audit_database


def _source(path: Path) -> None:
    con=sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE companies (
        ins_code TEXT PRIMARY KEY, symbol TEXT, name TEXT, cisin TEXT,
        total_shares_current INTEGER
    );
    CREATE TABLE equity_universe (
        ins_code TEXT PRIMARY KEY, symbol TEXT, name TEXT, cisin TEXT,
        market TEXT, kind TEXT, decision TEXT, classification_reason TEXT
    );
    CREATE TABLE trading_days (
        ins_code TEXT, date TEXT, p_closing NUMERIC, trades_count INTEGER,
        volume INTEGER, value INTEGER, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE company_share_counts (
        ins_code TEXT, date TEXT, total_shares INTEGER, basis TEXT,
        data_available INTEGER, source_url TEXT, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE instrument_classifications (
        ins_code TEXT PRIMARY KEY, c_sec_val TEXT, l_sec_val TEXT,
        c_so_sec_val TEXT, l_so_sec_val TEXT, source_endpoint TEXT,
        source_url TEXT, retrieved_at TEXT
    );
    """)
    con.execute("INSERT INTO companies VALUES (?,?,?,?,?)",
                ("1234567890123456","نماد","شرکت آزمون","IR123",1000))
    con.execute("INSERT INTO equity_universe VALUES (?,?,?,?,?,?,?,?)",
                ("1234567890123456","نماد","شرکت آزمون","IR123","TSE","ordinary_equity",
                 "eligible","eligible by policy"))
    con.execute("INSERT INTO trading_days VALUES (?,?,?,?,?,?)",
                ("1234567890123456","2026-12-01",125.5,10,1000,125000))
    con.execute("INSERT INTO company_share_counts VALUES (?,?,?,?,?,?)",
                ("1234567890123456","2026-12-01",1000,"dated_instrument_history",1,"https://source/shares"))
    con.execute("INSERT INTO instrument_classifications VALUES (?,?,?,?,?,?,?,?)",
                ("1234567890123456","10","گروه آزمون","101","زیرگروه آزمون",
                 "Instrument/GetInstrumentIdentity","https://source/identity","2026-12-01T00:00:00Z"))
    con.commit()
    con.close()


def test_readonly_audit_reports_schema_coverage_and_reference_reconciliation(tmp_path):
    database=tmp_path/"source.sqlite"
    _source(database)
    before=hashlib.sha256(database.read_bytes()).hexdigest()
    reference=tmp_path/"reference.json"
    reference.write_text(json.dumps({
        "instruments":{"1234567890123456":{"symbol":"نماد"},"9999999999999999":{"symbol":"اضافی"}}
    }),encoding="utf-8")

    report=audit_database(database,reference_args=[f"base={reference}"])

    after=hashlib.sha256(database.read_bytes()).hexdigest()
    assert report["read_only"] is True
    assert report["sqlite"]["journal_mode"] in {"delete","wal"}
    assert report["universe"]["universe_row_count"]==1
    assert report["universe"]["eligible_ordinary_equity_count"]==1
    assert report["universe"]["classification"]["eligible_with_sector_code"]==1
    comparison=report["universe"]["reference_comparisons"][0]
    assert comparison["matched_count"]==1
    assert comparison["eligible_missing_from_reference_count"]==0
    assert comparison["reference_not_in_eligible_count"]==1
    assert report["tables"]["trading_days"]["distinct_instrument_count"]==1
    assert report["tables"]["trading_days"]["first_date"]=="2026-12-01"
    assert report["tables"]["trading_days"]["last_date"]=="2026-12-01"
    assert report["tables"]["company_share_counts"]["logical_key_index_covered"] is True
    assert report["integrity_checks"]["integrity_check"] is None
    assert before==after


def test_opt_in_integrity_checks_are_reported(tmp_path):
    database=tmp_path/"source.sqlite"
    _source(database)

    report=audit_database(database,include_quick_check=True,include_integrity_check=True)

    assert report["integrity_checks"]["quick_check"]==["ok"]
    assert report["integrity_checks"]["integrity_check"]==["ok"]
