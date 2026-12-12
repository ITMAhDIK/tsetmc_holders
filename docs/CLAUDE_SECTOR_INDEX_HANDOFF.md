# Claude handoff — sector-index data readiness

**Repository branch:** `feature/sector-index-data-provisioning`  
**Inspected HEAD:** `1feb7437b6957f09acf9bf629f753f4d75876cbb`  
**Report status:** source-code findings completed; production snapshot evidence still required.  
**Important:** the requested `MASTER_PLAN.md` was not present at the repository root or in the inspected branch tree. No section 11 text was available in this repository revision, so this report responds to the five enumerated requirements in the handoff request rather than inventing the referenced plan contents.

## Executive status

| Requested item | Result | Confidence / blocker |
|---|---|---|
| Real sample SQLite from 2–3 sectors incl. TSE + IFB | Not generated in this session | No operational DB or prepared snapshot accessible; only code and SQLite sidecar artifacts were present in the Git tree. |
| Two benchmark catalogue rows | Code-level seed mapping verified; live rows not queried | Names/types seeded by collector; market-index classification is `broad_market`. Price-vs-TR basis not established by code. |
| Eight `group_rotation_daily` fields | Exact mapping documented below | Directly read from `services/instrument_analytics.py`; source cap construction needs live audit. |
| BRSAPI Type 3 / history refresh | Client request and local replacement semantics verified | Upstream adjustment components and whether upstream re-adjusts all historical dates remain unverified. |
| `max_gap_sessions`, `min_coverage`, rebalance, RS params | Existing RS defaults verified; index thresholds are not implemented | Recommendations below are temporary proposed defaults and must be versioned/validated. |

## 1. Actual sample extraction — blocked by missing source snapshot

The repository contains the read-only tooling:
- `tools/create_sector_index_snapshot.py`
- `tools/extract_sector_sample_v5.py`

The extraction tool requires an operator-prepared SQLite file. It does not connect to a live source. It:
- opens source via SQLite URI `mode=ro` and enables `query_only`;
- selects eligible ordinary equities only (`decision='eligible'`, `kind='ordinary_equity'`, market in `TSE`, `IFB`, `IFB_BASE`);
- when classification history is available, selects the union of instruments ever observed in each requested sector;
- copies the schema and selected source rows, retains the two configured benchmark codes, writes `extract_info` with selected IDs/market counts/group register/row counts and runs `integrity_check`;
- blanks `raw_json` by default and refuses to overwrite an existing output.

**Why there is no real output attached:** the inspected Git tree did not contain a SQLite main database or a prepared snapshot. Under `data/`, only `tsetmc_holdings.sqlite-shm` and an empty `tsetmc_holdings.sqlite-wal` were present; a `-shm`/ `-wal` pair is not a usable database snapshot. The repository's `AGENTS.md` also documents that this coding environment has no live TSETMC access. The data-readiness documentation explicitly says no production SQLite DB was inspected in the implementation session. It would be misleading to create a fixture and call it a real sample.

Run this on the application host after preparing a scoped consistent snapshot (see `docs/SECTOR_INDEX_EXPORT_INTEGRATION.md`):
```bash
python tools/create_sector_index_snapshot.py \
  --source-db /absolute/path/to/operational.sqlite \
  --destination-db /safe/snapshots/sector-index-source.sqlite \
  --minimum-free-gib 1.0 --max-read-seconds 600 --max-wal-growth-mib 256

python tools/extract_sector_sample_v5.py \
  --db /safe/snapshots/sector-index-source.sqlite \
  --sector-code 27 \
  --sector-code 28 \
  --sector-code 29 \
  --out /safe/snapshots/sector-index-groups-27-28-29.sqlite
```

The three codes above are **illustrative CLI syntax only**, not verified as the best groups or guaranteed TSE/IFB mix. Before choosing codes, inspect the snapshot's group register and select 2–3 actual groups such that at least one contains both TSE and IFB members. The extractor's `extract_info.selected_market_counts` and `selected_group_register` provide the proof. Check the resulting `integrity_check` is `ok`, retain `extract_info`, and share the sample with Claude. Do not claim the sample criterion passed until these fields show both markets.

