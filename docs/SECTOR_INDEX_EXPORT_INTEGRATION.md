# Sector Index Export Integration

## Scope and safety boundary

This branch adds a read-only export foundation over persisted TSETMC/CODAL records. It does not start collectors, issue network requests, run migrations, or write to the source database. It does not change shareholder history, ownership or portfolio behaviour.

The exporter requires an operator-prepared SQLite snapshot, but does **not** require a full copy of the 11 GB source database. The new `tools/create_sector_index_snapshot.py` utility creates a scoped snapshot containing the full small `equity_universe`, associated company/classification rows, and eligible ordinary-equity prices, dated share counts, classification observations, adjusted type-3 candles and batch lineage, investor flows, stored instrument-return/RS calculations, group-rotation rows, benchmark histories, events, notices, gaps and coverage. It copies table DDL and rows in bounded batches; it does not copy shareholder ownership histories, HTTP cache or unrelated operational records.

The utility first requires existing, readable -wal and -shm sidecars. It refuses to open a source that could cause SQLite to create or repair those files. It then opens the operational DB through SQLite URI mode=ro, sets query_only, and pins one read transaction before reading source schema/version metadata and copying rows. It monitors maximum read time and source WAL growth and aborts without publishing a snapshot when either limit is exceeded. It checks destination free space, writes a temporary snapshot on the destination filesystem, persists original source lineage metadata inside the snapshot, runs PRAGMA integrity_check on that new snapshot, then publishes it with an atomic no-replace hard-link operation (the temporary name is removed afterwards). It refuses to overwrite existing files, including a target created during the final publish race. It does not run a production checkpoint or modify source settings.

A consistent scoped read still holds a reader snapshot while it runs. Before using it on Production, inspect host load, active writers, WAL size, destination disk capacity and checkpoint behaviour; run off-peak with conservative time/WAL limits and stop if growth or time exceeds the configured bound. A source transaction that aborts is closed, allowing normal checkpoint progress to resume. Do not copy only the main database file while WAL is active, and do not run the helper until runtime paths and free-space constraints are freshly verified.

The export command then opens the supplied **scoped snapshot** using SQLite URI `mode=ro` and `PRAGMA query_only=ON`. It starts a read transaction on that compact snapshot and writes only the bundle output directory.

## Contract v1.2 — schema v6 inputs

The bundle uses deterministic gzip-compressed UTF-8 CSV, plus JSON quality reports. It uses the Python standard library only; Parquet is not required. CSV numeric values are emitted as text without application rounding. NULL is an empty field. Dates are Gregorian ISO YYYY-MM-DD; source Jalali dates remain in separate fields.

Bundle layout:

- manifest.json
- checksums.sha256
- universe/universe.csv.gz (the complete stored universe: eligible, excluded and review)
- classifications/classifications.csv.gz (latest TSETMC identity snapshot)
- membership_history/membership_history_YYYYMM.csv.gz (all stored point-in-time classification observations, source/effective dates and membership basis)
- adjusted_prices/adjusted_prices_YYYYMM.csv.gz (active BRSAPI type-3 candles with batch identity and revision metadata)
- adjusted_price_batches/adjusted_price_batches.csv.gz (one row per captured type-3 response batch)
- benchmark_catalog/benchmark_catalog.csv.gz (official TSE and IFB benchmark descriptors)
- benchmarks/benchmarks_YYYYMM.csv.gz (official TSE/IFB daily price-index levels)
- investor_flow/investor_flow_YYYYMM.csv.gz (persisted BRSAPI individual/legal daily flows)
- instrument_returns/instrument_returns_YYYYMM.csv.gz (persisted daily price/total-return calculations with methodology version and quality)
- instrument_relative_strength/instrument_relative_strength_YYYYMM.csv.gz (persisted instrument RS by benchmark and horizon)
- group_rotation/group_rotation_YYYYMM.csv.gz (persisted sector/subsector rotation, coverage, cap/equal-weight return and breadth/flow fields)
- unresolved_classification/unresolved_classification.csv.gz (exact eligible ordinary IDs without a current industry code)
- prices/prices_YYYYMM.csv.gz
- shares/shares_YYYYMM.csv.gz
- shares_asof/shares_asof_YYYYMM.csv.gz (one row per selected price observation)
- corporate_actions/corporate_actions.csv.gz
- price_adjustments/price_adjustments.csv.gz
- dividend_notices/dividend_notices.csv.gz
- quality/quality.csv.gz
- quality/coverage.json
- quality/reconciliation.json

