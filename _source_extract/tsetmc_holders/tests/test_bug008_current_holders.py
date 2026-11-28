"""Regression tests for BUG-008: current-holder anchor dedup collapses
distinct holders with the same normalised name and share count.

Defect (Phase 1 audit): ``discover_holders`` in
``collectors/shareholders.py`` deduplicated the stored current-holder
anchors by ``(normalize_fa(row.name), shares)``.  Two distinct masked
individuals labelled ``شخص حقیقی`` with equal holdings on the latest
snapshot date therefore produced only one stored observation, even
though ``last_rows`` contained both rows and the two rows carry distinct
source ids (``shareHolderShareID``).

Why removing the dedup is safe — established by tracing the code, not
assumed:
* Observation persistence (``Repository.add_observation``) keys a row by
  ``(ins_code, endpoint, id_scheme, source_id, row_date)``.  Distinct
  share ids are therefore distinct stored rows; dropping the name+shares
  dedup cannot create a duplicate observation, and reprocessing the same
  list still returns ``'duplicate'`` for the same source id.
* Identity is never derived from names (``services/identity.py``,
  ``AGENTS.md``): two ids under one name stay separate unless one source
  row carried both ids (basis ``same_source_row``).
* ``services/xref.py:build_xref`` already refuses an ambiguous match:
  when a record matches more than one stable candidate on
  (date, shares, normalised name), it counts ``ambiguous`` and makes no
  proposal, so the record stays ``ambiguous_not_linked`` instead of being
  arbitrarily linked to whichever stable id was kept first.  The old
  dedup was therefore not needed to keep xref safe; it only hid the
  ambiguity by silently discarding one of the candidates.

"Aggregate-category handling" in these tests means: a single source row
is stored once, a repeated listing of the same source id is not
duplicated, and distinct source ids are never merged into one holder
merely because their displayed names agree.  No classification rule
(``utils.text.classify_shareholder``) is changed.

All databases are in-memory, all data synthetic, no live API: the
collector is driven with ``httpx.MockTransport`` and xref is exercised
directly on synthetic observation dicts.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx

from collectors.shareholders import discover_holders
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE
from services.xref import build_xref, merge_same_row_links
from tests.conftest import CISIN, INS, make_cfg

MASKED = "شخص حقيقي"  # Arabic yeh, as TSETMC sends it; normalises to "شخص حقیقی"
DATE = dt.date(2019, 11, 17)


def _last_row(sid, name, shares, hid=0):
    return {"shareHolderID": hid, "shareHolderName": name, "cIsin": CISIN, "dEven": 20191117,
            "numberOfShares": float(shares), "perOfShares": 5.0, "change": 1, "changeAmount": 0.0,
            "shareHolderShareID": sid}


def _discover(tmp_path, rows):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    from services.identity import IdentityService
    identity = IdentityService(repo, INS, "test")

    def handler(request):
        if "GetInstrumentShareHolderLast" in request.url.path:
            return httpx.Response(200, text=json.dumps({"shareHolder": rows}, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    issues = []
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity, [DATE],
                            lambda *a, **k: issues.append((a, k)))
    client.close()
    return repo, disc, issues


def _last_obs(repo):
    return [o for o in repo.get_observations(INS) if o["endpoint"] == "shareholder_last"]


def _stable(sid, shares, date=DATE, name=MASKED):
    return {"ins_code": INS, "endpoint": "shareholder_last", "id_scheme": SCHEME_SHARE, "source_id": sid,
            "row_date": date.isoformat(), "shares": shares, "name": name,
            "raw_holder_id": None, "raw_share_id": sid}


def _record(rid, shares, date=DATE, name=MASKED):
    return {"ins_code": INS, "endpoint": "shareholders_on_date", "id_scheme": SCHEME_ONDATE, "source_id": rid,
            "row_date": date.isoformat(), "shares": shares, "name": name,
            "raw_holder_id": None, "raw_share_id": None}


def _names(*keys):
    return {k: MASKED for k in keys}


# ------------------------------------------------------- 1. core defect
def test_two_masked_holders_equal_name_shares_both_preserved(tmp_path):
    repo, disc, _ = _discover(tmp_path, [_last_row(555003, MASKED, 100000), _last_row(555004, MASKED, 100000)])
    assert len(disc.last_rows) == 2
    obs = _last_obs(repo)
    assert {o["source_id"] for o in obs} == {555003, 555004}
    assert len(obs) == 2
    assert all(o["shares"] == 100000 for o in obs)


# ------------------------------------------- 2. reprocessing, no duplicates
def test_reprocessing_same_current_list_creates_no_duplicates(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    from services.identity import IdentityService
    identity = IdentityService(repo, INS, "test")
    rows = [_last_row(555003, MASKED, 100000), _last_row(555004, MASKED, 100000)]

    def handler(request):
        if "GetInstrumentShareHolderLast" in request.url.path:
            return httpx.Response(200, text=json.dumps({"shareHolder": rows}, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    for _ in range(2):
        discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity, [DATE],
                         lambda *a, **k: None)
    client.close()
    assert len(_last_obs(repo)) == 2  # persistence key is (endpoint, scheme, source_id, date)


# ------------------------------------------- 5. aggregate / repeated listing
def test_repeated_listing_of_same_source_id_is_not_duplicated(tmp_path):
    repo, _, _ = _discover(tmp_path, [_last_row(555003, MASKED, 100000), _last_row(555003, MASKED, 100000)])
    assert len(_last_obs(repo)) == 1


def test_same_name_different_shares_both_preserved(tmp_path):
    repo, _, _ = _discover(tmp_path, [_last_row(555003, MASKED, 100000), _last_row(555004, MASKED, 200000)])
    assert {o["source_id"] for o in _last_obs(repo)} == {555003, 555004}


def test_named_category_with_distinct_source_ids_both_preserved(tmp_path):
    # The old comment cited aggregate-style names (e.g. a pension fund) as
    # the reason for dedup.  Distinct source ids stay separate under the
    # identity rules even when the displayed name agrees; only a
    # same-source-row link may ever merge them, and none exists here.
    repo, _, _ = _discover(tmp_path, [_last_row(555005, "صندوق بازنشستگی کشوری", 500000),
                                      _last_row(555006, "صندوق بازنشستگی کشوری", 500000)])
    assert {o["source_id"] for o in _last_obs(repo)} == {555005, 555006}


# ------------------------------------------- 3. ambiguous match, not resolved
def test_ambiguous_record_is_not_arbitrarily_linked():
    obs = [_stable(555003, 100000), _stable(555004, 100000), _record(24000099, 100000)]
    names = _names((SCHEME_SHARE, 555003), (SCHEME_SHARE, 555004), (SCHEME_ONDATE, 24000099))
    rows, _ = build_xref(obs, names)
    by_source = {(r["source_scheme"], r["source_id"]): r for r in rows}
    record = by_source[(SCHEME_ONDATE, 24000099)]
    assert record["status"] == "ambiguous_not_linked"
    assert (record["canonical_scheme"], record["canonical_id"]) == (SCHEME_ONDATE, 24000099)
    assert not any(r["status"] == "inferred_exact_match" and r["canonical_id"] in (555003, 555004) for r in rows)
    # Both stable holders remain as themselves, neither merged into the other.
    assert by_source[(SCHEME_SHARE, 555003)]["status"] == "source_id"
    assert by_source[(SCHEME_SHARE, 555004)]["status"] == "source_id"


# ------------------------------------------- 4. unique match still works
def test_uniquely_supported_match_continues_to_link():
    obs = [_stable(555003, 100000, name="شرکت بی‌شناسه ب"),
           _record(24000099, 100000, name="شرکت بی‌شناسه ب")]
    names = {(SCHEME_SHARE, 555003): "شرکت بی‌شناسه ب", (SCHEME_ONDATE, 24000099): "شرکت بی‌شناسه ب"}
    rows, _ = build_xref(obs, names)
    by_source = {(r["source_scheme"], r["source_id"]): r for r in rows}
    record = by_source[(SCHEME_ONDATE, 24000099)]
    assert record["status"] == "inferred_exact_match"
    assert (record["canonical_scheme"], record["canonical_id"]) == (SCHEME_SHARE, 555003)


# ------------------------------------------- 6. verified link preserved
def test_verified_same_row_link_survives_ambiguous_name_shares():
    stable = _stable(555003, 100000)
    stable["raw_holder_id"] = 999
    obs = [stable, _stable(555004, 100000)]
    links = merge_same_row_links(obs, [])
    assert links == [dict(scheme_a=SCHEME_SHARE, id_a=555003, scheme_b=SCHEME_HOLDER, id_b=999,
                          basis="same_source_row")]
    names = _names((SCHEME_SHARE, 555003), (SCHEME_SHARE, 555004))
    rows, _ = build_xref(obs, names, links)
    by_source = {(r["source_scheme"], r["source_id"]): r for r in rows}
    assert by_source[(SCHEME_SHARE, 555003)]["status"] == "verified_same_source_row"
    assert (by_source[(SCHEME_SHARE, 555003)]["canonical_scheme"],
            by_source[(SCHEME_SHARE, 555003)]["canonical_id"]) == (SCHEME_HOLDER, 999)
    assert by_source[(SCHEME_SHARE, 555004)]["status"] == "source_id"
