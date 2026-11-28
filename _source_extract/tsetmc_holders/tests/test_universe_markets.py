from decimal import Decimal

from services.eligibility import is_eligible_decision
from services.universe import Evidence, classify, select_universe


def test_flow_six_is_energy_and_flow_seven_is_commodity():
    energy = classify(Evidence(ins_code="1", symbol="برق", name="برق", mw_flow=6), {})
    commodity = classify(Evidence(ins_code="2", symbol="گندم", name="گندم", mw_flow=7), {})
    assert (energy.market, energy.kind, energy.decision) == ("ENERGY", "energy_instrument", "excluded")
    assert (commodity.market, commodity.kind, commodity.decision) == (
        "COMMODITY", "commodity_instrument", "excluded")


def test_flow_eighteen_is_funds_and_flow_nineteen_is_professional():
    fund = classify(Evidence(ins_code="3", symbol="صندوق", name="صندوق", mw_flow=18), {})
    professional = classify(Evidence(ins_code="4", symbol="نماد", name="شرکت عادی", mw_flow=19), {})
    assert (fund.market, fund.kind, fund.decision) == ("FUNDS", "investment_fund", "excluded")
    assert (professional.market, professional.decision) == ("PROFESSIONAL", "review")


def test_flow_eighteen_etf_requires_positive_units():
    etf = classify(Evidence(ins_code="5", symbol="ETF", name="ETF", mw_flow=18,
                            etf_issued_units=1_000_000, nav=Decimal("1000")), {})
    fund = classify(Evidence(ins_code="6", symbol="FUND", name="صندوق عادی",
                             mw_flow=18, nav=Decimal("1000")), {})
    assert (etf.market, etf.kind, etf.decision) == ("FUNDS", "exchange_traded_fund", "eligible")
    assert fund.decision == "excluded"
    assert is_eligible_decision(etf.market, etf.kind, etf.decision)
    assert not is_eligible_decision(fund.market, fund.kind, fund.decision)


def test_ifb_f1_and_f2_are_eligible_but_f3_is_excluded():
    for code in ("F1", "F2"):
        result = classify(Evidence(ins_code=code, symbol="نماد", name="شرکت عادی",
                                   mw_flow=2, cgr_val_cot=code), {})
        assert (result.market, result.kind, result.decision) == ("IFB", "ordinary_equity", "eligible")
    result = classify(Evidence(ins_code="F3", symbol="نماد", name="شرکت عادی",
                               mw_flow=2, cgr_val_cot="F3"), {})
    assert (result.market, result.kind, result.decision) == ("IFB", "other_non_equity", "excluded")


def test_ifb_sme_and_novafarin_titles_are_eligible():
    for title, code in (("بازار شرکت های کوچک و متوسط", "P1"), ("بازار نوآفرین", "X1")):
        result = classify(Evidence(ins_code=title, symbol="نماد", name="شرکت عادی",
                                   mw_flow=2, cgr_val_cot=code, cgr_val_cot_title=title), {})
        assert (result.market, result.decision) == ("IFB", "eligible")


def test_ifb_agreement_market_is_eligible_for_ordinary_shares():
    result = classify(Evidence(ins_code="AGREEMENT", symbol="نماد", name="شرکت عادی",
                               mw_flow=2, cgr_val_cot_title="بازار توافقی"), {})
    assert (result.market, result.kind, result.decision) == ("IFB", "ordinary_equity", "eligible")


def test_ifb_third_and_new_financial_instruments_are_excluded():
    for title in ("بازار ابزارهای نوین مالی", "بازار سوم فرابورس"):
        result = classify(Evidence(ins_code=title, symbol="نماد", name="شرکت عادی",
                                   mw_flow=2, cgr_val_cot_title=title), {})
        assert (result.market, result.kind, result.decision) == (
            "IFB", "other_non_equity", "excluded")
    third = classify(Evidence(ins_code="F3", symbol="نماد", name="شرکت عادی",
                              mw_flow=2, cgr_val_cot="F3"), {})
    assert (third.market, third.kind, third.decision) == ("IFB", "other_non_equity", "excluded")


def test_ifb_base_yellow_orange_red_boards_stay_in_the_share_universe():
    for title in ("تابلوی زرد", "تابلوی نارنجی", "تابلوی قرمز"):
        result = classify(Evidence(ins_code=title, symbol="نماد", name="شرکت عادی",
                                   mw_flow=4, cgr_val_cot_title=title), {})
        assert (result.market, result.kind, result.decision) == (
            "IFB_BASE", "ordinary_equity", "eligible")


def test_commodity_and_energy_never_pass_ordinary_equity_gate():
    commodity = classify(Evidence(ins_code="8", symbol="نماد", name="شرکت عادی", mw_flow=7), {})
    energy = classify(Evidence(ins_code="9", symbol="نماد۲", name="شرکت عادی", mw_flow=6), {})
    assert commodity.decision == energy.decision == "excluded"
    assert not is_eligible_decision(commodity.market, commodity.kind, commodity.decision)
    assert not is_eligible_decision(energy.market, energy.kind, energy.decision)



def test_universe_report_separates_etf_ifb_ime_energy_and_review_segments():
    evidences = [
        Evidence(ins_code="ETF-1", symbol="ETF1", name="ETF", mw_flow=18,
                 etf_issued_units=1000),
        Evidence(ins_code="IFB-1", symbol="IFB1", name="شرکت فرابورسی",
                 mw_flow=2, cgr_val_cot="F1"),
        Evidence(ins_code="IME-1", symbol="COPPER", name="مس", mw_flow=7),
        Evidence(ins_code="ENERGY-1", symbol="POWER", name="برق", mw_flow=6),
        Evidence(ins_code="PRO-1", symbol="PRO", name="شرکت حرفه‌ای", mw_flow=19),
    ]
    result = select_universe(evidences, {})
    counts = result.counts

    assert counts["total_discovered"] == 5
    assert counts["eligible_total"] == 2
    assert counts["eligible_etf"] == 1
    assert counts["eligible_by_market"] == {"FUNDS": 1, "IFB": 1}
    assert counts["excluded_by_market"] == {"COMMODITY": 1, "ENERGY": 1}
    assert counts["review_by_market"] == {"PROFESSIONAL": 1}
    assert counts["excluded_by_category"] == {
        "commodity_instrument": 1, "energy_instrument": 1
    }
    assert counts["review_by_category"] == {"unclassified": 1}
