"""Regression tests for BUG-003: working-directory-dependent path resolution.

Before this fix, the default database, output, log and raw paths were bare
relative paths (``data/tsetmc_holdings.sqlite``, ``output``, ``data/logs``,
``data/raw``), so launching the application from another directory silently
created or used a second, empty database there.

Path policy under test (see config.py):

* The project root is the directory containing ``config.py``, resolved
  from ``__file__`` -- never the current working directory.
* Default paths are anchored to that root.
* Explicitly supplied paths are used exactly as given: absolute paths
  unchanged, relative paths keep their ordinary meaning (resolved against
  the working directory by the operating system).  Only defaults changed;
  an explicit relative path is never silently re-anchored to the root.

These tests never connect to the default database, never call
``setup_logging`` with the default log directory, and never run ``main()``,
so they cannot create the project database or any project log/output file.
All working-directory changes use ``monkeypatch.chdir`` into tmp_path
directories, and all real databases used here are tmp_path databases.
"""
from __future__ import annotations

import sys
from pathlib import Path

import config
from config import PROJECT_ROOT, Config
from main import build_parser, make_config


def _cli_config(*argv):
    return make_config(build_parser().parse_args(list(argv)))


# ------------------------------------------------------- 1. default from root
def test_default_database_resolves_to_project_root():
    assert PROJECT_ROOT == Path(config.__file__).resolve().parent
    assert PROJECT_ROOT.is_absolute()
    cfg = Config()
    assert cfg.db_path == PROJECT_ROOT / "data/tsetmc_holdings.sqlite"
    assert cfg.db_path.is_absolute()
    assert cfg.output_dir == PROJECT_ROOT / "output"
    assert cfg.log_dir == PROJECT_ROOT / "data/logs"
    assert cfg.raw_dir == PROJECT_ROOT / "data/raw"


# ------------------------------------------- 2+3. defaults from another CWD
def test_defaults_are_identical_from_another_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Config()
    assert cfg.db_path == PROJECT_ROOT / "data/tsetmc_holdings.sqlite"
    assert cfg.output_dir == PROJECT_ROOT / "output"
    assert cfg.log_dir == PROJECT_ROOT / "data/logs"
    assert cfg.raw_dir == PROJECT_ROOT / "data/raw"
    cli = _cli_config("--symbol", "test")
    assert cli.db_path == cfg.db_path
    assert cli.output_dir == cfg.output_dir
    assert cli.log_dir == cfg.log_dir
    assert cli.raw_dir == cfg.raw_dir


def test_default_log_and_output_paths_do_not_follow_the_working_directory(tmp_path, monkeypatch):
    alt_a, alt_b = tmp_path / "a", tmp_path / "b"
    alt_a.mkdir()
    alt_b.mkdir()
    monkeypatch.chdir(alt_a)
    first = (Config().log_dir, Config().output_dir, Config().raw_dir)
    monkeypatch.chdir(alt_b)
    second = (Config().log_dir, Config().output_dir, Config().raw_dir)
    assert first == second
    assert all(p.is_absolute() and tmp_path not in p.parents for p in first)


# ------------------------------------------------ 4. explicit absolute preserved
def test_explicit_absolute_paths_are_preserved(tmp_path):
    db, out = tmp_path / "custom.sqlite", tmp_path / "xl"
    cfg = Config(db_path=db, output_dir=out, log_dir=tmp_path / "log", raw_dir=tmp_path / "raw")
    assert cfg.db_path == db and cfg.output_dir == out
    cli = _cli_config("--symbol", "test", "--db", str(db), "--output-dir", str(out))
    assert cli.db_path == db and cli.output_dir == out


# --------------------------------------- 5. explicit relative: documented rule
def test_explicit_relative_paths_keep_their_working_directory_meaning(tmp_path, monkeypatch):
    """Documented policy: an explicit relative path is NOT re-anchored to
    the project root.  It stays relative, so the operating system resolves
    it against the working directory, exactly as before BUG-003.  This test
    pins that decision so a future change cannot silently alter it."""
    monkeypatch.chdir(tmp_path)
    cfg = Config(db_path=Path("rel.sqlite"), output_dir=Path("rel-out"))
    assert cfg.db_path == Path("rel.sqlite") and not cfg.db_path.is_absolute()
    assert cfg.output_dir == Path("rel-out") and not cfg.output_dir.is_absolute()
    cli = _cli_config("--symbol", "test", "--db", "rel.sqlite", "--output-dir", "rel-out")
    assert cli.db_path == Path("rel.sqlite")
    assert cli.output_dir == Path("rel-out")
    # The working-directory interpretation is what the OS would do with it:
    assert (tmp_path / "rel.sqlite") != PROJECT_ROOT / "data/tsetmc_holdings.sqlite"


# -------------------------------------- 6. no second database in the alt CWD
def test_no_second_database_is_created_in_an_alternate_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _cli_config("--symbol", "test")  # defaults only: must not touch the filesystem
    Config()
    assert list(tmp_path.rglob("*.sqlite")) == []
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "output").exists()


# --------------------------- 7. missing intended DB: no silent fallback
def test_missing_database_is_not_replaced_by_an_unrelated_database(tmp_path, monkeypatch):
    # A decoy database sitting in the alternate working directory must not
    # become the database just because the process started there.
    decoy = tmp_path / "tsetmc_holdings.sqlite"
    decoy.write_bytes(b"decoy")
    monkeypatch.chdir(tmp_path)
    cfg = _cli_config("--symbol", "test")
    assert cfg.db_path == PROJECT_ROOT / "data/tsetmc_holdings.sqlite"
    assert cfg.db_path != decoy
    assert tmp_path not in cfg.db_path.parents
    # Merely resolving the default path creates nothing, at either location.
    assert list(tmp_path.rglob("*.sqlite")) == [decoy]


# ---------------------------------- 8. CLI / export path compatibility
def test_cli_and_export_path_construction_compatibility(tmp_path):
    # The existing export test passes explicit absolute --db/--output-dir;
    # that path must survive unchanged, and the default export path must
    # be built under the anchored output directory, as main.py builds it.
    db, out = tmp_path / "t.sqlite", tmp_path / "xl"
    cli = _cli_config("--symbol", "test", "--export-only", "--db", str(db), "--output-dir", str(out))
    assert cli.db_path == db and cli.output_dir == out
    assert out / "test_123.xlsx" == Path(cli.output_dir) / "test_123.xlsx"
    default_cli = _cli_config("--symbol", "test")
    assert Path(default_cli.output_dir) / "test_123.xlsx" == PROJECT_ROOT / "output" / "test_123.xlsx"


# ------------------------------------------------- tools: same policy
def test_inspect_cache_default_database_is_project_root_anchored(tmp_path, monkeypatch, capsys):
    """tools/inspect_cache.py must look at the project database, not at a
    database in the working directory, and must not create one when it is
    missing (it checks existence before connecting)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "inspect_cache", Path(config.__file__).resolve().parent / "tools" / "inspect_cache.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["inspect_cache.py", "123"])
    assert mod.main() == 1
    printed = capsys.readouterr().out
    assert str(PROJECT_ROOT / "data/tsetmc_holdings.sqlite") in printed
    assert list(tmp_path.rglob("*.sqlite")) == []
    # An explicitly supplied (missing) database is reported as given.
    monkeypatch.setattr(sys, "argv", ["inspect_cache.py", "123", "--db", str(tmp_path / "other.sqlite")])
    assert mod.main() == 1
    assert str(tmp_path / "other.sqlite") in capsys.readouterr().out
    assert not (tmp_path / "other.sqlite").exists()
