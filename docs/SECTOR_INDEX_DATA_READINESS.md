# Sector Index Data Readiness — Implementation Status

**Branch:** `feature/sector-index-data-readiness`  
**Scope:** source acquisition, persistence, coverage and per-instrument Excel export only. No sector-index calculation, weighting, return methodology, API, or UI is implemented here.

## Implemented

### Phase 1 — daily prices and issued shares
The existing collectors remain the sole sources; no duplicate price collector was introduced.

- `trading_days` is exported to `prices`, preserving all rows returned by TSETMC, including no-trade reference-price rows. Source URL and retrieval timestamp are included.
- `company_share_counts` is exported to `issued_shares_history`. The sheet is built across the union of price-calendar dates and stored issued-share observation dates.
- Each date is explicitly classified as `observed`, `bracketed_equal_samples`, `unavailable`, or `missing_not_collected`. A row is `bracketed_equal_samples` only when the stored basis is `bracketed_equal_samples`.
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

These are separate from `cgrValCot` / `flowTitle`, which describe market/board classification. Raw identity JSON, source endpoint, URL, and retrieval time are retained. The classification is exported in `instrument_master`.

### Phase 3 — CODAL dividend notice discovery
A dedicated collector queries the CODAL website's first-party search endpoint:

`https://search.codal.ir/api/search/v2/q`

It stores dividend-related notice metadata (TracingNo, title, publication date, report URL, and raw search-result payload). The client accepts JSON and XML responses; CODAL Jalali publication dates are normalized to Gregorian ISO dates. Search is filtered by the subject term سود and uses the CODAL period-length sentinel `Length=-1`. The collector reads the reported `Page` count from page 1 and requests pages in order. It attempts no more than 50 pages per instrument per invocation. A missing, non-numeric, zero, or otherwise invalid page count is treated as unknown and the result is marked partial rather than assuming that page 1 is the complete result set.

**Cache and recovery behavior:** the existing `http_cache` remains the only HTTP cache and is keyed by the complete request URL, including `PageNumber`; page 1 and page 2 therefore have different cache identities. Page 1 is deliberately invalidated and fetched again on each collector invocation because its `Page` value determines how many pages must be scanned. Other pages use the configured HTTP TTL cache (12 hours by default). A retry after interruption refreshes page 1, reuses successful cached later pages, and requests pages whose earlier attempt failed. `force_refresh` bypasses the HTTP cache for every requested page and also bypasses the page-1 negative-coverage shortcut. HTTP request failures and 404 responses are not stored as successful HTTP cache entries. Because the generic client caches non-empty text before CODAL-specific parsing, an unparseable page is explicitly evicted from `http_cache` so the next run can retry it. A three-second delay is applied before each page request to reduce rate-limit pressure.

**Coverage behavior:** each page is recorded independently under `collection_coverage` request keys `page:N`; the aggregate is recorded separately under `summary`, so the overall outcome cannot overwrite page 1's own status. The summary is `ok` only when the reported page count is known, every reported page has been retrieved and parsed, and the 50-page cap has not truncated the result. A later-page request or parse failure, an unknown page count, or a cap hit produces `partial`; a page-1 request/parse failure is reported as `failed` / `not_found` / `unparseable` as appropriate. Successfully parsed notices are upserted even when a later page fails. No page-count decrease or partial response deletes older persisted notices. When CODAL reports more than 50 pages, exactly the first 50 are attempted and the result is explicitly `partial` with `truncated=true`.

When a notice advertises an Excel export, the collector fetches the first-party CODAL Excel URL and parses HTML table rows using explicit labels only. It can extract DPS from labels such as `سود نقدی هر سهم` / `سود تقسیمی هر سهم`, assembly date from explicit meeting-date labels, and payment date from explicit payment-date labels. The matched source rows and Excel URL are retained in the raw payload. EPS labels are not treated as DPS. A parsed DPS is marked `unverified` / `source_document_fields_extracted`, not as a fully verified total-return event. Upserts are keyed by (instrument, source notice ID); existing notices are not deleted.