The manifest records contract version, export mode, source repository commit when available, logical SQLite snapshot identity, schema digest, SQLite user_version/page geometry, query parameters, instrument counts, per-dataset/per-file row counts, unique-key counts, rejected/duplicate counts, checksums, date encoding, price units policy and all source-basis rules. The snapshot ID is a logical lineage token derived from source file metadata and SQLite schema/page metadata; it is not a cryptographic hash of the entire database. The manifest never contains the absolute database path or connection credentials.

### Operational universe and current classification

The complete stored equity_universe is exported to universe/universe.csv.gz, including eligible, excluded and review decisions. Price, shares and per-instrument evidence datasets are limited to the selected ordinary-equity IDs: decision=eligible, kind=ordinary_equity and market in TSE, IFB or IFB_BASE. When a group filter is supplied and classification history exists, the selected instrument set is the union of eligible instruments with at least one stored observation in the requested group(s); their full forward-only membership observations are then exported separately. If history is unavailable, the exporter falls back to the current classification snapshot and labels the limitation. Ticker text is never used as an identity key.

The latest industry/sub-industry snapshot comes from instrument_classifications. The `membership_history` dataset separately exports every stored `instrument_classification_history` observation, including `observed_at`, optional `observed_date`, explicit `effective_from`/`effective_to`, provider, source and `membership_basis`. `first_observed` and `brsapi_observed_snapshot` are forward-only observations, not verified legal effective dates. Only `source_effective_date` and `backfilled_verified` with explicit dates may be treated as verified intervals. The exporter does not fabricate intervals or project a current classification backwards.

### Prices

The prices dataset exports raw official daily price fields from trading_days, retaining the source URL, retrieval timestamp, Gregorian/Jalali dates and trading-day flag. p_closing is not replaced with an adjusted price. A stored no-trade reference-price row is labelled separately from an observed trade. A missing source row is not automatically labelled a holiday, suspension or no-trade event; those distinctions require collection/exchange-calendar evidence.

### Issued shares

The canonical source is company_share_counts, not companies.total_shares_current and not an inferred forward-fill from company_daily. The shares dataset retains every stored dated share row and its original basis. Only a positive row with basis=dated_instrument_history and data_available=1 is labelled observed. bracketed_equal_samples remains sampled; unavailable and unknown remain explicit.

The shares_asof dataset adds one row for every exported daily price observation. It selects the latest directly observed dated_instrument_history count on or before that price date, never a bracketed sample or current-share fallback. It records:
- the requested price date;
- the actual source observation date;
- the issued-share count and original basis;
- the age in instrument trading sessions since the source observation;
- source URL and retrieval time;
- observed_asof or missing_asof status.

An observed_asof row is suitable for an index input only as a last-known observed share count. Its age remains visible for validation and methodology review. No age threshold is invented by this exporter. If the approved index methodology requires a maximum age, that rule must be added and tested as a separate gate. A missing_asof row is not converted to zero or filled from the current share count.

### BRSAPI type-3 adjusted candles and download lineage

`adjusted_prices` exports the currently active `instrument_adjusted_prices` read model. Each row is linked to an active download batch when available. `adjusted_price_batches` records the response batch ID, provider, endpoint, source URL, retrieval timestamp, first/last dates, row count, content SHA-256, previous batch, overlap comparison counts, history-revision flag, and explicit semantics/completeness status.

Starting with schema v6, every successful type-3 response replaces the active instrument/provider history atomically. This prevents the old row-wise upsert path from leaving dates from multiple responses mixed together. Previous batch metadata remains available. When a new response changes values on overlapping dates, `history_revision_detected=1` and the changed/compared row counts are exported. The batch record is evidence of one captured response, not proof that the provider returned a complete all-time history.

**Adjustment semantics remain unverified.** The provider documentation describes type 3 as an adjusted-close total-return proxy and says CODAL DPS is not added again, but this repository has not independently verified whether the adjustment includes cash dividends, capital increases, bonus shares, all action types, nor whether each download re-back-adjusts the entire historical series. The export labels these points `vendor_type3_components_unverified` and `single_response_snapshot_history_completeness_unverified`; it must not be represented to Claude as independently confirmed vendor semantics. The batch overlap comparison can detect observed revisions between our successive downloads, but cannot establish why the vendor changed the values.

