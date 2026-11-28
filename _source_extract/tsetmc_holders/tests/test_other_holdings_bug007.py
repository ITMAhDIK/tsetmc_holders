"""Regression tests for BUG-007: other-holdings are overwritten per share id.

Defect (Phase 1 audit, confirmed): ``collect_other_holdings_api`` loops
over every share id for a canonical holder and calls
``replace_other_holdings(key.scheme, key.id, "api", ...)`` per id.
``replace_other_holdings`` deletes by ``(id_scheme, shareholder_id,
source)`` before inserting, and the stored row's ``shareholder_id`` is
the *canonical* id, not the per-id loop variable (the loop variable is
only used for the request URL).  So the second share id's call deletes
the first share id's rows; only the last share id's company list
survives.

Schema fact that shapes the fix: ``other_holdings`` PK is
``(id_scheme, shareholder_id, held_ins_code, source)`` — there is no
share-id column to distinguish the two fetches, so the correct stored
set for a canonical holder is the *union* of its share ids' lists, with
``INSERT OR REPLACE`` resolving an overlapping company to the last
fetched values.  The repository's delete-then-insert semantics are
therefore kept for a *complete* refresh, and a new no-delete upsert is
used only when a refresh is *incomplete* (some share id failed), so a
failed id does not destroy previously valid data.

All databases are in-memory, all data synthetic, no live API: the
collector is driven with ``httpx.MockTransport``.  A canonical holder
with two share ids is built from source rows only (same holder id, two
different share ids), never from names.
"""
from __future__ import annotations

import json

import httpx
import pytest

from collectors.shareholder_history import collect_other_holdings_api
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import HolderRow
from services.identity import SCHEME_HOLDER, HolderKey, IdentityService
from tests.conftest import INS, make_cfg
from decimal import Decimal

HOLDER = 999
SID1, SID2 = 111, 222


def _company(ins_code, symbol, shares, percent=1.0):
    return {"instrument": {"insCode": ins_code, "lVal18AFC": symbol, "lVal30": f"Company {symbol}"},
            "numberOfShares": shares, "perOfShares": percent}


def _body(companies):
    return {"shareHolderShare": companies}


def _setup(tmp_path, by_sid):
    """by_sid: {share_id: list-of-companies | 'fail' | 'notfound'}.

    Returns (repo, client, identity, issues, collect) where collect()
    runs collect_other_holdings_api for the canonical holder.
    """
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")
    identity.register(HolderRow(HOLDER, SID1, "holder", "IRO1", None, Decimal(10), None, None, None, {}), "2020-01-01")
    identity.register(HolderRow(HOLDER, SID2, "holder", "IRO1", None, Decimal(10), None, None, None, {}), "2020-01-01")
    assert identity.share_ids_for(HolderKey(SCHEME_HOLDER, HOLDER)) == [SID1, SID2]

    def handler(request):
        path = request.url.path
        for sid, payload in by_sid.items():
            if path.endswith(f"/{sid}"):
                if payload == "fail":
                    return httpx.Response(500, text="boom")
                if payload == "notfound":
                    return httpx.Response(404, text="nf")
                return httpx.Response(200, text=json.dumps(_body(payload)))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    issues = []

    def collect():
        return collect_other_holdings_api(
            client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity,
            {HolderKey(SCHEME_HOLDER, HOLDER)},
            lambda *a, **k: issues.append((a, k)))

    return repo, client, identity, issues, collect


def _rows(repo):
    return {r["held_ins_code"]: r for r in repo.conn.execute(
        "SELECT * FROM other_holdings WHERE id_scheme=? AND shareholder_id=? AND source=? ORDER BY held_ins_code",
        (SCHEME_HOLDER, HOLDER, "api")).fetchall()}


def _seed(repo, companies):
    repo.replace_other_holdings(SCHEME_HOLDER, HOLDER, "api", [
        dict(held_ins_code=c, held_symbol=c, held_name=c, shares=10, percent=1.0, source_url="seed")
        for c in companies])


