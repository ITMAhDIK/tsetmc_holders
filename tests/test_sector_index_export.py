from __future__ import annotations

import csv
import gzip
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from sector_index_export import ExportError, export_bundle, verify_bundle, _write_dataset


INS = "1234567890123456"


def make_snapshot(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version=6")
    con.executescript("""
    CREATE TABLE companies (
        ins_code TEXT PRIMARY KEY, symbol TEXT NOT NULL, symbol_normalized TEXT,
        name TEXT, cisin TEXT, total_shares_current INTEGER, source_url TEXT,
        retrieved_at TEXT, price_depth_note TEXT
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
    CREATE TABLE instrument_investor_flow_daily (
      ins_code TEXT NOT NULL,date TEXT NOT NULL,buy_count_individual INTEGER,buy_count_legal INTEGER,
      sell_count_individual INTEGER,sell_count_legal INTEGER,buy_volume_individual INTEGER,buy_volume_legal INTEGER,
      sell_volume_individual INTEGER,sell_volume_legal INTEGER,buy_value_individual NUMERIC,buy_value_legal NUMERIC,
      sell_value_individual NUMERIC,sell_value_legal NUMERIC,net_individual_flow_value NUMERIC,
      net_legal_flow_value NUMERIC,net_individual_flow_volume INTEGER,net_legal_flow_volume INTEGER,
      provider TEXT NOT NULL,source_endpoint TEXT NOT NULL,source_url TEXT NOT NULL,raw_json TEXT,retrieved_at TEXT NOT NULL,
      PRIMARY KEY(ins_code,date,provider)
    );
    CREATE TABLE instrument_return_daily (
      ins_code TEXT NOT NULL,date TEXT NOT NULL,methodology_version TEXT NOT NULL,
      price_close NUMERIC,previous_price_close NUMERIC,price_return NUMERIC,price_return_index NUMERIC,
      cash_dividend_per_share NUMERIC,dividend_event_count INTEGER NOT NULL DEFAULT 0,
      corporate_action_factor NUMERIC,total_return NUMERIC,total_return_index NUMERIC,
      quality_status TEXT NOT NULL,quality_notes TEXT,calculated_at TEXT NOT NULL,
      adjusted_close NUMERIC,total_return_source TEXT,
      PRIMARY KEY(ins_code,date,methodology_version)
    );
    CREATE TABLE instrument_relative_strength_daily (
      ins_code TEXT NOT NULL,date TEXT NOT NULL,benchmark_id TEXT NOT NULL,benchmark_type TEXT NOT NULL,
      horizon_sessions INTEGER NOT NULL,methodology_version TEXT NOT NULL,
      instrument_cumulative_return NUMERIC,benchmark_cumulative_return NUMERIC,relative_strength NUMERIC,
      relative_strength_rank INTEGER,observations_count INTEGER NOT NULL,quality_status TEXT NOT NULL,
      quality_notes TEXT,calculated_at TEXT NOT NULL,return_basis TEXT,
      PRIMARY KEY(ins_code,date,benchmark_id,horizon_sessions,methodology_version)
    );
    CREATE TABLE group_rotation_daily (
      group_level TEXT NOT NULL,group_code TEXT NOT NULL,date TEXT NOT NULL,horizon_sessions INTEGER NOT NULL,
      benchmark_id TEXT NOT NULL,methodology_version TEXT NOT NULL,group_name TEXT,relative_strength NUMERIC,
      rank INTEGER,rank_change INTEGER,constituents_expected INTEGER,constituents_with_data INTEGER,
      coverage_ratio NUMERIC,quality_status TEXT NOT NULL,quality_notes TEXT,calculated_at TEXT NOT NULL,
      group_total_return NUMERIC,cap_weighted_return NUMERIC,net_individual_flow_value NUMERIC,
      net_legal_flow_value NUMERIC,flow_coverage_ratio NUMERIC,advance_count INTEGER,decline_count INTEGER,
      flat_count INTEGER,rotation_state TEXT,
      PRIMARY KEY(group_level,group_code,date,horizon_sessions,benchmark_id,methodology_version)
    );
    CREATE TABLE trading_days (
        ins_code TEXT NOT NULL, date TEXT NOT NULL, jalali_date TEXT NOT NULL,
        is_trading_day INTEGER NOT NULL, p_closing NUMERIC, p_last NUMERIC,
        p_first NUMERIC, p_min NUMERIC, p_max NUMERIC, p_yesterday NUMERIC,
        trades_count INTEGER, volume NUMERIC, value NUMERIC, source_url TEXT,
        retrieved_at TEXT, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE company_share_counts (
        ins_code TEXT NOT NULL, date TEXT NOT NULL, total_shares INTEGER,
        previous_total_shares INTEGER, total_shares_change INTEGER, basis TEXT NOT NULL,
        data_available INTEGER NOT NULL DEFAULT 1, effective_date TEXT, source TEXT,
        source_url TEXT, retrieved_at TEXT, note TEXT, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE corporate_actions (
        ins_code TEXT NOT NULL, date TEXT NOT NULL, jalali_date TEXT,
        action_type TEXT NOT NULL, old_total_shares INTEGER, new_total_shares INTEGER,
        ratio NUMERIC, detail TEXT, source_endpoint TEXT NOT NULL, source_url TEXT,
        retrieved_at TEXT, event_date TEXT, effective_date TEXT,
        share_change_amount INTEGER, source TEXT, verification_status TEXT, notes TEXT,
        PRIMARY KEY(ins_code,date,action_type,source_endpoint)
    );
    CREATE TABLE price_adjustment_observations (
        ins_code TEXT NOT NULL, date TEXT NOT NULL, p_closing_adjusted NUMERIC,
        p_closing_not_adjusted NUMERIC, corporate_type_code TEXT, source_url TEXT NOT NULL,
        raw_json TEXT NOT NULL, retrieved_at TEXT NOT NULL, PRIMARY KEY(ins_code,date)
    );
    CREATE TABLE dividend_notices (
        ins_code TEXT NOT NULL, source_notice_id TEXT NOT NULL, title TEXT NOT NULL,
        announcement_date TEXT, assembly_date TEXT, ex_date TEXT, payment_date TEXT,
        dps NUMERIC, source_url TEXT NOT NULL, approval_status TEXT NOT NULL DEFAULT 'unverified',
        verification_status TEXT NOT NULL DEFAULT 'notice_discovered', revision_of TEXT,
        raw_json TEXT, retrieved_at TEXT NOT NULL, PRIMARY KEY(ins_code,source_notice_id)
    );
    CREATE TABLE data_gaps (
        id INTEGER PRIMARY KEY, ins_code TEXT NOT NULL, id_scheme TEXT, shareholder_id INTEGER,
        date_from TEXT, date_to TEXT, data_available INTEGER NOT NULL DEFAULT 0,
        reason TEXT NOT NULL, endpoint TEXT, created_at TEXT
    );
    CREATE TABLE collection_coverage (
        ins_code TEXT NOT NULL, endpoint TEXT NOT NULL, request_key TEXT NOT NULL,
        status TEXT NOT NULL, rows INTEGER, detail TEXT, updated_at TEXT,
        PRIMARY KEY(ins_code,endpoint,request_key)
    );
    """)
    con.execute(
        "INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?)",
        (INS, "نماد", "نماد", "شرکت آزمون", "IR123", 1000, "https://tsetmc.com/company", "2026-12-01T12:00:00Z", None),
    )
    con.execute(
        "INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?)",
        ("9999999999999999", "صندوق", "صندوق", "صندوق آزمون", "IR999", 5000, None, None, None),
    )
    con.execute(
        "INSERT INTO equity_universe VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"نماد","نماد","شرکت آزمون","IR123","TSE","ordinary_equity","eligible",None,
         "تابلوی اصلی","10",None,None,"ok","2026-12-01","2026-12-01",1,"تابلوی اصلی","verified ordinary share"),
    )
    con.execute(
        "INSERT INTO equity_universe VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("9999999999999999","صندوق","صندوق","صندوق آزمون","IR999","TSE","investment_fund","excluded",
         "investment_fund","تابلوی اصلی","10",None,None,"ok","2026-12-01","2026-12-01",1,"تابلوی اصلی","fund excluded"),
    )
    con.execute(
        "INSERT INTO instrument_classifications VALUES (?,?,?,?,?,?,?,?,?)",
        (INS,"10","گروه آزمون","101","زیرگروه آزمون","Instrument/GetInstrumentIdentity",
         "https://cdn.tsetmc.com/identity", "{}", "2026-12-01T00:00:00Z"),
    )
    con.execute(
        "INSERT INTO instrument_classification_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01T10:00:00Z",None,None,"10","گروه آزمون","101","زیرگروه آزمون",
         "first_observed","snapshot_only","Symbol.php","https://brsapi.example/symbol","{}", "2026-12-01","brsapi"),
    )
    con.execute(
        "INSERT INTO instrument_adjusted_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01",1000,1010,990,1005,100,"brsapi_candlestick_type_3",
         "Candlestick.php?type=3","https://brsapi.example/candles","{}", "2026-12-01T10:00:00Z"),
    )
    con.execute(
        "INSERT INTO instrument_adjusted_price_batches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("batch-1",INS,"brsapi_candlestick_type_3","Candlestick.php?type=3",
         "https://brsapi.example/candles","2026-12-01T10:00:00Z","2026-12-01","2026-12-01",1,
         "abc123",None,0,0,0,"vendor_type3_components_unverified",
         "single_response_snapshot_history_completeness_unverified"),
    )
    con.execute(
        "INSERT INTO instrument_adjusted_price_batch_state VALUES (?,?,?,?)",
        (INS,"brsapi_candlestick_type_3","batch-1","2026-12-01T10:00:00Z"),
    )
    for code,market,name in [
        ("32097828799138957","TSE","شاخص کل بورس"),
        ("43685683301327984","IFB","شاخص کل فرابورس"),
    ]:
        con.execute("INSERT INTO market_indices VALUES (?,?,?,?,?,?,?,?)",
            (code,market,name,"broad_market","tsetmc",1,"https://tsetmc.example/index","2026-12-01T10:00:00Z"))
        con.execute("INSERT INTO market_index_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (code,"2026-12-01",1000,990,1010,"tsetmc","Index/GetIndexB2History",
             "https://tsetmc.example/index", "{}", "2026-12-01T10:00:00Z","observed"))
    con.execute(
        "INSERT INTO instrument_investor_flow_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01",10,2,8,1,1000,500,900,400,100000,50000,90000,40000,
         10000,10000,100,100,"brsapi","History.php?type=1","https://brsapi.example/flow",
         "{}", "2026-12-01T10:00:00Z"),
    )
    con.execute(
        "INSERT INTO instrument_return_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01","tr-v1",100,99,0.0101,1.01,0,0,1,0.0101,1.01,
         "observed","no verified dividend adjustment", "2026-12-01T11:00:00Z",100,"brsapi_type3_proxy"),
    )
    con.execute(
        "INSERT INTO instrument_relative_strength_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01","32097828799138957","official_price_index",21,"rs-v1",
         0.10,0.08,0.0185,4,21,"partial","raw price vs official price index",
         "2026-12-01T11:00:00Z","raw_price_vs_official_index"),
    )
    con.execute(
        "INSERT INTO group_rotation_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sector","10","2026-12-01",21,"32097828799138957","rotation-v1","گروه آزمون",
         0.02,3,1,10,8,0.8,"partial","sample fixture","2026-12-01T11:00:00Z",
         0.03,0.04,1000,2000,0.7,5,3,0,"leading"),
    )
    con.execute(
        "INSERT INTO trading_days VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01","1405-09-10",1,125.5,126,124,123,127,120,10,1000,125000,
         "https://cdn.tsetmc.com/prices","2026-12-01T12:00:00Z"),
    )
    con.executemany(
        "INSERT INTO company_share_counts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (INS,"2026-12-01",1000,None,None,"dated_instrument_history",1,"2026-12-01",
             "TSETMC Instrument/GetInstrumentHistory","https://cdn.tsetmc.com/shares",
             "2026-12-01T12:00:00Z",None),
            (INS,"2026-12-02",1100,1000,100,"bracketed_equal_samples",1,None,
             "TSETMC Instrument/GetInstrumentHistory","https://cdn.tsetmc.com/shares",
             "2026-12-02T12:00:00Z","interpolated; not observed"),
            (INS,"2026-12-03",None,1100,None,"unavailable",0,None,
             "TSETMC Instrument/GetInstrumentHistory","https://cdn.tsetmc.com/shares",
             "2026-12-03T12:00:00Z","endpoint unavailable"),
        ],
    )
    con.execute(
        "INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01",None,"capital_increase",1000,1100,1.1,
         "the feed does not identify the economics","Instrument/GetInstrumentShareChange",
         "https://cdn.tsetmc.com/actions","2026-12-01T12:00:00Z","2026-12-01","2026-12-01",
         100,"TSETMC feed","source_feed","not certified"),
    )
    con.execute(
        "INSERT INTO price_adjustment_observations VALUES (?,?,?,?,?,?,?,?)",
        (INS,"2026-12-01",120,125,"3","https://cdn.tsetmc.com/adjustments","{}","2026-12-01T12:00:00Z"),
    )
    con.execute(
        "INSERT INTO dividend_notices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (INS,"notice-1","سود نقدی","2026-12-01",None,None,None,5,
         "https://codal.ir/report","unverified","notice_discovered",None,"{}","2026-12-01T12:00:00Z"),
    )
    con.execute(
        "INSERT INTO data_gaps VALUES (?,?,?,?,?,?,?,?,?,?)",
        (1,INS,None,None,"2026-12-02","2026-12-02",0,"not collected","instrument_history","2026-12-03T00:00:00Z"),
    )
    con.execute(
        "INSERT INTO collection_coverage VALUES (?,?,?,?,?,?,?)",
        (INS,"instrument_history","2026-12-03","failed",0,"connection timeout","2026-12-03T00:00:00Z"),
    )
    con.commit()
    con.close()


