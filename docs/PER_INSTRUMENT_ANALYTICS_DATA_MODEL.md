# Per-Instrument Analytics Data Model

**Target:** `main`  
**Purpose:** define the database additions for each listed ordinary share: historical industry membership, total return, relative strength and performance rotation.  
**Important:** this is an implementation contract. It does not claim live-source validation or complete historical availability.

## Existing source tables to retain

The repository already stores daily raw prices (`trading_days`), current industry identity (`instrument_classifications`), CODAL dividend notices (`dividend_notices`), TSETMC price-adjustment observations (`price_adjustment_observations`), dated issued shares (`company_share_counts`) and corporate actions (`corporate_actions`). Do not create duplicate source collectors or overwrite those raw records.

## New tables

### 1. `instrument_classification_history`

One observation of a symbol's classification, with provenance:

- `ins_code`, `observed_at` (composite primary key)
- `sector_code`, `sector_name`, `subsector_code`, `subsector_name`
- `effective_from`, `effective_to` (nullable; only populated when source evidence supplies dates)
- `membership_basis`: `source_effective_date`, `first_observed`, `backfilled_verified`, `unknown`
- `quality_status`, `source_endpoint`, `source_url`, `raw_json`

An observation timestamp is not the same as the effective date of group membership. Current-only identity API results are recorded as `first_observed`; never backfill a current group into the past. Keep every distinct observation, even when a group changes and later changes back.

### 2. `instrument_return_daily`

One derived row per instrument and exchange date:

- Key: `(ins_code, date, methodology_version)`
- `price_close`, `previous_price_close`, `price_return`, `price_return_index`
- `cash_dividend_per_share`, `dividend_event_count`, `corporate_action_factor`
- `total_return`, `total_return_index`
- `quality_status` (`complete`, `partial`, `unavailable`, `not_trading_day`)
- `quality_notes`, `source_coverage_json`, `calculated_at`

Use Decimal arithmetic. Preserve raw close. Do not assume CODAL announcement, assembly or payment date is an ex-date. A cash dividend contributes to verified total return only when DPS, ex-date/effective date, approval and share basis are supported by evidence. Do not add DPS to a price series that already reflects the same adjustment. Price-adjustment events do not by themselves prove a cash dividend. Never fill missing data silently. Incomplete events produce partial/unavailable status, not a falsely complete return.

### 3. `instrument_relative_strength_daily`

One row per instrument/date/benchmark/horizon/methodology version:

- Key: `(ins_code,date,benchmark_id,horizon_sessions,methodology_version)`
- `benchmark_type`, `benchmark_id`, `instrument_cumulative_return`
- `benchmark_cumulative_return`, `relative_strength`, `relative_strength_rank`
- `observations_count`, `quality_status`, `quality_notes`, `calculated_at`

Default horizons: 21, 63, 126 and 252 actual observations (approximate 1/3/6/12 months). Relative strength ratio formula: `(1 + instrument cumulative return) / (1 + benchmark cumulative return) - 1`. NULL benchmark or instrument coverage means NULL RS and an explicit reason, never zero. Benchmark series must be independently sourced and verified; do not assume a market index exists in per-stock data.

### 4. `group_rotation_daily`

One row per group/date/horizon/benchmark/methodology version:

- Key: `(group_level,group_code,date,horizon_sessions,benchmark_id,methodology_version)`
- `group_name`, `group_return`, `benchmark_return`, `relative_strength`
- `rank`, `rank_change`, `momentum_score`, `trend_state`
- `advancers`, `decliners`, `constituents_expected`, `constituents_with_data`, `coverage_ratio`
- `quality_status`, `quality_notes`, `calculated_at`

This measures performance rotation, not proven capital flows. Do not label it as money entering/leaving a group. Group membership must be valid for the date or the calculation is partial/unavailable. Breadth denominator and missing constituents must be explicit.

## Methodology rules

1. All source collection continues through the existing Pipeline, current eligibility gate, single SQLite writer, HTTP cache and per-stage coverage.
2. Derived calculations run only after raw collection stages have persisted source data. They must also have a network-free rebuild command/path.
3. Version every methodology; rebuilds for a new version must not overwrite old versions.
4. Use only executed trading sessions for return horizons; exclude no-trade reference-only rows from session counts.
5. No forward fill, interpolation, look-ahead, or use of future membership/event information.
6. A group aggregate must define constituent universe, weights, rebalancing timing, corporate-action policy and missing-data policy before its value is treated as reliable. Until this is agreed, store inputs and status, not a fabricated group index.
7. Every derived row must carry quality and source-coverage metadata.

## Migrations and integrity

Use an additive schema migration after v3. Existing backup-before-migration behavior must remain. No DROP, destructive rewrite, or changes to the semantics of v3 tables. Add indexes for `(ins_code,date)`, `(sector_code,date)` and benchmark/date reads. All SQL is parameterized and writes use repository methods.

## Required tests

- Upgrade a populated v3 database; assert all previous source rows remain byte/value-identical and all new tables exist.
- Classification history is append-only; current-only records have NULL effective dates; no inferred historical group membership.
- Deterministic price return with positive, negative and zero returns; Decimal precision; non-trading-day exclusion; gaps remain NULL.
- Total-return dividend fixture with verified ex-date; unverified/missing ex-date excluded and quality state non-complete; price adjustment plus dividend not double counted.
- RS for all horizons against a fixture benchmark; no look-ahead; missing benchmark gives NULL and reason.
- Rotation respects historical membership, exposes coverage denominator, distinguishes performance rotation from actual cash flow.
- Rebuild is idempotent and methodology version changes preserve prior outputs.
- Pipeline integration and workbook export are network-free with existing MockTransport setup.