# ------------------------------------------------------- 1. accumulation
def test_two_share_ids_with_different_lists_both_retained(tmp_path):
    repo, client, _, _, collect = _setup(tmp_path, {
        SID1: [_company("1001", "A", 100), _company("1002", "B", 200)],
        SID2: [_company("1003", "C", 300)],
    })
    n = collect()
    client.close()
    assert set(_rows(repo)) == {"1001", "1002", "1003"}
    assert _rows(repo)["1001"]["shares"] == 100
    assert _rows(repo)["1003"]["shares"] == 300
    assert n == 3  # fetched rows, as before


# ------------------------------------------- 2. second sid must not delete first
def test_second_share_id_does_not_delete_first_share_id_holdings(tmp_path):
    repo, client, _, _, collect = _setup(tmp_path, {
        SID1: [_company("1001", "A", 100)],
        SID2: [_company("1002", "B", 200)],
    })
    collect()
    client.close()
    assert set(_rows(repo)) == {"1001", "1002"}


# ------------------------------------------------------- 3. reprocessing
def test_reprocessing_same_data_creates_no_duplicates(tmp_path):
    repo, client, _, _, collect = _setup(tmp_path, {
        SID1: [_company("1001", "A", 100), _company("1002", "B", 200)],
        SID2: [_company("1003", "C", 300)],
    })
    collect()
    collect()
    client.close()
    rows = _rows(repo)
    assert set(rows) == {"1001", "1002", "1003"}
    assert len(rows) == 3  # PK + INSERT OR REPLACE, never a second row per company


# ------------------------------------------- 4. replacement still works
def test_complete_refresh_replaces_stale_companies(tmp_path):
    repo, client, _, _, collect = _setup(tmp_path, {
        SID1: [_company("1001", "A", 100)],
        SID2: [_company("1003", "C", 300)],
    })
    _seed(repo, ["1001", "1009"])  # 1009 is stale: in no current list
    collect()
    client.close()
    assert set(_rows(repo)) == {"1001", "1003"}  # stale 1009 removed on a complete refresh


# ------------------------------------------- 5a. total failure preserves
def test_all_share_ids_failing_preserves_previously_valid_data(tmp_path):
    repo, client, _, issues, collect = _setup(tmp_path, {SID1: "fail", SID2: "fail"})
    _seed(repo, ["1001", "1003"])
    n = collect()
    client.close()
    assert n == 0
    assert set(_rows(repo)) == {"1001", "1003"}
    assert any(a[1] == "other_holdings_failed" for a, _ in issues)


# ------------------------------------------- 5b. partial failure preserves
def test_partial_failure_preserves_failed_share_id_data(tmp_path):
    repo, client, _, issues, collect = _setup(tmp_path, {
        SID1: [_company("1001", "A", 150)],  # updated value for A
        SID2: "fail",
    })
    _seed(repo, ["1001", "1003"])
    collect()
    client.close()
    rows = _rows(repo)
    # A is refreshed to the new value, C (from the failed id) survives:
    # an incomplete refresh must not destroy data it never fetched.
    assert set(rows) == {"1001", "1003"}
    assert rows["1001"]["shares"] == 150
    assert rows["1003"]["shares"] == 10
    assert any(a[1] == "other_holdings_failed" for a, _ in issues)


# ------------------------------------------------------- overlap handling
def test_overlapping_company_across_share_ids_has_no_duplicate(tmp_path):
    repo, client, _, _, collect = _setup(tmp_path, {
        SID1: [_company("1001", "A", 100)],
        SID2: [_company("1001", "A", 200), _company("1003", "C", 300)],
    })
    collect()
    client.close()
    rows = _rows(repo)
    assert set(rows) == {"1001", "1003"}
    assert len(rows) == 2
    assert rows["1001"]["shares"] == 200  # last fetched (sorted sid order) wins, as before
