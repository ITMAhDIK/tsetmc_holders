"""Incremental update (--update): re-enter a completed symbol and fetch
only what is not yet covered, instead of skipping it entirely.

Contract (see Config.incremental_update):
- Completed + identical params + --update -> re-enters (status
  completed); without the flag -> skipped, zero requests.
- The flag is NOT part of params_hash, so a later normal run still
  skips the symbol after an update run completed.
- Per-stage coverage rules are unchanged: covered final snapshot /
  History dates are never re-requested; only uncovered, failed,
  cooldown-expired, and non-final dates are.  Prices still arrive as
  one whole list (the endpoint has no date-range parameter) and holder
  history is still re-requested per current holder (the endpoint
  returns the holder's full series, so that is the only way new rows
  for an existing holder arrive) -- both documented, not changed.
- --update + --force-refresh / --recover-history / --export-only ->
  exit 2 from main().
- The eligibility gate still refuses an ineligible instrument under
  --update, even one completed by an earlier ungated run.
- --all and --download-equities/--resume-equities re-enter completed
  symbols under --update.
"""
import httpx
import pytest

from collectors.pipeline import Pipeline
from database.repository import Repository
from database.sqlite import connect
from main import main
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from services.eligibility import EligibilityGate
from services.equities import run_equities
from services.universe import Evidence, classify
from tests.conftest import CISIN, INS, make_cfg
import tests.conftest as conftest

MAPPING = {"BOARD_TSE": "TSE", "BOARD_IFB": "IFB", "BOARD_BASE": "IFB_BASE", "BOARD_OTHER": "OTHER"}


def _ev(ins, symbol, name, label, flow, cgr=None, **kw):
    base = dict(ins_code=ins, symbol=symbol, name=name, flow_title=label, mw_flow=flow,
                cgr_val_cot=cgr, info_status="ok")
    base.update(kw)
    return Evidence(**base)


def _seed(repo, ev):
    repo.upsert_universe(ev, classify(ev, MAPPING))


def _upd_cfg(tmp_path, **kw):
    kw.setdefault("incremental_update", True)
    return make_cfg(tmp_path, **kw)


# ------------------------------------------------------------------ skip vs re-enter
def test_completed_symbol_skipped_without_flag(env):
    cfg, repo, client, fake = env
    res = Pipeline(cfg, repo, client).process("تست")
    assert res.status == "completed", res.error
    calls_before = len(fake.calls)
    res2 = Pipeline(cfg, repo, client).process("تست")
    assert res2.status == "skipped"
    assert len(fake.calls) == calls_before


def test_update_reenters_completed_symbol(env):
    cfg, repo, client, fake = env
    res = Pipeline(cfg, repo, client).process("تست")
    assert res.status == "completed", res.error
    cfg_upd = _upd_cfg_from(cfg)
    res2 = Pipeline(cfg_upd, repo, client).process("تست")
    assert res2.status == "completed", res2.error
    assert res2.stats["incremental_update"] is True
    # Every snapshot date was covered-final in run 1, so run 2 requests
    # none of them; the loop still walks the calendar and counts skips.
    assert res2.stats["snapshot_requests"] == 0
    assert res2.stats["snapshot_skipped_covered"] == 9
    assert res2.holdings_rows > 0


def _upd_cfg_from(cfg):
    return make_cfg(cfg.db_path.parent, db_path=cfg.db_path, output_dir=cfg.output_dir,
                    log_dir=cfg.log_dir, min_interval_s=0.0, max_retries=2, backoff_base_s=0.0,
                    snapshot_mode="full", incremental_update=True)


def test_flag_not_in_params_hash_and_later_normal_run_still_skips(env):
    cfg, repo, client, fake = env
    assert make_cfg(cfg.db_path.parent).params_hash() == _upd_cfg_from(cfg).params_hash()
    assert Pipeline(cfg, repo, client).process("تست").status == "completed"
    assert Pipeline(_upd_cfg_from(cfg), repo, client).process("تست").status == "completed"
    calls_before = len(fake.calls)
    res = Pipeline(cfg, repo, client).process("تست")
    assert res.status == "skipped"
    assert len(fake.calls) == calls_before


