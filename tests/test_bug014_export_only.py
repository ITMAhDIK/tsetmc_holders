"""Regression tests for BUG-014: ``--export-only`` must never create,
migrate, or modify the SQLite database.

Root cause (Stage 16 audit, confirmed): ``main()`` called the writable
``connect()`` before the export-only branch.  That function creates
parent directories and missing files, sets WAL mode, runs base schema
DDL and, for a v1 database, takes a backup, archives holdings /
corporate actions, adds v2 tables and columns, and sets
``user_version=2`` — all before any symbol lookup, so even a failed
export (unknown or ambiguous symbol) mutated the database.

Fix: export-only now opens the existing file with
``connect_readonly()`` (SQLite URI ``mode=ro`` plus per-connection
``query_only``), never creates directories or files, never runs DDL /
migrations / commits, and always closes the connection.  It also
logs to stdout only, not to the project log file, so the only
intended file write of the command is the Excel workbook itself.
A missing file or an incompatible (v1) schema is a clear nonzero
failure, not a silent migration.

All databases live under tmp_path (which on the Windows test machine
already contains a space, ``All Digital``, so the URI handling for
paths with spaces is exercised by every subprocess test here).  No
test touches ``E:\\tsetmc_holdings\\data`` or any production path.
"""
from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from collectors.pipeline import Pipeline
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from tests.conftest import ROOT, FakeTsetmc, make_cfg

ENV = {"PYTHONUTF8": "1", "PATH": "/usr/bin:/bin"}


def _run_export(db_path: Path, out_dir: Path, symbol: str = "تست"):
    return subprocess.run([sys.executable, str(ROOT / "main.py"), "--symbol", symbol, "--export-only",
                           "--db", str(db_path), "--output-dir", str(out_dir)],
                          capture_output=True, text=True, cwd=ROOT, env=ENV)


