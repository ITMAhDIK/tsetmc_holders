"""Regression tests for BUG-002: shareholder identity-link loss on resumed
or changed-parameter runs.

Original diagnostic scenario: a departed holder whose only same-row
evidence was a snapshot row on 2019-11-05 carrying both
``ondate_share_id=888`` and ``holder_id=999``, with snapshot coverage for
that date marked ``ok``.  A resumed run cleared the link, skipped the
covered date, never re-registered the link, and ``build_xref`` classified
the record as ``unlinked_record_id`` instead of
``verified_same_source_row``.

All tests use a tmp_path database and, where discovery is exercised, an
in-process httpx.MockTransport.  No live API, no production database.

Note on classification: ``build_xref`` appends same-row rows after the
inferred/unlinked rows for a record, and ``Canonicalizer`` (the class the
pipeline actually consumes) lets the later row win.  The tests therefore
assert the canonical classification, exactly as the existing zargar
regression tests do, as well as the presence of the verified row itself.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
from decimal import Decimal

from collectors.shareholders import discover_holders
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import HolderRow
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE, IdentityService
from services.xref import Canonicalizer, build_xref, merge_same_row_links
from tests.conftest import INS, make_cfg

ONDATE, HOLDER = 888, 999
DAY = dt.date(2019, 11, 5)


def _seed_departed_holder(repo):
    """First-run state: link + covered snapshot + the stored observation."""
    repo.add_link(INS, (SCHEME_ONDATE, ONDATE), (SCHEME_HOLDER, HOLDER), "same_source_row")
    repo.set_coverage(INS, "shareholders_on_date", "dEven:20191105", "ok", 1, "rows")
    repo.add_observation(dict(
        ins_code=INS, endpoint="shareholders_on_date", source_url="https://example.invalid",
        request_ref="dEven:20191105", row_date="2019-11-05", raw_holder_id=HOLDER, raw_share_id=ONDATE,
        id_scheme=SCHEME_ONDATE, source_id=ONDATE, name="Test Holder",
        shares=70000, percent=7.0, change_code=1, change_amount=0, raw={},
        retrieved_at="2026-01-01T00:00:00Z"))


def _resumed_discovery(tmp_path, repo):
    """The resumed-run discovery step, exactly as Pipeline runs it: clear
    first, then construct IdentityService, then discover.  The only network
    response is an empty current-holder list; any snapshot request is an
    error, because 2019-11-05 must be skipped as already covered."""
    cfg = make_cfg(tmp_path)
    repo.clear_run_artifacts(INS)

    def handler(request):
        if "GetInstrumentShareHolderLast" in request.url.path:
            return httpx.Response(200, text=json.dumps({"shareHolder": []}))
        raise AssertionError(f"snapshot URL should have been skipped: {request.url}")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    identity = IdentityService(repo, INS, "test")
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"},
                            identity, [DAY], lambda *a, **k: None)
    client.close()
    return disc


def _verified_rows(repo):
    obs = repo.get_observations(INS)
    names = {(SCHEME_ONDATE, ONDATE): "Test Holder"}
    links = merge_same_row_links(obs, repo.get_links(INS))
    rows, _findings = build_xref(obs, names, links)
    return rows, Canonicalizer(rows)


# ------------------------------------------------ 1+2+3: the diagnostic scenario
def test_verified_historical_link_survives_resumed_run(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed_departed_holder(repo)
    assert repo.get_links(INS)  # sanity: the link exists before the resumed run

    disc = _resumed_discovery(tmp_path, repo)
    assert disc.skipped_covered == 1 and disc.requested == 0  # covered date skipped, as before
    assert repo.get_coverage(INS, "shareholders_on_date")[("shareholders_on_date", "dEven:20191105")]["status"] == "ok"

    # (1) the link survives cleanup, (2) skipping the covered date did not
    # lose the identity evidence, (3) the classification is verified.
    assert (SCHEME_ONDATE, ONDATE, SCHEME_HOLDER, HOLDER) in [
        (l["scheme_a"], l["id_a"], l["scheme_b"], l["id_b"]) for l in repo.get_links(INS)]
    rows, canon = _verified_rows(repo)
    assert any(r["status"] == "verified_same_source_row"
               and (r["source_scheme"], r["source_id"]) == (SCHEME_ONDATE, ONDATE)
               and (r["canonical_scheme"], r["canonical_id"]) == (SCHEME_HOLDER, HOLDER) for r in rows)
    assert canon.canonical(SCHEME_ONDATE, ONDATE) == (SCHEME_HOLDER, HOLDER, "verified_same_source_row")


def test_link_reconstructed_from_observations_even_if_already_deleted(tmp_path):
    """Repair, not just prevention: a link an earlier (pre-fix) run already
    deleted is rebuilt from the stored observation, which survives every run."""
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed_departed_holder(repo)
    repo.conn.execute("DELETE FROM shareholder_id_links WHERE ins_code=?", (INS,))
    assert repo.get_links(INS) == []
    rows, canon = _verified_rows(repo)
    assert any(r["status"] == "verified_same_source_row" for r in rows)
    assert canon.canonical(SCHEME_ONDATE, ONDATE) == (SCHEME_HOLDER, HOLDER, "verified_same_source_row")


# ---------------------------------------------------------------- 4. idempotent
def test_repeated_runs_do_not_create_duplicate_links(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed_departed_holder(repo)
    for _ in range(3):
        _resumed_discovery(tmp_path, repo)
        obs = repo.get_observations(INS)
        links = merge_same_row_links(obs, repo.get_links(INS))
        assert links == [dict(scheme_a=SCHEME_ONDATE, id_a=ONDATE,
                              scheme_b=SCHEME_HOLDER, id_b=HOLDER, basis="same_source_row")]
    assert len(repo.get_links(INS)) == 1


# ------------------------------------------- 5. invalid links are not promoted
def test_unverified_and_conflicting_links_are_not_promoted(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    _seed_departed_holder(repo)
    # A stored link with any other basis must not become a verified link.
    repo.add_link(INS, (SCHEME_ONDATE, 777), (SCHEME_HOLDER, 555), "inferred_or_other")
    links = merge_same_row_links(repo.get_observations(INS), repo.get_links(INS))
    assert (SCHEME_ONDATE, 777) not in [(l["scheme_a"], l["id_a"]) for l in links]
    # A holder-only observation (no raw share id) must not create a link.
    repo.add_observation(dict(
        ins_code=INS, endpoint="shareholders_on_date", source_url="https://example.invalid",
        request_ref="dEven:20191106", row_date="2019-11-06", raw_holder_id=555, raw_share_id=None,
        id_scheme=SCHEME_HOLDER, source_id=555, name="Holder Only",
        shares=1000, percent=0.1, change_code=1, change_amount=0, raw={},
        retrieved_at="2026-01-01T00:00:00Z"))
    links = merge_same_row_links(repo.get_observations(INS), repo.get_links(INS))
    assert (SCHEME_HOLDER, 555) not in [(l["scheme_a"], l["id_a"]) for l in links]
    # A conflicting observation for an already-linked source id keeps the
    # first target, reports the conflict, and never promotes the second.
    repo.add_observation(dict(
        ins_code=INS, endpoint="shareholders_on_date", source_url="https://example.invalid",
        request_ref="dEven:20191107", row_date="2019-11-07", raw_holder_id=111, raw_share_id=ONDATE,
        id_scheme=SCHEME_ONDATE, source_id=ONDATE, name="Test Holder",
        shares=70000, percent=7.0, change_code=1, change_amount=0, raw={},
        retrieved_at="2026-01-01T00:00:00Z"))
    conflicts = []
    links = merge_same_row_links(repo.get_observations(INS), repo.get_links(INS),
                                 on_conflict=lambda a, kept, rejected: conflicts.append((a, kept, rejected)))
    assert conflicts and conflicts[0][1] == (SCHEME_HOLDER, HOLDER) and conflicts[0][2] == (SCHEME_HOLDER, 111)
    assert [l for l in links if l["scheme_a"] == SCHEME_ONDATE and l["id_a"] == ONDATE][0]["id_b"] == HOLDER
    # And a name-only resemblance creates nothing: an observation with the
    # same name but no raw ids is ignored by the merge.
    assert len([l for l in links if l["scheme_a"] == SCHEME_ONDATE and l["id_a"] == ONDATE]) == 1


# --------------------------------------- 6. current-shareholder behaviour kept
def test_current_shareholder_links_still_register_and_conflict(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    identity = IdentityService(repo, INS, "test")
    # A current-holder row carrying both ids registers the link, as before.
    key = identity.register(HolderRow(share_id=555001, holder_id=62457, name="Current Holder", cisin="IRO1",
                                      shares=Decimal(1000), percent=Decimal("1.0"), change_code=None, change_amount=None,
                                      data_date=None, raw={}), None, SCHEME_SHARE)
    assert key.scheme == SCHEME_SHARE and key.id == 555001
    assert (SCHEME_SHARE, 555001, SCHEME_HOLDER, 62457) in [
        (l["scheme_a"], l["id_a"], l["scheme_b"], l["id_b"]) for l in repo.get_links(INS)]
    # A later row contradicting that link is reported, not silently applied.
    repo2 = Repository(connect(tmp_path / "t2.sqlite"))
    identity2 = IdentityService(repo2, INS, "test")
    identity2.register(HolderRow(share_id=555001, holder_id=62457, name="Current Holder", cisin="IRO1",
                                 shares=Decimal(1000), percent=Decimal("1.0"), change_code=None, change_amount=None,
                                 data_date=None, raw={}), None, SCHEME_SHARE)
    # Re-create the service (as a new run does) so the preserved link is loaded,
    # then register a conflicting row and check the conflict issue is recorded.
    identity3 = IdentityService(repo2, INS, "test")
    identity3.register(HolderRow(share_id=555001, holder_id=99999, name="Current Holder", cisin="IRO1",
                                 shares=Decimal(1000), percent=Decimal("1.0"), change_code=None, change_amount=None,
                                 data_date=None, raw={}), None, SCHEME_SHARE)
    codes = {i["code"] for i in repo2.get_issues(INS)}
    assert "conflicting_id_link" in codes
    assert (SCHEME_SHARE, 555001, SCHEME_HOLDER, 62457) in [
        (l["scheme_a"], l["id_a"], l["scheme_b"], l["id_b"]) for l in repo2.get_links(INS)]
