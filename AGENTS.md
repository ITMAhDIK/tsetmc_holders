# tsetmc-holdings — AGENTS.md

Python pipeline that pulls TSETMC shareholder holdings history and writes SQLite + Excel. Phase 1 done; Phase 2 (daily net flow) is planned, not implemented.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows; on Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Deps: httpx, openpyxl, jdatetime, pytest. No pyproject/setup.cfg; run everything from repo root with plain `python`.

## Commands

```bash
python main.py --symbol فملی                 # one symbol (symbol or 14-17 digit insCode)
python main.py --all [--limit 50]            # every instrument; resume is automatic
python main.py --symbol فملی --export-only   # rebuild Excel from local DB, no network
python main.py --discover-equities          # classify market-watch universe (TSE/IFB/IFB Base vs excluded/review), store it, no download
python main.py --download-equities [--limit 50]  # download stored eligible universe; each stock's workbook is exported immediately on completion
python main.py --resume-equities            # same engine; completed symbols skipped, missing workbooks re-exported
python main.py --export-pending             # no network: export completed-but-unexported eligible stocks only
python main.py --symbol فملی --force-refresh # ignore cache + checkpoints
python main.py --symbol فملی --update        # incremental update: re-enter a completed symbol, request only uncovered/failed/recent dates (see below)
python main.py --symbol فملی --proxy http://host:port
```

Key flags: `--from-date`/`--to-date` (Jalali `1398-01-01` or Gregorian), `--snapshot-mode full|sparse|none` (default `full`), `--snapshot-step 60`, `--price-field pClosing|pDrCotVal` (default `pClosing`), `--history-days 100000`, `--min-interval 0.3`. `--workers` accepts only 1 (parallel download removed 2026-11-11).

## Verification

```bash
python -m pytest tests -q          # 93 tests; in-process fake TSETMC, no network, no external services
python -m pytest tests::test_regression_zargar.py -q   # single file
python -m pytest tests/test_parser.py -k identity -q   # single test by keyword
```

Tests use `httpx.MockTransport` (tests/conftest.py) with synthetic data shaped on a real extraction of `زرگر`. They prove code logic, not that the live site still answers this way.

## Outputs / state

- DB: `data/tsetmc_holdings.sqlite` (override `--db`)
- Excel: `output/<symbol>_<insCode>.xlsx` (override `--output-dir`); equities workflow: `output/TSE/` and `output/IFB/` subdirectories, workbook validated before its `equity_exports` row is marked exported
- Equities classification: `services/universe.py` (pure, two dimensions: market x instrument category) + `services/equities.py` (discovery/download/export-pending) + `services/classification_report.py` (workbook `output/instrument_classification.xlsx`; Call/Put sheets carry an `Underlying` column parsed from the stored option title); board labels count as TSE/IFB/IFB Base only via the operator-verified `equity_markets.json` mapping (absent file = empty mapping, so labelled instruments are review; only a labelless instrument can be eligible via its market-watch flow); ETF signals (`etfIssuedUnit`/`nav`) always exclude; instrument type (option, fund, debt, right, future, commodity) always overrides market; unmapped/missing/conflicting evidence is review, never silently eligible
- Download eligibility gate: `services/eligibility.py` is the ONE check every collection path must pass before any historical request: eligible = market in (TSE, IFB, IFB_BASE) AND kind == ordinary_equity, fail-closed. `main.py` attaches a validated gate to the Pipeline in the classic (--all/--symbol), equities-download, and history-recovery branches, and refuses to start when `equity_markets.json` is missing, empty, or invalid. `--discover-equities` (metadata census) and the network-free export paths are exempt. A Pipeline constructed without a gate logs a warning and keeps legacy behaviour; that path exists only for the stage test suite, never for production entry points (only `main.py` constructs Pipelines in production code)
- Logs: `data/logs/pipeline.log`; per-request errors in `fetch_log`, `validation_issues`, `data_gaps`
- HTTP cache: `http_cache/` (zlib); "latest" endpoints TTL 12h; resume via `symbol_progress`
- Tools: `tools/discover.py <symbol>` (validate live endpoint shape + save raw response), `tools/inspect_cache.py`, `tools/import_workbook.py`

## Gotchas (agent-relevant)

