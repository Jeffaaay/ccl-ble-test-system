import json
import unittest

import numpy as np

from ccl.pulse_analysis import analyze_voltage


def trace(depths=(0.125, 0.125, 0.125), dtype=np.float32):
    v = np.full(max(200_000, 50_000 * len(depths)), 3.0, dtype=dtype)
    for i, depth in enumerate(depths):
        start = 10_000 + 50_000 * i
        v[start:start + 900] -= depth
    return v


class VoltageAnalysis(unittest.TestCase):
    def test_default_and_per_set_values(self):
        result = analyze_voltage(trace())
        self.assertEqual(("ok", "PASS"), (result["status"], result["overall"]))
        self.assertEqual((14.5, 10.0), (result["assumed_current_ma"], result["fail_threshold_ohm"]))
        self.assertEqual((0.2, 3, 3), (result["capture_s"], result["sets_valid"], result["n_pulses_used"]))
        self.assertAlmostEqual(125 / 14.5, result["r_avg_ohm"])
        for p in result["pulses"]:
            self.assertEqual((3.0, 2.875, 3.0), (p["v_sleep"], p["v_min"], p["v_after"]))
            self.assertEqual("full_set", p["vmin_window"])
            self.assertAlmostEqual(125, p["dv_mv"])
        json.dumps(result, allow_nan=False)

    def test_last_burst_and_per_set_sleep_reference(self):
        v = trace(())
        for start in (10_000, 60_000, 110_000):
            v[start-6500:start] = 3.001
            v[start:start+300] = 2.8125
            v[start+300:start+400] = v[start+700:start+800] = 2.98
            v[start+400:start+700] = 2.84375
            v[start+800:start+1100] = 2.875
        result = analyze_voltage(v)
        self.assertEqual((3.0, 3), (result["baseline_v"], result["sets_valid"]))
        for p in result["pulses"]:
            self.assertEqual((3, "last_burst", 2.875), (p["n_bursts"], p["vmin_window"], p["v_min"]))
            self.assertAlmostEqual(3.001, p["v_sleep"], places=6)
            self.assertAlmostEqual(126, p["dv_mv"], places=3)

    def test_average_inclusive_limit_and_configurable_current(self):
        at_limit = analyze_voltage(trace(), assumed_current_ma=12.5)
        self.assertEqual((10.0, "PASS"), (at_limit["r_avg_ohm"], at_limit["overall"]))
        self.assertEqual("FAIL", analyze_voltage(trace(), assumed_current_ma=12)["overall"])
        self.assertEqual("FAIL", analyze_voltage(trace(), fail_threshold_ohm=8)["overall"])
        result = analyze_voltage(trace((0.0625, 0.0625, 0.25)))
        self.assertFalse(result["pulses"][-1]["passed"])
        self.assertEqual("PASS", result["overall"])

    def test_roundoff_at_limits_and_just_outside(self):
        for dtype, excess_v in ((np.float32, 3e-7), (np.float64, 1e-9)):
            for sleep in (3.0, 3.1):
                for extra_drop, recovery, status, verdict in (
                    (0., 0., "ok", "PASS"),
                    (0., 0.005, "ok", "PASS"),
                    (excess_v, 0.005, "ok", "FAIL"),
                    (0., 0.005 + excess_v, "insufficient_pulses", None),
                ):
                    with self.subTest(dtype=dtype, sleep=sleep, drop=extra_drop, recovery=recovery):
                        v = np.full(200_000, sleep, dtype=dtype)
                        for t in (18_000, 80_000, 142_000):
                            v[t:t+1000] -= 0.145 + extra_drop
                            v[t+1000:t+4000] += recovery
                        result = analyze_voltage(v)
                        self.assertEqual((status, verdict), (result["status"], result["overall"]))
                        if verdict:
                            self.assertEqual([verdict == "PASS"] * 3, [p["passed"] for p in result["pulses"]])

    def test_only_first_ten_valid_groups_enter_the_average(self):
        v = trace((0.0625,) * 10 + (0.25,))
        v[34000:34008] -= 0.25
        r = analyze_voltage(v)
        self.assertEqual((12, 11, 10), (r["sets_found"], r["sets_valid"], r["n_pulses_used"]))
        self.assertAlmostEqual(62.5 / 14.5, r["r_avg_ohm"])
        self.assertEqual(3, analyze_voltage(v, capture_max_sets=3)["n_pulses_used"])
        self.assertEqual("insufficient_pulses", analyze_voltage(trace(), pulse_sets_required=4)["status"])

    def test_invalid_duration_shallow_and_unrecovered_excluded(self):
        v = trace(())
        v[10_000:10_050] -= 0.125
        v[25_000:57_000] -= 0.125
        v[80_000:81_000] -= 0.0035
        v[110_000:111_000] -= 0.125
        v[111_000:115_000] += 0.012
        r = analyze_voltage(v)
        self.assertEqual("insufficient_pulses", r["status"])
        self.assertEqual([["duration"], ["duration"], ["depth"], ["recovery"]],
                         [p["failed_checks"] for p in r["rejected"]])
        self.assertIsNone(r["overall"])

    def test_edges_never_count_toward_three(self):
        v = np.roll(trace((0.125, 0.125)), 20_000)
        v[:500] -= 0.125
        v[-500:] -= 0.125
        r = analyze_voltage(v)
        self.assertEqual((4, 2, 2), (r["sets_found"], r["edge_incomplete"], r["sets_valid"]))
        self.assertEqual("insufficient_pulses", r["status"])
        self.assertIsNone(r["r_avg_ohm"])
        self.assertIsNone(r["overall"])

    def test_zero_voltage_and_noise_are_not_valid_pulses(self):
        noise = np.repeat([2.985, 3.015] * 100, 1000)
        noise[10_000:11_000] -= 0.040
        for v in (np.zeros(200000), noise):
            r = analyze_voltage(v)
            self.assertEqual("no_pulses", r["status"])
            self.assertIsNone(r["overall"])
            self.assertIsNone(r["r_avg_ohm"])

    def test_invalid_traces_and_config_are_json_safe_errors(self):
        v = trace()
        for bad in ([], None, v[:9], np.array([v, v]), np.ma.masked_less(v, 2.9),
                    v.astype(complex), np.r_[v, np.nan], np.r_[v, np.inf]):
            self.check_error(analyze_voltage(bad))
        for option in (dict(fs=16_000_000), dict(fs=0), dict(assumed_current_ma=True),
                       dict(assumed_current_ma=0), dict(fail_threshold_ohm=np.inf),
                       dict(fail_threshold_ohm=-1), dict(pulse_sets_required=2),
                       dict(capture_max_sets=11), dict(pulse_sets_required=3.5),
                       dict(capture_max_sets=3, pulse_sets_required=4)):
            with self.subTest(option=option):
                self.check_error(analyze_voltage(v, **option))

    def check_error(self, r):
        self.assertEqual("error", r["status"])
        self.assertIsNone(r["overall"])
        self.assertIsNone(r["r_avg_ohm"])
        self.assertTrue(r["detail"])
        json.dumps(r, allow_nan=False)