def read_gzip_csv(path: Path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_export_is_read_only_and_preserves_source_evidence(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    output = tmp_path / "bundle"

    result = export_bundle(source, output)

    after = hashlib.sha256(source.read_bytes()).hexdigest()
    assert before == after
    assert result["selected_eligible_ordinary_equity_count"] == 1
    assert verify_bundle(output)["valid"] is True

    universe_file = output / "universe" / "universe.csv.gz"
    universe = read_gzip_csv(universe_file)
    assert len(universe) == 2
    assert {row["instrument_type"] for row in universe} == {"ordinary_equity", "investment_fund"}

    share_file = next((output / "shares").glob("*.csv.gz"))
    shares = read_gzip_csv(share_file)
    assert [row["availability_status"] for row in shares] == [
        "observed", "bracketed_equal_samples", "unavailable"
    ]
    assert shares[1]["observation_basis"] == "bracketed_equal_samples"
    assert shares[1]["total_shares"] == "1100"

    asof_file = next((output / "shares_asof").glob("*.csv.gz"))
    asof = read_gzip_csv(asof_file)
    assert len(asof) == 1
    assert asof[0]["availability_status"] == "observed_asof"
    assert asof[0]["observation_date"] == "2026-12-01"
    assert asof[0]["age_trading_sessions"] == "0"
    assert asof[0]["observation_basis"] == "dated_instrument_history"

    action_file = output / "corporate_actions" / "corporate_actions.csv.gz"
    action = read_gzip_csv(action_file)[0]
    assert action["raw_event_type"] == "capital_increase"
    assert action["verification_status"] == "source_feed"
    assert action["source_category"] == "share_change_feed"

    adjustment_file = output / "price_adjustments" / "price_adjustments.csv.gz"
    assert len(read_gzip_csv(adjustment_file)) == 1

    classification_file = output / "classifications" / "classifications.csv.gz"
    classification = read_gzip_csv(classification_file)
    assert len(classification) == 1
    assert classification[0]["sector_code"] == "10"

    membership = read_gzip_csv(next((output / "membership_history").glob("*.csv.gz")))
    assert len(membership) == 1
    assert membership[0]["membership_basis"] == "first_observed"
    assert membership[0]["observed_date"] == "2026-12-01"

    adjusted = read_gzip_csv(next((output / "adjusted_prices").glob("*.csv.gz")))
    assert len(adjusted) == 1
    assert adjusted[0]["batch_id"] == "batch-1"
    assert adjusted[0]["snapshot_status"] == "single_response_snapshot_history_completeness_unverified"
    batches = read_gzip_csv(output / "adjusted_price_batches" / "adjusted_price_batches.csv.gz")
    assert len(batches) == 1 and batches[0]["is_active"] == "1"

    benchmark_catalog = read_gzip_csv(output / "benchmark_catalog" / "benchmark_catalog.csv.gz")
    assert {row["index_code"] for row in benchmark_catalog} == {
        "32097828799138957", "43685683301327984"
    }
    benchmark_rows = read_gzip_csv(next((output / "benchmarks").glob("*.csv.gz")))
    assert len(benchmark_rows) == 2

    flow = read_gzip_csv(next((output / "investor_flow").glob("*.csv.gz")))
    assert len(flow) == 1
    assert flow[0]["net_individual_flow_value"] == "10000"

    returns = read_gzip_csv(next((output / "instrument_returns").glob("*.csv.gz")))
    assert len(returns) == 1
    assert returns[0]["methodology_version"] == "tr-v1"
    assert returns[0]["total_return_source"] == "brsapi_type3_proxy"

    rs = read_gzip_csv(next((output / "instrument_relative_strength").glob("*.csv.gz")))
    assert len(rs) == 1
    assert rs[0]["benchmark_type"] == "official_price_index"
    assert rs[0]["return_basis"] == "raw_price_vs_official_index"

    rotation = read_gzip_csv(next((output / "group_rotation").glob("*.csv.gz")))
    assert len(rotation) == 1
    assert rotation[0]["rotation_state"] == "leading"
    assert rotation[0]["quality_status"] == "partial"

    unresolved_file = output / "unresolved_classification" / "unresolved_classification.csv.gz"
    assert read_gzip_csv(unresolved_file) == []

    dividend_file = output / "dividend_notices" / "dividend_notices.csv.gz"
    dividend = read_gzip_csv(dividend_file)[0]
    assert dividend["ex_date"] == ""
    assert dividend["verification_status"] == "notice_discovered"

    recon = json.loads((output / "quality" / "reconciliation.json").read_text(encoding="utf-8"))
    assert recon["benchmark_catalog_audit"]["status"] == "catalog_metadata_present_market_matches"
    assert recon["benchmark_catalog_audit"]["missing_catalog_codes"] == []
    assert recon["benchmark_catalog_audit"]["identity_and_return_methodology_status"] == "not_independently_verified_by_exporter"

    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["eligible_ordinary_equity_count"] == 1
    assert manifest["instrument_count"] == 2
    assert manifest["current_group_count"] == 1
    assert manifest["schema_version"] == 6
    assert manifest["contract_version"] == "1.2"
    assert manifest["unit_verification_status"] == "unverified"
    assert manifest["currency"] == "not independently verified by the source database; do not infer currency from this export"
    assert manifest["source_database"]["journal_mode"] in {"delete", "wal"}


def test_dry_run_does_not_create_output(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    output = tmp_path / "no-output"

    result = export_bundle(source, output, dry_run=True)

    assert result["dry_run"] is True
    assert not output.exists()


def test_date_bounds_and_incremental_bundle_rules(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    output = tmp_path / "bundle"

    export_bundle(source, output, start_date="2026-12-02", end_date="2026-12-03")
    share_file = next((output / "shares").glob("*.csv.gz"))
    shares = read_gzip_csv(share_file)
    assert [row["date_gregorian"] for row in shares] == ["2026-12-02", "2026-12-03"]

    with pytest.raises(ValueError, match="requires both"):
        export_bundle(source, tmp_path / "delta", incremental=True)
    with pytest.raises(ValueError, match="cannot be combined"):
        export_bundle(
            source, tmp_path / "delta", incremental=True,
            start_date="2026-12-01", end_date="2026-12-31",
            instrument_ids=[INS],
        )
    with pytest.raises(FileExistsError, match="immutable delta"):
        export_bundle(
            source, output, incremental=True,
            start_date="2026-12-01", end_date="2026-12-31",
        )


def test_checksum_corruption_is_rejected(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    output = tmp_path / "bundle"
    export_bundle(source, output)

    price_file = next((output / "prices").glob("*.csv.gz"))
    price_file.write_bytes(price_file.read_bytes() + b"x")
    with pytest.raises(ExportError, match="checksum"):
        verify_bundle(output)


def test_full_refresh_does_not_delete_preexisting_rollback_directory(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    output = tmp_path / "bundle"
    make_snapshot(output)
    previous = output.with_name(output.name + ".previous")
    previous.mkdir()
    sentinel = previous / "keep.txt"
    sentinel.write_text("preserve")

    with pytest.raises(FileExistsError, match="rollback directory"):
        export_bundle(source, output, full_refresh=True)

    assert sentinel.read_text() == "preserve"


def test_repeated_exports_are_byte_reproducible_with_fixed_source_date_epoch(tmp_path, monkeypatch):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1796846400")

    first = tmp_path / "bundle-a"
    second = tmp_path / "bundle-b"
    export_bundle(source, first)
    export_bundle(source, second)

    first_manifest = json.loads((first / "manifest.json").read_text(encoding="utf-8"))
    second_manifest = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
    assert first_manifest["export_created_at"] == second_manifest["export_created_at"]
    first_files = {p.relative_to(first).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in first.rglob("*") if p.is_file()}
    second_files = {p.relative_to(second).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in second.rglob("*") if p.is_file()}
    assert first_files == second_files



def test_export_supports_legacy_corporate_actions_schema_without_extended_columns(tmp_path):
    source = tmp_path / "legacy-actions.sqlite"
    make_snapshot(source)
    with sqlite3.connect(source) as con:
        con.execute("DROP TABLE corporate_actions")
        con.executescript("""
        CREATE TABLE corporate_actions (
            ins_code TEXT NOT NULL,
            date TEXT NOT NULL,
            jalali_date TEXT,
            action_type TEXT NOT NULL,
            old_total_shares INTEGER,
            new_total_shares INTEGER,
            ratio NUMERIC,
            detail TEXT,
            source_endpoint TEXT NOT NULL,
            source_url TEXT,
            retrieved_at TEXT,
            PRIMARY KEY(ins_code,date,action_type,source_endpoint)
        );
        """)
        con.execute(
            "INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (INS,"2026-12-01",None,"capital_increase",1000,1100,1.1,
             "legacy schema event","Instrument/GetInstrumentShareChange",
             "https://cdn.tsetmc.com/actions","2026-12-01T12:00:00Z"),
        )
        con.commit()

    output = tmp_path / "legacy-actions-bundle"
    export_bundle(
        source, output,
        start_date="2026-12-01", end_date="2026-12-31",
    )
    action_file = output / "corporate_actions" / "corporate_actions.csv.gz"
    action = read_gzip_csv(action_file)[0]
    assert action["date_gregorian"] == "2026-12-01"
    assert action["raw_event_type"] == "capital_increase"
    assert action["effective_date"] == ""
    assert action["event_date"] == ""
    assert action["verification_status"] == ""



def test_partitioned_export_rejects_nonchronological_months_instead_of_overwriting(tmp_path):
    rows = [
        ("A", "2026-01-05"),
        ("A", "2026-03-05"),
        ("B", "2026-02-05"),
    ]
    with pytest.raises(ExportError, match="chronologically"):
        _write_dataset(
            tmp_path, "membership_history",
            ["ins_code", "observed_date"], rows,
            partitioned=True, date_index=1,
        )
    january = tmp_path / "membership_history" / "membership_history_202601.csv.gz"
    assert january.is_file()
    assert len(read_gzip_csv(january)) == 1
    assert not (tmp_path / "membership_history" / "membership_history_202602.csv.gz").exists()



def test_membership_history_respects_requested_date_bounds(tmp_path):
    source = tmp_path / "snapshot.sqlite"
    make_snapshot(source)
    with sqlite3.connect(source) as con:
        con.execute(
            "INSERT INTO instrument_classification_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (INS,"2026-12-03T10:00:00Z",None,None,"10","گروه آزمون","101","زیرگروه آزمون",
             "first_observed","snapshot_only","Symbol.php","https://brsapi.example/symbol",
             "{}", "2026-12-03","brsapi"),
        )
    output = tmp_path / "bounded-bundle"
    export_bundle(source, output, start_date="2026-12-02", end_date="2026-12-03")
    membership = read_gzip_csv(next((output / "membership_history").glob("*.csv.gz")))
    assert len(membership) == 1
    assert membership[0]["observed_date"] == "2026-12-03"
