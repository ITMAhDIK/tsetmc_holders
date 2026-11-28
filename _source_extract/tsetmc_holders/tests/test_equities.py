"""Focused tests for the TSE/IFB equities workflow (services/universe.py,
services/equities.py, main.py equities modes).

All network traffic goes through httpx.MockTransport with synthetic
payloads; all databases are tmp files.  No live requests, no production
database, no full pipeline runs: Pipeline.process is stubbed in the
orchestration tests, and export tests use the real exporter against
empty tables (which is exactly the shape of a stock with no holdings).
"""
from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from config import Config
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from services import equities as eq
from services.universe import Evidence, classify, load_market_mapping, select_universe

TSE, IFB, FUND, UNM, NOINFO, DUPA, DUPB = (
    "11111111111111111", "22222222222222222", "33333333333333333", "44444444444444444",
    "55555555555555555", "66666666666666666", "77777777777777777")
MAPPING = {"BOARD_TSE": "TSE", "BOARD_IFB": "IFB", "BOARD_BASE": "IFB_BASE", "BOARD_OTHER": "OTHER"}


def _ev(ins, symbol="SYM", **kw):
    base = dict(ins_code=ins, symbol=symbol, name=f"Company {symbol}", info_status="ok")
    base.update(kw)
    return Evidence(**base)


def _info_payload(ins, symbol, flow=None, units=None, nav=None, cgr=None):
    d = {"insCode": ins, "lVal18AFC": symbol, "lVal30": f"name {symbol}",
         "cIsin": "IRO1TEST0001", "zTitad": 1000000, "etfIssuedUnit": units or 0,
         "etfUnitDeven": 0, "nav": nav}
    if flow is not None:
        d["flowTitle"] = flow
    if cgr is not None:
        d["cgrValCot"] = cgr
    return {"instrumentInfo": d}


INFO = {
    TSE: _info_payload(TSE, "TSE1", flow="BOARD_TSE"),
    IFB: _info_payload(IFB, "IFB1", flow="BOARD_IFB", cgr="F1"),
    FUND: _info_payload(FUND, "FUND1", flow="BOARD_TSE", units=5000, nav=123.4),
    UNM: _info_payload(UNM, "UNM1", flow="BOARD_UNMAPPED"),
    DUPA: _info_payload(DUPA, "DUP", flow="BOARD_TSE"),
    DUPB: _info_payload(DUPB, "DUP", flow="BOARD_TSE"),
}
MW_ROWS = [{"insCode": ins, "lva": sym, "lvc": f"name {sym}", "insID": "IRO1TEST0001", "flow": flow}
           for ins, sym, flow in [(TSE, "TSE1", 1), (IFB, "IFB1", 2), (FUND, "FUND1", 1),
                                  (UNM, "UNM1", 2), (NOINFO, "NOINFO1", 1), (TSE, "TSE1", 1),
                                  (DUPA, "DUP", 1), (DUPB, "DUP", 1)]]


def _handler(request):
    url = str(request.url)
    if "GetMarketWatch" in url:
        return httpx.Response(200, json={"marketwatch": MW_ROWS})
    if "GetInstrumentInfo" in url:
        ins = url.rstrip("/").rsplit("/", 1)[-1]
        if ins in INFO:
            return httpx.Response(200, json=INFO[ins])
        return httpx.Response(404, json={})
    if "GetInstrumentIdentity" in url:
        return httpx.Response(404, json={})
    raise AssertionError(f"unexpected URL in fake: {url}")


@pytest.fixture
def env(tmp_path):
    cfg = Config(db_path=tmp_path / "t.sqlite", output_dir=tmp_path / "out",
                 log_dir=tmp_path / "log", min_interval_s=0.0, max_retries=0,
                 backoff_base_s=0.0)
    repo = Repository(connect(cfg.db_path))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(_handler),
                          sleep=lambda s: None)
    yield cfg, repo, client
    client.close()


def _company(repo, ins, symbol):
    from providers.tsetmc.models import InstrumentRef
    from utils.text import normalize_fa
    repo.upsert_company(InstrumentRef(ins, symbol, f"name {symbol}", "IRO1TEST0001"),
                        normalize_fa(symbol), "test://x")
    return repo.get_company(ins)