**Important boundary:** CODAL's search endpoint is a first-party website API, but not a documented stable public API. A `complete=true` result means only that all pages reported by CODAL for this particular query were retrieved and parsed in that invocation. It does **not** mean complete historical dividend coverage: the query uses a limited subject filter, the service may change its result set or page metadata, and the 50-page cap can truncate large result sets. The parser supports modern HTML Excel exports only. Legacy binary OLE2 Excel files and PDF/attachment formats are not parsed. If an explicit DPS/date label is absent or unrecognized, the field remains NULL. Ex-date is never inferred and remains NULL unless an explicitly verified source supplies an explicit Ex-date field. `approval_status=unverified` and `verification_status=notice_discovered` remain the defaults; fields extracted from an official Excel report are marked `source_document_fields_extracted`, not fully verified. Corrected/revised notices with distinct TracingNo values are retained separately; the implementation does not infer a `revision_of` link when CODAL does not explicitly provide one.

The collector never derives Ex-date from assembly date and never infers DPS from price-adjustment ratios. A successful complete search with no matching notice means no matching notice was found in the pages returned for that query, not that no dividend occurred or that historical coverage is exhaustive.

### Phase 4 — price adjustments
The existing `GetPriceAdjustList` collector now additionally stores every parsed row in `price_adjustment_observations`, including original raw JSON, source URL, adjusted/unadjusted closing values, corporate type code, and retrieval timestamp.

The new `price_adjustments` worksheet is independent of `dividend_history` and the existing `corporate_actions` worksheet. Price-adjustment records are not treated as verified cash dividends. Existing corporate-action behavior and data are preserved; no capital-increase calculation methodology was added.

### Phase 5 — workbook and pipeline integration
The ordinary per-symbol collection pipeline now attempts existing price and issued-share collection, industry/sub-industry identity collection, paginated CODAL notice discovery (up to 50 pages per instrument), and the existing price-adjustment/corporate-action collection.

The workbook retains all existing worksheets and adds:
- `prices`
- `issued_shares_history`
- `dividend_history`
- `price_adjustments`
- `instrument_master`

All new sheets are produced from persisted records, including in offline `--export-only` mode. Existing v2 databases remain exportable through the read-only path: new optional-sheet repository reads return empty results when the v3 tables are absent. Normal writable startup performs the additive migration.

## Database migration
Schema version is now **3**. The migration adds three tables and does not drop, truncate, or rewrite existing tables:
- `instrument_classifications`
- `dividend_notices`
- `price_adjustment_observations`

The existing migration backup behavior remains in place. The new tables use instrument/source identifiers as keys and retain raw source payloads.

## Workbook columns

Column names and order follow the TSETMC index data contract exactly
(`ins_code` is the join key in every sheet). Audit extras are appended after
the contract columns. Fields the collectors do not yet extract stay NULL
(never fabricated); see Known limitations.

### `prices`
`ins_code, symbol, cisin, date_gregorian, date_jalali, p_closing, p_last, p_first, p_min, p_max, p_yesterday, trades_count, volume, value, is_trading_day, price_basis, source_endpoint, source_url, retrieved_at, data_status`

`price_basis` is the fixed value `raw_unadjusted_official_close`; `data_status` is `observed` or `no_trade_reference` (a date with no price record has no row; its gap is recorded in `data_gaps`).

### `issued_shares_history`
`ins_code, symbol, cisin, date_gregorian, date_jalali, total_shares, previous_total_shares, total_shares_change, effective_date, availability_status, basis, source_endpoint, source_url, retrieved_at, note`

`availability_status` is `observed`, `bracketed_equal_samples`, `unavailable`, or `missing_not_collected`. A missing date has NULL `total_shares`; no value is carried forward.

### `dividend_history`
Contract columns: `ins_code, symbol, cisin, fiscal_year, assembly_date, ex_date, dividend_per_share, currency, payment_date, announcement_date, approval_status, source, source_url, source_notice_id, retrieved_at, record_version, notes`

Audit extras appended: `title, verification_status, revision_of, raw_json`

`fiscal_year`, `currency`, `record_version` and `notes` are not extracted by the CODAL collector and stay NULL. `source` is the constant `CODAL`. `ex_date` stays NULL unless an explicitly verified source supplies it.

### `price_adjustments`
Contract columns: `ins_code, symbol, date_gregorian, date_jalali, p_closing_adjusted, p_closing_not_adjusted, corporate_type_code, adjustment_ratio, source_endpoint, source_url, verification_status, retrieved_at, notes`

Audit extra appended: `raw_json`

