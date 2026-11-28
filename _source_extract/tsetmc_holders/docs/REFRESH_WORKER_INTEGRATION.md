# Tloomberg Site Refresh Worker integration

The collector writes only to the source holdings SQLite database. The site
Refresh Worker reads that database in SQLite read-only mode and rebuilds the
separate Sidecar projection. Do not point the collector at the Sidecar file.

## Optional cross-repository integration test

Clone `ITMAhDIK/tsetmc_site` beside this repository, install both projects'
normal test dependencies, then set the site checkout path before running:

```powershell
$env:TLOOMBERG_SITE_REPO = "D:\tsetmc_site"
python -m pytest -q tests/test_site_refresh_worker_integration.py -vv
```

The test creates a disposable source database with the collector's real
schema and repository code, then invokes the actual site
`site_api.refresh_worker` in one-shot mode. It verifies the end-to-end path:

1. A collector-style company and `company_daily` commit is materialised into
   the Sidecar's `site_watch` table.
2. The site's public `market_watch` service returns the projected symbol.
3. Missing, zero-byte and header-only WAL states share a canonical fingerprint;
   the worker must not refresh just because SQLite removes an empty WAL on close.
4. An unchanged source fingerprint causes the worker to skip a needless rebuild.
5. A second commit is sent through the collector's production
   `CentralSQLiteWriter` / `WriterConnection` while WAL auto-checkpointing is
   disabled. The source main file's size and nanosecond mtime remain unchanged,
   but the WAL changes.
6. The actual site worker detects the WAL-only commit, rebuilds the Sidecar,
   updates `db_fingerprint`, and the site's `market_watch` API returns the new
   symbol.
7. A read-only source connection sees both committed rows, reports
   `PRAGMA integrity_check = ok`, and rejects writes.

All SQLite files and worker locks are created under pytest's disposable
`tmp_path`; the test does not open or modify the production source DB.

This test is skipped when `TLOOMBERG_SITE_REPO` is not set. It is not a
substitute for measuring a production-sized refresh or validating production
mount permissions and refresh duration.

## Production contract

- `MARKET_SOURCE_DB_PATH` is the exact host path to the collector's source DB.
- The site mounts that file at `/data/source/market.sqlite:ro`.
- The site Refresh Worker is the only writer to `market_sidecar`.
- The collector must never write to `/var/lib/tloomberg/site_data.sqlite`.
- After collector updates, the worker's configured refresh interval (10 minutes
  by default) determines when the new source fingerprint is projected.


## Full-project CI coverage

The Collector validation workflow checks out the Refresh Worker fix branch of
`ITMAhDIK/tsetmc_site`, runs the complete Collector test suite (including this
cross-repository integration test), and runs the focused Site Refresh Worker
regression tests. It also runs the supervisor tests and the synthetic
1,000-symbol crash/restart test. The Site repository's own pull-request CI runs
the complete Site suite, including its PostgreSQL-backed service tests; that
workflow must also pass. Neither workflow claims that the production-sized
source database or production network was tested.