def _eligible(repo, ins, symbol, market):
    label = {"TSE": "BOARD_TSE", "IFB": "BOARD_IFB", "IFB_BASE": "BOARD_BASE"}[market]
    ev = _ev(ins, symbol, flow_title=label,
             cgr_val_cot=("F1" if market == "IFB" else None))
    repo.upsert_universe(ev, classify(ev, MAPPING))
    _company(repo, ins, symbol)


# ---------------------------------------------------------------- classifier
def test_tse_and_ifb_mapping_eligible():
    assert classify(_ev(TSE, "TSE1", flow_title="BOARD_TSE"), MAPPING).decision == "eligible"
    c = classify(_ev(IFB, "IFB1", flow_title="BOARD_IFB", cgr_val_cot="F1"), MAPPING)
    assert (c.decision, c.market, c.kind) == ("eligible", "IFB", "ordinary_equity")
    c = classify(_ev(IFB, "BASE1", flow_title="BOARD_BASE"), MAPPING)
    assert (c.decision, c.market, c.kind) == ("eligible", "IFB_BASE", "ordinary_equity")


def test_verified_etf_signal_beats_tse_mapping_and_enters_collector_universe():
    c = classify(_ev(FUND, "FUND1", flow_title="BOARD_TSE", etf_issued_units=5000,
                     nav=Decimal("123.4")), MAPPING)
    assert (c.decision, c.category) == ("eligible", "exchange_traded_fund")


def test_nav_zero_is_not_a_fund_signal():
    # Real Info payloads carry nav = 0 for ordinary shares (verified on
    # 721 cached payloads, 2026-11-02); only a non-zero NAV counts.
    c = classify(_ev(TSE, "TSE1", flow_title="BOARD_TSE", nav=Decimal("0")), MAPPING)
    assert c.decision == "eligible"
    c = classify(_ev(TSE, "TSE1", flow_title="BOARD_TSE", etf_issued_units=Decimal("0")), MAPPING)
    assert c.decision == "eligible"


def test_nav_alone_is_a_fund_signal():
    c = classify(_ev(FUND, "FUND1", flow_title="BOARD_TSE", nav=Decimal("9.9")), MAPPING)
    assert c.category == "investment_fund"


def test_unmapped_board_is_review_not_eligible():
    # An unmapped label blocks even the market-watch flow fallback.
    c = classify(_ev(UNM, "UNM1", flow_title="BOARD_UNMAPPED", mw_flow=2), MAPPING)
    assert (c.decision, c.category) == ("review", "unclassified")


def test_missing_info_and_missing_label():
    # No label and no flow: review, never eligible.
    assert classify(_ev(NOINFO, "N1", info_status="not_found"), MAPPING).decision == "review"
    assert classify(_ev(NOINFO, "N1"), MAPPING).decision == "review"
    # No label but a market-watch flow: the flow is verified evidence.
    c = classify(_ev(NOINFO, "N1", info_status="not_found", mw_flow=1), MAPPING)
    assert (c.decision, c.market) == ("eligible", "TSE")
    c = classify(_ev(NOINFO, "N1", info_status="not_found", mw_flow=4), MAPPING)
    assert (c.decision, c.market) == ("eligible", "IFB_BASE")


def test_missing_symbol_is_review():
    assert classify(_ev(TSE, None, flow_title="BOARD_TSE"), MAPPING).decision == "review"


def test_missing_title_is_review():
    c = classify(_ev(TSE, "TSE1", name=None, flow_title="BOARD_TSE"), MAPPING)
    assert (c.decision, c.category) == ("review", "unclassified")


def test_label_flow_conflict_is_review():
    c = classify(_ev(TSE, "TSE1", flow_title="BOARD_TSE", mw_flow=2), MAPPING)
    assert c.decision == "review"


