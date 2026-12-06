"""Stage 30: ``--log-dir`` CLI option for isolated logging.

The main pipeline previously had no way to override the log directory:
``main.py`` always called ``setup_logging(cfg.log_dir)`` with the Config
default ``PROJECT_ROOT / "data/logs"``, so even a run with ``--db`` and
``--output-dir`` pointed elsewhere appended to the project log file.
These tests prove the minimal fix: ``--log-dir`` routes the configured
log directory elsewhere, and omitting it preserves the original default
exactly.  No test calls ``setup_logging`` with the default directory and
none runs ``main()``, so no project log file can be created or modified;
all real directories used here are tmp_path directories.
"""
from __future__ import annotations

import logging
from pathlib import Path

from config import PROJECT_ROOT, Config
from main import build_parser, make_config
from utils.logging_setup import setup_logging


def _cli_config(*argv):
    return make_config(build_parser().parse_args(list(argv)))


def test_log_dir_is_accepted_by_parser():
    args = build_parser().parse_args(["--symbol", "test", "--log-dir", "some/logs"])
    assert args.log_dir == "some/logs"


def test_supplied_absolute_log_dir_is_passed_to_config(tmp_path):
    log = tmp_path / "logs"
    cfg = _cli_config("--symbol", "test", "--log-dir", str(log))
    assert cfg.log_dir == log
    assert cfg.log_dir.is_absolute()
    # Other paths are untouched by the new option.
    assert cfg.db_path == PROJECT_ROOT / "data/tsetmc_holdings.sqlite"
    assert cfg.output_dir == PROJECT_ROOT / "output"


def test_supplied_relative_log_dir_follows_working_directory_convention(tmp_path, monkeypatch):
    """BUG-003 policy, same as --db/--output-dir: an explicit relative
    path is used exactly as given, so the OS resolves it against the
    working directory -- it is never silently re-anchored to the root."""
    monkeypatch.chdir(tmp_path)
    cfg = _cli_config("--symbol", "test", "--log-dir", "rel-logs")
    assert cfg.log_dir == Path("rel-logs")
    assert not cfg.log_dir.is_absolute()
    assert (tmp_path / "rel-logs") != PROJECT_ROOT / "data/logs"


def test_omitting_log_dir_preserves_original_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = _cli_config("--symbol", "test")
    assert cfg.log_dir == PROJECT_ROOT / "data/logs"
    assert cfg.log_dir == Config().log_dir


def test_setup_logging_with_configured_log_dir_writes_pipeline_log(tmp_path):
    """End-to-end for the logging call main() makes: the configured
    directory is created, the file is pipeline.log, and content is
    appended on a second setup (FileHandler append semantics)."""
    log = tmp_path / "logs"
    logger = setup_logging(log, logging.INFO)
    try:
        logger.info("first line")
    finally:
        for h in list(logger.handlers):
            h.close()
    target = log / "pipeline.log"
    assert target.exists()
    assert "first line" in target.read_text(encoding="utf-8")
    logger2 = setup_logging(log, logging.INFO)
    try:
        logger2.info("second line")
    finally:
        for h in list(logger2.handlers):
            h.close()
    text = target.read_text(encoding="utf-8")
    assert "first line" in text and "second line" in text


def test_existing_logging_behavior_unchanged_when_option_omitted(tmp_path, monkeypatch):
    """The default configuration still points at the project log
    directory, and setup_logging still writes a file handler plus a
    stdout handler with the same format -- the option adds a route, it
    does not change the logging setup itself."""
    monkeypatch.chdir(tmp_path)
    cfg = _cli_config("--symbol", "test")
    assert cfg.log_dir == PROJECT_ROOT / "data/logs"
    # setup_logging with an explicit tmp dir (never the default) proves
    # the handler set is unchanged: one stream handler + one file handler.
    log = tmp_path / "logs"
    logger = setup_logging(log, logging.INFO)
    try:
        kinds = [type(h).__name__ for h in logger.handlers]
    finally:
        for h in list(logger.handlers):
            h.close()
    assert kinds == ["StreamHandler", "FileHandler"]
    assert (log / "pipeline.log").exists()
