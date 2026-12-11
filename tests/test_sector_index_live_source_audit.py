from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from tools.sector_index_live_source_audit import audit_database, main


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
    CREATE TABLE instrument_return_daily (
        ins_code TEXT,date TEXT,methodology_version TEXT,total_return NUMERIC,
        quality_status TEXT,calculated_at TEXT
    );
    CREATE TABLE instrument_relative_strength_daily (
        ins_code TEXT,date TEXT,benchmark_id TEXT,benchmark_type TEXT,horizon_sessions INTEGER,
        methodology_version TEXT,relative_strength NUMERIC,quality_status TEXT
    );
    CREATE TABLE group_rotation_daily (
        group_level TEXT,group_code TEXT,date TEXT,horizon_sessions INTEGER,
        benchmark_id TEXT,methodology_version TEXT,rank INTEGER,quality_status TEXT
    );
    CREATE TABLE market_index_daily (
        index_code TEXT,date TEXT,index_close NUMERIC,provider TEXT,source_url TEXT,quality_status TEXT
    );
    CREATE TABLE corporate_actions (
        ins_code TEXT NOT NULL, date TEXT NOT NULL, event_date TEXT,
        effective_date TEXT, action_type TEXT NOT NULL, source_endpoint TEXT NOT NULL,
        old_total_shares INTEGER, new_total_shares INTEGER, ratio NUMERIC,
        source_url TEXT, verification_status TEXT,
        PRIMARY KEY(ins_code,date,action_type,source_endpoint)
    );
    CREATE TABLE source_observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ins_code TEXT NOT NULL,
        endpoint TEXT NOT NULL, source_url TEXT NOT NULL, row_date TEXT,
        id_scheme TEXT NOT NULL, source_id INTEGER NOT NULL, shares INTEGER,
        percent NUMERIC, change_amount NUMERIC, raw_json TEXT,
        UNIQUE(ins_code,endpoint,id_scheme,source_id,row_date)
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
    con.execute("INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("1234567890123456","2026-12-01","2026-12-02",None,"capital_increase",
                 "Instrument/GetInstrumentShareChange",1000,1100,1.1,"https://source/action","source_feed"))
    con.execute("INSERT INTO instrument_return_daily VALUES (?,?,?,?,?,?)",
                ("1234567890123456","2026-12-01","tr-v1",0.05,"observed","2026-12-01T00:00:00Z"))
    con.execute("INSERT INTO instrument_relative_strength_daily VALUES (?,?,?,?,?,?,?,?)",
                ("1234567890123456","2026-12-01","32097828799138957","official_price_index",21,"rs-v1",0.02,"partial"))
    con.execute("INSERT INTO group_rotation_daily VALUES (?,?,?,?,?,?,?,?)",
                ("sector","10","2026-12-01",21,"32097828799138957","rotation-v1",1,"partial"))
    con.execute("INSERT INTO market_index_daily VALUES (?,?,?,?,?,?)",
                ("32097828799138957","2026-12-01",1000,"tsetmc","https://source/index","observed"))
    con.execute("INSERT INTO source_observations (ins_code,endpoint,source_url,row_date,id_scheme,source_id,shares,percent) VALUES (?,?,?,?,?,?,?,?)",
                ("1234567890123456","holders","https://source/holders","2026-12-01","holder_id",1,100,1.0))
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
    assert report["tables"]["instrument_return_daily"]["row_count"] == 1
    assert report["tables"]["instrument_relative_strength_daily"]["row_count"] == 1
    assert report["tables"]["group_rotation_daily"]["row_count"] == 1
    assert report["tables"]["group_rotation_daily"]["invalid_ins_code_count"] is None
    assert report["tables"]["market_index_daily"]["invalid_ins_code_count"] is None
    assert report["tables"]["company_share_counts"]["logical_key_index_covered"] is True
    assert report["tables"]["corporate_actions"]["first_date"]=="2026-12-02"
    assert report["tables"]["corporate_actions"]["logical_key_index_covered"] is True
    assert report["tables"]["source_observations"]["logical_key_index_covered"] is True
    assert len(report["universe"]["price_coverage_by_eligible_instrument"]) == 1
    assert report["universe"]["price_coverage_by_eligible_instrument"][0]["ins_code"] == "1234567890123456"
    assert report["universe"]["current_group_register"][0]["group_code"] == "10"
    assert report["universe"]["current_group_register"][0]["eligible_instrument_count"] == 1
    assert report["universe"]["current_group_register"][0]["tse_instrument_count"] == 1
    assert report["universe"]["current_group_register"][0]["ifb_instrument_count"] == 0
    assert report["universe"]["issued_share_history"]["raw_company_share_counts_by_basis"][0]["basis"] == "dated_instrument_history"
    assert report["universe"]["corporate_action_evidence"]["corporate_actions_by_source_and_verification"][0]["source"] == "Instrument/GetInstrumentShareChange"
    assert report["integrity_checks"]["integrity_check"] is None
    assert before==after


def test_opt_in_integrity_checks_are_reported(tmp_path):
    database=tmp_path/"source.sqlite"
    _source(database)

    report=audit_database(database,include_quick_check=True,include_integrity_check=True)

    assert report["integrity_checks"]["quick_check"]==["ok"]
    assert report["integrity_checks"]["integrity_check"]==["ok"]



def test_cli_writes_json_and_markdown_without_overwriting(tmp_path):
    database = tmp_path / "source.sqlite"
    _source(database)
    json_path = tmp_path / "audit.json"
    md_path = tmp_path / "audit.md"

    result = main([
        "--database", str(database),
        "--reference", f"base={tmp_path / 'absent-reference.json'}",
        "--output", str(json_path),
        "--output-md", str(md_path),
    ])
    assert result == 1  # missing reference is correctly rejected

    reference = tmp_path / "reference.json"
    reference.write_text(json.dumps({"instruments": {"1234567890123456": {"symbol": "نماد"}}}), encoding="utf-8")
    result = main([
        "--database", str(database),
        "--reference", f"base={reference}",
        "--output", str(json_path),
        "--output-md", str(md_path),
    ])
    assert result == 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["read_only"] is True
    assert "# Read-only Sector Index Source Audit" in md_path.read_text(encoding="utf-8")

    result = main([
        "--database", str(database),
        "--output", str(json_path),
        "--output-md", str(tmp_path / "second.md"),
    ])
    assert result == 2  # existing report is rejected without an exception