def test_options_call_put_and_tse_label_override():
    # ضملت1027 / طملت1027 shapes: option title beats a TSE board label.
    c = classify(_ev("40820227471478144", "ضملت1027", name="اختیارخ وبملت-2200-1405/10/23",
                     flow_title="BOARD_TSE", mw_flow=3), MAPPING)
    assert (c.decision, c.category) == ("excluded", "call_option")
    c = classify(_ev("66842959293044220", "طملت1027", name="اختیارف وبملت-2200-1405/10/23",
                     flow_title="BOARD_IFB", mw_flow=3), MAPPING)
    assert (c.decision, c.category) == ("excluded", "put_option")
    # Other underlyings, long forms.
    c = classify(_ev("1", "ضهرم8024", name="اختیارخ اهرم-30000-1405/08/27",
                     flow_title="BOARD_OTHER", mw_flow=3), MAPPING)
    assert c.category == "call_option"
    c = classify(_ev("2", "طجار9014", name="اختیار فروش وتجارت-14000-14050929",
                     flow_title="BOARD_OTHER", mw_flow=3), MAPPING)
    assert c.category == "put_option"


def test_option_like_symbol_without_title_is_review_not_option():
    # Prefix + digits + flow 3 corroborate, but never classify alone.
    c = classify(_ev("3", "ضملت1027", name="Some Neutral Title",
                     flow_title="BOARD_OTHER", mw_flow=3), MAPPING)
    assert (c.decision, c.category) == ("review", "unclassified")
    # And neither signal alone: prefix on a non-derivatives board with a
    # neutral title is not option evidence at all.
    c = classify(_ev("4", "ضملت1027", name="Some Neutral Title",
                     flow_title="BOARD_IFB", mw_flow=2, cgr_val_cot="F2"), MAPPING)
    assert (c.decision, c.category) == ("eligible", "ordinary_equity")
    c = classify(_ev("5", "طلا", name="صندوق س. كالاي پارسيان",
                     flow_title="BOARD_OTHER", mw_flow=3), MAPPING)
    assert c.category == "investment_fund"


def test_debt_titles_and_debt_board():
    for name in ("مرابحه كرمان موتور-سرآمد051223", "صکوک مرابحه كترام603-بدون ضامن",
                 "مشارکت ش اصفهان", "اجاره تابان فردا لوتوس14080418",
                 "اسنادخزانه-م3بودجه02-050818", "مراحبه پرديس صنعت كوروش080817"):
        c = classify(_ev("6", "DEBT", name=name, flow_title="BOARD_IFB", mw_flow=2), MAPPING)
        assert (c.decision, c.category) == ("excluded", "debt_security"), name
    # Producer-credit certificate and the debt board title.
    c = classify(_ev("6", "گام060364", name="گواهي اعتبارمولدگردشگري060331",
                     flow_title="BOARD_IFB", mw_flow=2), MAPPING)
    assert c.category == "debt_security"
    c = classify(_ev("6", "اگ060459", name="گام بانك سينا0604",
                     flow_title="BOARD_OTHER", mw_flow=3, cgr_val_cot_title="بازار اوراق بدهی"),
                 MAPPING)
    assert c.category == "debt_security"


def test_fund_title_and_board_title_signals():
    # Explicit fund title without any unit data still counts.
    c = classify(_ev("7", "F1", name="صندوق س.بازده مانا-د",
                     flow_title="BOARD_IFB", mw_flow=2), MAPPING)
    assert c.category == "investment_fund"
    # Explicit ETF board title with an ordinary-looking title.
    c = classify(_ev("7", "F2", name="Something Neutral",
                     flow_title="BOARD_TSE", mw_flow=1,
                     cgr_val_cot_title="بازار صندوق های قابل معامله"), MAPPING)
    assert (c.decision, c.category) == ("eligible", "exchange_traded_fund")
    # Commodity funds remain excluded from the listed-equity collector.
    c = classify(_ev("7", "F3", name="Something Neutral",
                     flow_title="BOARD_OTHER", mw_flow=3,
                     cgr_val_cot_title="صندوق های کالایی"), MAPPING)
    assert c.category == "investment_fund"
    # Bare "ص." abbreviation with no corroboration -> review (كيميا case).
    c = classify(_ev("8", "كيميا", name="ص. معدني كيمياي زنجان گستران",
                     flow_title="BOARD_TSE", mw_flow=1, cgr_val_cot="N1"), MAPPING)
    assert (c.decision, c.category) == ("review", "unclassified")
    # Same abbreviation WITH positive ETF units -> listed ETF.
    c = classify(_ev("8", "ساحل", name="ص.ساحل سرمايه امن خليج فارس-د",
                     flow_title="BOARD_IFB", mw_flow=2, etf_issued_units=3005526901), MAPPING)
    assert (c.decision, c.category) == ("eligible", "exchange_traded_fund")


