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

    def test_database_path_has_no_market_sqlite_fallback(self):
        self.assertEqual(daemon.DB_PATH, Path("/__missing_source_db__"))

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
            state = daemon.run_cycle(state={}, now=10_000, command_runner=runner)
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
            state = daemon.run_cycle(state={"last_discovery_epoch": 0}, now=10_000,
                                     command_runner=runner)
        self.assertEqual(calls, [["discover"], ["update"]])
        self.assertEqual(state["last_discovery_epoch"], 0)
        self.assertEqual(state["last_update_exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
