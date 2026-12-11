# Claude Handoff — Tloomberg Sector Index Data

Date: 2026-12-11
Repository: ITMAhDIK/tsetmc_holders
Implementation branch: feat/sector-index-data-delivery
Base branch: feat/instrument-total-return-rs-rotation
Scope: source-data readiness and reproducible sector sample extraction only. No index calculation, benchmark selection, or site integration is performed in this repository.

## Status

The source-data delivery implementation is committed to feat/sector-index-data-delivery. The branch is intentionally separate from main and has not been merged. It is based on the existing BRSAPI / TSETMC schema-v5 analytics branch, not on the divergent export-integration branch.

The current CI workflow first runs focused sector-delivery, BRSAPI, and migration tests, then the complete repository test suite. The last observed CI run completed the focused step successfully; full-suite status must be checked on the latest branch head before reporting the implementation as fully green.

No production SQLite file was mounted in this implementation session. Therefore no real sector counts, raw-price date coverage, adjusted-price coverage, benchmark row counts, or selected production sample have been generated or claimed. The commands below create that real handoff on the machine that holds the active source database.

## Implemented files

- database/migrations.py — schema v6. Adds instrument_adjusted_price_downloads and adds nullable download_id to instrument_adjusted_prices. Legacy v5 rows are retained with download_id=NULL.
- database/repository.py — adjusted-price persistence now treats a successful non-empty type-3 response as a complete provider snapshot. It inserts a receipt, removes the prior current series for that instrument/provider, and inserts the new series in one transaction.
- tools/create_sector_index_snapshot.py — WAL-consistent, read-only scoped snapshot helper, extended to include classification history, adjusted prices, download receipts, and both market benchmark tables.
- tools/extract_sector_sample_v5.py — lists groups and produces a compact v5-compatible SQLite sample. Selection uses the union of historical and current sector classification joined by ins_code. It preserves history, adjusted candles, download receipts, and both official benchmarks.
- tools/refresh_adjusted_price_snapshots.py — targeted BRSAPI type-3 refresh for selected groups or explicit ins_codes only. It does not run the full shareholder collection pipeline. It bypasses the BRSAPI HTTP cache for these requests and resumes across quota-limited days by skipping instruments that already have a clean v6 receipt.
- tests/test_sector_index_data_delivery.py — covers v5-to-v6 migration, transactional replacement, group inventory, TSE+IFB mixed-group detection, sample contents, both benchmarks, and source-file immutability.
- docs/SECTOR_INDEX_DATA_DELIVERY.md — operational runbook and data limitations.
- docs/BRSAPI_INTEGRATION.md — type-3 semantics and relative-strength basis clarified.
- .github/workflows/sector-index-data-delivery.yml — focused checks plus the full test suite.

## How to produce the production sample

Run these from the repository root on the server/operator machine. First verify the active source database path and operational load. Do not copy only the main database file while a WAL writer is active.

1. Create a scoped snapshot:

    python tools/create_sector_index_snapshot.py \
      --source-db /verified/path/tsetmc_holdings.sqlite \
      --destination-db /safe/path/sector-index-source.sqlite \
      --minimum-free-gib 1.0 \
      --max-read-seconds 600 \
      --max-wal-growth-mib 256

   The helper requires WAL mode and existing readable -wal / -shm sidecars. If this condition is not met, stop and use an operator-prepared consistent SQLite backup. The utility does not run a checkpoint or change the source database.

2. Inventory group sizes and market composition:

    python tools/extract_sector_sample_v5.py \
      --db /safe/path/sector-index-source.sqlite \
      --list-groups

   Select at least three sector codes with different eligible member counts. Prefer one group with both TSE and IFB/IFB_BASE members, identified by has_tse_and_ifb=true.

3. Refresh type-3 series only for those groups. First inspect the plan:

    python tools/refresh_adjusted_price_snapshots.py \
      --db /verified/path/tsetmc_holdings.sqlite \
      --sector-code GROUP_A \
      --sector-code GROUP_B \
      --sector-code GROUP_C \
      --dry-run

   Set BRSAPI_API_KEY securely in the environment, then run the same command without --dry-run. The tool applies the schema-v6 additive migration using the repository's existing backup-before-migration policy. It uses the daily BRSAPI request limit. If the selection exceeds the remaining quota, run it again on a later day: already-receipted type-3 series are skipped. Use --force only to deliberately re-download an already-receipted series.

4. After refresh, create a fresh scoped snapshot and inspect group counts again. Then create one multi-group sample:

    python tools/extract_sector_sample_v5.py \
      --db /safe/path/sector-index-source-refreshed.sqlite \
      --sector-code GROUP_A \
      --sector-code GROUP_B \
      --sector-code GROUP_C \
      --out /safe/path/tloomberg-sector-index-sample.sqlite \
      --keep-raw-json

   Replace GROUP_A/B/C with actual codes selected from --list-groups. The extract is never overwritten; use a new output path for each run.