def test_rights_title_and_suffix_only_review():
    for sym, name in (("كمرجانح", "ح.بازرگاني و توليدي مرجان كار"),
                      ("بارانح", "ح. بيمه زندگي باران"),
                      ("رمپناح", "ح. گروه مپنا (سهامي عام)")):
        c = classify(_ev("9", sym, name=name, flow_title="BOARD_TSE", mw_flow=1), MAPPING)
        assert (c.decision, c.category) == ("excluded", "subscription_right"), sym
    # Suffix alone, without a confirming title: review, never eligible.
    c = classify(_ev("9", "مجهولح", name="Some Company", flow_title="BOARD_TSE", mw_flow=1),
                 MAPPING)
    assert c.decision == "review"
    # Company names starting with ح are not rights.
    c = classify(_ev("9", "حمل", name="حمل ونقل توکا", flow_title="BOARD_TSE", mw_flow=1),
                 MAPPING)
    assert c.decision == "eligible"


def test_futures_title_vs_company_name():
    c = classify(_ev("10", "جشنا0508", name="آتي شپنا-1405/08/20",
                     flow_title="BOARD_OTHER", mw_flow=3), MAPPING)
    assert (c.decision, c.category) == ("excluded", "future_contract")
    # "آتیه" inside a company name is not a future.
    c = classify(_ev("10", "واتي", name="سرمایه گذاری آتیه دماوند",
                     flow_title="BOARD_TSE", mw_flow=1), MAPPING)
    assert c.decision == "eligible"


def test_commodity_and_other_non_equity():
    for name, sym in (("سلف استاندارد لوله جلواگزوز", "عموتور"),
                      ("زعفران0510نگين وحدت جام(پ)", "زعف0510پ20")):
        c = classify(_ev("11", sym, name=name, mw_flow=7), MAPPING)
        assert (c.decision, c.market, c.category) == ("excluded", "COMMODITY", "commodity_instrument"), name
    for name, sym in (("سلف موازي برق گيلان061", "سبرق061"),
                      ("بار پايه هفته 9 کوچک مقياس", "بارپايه هفتگي 1405"),
                      ("كم باري آذر", "كم باري ماهانه 140")):
        c = classify(_ev("11", sym, name=name, mw_flow=6), MAPPING)
        assert (c.decision, c.market, c.category) == ("excluded", "ENERGY", "energy_instrument"), name
    c = classify(_ev("11", "تسه1405", name="امتياز تسهيلات مسكن سال1405",
                     flow_title="BOARD_IFB", mw_flow=2), MAPPING)
    assert (c.decision, c.category) == ("excluded", "other_non_equity")
    c = classify(_ev("11", "گواهي ظرفيت", name="گواهي ظرفيت نقدي", mw_flow=6), MAPPING)
    assert (c.decision, c.category) == ("excluded", "energy_instrument")


def test_mapping_loader_missing_bad_and_wrong_value(tmp_path):
    assert load_market_mapping(tmp_path / "absent.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_market_mapping(bad)
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"flow_title_markets": {"X": "NYSE"}}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_market_mapping(wrong)
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"flow_title_markets": {"BOARD_TSE": "TSE"}}), encoding="utf-8")
    assert load_market_mapping(good) == {"BOARD_TSE": "TSE"}
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"flow_title_markets": {"BOARD_BASE": "IFB_BASE"}}), encoding="utf-8")
    assert load_market_mapping(base) == {"BOARD_BASE": "IFB_BASE"}


