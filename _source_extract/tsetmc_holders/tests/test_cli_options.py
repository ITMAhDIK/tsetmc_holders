"""CLI validation after the parallel-download removal (2026-11-11).

--workers > 1 is rejected with a clear message (exit 2); --shard-file no
longer exists, so argparse rejects it (SystemExit 2); --workers 1 is
accepted and runs the sequential --all path with no worker spawning.
"""
import pytest

import collectors.pipeline as pipeline_mod
from main import main
from tests.test_download_gate import _mapping_file


def _base(tmp_path):
    return ["--db", str(tmp_path / "t.sqlite"), "--log-dir", str(tmp_path / "log"),
            "--equity-markets", str(_mapping_file(tmp_path))]


def test_workers_above_one_rejected(tmp_path):
    base = _base(tmp_path)
    assert main(["--all", "--workers", "2", *base]) == 2
    assert main(["--all", "--workers", "0", *base]) == 2
    assert main(["--symbol", "X", "--workers", "2", *base]) == 2


def test_shard_file_rejected(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--all", "--shard-file", str(tmp_path / "nope.json"), *_base(tmp_path)])
    assert exc.value.code == 2


def test_workers_one_runs_sequentially(tmp_path, monkeypatch):
    # The market-watch list is stubbed empty in the pipeline module's
    # namespace, so the run completes with no network.
    monkeypatch.setattr(pipeline_mod, "list_all_instruments", lambda client, cfg: [])
    rc = main(["--all", "--workers", "1", *_base(tmp_path)])
    assert rc == 0
    parent_log = (tmp_path / "log" / "pipeline.log").read_text(encoding="utf-8")
    assert "Parallel:" not in parent_log
    assert "Instruments to process: 0" in parent_log