## Data contract for Claude

The sample contains:

1. Universe/identity: equity_universe and companies, joined only by ins_code.
2. Industry/sub-industry membership: instrument_classification_history plus instrument_classifications. Historical observations retain observed_at, effective dates where verified, membership_basis, quality_status, provider, endpoint and source URL.
3. Raw daily prices: trading_days, including is_trading_day, trades_count, p_closing, p_yesterday, volume, value, Gregorian/Jalali dates and provenance.
4. Issued shares: company_share_counts, including basis, data_available, effective_date and source provenance. Do not use companies.total_shares_current as historical data.
5. Vendor-adjusted series: instrument_adjusted_prices.
6. Type-3 batch receipts: instrument_adjusted_price_downloads, keyed by download_id and recording row_count, first_date, last_date, source URL, retrieved_at and content_sha256. Every current row written by schema v6 carries a download_id. A single current provider series must contain exactly one distinct download_id. A migrated legacy row with NULL download_id is not batch-certified and should be refreshed before it is treated as a uniform series.
7. Event evidence: corporate_actions, price_adjustment_observations, dividend_notices; these are source evidence, not a verified event ledger.
8. Benchmarks: market_indices and market_index_daily for TSE 32097828799138957 and IFB 43685683301327984.
9. Quality/provenance: data_gaps, collection_coverage, extract_info.

The sample file is intended to be read directly by the site sector_index_v2.data.v5_source V5Source adapter. The extra v6 download_id column and receipt table are additive; existing v5 table names and required columns are preserved.

## Findings / limits that Claude must preserve

### Membership

- Historical classification starts at the first observed sector classification date unless verified source_effective_date or backfilled_verified intervals exist.
- Never project today's classification backwards into dates before first observation.
- Treat current classification and historical observations as distinct evidence.

### Type-3 BRSAPI adjusted candles

Verified from the current implementation:
- The application requests Candlestick.php with type=3.
- The parser checks type==3 and consumes candle_daily_adjusted.
- The application stores adjusted OHLCV and calculates an adjusted-close return proxy.
- The application does not add CODAL DPS on top of type-3 adjusted returns.

Not verified:
- Exact coverage of cash dividends, capital increases, rights, bonus shares, stock dividends or splits.
- Whether the provider re-back-adjusts the entire historical series on each retrieval.

Before v6, rows were upserted date-by-date without a download timestamp or batch identifier. Old non-overlapping dates could remain while overlapping dates were replaced, so legacy v5 data may mix download bases. Schema v6 prevents new writes from mixing download batches by atomically replacing the current instrument/provider series. Legacy download_id=NULL rows are not retroactively certified; refresh the sample symbols to create clean receipts.

### Benchmarks and relative strength

- Both official headline benchmark series are included.
- A mixed TSE+IFB sector's benchmark policy remains an explicit decision for the sector-index methodology; this data package deliberately does not choose a blended benchmark or silently use one exchange's index.
- Official headline indices are price benchmarks. The current holder-side instrument RS implementation uses raw instrument price returns versus the matching same-market price-index return (return_basis=raw_price_vs_official_index).
- Type-3 adjusted stock returns must not be compared directly with an official price index and called comparable total-return RS. A TR-relative-strength implementation needs a verified benchmark TR series or a documented consistent basis.

### Other methodology decisions remain open

This data task does not assign:
- periods_per_year;
- max_gap_sessions;
- min_coverage;
- Gregorian vs Jalali rebalance calendar;
- mixed-market benchmark policy;
- interpretation of trading_days.p_yesterday as a detector of unrecorded corporate actions.

### Dividends and corporate events

- CODAL notices are not verified cash-dividend events; ex_date may be NULL.
- Do not infer ex_date from announcement, assembly or payment dates.
- Price adjustment feed rows and share-count changes are raw evidence; do not translate generic events into rights/bonus/split semantics without validation.
- Do not double-add DPS to a type-3 adjusted-close return series unless provider adjustment coverage is established.

## What must be reported back after the server run

Include the exact:
- sample file path, byte size, and SQLite integrity_check;
- selected sector codes/names and eligible instrument count by market;
- per-table row counts from extract_info;
- for each sample instrument, raw-price first/last date and row count;
- adjusted-price row count, first/last date, download_id, retrieved_at and distinct-download-ID count;
- benchmark row counts/date ranges for both IDs;
- classification observation counts and membership_basis distribution;
- missing tables and any instruments with no type-3 data or download_id=NULL.

Do not label the data production-verified solely because the SQLite extract passes integrity_check or CI is green. The live-source coverage and type-3 adjustment semantics are separate validation gates.
