"""Stage 40: shareholder-history outcome classification and recovery safety.

Phase A audit conclusion (see collectors/shareholder_history.py): the
Stage 38 status precedence was correct, source order and fallback
were correct, and coverage is written once per holder after all
sources, so no source overwrites another within a run.  The one
identified bug was reporting-only: attempt/gap text always said
"endpoint returned no rows" even when the endpoint had answered 404
(or parsed rows could not be persisted).  Stage 40 fixes that text
only; statuses, precedence, source order, retry policy, and the
--probe-record-ids default are unchanged.

Also verified and preserved by these tests (existing policy, not new
behaviour): holder_history coverage is never used as a skip gate, so
a failed holder is retry-eligible on the next run by construction --
and, under the same existing policy, confirmed-empty and not-found
holders are also re-attempted on every run (one request per holder
per run).  Adding a skip gate for empty/not_found would be a
collection-behaviour change and is NOT done here.

All data synthetic, all databases disposable/in-memory, all transport
mocked.  No live request, no production database.
"""
from __future__ import annotations

import json

import httpx

from collectors.pipeline import Pipeline
from collectors.shareholder_history import collect_holder_histories
from database.repository import Repository
from database.sqlite import connect
from exporters.excel import build_workbook
from providers.tsetmc.client import TsetmcClient
from services.identity import (SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE,
                               HolderKey, IdentityService)
from tests.conftest import CISIN, INS, make_cfg

COMPANY = {"ins_code": INS, "symbol": "test", "cisin": CISIN}
COMPANY_NO_CISIN = {"ins_code": INS, "symbol": "test"}


def _run(tmp_path, key, handler, company=None, links=(), **cfg_kw):
    cfg = make_cfg(tmp_path, **cfg_kw)
    repo = Repository(connect(":memory:"))
    for (a_scheme, a_id, b_scheme, b_id) in links:
        repo.add_link(INS, (a_scheme, a_id), (b_scheme, b_id), "same_source_row")
    identity = IdentityService(repo, INS, "test")
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    issues = []
    result = collect_holder_histories(client, repo, cfg, company or COMPANY_NO_CISIN,
                                      identity, {key}, lambda *a, **k: issues.append((a, k)))
    client.close()
    return result, repo, issues


def _cov(repo, key):
    return repo.get_coverage(INS, "holder_history").get(("holder_history", key.ref()), {})


def _hist_row(day, shares):
    return {"shareHolderID": 0, "shareHolderName": None, "cIsin": CISIN, "dEven": day,
            "numberOfShares": float(shares), "perOfShares": 1.0, "change": 1,
            "changeAmount": 0.0, "shareHolderShareID": 0}


def _api_handler(mode):
    """mode: 'empty' | 'not_found' | 'transport' | 'rows'."""
    def h(request):
        if "GetShareHolderHistory" in request.url.path:
            if mode == "empty":
                return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
            if mode == "not_found":
                return httpx.Response(404, text="nf")
            if mode == "transport":
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(200, text=json.dumps(
                {"shareHolder": [_hist_row(20191105, 100), _hist_row(20191106, 100)]}, ensure_ascii=False))
        return httpx.Response(404, text="nf")
    return h


def _legacy_text(rows):
    # Legacy ShareHolder.aspx format: "date,shares;..." then "#" + other holdings.
    return ";".join(f"{d},{s}" for d, s in rows) + "#"


def _obs(repo, endpoint="shareholder_history"):
    return [r for r in repo.get_observations(INS) if r["endpoint"] == endpoint]


# ------------------------------------------------------------------ cases

def test_api_200_zero_rows_is_empty(tmp_path):
    result, repo, _ = _run(tmp_path, HolderKey(SCHEME_SHARE, 555001), _api_handler("empty"))
    assert result == {}
    assert _cov(repo, HolderKey(SCHEME_SHARE, 555001))["status"] == "empty"


