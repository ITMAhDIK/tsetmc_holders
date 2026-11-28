"""Stage 39: targeted recovery of sticky empty shareholder snapshots.

Design under test (see collectors/shareholders.py for the full rationale):
  CLI: --refetch-empty-snapshots (Config.refetch_empty_snapshots, off
  by default, not part of params_hash; Pipeline.process() treats it as
  an exception to the completed-skip so a completed symbol re-enters).
  Selection: this run's snapshot_dates intersected with coverage
  "empty" for shareholders_on_date.  "ok" dates, other endpoints, and
  empty dates outside scope are never selected.
  Cache: selected dates are fetched with the existing cache="none"
  policy (no cache read, no cache write, no cache row deleted or
  rewritten for any URL).  All other dates keep forever/ttl.
  Safety: discover_holders never deletes observations.  A successful
  refetch stores rows through the ordinary path and then sets coverage
  "ok"; a failed refetch sets "failed"/"unparseable" (distinct from
  "empty") and leaves stored records untouched; an empty-again refetch
  keeps "empty" and re-adds its gap.
  Gaps: per-run direct gap rows are deleted by clear_run_artifacts at
  the next run's start, but the exported data_gaps sheet also derives
  rows from coverage, so a skipped-covered empty still appears there
  after a resumed run; a date requested in the current run appears
  exactly once (coverage row deduped against the direct row).

All data synthetic, all databases disposable/in-memory, all transport
mocked.  No live request, no production database.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx

from collectors.pipeline import Pipeline
from collectors.shareholders import discover_holders
from database.repository import Repository
from database.sqlite import connect
from exporters.excel import build_workbook
from providers.tsetmc.client import TsetmcClient
from services.identity import IdentityService
from tests.conftest import CISIN, INS, make_cfg

EMPTY_DATE = dt.date(2019, 11, 5)   # final (older than today-5d) by any run date here
OK_DATE = dt.date(2019, 11, 6)
OTHER_DATE = dt.date(2019, 11, 7)


def _row(day, sid=777001):
    return {"shareHolderID": 0, "shareHolderName": "H", "cIsin": CISIN, "dEven": int(day.strftime("%Y%m%d")),
            "numberOfShares": 100.0, "perOfShares": 1.0, "change": 1, "changeAmount": 0.0,
            "shareHolderShareID": sid}


def _setup(tmp_path, empty_dates, ok_dates=(), **cfg_kw):
    """Repo with preset snapshot coverage; returns (cfg, repo, identity)."""
    cfg = make_cfg(tmp_path, **cfg_kw)
    repo = Repository(connect(":memory:"))
    for d in empty_dates:
        repo.set_coverage(INS, "shareholders_on_date", f"dEven:{d.strftime('%Y%m%d')}", "empty", 0,
                          "HTTP 200 with zero holders")
    for d in ok_dates:
        repo.set_coverage(INS, "shareholders_on_date", f"dEven:{d.strftime('%Y%m%d')}", "ok", 3)
    # An unrelated endpoint's empty coverage for the same date must never
    # make that endpoint (or this date, via that endpoint) a refetch target.
    repo.set_coverage(INS, "instrument_history", f"dEven:{EMPTY_DATE.strftime('%Y%m%d')}", "empty", 0,
                      "valid response, zTitad is 0/absent")
    return cfg, repo, IdentityService(repo, INS, "test")


def _discover(cfg, repo, identity, dates, handler):
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    calls = []
    disc = discover_holders(client, repo, cfg, {"ins_code": INS, "symbol": "test"}, identity, dates,
                            lambda *a, **k: None)
    client.close()
    return disc, repo


def _handler(mode, calls):
    """mode per date: 'rows' | 'empty' | 'transport' | 'badjson'."""
    def h(request):
        p = request.url.path.replace("/api/", "", 1)
        calls.append(p)
        if p.startswith("Shareholder/GetInstrumentShareHolderLast/"):
            return httpx.Response(200, text=json.dumps({"shareHolder": []}, ensure_ascii=False))
        if p.startswith("Shareholder/"):
            day = p.split("/")[-1]
            m = mode.get(day, "rows")
            if m == "empty":
                return httpx.Response(200, text=json.dumps({"shareShareholder": []}, ensure_ascii=False))
            if m == "transport":
                return httpx.Response(502, text="bad gateway")
            if m == "badjson":
                # Valid JSON but missing the shareShareholder wrapper, so
                # the parser raises ParseError (a 200 with a non-JSON
                # body, by contrast, is a client-level failure and maps
                # to "failed", not "unparseable" -- existing behaviour).
                return httpx.Response(200, text=json.dumps({"wrongKey": []}, ensure_ascii=False))
            return httpx.Response(200, text=json.dumps({"shareShareholder": [_row(dt.date(2019, 11, int(day[-2:])))]}, ensure_ascii=False))
        return httpx.Response(404, text="nf")
    return h


def _cov(repo, endpoint, date):
    return repo.get_coverage(INS, endpoint).get((endpoint, f"dEven:{date.strftime('%Y%m%d')}"), {})


def _obs_dates(repo):
    return {r["row_date"] for r in repo.get_observations(INS) if r["endpoint"] == "shareholders_on_date"}


# ------------------------------------------------------------ selection

def test_empty_final_date_selected_by_opt_in_mode(tmp_path):
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "rows"}, calls))
    assert disc.refetch_empty_selected == 1 and disc.refetch_empty_requested == 1
    assert any("20191105" in c for c in calls), "selected date must actually be requested"
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "ok"
    assert "2019-11-05" in _obs_dates(repo)


def test_ok_date_not_selected(tmp_path):
    cfg, repo, identity = _setup(tmp_path, [], ok_dates=[OK_DATE], refetch_empty_snapshots=True)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [OK_DATE], _handler({}, calls))
    assert disc.refetch_empty_selected == 0 and disc.refetch_empty_requested == 0
    assert not any("20191106" in c and "Shareholder/123" in c for c in calls)
    assert _cov(repo, "shareholders_on_date", OK_DATE)["status"] == "ok"


def test_unrelated_endpoint_not_selected_and_empty_outside_scope_not_selected(tmp_path):
    # instrument_history empty coverage exists for EMPTY_DATE, but the
    # snapshot scope contains only OTHER_DATE (no snapshot coverage).
    # Nothing must be selected, and no history request must be made.
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [OTHER_DATE], _handler({}, calls))
    assert disc.refetch_empty_selected == 0 and disc.refetch_empty_requested == 0
    assert not any("GetInstrumentHistory" in c for c in calls)
    assert _cov(repo, "instrument_history", EMPTY_DATE)["status"] == "empty"


def test_normal_run_without_flag_skips_empty_final_date(tmp_path):
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE])
    assert cfg.refetch_empty_snapshots is False
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "rows"}, calls))
    assert disc.skipped_covered == 1 and disc.refetch_empty_selected == 0
    assert not any("20191105" in c and "Shareholder/123" in c for c in calls)
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "empty"
    assert "2019-11-05" not in _obs_dates(repo)


def test_force_refresh_behavior_unchanged(tmp_path):
    # --force-refresh already requests everything regardless of the flag;
    # the targeted mode is inert under it (selection is not computed, and
    # the ordinary forever/ttl cache policy applies, not cache="none").
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], force_refresh=True)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "rows"}, calls))
    assert disc.skipped_covered == 0 and disc.refetch_empty_selected == 0
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "ok"


# ------------------------------------------------------------- outcomes

def test_empty_then_empty_keeps_empty_and_gap(tmp_path):
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "empty"}, calls))
    assert disc.empty_responses == 1
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "empty"
    gaps = [g for g in repo.get_gaps(INS) if g["endpoint"] == "shareholders_on_date"]
    assert any(g["date_from"] == "2019-11-05" for g in gaps)


def test_transport_error_preserves_records_and_records_failure(tmp_path):
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    # A valid stored record from another date/endpoint must survive.
    repo.add_observation(dict(ins_code=INS, endpoint="shareholders_on_date", source_url="u",
                              request_ref="dEven:20191106", row_date="2019-11-06",
                              id_scheme="share_id", source_id=777001, shares=100,
                              raw={}, retrieved_at="2026-01-01T00:00:00Z"))
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "transport"}, calls))
    assert disc.failed == 1
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "failed"
    assert "2019-11-06" in _obs_dates(repo), "failed refetch must not delete stored records"


def test_parse_error_preserves_records_and_records_failure(tmp_path):
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    repo.add_observation(dict(ins_code=INS, endpoint="shareholders_on_date", source_url="u",
                              request_ref="dEven:20191106", row_date="2019-11-06",
                              id_scheme="share_id", source_id=777001, shares=100,
                              raw={}, retrieved_at="2026-01-01T00:00:00Z"))
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "badjson"}, calls))
    assert disc.failed == 1
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "unparseable"
    assert "2019-11-06" in _obs_dates(repo)


def test_empty_then_nonempty_resolves_gap_after_clear(tmp_path):
    # Mirrors the pipeline order: clear_run_artifacts deletes the old
    # per-run gap, then a successful refetch adds no new gap for it.
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    repo.add_gap(ins_code=INS, date_from="2019-11-05", date_to="2019-11-05",
                 reason="snapshot returned no holders", endpoint="shareholders_on_date")
    repo.clear_run_artifacts(INS)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "rows"}, calls))
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "ok"
    assert not [g for g in repo.get_gaps(INS) if g["date_from"] == "2019-11-05"]


# ---------------------------------------------------------------- cache

def test_cache_bypassed_only_for_selected_requests(tmp_path):
    from providers.tsetmc import endpoints as ep
    cfg, repo, identity = _setup(tmp_path, [EMPTY_DATE], refetch_empty_snapshots=True)
    url = ep.shareholders_on_date(cfg, INS, 20191105)
    stale_body = json.dumps({"shareShareholder": []}, ensure_ascii=False)
    repo.cache_put(url, 200, stale_body)
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "rows"}, calls))
    # The network response (rows) was used, not the cached empty body.
    assert "2019-11-05" in _obs_dates(repo)
    # cache="none" neither read (rows, not stale empty) nor wrote: the
    # stale cached body is still exactly what was seeded, untouched.
    assert repo.cache_get(url)[1] == stale_body
    # And the coverage-based skip, not the cache, governs the next run:
    assert _cov(repo, "shareholders_on_date", EMPTY_DATE)["status"] == "ok"


# ------------------------------------------------------- export / resume

def test_exported_gap_sheet_shows_skipped_empty_after_resume_once(tmp_path):
    # First run: date requested and empty (direct gap + coverage row).
    cfg, repo, identity = _setup(tmp_path, [])
    calls = []
    disc, repo = _discover(cfg, repo, identity, [EMPTY_DATE], _handler({"20191105": "empty"}, calls))
    wb = build_workbook(repo, cfg, {"ins_code": INS, "symbol": "test", "cisin": CISIN})
    # Count precisely: rows whose endpoint column is shareholders_on_date
    # or whose field is "holder list" and whose date cell is the Jalali
    # rendering of 2019-11-05 (1398/08/14, slash format).
    jal = "1398/08/14"
    matching = [r for r in wb["data_gaps"].iter_rows(values_only=True)
                if r[1] == jal and r[9] == "shareholders_on_date" or (r[1] == jal and r[3] == "holder list")]
    assert len(matching) == 1, f"requested-empty date must appear exactly once, got {matching}"
    # Resumed run: clear per-run gaps (pipeline order), skip the date,
    # and the sheet must STILL show it exactly once via coverage.
    repo.clear_run_artifacts(INS)
    cfg2, repo2, identity2 = cfg, repo, IdentityService(repo, INS, "test")
    disc2, _ = _discover(cfg2, repo2, identity2, [EMPTY_DATE], _handler({"20191105": "rows"}, []))
    assert disc2.skipped_covered == 1
    assert repo2.get_gaps(INS) == [], "per-run table correctly holds no gap for a skipped date"
    wb2 = build_workbook(repo2, cfg2, {"ins_code": INS, "symbol": "test", "cisin": CISIN})
    matching2 = [r for r in wb2["data_gaps"].iter_rows(values_only=True)
                 if r[1] == jal and r[9] == "shareholders_on_date" or (r[1] == jal and r[3] == "holder list")]
    assert len(matching2) == 1, f"skipped-covered empty must still appear once after resume, got {matching2}"


# ------------------------------------------------------------- pipeline

def test_pipeline_refetch_reenters_completed_symbol(env):
    """End to end: a completed symbol with one empty snapshot is
    re-entered only when the flag is on, the empty date is recovered,
    and the stats + workbook reflect it.  The atomic export path
    (build_workbook) is exercised, unchanged."""
    cfg, repo, _env_client, fake = env
    original = fake.handler

    def empty_handler(request):
        p = request.url.path.replace("/api/", "", 1)
        if p.startswith("Shareholder/") and not p.startswith("Shareholder/Get"):
            day = p.split("/")[-1]
            if day == "20191117":
                return httpx.Response(200, text=json.dumps({"shareShareholder": []}, ensure_ascii=False))
        return original(request)

    client1 = TsetmcClient(cfg, repo, transport=httpx.MockTransport(empty_handler), sleep=lambda s: None)
    res1 = Pipeline(cfg, repo, client1).process("تست")
    client1.close()
    assert res1.status == "completed", res1.error
    stats1 = json.loads(repo.get_progress(INS)["detail"] or "{}")
    assert stats1["snapshot_empty"] >= 1
    assert repo.get_coverage(INS, "shareholders_on_date")[("shareholders_on_date", "dEven:20191117")]["status"] == "empty"

    import dataclasses
    cfg2 = dataclasses.replace(cfg, refetch_empty_snapshots=True)
    client2 = TsetmcClient(cfg2, repo, transport=httpx.MockTransport(original), sleep=lambda s: None)
    res2 = Pipeline(cfg2, repo, client2).process("تست")
    client2.close()
    assert res2.status == "completed", res2.error
    assert res2.status != "skipped", "refetch flag must defeat the completed-skip"
    stats2 = json.loads(repo.get_progress(INS)["detail"] or "{}")
    assert stats2["snapshot_refetch_empty_selected"] >= 1
    assert stats2["snapshot_refetch_empty_requested"] >= 1
    assert repo.get_coverage(INS, "shareholders_on_date")[("shareholders_on_date", "dEven:20191117")]["status"] == "ok"
    wb = build_workbook(repo, cfg2, {"ins_code": INS, "symbol": "تست", "cisin": CISIN})
    meta = {r[0]: r[1] for r in wb["metadata"].iter_rows(values_only=True) if r[0]}
    assert "run.snapshot_refetch_empty_requested" in meta