# ---------------------------------------------------------------- discovery
def test_discovery_counts_store_and_company_rules(env):
    cfg, repo, client = env
    _company(repo, TSE, "OLD")  # pre-existing company row must survive discovery
    report = eq.discover_equities(client, repo, cfg, MAPPING)
    assert report["market_watch_rows"] == 8
    assert report["duplicates_removed"] == 1
    assert report["candidates"] == 7
    # TSE1 + verified ETF + NOINFO1 (market-watch flow fallback) + DUP pair.
    assert (report["eligible_tse"], report["eligible_ifb"]) == (5, 1)
    assert report["excluded_by_category"] == {}
    assert report["review"] == 1  # UNM1 only: unmapped label blocks the flow fallback
    assert report["ambiguous_symbols"] == 1
    assert report["flow_title_values"] == {"BOARD_TSE": 4, "BOARD_IFB": 1, "BOARD_UNMAPPED": 1}
    assert report["info_status"]["not_found"] == 1
    assert repo.get_company(TSE)["symbol"] == "OLD"
    assert repo.get_company(IFB)["symbol"] == "IFB1"
    assert len(repo.get_universe("eligible")) == 6
    assert repo.get_universe_row(FUND)["decision"] == "eligible"
    assert repo.get_universe_row(FUND)["kind"] == "exchange_traded_fund"
    assert repo.get_universe_row(NOINFO)["decision"] == "eligible"
    assert repo.get_universe_row(NOINFO)["market"] == "TSE"
    assert repo.get_universe_row(UNM)["decision"] == "review"


def test_discovery_with_empty_mapping_yields_zero_eligible(env):
    cfg, repo, client = env
    report = eq.discover_equities(client, repo, cfg, {})
    # Every carried label is unmapped, so the ETF's market is not verified
    # and it stays in review rather than entering the collector.
    # Only NOINFO1, which carries no label at all, is eligible via flow.
    assert (report["eligible_tse"], report["eligible_ifb"]) == (1, 0)
    assert report["excluded_by_category"] == {}
    assert report["review"] == 6


# ---------------------------------------------------------------- export paths
def test_export_path_uses_market_dir_and_ins_code(env):
    cfg, repo, _ = env
    company = _company(repo, TSE, "TSE1")
    assert eq.export_path(cfg, "TSE", company) == cfg.output_dir / "TSE" / f"TSE1_{TSE}.xlsx"
    other = _company(repo, DUPA, "TSE1")  # same symbol, different insCode
    assert eq.export_path(cfg, "IFB", other) != eq.export_path(cfg, "TSE", company)


def test_validate_workbook(env):
    cfg, repo, _ = env
    company = _company(repo, TSE, "TSE1")
    path, ok, err = eq.export_one(repo, cfg, company, "TSE")
    assert ok and err is None and eq.validate_workbook(path)
    assert not eq.validate_workbook(cfg.output_dir / "missing.xlsx")
    garbage = cfg.output_dir / "garbage.xlsx"
    garbage.parent.mkdir(parents=True, exist_ok=True)
    garbage.write_bytes(b"not a workbook")
    assert not eq.validate_workbook(garbage)


# ---------------------------------------------------------------- orchestration
def _result(ins, symbol, status="completed", error=None):
    return SimpleNamespace(ins_code=ins, symbol=symbol, status=status, error=error)


def test_run_equities_exports_immediately_and_continues_past_export_failure(env, monkeypatch):
    cfg, repo, _ = env
    _eligible(repo, TSE, "AAA", "TSE")
    _eligible(repo, IFB, "BBB", "IFB")
    calls = []

    def fake_process(ins):
        calls.append(ins)
        return _result(ins, "AAA" if ins == TSE else "BBB")

    real_export = eq.export_symbol

    def flaky_export(repo_, cfg_, company, out_dir=None):
        if company["ins_code"] == TSE:
            raise RuntimeError("disk full (simulated)")
        return real_export(repo_, cfg_, company, out_dir=out_dir)

    monkeypatch.setattr(eq, "export_symbol", flaky_export)
    summary = eq.run_equities(repo, cfg, fake_process)
    assert calls == [IFB, TSE]  # eligible order is market, then symbol; batch continued past the failure
    assert summary["downloaded"] == 2 and summary["failed"] == []
    assert summary["exported"] == 1 and summary["export_failed"] == ["AAA"]
    assert repo.get_export_status(TSE)["status"] == "failed"
    assert repo.get_export_status(IFB)["status"] == "exported"