def test_api_404_and_legacy_success_is_ok(tmp_path):
    # Linked holder: API tried with share id 555001 (404), legacy tried
    # with holder id 62457 and returns rows.  The 404 must not label
    # the holder as having no history: the overall outcome is ok.
    def h(request):
        if request.url.host == "old.tsetmc.com":
            return httpx.Response(200, text=_legacy_text([(20191105, 60000), (20191106, 60000)]))
        return _api_handler("not_found")(request)
    result, repo, _ = _run(tmp_path, HolderKey(SCHEME_HOLDER, 62457), h, company=COMPANY,
                           links=[(SCHEME_SHARE, 555001, SCHEME_HOLDER, 62457)])
    assert result[HolderKey(SCHEME_HOLDER, 62457)] == 2
    assert _cov(repo, HolderKey(SCHEME_HOLDER, 62457))["status"] == "ok"
    assert len(_obs(repo, "legacy_shareholder")) == 2


def test_api_404_and_legacy_no_rows_is_not_found_with_honest_reason(tmp_path):
    def h(request):
        if request.url.host == "old.tsetmc.com":
            return httpx.Response(200, text=_legacy_text([]))
        return _api_handler("not_found")(request)
    result, repo, _ = _run(tmp_path, HolderKey(SCHEME_HOLDER, 62457), h, company=COMPANY,
                           links=[(SCHEME_SHARE, 555001, SCHEME_HOLDER, 62457)])
    assert result == {}
    cov = _cov(repo, HolderKey(SCHEME_HOLDER, 62457))
    assert cov["status"] == "not_found"
    # Stage 40 fix: the recorded reason must say 404, not "no rows".
    assert "404" in cov["detail"]
    gaps = [g for g in repo.get_gaps(INS) if g["endpoint"] == "shareholder_history"]
    assert gaps and "404" in gaps[0]["reason"]


def test_api_transport_failure_after_retries_is_failed(tmp_path):
    calls = []
    def h(request):
        calls.append(1)
        return _api_handler("transport")(request)
    result, repo, issues = _run(tmp_path, HolderKey(SCHEME_SHARE, 555001), h)
    assert result == {}
    assert _cov(repo, HolderKey(SCHEME_SHARE, 555001))["status"] == "failed"
    # Retried under the existing policy (max_retries=2 from make_cfg),
    # not a single attempt, and no extra request was added by Stage 40.
    assert len(calls) == 3
    assert any(i[0][1] == "history_fetch_failed" for i in issues)


def test_legacy_transport_failure_is_failed(tmp_path):
    # No link, so the API has no id; the legacy source is attempted and
    # fails at transport.  (API-no-id alone would be no_history_id;
    # the attempted legacy failure dominates, per precedence.)
    def h(request):
        if request.url.host == "old.tsetmc.com":
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(404, text="nf")
    result, repo, _ = _run(tmp_path, HolderKey(SCHEME_HOLDER, 62457), h, company=COMPANY)
    assert result == {}
    assert _cov(repo, HolderKey(SCHEME_HOLDER, 62457))["status"] == "failed"


def test_no_usable_history_capable_id_is_no_history_id(tmp_path):
    result, repo, _ = _run(tmp_path, HolderKey(SCHEME_HOLDER, 27549509), _api_handler("empty"))
    assert result == {}
    assert _cov(repo, HolderKey(SCHEME_HOLDER, 27549509))["status"] == "no_history_id"


def test_ondate_skipped_by_default_and_probed_only_with_flag(tmp_path):
    key = HolderKey(SCHEME_ONDATE, 888001)
    result, repo, _ = _run(tmp_path, key, _api_handler("rows"))
    assert result == {}
    assert _cov(repo, key)["status"] == "skipped_ondate"
    assert not [g for g in repo.get_gaps(INS) if g["shareholder_id"] == 888001]
    result2, repo2, _ = _run(tmp_path, key, _api_handler("rows"), probe_record_ids=True)
    assert result2[key] == 2
    assert _cov(repo2, key)["status"] == "ok"


def test_stored_history_preserved_when_later_attempt_fails(tmp_path):
    key = HolderKey(SCHEME_SHARE, 555001)
    result, repo, _ = _run(tmp_path, key, _api_handler("rows"))
    assert len(_obs(repo)) == 2
    # Second run, same repo, transport failure: coverage becomes failed,
    # but the previously stored history rows must still be there.
    # NOTE: force_refresh is required here, otherwise the first run's
    # successful 200 body is served from the 12 h cache and the
    # transport mock is never reached -- that cache interaction is
    # itself part of the behaviour pinned by the next test.
    identity = IdentityService(repo, INS, "test")
    cfg = make_cfg(tmp_path, force_refresh=True)
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_api_handler("transport")),
                          sleep=lambda s: None)
    result2 = collect_holder_histories(client, repo, cfg, COMPANY_NO_CISIN, identity, {key},
                                       lambda *a, **k: None)
    client.close()
    assert result2 == {}
    assert _cov(repo, key)["status"] == "failed"
    assert len(_obs(repo)) == 2, "a failed later attempt must not delete stored history"


