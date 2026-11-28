"""Regression tests for BUG-010 and BUG-011: current-holder anchor dating
and snapshot-free holders.

BUG-010 — the current-holder anchor in ``discover_holders`` was stored
on ``snapshot_dates[-1]`` (the latest *historical* snapshot date),
ignoring the date the source row itself carries.  Every other
collector trusts the source row's date: history rows are stored on
``r.data_date`` (``collectors/shareholder_history.py``) and snapshot
rows on ``row.data_date or day`` (``collectors/shareholders.py``,
snapshot loop).  The current-list endpoint
``GetInstrumentShareHolderLast/{insCode}`` takes no date parameter, so
its rows are "current" as of the list itself, and the only date the
source attaches to a row is its ``dEven`` (``HolderRow.data_date``).
That is therefore the anchor date, by the same rule as every other
collector — not ``cfg.to_date`` (a user filter bound, not a source
date; it may be None, and using it would still fabricate an observation
on a date the source did not claim) and not the fetch date as primary
(the source date is more specific: e.g. a weekend fetch of a list
disclosed on the previous trading day).  Only when ``data_date`` is
None (``dEven`` missing/0) is the retrieval date used as fallback,
because a current list is current as of retrieval and no snapshot date
is involved at all.

BUG-011 — the anchor block was guarded by ``if disc.last_rows and
snapshot_dates``, so with ``snapshot_mode=none`` (``snapshot_dates``
empty) no anchor observation was stored at all.  ``build_from_observations``
iterates ``obs_by_key`` only, and the shareholders sheet is built from
``shareholder_company`` rows created by ``touch_seen`` in that same
loop, so a holder known only from ``shareholder_last`` vanished from
both the holdings rows and the shareholders sheet.  Fixing the anchor
storage (date + no snapshot guard) fixes the build output without any
separate build change: the anchor observation enters ``obs_by_key``,
produces exactly one dated holdings row on its source date (the
observation itself, not fabricated history), and ``touch_seen`` gives
the holder a ``shareholder_company`` row, i.e. a shareholders-sheet
entry.  No historical series is manufactured: a snapshot-free holder
gets one row, on its anchor date, and nothing else.

All databases are in-memory, all data synthetic, no live API: the
collector is driven with ``httpx.MockTransport`` and the build stage
is exercised directly on the stored observations.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx

from collectors.pipeline import build_from_observations
from collectors.shareholders import discover_holders
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE, IdentityService
from services.xref import build_xref, merge_same_row_links
from tests.conftest import CISIN, INS, make_cfg

NAME = "بانك صادرات ايران"


def _last_row(sid, shares, deven, hid=0, name=NAME):
    return {"shareHolderID": hid, "shareHolderName": name, "cIsin": CISIN, "dEven": deven,
            "numberOfShares": float(shares), "perOfShares": 5.0, "change": 1, "changeAmount": 0.0,
            "shareHolderShareID": sid}


def _discover(tmp_path, rows, snapshot_dates):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")

    def handler(request):
        if "GetInstrumentShareHolderLast" in request.url.path:
            return httpx.Response(200, text=json.dumps({"shareHolder": rows}, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity, snapshot_dates,
                            lambda *a, **k: None)
    client.close()
    return cfg, repo, disc


def _last_obs(repo):
    return [o for o in repo.get_observations(INS) if o["endpoint"] == "shareholder_last"]


# ------------------------------------------------------- BUG-010, core
def test_anchor_uses_source_row_date_not_latest_snapshot_date(tmp_path):
    # Latest historical snapshot is 2019-11-17, but the current list is
    # dated 2019-11-20 (shares changed after the last snapshot).
    _, repo, _ = _discover(tmp_path, [_last_row(555001, 375000, 20191120)],
                           [dt.date(2019, 11, 5), dt.date(2019, 11, 17)])
    obs = _last_obs(repo)
    assert len(obs) == 1
    assert obs[0]["row_date"] == "2019-11-20"
    assert obs[0]["source_id"] == 555001


def test_anchor_with_past_to_date_is_not_backdated_to_snapshot(tmp_path):
    # --to-date in the past: snapshots only up to 2019-11-05, but the
    # current list is dated 2019-11-17.  Storing it on 2019-11-05 would
    # falsely claim those shares were held on that past date.
    _, repo, _ = _discover(tmp_path, [_last_row(555001, 375000, 20191117)],
                           [dt.date(2019, 11, 5)])
    assert _last_obs(repo)[0]["row_date"] == "2019-11-17"


def test_anchor_without_source_date_falls_back_to_retrieval_not_snapshot(tmp_path):
    # dEven 0 -> data_date None.  The list is current as of retrieval;
    # falling back to a (possibly past) snapshot date would reintroduce
    # BUG-010 for exactly these rows.  The stored date is therefore
    # today (the retrieval date), and it is never a snapshot date from
    # the past unless today happens to be one.
    _, repo, _ = _discover(tmp_path, [_last_row(555001, 375000, 0)],
                           [dt.date(2019, 11, 5), dt.date(2019, 11, 17)])
    obs = _last_obs(repo)
    assert len(obs) == 1
    # Stage 42: the implementation documents the retrieval date as
    # UTC (collectors/shareholders.py, anchor_date = row.data_date or
    # UTC retrieval date).  The old assertion used the LOCAL date, so
    # it failed between 00:00 and 03:30 local time (UTC day is the
    # previous day) while the stored value was correct.  Asserting the
    # UTC date makes the test deterministic in every timezone.
    assert obs[0]["row_date"] == dt.datetime.now(dt.timezone.utc).date().isoformat()


# ------------------------------------------------------- BUG-011, core
def test_snapshot_mode_none_holder_gets_an_anchor(tmp_path):
    _, repo, disc = _discover(tmp_path, [_last_row(555001, 375000, 20191117)], [])
    assert len(disc.last_rows) == 1
    obs = _last_obs(repo)
    assert len(obs) == 1
    assert obs[0]["row_date"] == "2019-11-17"


def test_snapshot_mode_none_holder_appears_in_build_output(tmp_path):
    cfg, repo, _ = _discover(tmp_path, [_last_row(555001, 375000, 20191117)], [])
    repo.upsert_company(InstrumentRef(INS, "test", "شرکت تست", CISIN, 1_000_000), "test", "u")
    company = repo.get_company(INS)
    build_from_observations(cfg, repo, company, {}, [], [], [], True, {}, lambda *a, **k: None, [], "x")
    holdings = repo.get_holdings(INS)
    assert len(holdings) == 1
    assert holdings[0]["date"] == "2019-11-17"
    assert holdings[0]["shares"] == 375000
    assert holdings[0]["data_available"] == 1
    # Shareholders sheet presence: shareholder_company row via touch_seen.
    sheet = repo.get_company_shareholders(INS)
    assert [(s["id_scheme"], s["shareholder_id"]) for s in sheet] == [(SCHEME_SHARE, 555001)]
    assert sheet[0]["first_seen_date"] == "2019-11-17" and sheet[0]["last_seen_date"] == "2019-11-17"


# ------------------------------------------------------- 3. reprocessing
def test_reprocessing_anchor_creates_no_duplicate(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(":memory:"))
    identity = IdentityService(repo, INS, "test")
    rows = [_last_row(555001, 375000, 20191120)]

    def handler(request):
        if "GetInstrumentShareHolderLast" in request.url.path:
            return httpx.Response(200, text=json.dumps({"shareHolder": rows}, ensure_ascii=False))
        return httpx.Response(404, text="nf")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    for _ in range(2):
        discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity,
                         [dt.date(2019, 11, 5), dt.date(2019, 11, 17)], lambda *a, **k: None)
    client.close()
    assert len(_last_obs(repo)) == 1
    assert _last_obs(repo)[0]["row_date"] == "2019-11-20"


# ------------------------------------------------------- 4. xref under corrected dates
def test_xref_matches_record_on_corrected_anchor_date_only():
    # Record on 2019-11-20 matches the corrected anchor; it must NOT
    # also match on the old (wrong) 2019-11-17 date, and a unique
    # non-masked match on the corrected date still links.
    anchor = {"ins_code": INS, "endpoint": "shareholder_last", "id_scheme": SCHEME_SHARE, "source_id": 555001,
              "row_date": "2019-11-20", "shares": 375000, "name": NAME, "raw_holder_id": None, "raw_share_id": 555001}
    record = {"ins_code": INS, "endpoint": "shareholders_on_date", "id_scheme": SCHEME_ONDATE, "source_id": 24000010,
              "row_date": "2019-11-20", "shares": 375000, "name": NAME, "raw_holder_id": None, "raw_share_id": None}
    names = {(SCHEME_SHARE, 555001): NAME, (SCHEME_ONDATE, 24000010): NAME}
    rows, _ = build_xref([anchor, record], names)
    by_source = {(r["source_scheme"], r["source_id"]): r for r in rows}
    assert by_source[(SCHEME_ONDATE, 24000010)]["status"] == "inferred_exact_match"
    assert by_source[(SCHEME_ONDATE, 24000010)]["canonical_id"] == 555001


# ------------------------------------------------------- 5. BUG-009 boundary, not regressed
def test_holders_with_history_boundary_uses_canonical_rows(tmp_path):
    # BUG-009 (not fixed here): current_holder_keys are stable share ids,
    # holdings rows are keyed by canonical id after a same-row link.  The
    # correct comparison is canonical-to-canonical; this test pins the
    # boundary at the build level so the anchor change does not silently
    # alter it: a holder linked share_id->holder_id gets its holdings
    # rows under the canonical holder id, and the stable id alone has
    # no separate holdings rows.
    cfg, repo, _ = _discover(tmp_path, [_last_row(555001, 375000, 20191117, hid=999)], [])
    repo.upsert_company(InstrumentRef(INS, "test", "شرکت تست", CISIN, 1_000_000), "test", "u")
    company = repo.get_company(INS)
    build_from_observations(cfg, repo, company, {}, [], [], [], True, {}, lambda *a, **k: None, [], "x")
    holdings = repo.get_holdings(INS)
    assert [(h["id_scheme"], h["shareholder_id"]) for h in holdings] == [(SCHEME_HOLDER, 999)]
    # The same-row link itself is preserved (BUG-002), not lost by the
    # anchor change.
    links = merge_same_row_links(repo.get_observations(INS), repo.get_links(INS))
    assert any(l["id_a"] == 555001 and l["id_b"] == 999 for l in links)


# ------------------------------------------------------- 6. BUG-016 behaviour unchanged
def test_observation_update_replaces_shares_only_dedup(tmp_path):
    # BUG-016 FIXED (Stage 18): this test previously pinned the old
    # shares-only contract — a re-fetch with identical shares but a
    # different percent returned 'duplicate' and kept the first row.
    # The new contract is: same key + same shares + changed non-key
    # field → 'updated', updated in place, still exactly one row.
    # The anchor itself (date, source_id) is unchanged by this update.
    _, repo, _ = _discover(tmp_path, [_last_row(555001, 375000, 20191117)], [])
    result = repo.add_observation(dict(ins_code=INS, endpoint="shareholder_last", source_url="u",
                                       row_date="2019-11-17", id_scheme=SCHEME_SHARE, source_id=555001,
                                       name=NAME, shares=375000, percent=9.9, raw={}))
    assert result == "updated"
    assert _last_obs(repo)[0]["percent"] == 9.9
    assert _last_obs(repo)[0]["row_date"] == "2019-11-17"
    assert len(_last_obs(repo)) == 1