### Existing computed analytics and investor flows

The scoped snapshot and CSV bundle also carry the already-persisted analytics tables from the BRSAPI/market-analytics pipeline:

- `investor_flow`: individual/legal daily buy/sell counts, volume, values and net flow values from the BRSAPI history endpoint.
- `instrument_returns`: daily price return, price-return index, total return, total-return index, source close/adjusted close, methodology version and quality notes.
- `instrument_relative_strength`: instrument and benchmark compounded returns, relative-strength value/rank, benchmark ID/type, horizon, return basis and methodology version.
- `group_rotation`: sector/subsector relative strength, rank movement, expected/observed constituent counts, coverage ratio, group total/cap-weighted returns, individual/legal flow and advance/decline/flat breadth fields.

These are exported as stored, derived results. The current instrument RS pipeline declares `return_basis=raw_price_vs_official_index`: raw TSETMC price return versus the same-market official price-index return. Group-rotation RS uses this price basis, while its equal-/cap-weighted group-return fields use the separate type-3 adjusted-return proxy. This separation matters: the current RS leg is not the type-3 total-return leg. This pipeline does not recalculate the analytics or upgrade a `partial` quality status to complete. Retain methodology versions, benchmark IDs, return basis and quality labels when using them. A downstream index builder can inspect and compare these series with its own calculations; it should not treat their existence as proof that the relevant methodology gate has passed.

### Official market benchmarks

`benchmark_catalog` and `benchmarks` include the two benchmark-code series currently configured by the existing per-instrument analytics mapping, regardless of the selected equity group: TSE is mapped to `32097828799138957`; IFB and IFB Base are mapped to `43685683301327984`. The source metadata (`market`, `index_name`, `index_kind`, `provider`) is preserved when present. The code mapping itself has not been independently reconciled against a live official index catalogue in this task; cross-check the catalogue row before labelling a series with a specific index name. The price-only versus dividend-inclusive/total-return treatment is also not independently verified; do not label either series as price or total return until the official methodology is checked. A group containing TSE and IFB constituents is not assigned a synthetic composite benchmark by this exporter. The policy choice for such mixed groups remains an explicit methodology decision.

**Comparability warning:** the persisted instrument RS series uses raw TSETMC stock-price returns against percentage changes in the official benchmark index-level series (`return_basis=raw_price_vs_official_index`). The benchmark's price-versus-total-return treatment is not independently verified here, so like-for-like comparability is still an open methodology gate. Do not substitute type-3 adjusted total-return proxy returns into this RS calculation unless the benchmark is first verified as a compatible total-return series or a methodology exception is approved. Group rotation currently combines this raw-price-basis RS with separate type-3 adjusted-return group performance fields.

### Corporate actions and price adjustments

corporate_actions are exported as raw evidence with the source endpoint/category, raw action type, old/new shares, reported ratio, source URL and stored verification label. A generic capital increase is not rewritten as a bonus issue, rights issue or split. Dated-share-derived changes, share-change feed records and price-adjustment feed records remain separately identifiable.

price_adjustments is a separate raw evidence dataset. An adjusted/unadjusted close pair or corporate type code is not automatically a verified corporate action and is never treated as a cash dividend. This export does not populate the site's verified sector_index_events table.

### Dividends

dividend_notices exports CODAL notice discovery records only. A parsed DPS with missing Ex-date or verification_status=notice_discovered is not a verified cash dividend. The exporter never maps dividend_notices into dividends/cash_dividends and never infers Ex-date from assembly/payment dates or price-adjustment ratios. Total Return remains blocked until explicit Ex-date and event verification requirements are satisfied.

### Quality, coverage and reconciliation

quality/quality.csv.gz retains source data_gaps. quality/coverage.json retains per-instrument collection_coverage. quality/reconciliation.json reports the stored universe categories, total eligible ordinary-equity count, number of selected instruments, current group count, missing current classification count, issued-share basis counts, price dates with no observed shares as-of, action verification labels, dividend notice counts, and coverage status counts. These are snapshot-scoped reports, not historical membership coverage certification. The exact unresolved IDs and identifying fields are also exported to `unresolved_classification/unresolved_classification.csv.gz`.

## CLI

The command accepts only a caller-prepared snapshot. It never defaults to a live production path. The export tool and selected-group sample extractor operate only on the explicit snapshot file; neither contacts production nor runs the collectors.

### Prepare the source data before snapshotting

