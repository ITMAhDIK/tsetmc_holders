# Sector Index Export Integration

## Scope and safety boundary

This branch adds a read-only export foundation over persisted TSETMC/CODAL records. It does not start collectors, issue network requests, run migrations, or write to the source database. It does not change shareholder history, ownership or portfolio behaviour.

The exporter requires an operator-prepared SQLite snapshot, but does **not** require a full copy of the 11 GB source database. The new `tools/create_sector_index_snapshot.py` utility creates a scoped snapshot containing the full small `equity_universe`, associated company/classification rows, and only eligible ordinary-equity prices, dated share counts, events, adjustments, notices, gaps and coverage. It copies table DDL and rows in bounded batches; it does not copy shareholder histories, HTTP cache or unrelated records.

The utility first requires existing, readable -wal and -shm sidecars. It refuses to open a source that could cause SQLite to create or repair those files. It then opens the operational DB through SQLite URI mode=ro, sets query_only, and pins one read transaction before reading source schema/version metadata and copying rows. It monitors maximum read time and source WAL growth and aborts without publishing a snapshot when either limit is exceeded. It checks destination free space, writes a temporary snapshot on the destination filesystem, persists original source lineage metadata inside the snapshot, runs PRAGMA integrity_check on that new snapshot, then publishes it with an atomic no-replace hard-link operation (the temporary name is removed afterwards). It refuses to overwrite existing files, including a target created during the final publish race. It does not run a production checkpoint or modify source settings.

A consistent scoped read still holds a reader snapshot while it runs. Before using it on Production, inspect host load, active writers, WAL size, destination disk capacity and checkpoint behaviour; run off-peak with conservative time/WAL limits and stop if growth or time exceeds the configured bound. A source transaction that aborts is closed, allowing normal checkpoint progress to resume. Do not copy only the main database file while WAL is active, and do not run the helper until runtime paths and free-space constraints are freshly verified.

The export command then opens the supplied **scoped snapshot** using SQLite URI `mode=ro` and `PRAGMA query_only=ON`. It starts a read transaction on that compact snapshot and writes only the bundle output directory.

## Contract v1.0

The bundle uses deterministic gzip-compressed UTF-8 CSV, plus JSON quality reports. It uses the Python standard library only; Parquet is not required. CSV numeric values are emitted as text without application rounding. NULL is an empty field. Dates are Gregorian ISO YYYY-MM-DD; source Jalali dates remain in separate fields.

Bundle layout:

- manifest.json
- checksums.sha256
- universe/universe.csv.gz (the complete stored universe: eligible, excluded and review)
- classifications/classifications.csv.gz (current classification snapshot only)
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

The complete stored equity_universe is exported to universe/universe.csv.gz, including eligible, excluded and review decisions. Price, shares and per-instrument evidence datasets are limited to the selected ordinary-equity IDs: decision=eligible, kind=ordinary_equity and market in TSE, IFB or IFB_BASE. Group filtering is an exact current classification lookup by ins_code. Ticker text is never used as an identity key.

The current industry/sub-industry classification comes from instrument_classifications. It is a current snapshot only. It is not converted into sector_index_constituents and does not create valid_from/valid_to membership intervals.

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

### Corporate actions and price adjustments

corporate_actions are exported as raw evidence with the source endpoint/category, raw action type, old/new shares, reported ratio, source URL and stored verification label. A generic capital increase is not rewritten as a bonus issue, rights issue or split. Dated-share-derived changes, share-change feed records and price-adjustment feed records remain separately identifiable.

price_adjustments is a separate raw evidence dataset. An adjusted/unadjusted close pair or corporate type code is not automatically a verified corporate action and is never treated as a cash dividend. This export does not populate the site's verified sector_index_events table.

### Dividends

dividend_notices exports CODAL notice discovery records only. A parsed DPS with missing Ex-date or verification_status=notice_discovered is not a verified cash dividend. The exporter never maps dividend_notices into dividends/cash_dividends and never infers Ex-date from assembly/payment dates or price-adjustment ratios. Total Return remains blocked until explicit Ex-date and event verification requirements are satisfied.

### Quality, coverage and reconciliation

quality/quality.csv.gz retains source data_gaps. quality/coverage.json retains per-instrument collection_coverage. quality/reconciliation.json reports the stored universe categories, total eligible ordinary-equity count, number of selected instruments, current group count, missing current classification count, issued-share basis counts, price dates with no observed shares as-of, action verification labels, dividend notice counts, and coverage status counts. These are snapshot-scoped reports, not historical membership coverage certification. The exact unresolved IDs and identifying fields are also exported to `unresolved_classification/unresolved_classification.csv.gz`.

## CLI

The command accepts only a caller-prepared snapshot. It never defaults to a live production path.

First create a **scoped** snapshot after an operator has checked production load, WAL growth and free disk space:

    python tools/create_sector_index_snapshot.py --source-db /srv/tloomberg/source/tsetmc_holdings.sqlite --destination-db /safe/snapshots/sector-index-source.sqlite --minimum-free-gib 1.0 --max-read-seconds 600 --max-wal-growth-mib 256

Then run the exporter against that scoped copy.

Dry-run:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/sector-index-source.sqlite --sector-index-output-dir output/sector_index_export/v1 --sector-index-dry-run

Full export:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/v1 --sector-index-from-date 2024-01-01 --sector-index-to-date 2026-12-31 --sector-index-full-refresh

Exact current group filter:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/group-10 --sector-index-group-code 10

Manifest verification:

    python main.py --verify-sector-index-export --sector-index-output-dir output/sector_index_export/v1

An incremental invocation creates an immutable date-scoped delta bundle in a new directory. It cannot be combined with group or instrument filters and is not merged into a prior bundle. A delta cannot be staged as a full source snapshot; it must first be reconciled against an explicitly selected base bundle by a separately reviewed process.

## Known limitations

- This implementation has not inspected the live production server or verified active source/Sidecar paths.
- The scoped snapshot utility is implemented and synthetically tested; it has not been run against Production.
- It has not run a full export against the production data.
- It does not acquire missing price, share, classification, corporate-action or dividend records.
- It does not create historical sector membership.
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
