"""Regression tests for BUG-002A: duplicate identity-link rows in
``shareholder_id_xref``.

Before this fix, ``build_xref()`` appended a verified same-row row after
an already-emitted unlinked (or inferred) row for the same source, so one
source identity produced two contradictory rows.  That inflated the Excel
identity-link counts, produced a false "no matching stable id"
reconciliation note, inflated the pipeline's unlinked count, and made any
dict-by-source consumer of ``get_xref()`` depend on row order.

All tests use tmp_path databases (for the ``get_xref`` test) or plain
in-memory inputs.  No live API, no production database.  The 888 -> 999
case is the BUG-002 reproduced example: ``ondate_share_id=888`` linked to
``holder_id=999`` on the basis ``same_source_row``.
"""
from __future__ import annotations

from collections import Counter

from database.repository import Repository
from database.sqlite import connect
from services.company_history import build_reconciliation
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE
from services.xref import Canonicalizer, build_xref
from tests.conftest import INS

ONDATE, HOLDER = 888, 999
LINK = dict(scheme_a=SCHEME_ONDATE, id_a=ONDATE, scheme_b=SCHEME_HOLDER, id_b=HOLDER,
            basis="same_source_row")


def _record_obs(shares=70000):
    return [dict(endpoint="shareholders_on_date", id_scheme=SCHEME_ONDATE, source_id=ONDATE,
                 row_date="2019-11-05", shares=shares, percent=7.0, name="Test Holder",
                 raw_holder_id=HOLDER, raw_share_id=ONDATE)]


def _rows_for(rows, scheme, sid):
    return [r for r in rows if (r["source_scheme"], r["source_id"]) == (scheme, sid)]


# ------------------------------------------------- 1. one unambiguous verified row
def test_verified_case_produces_exactly_one_xref_row():
    rows, findings = build_xref(_record_obs(), {(SCHEME_ONDATE, ONDATE): "Test Holder"},
                                [LINK, dict(LINK)])  # duplicate link input, still one row
    mine = _rows_for(rows, SCHEME_ONDATE, ONDATE)
    assert len(mine) == 1
    assert mine[0]["status"] == "verified_same_source_row"
    assert (mine[0]["canonical_scheme"], mine[0]["canonical_id"]) == (SCHEME_HOLDER, HOLDER)
    assert not [r for r in rows if r["status"] == "unlinked_record_id"
                and (r["source_scheme"], r["source_id"]) == (SCHEME_ONDATE, ONDATE)]
    assert Canonicalizer(rows).canonical(SCHEME_ONDATE, ONDATE) == (SCHEME_HOLDER, HOLDER,
                                                                    "verified_same_source_row")


def test_verified_link_supersedes_an_inferred_match():
    # The record also matches a stable id exactly (date + shares + name),
    # which alone would yield an inferred link to a different target.
    # Verified source evidence is strictly stronger, so it must win, and
    # the inferred row must not survive alongside it.
    obs = _record_obs() + [dict(endpoint="shareholder_history", id_scheme=SCHEME_SHARE,
                                source_id=555001, row_date="2019-11-05", shares=70000,
                                percent=7.0, name="Test Holder")]
    names = {(SCHEME_ONDATE, ONDATE): "Test Holder", (SCHEME_SHARE, 555001): "Test Holder"}
    rows, _ = build_xref(obs, names, [LINK])
    mine = _rows_for(rows, SCHEME_ONDATE, ONDATE)
    assert len(mine) == 1 and mine[0]["status"] == "verified_same_source_row"
    assert (mine[0]["canonical_scheme"], mine[0]["canonical_id"]) == (SCHEME_HOLDER, HOLDER)


