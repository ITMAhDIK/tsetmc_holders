import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector_daemon as daemon
import runtime_patch


class RuntimePatchTests(unittest.TestCase):
    def test_market_watch_only_is_uncached_and_patch_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "services" / "equities.py"
            target.parent.mkdir()
            target.write_text(
                'client.get(ep.market_watch(cfg), endpoint="market_watch", cache="ttl")\n'
                'client.get(url, endpoint="instrument_info", cache="ttl")\n',
                encoding="utf-8",
            )
            self.assertTrue(runtime_patch.apply(root))
            self.assertFalse(runtime_patch.apply(root))
            text = target.read_text(encoding="utf-8")
            self.assertIn('endpoint="market_watch", cache="none"', text)
            self.assertIn('endpoint="instrument_info", cache="ttl"', text)

    def test_patch_fails_closed_when_source_drifted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "services" / "equities.py"
            target.parent.mkdir()
            target.write_text("changed source", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                runtime_patch.apply(root)


class SupervisorTests(unittest.TestCase):
    def test_update_command_uses_incremental_equity_path(self):
        with patch.multiple(
            daemon,
            APP_DIR=Path("/app"),
            DB_PATH=Path("/srv/tloomberg/data/current-holdings.sqlite"),
            OUTPUT_DIR=Path("/data/output"),
            LOG_DIR=Path("/data/logs"),
            MARKET_MAPPING=Path("/app/equity_markets.json"),
            MIN_INTERVAL=0.3,
            PROXY=None,
            EXTRA_ARGS=[],
        ):
            cmd = daemon.build_update_command()
        self.assertIn("--download-equities", cmd)
        self.assertIn("--update", cmd)
        self.assertIn("/srv/tloomberg/data/current-holdings.sqlite", cmd)
        self.assertNotIn("--force-refresh", cmd)

    def test_discovery_then_update_persists_only_successful_discovery(self):
        calls = []
        def runner(command):
            calls.append(command)
            return 0
        with patch.multiple(
            daemon,
            DISCOVERY_SECONDS=3600,
            build_discovery_command=lambda: ["discover"],
            build_update_command=lambda: ["update"],
        ):
            state = daemon.run_cycle(state={"last_exchange_epoch": 10_000}, now=10_000, command_runner=runner)
        self.assertEqual(calls, [["discover"], ["update"]])
        self.assertEqual(state["last_discovery_epoch"], 10_000)
        self.assertEqual(state["last_update_exit_code"], 0)

    def test_failed_discovery_keeps_previous_timestamp_but_updates_existing_universe(self):
        calls = []
        def runner(command):
            calls.append(command)
            return 1 if command == ["discover"] else 0
        with patch.multiple(
            daemon,
            DISCOVERY_SECONDS=3600,
            build_discovery_command=lambda: ["discover"],
            build_update_command=lambda: ["update"],
        ):
            state = daemon.run_cycle(state={"last_discovery_epoch": 0, "last_exchange_epoch": 10_000}, now=10_000,
                                     command_runner=runner)
        self.assertEqual(calls, [["discover"], ["update"]])
        self.assertEqual(state["last_discovery_epoch"], 0)
        self.assertEqual(state["last_update_exit_code"], 0)

    def test_exchange_commands_use_the_same_source_db_and_explicit_market_day(self):
        with patch.multiple(
            daemon,
            DB_PATH=Path("/srv/tloomberg/data/source.sqlite"),
            LOG_DIR=Path("/data/logs"),
            PROXY="http://proxy:8080",
            EXTRA_ARGS=[],
            market_day=lambda: "2026-11-28",
        ):
            ime = daemon.build_commodity_update_command()
            energy = daemon.build_energy_update_command()
        for command, mode in ((ime, "--download-commodity-market"),
                              (energy, "--download-energy-market")):
            self.assertIn(mode, command)
            self.assertIn("/srv/tloomberg/data/source.sqlite", command)
            self.assertIn("--from-date", command)
            self.assertIn("2026-11-28", command)
            self.assertIn("--to-date", command)
            self.assertIn("http://proxy:8080", command)

    def test_exchange_collectors_run_on_schedule_and_persist_success(self):
        calls = []
        def runner(command):
            calls.append(command)
            return 0
        with patch.multiple(
            daemon,
            DISCOVERY_SECONDS=3600,
            EXCHANGE_INTERVAL_SECONDS=900,
            build_update_command=lambda: ["equities"],
            build_commodity_update_command=lambda day: ["ime", day],
            build_energy_update_command=lambda day: ["energy", day],
            market_day=lambda: "2026-11-28",
        ):
            state = daemon.run_cycle(
                state={"last_discovery_epoch": 10_000},
                now=10_100,
                command_runner=runner,
            )
        self.assertEqual(calls, [["equities"], ["ime", "2026-11-28"], ["energy", "2026-11-28"]])
        self.assertEqual(state["last_ime_exit_code"], 0)
        self.assertEqual(state["last_energy_exit_code"], 0)
        self.assertEqual(state["last_exchange_epoch"], 10_100)

    def test_failed_exchange_cycle_does_not_advance_schedule_and_is_retried(self):
        calls = []
        def runner(command):
            calls.append(command)
            return 1 if command[0] == "energy" else 0
        with patch.multiple(
            daemon,
            DISCOVERY_SECONDS=3600,
            EXCHANGE_INTERVAL_SECONDS=900,
            build_update_command=lambda: ["equities"],
            build_commodity_update_command=lambda day: ["ime", day],
            build_energy_update_command=lambda day: ["energy", day],
            market_day=lambda: "2026-11-28",
        ):
            state = daemon.run_cycle(
                state={"last_discovery_epoch": 10_000, "last_exchange_epoch": 0},
                now=10_100,
                command_runner=runner,
            )
        self.assertEqual(calls, [["equities"], ["ime", "2026-11-28"], ["energy", "2026-11-28"]])
        self.assertEqual(state["last_ime_exit_code"], 0)
        self.assertEqual(state["last_energy_exit_code"], 1)
        self.assertEqual(state["last_exchange_epoch"], 0)


if __name__ == "__main__":
    unittest.main()
