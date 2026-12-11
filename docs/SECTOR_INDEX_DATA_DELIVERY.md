# Sector Index Data Delivery — TSETMC Holders

## Purpose

This repository supplies the source-data extract requested by the Tloomberg Sector Indices v2 project. It does not calculate or publish sector indices. The handoff is a compact SQLite database that preserves the existing v5-compatible source tables and adds auditable type-3 download lineage.

The extract is intended to be passed to the tsetmc_site tool / Claude together with docs/sector_indices_v2/MASTER_PLAN.md and INDEX_FORMULAS.md.

## What is included

For the selected eligible ordinary-equity sector members (joined only by ins_code):

- equity_universe and companies, including market identity and eligibility.
- instrument_classification_history and instrument_classifications: all stored classification observations and the latest current snapshot.
- trading_days: raw official price fields, executed-session flags, volume/value, p_yesterday, source and retrieval metadata.
- company_share_counts: dated issued-share history and original sampling/availability basis.
- instrument_adjusted_prices: current BRSAPI Candlestick type-3 adjusted series.
- instrument_adjusted_price_downloads: one immutable receipt per successful type-3 response (download ID, exact row count, first/last date, source URL, retrieval timestamp and content SHA-256).
- price_adjustment_observations, corporate_actions, and dividend_notices as distinct raw evidence sources.
- market_indices and market_index_daily for both official headline benchmarks:
  - TSE: 32097828799138957
  - IFB: 43685683301327984
- data_gaps and collection_coverage when available.

The extractor includes the union of historical classification observations and the current classification snapshot when resolving the requested group codes. A group is never treated as having membership before its first stored observation unless an explicit verified effective interval is present in the source.

## Safe workflow for the production database

Do not point long analytical jobs at the live operational database by default. First identify the active source database path on the host and confirm load, WAL size and disk capacity. The scoped snapshot helper opens the source read-only, pins a consistent WAL snapshot, copies only the small market universe plus eligible ordinary-equity data, enforces read-time/WAL-growth limits, runs integrity_check on the resulting copy and atomically publishes a new target without overwriting.

    python tools/create_sector_index_snapshot.py \
      --source-db /verified/path/tsetmc_holdings.sqlite \
      --destination-db /safe/path/sector-index-source.sqlite \
      --minimum-free-gib 1.0 \
      --max-read-seconds 600 \
      --max-wal-growth-mib 256

The helper requires an existing readable WAL and SHM sidecar and expects journal_mode=wal. If the live deployment does not meet those conditions, stop and use an operator-prepared consistent SQLite backup/snapshot; do not copy only the main database file while WAL writes are active.

## Inspect the group universe

Run this against the scoped snapshot:

    python tools/extract_sector_sample_v5.py \
      --db /safe/path/sector-index-source.sqlite \
      --list-groups

The output reports each sector code/name, eligible ordinary-equity counts by TSE, IFB, and IFB_BASE, total count, and whether the group contains both TSE and IFB instruments. Choose at least three groups with materially different sizes, including one marked has_tse_and_ifb=true, where available. Do not choose by ticker labels; use the returned sector codes.

## Refresh type-3 candles for the selected sample only

Schema v6 adds a download receipt and a download_id column to current adjusted-price rows. Every successful non-empty type-3 response now replaces the previous series for that instrument/provider in one SQLite transaction. All current rows for one instrument/provider therefore point to exactly one download ID. The receipt keeps a content hash and date range. An empty response is a no-op and cannot erase a previously stored good series.

The targeted refresh utility does not run the full shareholder pipeline, does not request raw prices or investor flow, and does not refresh the whole universe. It only calls BRSAPI Candlestick.php?type=3 for the selected eligible group members. It uses the configured BRSAPI daily request budget and is resumable: on later runs, instruments with a clean v6 download receipt are skipped automatically, allowing large samples to continue after the daily quota is reached.

Configure BRSAPI credentials outside the command line / source control:

    export BRSAPI_API_KEY="..."

    python tools/refresh_adjusted_price_snapshots.py \
      --db /verified/path/tsetmc_holdings.sqlite \
      --sector-code 27 \
      --sector-code 31

Use --dry-run first to inspect the selected symbols without migration, writes or network requests. Add --force only when deliberately refreshing instruments that already have a clean v6 batch. Do not run a full-universe refresh merely for this sample.

After refresh completes (and after confirming the correct live database was targeted), create a new scoped snapshot. Then inspect the group inventory again and create the sample from the refreshed snapshot.

