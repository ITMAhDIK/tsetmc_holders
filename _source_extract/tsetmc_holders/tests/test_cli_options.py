"""CLI validation for bounded worker and central writer configuration."""
import pytest
from main import build_parser, main
from tests.test_download_gate import _mapping_file
import collectors.pipeline as pipeline_mod


def _base(tmp_path):
    return ["--db", str(tmp_path / "t.sqlite"), "--log-dir", str(tmp_path / "log"),
            "--equity-markets", str(_mapping_file(tmp_path))]


def test_worker_and_writer_limits_are_validated(tmp_path):
    base = _base(tmp_path)
    assert main(["--all", "--workers", "0", *base]) == 2
    assert main(["--all", "--workers", "33", *base]) == 2
    assert main(["--all", "--writer-queue", "0", *base]) == 2
    assert main(["--all", "--writer-batch-size", "0", *base]) == 2


def test_workers_above_one_are_accepted_by_parser():
    args = build_parser().parse_args(["--all", "--workers", "4", "--worker-queue", "12"])
    assert args.workers == 4
    assert args.worker_queue == 12


def test_shard_file_rejected(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--all", "--shard-file", str(tmp_path / "nope.json"), *_base(tmp_path)])
    assert exc.value.code == 2


def test_workers_one_runs_empty_all_path(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "list_all_instruments", lambda client, cfg: [])
    rc = main(["--all", "--workers", "1", *_base(tmp_path)])
    assert rc == 0
    parent_log = (tmp_path / "log" / "pipeline.log").read_text(encoding="utf-8")
    assert "Instruments to process: 0" in parent_log
