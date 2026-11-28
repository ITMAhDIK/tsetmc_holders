# Always-on incremental TSETMC collector

This deployment runs the existing `tsetmc_holders` collector continuously. It
must write to the exact SQLite source file configured by Tloomberg's
`MARKET_SOURCE_DB_PATH`. It must never create or select a parallel market DB.

## Database contract

- `MARKET_SOURCE_DB_PATH` is copied verbatim from the production environment of
  `tsetmc_site`. It is the host's absolute path to the existing SQLite file.
- `MARKET_SOURCE_DB_DIR` is only the parent directory of that exact file.
- The collector mounts that parent directory at the same absolute path inside
  its container. This preserves the SQLite filename and lets SQLite WAL/SHM
  files remain beside the shared database file.
- The supervisor refuses to start if the path is missing, relative, points to a
  directory, or the existing database file is absent. There is no fallback to
  `market.sqlite` and no automatic empty database creation.
- Runtime state, logs and exports live in the separate Docker volume
  `collector_runtime`; they are not stored beside or inside the source DB.

The site production compose maps the host file selected by
`MARKET_SOURCE_DB_PATH` to `/data/source/market.sqlite:ro` for its APIs and
refresh worker. The container-side name is not the host filename. The collector
uses the host path verbatim and mounts the parent directory at the same path.

## Data flow

1. Collector updates the existing source SQLite database.
2. Market/Ownership APIs continue to read the source DB read-only.
3. The site's `site_api.refresh_worker` rebuilds Sidecar projections.
4. The refresh worker remains the only Sidecar writer.

Do not mount the Sidecar into the collector and do not point the collector at
the Sidecar database.

## Current pipeline behavior and known limits

The supervisor runs four isolated jobs: periodic Market Watch discovery, incremental listed-share/ETF collection, and separately checkpointed IME and Energy Exchange collection. Exchange jobs collect the current Tehran calendar day; their collectors preserve independent main/submarket, physical/power and offer-snapshot streams. The current day remains provisional and is retried on the next exchange cycle. Historical backfills remain explicit CLI operations and are not silently started by the daemon.\n
The source pipeline currently documents these constraints:
- Daily-price endpoint returns a whole list and has no date-range parameter;
  the response is cached (12-hour TTL).
- Holder-history endpoints return a full series; the existing client cache
  prevents a network fetch until TTL expiry, then refreshes the series to
  discover appended rows.
- Discovery refreshes Market Watch; instrument metadata retains its normal
  cache.

The TSETMC discovery pass classifies ordinary shares, verified ETFs, IFB boards, IME instruments and Energy Exchange instruments into separate market/category/decision counts. Only eligible ordinary shares and verified ETFs enter the shareholder-history pipeline. IME and Energy Exchange trade/offer data are collected by their dedicated providers and stored in additive `ime_market_records`, `energy_market_trades` and `energy_market_offers` tables; they are never mixed into shareholder holdings. Unknown or conflicting board evidence remains in review.\n
"Always-on" means continuous polling of data exposed by TSETMC, not tick-by-tick
streaming. The collector cannot make TSETMC publish shareholder data faster.

## Exchange scheduling\n\n- `TSETMC_EXCHANGE_INTERVAL_SECONDS` defaults to `900` (15 minutes).\n- The container timezone is pinned to `Asia/Tehran`, so the daily collection window follows the Iranian trading calendar.\n- Each exchange stream has its own date checkpoint. A failure in either exchange does not advance the combined supervisor schedule; the next cycle retries it. Completed historical dates are skipped by the collectors.\n- IME main physical market and submarket are stored separately. Energy physical/power trades and current physical/power offer snapshots are also separate. Source numeric strings and unit labels are retained without implicit conversion.\n- The daily automatic cycle does not backfill all history. Use the explicit `--from-date` / `--to-date` CLI modes for a controlled historical backfill.\n\n## Configure and deploy\n
1. Place this repository beside your deployment configuration.
2. Copy the exact `MARKET_SOURCE_DB_PATH` value from the `tsetmc_site`
   production environment into `.env`. Do not guess the database filename.
3. Set `MARKET_SOURCE_DB_DIR` to the parent directory of that path.
4. Ensure the Docker user can write to that directory and that the site can read
   the SQLite database and its WAL files. Do not delete `-wal` or `-shm`
   files while either service is running.
5. Validate the resolved compose configuration before starting:

   ```bash
   docker compose -f docker-compose.collector.yml config
   ```

6. Start only after the DB path and mount have been checked:

   ```bash
   docker compose -f docker-compose.collector.yml up -d --build
   docker compose -f docker-compose.collector.yml logs -f tsetmc-collector
   ```

Do not start a second manual collector against the same DB while the service is
running. The supervisor uses a singleton lock and persists scheduler state.

## Next engineering gate

Before production activation, implement bounded concurrent HTTP fetch workers
feeding one serialized SQLite writer in the existing collection pipeline. Keep
all database writes in the writer thread/process, use bounded queues and batch
transactions, and preserve per-instrument retry/checkpoint semantics. Then add
load tests and failure/restart integration tests. Do not raise concurrency
without measuring TSETMC rate limits and SQLite write contention.
