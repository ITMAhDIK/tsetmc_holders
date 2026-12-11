import datetime as dt
import shutil
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import database.migrations as migrations
from database.sqlite import DatabaseConnection, connect
from providers.tsetmc import parser
from providers.tsetmc.models import ParseError
from utils.numbers import loads_decimal

FIX = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ migration
def _db_snapshot(path):
    with sqlite3.connect(path) as conn:
        schema = conn.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        rows = {name: conn.execute(f' SELECT * FROM "{name}"').fetchall() for name in tables}
        return conn.execute("PRAGMA user_version").fetchone()[0], schema, rows


def test_v1_database_is_backed_up_archived_and_migrated_without_losing_rows(tmp_path):
    db = tmp_path / "old.sqlite"
    shutil.copy(FIX / "v1_sample.sqlite", db)
    before_snapshot = _db_snapshot(db)
    tables = ("shareholder_holdings", "corporate_actions", "shareholders", "http_cache", "fetch_log", "companies",
              "trading_days", "validation_issues")
    before = {t: len(before_snapshot[2][t]) for t in tables}
    assert before_snapshot[0] == 1

    conn = connect(db)
    rep = conn.last_migration
    assert rep["from"] == 1 and rep["to"] == 6 and rep["backup"] and Path(rep["backup"]).exists()
    assert set(rep["archived"]) == {"shareholder_holdings_v1_archive", "corporate_actions_v1_archive"}
    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    assert before == after                                       # nothing deleted
    assert conn.execute("SELECT COUNT(*) FROM shareholder_holdings_v1_archive").fetchone()[0] == before["shareholder_holdings"]
    assert _db_snapshot(rep["backup"]) == before_snapshot        # backup is the exact pre-migration schema and data
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shareholder_holdings)")}
    assert {"valuation_status", "change_calculation_status", "entry_status", "raw_source_id"} <= cols
    assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} >= {
        "source_observations", "shareholder_id_xref", "company_share_counts", "collection_coverage", "company_daily", "reconciliation_items",
        "instrument_adjusted_price_batches", "instrument_adjusted_price_batch_state"}
    conn.close()

    for _ in range(2):
        reopened = connect(db)
        assert reopened.last_migration["from"] == 6 and reopened.last_migration["to"] == 6
        assert reopened.last_migration["backup"] is None
        assert reopened.execute("PRAGMA user_version").fetchone()[0] == 6
        reopened.close()


def test_fresh_database_needs_no_backup(tmp_path):
    conn = connect(tmp_path / "new.sqlite")
    assert conn.last_migration["from"] == 0 and conn.last_migration["to"] == 6
    assert conn.last_migration["backup"] is None and conn.execute("PRAGMA user_version").fetchone()[0] == 6
    conn.close()


def test_existing_user_tables_without_companies_are_backed_up_before_schema_changes(tmp_path):
    db = tmp_path / "legacy_only.sqlite"
    with sqlite3.connect(db) as raw:
        raw.execute("CREATE TABLE legacy_rows (id INTEGER PRIMARY KEY, value TEXT)")
        raw.execute("INSERT INTO legacy_rows VALUES (1, 'preserve me')")
        raw.execute("PRAGMA user_version=1")
    before = _db_snapshot(db)

    conn = connect(db)
    rep = conn.last_migration
    assert rep["from"] == 1 and rep["to"] == 6
    assert rep["backup"] and _db_snapshot(rep["backup"]) == before
    assert conn.execute("SELECT value FROM legacy_rows WHERE id=1").fetchone()[0] == "preserve me"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    conn.close()


def test_failed_migration_closes_connection_and_can_be_retried(tmp_path, monkeypatch):
    db = tmp_path / "retry.sqlite"
    shutil.copy(FIX / "v1_sample.sqlite", db)
    before = _db_snapshot(db)
    original_script = migrations.V2_TABLES
    monkeypatch.setattr(migrations, "V2_TABLES", original_script +
                        "\nCREATE TABLE stage1_partial_probe (value TEXT);\nCREATE TABLE stage1_broken (")

    closed = []
    original_close = DatabaseConnection.close
    def tracked_close(conn):
        closed.append(True)
        return original_close(conn)
    monkeypatch.setattr(DatabaseConnection, "close", tracked_close)

    with pytest.raises(sqlite3.OperationalError):
        connect(db)
    assert closed, "connect must close its SQLite handle on startup/migration failure"
    failed_state = _db_snapshot(db)
    assert failed_state[0] == 1
    original_company_width = len(before[2]["companies"][0])
    assert [r[:original_company_width] for r in failed_state[2]["companies"]] == before[2]["companies"]
    assert "stage1_partial_probe" in failed_state[2]  # executescript left a committed prefix; migration is not atomic

    first_backup = next((tmp_path / "backups").glob("retry.v1.*.sqlite"))
    assert _db_snapshot(first_backup) == before
    monkeypatch.setattr(migrations, "V2_TABLES", original_script)

    conn = connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == len(before[2]["companies"])
    conn.close()
    assert _db_snapshot(first_backup) == before  # retry did not overwrite the original backup
    assert len(list((tmp_path / "backups").glob("retry.v1.*.sqlite"))) >= 2


