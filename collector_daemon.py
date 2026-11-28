"""Always-on, restart-safe TSETMC incremental collector supervisor.

The source SQLite database is the exact file configured by Tloomberg's
MARKET_SOURCE_DB_PATH. No fallback database is ever created. Runtime state,
logs and exports live separately under TSETMC_DATA_DIR.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

APP_DIR = Path(os.getenv("TSETMC_APP_DIR", "/app"))
DATA_DIR = Path(os.getenv("TSETMC_DATA_DIR", "/data"))
STATE_PATH = Path(os.getenv("TSETMC_STATE_PATH", str(DATA_DIR / "state/collector-state.json")))
LOCK_PATH = Path(os.getenv("TSETMC_LOCK_PATH", str(DATA_DIR / "state/collector.lock")))
# Deliberately no default filename: this must be supplied from the site's
# MARKET_SOURCE_DB_PATH and point to the existing source database.
DB_PATH = Path(os.getenv("MARKET_SOURCE_DB_PATH") or os.getenv("TSETMC_DB_PATH") or "/__missing_source_db__")
OUTPUT_DIR = Path(os.getenv("TSETMC_OUTPUT_DIR", str(DATA_DIR / "output")))
LOG_DIR = Path(os.getenv("TSETMC_LOG_DIR", str(DATA_DIR / "logs")))
MARKET_MAPPING = Path(os.getenv("TSETMC_EQUITY_MARKETS", str(APP_DIR / "equity_markets.json")))
CYCLE_SECONDS = float(os.getenv("TSETMC_CYCLE_INTERVAL_SECONDS", "300"))
DISCOVERY_SECONDS = float(os.getenv("TSETMC_DISCOVERY_INTERVAL_SECONDS", "3600"))
EXCHANGE_INTERVAL_SECONDS = float(os.getenv("TSETMC_EXCHANGE_INTERVAL_SECONDS", "900"))
MIN_INTERVAL = float(os.getenv("TSETMC_MIN_INTERVAL_SECONDS", "0.3"))
PROXY = os.getenv("TSETMC_PROXY", "").strip() or None
EXTRA_ARGS = shlex.split(os.getenv("TSETMC_EXTRA_ARGS", ""))
STOP = threading.Event()
_ACTIVE: subprocess.Popen | None = None


def _positive_seconds(name: str, value: float, *, allow_zero: bool = False) -> None:
    if not math.isfinite(value) or (value < 0 if allow_zero else value <= 0):
        op = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be finite and {op}")


def common_args() -> list[str]:
    args = [
        "--db", str(DB_PATH),
        "--output-dir", str(OUTPUT_DIR),
        "--log-dir", str(LOG_DIR),
        "--equity-markets", str(MARKET_MAPPING),
        "--min-interval", str(MIN_INTERVAL),
    ]
    if PROXY:
        args += ["--proxy", PROXY]
    return args


def build_discovery_command() -> list[str]:
    return [sys.executable, "main.py", "--discover-equities", *common_args(), *EXTRA_ARGS]


def build_update_command() -> list[str]:
    return [sys.executable, "main.py", "--download-equities", "--update",
            *common_args(), *EXTRA_ARGS]


def market_day() -> str:
    """Return the host/container local exchange date (configure TZ=Asia/Tehran)."""
    return date.today().isoformat()


def exchange_args(day: str) -> list[str]:
    args = ["--db", str(DB_PATH), "--log-dir", str(LOG_DIR),
            "--from-date", day, "--to-date", day]
    if PROXY:
        args += ["--proxy", PROXY]
    return args


def build_commodity_update_command(day: str | None = None) -> list[str]:
    """Collect today's IME main and submarket streams independently."""
    day = day or market_day()
    return [sys.executable, "main.py", "--download-commodity-market",
            *exchange_args(day), *EXTRA_ARGS]


def build_energy_update_command(day: str | None = None) -> list[str]:
    """Collect today's Energy physical/power trades and current offer snapshots."""
    day = day or market_day()
    return [sys.executable, "main.py", "--download-energy-market",
            *exchange_args(day), *EXTRA_ARGS]


def _log(message: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"[collector-supervisor] {stamp} {message}", flush=True)


def _load_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


