from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sector_sample_extract", ROOT / "tools" / "extract_sector_sample_v5.py"
)
extract_tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(extract_tool)

INS_TSE = "11111111111111111"
INS_IFB = "22222222222222222"
INS_OTHER = "33333333333333333"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_snapshot(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version=6")
    con.executescript("""
    CREATE TABLE companies (
      ins_code TEXT PRIMARY KEY, symbol TEXT, symbol_normalized TEXT, name TEXT,
      cisin TEXT, total_shares_current INTEGER, source_url TEXT, retrieved_at TEXT,
      price_depth_note TEXT
    );
    CREATE TABLE equity_universe (
      ins_code TEXT PRIMARY KEY, symbol TEXT, symbol_normalized TEXT, name TEXT,
      cisin TEXT, market TEXT NOT NULL, kind TEXT NOT NULL, decision TEXT NOT NULL,
      exclusion_category TEXT, flow_title TEXT, cgr_val_cot TEXT, etf_issued_units INTEGER,
      nav NUMERIC, info_status TEXT, discovered_at TEXT, updated_at TEXT,
      flow INTEGER, cgr_val_cot_title TEXT, classification_reason TEXT
    );
    CREATE TABLE instrument_classifications (
      ins_code TEXT PRIMARY KEY, c_sec_val TEXT, l_sec_val TEXT, c_so_sec_val TEXT,
      l_so_sec_val TEXT, source_endpoint TEXT NOT NULL, source_url TEXT NOT NULL,
      raw_json TEXT, retrieved_at TEXT NOT NULL
    );
    CREATE TABLE instrument_classification_history (
      ins_code TEXT NOT NULL, observed_at TEXT NOT NULL, effective_from TEXT, effective_to TEXT,
      sector_code TEXT, sector_name TEXT, subsector_code TEXT, subsector_name TEXT,
      membership_basis TEXT NOT NULL, quality_status TEXT NOT NULL,
      source_endpoint TEXT NOT NULL, source_url TEXT NOT NULL, raw_json TEXT,
      observed_date TEXT, provider TEXT NOT NULL DEFAULT 'tsetmc',
      PRIMARY KEY(ins_code,observed_at)
    );
    CREATE TABLE trading_days (
      ins_code TEXT NOT NULL,date TEXT NOT NULL,jalali_date TEXT NOT NULL,is_trading_day INTEGER NOT NULL,
      p_closing NUMERIC,p_last NUMERIC,p_first NUMERIC,p_min NUMERIC,p_max NUMERIC,
      p_yesterday NUMERIC,trades_count INTEGER,volume NUMERIC,value NUMERIC,source_url TEXT,
      retrieved_at TEXT,PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE company_share_counts (
      ins_code TEXT NOT NULL,date TEXT NOT NULL,total_shares INTEGER,previous_total_shares INTEGER,
      total_shares_change INTEGER,basis TEXT NOT NULL,data_available INTEGER NOT NULL DEFAULT 1,
      effective_date TEXT,source TEXT,source_url TEXT,retrieved_at TEXT,note TEXT,
      PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE instrument_adjusted_prices (
      ins_code TEXT NOT NULL,date TEXT NOT NULL,open NUMERIC,high NUMERIC,low NUMERIC,
      close NUMERIC NOT NULL,volume INTEGER,provider TEXT NOT NULL,source_endpoint TEXT NOT NULL,
      source_url TEXT NOT NULL,raw_json TEXT,retrieved_at TEXT NOT NULL,
      PRIMARY KEY(ins_code,date,provider)
    );
    CREATE TABLE instrument_adjusted_price_batches (
      batch_id TEXT PRIMARY KEY,ins_code TEXT NOT NULL,provider TEXT NOT NULL,source_endpoint TEXT NOT NULL,
      source_url TEXT NOT NULL,retrieved_at TEXT NOT NULL,first_date TEXT,last_date TEXT,row_count INTEGER NOT NULL,
      content_sha256 TEXT NOT NULL,previous_batch_id TEXT,overlap_compared_rows INTEGER NOT NULL DEFAULT 0,
      overlap_changed_rows INTEGER NOT NULL DEFAULT 0,history_revision_detected INTEGER NOT NULL DEFAULT 0,
      semantics_status TEXT NOT NULL,snapshot_status TEXT NOT NULL
    );
    CREATE TABLE instrument_adjusted_price_batch_state (
      ins_code TEXT NOT NULL,provider TEXT NOT NULL,active_batch_id TEXT NOT NULL,updated_at TEXT NOT NULL,
      PRIMARY KEY(ins_code,provider)
    );
    CREATE TABLE market_indices (
      index_code TEXT PRIMARY KEY,market TEXT NOT NULL,index_name TEXT NOT NULL,index_kind TEXT NOT NULL,
      provider TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,source_url TEXT,retrieved_at TEXT
    );
    CREATE TABLE market_index_daily (
      index_code TEXT NOT NULL,date TEXT NOT NULL,index_close NUMERIC NOT NULL,index_low NUMERIC,index_high NUMERIC,
      provider TEXT NOT NULL,source_endpoint TEXT NOT NULL,source_url TEXT NOT NULL,raw_json TEXT,
      retrieved_at TEXT NOT NULL,quality_status TEXT NOT NULL DEFAULT 'observed',
      PRIMARY KEY(index_code,date,provider)
    );

    CREATE TABLE group_rotation_daily (
      group_level TEXT NOT NULL,group_code TEXT NOT NULL,date TEXT NOT NULL,
      rank INTEGER,quality_status TEXT,PRIMARY KEY(group_level,group_code,date)
    );
    """)
    companies = [
      (INS_TSE,"TSE27","TSE27","تسه","IR-TSE",1000,None,None,None),
      (INS_IFB,"IFB27","IFB27","فرابورس","IR-IFB",2000,None,None,None),
      (INS_OTHER,"OTHER","OTHER","گروه دیگر","IR-OTHER",3000,None,None,None),
    ]
    con.executemany("INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?)", companies)
    universe = [
      (INS_TSE,"TSE27","TSE27","تسه","IR-TSE","TSE","ordinary_equity","eligible",None,"تابلوی اصلی",None,None,None,"ok",None,None,None,None,None),
      (INS_IFB,"IFB27","IFB27","فرابورس","IR-IFB","IFB","ordinary_equity","eligible",None,"فرابورس",None,None,None,"ok",None,None,None,None,None),
      (INS_OTHER,"OTHER","OTHER","گروه دیگر","IR-OTHER","TSE","ordinary_equity","eligible",None,"تابلوی اصلی",None,None,None,"ok",None,None,None,None,None),
    ]
    con.executemany("INSERT INTO equity_universe VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", universe)
    for ins,sector,name,market in [
      (INS_TSE,"27","فلزات اساسی","TSE"),(INS_IFB,"27","فلزات اساسی","IFB"),
      (INS_OTHER,"28","محصولات غذایی","TSE")
    ]:
      con.execute(
        "INSERT INTO instrument_classifications VALUES (?,?,?,?,?,?,?,?,?)",
        (ins,sector,name,None,None,"Instrument/GetInstrumentIdentity","fixture://classification","{}", "2026-12-10T10:00:00Z"),
      )
      con.execute(
        """INSERT INTO instrument_classification_history(
           ins_code,observed_at,effective_from,effective_to,sector_code,sector_name,
           subsector_code,subsector_name,membership_basis,quality_status,source_endpoint,
           source_url,raw_json,observed_date,provider)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ins,"2025-01-02T10:00:00Z",None,None,sector,name,None,None,"first_observed",
         "snapshot_only","Symbol.php","fixture://history",'{"raw":true}',"2025-01-02","brsapi"),
      )
    con.execute(
      """INSERT INTO trading_days VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (INS_TSE,"2026-12-01","1405-09-10",1,100,100,100,99,101,99,10,1000,100000,"fixture://price","2026-12-01T10:00:00Z"),
    )
    con.execute(
      """INSERT INTO instrument_adjusted_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
      (INS_TSE,"2026-12-01",1000,1000,1000,1000,100,"brsapi_candlestick_type_3",
       "Candlestick.php?type=3","fixture://adjusted",'{"raw":1}',"2026-12-01T10:00:00Z"),
    )
    con.execute(
      """INSERT INTO instrument_adjusted_price_batches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      ("batch-1",INS_TSE,"brsapi_candlestick_type_3","Candlestick.php?type=3","fixture://adjusted",
       "2026-12-01T10:00:00Z","2026-12-01","2026-12-01",1,"abc",None,0,0,0,
       "vendor_type3_components_unverified","single_response_snapshot_history_completeness_unverified"),
    )
    con.execute(
      "INSERT INTO instrument_adjusted_price_batch_state VALUES (?,?,?,?)",
      (INS_TSE,"brsapi_candlestick_type_3","batch-1","2026-12-01T10:00:00Z"),
    )
    con.executemany("INSERT INTO group_rotation_daily VALUES (?,?,?,?,?)", [
      ("sector","27","2026-12-01",1,"partial"),
      ("sector","28","2026-12-01",2,"partial"),
    ])
    for code,market,name in [
      ("32097828799138957","TSE","شاخص کل بورس"),
      ("43685683301327984","IFB","شاخص کل فرابورس"),
    ]:
      con.execute("INSERT INTO market_indices VALUES (?,?,?,?,?,?,?,?)",
        (code,market,name,"broad_market","tsetmc",1,"fixture://index","2026-12-01T10:00:00Z"))
      con.execute("INSERT INTO market_index_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (code,"2026-12-01",1000,990,1010,"tsetmc","Index/GetIndexB2History","fixture://index",'{"raw":true}',
         "2026-12-01T10:00:00Z","observed"))
    con.execute("INSERT INTO market_indices VALUES (?,?,?,?,?,?,?,?)",
      ("999999","OTHER","Other index","sector","tsetmc",1,None,None))
    con.commit()
    con.close()