def test_run_equities_skips_export_when_workbook_present(env, monkeypatch):
    cfg, repo, _ = env
    _eligible(repo, TSE, "AAA", "TSE")
    _company(repo, TSE, "AAA")
    repo.set_progress(TSE, "AAA", "done", "completed", cfg.params_hash(), "{}")
    company = repo.get_company(TSE)
    path, ok, _ = eq.export_one(repo, cfg, company, "TSE")
    assert ok and path.is_file()
    calls = []
    monkeypatch.setattr(eq, "export_symbol", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("re-exported")))
    summary = eq.run_equities(repo, cfg, lambda ins: _result(ins, "AAA", "skipped"))
    assert calls == [] and summary["exported"] == 0 and summary["skipped"] == 1


def test_run_equities_reexports_missing_workbook_on_resume(env):
    cfg, repo, _ = env
    _eligible(repo, TSE, "AAA", "TSE")
    repo.set_progress(TSE, "AAA", "done", "completed", cfg.params_hash(), "{}")
    company = repo.get_company(TSE)
    path, ok, _ = eq.export_one(repo, cfg, company, "TSE")
    assert ok
    path.unlink()  # workbook deleted after a completed run
    summary = eq.run_equities(repo, cfg, lambda ins: _result(ins, "AAA", "skipped"))
    assert summary["exported"] == 1 and path.is_file()


def test_export_pending_retries_without_network(env):
    cfg, repo, _ = env
    _eligible(repo, TSE, "AAA", "TSE")
    _eligible(repo, IFB, "BBB", "IFB")
    repo.set_progress(TSE, "AAA", "done", "completed", cfg.params_hash(), "{}")
    repo.set_progress(IFB, "BBB", "done", "completed", cfg.params_hash(), "{}")
    repo.set_export_status(TSE, "AAA", "TSE", "failed", None, "boom")
    # IFB has no export row at all; both must be exported by export_pending,
    # which takes no client, so no HTTP call is even possible here.
    summary = eq.export_pending(repo, cfg)
    assert summary == {"candidates": 2, "exported": 2, "failed": []}
    assert repo.get_export_status(TSE)["status"] == "exported"


def test_export_pending_skips_already_exported(env):
    cfg, repo, _ = env
    _eligible(repo, TSE, "AAA", "TSE")
    repo.set_progress(TSE, "AAA", "done", "completed", cfg.params_hash(), "{}")
    company = repo.get_company(TSE)
    path, ok, _ = eq.export_one(repo, cfg, company, "TSE")
    assert ok
    assert eq.export_pending(repo, cfg) == {"candidates": 0, "exported": 0, "failed": []}


def test_counts_summary(env):
    cfg, repo, _ = env
    _eligible(repo, TSE, "AAA", "TSE")
    _eligible(repo, IFB, "BBB", "IFB")
    repo.set_progress(TSE, "AAA", "done", "completed", cfg.params_hash(), "{}")
    company = repo.get_company(TSE)
    eq.export_one(repo, cfg, company, "TSE")
    assert eq.counts_summary(repo) == {"eligible": 2, "download_completed": 1, "exported": 1,
                                       "export_failed": 0, "remaining_download": 1, "remaining_export": 0}


# ---------------------------------------------------------------- CLI modes
def test_cli_mode_validation_and_offline_modes(tmp_path):
    from main import main
    with pytest.raises(SystemExit) as e:
        main(["--discover-equities", "--symbol", "X"])
    assert e.value.code == 2
    assert main([]) == 2
    assert main(["--export-only"]) == 2
    assert main(["--export-pending", "--db", str(tmp_path / "c.sqlite"),
                 "--log-dir", str(tmp_path / "log")]) == 0
    # Download is a collection path, so it requires a valid mapping even
    # with an empty universe; without one it refuses (see the gate).
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"flow_title_markets": {
        "BOARD_TSE": "TSE", "BOARD_IFB": "IFB",
        "BOARD_BASE": "IFB_BASE", "BOARD_OTHER": "OTHER"}}), encoding="utf-8")
    assert main(["--download-equities", "--db", str(tmp_path / "d.sqlite"),
                 "--log-dir", str(tmp_path / "log"),
                 "--equity-markets", str(good)]) == 0
    assert main(["--download-equities", "--db", str(tmp_path / "d2.sqlite"),
                 "--log-dir", str(tmp_path / "log"),
                 "--equity-markets", str(tmp_path / "missing.json")]) == 1
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    assert main(["--discover-equities", "--equity-markets", str(bad),
                 "--db", str(tmp_path / "e.sqlite"), "--log-dir", str(tmp_path / "log")]) == 1


