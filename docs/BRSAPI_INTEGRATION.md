# BRSAPI and Market Analytics Integration

## Provider endpoints

| Purpose | Endpoint | Stored dataset |
|---|---|---|
| Symbol master and current sector snapshot | `/Tsetmc/Symbol.php?l18={symbol}` | `instrument_classification_history` |
| Adjusted daily candles | `/Tsetmc/Candlestick.php?type=3&l18={symbol}` | `instrument_adjusted_prices` |
| Individual/legal investor history | `/Tsetmc/History.php?type=1&l18={symbol}` | `instrument_investor_flow_daily` |
| Latest TSE/IFB/selected index snapshots | `/Tsetmc/Index.php?type=1|2|3` | `brsapi_index_snapshots` |
| Historical official market benchmark | TSETMC `Index/GetIndexB2History/{indexCode}` | `market_indices`, `market_index_daily` |

BRSAPI credentials are read from `BRSAPI_API_KEY`. The provider uses a SHA-256 cache identity containing only a fingerprint of the secret. The request URL recorded in `fetch_log` redacts the key. A daily quota reservation is made transactionally before each network call; cached reads do not consume quota.

## Refresh and backfill

- `BRSAPI_DAILY_REQUEST_LIMIT`: default 950 requests per UTC day.
- `BRSAPI_SERIES_REFRESH_DAYS`: default 10 days for adjusted candles and investor flows.
- `BRSAPI_SYMBOL_REFRESH_DAYS`: default 90 days for symbol metadata.
- Each endpoint has independent collection coverage. Failed or partial sources are retried on a later run.
- Fresh successful coverage is skipped even when the quota is exhausted. This lets the initial universe backfill continue across successive days without redownloading symbols already completed.

## Return methodology

### Price return

Raw TSETMC close:

`price_return[t] = close[t] / close[t-1] - 1`

Only executed trading sessions participate. Missing closes break the chain.

### Adjusted total return

BRSAPI Candlestick type 3 supplies adjusted daily close. It is used as the vendor-adjusted total-return proxy:

`total_return[t] = adjusted_close[t] / adjusted_close[t-1] - 1`

CODAL DPS is **not** added to this series, because that could double-count dividend adjustments already represented by the adjusted close. Missing adjusted candles break the chain; there is no forward-fill.

**Important verification boundary:** the provider's API response only identifies the candle as `type=3` / `candle_daily_adjusted`. This project has not independently verified whether the series includes cash dividends, capital increases, bonus shares, rights issues or every other corporate-action type. It has also not independently verified whether the provider re-back-adjusts the full historical series on each download. Treat the series as a vendor-adjusted proxy, not a fully certified dividend/corporate-action ledger.

From schema v6, every successful type-3 response is stored as one batch with retrieval time, first/last date, row count, content SHA-256 and overlap revision statistics. The active `instrument_adjusted_prices` rows are replaced atomically from one response. This prevents row-wise mixing of dates from multiple downloads in the active read model. Historical batch metadata remains retained, but prior candle values are not archived in the batch metadata. A subsequent response that changes an overlapping date is marked `history_revision_detected`; this detects changed values, not the vendor's reason for changing them.

### Relative strength

For 21, 63, 126 and 252 observed return sessions:

`RS = (1 + stock_compounded_return) / (1 + benchmark_compounded_return) - 1`

The persisted implementation uses **raw TSETMC price returns** for the instrument leg (`return_basis=raw_price_vs_official_index`) and the daily percentage change in the same-market official TSETMC index-level series for the benchmark leg. It does not use the BRSAPI type-3 adjusted total-return proxy for RS. The current analytics mapping assigns `32097828799138957` to TSE and `43685683301327984` to IFB/IFB Base. Confirm each code's name and market against the live `market_indices` catalogue before assigning a user-facing index label. Cross-sectional ranks are recalculated across symbols with the same date, benchmark and horizon. The source index is stored as published; the method/version, return basis and benchmark code are retained with the observations.

**Benchmark-methodology caveat:** the current data pipeline has not independently verified whether each official TSETMC benchmark index level is price-only, dividend-inclusive, or otherwise corporate-action adjusted. Therefore `raw_price_vs_official_index` describes the implemented input series, not a certified like-for-like methodology. Preserve the caveat until the official methodology for both benchmark IDs is documented.

The type-3 adjusted-close proxy is separately used for `instrument_return_daily.total_return` / `total_return_index` and for the group-rotation equal-/cap-weighted return components. The group-rotation record therefore carries raw-price-basis relative strength alongside adjusted-return performance fields; these are distinct measures and must not be conflated. A future TR-relative-strength series would need a benchmark whose total-return treatment is verified, or a separately approved methodology.

### Rotation

Rotation groups point-in-time membership by sector and subsector. It stores average relative strength, equal-weight adjusted group return, previous-session market-cap-weighted adjusted return (only where required price/share-count inputs are observed), net individual/legal flow values, flow coverage, advance/decline/flat counts, rank movement and a descriptive rotation state.

Expected constituent count remains NULL until a verified date-specific eligible universe is available. Group output is marked partial rather than asserting full coverage. Relative performance and investor-flow observations are separate signals; neither is proof of actual cash entering/leaving a group.

## Membership history

TSETMC InstrumentIdentity and BRSAPI Symbol provide current classification snapshots, not a complete historic membership calendar. The collector records every observation with provider, timestamp and raw response. The latest known snapshot is applied from its Tehran-local observation date forward until a newer observation supersedes it; it is never projected into prior dates. This is an as-of, forward-only estimate, not proof of the legal effective date. Explicit effective intervals are used only when independently verified dates are supplied. Rotation remains partial until the full eligible constituent denominator is verified.

## Compatibility and security

- Existing TSETMC and CODAL source tables are preserved.
- Schema v6 is additive and retains the repository's backup-before-migration behavior; v6 adds adjusted-candle batch lineage tables.
- Provider payloads, source URLs and retrieval timestamps are retained.
- API keys are never written in clear text to SQLite, logs, exported workbooks or Git.
- Collection is sequential and uses the existing central SQLite writer.
