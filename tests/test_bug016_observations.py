"""Regression tests for BUG-016: observation deduplication and NULL dates.

Natural key (unchanged): (ins_code, endpoint, id_scheme, source_id,
row_date).  New contract for add_observation:

- no row -> 'inserted'
- same key, same shares, all substantive fields equivalent -> 'duplicate'
- same key, same shares, a substantive field differs -> 'updated',
  updated in place, still exactly one row
- same key, different shares -> 'conflict', old row untouched
- row_date None/empty -> 'invalid_date', nothing inserted

None/empty policy: an incoming None (or empty string) never overwrites
a stored non-None value and does not by itself make a row 'updated'.
retrieved_at alone never makes a row 'updated' (every live re-fetch
generates a new receipt timestamp); it is refreshed only when a row
is updated for a substantive field change.

All databases are tmp/in-memory, all data synthetic, no live requests.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from openpyxl import Workbook

from collectors.pipeline import build_from_observations
from collectors.shareholders import discover_holders
from database.repository import Repository
from database.sqlite import connect, connect_readonly
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE, IdentityService
from services.xref import merge_same_row_links
from tests.conftest import CISIN, INS, ROOT, make_cfg

sys.path.insert(0, str(ROOT / "tools"))
import import_workbook  # noqa: E402  (tools/ is a script directory, not a package)

INS2 = "12345678901234567"


def _repo(tmp_path):
    return Repository(connect(":memory:"))


def _obs(**kw):
    d = dict(ins_code=INS, endpoint="shareholder_history", source_url="u", request_ref="r",
             row_date="2019-11-17", id_scheme=SCHEME_SHARE, source_id=555001,
             name="شرکت تست", shares=1000, percent=5.0, change_code=1, change_amount=10,
             raw={"a": 1}, retrieved_at="2020-01-01T00:00:00Z")
    d.update(kw)
    return d


def test_insert_then_duplicate(tmp_path):
    repo = _repo(tmp_path)
    assert repo.add_observation(_obs()) == "inserted"
    assert repo.add_observation(_obs()) == "duplicate"
    assert len(repo.get_observations(INS)) == 1


def test_retrieved_at_alone_is_not_an_update(tmp_path):
    repo = _repo(tmp_path)
    assert repo.add_observation(_obs()) == "inserted"
    # Only the receipt timestamp differs; source data is identical.
    assert repo.add_observation(_obs(retrieved_at="2021-06-01T00:00:00Z")) == "duplicate"
    assert repo.get_observations(INS)[0]["retrieved_at"] == "2020-01-01T00:00:00Z"


def test_percent_change_updates_in_place(tmp_path):
    repo = _repo(tmp_path)
    repo.add_observation(_obs())
    assert repo.add_observation(_obs(percent=9.9, retrieved_at="2021-01-01T00:00:00Z")) == "updated"
    rows = repo.get_observations(INS)
    assert len(rows) == 1
    assert rows[0]["percent"] == 9.9
    assert rows[0]["shares"] == 1000
    assert rows[0]["retrieved_at"] == "2021-01-01T00:00:00Z"


def test_name_change_updates_and_none_preserves(tmp_path):
    repo = _repo(tmp_path)
    repo.add_observation(_obs())
    assert repo.add_observation(_obs(name="نام جدید")) == "updated"
    assert repo.get_observations(INS)[0]["name"] == "نام جدید"
    # A re-fetch with no name must not erase the stored name, and
    # with no other change it is a duplicate, not an update.
    assert repo.add_observation(_obs(name=None)) == "duplicate"
    assert repo.get_observations(INS)[0]["name"] == "نام جدید"


def test_change_code_and_amount_update(tmp_path):
    repo = _repo(tmp_path)
    repo.add_observation(_obs())
    assert repo.add_observation(_obs(change_code=2, change_amount=50)) == "updated"
    row = repo.get_observations(INS)[0]
    assert row["change_code"] == 2 and row["change_amount"] == 50
    assert len(repo.get_observations(INS)) == 1


def test_raw_payload_change_updates_and_none_preserves(tmp_path):
    repo = _repo(tmp_path)
    repo.add_observation(_obs())
    assert repo.add_observation(_obs(raw={"a": 2, "b": "new"})) == "updated"
    assert json.loads(repo.get_observations(INS)[0]["raw_json"]) == {"a": 2, "b": "new"}
    assert repo.add_observation(_obs(raw=None)) == "duplicate"
    assert json.loads(repo.get_observations(INS)[0]["raw_json"]) == {"a": 2, "b": "new"}


def test_different_shares_is_conflict_and_old_row_kept(tmp_path):
    repo = _repo(tmp_path)
    repo.add_observation(_obs())
    assert repo.add_observation(_obs(shares=2000, percent=9.9)) == "conflict"
    row = repo.get_observations(INS)[0]
    assert row["shares"] == 1000 and row["percent"] == 5.0
    assert len(repo.get_observations(INS)) == 1


def test_distinct_source_ids_remain_distinct_bug008(tmp_path):
    repo = _repo(tmp_path)
    repo.add_observation(_obs(source_id=111, name="شخص حقیقی", shares=500))
    repo.add_observation(_obs(source_id=222, name="شخص حقیقی", shares=500))
    assert len(repo.get_observations(INS)) == 2


def test_null_date_rejected_repeatedly(tmp_path):
    repo = _repo(tmp_path)
    for _ in range(3):
        assert repo.add_observation(_obs(row_date=None)) == "invalid_date"
        assert repo.add_observation(_obs(row_date="")) == "invalid_date"
    assert repo.get_observations(INS) == []
    # A dated row for the same key is unaffected by the rejected NULL rows.
    assert repo.add_observation(_obs()) == "inserted"
    assert len(repo.get_observations(INS)) == 1


def test_null_dated_observation_cannot_create_link():
    null_obs = dict(ins_code=INS, endpoint="shareholder_history", id_scheme=SCHEME_SHARE,
                    source_id=555001, row_date=None, shares=1000,
                    raw_holder_id=999, raw_share_id=555001)
    assert merge_same_row_links([null_obs]) == []
    dated = dict(null_obs, row_date="2019-11-17")
    links = merge_same_row_links([dated])
    assert any(l["id_a"] == 555001 and l["id_b"] == 999 for l in links)


def test_import_date_validation():
    assert import_workbook.import_date("2019-11-17") == "2019-11-17"
    assert import_workbook.import_date(None) is None
    assert import_workbook.import_date("") is None
    assert import_workbook.import_date("not-a-date") is None
    assert import_workbook.import_date(dt.date(2019, 11, 17)) == "2019-11-17"
    assert import_workbook.import_date(dt.datetime(2019, 11, 17, 10, 30)) == "2019-11-17"


def test_import_workbook_skips_null_dated_rows_and_reports_them(tmp_path, capsys):
    """Full import_workbook.main path with one valid and one NULL-dated row."""
    wb = Workbook()
    ws = wb.active
    ws.title = "holdings_history"
    cols = ["shareholder_id", "date_gregorian", "shares", "ownership_percent", "source_endpoint",
            "source_url", "source_change_code", "source_change_amount", "retrieved_at", "price", "note"]
    ws.append(cols)
    ws.append([555001, "2019-11-17", 1000, 5.0, "shareholders_on_date", "u", 1, 10,
               "2020-01-01T00:00:00Z", 100, ""])
    ws.append([555002, None, 2000, 6.0, "shareholders_on_date", "u", 1, 10,
               "2020-01-01T00:00:00Z", None, ""])
    ws2 = wb.create_sheet("shareholders")
    ws2.append(["shareholder_id", "shareholder_name"])
    ws2.append([555001, "شرکت تست"])
    ws2.append([555002, "شرکت دوم"])
    ws3 = wb.create_sheet("metadata")
    ws3.append(["key", "value"])
    ws3.append(["company_name", "شرکت تست"])
    ws3.append(["cisin", CISIN])
    book = tmp_path / "book.xlsx"
    wb.save(book)
    db = tmp_path / "imp.sqlite"
    out_dir = tmp_path / "xl"
    rc = import_workbook.main([str(book), "--symbol", "تست", "--ins-code", INS, "--db", str(db),
                               "--output-dir", str(out_dir)])
    assert rc == 0
    printed = capsys.readouterr().out
    # Log lines go to stdout too; the stats JSON is the last block.
    stats = json.loads(printed[printed.index("{"):])
    assert stats["imported_invalid_dates"] == 1
    repo = Repository(connect(str(db)))
    obs = repo.get_observations(INS)
    assert all(o["row_date"] is not None for o in obs)
    assert [o["source_id"] for o in obs] == [555001]
    repo.conn.close()


def test_bug010_011_anchor_still_works_snapshot_mode_none(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")
    rows = [{"shareHolderID": 999, "shareHolderName": "بانك صادرات ايران", "cIsin": CISIN,
             "dEven": 20191120, "numberOfShares": 375000.0, "perOfShares": 5.0,
             "change": 1, "changeAmount": 0.0, "shareHolderShareID": 555001}]

    def handler(request):
        if "GetInstrumentShareHolderLast" in request.url.path:
            return httpx.Response(200, text=json.dumps({"shareHolder": rows}, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity,
                            [], lambda *a, **k: None)
    client.close()
    anchors = [o for o in repo.get_observations(INS) if o["endpoint"] == "shareholder_last"]
    assert len(anchors) == 1
    assert anchors[0]["row_date"] == "2019-11-20"
    assert anchors[0]["source_id"] == 555001


def test_bug014_readonly_connection_unchanged(tmp_path):
    """BUG-014 guard: connect_readonly still opens read-only, and a
    write through it fails instead of mutating the database."""
    db = tmp_path / "ro.sqlite"
    conn = connect(str(db))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("PRAGMA user_version=2")
    conn.commit()
    conn.close()
    ro = connect_readonly(db)
    assert ro.execute("SELECT x FROM t").fetchall() == []
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO t VALUES (1)")
    ro.close()
    assert connect(str(db)).execute("PRAGMA user_version").fetchone()[0] == 3


class _RaceConn:
    """Deterministic concurrent-insert simulation: the first SELECT
    returns None (as if it ran before the concurrent writer committed),
    while the row already exists in the real database, so the INSERT
    raises IntegrityError and add_observation must re-read and
    reconcile instead of leaking the exception."""

    def __init__(self, real):
        self._real = real
        self._selects = 0

    def execute(self, sql, params=()):
        if sql.strip().upper().startswith("SELECT * FROM SOURCE_OBSERVATIONS") and self._selects == 0:
            self._selects += 1

            class _Empty:
                def fetchone(self):
                    return None

            return _Empty()
        return self._real.execute(sql, params)

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, *a):
        return self._real.__exit__(*a)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_concurrent_insert_race_resolves_to_duplicate(tmp_path):
    db = tmp_path / "race.sqlite"
    real_repo = Repository(connect(str(db)))
    real_repo.add_observation(_obs())
    race_repo = Repository(_RaceConn(real_repo.conn))
    assert race_repo.add_observation(_obs()) == "duplicate"
    assert len(real_repo.get_observations(INS)) == 1
    real_repo.conn.close()
