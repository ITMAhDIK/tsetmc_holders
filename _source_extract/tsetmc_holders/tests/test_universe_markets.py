from services.universe import Evidence, classify


def test_flow_six_is_kept_as_commodity_market_not_generic_other():
    result = classify(Evidence(ins_code="1", symbol="گندم", name="گندم", mw_flow=6), {})
    assert (result.market, result.kind, result.decision) == (
        "COMMODITY", "commodity_instrument", "excluded")


def test_flow_seven_is_kept_as_energy_market_not_generic_other():
    result = classify(Evidence(ins_code="2", symbol="برق", name="برق", mw_flow=7), {})
    assert (result.market, result.kind, result.decision) == (
        "ENERGY", "energy_instrument", "excluded")


def test_ordinary_equity_gate_does_not_expand_to_commodity_or_energy():
    commodity = classify(Evidence(ins_code="3", symbol="نماد", name="شرکت عادی", mw_flow=6), {})
    energy = classify(Evidence(ins_code="4", symbol="نماد۲", name="شرکت عادی", mw_flow=7), {})
    assert commodity.decision == energy.decision == "excluded"
