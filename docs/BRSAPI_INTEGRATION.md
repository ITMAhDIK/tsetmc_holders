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

### Type-3 adjusted-close proxy (provider semantics unverified)

BRSAPI Candlestick type 3 returns a `candle_daily_adjusted` series. The parser requires type=3, reads the adjusted `close`, and persists adjusted OHLCV. The application calculates an adjusted-return proxy as:

`adjusted_close[t] / adjusted_close[t-1] - 1`

This repository does **not** contain authoritative provider documentation or controlled reconciliation proving whether type 3 adjusts for cash dividends, capital increases, rights issues, bonus shares, stock dividends, splits, or other corporate events. It is also not proven whether the provider re-back-adjusts the entire history on each download. Do not describe this series as a verified total-return index until those provider semantics are confirmed.

CODAL DPS is not added to the type-3 series by the application. This avoids double-counting if a dividend is already reflected in the vendor adjustment, but it does not prove that the vendor adjusts for every dividend. Missing adjusted candles break the return chain; there is no forward-fill.

### Relative strength

For 21, 63, 126 and 252 observed return sessions:

`RS = (1 + stock_compounded_return) / (1 + benchmark_compounded_return) - 1`

The current implementation calls the relative-strength builder with return_basis=`raw_price_vs_official_index` and its default return_field=`price_return`. It therefore compares raw instrument price returns with the same-market official TSETMC price-index returns; it does not use the type-3 adjusted-return proxy for this RS leg. TSE uses index code `32097828799138957`; IFB and IFB Base use `43685683301327984`. Cross-sectional ranks are recalculated across symbols with the same date, benchmark and horizon. The source index is stored as published; the method/version and benchmark code are retained with the observations. A future TR-relative-strength series requires a benchmark total-return series on a comparable basis.

### Rotation

Rotation groups point-in-time membership by sector and subsector. It stores average relative strength, equal-weight adjusted group return, previous-session market-cap-weighted adjusted return (only where required price/share-count inputs are observed), net individual/legal flow values, flow coverage, advance/decline/flat counts, rank movement and a descriptive rotation state.

Expected constituent count remains NULL until a verified date-specific eligible universe is available. Group output is marked partial rather than asserting full coverage. Relative performance and investor-flow observations are separate signals; neither is proof of actual cash entering/leaving a group.

## Membership history

TSETMC InstrumentIdentity and BRSAPI Symbol provide current classification snapshots, not a complete historic membership calendar. The collector records every observation with provider, timestamp and raw response. The latest known snapshot is applied from its Tehran-local observation date forward until a newer observation supersedes it; it is never projected into prior dates. This is an as-of, forward-only estimate, not proof of the legal effective date. Explicit effective intervals are used only when independently verified dates are supplied. Rotation remains partial until the full eligible constituent denominator is verified.

## Compatibility and security

- Existing TSETMC and CODAL source tables are preserved.
- Schema v6 is additive and retains the repository's backup-before-migration behavior. V6 records a receipt for each complete type-3 download and tags all current adjusted candle rows with one download_id.
- Provider payloads, source URLs and retrieval timestamps are retained.
- API keys are never written in clear text to SQLite, logs, exported workbooks or Git.
- Collection is sequential and uses the existing central SQLite writer.
