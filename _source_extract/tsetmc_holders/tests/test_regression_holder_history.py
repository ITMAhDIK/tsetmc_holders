"""Regression tests for the historical shareholder data detection bug.

Root cause: current holders are discovered from ``shareholder_last`` under ``share_id`` scheme,
while snapshot records arrive under ``ondate_share_id`` scheme. When
``GetShareHolderHistory`` returns no rows for the stable ``share_id`` values and no
``shareholder_id_links`` exist (because ``shareholder_last`` returns ``shareHolderID=0``),
``collect_holder_histories`` reports ``0 of N`` even though snapshot data exists for those
holders.  The fix:

1. Persist ``shareholder_last`` current holders as ``share_id`` observations so they can serve
   as stable anchors for xref matching with dated snapshot records.
2. Add ``shareholder_last`` to ``STABLE_ENDPOINTS`` so the xref can link
   ``ondate_share_id`` -> ``share_id`` via exact (date, shares, name) matches.
3. Compute ``holders_with_history`` from actual holdings rows after ``build_from_observations``
   instead of from ``collect_holder_histories``'s fetch-only result.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest
from decimal import Decimal

from collectors.pipeline import Pipeline
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from services.identity import SCHEME_SHARE, HolderKey
from tests.conftest import (A_SHARES, B_SHARES, C_NAME, D, INS, FakeTsetmc, make_cfg)

ISO = "%Y%m%d"


class HistoryEmptyFake(FakeTsetmc):
    """Fake where GetShareHolderHistory returns empty for ALL stable ids.

    This reproduces the production scenario: the API returns HTTP 200 with an empty
    shareHolder list, so no share_id observations are created from the history endpoint.
    Snapshot data still exists under ondate_share_id scheme.
    """

    def handler(self, request: httpx.Request) -> httpx.Response:
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetShareHolderHistory/"):
            # Always return empty history, regardless of the requested id
            return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
        return super().handler(request)


def run(env, symbol="تست"):
    cfg, repo, client, fake = env
    return Pipeline(cfg, repo, client).process(symbol)


def rows_for(repo, scheme, sid):
    return [r for r in repo.get_holdings(INS) if r["id_scheme"] == scheme and r["shareholder_id"] == sid]


# ------------------------------------------------------------------ tests


def test_current_holders_have_history_when_api_empty_but_snapshot_exists(env):
    """Bug scenario: GetShareHolderHistory returns empty for current holders,
    but snapshot data exists for them under ondate_share_id scheme.
    After the fix, current holders should be counted as having daily history."""
    cfg, repo, client, fake = env
    fake.fail_history_for.clear()  # not used by HistoryEmptyFake anyway
    res = run(env)
    assert res.status == "completed", res.error

    # Current holders from shareholder_last are share_id:555001 and share_id:555002
    rows_a = rows_for(repo, SCHEME_SHARE, 555001)
    rows_b = rows_for(repo, SCHEME_SHARE, 555002)
    assert len(rows_a) > 0, f"Holder 555001 should have holdings rows, got {len(rows_a)}"
    assert len(rows_b) > 0, f"Holder 555002 should have holdings rows, got {len(rows_b)}"

    # holders_with_history stat should reflect actual holdings data, not just API results
    stats = json.loads(repo.get_progress(INS)["detail"] or "{}")
    assert stats.get("holders_with_history", 0) == 2, \
        f"Expected holders_with_history=2, got {stats.get('holders_with_history')}"


def test_current_holder_with_no_snapshot_data_has_no_history(env):
    """A current holder that appears in shareholder_last but has NO snapshot
    observations should NOT be counted as having daily history."""
    cfg, repo, client, fake = env

    # Override shareholder_last to return a holder that never appears in snapshots
    original_handler = fake.handler

    def custom_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            # Return holder Z (share_id=999999) that has no snapshot data
            return httpx.Response(200, text=json.dumps({
                "shareHolder": [{"shareHolderID": 0, "shareHolderName": "Holder Z",
                                 "cIsin": "IRO1TEST0001", "dEven": 20191117,
                                 "numberOfShares": 50000.0, "perOfShares": 5.0,
                                 "change": 1, "changeAmount": 0.0, "shareHolderShareID": 999999}]
            }, ensure_ascii=False))
        return original_handler(request)

    fake.handler = custom_handler
    try:
        res = run(env)
        assert res.status == "completed", res.error

        # Holder 999999 should have NO holdings rows
        rows_z = rows_for(repo, SCHEME_SHARE, 999999)
        assert len(rows_z) == 0, f"Holder 999999 should have no holdings rows, got {len(rows_z)}"

        stats = json.loads(repo.get_progress(INS)["detail"] or "{}")
        # holders_with_history should not count holder 999999
        assert stats.get("holders_with_history", 0) < 3, \
            f"Expected holders_with_history < 3, got {stats.get('holders_with_history')}"
    finally:
        fake.handler = original_handler


def test_shareholder_last_stored_as_observation(env):
    """Current holders from shareholder_last are stored as share_id observations
    so they can serve as xref anchors."""
    cfg, repo, client, fake = env
    res = run(env)
    assert res.status == "completed", res.error

    # Check source_observations for shareholder_last endpoint
    obs = repo.get_observations(INS)
    last_obs = [o for o in obs if o["endpoint"] == "shareholder_last"]
    assert len(last_obs) == 2, f"Expected 2 shareholder_last observations, got {len(last_obs)}"
    schemes = {o["id_scheme"] for o in last_obs}
    assert schemes == {SCHEME_SHARE}, f"Expected all share_id scheme, got {schemes}"
    ids = {o["source_id"] for o in last_obs}
    assert ids == {555001, 555002}, f"Expected share_ids {555001,555002}, got {ids}"


def test_xref_links_ondate_to_share_id(env):
    """After the fix, xref should link ondate_share_id records to share_id stable ids
    via exact (date, shares, name) matches."""
    cfg, repo, client, fake = env
    res = run(env)
    assert res.status == "completed", res.error

    xref_rows = repo.conn.execute(
        "SELECT source_scheme, source_id, canonical_scheme, canonical_id, status "
        "FROM shareholder_id_xref WHERE ins_code=? ORDER BY source_scheme, source_id", (INS,)
    ).fetchall()

    # Look for inferred links from ondate_share_id to share_id
    inferred = [r for r in xref_rows if r["status"] == "inferred_exact_match"]
    assert len(inferred) > 0, "Expected at least one inferred xref link"

    # At least one link should go from ondate_share_id to share_id
    ondate_to_share = [r for r in inferred
                       if r["source_scheme"] == "ondate_share_id" and r["canonical_scheme"] == SCHEME_SHARE]
    assert len(ondate_to_share) > 0, \
        f"Expected ondate_share_id -> share_id links, got: {[dict(r) for r in inferred]}"


def test_reprocessing_is_idempotent(env):
    """Running the pipeline twice should not create duplicate holdings rows."""
    cfg, repo, client, fake = env
    res1 = run(env)
    assert res1.status == "completed", res1.error

    count_before = repo.conn.execute("SELECT COUNT(*) FROM shareholder_holdings WHERE ins_code=?", (INS,)).fetchone()[0]

    # Re-run with force_refresh to force reprocessing
    cfg_force = make_cfg(cfg.db_path.parent, force_refresh=True)
    repo_force = Repository(connect(cfg_force.db_path))
    client_force = TsetmcClient(cfg_force, repo_force, transport=httpx.MockTransport(fake.handler), sleep=lambda s: None)
    try:
        res2 = Pipeline(cfg_force, repo_force, client_force).process("تست")
        assert res2.status == "completed", res2.error
    finally:
        client_force.close()

    count_after = repo.conn.execute("SELECT COUNT(*) FROM shareholder_holdings WHERE ins_code=?", (INS,)).fetchone()[0]
    assert count_after == count_before, \
        f"Reprocessing created duplicate rows: {count_before} -> {count_after}"


def test_database_commit_visibility(env):
    """Persisted records are visible in subsequent queries within the same run."""
    cfg, repo, client, fake = env
    res = run(env)
    assert res.status == "completed", res.error

    # Query holdings after the run - should see all rows
    all_rows = repo.get_holdings(INS)
    assert len(all_rows) > 0, "Expected holdings rows after completed run"

    # Each row should have valid data
    for r in all_rows:
        assert r["ins_code"] == INS
        assert r["id_scheme"] is not None
        assert r["shareholder_id"] is not None
        assert r["date"] is not None


def test_multiple_distinct_dates_count_as_history(env):
    """A holder with observations on multiple distinct dates counts as having daily history."""
    cfg, repo, client, fake = env
    res = run(env)
    assert res.status == "completed", res.error

    # Holder 555001 should have multiple distinct dates
    rows_a = rows_for(repo, SCHEME_SHARE, 555001)
    dates = {r["date"] for r in rows_a}
    assert len(dates) > 1, f"Holder 555001 should have history on multiple dates, got {dates}"

    # Latest date should be present
    latest = max(dates)
    assert latest is not None


def test_existing_historical_records_preserved(env):
    """Running the pipeline preserves existing historical records from previous runs."""
    cfg, repo, client, fake = env
    res1 = run(env)
    assert res1.status == "completed", res1.error

    rows_before = { (r["id_scheme"], r["shareholder_id"], r["date"]): r["shares"]
                    for r in repo.get_holdings(INS) }

    # Re-run with force_refresh
    cfg_force = make_cfg(cfg.db_path.parent, force_refresh=True)
    repo_force = Repository(connect(cfg_force.db_path))
    client_force = TsetmcClient(cfg_force, repo_force, transport=httpx.MockTransport(fake.handler), sleep=lambda s: None)
    try:
        res2 = Pipeline(cfg_force, repo_force, client_force).process("تست")
        assert res2.status == "completed", res2.error
    finally:
        client_force.close()

    rows_after = { (r["id_scheme"], r["shareholder_id"], r["date"]): r["shares"]
                   for r in repo.get_holdings(INS) }

    # All previous rows should still exist with same values
    for key, shares in rows_before.items():
        assert key in rows_after, f"Row {key} lost after reprocessing"
        assert rows_after[key] == shares, f"Row {key} shares changed: {shares} -> {rows_after[key]}"


def test_cross_date_xref_mapping(env):
    """Cross-date matching: shareholder_last observation is on latest date,
    but historical records exist on earlier dates with same (name, shares).
    The xref cross-date fallback must link them."""
    cfg, repo, client, fake = env
    res = run(env)
    assert res.status == "completed", res.error

    # Check that xref inferred links exist from ondate_share_id to share_id
    xref_rows = repo.conn.execute(
        "SELECT source_scheme, source_id, canonical_scheme, canonical_id, status "
        "FROM shareholder_id_xref WHERE ins_code=? AND status='inferred_exact_match'", (INS,)
    ).fetchall()
    ondate_to_share = [r for r in xref_rows
                       if r["source_scheme"] == "ondate_share_id" and r["canonical_scheme"] == SCHEME_SHARE]
    assert len(ondate_to_share) > 0, \
        f"Expected cross-date xref links from ondate_share_id to share_id, got: {[dict(r) for r in xref_rows]}"

    # Verify that historical holdings rows exist under canonical shareholder_id
    # (not just ondate_share_id record ids)
    share_ids = {555001, 555002}
    for sid in share_ids:
        rows = rows_for(repo, SCHEME_SHARE, sid)
        assert len(rows) > 0, f"Holder share_id={sid} should have canonical holdings rows, got {len(rows)}"


def test_two_masked_holders_are_both_preserved(env):
    """BUG-008: when shareholder_last returns two different stable ids
    with the same name AND shares, BOTH observations are stored.  The
    previous version of this test pinned the defect: it expected
    deduplication to keep only one observation, which silently discarded
    a distinct holder and arbitrarily linked historical records to the
    survivor.  Xref already refuses an ambiguous match (see
    tests/test_bug008_current_holders.py), so no dedup is needed to keep
    it safe, and each stable id keeps its own holdings rows."""
    cfg, repo, client, fake = env

    def custom_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            # Two different shareHolderShareID values, same name+shares
            return httpx.Response(200, text=json.dumps({
                "shareHolder": [
                    {"shareHolderID": 0, "shareHolderName": "شخص حقيقي",
                     "cIsin": "IRO1TEST0001", "dEven": 20191117,
                     "numberOfShares": 100000.0, "perOfShares": 5.0,
                     "change": 1, "changeAmount": 0.0, "shareHolderShareID": 555003},
                    {"shareHolderID": 0, "shareHolderName": "شخص حقيقي",
                     "cIsin": "IRO1TEST0001", "dEven": 20191117,
                     "numberOfShares": 100000.0, "perOfShares": 5.0,
                     "change": 1, "changeAmount": 0.0, "shareHolderShareID": 555004}
                ]
            }, ensure_ascii=False))
        return fake.handler(request)

    client_custom = TsetmcClient(cfg, repo, transport=httpx.MockTransport(custom_handler), sleep=lambda s: None)
    try:
        res = Pipeline(cfg, repo, client_custom).process("تست")
        assert res.status == "completed", res.error

        # Both distinct source rows are stored, one observation per source id
        obs = repo.get_observations(INS)
        last_obs = [o for o in obs if o["endpoint"] == "shareholder_last" and o["source_id"] in (555003, 555004)]
        assert len(last_obs) == 2, \
            f"Expected 2 observations (one per distinct source id), got {len(last_obs)}: {[dict(o) for o in last_obs]}"

        # Each distinct id gets its own canonical holdings rows; neither
        # is merged into the other merely because the name and shares agree
        rows_3 = rows_for(repo, SCHEME_SHARE, 555003)
        rows_4 = rows_for(repo, SCHEME_SHARE, 555004)
        assert len(rows_3) > 0 and len(rows_4) > 0, \
            f"Expected both ids to get holdings rows: 555003={len(rows_3)}, 555004={len(rows_4)}"
    finally:
        client_custom.close()