`adjustment_ratio` is the stored legacy ratio for pre-v3 rows, otherwise computed as `p_closing_adjusted / p_closing_not_adjusted` from the two preserved raw values. `verification_status` is populated only for legacy rows that stored one; new raw observations have NULL (the adjustment feed carries no verification flag). `notes` carries the legacy detail for pre-v3 rows, else NULL.

### `instrument_master`
Contract columns: `ins_code, symbol, instrument_name, cisin, market, instrument_kind, sector_code, sector_name, subsector_code, subsector_name, flow_title, listing_date, delisting_date, instrument_status, classification_source, classification_retrieved_at`

Audit extras appended: `source_url, raw_json`

`market` and `flow_title` come from the stored `equity_universe` row when one exists. `sector_code`/`sector_name` are `cSecVal`/`lSecVal` and `subsector_code`/`subsector_name` are `cSoSecVal`/`lSoSecVal`. `listing_date`, `delisting_date` and `instrument_status` are not collected by any source and stay NULL. (The companies table's `initiation_date` is a fund field, not a listing date, and is deliberately not used here.)

The existing `company_history`, `shareholders`, `holdings_history`, `corporate_actions`, `reconciliation`, `data_gaps`, `errors`, and `metadata` sheets remain.

## Data-quality reporting
The existing `metadata` sheet now reports price row count and date coverage, issued-share observed/sampled/unavailable/missing counts, dividend notice candidates, extracted DPS/assembly/payment-date counts, Ex-date count, source-document parsing count, price-adjustment count, and industry-classification availability. Counts are computed from the instrument's local database at export time; they are not hard-coded.

## Phase 6 — tests and CI
Focused tests are added in `tests/test_sector_index_data_readiness.py` for industry/sub-industry mapping, CODAL notice parsing and no fabricated event economics, additive v2-to-v3 migration, idempotent upserts/raw payload retention, and workbook sheets/statuses.

A branch-specific GitHub Actions workflow runs the complete existing pytest suite plus the new tests on pushes and pull requests to this branch. CI results must be read from the workflow run; source commits alone do not constitute a passing test result.

## Known limitations / remaining work
1. **Ex-date remains unavailable.** The collector deliberately does not infer it from assembly date or price-adjustment records. A future official source with an explicit Ex-date is required.
2. **Dividend coverage is incomplete.** CODAL search retrieves the reported result pages, up to 50 pages per instrument per invocation. This pagination improves notice discovery but does not establish complete historical coverage or guarantee complete dividend information for every issuer; the subject filter, CODAL result metadata, and 50-page cap can all limit the available result set.
3. **Report-format coverage is partial.** Modern HTML Excel tables with recognized explicit labels can yield DPS, assembly date, and payment date. Legacy binary Excel, PDF, and other attachment formats are not parsed; unsupported or unrecognized layouts remain NULL.
4. **CODAL search is not a documented stable API.** Its schema and availability can change; failures are recorded in collection coverage and issues. CODAL is geo-restricted and rate-limited; use an Iran-based egress route for production collection.
5. **TSETMC live response validation has not been run from this environment.** Local test fixtures validate logic, not live service availability.
6. **No production SQLite database was inspected or queried in this implementation session.** Therefore no real instrument count, date range, row count, or historical coverage statistic is claimed.
7. **Issued-share history inherits the existing collector's sampling mode and endpoint limitations.** A row marked `bracketed_equal_samples` is not a daily observation.
8. **No sector index calculation or corporate-action adjustment methodology is included.**
9. **Dividend fiscal year, currency, record version, and notes are not extracted.** The CODAL collector parses DPS, assembly date, and payment date from explicit report labels only; `fiscal_year`, `currency`, `record_version`, and `notes` stay NULL in `dividend_history` until a source that supplies them is verified.
10. **Listing date, delisting date, and instrument status are not collected.** They stay NULL in `instrument_master`. The companies table's `initiation_date` is a fund field, not a listing date, and is deliberately not used.
11. **Price-adjustment verification status is partial.** `verification_status` is populated only for pre-v3 legacy rows that stored one; new raw adjustment observations have NULL because the adjustment feed carries no verification flag.
12. **Market and board label in `instrument_master` depend on the stored universe.** `market` and `flow_title` come from the `equity_universe` row for the instrument and are NULL when no universe row exists (for example, an instrument collected before any discovery run).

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

For more complete dated issued-share coverage, use the existing `--total-shares-mode full` option where supported by the instrument/calendar and endpoint. Adaptive/bracketed observations remain labelled `bracketed_equal_samples`.