# ---------------------------------------------------------------- schema migration + workbook
def test_ensure_equity_tables_adds_classification_columns_to_old_schema(tmp_path):
    import sqlite3

    from database.sqlite import ensure_equity_tables

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE equity_universe (
               ins_code TEXT PRIMARY KEY, symbol TEXT, symbol_normalized TEXT, name TEXT,
               cisin TEXT, market TEXT NOT NULL, kind TEXT NOT NULL, decision TEXT NOT NULL,
               exclusion_category TEXT, flow_title TEXT, cgr_val_cot TEXT,
               etf_issued_units INTEGER, nav NUMERIC, info_status TEXT,
               discovered_at TEXT, updated_at TEXT);
           INSERT INTO equity_universe(ins_code, symbol, market, kind, decision)
           VALUES ('123', 'OLD', 'UNKNOWN', 'UNKNOWN', 'unclassified');""")
    conn.commit()
    ensure_equity_tables(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(equity_universe)")}
    assert {"flow", "cgr_val_cot_title", "classification_reason"} <= cols
    row = conn.execute("SELECT symbol, decision FROM equity_universe WHERE ins_code='123'").fetchone()
    assert row == ("OLD", "unclassified")  # old row preserved, stale decision untouched here
    conn.close()


def test_upsert_universe_persists_flow_board_title_and_reason(env):
    cfg, repo, _ = env
    ev = _ev(TSE, "TSE1", flow_title="BOARD_TSE", mw_flow=1, cgr_val_cot_title="بازار اول (تابلوی اصلی) بورس")
    repo.upsert_universe(ev, classify(ev, MAPPING))
    row = repo.get_universe_row(TSE)
    assert row["flow"] == 1
    assert row["cgr_val_cot_title"] == "بازار اول (تابلوی اصلی) بورس"
    assert "BOARD_TSE" in row["classification_reason"]
    assert row["kind"] == "ordinary_equity" and row["decision"] == "eligible"
    assert row["exclusion_category"] is None


def test_classification_workbook_sheets_reconcile(env, tmp_path):
    from services.classification_report import write_classification_workbook

    cfg, repo, _ = env
    cases = [
        ("1", "TSE1", "Company TSE1", "BOARD_TSE", 1, None, "eligible", "ordinary_equity"),
        ("2", "BASE1", "Company BASE1", "BOARD_BASE", 4, None, "eligible", "ordinary_equity"),
        ("3", "IFB1", "Company IFB1", "BOARD_IFB", 2, "F1", "eligible", "ordinary_equity"),
        ("4", "ضملت1027", "اختیارخ وبملت-2200-1405/10/23", "BOARD_OTHER", 3, "31", "excluded", "call_option"),
        ("5", "طملت1027", "اختیارف وبملت-2200-1405/10/23", "BOARD_OTHER", 3, "31", "excluded", "put_option"),
        ("6", "FUND1", "صندوق س.بازده مانا-د", "BOARD_IFB", 2, None, "excluded", "investment_fund"),
        ("7", "DEBT1", "مرابحه كرمان موتور", "BOARD_IFB", 2, "17", "excluded", "debt_security"),
        ("8", "RIGHT1", "ح. كوير تاير", "BOARD_TSE", 1, "N1", "excluded", "subscription_right"),
        ("9", "FUT1", "آتي شپنا-1405/08/20", "BOARD_OTHER", 3, "F1", "excluded", "future_contract"),
        ("10", "SALAF1", "سلف استاندارد لوله جلواگزوز", None, 7, "QD", "excluded", "commodity_instrument"),
        ("11", "EMT1", "امتياز تسهيلات مسكن سال1405", "BOARD_IFB", 2, "M1", "excluded", "other_non_equity"),
        ("12", "كيميا", "ص. معدني كيمياي زنجان گستران", "BOARD_TSE", 1, "N1", "review", "unclassified"),
    ]
    for ins, sym, name, label, flow, cgr, decision, kind in cases:
        ev = _ev(ins, sym, name=name, flow_title=label, mw_flow=flow, cgr_val_cot=cgr)
        c = classify(ev, MAPPING)
        assert (c.decision, c.category) == (decision, kind), (sym, c)
        repo.upsert_universe(ev, c)
    out = tmp_path / "instrument_classification.xlsx"
    summary = write_classification_workbook(repo, out)
    assert summary["total_discovered"] == 12
    assert (summary["eligible_tse"], summary["eligible_ifb"], summary["eligible_ifb_base"]) == (1, 1, 1)
    assert (summary["call_options"], summary["put_options"], summary["funds_etfs"],
            summary["debt_securities"], summary["subscription_rights"]) == (1, 1, 1, 1, 1)
    assert summary["other_excluded"] == 3  # future + commodity + other_non_equity
    assert summary["unclassified"] == 1
    assert summary["reconciled"] is True

    from openpyxl import load_workbook
    wb = load_workbook(out, read_only=True)
    assert wb.sheetnames == ["Summary", "Eligible_TSE", "Eligible_IFB", "Call_Options", "Put_Options",
                             "Funds_ETFs", "Debt_Securities", "Subscription_Rights", "Other_Excluded",
                             "Unclassified"]
    seen = {}
    for sheet in wb.sheetnames[1:]:
        ws = wb[sheet]
        rows = list(ws.iter_rows(values_only=True))
        assert rows[0][0] == "ins_code"  # header
        for r in rows[1:]:
            assert r[0] not in seen, f"ins_code {r[0]} in two sheets"
            seen[r[0]] = sheet
    assert len(seen) == 12
    assert seen["4"] == "Call_Options" and seen["5"] == "Put_Options"
    assert seen["2"] == "Eligible_IFB"  # IFB Base rides the IFB sheet
    assert seen["12"] == "Unclassified"
    for sheet in ("Call_Options", "Put_Options"):
        header = [c.value for c in next(wb[sheet].iter_rows(min_row=1, max_row=1))]
        assert header[-1] == "Underlying"
    call_by_ins = {r[0]: r for r in wb["Call_Options"].iter_rows(min_row=2, values_only=True)}
    put_by_ins = {r[0]: r for r in wb["Put_Options"].iter_rows(min_row=2, values_only=True)}
    assert call_by_ins["4"][-1] == "وبملت"
    assert put_by_ins["5"][-1] == "وبملت"
    wb.close()


def test_option_underlying_parsing():
    from services.classification_report import _option_underlying
    assert _option_underlying("اختیارخ وبملت-2200-1405/10/23") == "وبملت"
    assert _option_underlying("اختیارف اهرم-30000-1405/08/27") == "اهرم"
    assert _option_underlying("اختیارخ امین شهر-5000-1405/10/23") == "امین شهر"
    # Stored titles use Arabic ي in the type word; normalization handles it.
    assert _option_underlying("اختيارخ اطلس-100000-14050817") == "اطلس"
    assert _option_underlying("اختيارف اطلس-100000-14050817") == "اطلس"
    assert _option_underlying(None) == "unknown"
    assert _option_underlying("") == "unknown"
    assert _option_underlying("something else") == "unknown"


def test_run_equities_uses_bounded_workers_for_stored_eligible_universe(env, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    cfg, repo, _client = env
    _eligible(repo, TSE, "TSE1", "TSE")
    _eligible(repo, IFB, "IFB1", "IFB")
    monkeypatch.setattr(eq, "export_one", lambda *args: (None, True, None))
    seen = []
    lock = threading.Lock()
    active = 0
    peak = 0

    def process(ins):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.01)
        with lock:
            seen.append(ins)
            active -= 1
        return SimpleNamespace(status="completed", symbol=ins, error=None)

    summary = eq.run_equities(repo, cfg, process, workers=2, max_queue=2)
    assert summary["downloaded"] == 2
    assert len(seen) == 2 and set(seen) == {TSE, IFB}
    assert peak == 2
