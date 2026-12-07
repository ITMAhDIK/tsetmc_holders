# Sector Index Data Readiness — Repository Audit

**Status:** Phase 0 audit only. This document is an initial, source-verified audit; it is not a claim that the repository is ready to supply Tloomberg's four sector indices.

## Scope

This repository is responsible for collecting and preserving source data and exporting it. Sector index calculations, weighting, normalization, total-return calculations, backtesting, APIs, and Tloomberg UI remain out of scope.

## Git isolation

- Base branch: `main`
- Base commit: `2385f8a8c7540002c0509409a5f60954627cf357`
- Dedicated branch: `feature/sector-index-data-readiness`
- The feature branch was created directly from the above main commit.
- No changes were made to `main`; no merge was performed.

## Verified current architecture

The repository is a Python + SQLite pipeline with the following relevant components:

| Concern | Existing implementation |
|---|---|
| CLI / orchestration | `main.py`, `collectors/pipeline.py` |
| Daily prices | `collectors/prices.py`, TSETMC `ClosingPrice/GetClosingPriceDailyList/{insCode}/0` |
| Issued-share observations | `collectors/total_shares.py`, TSETMC `Instrument/GetInstrumentHistory/{insCode}/{dEven}` |
| Current instrument metadata | `collectors/companies.py`, `Instrument/GetInstrumentInfo/{insCode}` |
| Share-change events and price adjustments | `collectors/corporate_actions.py` |
| SQLite schema / migrations | `database/sqlite.py`, `database/migrations.py` |
| Persistence | `database/repository.py` |
| Workbook generation | `exporters/excel.py` |
| TSETMC URL registry | `providers/tsetmc/endpoints.py` |
| Parsing / models | `providers/tsetmc/parser.py`, `providers/tsetmc/models.py` |

The existing schema migration target is version 2. Migration code documents additive schema changes and a pre-migration backup for existing databases.

## Dataset audit

### Daily prices — partially available

- Existing table: `trading_days`.
- Existing collector: `collectors/prices.py`.
- Existing fields include Gregorian date, Jalali date, trading-day flag, OHLC-like price fields, previous price, trades, volume, value, source URL, and retrieval timestamp.
- The collector validates the daily-price response and refuses to replace stored history when provable truncation is detected.
- The current per-instrument workbook exporter does not yet expose a dedicated complete `prices` worksheet.
- The repository documents `pClosing` as the default official closing-price field and `pDrCotVal` as the optional last-trade field.

### Issued shares — partially available

- Existing table: `company_share_counts`.
- Existing collector: `collectors/total_shares.py`.
- Stored fields include observation date, total and previous shares, change, basis, availability flag, effective date, source, source URL, retrieval timestamp, and note.
- The collector uses dated instrument-history observations and has adaptive/sampled behavior; therefore the resulting series must not be described as a complete daily issued-share history.
- The existing workbook contains company/holding-oriented data, not the requested standalone `issued_shares_history` worksheet.

### Industry classification — not yet verified as required

- Current metadata/equity-universe structures include fields such as `flow_title` and `cgr_val_cot` used for market/board eligibility decisions.
- The endpoint registry and current instrument-info model document current identity, issued shares, ETF fields, and board/classification evidence such as `flowTitle` and `cgrValCot`.
- This audit has not verified the semantics, presence, or parser support for `cSecVal`, `lSecVal`, `cSoSecVal`, and `lSoSecVal`. They must not be treated as implemented until verified against authoritative response evidence.
- Board/market classification must remain distinct from industry/subsector classification.

### Cash dividends — missing

- No dedicated dividend collector or persistent dividend-event table was identified in the inspected architecture.
- The existing `ClosingPrice/GetPriceAdjustList/{insCode}` feed is collected as price-adjustment evidence and stored in the corporate-actions system under a separate source category.
- The repository itself documents that price-adjustment rows may include dividends/rights and do not establish verified DPS or Ex-date.
- No CODAL/issuer disclosure endpoint has yet been verified in this environment. No endpoint or field mapping is assumed.
- Total-return inputs must therefore be considered unavailable/incomplete until dividend DPS and Ex-date evidence is collected and validated.

### Price adjustments and corporate actions — partially available

- Existing `corporate_actions` storage preserves event date/type, old/new share counts, ratio, source endpoint/URL, retrieval timestamp, verification status, and notes through the existing pipeline.
- Price adjustments from `GetPriceAdjustList` are represented as `price_adjustment` records and explicitly do not change holder share counts.
- A dedicated raw `price_adjustments` worksheet is not yet present in the existing workbook exporter.
- The existing corporate-actions sheet should be preserved; unverified events must not be promoted to confirmed capital increases or dividends.

## Current workbook

The inspected exporter creates per-instrument workbooks with existing sheets including `company_history`, `shareholders`, `holdings_history`, `corporate_actions`, `reconciliation`, `data_gaps`, `errors`, and `metadata` (plus conditional identity/other-holdings sheets). It does not currently provide the four requested dedicated sheets:

- `prices`
- `issued_shares_history`
- `dividend_history`
- `price_adjustments`

The existing sheets and their columns must remain backward compatible.

## Environment and verification limitations

- Repository guidance states that live TSETMC access is unavailable from the build environment and that live endpoint shape changes must be checked using `tools/discover.py` from a suitable network.
- The endpoint registry marks some feeds as `recorded_sample` and others as `documented`; neither label means the endpoint was verified live during this audit.
- This audit did not execute the repository test suite or download live market history.
- No historical coverage counts, instrument-level first/last dates, dividend coverage counts, or workbook validation counts are claimed here. These require executing against an actual database and representative instrument set.

## Implementation plan

1. **Phase 1 — prices and issued shares:** add dedicated historical worksheets using the existing persisted source records; include provenance, price basis, availability/reliability status, and per-instrument coverage/gap reporting. Do not reconstruct prices from holdings and do not fabricate daily share counts.
2. **Phase 2 — industry classification:** verify the official TSETMC metadata response and exact semantics of the four requested fields; extend existing instrument metadata additively and test parsing with captured fixtures.
3. **Phase 3 — dividends:** investigate CODAL/issuer disclosure sources and verify structured access before implementing. Persist notice identity/revisions and distinguish verified event, verified zero, unavailable, and pending verification. Leave DPS/Ex-date unavailable when the source does not establish them.
4. **Phase 4 — price adjustments/corporate actions:** export raw adjustment evidence independently and preserve existing corporate-action information.
5. **Phase 5 — pipeline/export integration:** make collectors independently runnable, incremental, resumable, and non-blocking for unrelated collectors; extend workbook metadata and coverage reports.
6. **Phase 6 — validation:** run focused mocked tests, then validate a workbook against a limited representative set using a real local database. Record exact coverage and unresolved gaps.

## Readiness conclusion

| Input | Current assessment |
|---|---|
| Historical daily prices | Partially available in SQLite; dedicated export and coverage report remain |
| Historical issued shares | Partially available; adaptive/sampled observations require explicit reliability reporting and dedicated export |
| Current industry/subindustry classification | Not verified for the requested fields |
| Verified DPS + Ex-date history | Missing / not verified |
| Raw price-adjustment evidence | Partially available in SQLite; dedicated export remains |
| Corporate actions | Existing source data available; preserve verification distinctions |

**Conclusion:** the current repository is not yet data-ready for all four Tloomberg sector-index variants. In particular, a total-return index cannot be declared ready without verified DPS and Ex-date coverage. This document records the audit baseline only; implementation phases remain open.
