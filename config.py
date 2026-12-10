"""Central configuration for the TSETMC holdings pipeline (Phase 1).

Path policy (BUG-003): the project root is the directory containing this
file, resolved from ``__file__`` -- never the process's current working
directory.  All *default* internal paths are anchored to that root, so
launching the application from another directory can no longer silently
create or use a second, empty database in that directory.

Explicitly supplied paths are used exactly as given: an absolute path is
unchanged, and a relative path keeps its ordinary meaning -- it is
resolved against the current working directory by the operating system,
as it was before this change.  Only the defaults changed; an explicit
relative path is never silently re-anchored to the project root.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

# The project root: the directory containing this file (and main.py).
# Determined from the source-file location, not from the working directory.
PROJECT_ROOT = Path(__file__).resolve().parent

API_BASE = "https://cdn.tsetmc.com/api/"
LEGACY_BASE = "https://old.tsetmc.com/tsev2/data/"

# Which daily price column is used for market_value (documented in README).
PRICE_FIELDS = {
    "pClosing": "official closing price of the trading day (default)",
    "pDrCotVal": "last trade price of the trading day",
}

SNAPSHOT_MODES = ("none", "sparse", "full")


@dataclass
class Config:
    # --- storage -----------------------------------------------------
    # Defaults are anchored to PROJECT_ROOT (BUG-003).  Before this change
    # these were bare relative paths, so they resolved against whatever
    # directory the process happened to start in.
    db_path: Path = PROJECT_ROOT / "data/tsetmc_holdings.sqlite"
    output_dir: Path = PROJECT_ROOT / "output"
    log_dir: Path = PROJECT_ROOT / "data/logs"
    raw_dir: Path = PROJECT_ROOT / "data/raw"

    # --- HTTP / politeness ---------------------------------------------
    api_base: str = API_BASE
    legacy_base: str = LEGACY_BASE
    user_agent: str = (
        "Mozilla/5.0 (compatible; tsetmc-holdings/1.0; research data pipeline)"
    )
    proxy: str | None = None
    min_interval_s: float = 0.3      # minimum gap between *network* requests (0.3 since 2026-11-05: pilot-proven on بجهرم3, 1231 requests, 0 HTTP 429; was 0.6)
    timeout_s: float = 30.0
    max_retries: int = 5
    backoff_base_s: float = 1.5
    backoff_max_s: float = 60.0
    cache_ttl_s: int = 12 * 3600     # for "latest"/volatile endpoints
    force_refresh: bool = False
    # --- bounded retries for repeated HTTP 500 from GetInstrumentHistory ---
    http_500_max_retries: int = 1        # at most one retry after the initial 500
    http_500_cooldown_s: int = 3600      # skip re-requesting a recently-exhausted 500 date

    # --- extraction behaviour -----------------------------------------------
    price_field: str = "pClosing"
    history_days: int = 100000       # 3rd param of GetShareHolderHistory
    snapshot_mode: str = "full"      # none | sparse | full  (full = every exchange day; resumable)
    snapshot_step: int = 60          # exchange days between snapshots when snapshot_mode == "sparse"
    total_shares_mode: str = "auto"  # none | auto | full | adaptive  (dated issued-share lookups)
    total_shares_step: int = 10      # sampling step for adaptive mode (auto = full if <= 600 dates)
    price_crosscheck: bool = True    # compare price depth with the legacy trade-history endpoint
    probe_record_ids: bool = False   # re-test GetShareHolderHistory with on-date record ids (146/146 were empty)
    # Stage 39 (opt-in recovery, default off): re-fetch dated shareholder
    # snapshots whose coverage is "empty", without a full refresh.  This
    # is deliberately NOT part of params_hash: it is a recovery action,
    # not an output-determining option, and Pipeline.process() treats it
    # as an exception to the completed-skip so a completed symbol can be
    # re-entered for exactly these dates.  See collectors/shareholders.py
    # for the selection and cache rules.
    refetch_empty_snapshots: bool = False
    # Incremental update (opt-in, default off): re-enter a completed
    # symbol so only what is not yet covered is requested.  This is
    # deliberately NOT part of params_hash: it is an execution mode,
    # not an output-determining option, and Pipeline.process() treats
    # it as an exception to the completed-skip (like Stage 39), while
    # every per-stage coverage rule stays intact -- covered final
    # snapshot/History dates are still skipped without a request, and
    # only uncovered, failed, cooldown-expired, and non-final dates
    # are requested.  The progress row is therefore rewritten with the
    # same params_hash, so a later normal run still skips the symbol.
    # Two stages are NOT incremental by construction and are
    # documented, not changed, here: prices use a whole-list endpoint
    # with no date-range parameter (one request per run), and holder
    # history returns the holder's full series (history_days), so it
    # is re-requested per current holder -- the only way new rows for
    # an existing holder arrive.  The build and the Excel export still
    # run over the full history, locally, so the workbook stays
    # complete.  --update must not be combined with --force-refresh
    # (contradictory: update respects checkpoints, refresh ignores
    # them); main.py rejects that combination.
    incremental_update: bool = False
    fund_reg_no: int | None = None   # optional Fund/GetFundInDetail regNo (the source does not link it to insCode)
    holder_history_sources: tuple[str, ...] = ("api", "legacy")
    with_other_holdings: bool = False
    from_date: dt.date | None = None
    to_date: dt.date | None = None
    # BrsApi.ir is optional; the key is read from environment and never logged.
    brsapi_api_key: str | None = None
    brsapi_daily_request_limit: int = 950
    brsapi_series_refresh_days: int = 10
    brsapi_symbol_refresh_days: int = 90

    # --- validation ----------------------------------------------------------
    anomaly_ratio: float = 10.0      # shares x10 (or /10) in one step => anomaly
    percent_tolerance: float = 0.05  # percentage points (source vs calculated)

    def __post_init__(self) -> None:
        # Explicitly supplied paths are used as given (BUG-003 policy):
        # absolute paths unchanged, relative paths left relative so the
        # operating system resolves them against the working directory.
        # Only the dataclass defaults above are project-root anchored.
        self.db_path = Path(self.db_path)
        self.output_dir = Path(self.output_dir)
        self.log_dir = Path(self.log_dir)
        self.raw_dir = Path(self.raw_dir)
        if self.brsapi_api_key is None:
            self.brsapi_api_key = os.environ.get("BRSAPI_API_KEY")
        raw_limit = os.environ.get("BRSAPI_DAILY_REQUEST_LIMIT")
        if raw_limit:
            try:
                self.brsapi_daily_request_limit = int(raw_limit)
            except ValueError as exc:
                raise ValueError("BRSAPI_DAILY_REQUEST_LIMIT must be an integer") from exc
        raw_series_days = os.environ.get("BRSAPI_SERIES_REFRESH_DAYS")
        raw_symbol_days = os.environ.get("BRSAPI_SYMBOL_REFRESH_DAYS")
        try:
            if raw_series_days:
                self.brsapi_series_refresh_days = int(raw_series_days)
            if raw_symbol_days:
                self.brsapi_symbol_refresh_days = int(raw_symbol_days)
        except ValueError as exc:
            raise ValueError("BRSAPI refresh intervals must be integer days") from exc
        if self.brsapi_daily_request_limit < 1:
            raise ValueError("brsapi_daily_request_limit must be >= 1")
        if self.brsapi_series_refresh_days < 1 or self.brsapi_symbol_refresh_days < 1:
            raise ValueError("BRSAPI refresh intervals must be >= 1 day")
        if self.price_field not in PRICE_FIELDS:
            raise ValueError(f"price_field must be one of {sorted(PRICE_FIELDS)}")
        if self.snapshot_mode not in SNAPSHOT_MODES:
            raise ValueError(f"snapshot_mode must be one of {SNAPSHOT_MODES}")
        if self.snapshot_step < 1:
            raise ValueError("snapshot_step must be >= 1")
        if self.total_shares_mode not in ("none", "auto", "full", "adaptive"):
            raise ValueError("total_shares_mode must be none|auto|full|adaptive")

    def params_hash(self) -> str:
        """Hash of the options that change the *output*; used for checkpoints."""
        payload = {
            "price_field": self.price_field,
            "history_days": self.history_days,
            "snapshot_mode": self.snapshot_mode,
            "snapshot_step": self.snapshot_step,
            "total_shares_mode": self.total_shares_mode,
            "total_shares_step": self.total_shares_step,
            "price_crosscheck": self.price_crosscheck,
            "probe_record_ids": self.probe_record_ids,
            "fund_reg_no": self.fund_reg_no,
            "schema": 2,
            "sources": list(self.holder_history_sources),
            "other": self.with_other_holdings,
            "from": self.from_date.isoformat() if self.from_date else None,
            "to": self.to_date.isoformat() if self.to_date else None,
            "anomaly_ratio": self.anomaly_ratio,
            "percent_tolerance": self.percent_tolerance,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).hexdigest()[:16]