def test_failed_retrieval_is_retry_eligible_on_next_run(tmp_path):
    key = HolderKey(SCHEME_SHARE, 555001)
    result, repo, _ = _run(tmp_path, key, _api_handler("transport"))
    assert _cov(repo, key)["status"] == "failed"
    identity = IdentityService(repo, INS, "test")
    cfg = make_cfg(tmp_path)
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_api_handler("rows")),
                          sleep=lambda s: None)
    result2 = collect_holder_histories(client, repo, cfg, COMPANY_NO_CISIN, identity, {key},
                                       lambda *a, **k: None)
    client.close()
    assert result2[key] == 2
    assert _cov(repo, key)["status"] == "ok"


def test_empty_and_not_found_are_reattempted_under_existing_policy(tmp_path):
    # Existing policy (no coverage gate for holder_history): a second
    # run re-evaluates an empty holder instead of skipping it.  This
    # test pins that policy as-is; it is not a new skip rule.  Two
    # layers are pinned separately, because they behave differently:
    # a plain second run is cache-served (no new network request
    # within the 12 h TTL), while a force-refresh run does hit the
    # network again -- so "re-attempted" is true at the evaluation
    # level in both cases, and true at the network level after the
    # TTL or under --force-refresh.
    key = HolderKey(SCHEME_SHARE, 555001)
    calls = []
    def h(request):
        calls.append(1)
        return _api_handler("empty")(request)
    result, repo, _ = _run(tmp_path, key, h)
    assert _cov(repo, key)["status"] == "empty"
    first_calls = len(calls)
    identity = IdentityService(repo, INS, "test")
    cfg = make_cfg(tmp_path)
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(h), sleep=lambda s: None)
    collect_holder_histories(client, repo, cfg, COMPANY_NO_CISIN, identity, {key},
                             lambda *a, **k: None)
    client.close()
    assert _cov(repo, key)["status"] == "empty"
    assert len(calls) == first_calls, "plain second run is cache-served within TTL"
    identity2 = IdentityService(repo, INS, "test")
    cfg2 = make_cfg(tmp_path, force_refresh=True)
    client2 = TsetmcClient(cfg2, repo, transport=httpx.MockTransport(h), sleep=lambda s: None)
    collect_holder_histories(client2, repo, cfg2, COMPANY_NO_CISIN, identity2, {key},
                             lambda *a, **k: None)
    client2.close()
    assert len(calls) > first_calls, "force-refresh run must hit the network again"
    assert _cov(repo, key)["status"] == "empty"


def test_pipeline_summary_denominators_and_metadata_consistent(env):
    """Mixed outcome through Pipeline: one holder's API history 500s
    (failed), the other succeeds (ok).  Stats must sum to the total,
    attempted must exclude only skipped_ondate (none here), and the
    exported metadata must mirror the same numbers."""
    cfg, repo, _env_client, fake = env
    fake.fail_history_for = {"555001"}
    res = Pipeline(cfg, repo, _env_client).process("تست")
    assert res.status == "completed", res.error
    stats = json.loads(repo.get_progress(INS)["detail"] or "{}")
    total = stats["holder_history_total"]
    assert total == 2, stats
    assert stats["holder_history_attempted"] == total
    assert stats["holder_history_skipped_ondate"] == 0
    summed = (stats["holder_history_ok"] + stats["holder_history_empty"] + stats["holder_history_not_found"]
              + stats["holder_history_no_history_id"] + stats["holder_history_failed"]
              + stats["holder_history_skipped_ondate"])
    assert summed == total, stats
    assert stats["holder_history_ok"] == 1 and stats["holder_history_failed"] == 1, stats
    wb = build_workbook(repo, cfg, {"ins_code": INS, "symbol": "تست", "cisin": CISIN})
    meta = {r[0]: r[1] for r in wb["metadata"].iter_rows(values_only=True) if r[0]}
    assert meta["run.holder_history_total"] == total
    assert meta["run.holder_history_attempted"] == total
    assert meta["run.holder_history_failed"] == 1
