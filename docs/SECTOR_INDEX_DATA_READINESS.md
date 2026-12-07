# Sector Index Data Readiness — Implementation Status

**Branch:** `feature/sector-index-data-readiness`  
**Scope:** source acquisition, persistence, coverage and per-instrument Excel export only. No sector-index calculation, weighting, return methodology, API, or UI is implemented here.

## Implemented

### Phase 1 — daily prices and issued shares
The existing collectors remain the sole sources; no duplicate price collector was introduced.

- `trading_days` is exported to `prices`, preserving all rows returned by TSETMC, including no-trade reference-price rows. Source URL and retrieval timestamp are included.
- `company_share_counts` is exported to `issued_shares_history`. The sheet is built across the union of price-calendar dates and stored issued-share observation dates.
- Each date is explicitly classified as `observed`, `sampled`, `unavailable`, or `missing_not_collected`. Sampled rows are identified only when the stored basis is `bracketed_equal_samples`.
- No missing issued-share count is filled with a previous/current value.

### Phase 2 — industry classification
A dedicated collector calls the existing TSETMC identity endpoint:

`https://cdn.tsetmc.com/api/Instrument/GetInstrumentIdentity/{insCode}`

| Source field | Stored field | Meaning |
|---|---|---|
| `sector.cSecVal` | `c_sec_val` | Industry code |
| `sector.lSecVal` | `l_sec_val` | Industry name |
| `subSector.cSoSecVal` | `c_so_sec_val` | Sub-industry code |
| `subSector.lSoSecVal` | `l_so_sec_val` | Sub-industry name |

These are separate from `cgrValCot` / `flowTitle`, which describe market/board classification. Raw identity JSON, source endpoint, URL, and retrieval time are retained. The classification is exported in `instrument_metadata`.

### Phase 3 — CODAL dividend notice discovery
A dedicated collector queries the CODAL website's first-party search endpoint:

`https://search.codal.ir/api/search/v2/q`

It stores dividend-related notice metadata (TracingNo, title, publication date, report URL, and raw search-result payload). The client requests JSON explicitly and accepts XML fallback; CODAL Jalali publication dates are normalized to Gregorian ISO dates. Search is filtered by the subject term سود and uses the correct CODAL period-length sentinel (Length=-1), not a page-size value. The collector reads CODAL's reported `Page` count and walks each reported page, with a hard safety cap of 50 pages per instrument. Each page has its own HTTP cache entry and coverage key (`page:N`), so a run interrupted after page 1 can resume without repeating successful network requests. A three-second delay is applied before each page request to reduce rate-limit pressure. If CODAL reports more than 50 pages, the collector marks the result as truncated and partial in its return metadata and coverage detail. If a later page fails or is unparseable, already retrieved notices are retained, the result is marked `partial`, and the page-specific failure is recorded; it does not claim complete coverage.

When a notice advertises an Excel export, the collector fetches the first-party CODAL Excel URL and parses HTML table rows using explicit labels only. It can extract DPS from labels such as `سود نقدی هر سهم` / `سود تقسیمی هر سهم`, assembly date from explicit meeting-date labels, and payment date from explicit payment-date labels. The matched source rows and Excel URL are retained in the raw payload. EPS labels are not treated as DPS. A parsed DPS is marked `assembly_decision_disclosed` / `source_document_fields_extracted`, not as a fully verified total-return event. Upserts are keyed by (instrument, source notice ID); existing notices are not deleted.

**Important boundary:** CODAL's search endpoint is a first-party website API, but not a documented stable public API. Search is bounded to page 1; therefore the resulting notice list is not a complete historical dividend universe. The parser supports modern HTML Excel exports only. Legacy binary OLE2 Excel files and PDF/attachment formats are not parsed. If an explicit DPS/date label is absent or unrecognized, the field remains NULL. Ex-date is never inferred and remains NULL unless a future official source supplies an explicit Ex-date field. `approval_status=not_verified` and `verification_status=notice_discovered` remain the defaults; fields extracted from an official Excel report are marked `source_document_fields_extracted`, not fully verified. Corrected/revised notices with distinct TracingNo values are retained separately; the implementation does not infer a `revision_of` link when CODAL does not explicitly provide one.

The collector never derives Ex-date from assembly date and never infers DPS from price-adjustment ratios. A successful search with no matching notice means no matching notice was found on the requested page, not that no dividend occurred.

### Phase 4 — price adjustments
The existing `GetPriceAdjustList` collector now additionally stores every parsed row in `price_adjustment_observations`, including original raw JSON, source URL, adjusted/unadjusted closing values, corporate type code, and retrieval timestamp.

The new `price_adjustments` worksheet is independent of `dividend_history` and the existing `corporate_actions` worksheet. Price-adjustment records are not treated as verified cash dividends. Existing corporate-action behavior and data are preserved; no capital-increase calculation methodology was added.

