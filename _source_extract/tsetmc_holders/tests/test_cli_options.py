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


def test_exchange_collector_modes_parse_and_require_both_dates(tmp_path):
    args = build_parser().parse_args([
        "--download-commodity-market",
        "--from-date", "1404-01-01",
        "--to-date", "1404-01-02",
    ])
    assert args.download_commodity_market is True
    assert args.download_energy_market is False
    assert main([
        "--download-energy-market", "--db", str(tmp_path / "exchange.sqlite"),
        "--log-dir", str(tmp_path / "logs"),
    ]) == 2


def test_exchange_collector_flags_reject_incompatible_options():
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args([
            "--download-commodity-market", "--download-energy-market",
            "--from-date", "1404-01-01", "--to-date", "1404-01-02",
        ])
    assert exc.value.code == 2


def test_commodity_market_cli_dispatches_both_streams_by_default(tmp_path, monkeypatch):
    import main as main_module

    captured = {}

    class FakeExchangeClient:
        def close(self):
            captured["closed"] = True

    class FakeCommodityCollector:
        def __init__(self, repo, client):
            captured["repository"] = repo
            captured["client"] = client

        def collect_range(self, start, end, *, include_submarket, force):
            captured.update(start=start, end=end, include_submarket=include_submarket, force=force)
            return {"failed": [], "main_rows": 10, "submarket_rows": 2}

    monkeypatch.setattr(main_module, "ExchangeHTTPClient", FakeExchangeClient)
    monkeypatch.setattr(main_module, "CommodityMarketCollector", FakeCommodityCollector)
    rc = main([
        "--download-commodity-market", "--db", str(tmp_path / "source.sqlite"),
        "--log-dir", str(tmp_path / "logs"),
        "--from-date", "1404-01-01", "--to-date", "1404-01-02",
    ])
    assert rc == 0
    assert captured["start"].isoformat() == "2025-03-21"
    assert captured["end"].isoformat() == "2025-03-22"
    assert captured["include_submarket"] is True
    assert captured["force"] is False
    assert captured["closed"] is True


def test_energy_market_cli_dispatches_without_offers_when_requested(tmp_path, monkeypatch):
    import main as main_module

    captured = {}

    class FakeExchangeClient:
        def close(self):
            captured["closed"] = True

    class FakeEnergyCollector:
        def __init__(self, repo, client):
            pass

        def collect_range(self, start, end, *, force, include_offers):
            captured.update(start=start, end=end, force=force, include_offers=include_offers)
            return {"failed": [], "physical_rows": 5, "power_rows": 1}

    monkeypatch.setattr(main_module, "ExchangeHTTPClient", FakeExchangeClient)
    monkeypatch.setattr(main_module, "EnergyMarketCollector", FakeEnergyCollector)
    rc = main([
        "--download-energy-market", "--skip-energy-offers",
        "--db", str(tmp_path / "energy.sqlite"), "--log-dir", str(tmp_path / "logs"),
        "--from-date", "2025-03-21", "--to-date", "2025-03-22",
    ])
    assert rc == 0
    assert captured["include_offers"] is False
    assert captured["force"] is False
    assert captured["closed"] is True