## Create the sample database

    python tools/extract_sector_sample_v5.py \
      --db /safe/path/sector-index-source-refreshed.sqlite \
      --sector-code 27 \
      --sector-code 31 \
      --sector-code 44 \
      --out /safe/path/tloomberg-sector-index-sample.sqlite \
      --keep-raw-json

Pass at least one full group. The three codes above are examples only; choose actual groups from --list-groups. The output is schema-preserving for the v5 source tables and also carries the v6 adjusted-price receipt table/column. Both official market benchmark histories are included by default. The output is never overwritten. Use a new output filename for a new extract.

The extractor prints:
- exact selected instrument count;
- TSE / IFB / IFB_BASE counts;
- row counts for every copied table;
- default benchmark codes;
- tables missing from the source;
- output PRAGMA integrity_check.

The output database remains compatible with the tsetmc_site V5Source adapter; it can be read by the site's tools/extract_sector_sample_v5.py contract and by the current sector_index_v2.data.v5_source adapter. No index calculation or index methodology decision is made here.

## BRSAPI type-3 semantics: what is and is not established

### Established from this repository's implementation

- The collector requests Candlestick.php with type=3.
- The parser requires the response's type field to equal 3 and reads candle_daily_adjusted.
- The implementation takes the close value as the adjusted close and persists adjusted OHLCV.
- The documented instrument-level return proxy is adjusted_close[t] / adjusted_close[t-1] - 1.
- The analytics methodology explicitly says CODAL DPS is not added on top of this series, to avoid double-counting if dividends are already reflected in the vendor-adjusted close.

### Not established; do not claim it as fact

This repository does not contain authoritative provider documentation or a controlled source reconciliation proving whether type 3 adjusts for:
- cash dividends;
- capital increases / rights issues;
- bonus shares / stock dividends;
- share splits or other capital events.

It is also not proven here whether the provider recomputes/back-adjusts the entire historical series after each corporate event or serves a partially rolling adjustment base. The response parser sees the returned payload, not the provider's internal adjustment policy. These questions remain provider-semantics-unverified and require vendor documentation or independent sample reconciliation around verified corporate actions.

### Download mixing and schema-v5 legacy data

Before schema v6, adjusted rows were upserted date-by-date under (ins_code,date,provider) and the table had no download timestamp/batch ID. A later response could update overlapping dates while old non-overlapping dates remained. Therefore, a v5 table could contain rows from multiple downloads/adjustment bases, and the old data cannot be certified as one coherent download retrospectively.

From v6 onwards, each successful non-empty response is written transactionally as one snapshot and every current row carries the same download_id. The receipt is retained in instrument_adjusted_price_downloads. Legacy rows migrated from v5 have download_id=NULL; they stay explicitly unverified until refreshed by tools/refresh_adjusted_price_snapshots.py.

## Important boundaries for Claude / Tloomberg

- Historical membership starts at the first observed classification date unless the source provides a verified source_effective_date or backfilled_verified interval. Do not backfill membership into earlier dates.
- Current sector classification and historical observations are separate datasets; do not collapse them into one timeless mapping.
- company_share_counts must retain basis, data_available, and dates. Do not replace missing counts with companies.total_shares_current.
- Price-adjustment observations and corporate actions are raw evidence, not a verified event ledger.
- CODAL dividend notices are not verified cash-dividend events. ex_date may remain NULL. Do not infer it from assembly, announcement or payment dates.
- Do not add CODAL DPS to the type-3 adjusted series without a provider-verified adjustment policy.
- The official TSE/IFB headline indices are price-index benchmarks. The current package supplies both histories but does not decide which benchmark a mixed-market group should use, nor does it create a blended benchmark.
- Comparing type-3 adjusted stock return (total-return proxy) with a headline price index is an apples-to-oranges comparison unless both legs are placed on a comparable return basis. The site plan's conservative price-relative-strength calculation should use raw stock price return versus the matching price benchmark; TR-relative-strength needs a verified benchmark total-return series.
- periods_per_year, max_gap_sessions, min_coverage, and Jalali-vs-Gregorian rebalance rules are methodology decisions for the index project. This data exporter does not silently assign values to them.
- trading_days.p_yesterday is exported unchanged. Its exact meaning and whether it reliably signals all unrecorded corporate actions still require source reconciliation.

## Test commands

    python -m pytest tests/test_sector_index_data_delivery.py -q
    python -m pytest tests/test_brsapi_integration.py tests/test_migration_and_parsers_v2.py -q
    python -m pytest tests -q

CI uses synthetic fixtures only. A passing test suite proves software behaviour against those fixtures; it does not certify coverage or semantics of the live production database or BRSAPI.