The snapshot and exporter are read-only. They do not perform collection or recalculate analytics. On the normal application host, first ensure the required TSETMC data and BRSAPI backfill are present. BRSAPI adjusted candles and investor flows require `BRSAPI_API_KEY`. The collection pipeline refreshes official benchmark histories on its normal first-eligible-symbol path.

If the persisted per-instrument return/relative-strength and group-rotation tables are stale, run the existing local-only rebuild **before** creating the snapshot:

```bash
python main.py --rebuild-analytics
```

This command updates derived analytics tables in the operational SQLite database; it is separate from the read-only snapshot/export process. Use the normal backup/change-control practice for that database. Do not run the rebuild against the scoped snapshot or expect the exporter to calculate missing analytics.


First create a **scoped** snapshot after an operator has checked production load, WAL growth and free disk space:

    python tools/create_sector_index_snapshot.py --source-db /srv/tloomberg/source/tsetmc_holdings.sqlite --destination-db /safe/snapshots/sector-index-source.sqlite --minimum-free-gib 1.0 --max-read-seconds 600 --max-wal-growth-mib 256

Then run the exporter against that scoped copy. The scoped snapshot includes full `equity_universe`, the related prices/shares/classifications/events, classification history, type-3 candles and batch lineage, and both benchmark series. It intentionally excludes shareholder histories and unrelated operational tables.

Dry-run:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/sector-index-source.sqlite --sector-index-output-dir output/sector_index_export/v1 --sector-index-dry-run

Full export:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/v1 --sector-index-from-date 2024-01-01 --sector-index-to-date 2026-12-31 --sector-index-full-refresh

Exact current group filter:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/group-10 --sector-index-group-code 10


### Produce a Claude-ready sample for one or more complete groups

Use the read-only sample extractor on the scoped snapshot. Repeat `--sector-code` for two or three groups of different sizes. Prefer at least one group whose selected constituents include both TSE and IFB. The sample selection uses all observed classification-history rows for the requested group(s), not just the latest snapshot.

```bash
python tools/extract_sector_sample_v5.py \
  --db /safe/snapshots/sector-index-source.sqlite \
  --sector-code 27 \
  --sector-code 28 \
  --out /safe/snapshots/sector-index-groups-27-28.sqlite
```

By default, raw provider JSON payloads are blanked to `{}` while original source URLs, timestamps, structured fields and schema are retained. Add `--keep-raw-json` only when the recipient needs the raw payload and the file can be shared safely.

The generated SQLite sample contains the selected eligible instruments, raw TSETMC prices, dated shares, all available classification observations, adjusted candles and batch lineage, persisted investor flows, price/total-return and relative-strength outputs, selected group-rotation rows, corporate-action/price-adjustment/dividend-notice evidence, and the two official benchmark histories. Its `extract_info` table records the selected IDs, market mix, group register, table row counts and benchmark codes. The source snapshot is opened read-only and its bytes are checked by tests to remain unchanged.

Manifest verification:

    python main.py --verify-sector-index-export --sector-index-output-dir output/sector_index_export/v1

An incremental invocation creates an immutable date-scoped delta bundle in a new directory. It cannot be combined with group or instrument filters and is not merged into a prior bundle. A delta cannot be staged as a full source snapshot; it must first be reconciled against an explicitly selected base bundle by a separately reviewed process.

## Known limitations

- This implementation has not inspected the live production server or verified active source/Sidecar paths.
- The scoped snapshot utility and group sample extractor retain raw inputs plus persisted return, relative-strength, rotation and flow outputs. They are implemented and synthetically tested; they have not been run against Production.
- It has not run a full export against the production data.
- It does not acquire missing price, share, classification, corporate-action or dividend records; it only transfers persisted rows.
- It exports recorded classification observations, but does not independently create or certify historical effective membership intervals.
- It does not certify corporate action economics or cash dividends.
- It does not publish or calculate sector indices.

## Numeric precision and units caveat

The source repository's `utils.numbers.db_num()` converts non-integral `Decimal` values to Python `float` before persisting them into SQLite. The exporter adds no further rounding and preserves the values it reads, but it cannot recover precision already lost upstream. The manifest therefore declares the raw TSETMC price scale as preserved and explicitly sets `unit_verification_status=unverified`; currency is not inferred. This export is a data-transfer artifact, not a price-unit certification.

## Focused snapshot tests

