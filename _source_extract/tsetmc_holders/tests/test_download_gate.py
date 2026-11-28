"""Download eligibility gate: no option or other non-equity may enter the
collection pipeline; only verified ordinary TSE/IFB/IFB-Base shares may.

Covers the 14 required cases: the 8 named options blocked, ordinary TSE /
IFB / Base allowed, fund / debt / right blocked, ambiguous blocked,
--all and --symbol cannot bypass, no historical request for an excluded
instrument, and missing/invalid mapping refuses instead of falling back.
Also covers the eligibility pre-filter (moved from test_parallel.py when
parallel download was removed 2026-11-11): process_all drops ineligible
refs before processing, unknown instruments are classified via metadata
first, and --all uses the bounded worker orchestrator.
"""
import json
from decimal import Decimal

import httpx
import pytest

import collectors.pipeline as pipeline_mod
from collectors.pipeline import Pipeline
from database.repository import Repository
from database.sqlite import connect, connect_readonly
from main import main
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import InstrumentRef
from services.eligibility import EligibilityGate, MappingRefusal, require_mapping
from services.universe import Evidence, classify
from tests.conftest import INS, make_cfg
from utils.text import normalize_fa

MAPPING = {"BOARD_TSE": "TSE", "BOARD_IFB": "IFB", "BOARD_BASE": "IFB_BASE", "BOARD_OTHER": "OTHER"}

# Real titles/metadata from the production universe (2026-11-03 audit).
OPTIONS = [
    ("40820227471478144", "ضملت1027", "اختیارخ وبملت-2200-1405/10/23", "31", "call_option"),
    ("66842959293044220", "طملت1027", "اختیارف وبملت-2200-1405/10/23", "31", "put_option"),
    ("56954662775448971", "ضهرم8024", "اختیارخ اهرم-30000-1405/08/27", "3A", "call_option"),
    ("12116204032457467", "ضهرم8027", "اختیارخ اهرم-42000-1405/08/27", "3A", "call_option"),
    ("38431420463744448", "ضهرم8034", "اختیارخ اهرم-80000-1405/08/27", "3A", "call_option"),
    ("70160331666811226", "ضهرم9024", "اختیارخ اهرم-46000-1405/09/25", "3A", "call_option"),
    ("35875049744666675", "ضهرم9026", "اختیارخ اهرم-56000-1405/09/25", "3A", "call_option"),
    ("43382069589698085", "ضهمن9026", "اختیارخ خبهمن-1600-1405/09/25", "31", "call_option"),
]


def _ev(ins, symbol, name, label, flow, cgr=None, **kw):
    base = dict(ins_code=ins, symbol=symbol, name=name, flow_title=label, mw_flow=flow,
                cgr_val_cot=cgr, info_status="ok")
    base.update(kw)
    return Evidence(**base)


def _seed(repo, ev):
    repo.upsert_universe(ev, classify(ev, MAPPING))


def _no_network_client(cfg, repo):
    def _boom(request):
        raise AssertionError(f"unexpected network request: {request.url}")
    return TsetmcClient(cfg, repo, transport=httpx.MockTransport(_boom), sleep=lambda s: None)


def _pipe(cfg, repo, client):
    return Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, MAPPING))


def _fetch_log_count(repo):
    return repo.conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0]


# ------------------------------------------------------------------ 1, 2: named options
def test_gate_blocks_call_option_melt(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    ins, sym, title, cgr, _ = OPTIONS[0]
    _seed(repo, _ev(ins, sym, title, "BOARD_OTHER", 3, cgr))
    res = _pipe(cfg, repo, _no_network_client(cfg, repo)).process(sym)
    assert (res.status, res.gate_skipped, res.gate_category, res.gate_market) == (
        "skipped", True, "call_option", "OTHER")
    assert _fetch_log_count(repo) == 0
    assert repo.conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0] == 0


def test_gate_blocks_put_option_melt(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    ins, sym, title, cgr, _ = OPTIONS[1]
    _seed(repo, _ev(ins, sym, title, "BOARD_OTHER", 3, cgr))
    res = _pipe(cfg, repo, _no_network_client(cfg, repo)).process(sym)
    assert (res.status, res.gate_skipped, res.gate_category) == ("skipped", True, "put_option")
    assert _fetch_log_count(repo) == 0


# ------------------------------------------------------------------ 3: the other six
def test_gate_blocks_other_listed_options(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    for ins, sym, title, cgr, _ in OPTIONS[2:]:
        _seed(repo, _ev(ins, sym, title, "BOARD_OTHER", 3, cgr))
    pipe = _pipe(cfg, repo, _no_network_client(cfg, repo))
    for ins, sym, title, cgr, kind in OPTIONS[2:]:
        res = pipe.process(sym)
        assert (res.status, res.gate_skipped, res.gate_category) == ("skipped", True, kind), sym
        assert res.ins_code == ins
    assert _fetch_log_count(repo) == 0


# ------------------------------------------------------------------ 4, 5, 6: ordinary equities allowed
@pytest.mark.parametrize("label,flow", [("BOARD_TSE", 1), ("BOARD_IFB", 2), ("BOARD_BASE", 4)])
def test_gate_allows_ordinary_equity(env, label, flow):
    cfg, repo, client, _fake = env
    _seed(repo, _ev(INS, "تست", "شرکت تست", label, flow,
                   cgr=("N1" if label == "BOARD_TSE" else "F1" if label == "BOARD_IFB" else None)))
    res = Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, MAPPING)).process("تست")
    assert res.status == "completed", res.error
    assert res.gate_skipped is False