def _snapshot(db_path: Path):
    parent = db_path.parent
    files = {}
    for p in sorted(parent.iterdir()):
        if p.is_file():
            files[p.name] = (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
    conn = sqlite3.connect(str(db_path))
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        schema = sorted(r[0] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"))
    finally:
        conn.close()
    return files, version, schema


def _assert_db_unchanged(before_files, after_files, before_version, after_version,
                         before_schema, after_schema, db_name: str):
    """Main-file, version and schema must be identical.  WAL sidecars
    are the one documented exception: a read-only connection to a WAL
    database creates a -shm index (32,768 bytes) and an empty -wal
    (0 bytes) that it cannot delete on close, because deletion is a
    write.  They contain no data (the wal is empty) and are removed
    by the next clean writable close; they are not a backup, a
    migration, or a change to the database content.  Any other new or
    changed file is a failure."""
    assert after_files[db_name] == before_files[db_name]
    assert after_version == before_version
    assert after_schema == before_schema
    extra = {k: v for k, v in after_files.items() if k not in before_files}
    allowed = {f"{db_name}-shm": (32768,), f"{db_name}-wal": (0,)}
    for name, (size, _hash) in extra.items():
        assert name in allowed, f"unexpected new file {name}"
        assert size == allowed[name][0], f"unexpected sidecar size for {name}: {size}"
    changed = {k for k in before_files if k in after_files and after_files[k] != before_files[k]}
    assert not changed, f"changed files: {changed}"


def _completed_db(tmp_path: Path):
    """A compatible v2 database built by the real pipeline (mocked transport)."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(FakeTsetmc().handler), sleep=lambda s: None)
    res = Pipeline(cfg, repo, client).process("تست")
    assert res.status == "completed", res.error
    client.close()
    repo.conn.close()
    # Model a genuine v2 schema for the read-only compatibility test.
    raw = sqlite3.connect(str(cfg.db_path))
    for table in ("instrument_classifications", "dividend_notices", "price_adjustment_observations"):
        raw.execute(f"DROP TABLE IF EXISTS {table}")
    raw.execute("PRAGMA user_version=2")
    raw.commit()
    raw.close()
    return cfg


def _v1_db(tmp_path: Path) -> Path:
    """A minimal v1 database: base companies table only, user_version=1,
    no v2 tables (notably no company_share_counts, and no v2 columns
    such as shareholders.raw_source_ids)."""
    db = tmp_path / "v1.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute("""CREATE TABLE companies (
        ins_code TEXT PRIMARY KEY, symbol TEXT NOT NULL, symbol_normalized TEXT,
        name TEXT, cisin TEXT, total_shares_current INTEGER, source_url TEXT,
        retrieved_at TEXT, price_depth_note TEXT)""")
    conn.execute("INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?)",
                 ("12345678901234567", "تست", "تست", "شرکت تست", "IRO1TEST0001",
                  1000000, "u", "2020-01-01T00:00:00Z", None))
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    return db


# ------------------------------------------------------- 1-3. v2 success, unchanged
def test_export_only_from_v2_leaves_database_unchanged(tmp_path):
    cfg = _completed_db(tmp_path)
    before_files, before_version, before_schema = _snapshot(cfg.db_path)
    assert before_version == 2
    out = _run_export(cfg.db_path, tmp_path / "xl")
    assert out.returncode == 0, out.stdout + out.stderr
    assert list((tmp_path / "xl").glob("*.xlsx"))
    after_files, after_version, after_schema = _snapshot(cfg.db_path)
    # Main file byte-identical, version and schema identical, no
    # backup, and no new file other than the documented empty WAL
    # sidecars (see _assert_db_unchanged).
    _assert_db_unchanged(before_files, after_files, before_version, after_version,
                         before_schema, after_schema, cfg.db_path.name)
    assert not (cfg.db_path.parent / "backups").exists()
    # The sidecars are transient: a subsequent clean writable close
    # removes them and the main file is still identical.
    conn = sqlite3.connect(str(cfg.db_path))
    conn.close()
    assert not (cfg.db_path.parent / f"{cfg.db_path.name}-shm").exists()
    assert not (cfg.db_path.parent / f"{cfg.db_path.name}-wal").exists()
    assert hashlib.sha256(cfg.db_path.read_bytes()).hexdigest() == before_files[cfg.db_path.name][1]


# ------------------------------------------------------- 4. missing database
def test_export_only_missing_database_fails_and_creates_nothing(tmp_path):
    missing = tmp_path / "does_not_exist" / "db.sqlite"
    out = _run_export(missing, tmp_path / "xl")
    assert out.returncode != 0
    assert "not found" in (out.stdout + out.stderr).lower() or "missing" in (out.stdout + out.stderr).lower()
    assert not missing.exists()
    assert not missing.parent.exists()


# ------------------------------------------------------- 5. v1 database
def test_export_only_v1_database_fails_and_remains_unchanged(tmp_path):
    db = _v1_db(tmp_path)
    before_files, before_version, before_schema = _snapshot(db)
    out = _run_export(db, tmp_path / "xl")
    assert out.returncode != 0
    assert "incompatible" in (out.stdout + out.stderr).lower()
    after_files, after_version, after_schema = _snapshot(db)
    _assert_db_unchanged(before_files, after_files, before_version, after_version,
                         before_schema, after_schema, db.name)
    assert after_version == 1
    assert not (tmp_path / "backups").exists()
    assert not list((tmp_path / "xl").glob("*.xlsx"))


# ------------------------------------------------------- 6. unknown / ambiguous symbols
def test_export_only_unknown_symbol_does_not_mutate(tmp_path):
    cfg = _completed_db(tmp_path)
    before_files, before_version, before_schema = _snapshot(cfg.db_path)
    out = _run_export(cfg.db_path, tmp_path / "xl", symbol="ناموجود")
    assert out.returncode != 0
    after_files, after_version, after_schema = _snapshot(cfg.db_path)
    _assert_db_unchanged(before_files, after_files, before_version, after_version,
                         before_schema, after_schema, cfg.db_path.name)


def test_export_only_ambiguous_symbol_does_not_mutate(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    repo.upsert_company(InstrumentRef("11111111111111111", "تست", "شرکت یک", "IRO1TEST0001"), "تست", "u")
    repo.upsert_company(InstrumentRef("22222222222222222", "تست", "شرکت دو", "IRO1TEST0002"), "تست", "u")
    repo.conn.close()
    before_files, before_version, before_schema = _snapshot(cfg.db_path)
    out = _run_export(cfg.db_path, tmp_path / "xl")
    assert out.returncode != 0
    assert "ambiguous" in (out.stdout + out.stderr).lower()
    after_files, after_version, after_schema = _snapshot(cfg.db_path)
    _assert_db_unchanged(before_files, after_files, before_version, after_version,
                         before_schema, after_schema, cfg.db_path.name)


# ------------------------------------------------------- 8. normal path unchanged
def test_writable_connect_still_migrates_v1(tmp_path):
    # The normal (non-export) path must keep its writable behaviour:
    # opening the same v1 fixture with connect() migrates it to the current schema v5.
    # This test exists to prove the export-only change did not alter
    # regular collection semantics.
    db = _v1_db(tmp_path)
    conn = connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6  # latest additive schema includes v6 analytics lineage
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "company_share_counts" in tables
    finally:
        conn.close()
