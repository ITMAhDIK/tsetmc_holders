"""BUG-009: ``holders_with_history`` must count distinct canonical identities.

Root cause (Stage 19, confirmed by code): ``Pipeline.process`` compared the current
holders' *stable* keys (share IDs from ``GetInstrumentShareHolderLast``) directly
against holdings rows, which are keyed by *canonical* IDs after the build's xref
canonicalization.  A current holder whose verified same-source-row link maps its
share ID to a different holder ID therefore never counted, even though its holdings
rows exist under that holder ID.

The fix canonicalizes current-holder keys through the stored xref (``repo.get_xref``
+ ``Canonicalizer`` -- the same rows the build just wrote) before comparing with
the holdings rows.  No observation key, identity link, holdings row, or date changes.

All tests use the shared fake TSETMC (``httpx.MockTransport``, tmp databases,
synthetic data, no live requests).  The fake's ``shareHolder`` history endpoint
returns a series for stable ids 555001 (A) and 555002 (B) and empty for anything
else, so a current holder is counted only if its canonical identity has holdings
rows from history, snapshots, or its anchor observation.

Note on the fake-transport override: ``httpx.MockTransport`` captures the handler
callable at construction, so replacing ``fake.handler`` afterwards (as an older
regression test attempts) does NOT change what the transport serves.  These tests
therefore build their own client around a ``LinkedFake`` instance whose
``last_rows`` attribute is set *before* the transport is created.
"""

from __future__ import annotations

import json

import httpx
import pytest

from collectors.pipeline import Pipeline, count_holders_with_history
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE
from services.xref import Canonicalizer, build_xref
from tests.conftest import A_NAME, A_SHARES, B_NAME, B_SHARES, CISIN, INS, FakeTsetmc, make_cfg


def _last_row(sid, shares, hid, name):
    return {"shareHolderID": hid, "shareHolderName": name, "cIsin": CISIN, "dEven": 20191117,
            "numberOfShares": float(shares), "perOfShares": 5.0, "change": 1, "changeAmount": 0.0,
            "shareHolderShareID": sid}


class LinkedFake(FakeTsetmc):
    """Fake whose current-holders list is set before the transport is built."""

    last_rows = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/") and self.last_rows is not None:
            return httpx.Response(200, text=json.dumps({"shareHolder": self.last_rows},
                                                       ensure_ascii=False))
        return super().handler(request)


def _run(tmp_path, last_rows, snapshot_mode="full"):
    cfg = make_cfg(tmp_path, snapshot_mode=snapshot_mode)
    repo = Repository(connect(cfg.db_path))
    fake = LinkedFake()
    fake.last_rows = last_rows
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(fake.handler),
                          sleep=lambda s: None)
    try:
        res = Pipeline(cfg, repo, client).process("تست")
    finally:
        client.close()
    assert res.status == "completed", res.error
    stats = json.loads(repo.get_progress(INS)["detail"] or "{}")
    return repo, stats


def _holdings_keys(repo):
    return {(r["id_scheme"], r["shareholder_id"]) for r in repo.get_holdings(INS)}


# ------------------------------------------------------- 1. verified link
def test_verified_link_holder_is_counted(tmp_path):
    """Old code: 0 (stable share_id key never matches canonical holder_id rows).
    Fixed code: 1.  The holdings rows themselves must be under the holder ID,
    proving the setup, not just the counter, is canonical."""
    repo, stats = _run(tmp_path, [_last_row(555001, A_SHARES["20191117"], 999, A_NAME)])
    assert (SCHEME_HOLDER, 999) in _holdings_keys(repo)
    assert (SCHEME_SHARE, 555001) not in _holdings_keys(repo)
    assert stats["holders_with_history"] == 1, stats


# ------------------------------------------------------- 2. two stable ids, one canonical
def test_two_stable_ids_one_canonical_holder_counts_once(tmp_path):
    """Old code: 0 (neither stable key matches the holder-ID rows).
    Fixed code: 1, not 2 -- distinct canonical identities are counted, and the
    two stable ids collapse to the one holder they both link to."""
    repo, stats = _run(tmp_path, [_last_row(555001, A_SHARES["20191117"], 999, A_NAME),
                                  _last_row(555002, B_SHARES["20191117"], 999, B_NAME)])
    assert (SCHEME_HOLDER, 999) in _holdings_keys(repo)
    assert stats["holders_with_history"] == 1, stats


