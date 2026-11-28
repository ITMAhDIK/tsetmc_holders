# Always-on incremental TSETMC collector

This deployment runs the existing `tsetmc_holders` collector continuously. It does
not create a second market database and does not write to Tloomberg's Sidecar.

## Data path

1. The collector writes to the existing `market.sqlite` source database.
2. Tloomberg's Market/Ownership APIs continue to open that source database read-only.
3. The existing `site_api.refresh_worker` in `tsetmc_site` rebuilds the Sidecar projections.
   Keep `MARKET_SOURCE_DB_PATH` pointed at the same host file and keep the refresh worker
   enabled (`MARKET_REFRESH_MINUTES`, currently 10 minutes in the production compose file).

The collector must never mount the Sidecar or write projection tables. The refresh worker
remains the only Sidecar writer.

## What is incremental today

The source pipeline already has `--update`, persisted per-date coverage, cache, idempotent
observation keys and resumable per-instrument progress. The supervisor uses
`--download-equities --update`, so completed ordinary-equity symbols are re-entered without
re-downloading covered historical snapshots. It retains the existing sequential SQLite writer;
parallel writers were removed because they caused `database is locked` failures.

The pipeline's source endpoints impose two known limits:
- The daily-price endpoint returns a whole list and has no date-range parameter. Its response
  is cached (12-hour TTL) rather than fetched every cycle.
- Holder-history endpoints return a full series. The existing client cache also prevents a
  network fetch until the TTL expires; after expiry the full series is refreshed to discover
  newly appended rows.

The market-watch list is fetched fresh during discovery (a small runtime patch changes only
that endpoint from the generic TTL cache to no-cache). Per-instrument metadata still uses the
normal cache. This lets discovery notice new market-watch entries without forcing a historical
refresh of every existing symbol.

## Scope and limitations

The current `--download-equities` workflow intentionally accepts only instruments classified
as ordinary shares on TSE/IFB/IFB Base by the checked-in `equity_markets.json` mapping and
the existing fail-closed eligibility gate. Funds/ETFs, options, futures, commodity and energy
instruments are not silently added by this service. Unmapped new board labels remain in
`review`; check discovery logs and update the mapping only after verifying the label.

"Live" here means continuous polling of the latest data exposed by TSETMC, not tick-by-tick
streaming. Shareholder snapshots are published at the source's cadence; the collector cannot
make the source publish faster. A complete universe pass is sequential and may take longer
than the configured wait interval. The next pass starts only after the previous one finishes.

## Deploy

1. Put this repository beside your deployment configuration and create a `.env` from
   `.env.collector.example`.
2. Set `MARKET_DATA_DIR` to the exact host directory containing the database already used by
   `tsetmc_site`. If the site uses `MARKET_SOURCE_DB_PATH=/srv/tloomberg/market-data/market.sqlite`,
   set `MARKET_DATA_DIR=/srv/tloomberg/market-data`.
3. Ensure that directory is writable by Docker and has enough free disk space for SQLite WAL,
   logs, backups and Excel exports. Do not delete `market.sqlite-wal` or `market.sqlite-shm`
   while either service is running.
4. Build and start:

   ```bash
   docker compose -f docker-compose.collector.yml up -d --build
   docker compose -f docker-compose.collector.yml logs -f tsetmc-collector
   ```

5. Confirm the site compose uses the same source file and that `market-refresh-worker` is
   healthy. The site projection refresh is separate and normally visible within its configured
   refresh interval.

The container restarts automatically after a process/container failure. A singleton lock
prevents two supervisors from running against the same data directory. Discovery timestamps
and cycle results are persisted under `/data/state`, so a restart does not reset the scheduler.
A failed symbol does not stop the rest of the batch; the next cycle retries incomplete work.

## Operational checks

- `data/logs/pipeline.log` (mounted as `/data/logs/pipeline.log`) records instrument-level
  collection and HTTP outcomes.
- `/data/state/collector-state.json` records last discovery/update timestamps and exit codes.
- Discovery `review` counts indicate labels that the existing fail-closed mapping has not
  approved. These are deliberately not auto-downloaded.
- Do not run a second manual collector process against this database while the service is on.