### Phase 5 — workbook and pipeline integration
The ordinary per-symbol collection pipeline now attempts existing price and issued-share collection, industry/sub-industry identity collection, bounded CODAL notice discovery, and the existing price-adjustment/corporate-action collection.

The workbook retains all existing worksheets and adds:
- `prices`
- `issued_shares_history`
- `dividend_history`
- `price_adjustments`
- `instrument_metadata`

All new sheets are produced from persisted records, including in offline `--export-only` mode. Existing v2 databases remain exportable through the read-only path: new optional-sheet repository reads return empty results when the v3 tables are absent. Normal writable startup performs the additive migration.

## Database migration
Schema version is now **3**. The migration adds three tables and does not drop, truncate, or rewrite existing tables:
- `instrument_classifications`
- `dividend_notices`
- `price_adjustment_observations`

The existing migration backup behavior remains in place. The new tables use instrument/source identifiers as keys and retain raw source payloads.

## Workbook columns

### `prices`
`symbol, date, date_gregorian, is_trading_day, p_closing, p_last, p_first, p_min, p_max, p_yesterday, trades_count, volume, value, price_basis, observation_status, source_url, retrieved_at`

### `issued_shares_history`
`symbol, date, date_gregorian, total_issued_shares, previous_total_issued_shares, change, basis, observation_status, data_available, effective_date, source, source_url, retrieved_at, note`

### `dividend_history`
`symbol, source_notice_id, title, announcement_date, assembly_date, ex_date, payment_date, dps, approval_status, verification_status, revision_of, source_url, raw_json, retrieved_at`

### `price_adjustments`
`symbol, date, date_gregorian, p_closing_adjusted, p_closing_not_adjusted, corporate_type_code, source_url, raw_json, retrieved_at`

### `instrument_metadata`
`symbol, ins_code, industry_code_cSecVal, industry_name_lSecVal, subindustry_code_cSoSecVal, subindustry_name_lSoSecVal, source_endpoint, source_url, raw_json, retrieved_at`

The existing `company_history`, `shareholders`, `holdings_history`, `corporate_actions`, `reconciliation`, `data_gaps`, `errors`, and `metadata` sheets remain.

## Data-quality reporting
The existing `metadata` sheet now reports price row count and date coverage, issued-share observed/sampled/unavailable/missing counts, dividend notice candidates, extracted DPS/assembly/payment-date counts, Ex-date count, source-document parsing count, price-adjustment count, and industry-classification availability. Counts are computed from the instrument's local database at export time; they are not hard-coded.

## Phase 6 — tests and CI
Focused tests are added in `tests/test_sector_index_data_readiness.py` for industry/sub-industry mapping, CODAL notice parsing and no fabricated event economics, additive v2-to-v3 migration, idempotent upserts/raw payload retention, and workbook sheets/statuses.

A branch-specific GitHub Actions workflow runs the complete existing pytest suite plus the new tests on pushes and pull requests to this branch. CI results must be read from the workflow run; source commits alone do not constitute a passing test result.

## Known limitations / remaining work
1. **Ex-date remains unavailable.** The collector deliberately does not infer it from assembly date or price-adjustment records. A future official source with an explicit Ex-date is required.
2. **Dividend coverage is incomplete.** CODAL search is limited to the first result page per instrument; pagination and historical completeness are not claimed.
3. **Report-format coverage is partial.** Modern HTML Excel tables with recognized explicit labels can yield DPS, assembly date, and payment date. Legacy binary Excel, PDF, and other attachment formats are not parsed; unsupported or unrecognized layouts remain NULL.
4. **CODAL search is not a documented stable API.** Its schema and availability can change; failures are recorded in collection coverage and issues. CODAL is geo-restricted and rate-limited; use an Iran-based egress route for production collection.
5. **TSETMC live response validation has not been run from this environment.** Local test fixtures validate logic, not live service availability.
6. **No production SQLite database was inspected or queried in this implementation session.** Therefore no real instrument count, date range, row count, or historical coverage statistic is claimed.
7. **Issued-share history inherits the existing collector's sampling mode and endpoint limitations.** A row marked sampled is not a daily observation.
8. **No sector index calculation or corporate-action adjustment methodology is included.**

## Commands
From the repository root:

```bash
python -m pip install -r requirements.txt

# Normal collection (also runs classification + bounded CODAL notice discovery)
python main.py --symbol فملی --update

# Existing universe workflow
python main.py --discover-equities
python main.py --download-equities --update

# Rebuild a workbook from the local database without network access
python main.py --symbol فملی --export-only

# Focused and complete tests
python -m pytest tests/test_sector_index_data_readiness.py -q
python -m pytest tests -q
```

For more complete dated issued-share coverage, use the existing `--total-shares-mode full` option where supported by the instrument/calendar and endpoint. Adaptive/bracketed observations remain labelled sampled.