# ------------------------------------------------------- 3. conflicting links
def test_conflicting_link_follows_stored_xref_not_first_target(tmp_path):
    """At build_xref level, two verified same-row links for one source are
    rejected (no verified row; the source keeps its unlinked/self row) instead
    of being silently resolved to the first target.  The counting helper, which
    is exactly what ``Pipeline.process`` now uses, must therefore count such a
    source under its stable ID -- and must NOT count it under the first target.
    This is the mechanism the fix relies on; the pipeline-level test below
    pins the same principle through the real build, where merge first-wins
    (so the stored xref's verified target is the first one) and the count
    still follows the stored xref, not a second claimed target."""
    obs = [{"ins_code": INS, "endpoint": "shareholder_last", "id_scheme": SCHEME_SHARE,
            "source_id": 555001, "row_date": "2019-11-17", "shares": 375000, "name": A_NAME,
            "raw_holder_id": 999, "raw_share_id": 555001}]
    links = [dict(scheme_a=SCHEME_SHARE, id_a=555001, scheme_b=SCHEME_HOLDER, id_b=999,
                  basis="same_source_row"),
             dict(scheme_a=SCHEME_SHARE, id_a=555001, scheme_b=SCHEME_HOLDER, id_b=222,
                  basis="same_source_row")]
    rows, _ = build_xref(obs, {(SCHEME_SHARE, 555001): A_NAME}, links)
    assert not [r for r in rows if r["source_id"] == 555001
                and r["status"] == "verified_same_source_row"]
    assert Canonicalizer(rows).canonical(SCHEME_SHARE, 555001)[:2] == (SCHEME_SHARE, 555001)
    holdings = [{"id_scheme": SCHEME_SHARE, "shareholder_id": 555001}]
    assert count_holders_with_history(rows, {(SCHEME_SHARE, 555001)}, holdings) == 1
    assert count_holders_with_history(rows, {(SCHEME_SHARE, 555001)},
                                      [{"id_scheme": SCHEME_HOLDER,
                                        "shareholder_id": 999}]) == 0


def test_pipeline_conflict_does_not_double_count_or_lose_holder(tmp_path):
    """Two current-list rows claim the same share ID with different holder IDs.
    The build's merge keeps the first target in the stored xref, holdings rows
    are under that first target, and the count must follow the stored xref:
    exactly one, not zero (old behaviour) and not two (one per claimed target)."""
    repo, stats = _run(tmp_path, [_last_row(555001, A_SHARES["20191117"], 999, A_NAME),
                                  _last_row(555001, 200000, 222, B_NAME)])
    assert (SCHEME_HOLDER, 999) in _holdings_keys(repo)
    assert (SCHEME_HOLDER, 222) not in _holdings_keys(repo)
    assert stats["holders_with_history"] == 1, stats


# ------------------------------------------------------- 4. snapshot-free anchor
def test_snapshot_free_anchor_with_verified_link_counts(tmp_path):
    """snapshot_mode=none: no snapshot dates at all, and share ID 555003 is
    unknown to the fake history endpoint (empty series), so the holder's only
    observation is its anchor row.  Old code: 0 (share_id vs holder_id).
    Fixed code: 1 -- a single anchor row is a holdings row, and no multiple
    historical snapshots are required."""
    repo, stats = _run(tmp_path, [_last_row(555003, A_SHARES["20191117"], 999, A_NAME)],
                       snapshot_mode="none")
    rows = [r for r in repo.get_holdings(INS)
            if (r["id_scheme"], r["shareholder_id"]) == (SCHEME_HOLDER, 999)]
    assert len(rows) == 1 and rows[0]["date"] == "2019-11-17", rows
    assert stats["holders_with_history"] == 1, stats


# ------------------------------------------------------- 5. no holdings row
def test_current_holder_without_holdings_row_is_not_counted(tmp_path):
    """A current holder with no holdings row must stay excluded, even though
    it is in the current list.  A negative share count makes the anchor
    observation invalid (``invalid_shares`` issue, anchor skipped in
    ``discover_holders``), the history endpoint returns nothing for this
    unknown share ID, and it never appears in snapshots -- so the build
    produces no row for it, and the counter must not count it merely for
    being current.  This also pins that the fix does not degenerate into
    counting ``len(current_holder_keys)``."""
    repo, stats = _run(tmp_path, [_last_row(999999, -1, 0, "Holder Z")])
    assert (SCHEME_SHARE, 999999) not in _holdings_keys(repo)
    assert stats["holders_with_history"] == 0, stats
    # Same predicate at helper level: no row, no count, regardless of key type.
    assert count_holders_with_history([], {(SCHEME_SHARE, 999999)}, []) == 0