# ------------------------------------------------------------------ 7, 8, 9: fund / debt / right
def test_gate_allows_verified_etf_units_on_ifb(env):
    cfg, repo, client, _fake = env
    ev = _ev(INS, "ETF1", "صندوق س.بازده مانا-د", "BOARD_IFB", 2, etf_issued_units=5000)
    _seed(repo, ev)
    repo.upsert_company(InstrumentRef(INS, "ETF1", ev.name), normalize_fa("ETF1"), "test://etf")
    gate = EligibilityGate(repo, client, cfg, MAPPING)
    decision = gate.check(INS)
    assert (decision.eligible, decision.category, decision.market) == (True, "exchange_traded_fund", "IFB")
    result = Pipeline(cfg, repo, client, gate=gate).process(INS)
    assert result.status == "completed", result.error


def test_gate_still_blocks_non_etf_fund(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, _ev("33333333333333333", "FUND1", "صندوق س.بازده مانا-د", "BOARD_IFB", 2,
                    nav=Decimal("9.9")))
    res = _pipe(cfg, repo, _no_network_client(cfg, repo)).process("FUND1")
    assert (res.status, res.gate_category) == ("skipped", "investment_fund")
    assert _fetch_log_count(repo) == 0


def test_gate_blocks_debt_even_on_ifb_label(tmp_path):
    # A Murabaha bond on an IFB board: market membership must not override type.
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, _ev("44444444444444444", "DEBT1", "مرابحه كرمان موتور-سرآمد051223",
                    "BOARD_IFB", 2, "17"))
    res = _pipe(cfg, repo, _no_network_client(cfg, repo)).process("DEBT1")
    assert (res.status, res.gate_category) == ("skipped", "debt_security")
    assert _fetch_log_count(repo) == 0


def test_gate_blocks_subscription_right(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, _ev("55555555555555555", "RIGHT1", "ح. كوير تاير", "BOARD_TSE", 1))
    res = _pipe(cfg, repo, _no_network_client(cfg, repo)).process("RIGHT1")
    assert (res.status, res.gate_category) == ("skipped", "subscription_right")
    assert _fetch_log_count(repo) == 0


# ------------------------------------------------------------------ 10: ambiguous
def test_gate_blocks_ambiguous(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    _seed(repo, _ev("66666666666666666", "كيميا", "ص. معدني كيمياي زنجان گستران",
                    "BOARD_TSE", 1, "N1"))
    pipe = _pipe(cfg, repo, _no_network_client(cfg, repo))
    res = pipe.process("كيميا")
    assert (res.status, res.gate_skipped, res.gate_category) == ("skipped", True, "unclassified")
    # Unknown symbol, no client for metadata: fail closed, no requests.
    gate = EligibilityGate(repo, None, cfg, MAPPING)
    decision = gate.check("ناشناس")
    assert decision.eligible is False and decision.category == "unclassified"


# ------------------------------------------------------------------ 11: --all cannot bypass
def test_all_cannot_bypass_gate(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    elig_ins, opt_ins = "11111111111111111", OPTIONS[0][0]
    _seed(repo, _ev(elig_ins, "ELIG", "Company Elig", "BOARD_TSE", 1))
    _seed(repo, _ev(opt_ins, "ضملت1027", OPTIONS[0][2], "BOARD_OTHER", 3, "31"))
    for ins, sym in ((elig_ins, "ELIG"), (opt_ins, "ضملت1027")):
        repo.set_progress(ins, sym, "done", "completed", cfg.params_hash(), "{}")

    def handler(request):
        url = str(request.url)
        if "GetMarketWatch" in url:
            body = {"marketwatch": [
                {"insCode": elig_ins, "lva": "ELIG", "lvc": "Company Elig",
                 "insID": "IRO1TEST0001", "flow": 1},
                {"insCode": opt_ins, "lva": "ضملت1027", "lvc": OPTIONS[0][2],
                 "insID": "IRO9BMLT0R49", "flow": 3}]}
            return httpx.Response(200, json=body)
        raise AssertionError(f"unexpected network request: {url}")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    pipe = Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, MAPPING))
    seen = []
    results = pipe.process_all(on_complete=lambda r: seen.append(r.ins_code))
    # The pre-filter drops the refused option before the run starts, so
    # it never appears in the results at all -- not even as a
    # gate-skipped entry -- and only the eligible instrument is counted.
    assert [r.ins_code for r in results] == [elig_ins]
    assert results[0].status == "skipped" and results[0].gate_skipped is False  # completed earlier
    assert seen == [elig_ins]  # the refused option is never exported
    assert client.network_requests == 1  # only the market-watch list