Suggested read-only inspection SQL after extraction:
```sql
SELECT key, value FROM extract_info
WHERE key IN ('sector_codes_requested','selected_instrument_count',
              'selected_market_counts','selected_group_register',
              'copied_rows_by_table','official_benchmark_codes','source_user_version')
ORDER BY key;

SELECT market, COUNT(*) AS n
FROM equity_universe
GROUP BY market
ORDER BY market;

SELECT index_code, market, index_name, index_kind, provider, active,
       source_url, retrieved_at
FROM market_indices
ORDER BY index_code;
```

## 2. Benchmark catalogue — seeded mapping vs live verified catalogue

The current collector definition in `collectors/market_indices.py` seeds these rows via `Repository.upsert_market_index`:

| index_code | market | index_name seeded by code | index_kind seeded by code | provider |
|---|---|---|---|---|
| `32097828799138957` | `TSE` | `شاخص کل بورس` | `broad_market` | `tsetmc` |
| `43685683301327984` | `IFB` | `شاخص کل فرابورس` | `broad_market` | `tsetmc` |

These names/kinds are the collector's configured metadata, **not rows read from a production snapshot in this session**. The daily series comes from TSETMC `Index/GetIndexB2History`, stored as `market_index_daily.index_close`.

**Price index vs Total Return:** NOT VERIFIED. Neither the local `broad_market` label nor the daily index-level endpoint proves whether the official series includes dividends or is price-only. For now:
- identify them as official TSE/IFB market-level benchmark series, return treatment unverified;
- do not call them a price-only index or a total-return index;
- do not combine TSE and IFB into a synthetic cross-market benchmark without an explicit, approved methodology;
- keep the RS comparability gate open until official index methodology is confirmed.

A production snapshot query is required to provide the two actual `market_indices` rows and date/coverage facts. Once produced, preserve the raw row fields and attach the official methodology reference used to determine index treatment.

## 3. Exact `group_rotation_daily` mapping (all eight added fields)

Source: `services/instrument_analytics.py::build_group_rotation`. This maps the eight v5-added analytics columns; the six identity/performance columns already in the base schema are separate.

| Field | Exact current implementation | Important caveat |
|---|---|---|
| `group_total_return` | Arithmetic mean of each group's eligible, point-in-time members' available `instrument_return_daily.total_return` for the same date: `sum(ret_i) / count(ret_i)`. This is the equal-weight daily group return. | Only members with non-NULL return enter the numerator/denominator; missing return members are excluded, with `adjusted_return_coverage_partial` note if count is below the observed member count. It is not a total-return index level. |
| `cap_weighted_return` | `sum(ret_i * cap_i) / sum(cap_i)`; only calculated if every member with a valid return also has a positive supplied cap. | If any return-bearing member lacks a positive cap, result remains NULL. Cap's upstream construction is not established in this function; see below. |
| `net_individual_flow_value` | Sum of non-NULL member `net_individual_flow_value` entries present for this group/date. | Missing flow values are skipped; coverage is separately exposed. This is reported flow evidence, not the group return. |
| `net_legal_flow_value` | Sum of non-NULL member `net_legal_flow_value` entries present for this group/date. | Same missing-data caveat. |
| `flow_coverage_ratio` | Number of members with a flow row / number of distinct point-in-time members admitted to this group. | Presence of a flow row does not certify every individual flow subfield is complete. |
| `advance_count` | Count of members whose available Type-3-derived `total_return` is > 0 for the date. | This is an adjusted-return breadth count, not the raw price-only advance/decline count. Members without return are excluded. |
| `decline_count` | Count of members whose available Type-3-derived `total_return` is < 0 for the date. | Same caveat. |
| `flat_count` | Count of members whose available Type-3-derived `total_return` equals 0 for the date. | Same caveat. |

Additional base fields:
- `relative_strength` is the simple arithmetic mean of non-NULL member RS values in the group; it is not market-cap weighted.
- `constituents_with_data` is the number of distinct point-in-time members that supplied valid RS and were admitted to the group.
- `constituents_expected` and `coverage_ratio` are deliberately NULL in this implementation; no complete expected historical universe is certified.
- output is `quality_status='partial'` and carries notes including `expected_constituent_universe_not_verified`.

