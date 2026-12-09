# Sector Index Export Integration

## Scope and safety boundary

This branch adds a read-only export foundation over persisted TSETMC/CODAL records. It does not start collectors, issue network requests, run migrations, or write to the source database. It does not change shareholder history, ownership or portfolio behaviour.

The exporter deliberately requires an operator-prepared SQLite snapshot file. It does not infer or open the operational database path, create a full backup automatically, or hold a long read transaction on the live WAL database. Before a production snapshot is made, the operator must freshly inspect disk capacity, active writers, current WAL size, backup destination capacity and checkpoint behaviour. Use SQLite's supported online backup API against a read-only source connection and write the destination to a separately approved location. Do not copy only the main database file while WAL is active. Do not run a full 11 GB backup on the production filesystem merely because the exporter accepts a snapshot path.

The export command opens the supplied snapshot using SQLite URI mode=ro and PRAGMA query_only=ON. It starts a read transaction on that snapshot and writes only the bundle output directory.

## Contract v1.0

The bundle uses deterministic gzip-compressed UTF-8 CSV, plus JSON quality reports. It uses the Python standard library only; Parquet is not required. CSV numeric values are emitted as text without application rounding. NULL is an empty field. Dates are Gregorian ISO YYYY-MM-DD; source Jalali dates remain in separate fields.

Bundle layout:

- manifest.json
- checksums.sha256
- universe/universe.csv.gz
- prices/prices_YYYYMM.csv.gz
- shares/shares_YYYYMM.csv.gz
- shares_asof/shares_asof_YYYYMM.csv.gz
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

quality/quality.csv.gz retains source data_gaps. quality/coverage.json retains per-instrument collection_coverage. quality/reconciliation.json reports the stored universe categories, ordinary-equity count and missing current sector classification count. These are snapshot-scoped reports, not historical membership coverage certification.

## CLI

The command accepts only a caller-prepared snapshot. It never defaults to a live production path.

Dry-run:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/v1 --sector-index-dry-run

Full export:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/v1 --sector-index-from-date 2024-01-01 --sector-index-to-date 2026-12-31 --sector-index-full-refresh

Exact current group filter:

    python main.py --export-sector-index-data --sector-index-snapshot-db /safe/snapshots/market.sqlite --sector-index-output-dir output/sector_index_export/group-10 --sector-index-group-code 10

Manifest verification:

    python main.py --verify-sector-index-export --sector-index-output-dir output/sector_index_export/v1

An incremental invocation creates an immutable date-scoped delta bundle in a new directory. It cannot be combined with group or instrument filters and is not merged into a prior bundle. A delta cannot be staged as a full source snapshot; it must first be reconciled against an explicitly selected base bundle by a separately reviewed process.

## Known limitations

- This implementation has not inspected the live production server or its active database paths.
- It has not created a production backup or snapshot.
- It has not run a full export against the production data.
- It does not acquire missing price, share, classification, corporate-action or dividend records.
- It does not create historical sector membership.
- It does not certify corporate action economics or cash dividends.
- It does not publish or calculate sector indices.
