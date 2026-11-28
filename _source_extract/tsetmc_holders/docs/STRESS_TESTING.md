# Collector stress and recovery tests

## CI test: 1,000 bounded jobs + abrupt process termination

The collector validation workflow runs:

~~~bash
python tests/stress_test_1000.py --symbols 1000 --workers 8 --worker-queue 16 --crash-after 250
~~~

This uses the real Pipeline.process_all scheduler, BoundedWorkerPool,
WriterConnection, and CentralSQLiteWriter against a disposable SQLite
database. The per-symbol workload is deterministic and uses a stubbed symbol
processor, so this test measures scheduling, writer backpressure, checkpoint
persistence and SQLite recovery; it does **not** measure TSETMC network
latency or the real historical collection cost.

The last successful CI run verified:
- 1,000 unique symbols scheduled with 8 workers and a queue bound of 16.
- An abrupt process exit (code 86) after 250 committed symbol checkpoints.
- SQLite PRAGMA integrity_check = ok immediately after the crash.
- Resume completed the remaining 750 symbols and skipped the 250 already
  completed; 0 failed.
- 1,000 unique result rows and 1,000 completed checkpoints after resume.
- Final SQLite integrity check remained ok.
- The original/source database was not touched.

## Live test: actual TSETMC requests on a copy of the existing database

The opt-in live runner is tools/stress_live_1000.py. It invokes the production
CLI and production per-symbol pipeline, including TSETMC HTTP calls, the
bounded worker pool, the single SQLite writer, normal checkpoint rules and
Excel export. It does not use a fake network client.

Example on Windows (from the extracted project directory):

~~~powershell
python -m pip install -r requirements.txt
python .\tools\stress_live_1000.py --db "E:\tsetmc_holdings\data\tsetmc_holdings.sqlite" --symbols 1000 --workers 4 --worker-queue 8 --crash-after 250 --keep-workdir
~~~

Add --proxy "http://127.0.0.1:PORT" only when a working local proxy is
required; replace PORT with the actual local proxy port. Do not guess it.

### Safety and test behavior

1. The source DB is opened read-only and copied with SQLite's Backup API. The
   original file is never the destination of collector writes.
2. All changes, including clearing selected symbols' progress, HTTP cache
   and fetch log, happen in the disposable copy only. Existing per-date
   collection coverage is preserved so the run exercises the actual
   incremental workload instead of re-downloading the full historical
   snapshot set. Historical observations, holdings, corporate actions and
   company records are preserved as well.
3. The test requires at least the requested number of eligible instruments
   with company rows. It fails early if the copied DB does not contain 1,000.
4. The first process is hard-killed after 250 completed symbol checkpoints.
   SQLite integrity is checked, the same CLI command is started again, and
   the run must finish with 1,000 completed checkpoints.
5. The temporary output directory receives the generated Excel workbooks.
   By default the temporary database copy, reports and logs are deleted after
   the final integrity check. --keep-workdir retains the copy and logs for
   inspection. Ensure enough free disk space for a second database copy and
   temporary exports.

### Passing criteria

The JSON result must include status=passed, 1,000 completed checkpoints,
integrity_after_crash_pass=ok, integrity_after_resume=ok, and a successful
resume process. Review network_metrics: there should be real non-cache fetches.
The runner also requires at least one successful non-cache network fetch for
each selected symbol. A run that fails to reach the configured crash threshold
or relies only on cached responses does not count as live crash/recovery
verification.

## Site Refresh Worker integration

The CI workflow checks out the Site repository's
fix/refresh-worker-wal-fingerprint branch and runs the real standalone
Refresh Worker against a disposable source database and disposable Sidecar.
The integration fixture performs an initial refresh, commits a second
instrument only to the source DB's WAL (main DB file size/mtime unchanged),
then checks that the worker detects the WAL change and updates site_watch.

The corresponding Site fix is tracked separately in draft PR
https://github.com/ITMAhDIK/tsetmc_site/pull/22. Neither PR is merged by this
test workflow.