### Cap input unresolved

`build_group_rotation` receives `cap_by_instrument_date[(ins_code,date)]` as an input dictionary. This function does not derive market cap itself. A consumer must trace the producer that fills this map before claiming that cap means price × dated shares, free-float cap, or another basis. The source exporter separately carries dated issued-share observations and shares-as-of rows, but that alone does not prove the exact provenance passed into this function.

For the independent index builder, do not silently equate this diagnostic with a production-grade cap-weighted sector index. Use a point-in-time market cap based on verified price × observed issued shares (and an approved float policy if float-adjusted), explicitly timestamped and quality-gated. If cap is missing/stale, fail the cap-weighted series quality gate rather than silently renormalising without disclosure.

### Interpretation for Claude

These columns are **diagnostic outputs** of the existing analytics pipeline. They are not persisted sector index series at base 1000, and they do not define an official-like index methodology. Recalculate independent index series for the new index service using its signed-off methodology.

## 4. BRSAPI Type 3 — verified local behaviour vs unverified upstream semantics

The collector calls the BRSAPI candlestick endpoint through `ep.candlestick(symbol, 3)`; the third argument is the requested Type 3 series. Parser output is stored as provider-adjusted OHLCV rows (`instrument_adjusted_prices.close` is used in the analytics path).

Current local behaviour with schema v6:
1. Each successful response is captured as a new batch with provider, endpoint, source URL, retrieval time, first/last dates, row count and content SHA-256.
2. It compares dates overlapping the previous active batch and records `overlap_compared_rows`, `overlap_changed_rows` and `history_revision_detected`.
3. The current `instrument_adjusted_prices` read model is atomically replaced from the new response, per instrument/provider. Old response rows are not row-wise merged into the new active series.
4. An empty response does not replace the current data.
5. If an old schema-v5 series has no active batch lineage, the collector forces a fresh Type-3 request rather than trusting the legacy mixed row-wise history.
6. The configured refresh interval is `BRSAPI_SERIES_REFRESH_DAYS` (default `brsapi_series_refresh_days=10`), but a successful fresh response can still represent only the time span actually returned by upstream.

What the code does **not** prove:
- what exact corporate-action components Type 3 adjusts for (cash dividends, rights, capital increases, bonus shares, splits, all event categories);
- whether BRSAPI recalculates/back-adjusts the entire historical time series on each request;
- that the response contains the complete all-time history;
- why any overlapping values changed.

The repository itself marks `semantics_status=vendor_type3_components_unverified` and `snapshot_status=single_response_snapshot_history_completeness_unverified`. A vendor description of Type 3 as adjusted-close / total-return proxy is not an independent verification. CODAL DPS is not added on top of Type-3 return in the current analytics function (avoids obvious double count if vendor adjustment already includes it, but component semantics remain unknown).

### Evidence needed to resolve

Capture two successful, dated Type-3 batches for the same liquid instruments after a known elapsed refresh interval and compare:
- returned first/last date and row count;
- date-set equality/coverage;
- overlap rows and relative/absolute value changes;
- provider/endpoint/source response metadata;
- changes around independently verified ex-dates and capital-action dates.

If the response's returned history starts at the earliest available date and overlap values are revised after later events, that is evidence consistent with full-history re-adjustment; it is not proof of the vendor's exact adjustment recipe. Obtain vendor methodology for that. Do not call Type 3 a confirmed total-return index until this is independently established.

## 5. Thresholds and temporary RS/rebalance proposal

### Existing code facts

- Existing RS default horizons are `(21, 63, 126, 252)` actual observed price-return rows / sessions.
- Formula: `RS_N = (Π(1+r_stock,t) / Π(1+r_benchmark,t)) - 1`.
- Existing default basis: `raw_price_vs_official_index` (`return_field='price_return'`), i.e. raw TSETMC stock price return against aligned official index-level daily return.
- There is no forward-fill, no gap-bridging, and no partial-window calculation: all N stock returns and aligned benchmark returns must be present and mathematically valid. Otherwise RS is NULL with a quality reason.
- No existing `max_gap_sessions`, `min_coverage`, or group-index rebalance schedule is defined in the inspected analytics code.
- These thresholds must not be represented as already configured in the current project.