- **No live TSETMC access** in this environment. If the live site changes response shape, the parser raises `ParseError` loudly (never silent zero rows). Confirm with `tools/discover.py <symbol> [--check-url ...]` before changing parsers.
- **Foreign IPs may be rejected by cdn.tsetmc.com** → use `--proxy` (Iran IP).
- Dates: Jalali calendar via `jdatetime`; `--from-date 1398-01-01` is Jalali unless it parses as Gregorian.
- `shareholder_id` is always a raw source id (`holder_id` or `share_id`); never derived from names. Two ids under the same name stay separate; identity merges are never automatic.
- `missing != zero`: a holder absent from a list is `change_type = unknown` / `shares = NULL`, never `0`, never a sale (v2 behavior).
- Default snapshot mode is `full` (every exchange day, resumable); interrupted runs resume from cache + `symbol_progress` with the same command.
- Cache checkpoints are keyed by a params hash (`config.params_hash`); changing flags invalidates resume unless `--force-refresh`.
- **Incremental update (`--update`)**: re-enters a completed symbol (classic `--symbol`/`--all` and equities `--download-equities`/`--resume-equities`); it is NOT part of `params_hash`, so a later normal run still skips the symbol. Every per-stage coverage rule stays intact: covered final snapshot/History dates are skipped without a request, only uncovered, failed, cooldown-expired, and non-final dates are requested. NOT incremental by construction: prices (whole-list endpoint, no date-range parameter, one request per run), holder history (full-series endpoint, re-requested per current holder -- the only way new rows for an existing holder arrive), and the build/Excel export (full local rebuild, so the workbook stays complete). Rejected combinations: `--update` with `--force-refresh`, `--recover-history`, or `--export-only` (exit 2).
- **Default request gap (`--min-interval`) is 0.3 s since 2026-11-05** (was 0.6): pilot-proven on بجهرم3 (1,231 requests, 0 HTTP 429, ~45% faster per symbol). The gap is NOT part of `params_hash`, so restarting a run picks up the new default while completed symbols still skip. If 429s appear, restart with `--min-interval 0.6`.
- **Parallel download REMOVED 2026-11-11 (user request)**: `--workers N` used to split `--all` across N worker processes, but concurrent writers on one SQLite database kept failing with "database is locked" (a sibling holding the write lock through a multi-thousand-row transaction outlasts the 30 s busy timeout), so downloads are sequential again. `--workers > 1` is now rejected (exit 2, clear message); `--shard-file` no longer exists; `services/parallel.py` and `tests/test_parallel.py` were deleted (the pre-filter tests moved to `tests/test_download_gate.py`, the busy-timeout test to `tests/test_write_chunking.py`). The per-symbol `[%d/%d]` lines in the single log are the progress display (the parent's aggregate `Progress:` line went away with the workers). The run list is still pre-filtered through the eligibility gate before processing, so the run total counts eligible ordinary equities only -- options, funds and the rest never enter a run or the count (a newly listed instrument is classified via metadata first, then kept or dropped).
- **Chunked bulk writes (2026-11-11, "database is locked" fix)**: `upsert_share_counts`, `replace_company_daily`, `replace_trading_days`, `upsert_trading_days` and `replace_holdings` in `database/repository.py` commit every `WRITE_CHUNK_ROWS` (500) rows instead of the whole batch in one transaction, so no write holds the lock for more than a few seconds and a concurrent process (another download, or the http-cache write of a snapshot response) always gets in within the 30 s busy timeout. A failed batch now leaves earlier chunks committed (a failure in chunk 0 still rolls back the DELETE); re-running the stage completes the missing rows (all bulk writes are idempotent), and no workbook is exported until the build completes, so a partial table never reaches an output file. `connect()` still sets a 30 s busy timeout (pilot B 2026-11-07 proved the 5 s SQLite default kills a writer with 'database is locked' while its sibling holds a write lock through a multi-thousand-row transaction).
- Excel ids ≥ 10^15 are written as text to avoid digit loss; dates shown in Jalali with Gregorian alongside.

## Repo map

- `main.py` — CLI entry point
- `config.py` — `Config`, `API_BASE`, `PRICE_FIELDS`, `SNAPSHOT_MODES`
- `providers/tsetmc/{client,endpoints,parser,models}.py` — HTTP client + parsing
- `collectors/{companies,prices,shareholders,shareholder_history,corporate_actions,fund,total_shares,pipeline}.py` — collection stages
- `services/{identity,history,valuation,reconciliation,validation,xref,company_history}.py` — domain logic
- `database/{sqlite,repository}.py` — SQLite + repo layer
- `exporters/excel.py` — Excel output
- `utils/{dates,numbers,text,logging_setup}.py` — helpers
- `tests/` — pytest suite with fake server; `tests/fixtures/v1_sample.sqlite`, `zargar_real_observations.json`

## References

- `README.md` — full behavior spec, endpoint table, error table
- `docs/AUDIT_AND_FIXES.md` — v1→v2 audit findings for symbol `زرگر` (insCode 16817885126368964); marks items needing a live run `[LIVE]`
