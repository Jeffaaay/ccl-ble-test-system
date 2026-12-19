import json
import tempfile
import unittest
from pathlib import Path

from ccl.model import read_profile
from ccl.simulator import SimBench


class SettingsTest(unittest.TestCase):
    def test_refuse_inconsistent_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            for section, key, value in [
                ("station1", "ports", ["RF1." + str(i) for i in range(1, 9)]),
                ("station1", "js_serials", ["A", "A"]),
                ("station1", "retest", "RF1.1"),
                ("station1", "rf_timeout_ms", 0),
                ("station1", "retests", -1),
                ("station2", "channels", [1, 2, 3, 4, 5, 6, 7, 13]),
                ("station3", "ports", [1, 2, 3, 4, 5, 6, 7, 1]),
                ("limits", "correction_db", [0] * 7),
                ("limits", "battery_v", [4, 2]),
                ("limits", "resistance_lt_ohm", True),
                ("limits", "ble_dbm", [-20, float("inf")]),
            ]:
                with self.subTest(field=key):
                    config = read_profile()
                    config[section][key] = value
                    path.write_text(json.dumps(config), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        read_profile(path)

    def test_sim_board_is_off_after_failure(self):
        cfg = read_profile()
        bench = SimBench(111, cfg, "normal")
        cfg["station1"]["voltage_window_ms"] = bench.board.WATCHDOG_MS
        with self.assertRaises(TimeoutError):
            bench.pair((1, 5))
        self.assertEqual(bench.board.slots, ())