@contextmanager
def singleton_lock(path: Path):
    """Portable non-blocking process lock; prevents duplicate schedulers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise RuntimeError(f"another collector supervisor holds {path}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError as exc:
                raise RuntimeError(f"another collector supervisor holds {path}") from exc
        yield
    finally:
        if locked:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def run_command(command: Sequence[str], runner: Callable = subprocess.Popen) -> int:
    """Run one collector command and allow SIGTERM/SIGINT to stop its child."""
    global _ACTIVE
    _log("running: " + " ".join(shlex.quote(str(x)) for x in command))
    process = runner(list(command), cwd=str(APP_DIR))
    _ACTIVE = process
    try:
        while True:
            code = process.poll()
            if code is not None:
                return int(code)
            if STOP.wait(1):
                process.terminate()
                try:
                    return int(process.wait(timeout=30))
                except subprocess.TimeoutExpired:
                    process.kill()
                    return int(process.wait())
    finally:
        _ACTIVE = None


def run_cycle(*, state: dict, now: float | None = None,
              command_runner: Callable[[Sequence[str]], int] = run_command) -> dict:
    """Refresh the universe when due, then incrementally update it.

    A discovery failure does not stop updates for the last known-good universe.
    Discovery timestamps advance only on success, so failed discovery is retried.
    """
    now = time.time() if now is None else now
    last_discovery = float(state.get("last_discovery_epoch", 0) or 0)
    if now - last_discovery >= DISCOVERY_SECONDS:
        _log("instrument discovery is due")
        discovery_rc = command_runner(build_discovery_command())
        state["last_discovery_exit_code"] = discovery_rc
        if discovery_rc == 0:
            state["last_discovery_epoch"] = now
            state["last_discovery_at"] = datetime.fromtimestamp(
                now, timezone.utc).isoformat(timespec="seconds")
            _log("instrument discovery completed")
        else:
            _log(f"WARNING: discovery failed (exit={discovery_rc}); retaining previous universe")
    else:
        discovery_rc = 0
        _log("instrument discovery not due; reusing persisted universe")

    if STOP.is_set():
        state["last_cycle_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return state

    update_rc = command_runner(build_update_command())
    state["last_update_exit_code"] = update_rc
    if update_rc == 0:
        _log("incremental equity/ETF update cycle completed")
    else:
        _log(f"WARNING: equity/ETF update failed (exit={update_rc}); it will be retried next cycle")

    # IME and Energy Exchange are separate data domains and use their own
    # date-level checkpoints. Keep them out of the shareholder-history pipeline.
    # A successful historical day is skipped by the collectors; today's
    # provisional stream is deliberately re-fetched on the next exchange cycle.
    last_exchange = float(state.get("last_exchange_epoch", 0) or 0)
    if not STOP.is_set() and now - last_exchange >= EXCHANGE_INTERVAL_SECONDS:
        day = market_day()
        _log(f"IME and Energy Exchange collection is due for {day}")
        ime_rc = command_runner(build_commodity_update_command(day))
        energy_rc = command_runner(build_energy_update_command(day)) if not STOP.is_set() else 130
        state["last_ime_exit_code"] = ime_rc
        state["last_energy_exit_code"] = energy_rc
        if ime_rc == 0 and energy_rc == 0:
            state["last_exchange_epoch"] = now
            state["last_exchange_at"] = datetime.fromtimestamp(
                now, timezone.utc).isoformat(timespec="seconds")
            _log("IME and Energy Exchange update cycle completed")
        else:
            _log(f"WARNING: exchange collection incomplete (IME={ime_rc}, energy={energy_rc}); "
                 "the next supervisor cycle will retry")
    else:
        _log("IME/Energy Exchange collection not due; retaining their independent checkpoints")

    state["last_cycle_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state["last_cycle_epoch"] = time.time()
    return state


def _handle_signal(_signum, _frame) -> None:
    STOP.set()
    child = _ACTIVE
    if child is not None and child.poll() is None:
        try:
            child.terminate()
        except OSError:
            pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run TSETMC incremental collection continuously.")
    parser.add_argument("--once", action="store_true", help="run one discovery/update cycle and exit")
    args = parser.parse_args(argv)

    try:
        _positive_seconds("TSETMC_CYCLE_INTERVAL_SECONDS", CYCLE_SECONDS)
        _positive_seconds("TSETMC_DISCOVERY_INTERVAL_SECONDS", DISCOVERY_SECONDS)
        _positive_seconds("TSETMC_EXCHANGE_INTERVAL_SECONDS", EXCHANGE_INTERVAL_SECONDS)
        _positive_seconds("TSETMC_MIN_INTERVAL_SECONDS", MIN_INTERVAL, allow_zero=True)
    except ValueError as exc:
        parser.error(str(exc))

    if not (APP_DIR / "main.py").is_file():
        _log(f"ERROR: collector source not found: {APP_DIR / 'main.py'}")
        return 2
    if not MARKET_MAPPING.is_file():
        _log(f"ERROR: required market mapping not found: {MARKET_MAPPING}")
        return 2
    if not DB_PATH.is_absolute():
        _log(f"ERROR: MARKET_SOURCE_DB_PATH must be an absolute path: {DB_PATH}")
        return 2
    if not DB_PATH.parent.is_dir():
        _log(f"ERROR: source database directory is not mounted: {DB_PATH.parent}")
        return 2
    if not DB_PATH.is_file():
        _log(f"ERROR: existing Tloomberg source database not found: {DB_PATH}; refusing to create a new empty database")
        return 2

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handle_signal)

    try:
        with singleton_lock(LOCK_PATH):
            state = _load_state(STATE_PATH)
            _log(f"started; MARKET_SOURCE_DB_PATH={DB_PATH}; cycle={CYCLE_SECONDS}s; "
                 f"discovery={DISCOVERY_SECONDS}s; exchanges={EXCHANGE_INTERVAL_SECONDS}s")
            while not STOP.is_set():
                cycle_started = time.monotonic()
                state = run_cycle(state=state)
                _save_state(STATE_PATH, state)
                if args.once or STOP.is_set():
                    break
                wait_seconds = max(0.0, CYCLE_SECONDS - (time.monotonic() - cycle_started))
                if wait_seconds:
                    _log(f"next cycle in {wait_seconds:.0f}s")
                    STOP.wait(wait_seconds)
            _log("stopped")
            return 0
    except RuntimeError as exc:
        _log(f"ERROR: {exc}")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