def test_composite_uniqueness_prevents_duplicate_observations(tmp_path):
    from database.repository import Repository
    repo = Repository(connect(tmp_path / "u.sqlite"))
    o = dict(ins_code="1", endpoint="shareholder_history", source_url="u", row_date="2020-01-01", id_scheme="share_id", source_id=7, shares=5)
    assert repo.add_observation(o) == "inserted" and repo.add_observation(o) == "duplicate"
    assert repo.add_observation({**o, "shares": 6}) == "conflict"
    assert len(repo.get_observations("1")) == 1
    with pytest.raises(sqlite3.IntegrityError):
        repo.conn.execute("INSERT INTO source_observations(ins_code,endpoint,source_url,row_date,id_scheme,source_id,shares) VALUES ('1','shareholder_history','u','2020-01-01','share_id',7,9)")


# ------------------------------------------------------------------ parsers for the new endpoints
def J(s):
    return loads_decimal(s)


def test_instrument_info_gives_issued_shares_while_identity_is_always_zero():
    ident = parser.parse_identity(J('{"instrumentIdentity":{"insCode":"0","lVal18AFC":"فملی","cIsin":"IRO1MSMI0001","zTitad":0.0}}'))
    assert ident.total_shares in (None, 0)                       # the field the first version read
    info = parser.parse_instrument_info(J('{"instrumentInfo":{"insCode":"35425587644337450","lVal18AFC":"فملی","cIsin":"IRO1MSMI0001","zTitad":1050000000000.0,"etfIssuedUnit":0.0,"etfUnitDeven":0,"nav":0.0}}'))
    assert info.issued_shares == 1_050_000_000_000 and info.etf_issued_units is None and info.etf_units_date is None
    etf = parser.parse_instrument_info(J('{"instrumentInfo":{"zTitad":0.0,"etfIssuedUnit":4500000000.0,"etfUnitDeven":20261010,"nav":12345.0}}'))
    assert etf.issued_shares is None and etf.etf_issued_units == 4_500_000_000 and etf.etf_units_date == dt.date(2026, 10, 10)
    with pytest.raises(ParseError):
        parser.parse_instrument_info(J('{"x":1}'))


def test_dated_issued_shares():
    ds = parser.parse_instrument_history(J('{"instrumentHistory":{"insCode":"0","cIsin":"IRT3FDKF0008","zTitad":100000000.0}}'))
    assert ds.issued_shares == 100_000_000
    assert parser.parse_instrument_history(J('{"instrumentHistory":{"zTitad":0.0}}')).issued_shares is None
    with pytest.raises(ParseError):
        parser.parse_instrument_history(J('{"instrument":{}}'))


def test_share_change_structure_is_diagnosed_not_assumed():
    assert parser.parse_share_changes(J('{"instrumentShareChange":[]}')).structure == "empty_list"
    assert parser.parse_share_changes(J('{"instrumentShareChange":null}')).structure == "null_wrapper"
    p = parser.parse_share_changes(J('{"instrumentShareChange":[{"insCode":"1","dEven":20250703,"numberOfShareOld":1000000.0,"numberOfShareNew":2500000.0}]}'))
    assert p.structure == "list" and p.items[0].old_shares == 1_000_000 and p.items[0].new_shares == 2_500_000
    for bad in ('{"foo":"bar"}', '{}', '{"a":[1],"b":[2]}', '"text"'):
        with pytest.raises(ParseError):                          # unknown structure != "zero events"
            parser.parse_share_changes(J(bad))


def test_holder_row_reads_id_fields_case_insensitively_and_reports_unknown_ids():
    r = parser.parse_holders_last(J('{"shareHolder":[{"ShareHolderID":0,"shareholdershareid":937088,"ShareHolderName":"x","dEven":0,"numberOfShares":5.0,"perOfShares":1.0,"change":1,"changeAmount":0.0,"holderCode":777}]}')).items[0]
    assert r.share_id == 937088 and r.holder_id == 0 and r.name == "x" and r.extra_ids == {"holderCode": 777}