# ------------------------------------------------------------------ only the new range
def test_update_fetches_only_new_dates(env, monkeypatch):
    cfg, repo, client, fake = env
    res = Pipeline(cfg, repo, client).process("تست")
    assert res.status == "completed", res.error
    old_dates = list(conftest.D)
    # Simulate "a day later": the price list gains one new exchange day,
    # and every cached body is expired, so run 2 must re-request the
    # volatile endpoints but must still not touch covered final dates.
    new_day = "20191118"
    monkeypatch.setattr(conftest, "D", old_dates + [new_day])
    monkeypatch.setattr(conftest, "PRICES", {**conftest.PRICES, new_day: 280})
    monkeypatch.setattr(conftest, "LAST_TRADE", {**conftest.LAST_TRADE, new_day: 279})
    monkeypatch.setattr(conftest, "A_SHARES", {**conftest.A_SHARES, new_day: 375000})
    monkeypatch.setattr(conftest, "B_SHARES", {**conftest.B_SHARES, new_day: 200000})
    repo.conn.execute("DELETE FROM http_cache")
    repo.conn.commit()
    calls_before = len(fake.calls)
    res2 = Pipeline(_upd_cfg_from(cfg), repo, client).process("تست")
    assert res2.status == "completed", res2.error
    assert res2.stats["snapshot_requests"] == 1
    assert res2.stats["snapshot_skipped_covered"] == 9
    assert repo.conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0] == 10
    run2_calls = fake.calls[calls_before:]
    # The new date is requested on both per-date stages...
    assert any(f"Shareholder/{INS}/{new_day}" in u for u in run2_calls)
    assert any(f"GetInstrumentHistory/{INS}/{new_day}" in u for u in run2_calls)
    # ...and no covered old date is requested on either stage.
    for d in old_dates:
        assert not any(f"Shareholder/{INS}/{d}" in u for u in run2_calls), d
        assert not any(f"GetInstrumentHistory/{INS}/{d}" in u for u in run2_calls), d
    # Documented boundary: holder history is still re-requested per
    # current holder, because the endpoint returns the full series.
    assert any("GetShareHolderHistory" in u and "555001" in u for u in run2_calls)
    assert any("GetShareHolderHistory" in u and "555002" in u for u in run2_calls)


# ------------------------------------------------------------------ entry points
def test_all_update_reenters_completed(env):
    cfg, repo, client, fake = env
    assert Pipeline(cfg, repo, client).process("تست").status == "completed"

    def handler(request):
        url = str(request.url)
        if "GetMarketWatch" in url:
            body = {"marketwatch": [{"insCode": INS, "lva": "تست", "lvc": "شرکت تست",
                                     "insID": CISIN, "flow": 1}]}
            return httpx.Response(200, json=body)
        return fake.handler(request)

    client2 = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    results = Pipeline(cfg, repo, client2).process_all()
    assert [r.status for r in results] == ["skipped"]
    results = Pipeline(_upd_cfg_from(cfg), repo, client2).process_all()
    assert [r.status for r in results] == ["completed"]


def test_run_equities_update_reenters_completed(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, _ev(INS, "تست", "شرکت تست", "BOARD_TSE", 1))
    repo.upsert_company(InstrumentRef(INS, "تست", "شرکت تست", CISIN), "تست", "test")
    repo.set_progress(INS, "تست", "done", "completed", cfg.params_hash(), "{}")
    wb = tmp_path / "wb.xlsx"
    wb.write_bytes(b"x")
    repo.set_export_status(INS, "تست", "TSE", "exported", str(wb), None)

    calls = []

    class R:
        def __init__(self):
            self.status, self.symbol, self.ins_code, self.error = "completed", "تست", INS, None

    def process_fn(ins_code):
        calls.append(ins_code)
        return R()

    summary = run_equities(repo, cfg, process_fn)
    assert calls == [] and summary["skipped"] == 1
    cfg_upd = make_cfg(tmp_path, incremental_update=True)
    summary = run_equities(repo, cfg_upd, process_fn)
    assert calls == [INS] and summary["downloaded"] == 1


def test_gate_still_refuses_completed_option_under_update(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    ins = "40820227471478144"
    _seed(repo, _ev(ins, "ضملت1027", "اختیارخ وبملت-2200-1405/10/23", "BOARD_OTHER", 3, "31"))
    repo.set_progress(ins, "ضملت1027", "done", "completed", cfg.params_hash(), "{}")

    def _boom(request):
        raise AssertionError(f"unexpected network request: {request.url}")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_boom), sleep=lambda s: None)
    cfg_upd = make_cfg(tmp_path, incremental_update=True)
    gate = EligibilityGate(repo, client, cfg_upd, MAPPING)
    res = Pipeline(cfg_upd, repo, client, gate=gate).process("ضملت1027")
    assert (res.status, res.gate_skipped, res.gate_category) == ("skipped", True, "call_option")
    assert repo.conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 0


# ------------------------------------------------------------------ CLI validation
@pytest.mark.parametrize("extra", [
    ["--force-refresh"],
    ["--recover-history"],
    ["--export-only"],
])
def test_update_rejected_combinations(extra):
    rc = main(["--symbol", "تست", "--update"] + extra)
    assert rc == 2