# ------------------------------------------------------------------ 12: --symbol cannot bypass (main entry point)
def test_symbol_cannot_bypass_gate_via_main(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    ins, sym, title, cgr, _ = OPTIONS[0]
    _seed(repo, _ev(ins, sym, title, "BOARD_OTHER", 3, cgr))
    repo.conn.close()
    mapping_file = tmp_path / "markets.json"
    mapping_file.write_text(json.dumps({"flow_title_markets": MAPPING}), encoding="utf-8")
    rc = main(["--symbol", sym, "--db", str(cfg.db_path), "--log-dir", str(tmp_path / "log"),
               "--equity-markets", str(mapping_file)])
    assert rc == 1
    repo2 = Repository(connect_readonly(cfg.db_path))
    assert _fetch_log_count(repo2) == 0
    assert repo2.conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0] == 0


# ------------------------------------------------------------------ 13: no historical request for excluded
def test_no_historical_request_for_excluded_metadata_path(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    opt_ins, elig_ins = OPTIONS[0][0], "77777777777777777"
    seen_urls: list[str] = []

    def handler(request):
        url = str(request.url)
        seen_urls.append(url)
        if "GetMarketWatch" in url:
            body = {"marketwatch": [
                {"insCode": opt_ins, "lva": "ضملت1027", "lvc": OPTIONS[0][2],
                 "insID": "IRO9BMLT0R49", "flow": 3},
                {"insCode": elig_ins, "lva": "ELIG", "lvc": "Company Elig",
                 "insID": "IRO1TEST0001", "flow": 1}]}
            return httpx.Response(200, json=body)
        if f"GetInstrumentInfo/{opt_ins}" in url:
            return httpx.Response(200, json={"instrumentInfo": {
                "insCode": opt_ins, "lVal18AFC": "ضملت1027", "lVal30": OPTIONS[0][2],
                "flowTitle": "BOARD_OTHER", "cgrValCot": "31", "zTitad": 1000000}})
        if f"GetInstrumentInfo/{elig_ins}" in url:
            return httpx.Response(200, json={"instrumentInfo": {
                "insCode": elig_ins, "lVal18AFC": "ELIG", "lVal30": "Company Elig",
                "flowTitle": "BOARD_TSE", "cgrValCot": "N1", "zTitad": 1000000}})
        raise AssertionError(f"unexpected network request: {url}")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    gate = EligibilityGate(repo, client, cfg, MAPPING)
    d_opt = gate.check("ضملت1027")
    assert (d_opt.eligible, d_opt.category, d_opt.source) == (False, "call_option", "metadata")
    d_elig = gate.check("ELIG")
    assert (d_elig.eligible, d_elig.category) == (True, "ordinary_equity")
    assert repo.get_universe_row(opt_ins) is not None  # metadata classification stored
    # NB: the market-watch URL itself lives under ClosingPrice/, so the
    # forbidden list names the historical endpoints, not that prefix.
    assert not any(x in u for u in seen_urls
                   for x in ("GetClosingPriceDailyList", "Shareholder/",
                             "GetShareHolderHistory", "GetInstrumentHistory",
                             "GetPriceAdjustList", "ShareHolder.aspx"))
    assert all("GetMarketWatch" in u or "GetInstrumentInfo" in u for u in seen_urls)


# ------------------------------------------------------------------ 14: mapping refusal
def test_missing_or_invalid_mapping_refuses(tmp_path):
    with pytest.raises(MappingRefusal):
        require_mapping(tmp_path / "does-not-exist.json")
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"flow_title_markets": {}}), encoding="utf-8")
    with pytest.raises(MappingRefusal):
        require_mapping(empty)
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(MappingRefusal):
        require_mapping(bad_json)
    bad_value = tmp_path / "bad_value.json"
    bad_value.write_text(json.dumps({"flow_title_markets": {"X": "NOPE"}}), encoding="utf-8")
    with pytest.raises(MappingRefusal):
        require_mapping(bad_value)
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"flow_title_markets": MAPPING}), encoding="utf-8")
    assert require_mapping(good) == MAPPING
    # main() --all with a missing mapping refuses before any connection.
    rc = main(["--all", "--db", str(tmp_path / "t.sqlite"), "--log-dir", str(tmp_path / "log"),
               "--equity-markets", str(tmp_path / "does-not-exist.json")])
    assert rc == 1
    assert not (tmp_path / "t.sqlite").exists()