def test_fund_detail_zero_investor_counts_mean_not_provided():
    fd = parser.parse_fund_detail(J('{"fund":{"regNo":11341,"units":1000000.0,"retInvNo":0,"insInvNo":0,"recordDate":"2026-10-10T00:00:00","initiationDate":"2025-08-30T00:00:00","stats":[{"recordDate":"2026-10-09T00:00:00","navSub":10100.0,"navRed":9900.0,"navStat":10000.0,"netAsset":10000000000.0}]}}'))
    assert fd.retail_investors is None and fd.institutional_investors is None            # 0 is never reported as a count
    assert fd.initiation_date == dt.date(2025, 8, 30) and fd.stats[0].net_asset == Decimal("10000000000.0")


def test_legacy_trade_history_rows():
    p = parser.parse_legacy_trade_history("20250830@10000.00@10000.00@10000.00@10000.00@10000.00@10000.00@0.00@0@0;20250831@10100.00@9900.00@10050.00@10040.00@10000.00@10000.00@5.00@100@3;bad;")
    assert [x.date for x in p.items] == [dt.date(2025, 8, 30), dt.date(2025, 8, 31)] and p.items[1].trades == 3 and len(p.bad) == 1


def test_infer_events_from_real_zargar_observations_is_flagged_unverified():
    import json
    sys.path.insert(0, str(ROOT / "tools"))
    from import_workbook import infer_events
    fx = json.loads((FIX / "zargar_real_observations.json").read_text(encoding="utf-8"))
    obs = [dict(row_date=d, shares=s, percent=p) for _, _, d, s, p in fx["obs"]]
    ev = infer_events(obs)
    assert [e["effective_date"] for e in ev] == ["2025-09-03", "2025-12-02", "2026-07-15"]
    assert all(e["verification_status"] == "inferred_from_reported_percent_unverified" for e in ev)
    assert abs(ev[0]["new_total_shares"] - 1e9) / 1e9 < 0.001 and abs(ev[2]["new_total_shares"] - 4.5e9) / 4.5e9 < 0.001


# ------------------------------------------------------------------ existing commands keep working
def test_cli_help_and_required_arguments():
    # Stage 42: the child must run under UTF-8.  Without PYTHONUTF8,
    # a Windows console defaulting to cp1252 makes argparse crash
    # with UnicodeEncodeError on the Persian help text (returncode 1),
    # even though --help itself is correct -- the sibling test below
    # already knew this and passed PYTHONUTF8=1.  Copying os.environ
    # (rather than replacing it, as the sibling does) keeps PATH and
    # SystemRoot intact while fixing only the encoding.
    import os
    env = {**os.environ, "PYTHONUTF8": "1"}
    # Both ends must agree on UTF-8: PYTHONUTF8 makes the CHILD
    # encode its Persian help text as UTF-8, and encoding="utf-8"
    # makes the PARENT decode it as UTF-8.  With only the first half,
    # the parent still decoded with its own cp1252 locale, the reader
    # thread raised UnicodeDecodeError, and out.stdout came back None.
    out = subprocess.run([sys.executable, str(ROOT / "main.py"), "--help"], capture_output=True, text=True,
                         encoding="utf-8", cwd=ROOT, env=env)
    assert out.returncode == 0
    for flag in ("--symbol", "--all", "--from-date", "--to-date", "--force-refresh", "--export-only", "--price-field",
                 "--snapshot-mode", "--snapshot-step", "--history-days", "--sources", "--proxy", "--min-interval",
                 "--total-shares-mode", "--fund-reg-no", "--probe-record-ids", "--rebuild-analytics"):
        assert flag in out.stdout
    assert "{none,sparse,full}" in out.stdout
    bad = subprocess.run([sys.executable, str(ROOT / "main.py")], capture_output=True, text=True,
                         encoding="utf-8", cwd=ROOT, env=env)
    # Equities modes (2026-11-02): the mode set grew, so the required-argument
    # message lists the new modes too; the contract (bare invocation fails
    # with exit 2 and a clear message) is unchanged.
    assert bad.returncode == 2 and "one of --symbol, --all, --discover-equities" in bad.stderr


def test_cli_export_only_from_a_completed_database(tmp_path):
    import httpx
    from collectors.pipeline import Pipeline
    from database.repository import Repository
    from providers.tsetmc.client import TsetmcClient
    from tests.conftest import FakeTsetmc, make_cfg
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    c = TsetmcClient(cfg, repo, transport=httpx.MockTransport(FakeTsetmc().handler), sleep=lambda s: None)
    Pipeline(cfg, repo, c).process("تست")
    c.close()
    repo.conn.close()
    out = subprocess.run([sys.executable, str(ROOT / "main.py"), "--symbol", "تست", "--export-only", "--db", str(cfg.db_path),
                          "--output-dir", str(tmp_path / "xl")], capture_output=True, text=True, cwd=ROOT,
                         env={"PYTHONUTF8": "1", "PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    assert list((tmp_path / "xl").glob("*.xlsx"))
