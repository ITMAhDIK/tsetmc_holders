# Analytics Methodology — Total Return, Relative Strength and Rotation

This document is deliberately conservative. The calculations are not considered production-grade until data/event rules and benchmark coverage pass validation.

## Return series

For adjacent valid exchange sessions, price return is (P_t/P_{t-1}-1), where both closes are positive and expressed on the same share basis. If a verified corporate action changes share basis, apply an explicit event factor. If the event factor is not supported, do not compute a complete return across that interval.

A verified cash dividend with explicit ex-date and DPS on the same per-share basis contributes ((P_t + DPS_t)/P_{t-1}-1). Reinvested total-return index compounds gross returns. If a verified vendor adjusted-close series is selected instead, document its adjustment semantics and do not add those dividends again.

CODAL announcement, assembly and payment dates are not ex-dates. Currently stored notice fields may lack verified ex-date and approval. In such cases cash dividend contribution is NULL and total-return quality is partial/unavailable. Do not fabricate an event.

## Relative strength

For a horizon of N executed trading sessions, compare compounded instrument and benchmark total returns:

`RS = (1 + R_instrument,N) / (1 + R_benchmark,N) - 1`.

Report return horizon, benchmark identity, observation count and coverage. RS is NULL if either side lacks sufficient observations.

## Performance rotation

Rotation compares each group's relative strength and momentum against other eligible groups at each date. Group membership is point-in-time. Group performance aggregation requires an explicit, approved weighting policy (equal-weight or market-cap weight), constituent eligibility, corporate-action treatment and missing-data policy. Until those are specified and constituent histories validated, the store may contain quality-labelled diagnostics but must not claim a completed official-like group index.

Relative performance does not establish actual money flow. Actual flow analysis requires independent traded-value/buy-sell evidence and its own methodology.