# ------------------------------------------------------- eligibility pre-filter
# (moved from test_parallel.py when parallel download was removed
# 2026-11-11; the pre-filter itself is unchanged)
def _mapping_file(tmp_path):
    path = tmp_path / "markets.json"
    path.write_text(json.dumps({"flow_title_markets": MAPPING}), encoding="utf-8")
    return path


def _seed_eligible_and_option(repo):
    _seed(repo, _ev(INS, "تست", "Test", "BOARD_TSE", 1))
    _seed(repo, _ev(OPTIONS[0][0], OPTIONS[0][1], OPTIONS[0][2], "BOARD_OTHER", 3, OPTIONS[0][3]))


def test_process_all_prefilters_ineligible_refs(env):
    cfg, repo, client, _fake = env
    _seed_eligible_and_option(repo)
    repo.upsert_company(InstrumentRef(INS, "تست", "Test"), normalize_fa("تست"), "test://")
    pipe = Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, MAPPING))
    opt_ins = OPTIONS[0][0]
    results = pipe.process_all(refs=[InstrumentRef(INS, "تست", "Test", flow=1),
                                     InstrumentRef(opt_ins, OPTIONS[0][1], OPTIONS[0][2], flow=3)])
    assert [r.ins_code for r in results] == [INS]
    assert results[0].status == "completed"
    assert not any(r.gate_skipped for r in results)
    rows = repo.conn.execute(
        "SELECT COUNT(*) FROM fetch_log WHERE ins_code=?", (opt_ins,)).fetchone()[0]
    assert rows == 0


def test_eligible_refs_without_gate_keeps_all(env):
    cfg, repo, client, _fake = env
    pipe = Pipeline(cfg, repo, client)
    refs = [InstrumentRef(INS, "تست", "Test", flow=1),
            InstrumentRef(OPTIONS[0][0], OPTIONS[0][1], OPTIONS[0][2], flow=3)]
    assert pipe.eligible_refs(refs) == refs


def test_eligible_refs_classifies_unknown_option_via_metadata(tmp_path):
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    opt_ins = "99999999999999999"

    def handler(request):
        url = str(request.url)
        if f"GetInstrumentInfo/{opt_ins}" in url:
            return httpx.Response(200, json={"instrumentInfo": {
                "insCode": opt_ins, "lVal18AFC": "ضتست9001",
                "lVal30": "اختیارخ تست-1000-14050817",
                "flowTitle": "BOARD_OTHER", "cgrValCot": "31", "zTitad": 1000000}})
        raise AssertionError(f"unexpected network request: {url}")

    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    pipe = Pipeline(cfg, repo, client, gate=EligibilityGate(repo, client, cfg, MAPPING))
    ref = InstrumentRef(opt_ins, "ضتست9001", "اختیارخ تست-1000-14050817", flow=3)
    assert pipe.eligible_refs([ref]) == []
    row = repo.get_universe_row(opt_ins)
    assert row is not None and row["kind"] == "call_option" and row["decision"] == "excluded"


def test_main_all_bounded_workers_prefilters_option(tmp_path, monkeypatch):
    """--all is sequential (parallel removed 2026-11-11) and still
    pre-filters: the option never gets a fetch, and no worker is spawned
    (no 'Parallel:' line in the parent log)."""
    cfg = make_cfg(tmp_path)
    repo = Repository(connect(cfg.db_path))
    ins, sym, title, cgr, _ = OPTIONS[0]
    _seed(repo, _ev(ins, sym, title, "BOARD_OTHER", 3, cgr))
    repo.conn.close()
    # The market-watch list is stubbed in the pipeline module's namespace
    # (process_all resolves it there, not in main).
    monkeypatch.setattr(pipeline_mod, "list_all_instruments",
                        lambda client, cfg: [InstrumentRef(ins, sym, title, flow=3)])
    rc = main(["--all", "--db", str(cfg.db_path),
               "--log-dir", str(tmp_path / "log"),
               "--equity-markets", str(_mapping_file(tmp_path)), "--workers", "2"])
    assert rc == 0
    repo2 = Repository(connect_readonly(cfg.db_path))
    assert repo2.conn.execute("SELECT COUNT(*) FROM fetch_log").fetchone()[0] == 0
    parent_log = (tmp_path / "log" / "pipeline.log").read_text(encoding="utf-8")
    assert "Parallel:" not in parent_log
    assert "Eligibility filter: kept 0 of 1 instruments" in parent_log