The synthetic snapshot test verifies that eligible-only time series are copied while the full small operational universe is retained, that the source file remains unchanged, and that the scoped result passes SQLite integrity checking. It is not a live-server or production-database test.


## Live operational database audit (read-only)

Before using the scoped-snapshot helper, independently identify the active source DB and Site Sidecar from the running deployment. Do not assume that an example environment file or an old report identifies the active files.

The repository includes \`tools/sector_index_live_source_audit.py\`. It opens only an explicit database path through SQLite URI \`mode=ro\`, enables \`query_only\`, and does not run migrations, checkpoints, backups, or write tests. It reports SQLite database_list, journal mode, page geometry, freelist, schema DDL, column definitions, indexes, foreign keys, row counts, distinct IDs/dates, date ranges, null rates for selected contract fields, non-positive numeric counts, invalid dates/IDs, duplicate logical keys, and eligible-universe/reference comparisons. It does not run \`integrity_check\` unless explicitly requested.

Run the audit separately against each actual host path verified from the active container mounts:

    python tools/sector_index_live_source_audit.py \
      --database /srv/tloomberg/source/tsetmc_holdings.sqlite \
      --reference base=/path/to/data/instrument_sectors.json \
      --reference enriched=/path/to/sector_reference_enriched.json \
      --output /tmp/sector-index-source-audit.json

For the Site Sidecar, first obtain its host path from the active Docker mount table, then run the same read-only audit:

    python tools/sector_index_live_source_audit.py \
      --database /verified/host/path/site_data.sqlite \
      --output /tmp/sector-index-sidecar-audit.json

The following host commands are read-only and help prove runtime path identity. Replace the container name with the active Tloomberg application container discovered through \`docker ps\`:

    docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
    docker inspect <container> --format '{{range .Mounts}}{{println .Source "=>" .Destination "rw=" .RW}}{{end}}'
    docker inspect <container> --format '{{.Path}} {{json .Args}}'
    docker inspect <container> --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^MARKET_SOURCE_DB_PATH='
    readlink -f /srv/tloomberg/source/tsetmc_holdings.sqlite
    stat -Lc '%d:%i %s %n' /srv/tloomberg/source/tsetmc_holdings.sqlite
    ls -l /srv/tloomberg/source/tsetmc_holdings.sqlite-wal /srv/tloomberg/source/tsetmc_holdings.sqlite-shm 2>/dev/null
    df -h /srv/tloomberg/source /safe/snapshots

To prove whether the previously reported host Sidecar path and container Sidecar path are the same file, identify the exact Docker mount pair and compare the host mount source's resolved path and device/inode with \`/opt/tloomberg/app/site_data.sqlite\` when that path exists. Do not conclude identity from matching filenames alone. Keep these operational checks local; do not commit private absolute paths, hostnames, usernames, or environment dumps into the public manifest.

Do not add \`--integrity-check\` on the production source as part of the initial run. The default audit records that the check was not run; first inspect database size and live host load. A scoped snapshot's integrity check is performed against the new snapshot file, not the source database.


## Expanded source-audit registers and Markdown summary (2026-12-09)

The read-only audit now returns full instrument-level price coverage and ID registers keyed by `ins_code`, including current group membership, excluded instruments, unresolved classification IDs, classification conflicts, price ranges and invalid close counts. Where the corresponding source tables and columns exist, it also reports current group counts, dated share-count evidence by basis/availability, price-date to point-in-time share joins, corporate-action counts by source and verification state, price-adjustment observation counts, and dividend notice Ex-date/DPS coverage. Dividend notices remain notices; `verified_cash_dividend_event_count` is explicitly zero because this audit does not transform notice data into verified events.

The audit accepts an optional Markdown output path. Both report paths must be new files; existing output is never overwritten:

```bash
python tools/sector_index_live_source_audit.py \
  --database "$VERIFIED_SOURCE_DB" \
  --reference base=/path/to/current/reference.json \
  --output /safe/audit/source-audit.json \
  --output-md /safe/audit/source-audit.md \
  --sample-limit 200
```

The full ID registers should be reviewed in the JSON report, not only the Markdown summary. This is a read-only diagnostic and does not infer holidays, no-trade sessions, suspensions, pre-listing/delisting, or ingestion failures from missing price rows. Historical classification is not inferred from the current `cSecVal/lSecVal` snapshot.

The expanded report code and tests are repository/fixture evidence only. The owner must run it on the actual verified production source DB before current universe counts or coverage are accepted.