### Temporary starting proposal for the new sector-index engine

The following are recommended **engineering defaults for an initial controlled backtest**, not official exchange rules or facts learned from the DB. Put them in a named/versioned `methodology_config` (for example `sector-index-methodology-draft-v0.1`) so they can be changed without mutating historical outputs.

| Parameter | Temporary proposal | Intended semantics |
|---|---:|---|
| `max_gap_sessions` | 1 | A single missing expected trading-session observation makes that instrument unavailable for that date/window; do not bridge returns across it. Keep a gap diagnostic. |
| `min_coverage` | 0.90 | At least 90% of expected eligible constituents by count must have valid daily return/share/cap inputs before publishing the group daily value. Also report coverage by cap weight; count-only can conceal missing large names. |
| `min_cap_coverage` | 0.95 | At least 95% of the point-in-time group's total known market cap represented by valid members; fail closed when cap universe itself is not reliable. |
| Rebalance calendar | Quarterly, first exchange session of Farvardin, Tir, Mehr and Dey (Jalali quarters) | Refresh cap weights on this calendar, using only information available at the prior session close; hold weights between rebalances. Adjust membership/corporate actions daily according to approved effective-date policy. |
| RS horizons | 21 / 63 / 126 / 252 actual sessions | Preserve current project defaults for comparability. |
| RS missing-data rule | 100% aligned observations for each horizon | Preserve current no-forward-fill/no-gap-bridging behaviour. Do not weaken to 90% coverage for RS without a separate methodology approval. |
| Benchmark | Market-specific official series only | TSE members vs TSE benchmark; IFB/IFB Base members vs IFB benchmark. Mixed-market groups must either be split by market or use a separately approved composite with documented weights/base date. |

### Weighting notes

- Market-cap weights should be based on `price × dated shares outstanding` (not current share count), known as-of the weight formation time. Decide separately whether to apply free-float factor. If no audited float series is available, use full market cap and label it accordingly; do not invent float.
- Between quarterly rebalances, decide and implement whether weights drift with relative price performance or remain fixed. Conventional market-cap indices generally use shares/float-adjusted shares fixed between rebalances with price-driven market-cap drift; do not recompute all constituent market values daily as if this were a daily reconstitution.
- Equal-weight series: equal weights at rebalance; specify handling of additions, removals, suspensions and delistings to avoid survivorship bias.
- A group's constituents should be selected from verified point-in-time membership. `first_observed` and `brsapi_observed_snapshot` are observations only, not legal effective membership dates. Do not backfill them before first observation.
- For daily publication, require both count and cap coverage. Missing large constituents should block a cap-weighted publish even if member-count coverage looks acceptable.

## 6. Suggested evidence bundle checklist for Claude

When the application-host operator supplies the real snapshot:
1. Run the scoped snapshot utility only after checking active writers, WAL growth, free disk and off-peak window.
2. Inspect actual `market_indices` catalogue records and market mix for candidate groups.
3. Select 2–3 actual group codes including one mixed TSE + IFB group.
4. Run the extractor and verify `PRAGMA integrity_check='ok'`.
5. Include `extract_info`, the two benchmark catalogue rows, group register, per-table row counts, earliest/latest dates, Type-3 batch summary, membership basis distribution and return/RS quality distribution.
6. Give Claude the real SQLite sample plus this handoff document. Keep provider raw JSON blanked unless there is a concrete need and safe sharing approval.

## 7. Repository safety / validation

The current branch head inspected was `1feb7437b6957f09acf9bf629f753f4d75876cbb`. The focused snapshot/extraction/export workflow and full CI had a successful run:
- Workflow: `Sector index export integration`
- Run: `48886226222`
- Conclusion: success
- Steps: focused snapshot/extraction/export tests, schema/BRSAPI lineage tests, full project suite all passed.

CI uses synthetic fixtures. Passing it verifies the mechanics, not production rows, real TSE/IFB composition, upstream Type-3 semantics or benchmark return basis.

No operational database was modified; no sample DB was fabricated; no production snapshot was run; and `main` was not changed or merged.