# ------------------------------------------- 2. get_xref is deterministic
def test_get_xref_returns_one_deterministic_row_for_verified_source(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    rows, _ = build_xref(_record_obs(), {(SCHEME_ONDATE, ONDATE): "Test Holder"}, [LINK])
    repo.replace_xref(INS, rows)
    first = repo.get_xref(INS)
    second = repo.get_xref(INS)
    assert first == second  # same rows, same order, on repeated reads
    mine = [x for x in first if (x["source_scheme"], x["source_id"]) == (SCHEME_ONDATE, ONDATE)]
    assert len(mine) == 1 and mine[0]["status"] == "verified_same_source_row"
    # A dict-by-source consumer (the pattern used in existing tests) now
    # has exactly one candidate to pick, so its result is order-independent.
    by_source = {(x["source_scheme"], x["source_id"]): x for x in first}
    assert by_source[(SCHEME_ONDATE, ONDATE)]["status"] == "verified_same_source_row"


# ---------------- 3. Excel meta, reconciliation and pipeline counts are clean
def test_downstream_counts_do_not_classify_verified_identity_as_unlinked(tmp_path):
    repo = Repository(connect(tmp_path / "t.sqlite"))
    rows, findings = build_xref(_record_obs(), {(SCHEME_ONDATE, ONDATE): "Test Holder"}, [LINK])
    repo.replace_xref(INS, rows)
    # Excel metadata line (exporters/excel.py): Counter over get_xref statuses.
    meta = Counter(x["status"] for x in repo.get_xref(INS))
    assert meta["unlinked_record_id"] == 0 and meta["verified_same_source_row"] == 1
    # Reconciliation generation: no false "no matching stable id" note.
    recon = build_reconciliation(INS, "test", [], [], [], rows, findings, [], "")
    assert not [i for i in recon if i.get("id_scheme") == SCHEME_ONDATE
                and i.get("shareholder_id") == ONDATE and "no matching stable id" in i["description"]]
    # Pipeline statistics lines: counts over the xref rows themselves.
    assert sum(1 for r in rows if r["status"] == "unlinked_record_id") == 0
    assert sum(1 for r in rows if r["status"] == "verified_same_source_row") == 1


# --------------------------------- 4+5. conflicts and genuinely unlinked
def test_conflicting_same_row_links_are_detected_not_silently_resolved():
    links = [LINK, dict(scheme_a=SCHEME_ONDATE, id_a=ONDATE, scheme_b=SCHEME_HOLDER, id_b=111,
                        basis="same_source_row")]
    rows, findings = build_xref(_record_obs(), {(SCHEME_ONDATE, ONDATE): "Test Holder"}, links)
    mine = _rows_for(rows, SCHEME_ONDATE, ONDATE)
    assert not [r for r in mine if r["status"] == "verified_same_source_row"]
    assert any(f["category"] == "conflicting_id_link" and f["shareholder_id"] == ONDATE
               for f in findings)
    # The earlier unlinked row survives, so the conflict is visible and the
    # record is not falsely verified to either target.
    assert len(mine) == 1 and mine[0]["status"] == "unlinked_record_id"
    assert Canonicalizer(rows).canonical(SCHEME_ONDATE, ONDATE)[2] == "unlinked_record_id"


def test_unverified_link_basis_is_not_promoted_to_verified():
    links = [dict(LINK, basis="unconfirmed")]
    rows, findings = build_xref(_record_obs(), {(SCHEME_ONDATE, ONDATE): "Test Holder"}, links)
    mine = _rows_for(rows, SCHEME_ONDATE, ONDATE)
    assert not [r for r in mine if r["status"] == "verified_same_source_row"]
    assert any(f["category"] == "unverified_id_link" for f in findings)
    assert len(mine) == 1 and mine[0]["status"] == "unlinked_record_id"


def test_genuinely_unlinked_identity_keeps_its_unlinked_row():
    rows, findings = build_xref(_record_obs(), {(SCHEME_ONDATE, ONDATE): "Test Holder"}, [])
    mine = _rows_for(rows, SCHEME_ONDATE, ONDATE)
    assert len(mine) == 1 and mine[0]["status"] == "unlinked_record_id"
    assert Canonicalizer(rows).canonical(SCHEME_ONDATE, ONDATE) == (SCHEME_ONDATE, ONDATE,
                                                                    "unlinked_record_id")
    # And its reconciliation note is still produced, unlike the verified case.
    recon = build_reconciliation(INS, "test", [], [], [], rows, findings, [], "")
    assert [i for i in recon if i.get("id_scheme") == SCHEME_ONDATE
            and i.get("shareholder_id") == ONDATE and "no matching stable id" in i["description"]]