def test_extracts_complete_mixed_market_group_and_preserves_source(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    before = _sha(source)
    output = tmp_path / "group-27.sqlite"

    result = extract_tool.extract_sector_sample(source, output, sector_codes=["27"])

    assert _sha(source) == before
    assert result["selected_instrument_count"] == 2
    assert {row["market"] for row in result["selected_market_counts"]} == {"TSE", "IFB"}
    assert result["integrity_check"] == "ok"

    with sqlite3.connect(output) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 6
        assert {r[0] for r in con.execute("SELECT ins_code FROM equity_universe")} == {INS_TSE, INS_IFB}
        assert con.execute("SELECT COUNT(*) FROM instrument_classification_history").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM instrument_adjusted_prices").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM instrument_adjusted_price_batches").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM group_rotation_daily").fetchone()[0] == 1
        assert con.execute("SELECT group_code FROM group_rotation_daily").fetchone()[0] == "27"
        assert {r[0] for r in con.execute("SELECT index_code FROM market_index_daily")} == {
            "32097828799138957","43685683301327984"
        }
        raw = con.execute("SELECT raw_json FROM instrument_classification_history LIMIT 1").fetchone()[0]
        assert raw == "{}"
        info = dict(con.execute("SELECT key,value FROM extract_info"))
        assert json.loads(info["selected_instrument_count"]) == 2
        assert json.loads(info["selected_market_counts"])


def test_extract_refuses_to_overwrite_and_requires_selector(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    output = tmp_path / "sample.sqlite"
    output.write_bytes(b"preserve")
    with pytest.raises(FileExistsError):
        extract_tool.extract_sector_sample(source, output, sector_codes=["27"])
    with pytest.raises(extract_tool.ExtractError, match="supply at least one"):
        extract_tool.extract_sector_sample(source, tmp_path / "none.sqlite")
    assert output.read_bytes() == b"preserve"
