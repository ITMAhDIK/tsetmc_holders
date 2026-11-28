# Tloomberg Site Refresh Worker integration

The collector writes only to the source holdings SQLite database. The site
Refresh Worker reads that database in SQLite read-only mode and rebuilds the
separate Sidecar projection. Do not point the collector at the Sidecar file.

## Optional cross-repository integration test

Clone `ITMAhDIK/tsetmc_site` beside this repository, install both projects'
normal test dependencies, then set the site checkout path before running:

```powershell
$env:TLOOMBERG_SITE_REPO = "D:\tsetmc_site"
python -m pytest -q tests/test_site_refresh_worker_integration.py
```

The test creates a disposable database using the collector's current schema,
seeds one company and one `company_daily` row, invokes the actual site
`site_api.refresh_worker` in one-shot mode, and verifies that the Sidecar's
`site_watch` projection contains the new symbol. It also checks source
integrity and confirms that a read-only connection cannot write to the source.

This test is skipped when `TLOOMBERG_SITE_REPO` is not set. It does not touch a
production database and is not a substitute for a production refresh-duration
or large-database load test.

## Production contract

- `MARKET_SOURCE_DB_PATH` is the exact host path to the collector's source DB.
- The site mounts that file at `/data/source/market.sqlite:ro`.
- The site Refresh Worker is the only writer to `market_sidecar`.
- The collector must never write to `/var/lib/tloomberg/site_data.sqlite`.
- After collector updates, the worker's configured refresh interval (10 minutes
  by default) determines when the new source fingerprint is projected.
