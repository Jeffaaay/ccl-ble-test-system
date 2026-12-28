from unittest import TestCase

from pathlib import Path

from ccl import data_center, desk, limits, m1_inspection
from ccl.cmp180_analysis import judge


class Wording(TestCase):
    """A reject reason says which way, the reading, the allowed range and the distance."""

    def test_low_and_high_readings(self):
        self.assertEqual("内阻偏低：实测 1.00 mΩ，允许 2.00 ≤ R < 10.00 mΩ，低于下限 1.00 mΩ",
                         limits.outside("内阻", 1.0, 2.0, 10.0, "mΩ", open_high=True, symbol="R"))
        self.assertEqual("内阻偏高：实测 12.50 mΩ，允许 2.00 ≤ R < 10.00 mΩ，高于上限 2.50 mΩ",
                         limits.outside("内阻", 12.5, 2.0, 10.0, "mΩ", open_high=True, symbol="R"))
        self.assertEqual("电压偏低：实测 2.860 V，允许 3.000 至 3.300 V，低于下限 0.140 V",
                         limits.outside("电压", 2.86, 3.0, 3.3, "V", digits=3))
        self.assertEqual("压降电阻偏高：实测 13.79 Ω，上限 10.00 Ω，高出 3.79 Ω", limits.above("压降电阻", 13.7931, 10.0, "Ω"))

    def test_a_reading_at_the_open_limit_and_a_tiny_distance_are_not_shown_as_zero(self):
        self.assertIn("等于上限，上限本身不合格", limits.outside("内阻", 10.0, 2.0, 10.0, "mΩ", open_high=True))
        self.assertEqual("频偏低于下限：实测 -100.004 kHz，允许 -100.000 至 100.000 kHz，低于下限 0.004 kHz",
                         limits.outside("频偏", -100.004, -100.0, 100.0, "kHz", words=("低于下限", "高于上限")))
        self.assertIn("高出 0.0004 Ω", limits.above("压降电阻", 10.0004, 10.0, "Ω"))

    def test_short_form_for_a_slot_tile(self):
        long = "内阻偏低：实测 1.00 mΩ，允许 2.00 ≤ R < 10.00 mΩ，低于下限 1.00 mΩ；二维码重复"
        self.assertEqual("内阻偏低", limits.short(long))
        self.assertEqual("37 频道功率偏低", limits.short("37 频道功率偏低：实测 -24.00 dBm，允许 -17.00 至 -9.00 dBm，低于下限 7.00 dBm"))
        self.assertEqual("二维码重复", limits.short("二维码重复"))
        self.assertEqual("未取得同一标签的三频道完整读数", limits.short("未取得同一标签的三频道完整读数，频道 37 未触发（可靠性码 6）"))
        self.assertEqual(("", 16), (limits.short(None), len(limits.short("一" * 40))))

    def test_rf_readings_are_named_for_the_customer(self):
        reading = dict(nominal_power_dbm=-24.0, peak_power_dbm=-8.0, freq_drift_khz=0.0)
        judge(reading, dict(nominal_power_dbm=(-17.0, -9.0), peak_power_dbm=(-17.0, -9.0), freq_drift_khz=(-50.0, 50.0)))
        self.assertEqual("FAIL_SPEC", reading["outcome"])
        self.assertEqual("功率偏低：实测 -24.00 dBm，允许 -17.00 至 -9.00 dBm，低于下限 7.00 dBm；"
                         "峰值功率偏高：实测 -8.00 dBm，允许 -17.00 至 -9.00 dBm，高于上限 1.00 dBm", reading["reason"])

    def test_statistics_keep_their_groups_for_old_and_new_wording(self):
        cases = {
            (1, "压降电阻偏高：实测 13.79 Ω，上限 10.00 Ω，高出 3.79 Ω；电压偏低：实测 2.600 V，允许 2.900 至 3.300 V，低于下限 0.300 V"):
                ["压降电阻超限", "电压越限"],
            (1, "发射压降计算电阻超限，电压越限"): ["压降电阻超限", "电压越限"],
            (1, "37 频道功率偏低：实测 -24.00 dBm，允许 -17.00 至 -9.00 dBm，低于下限 7.00 dBm"): ["射频功率超限"],
            (1, "38 频道频偏高于上限：实测 120.00 kHz，允许 -100.00 至 100.00 kHz，高于上限 20.00 kHz"): ["射频频率超限"],
            (2, "内阻偏低：实测 1.00 mΩ，允许 2.00 ≤ R < 10.00 mΩ，低于下限 1.00 mΩ"): ["内阻越限"],
            (2, "电压偏高：实测 3.400 V，允许 3.000 至 3.300 V，高于上限 0.100 V；二维码重复"): ["二维码重复", "电压越限"],
            (2, "电压、内阻越限"): ["电压越限", "内阻越限"],
        }
        for (machine, reason), groups in cases.items():
            self.assertEqual(groups, data_center.reason_groups(machine, reason), reason)


class HomeNumbers(TestCase):
    def test_machine_2_separates_scanned_from_tested(self):
        counts = desk.Desk._counts(False, dict(total=13, passed=7, failed=1, hold=0, waiting=5, busy=0))
        self.assertEqual(dict(scanned=13, tested=8, passed=7, failed=1, hold=0, waiting=5, yield_pct=87.5), counts)
        busy = desk.Desk._counts(False, dict(total=16, passed=6, failed=1, hold=1, waiting=0, busy=8))
        self.assertEqual((16, 8, 8, 75.0), (busy["scanned"], busy["tested"], busy["waiting"], busy["yield_pct"]))

    def test_machine_1_has_no_scans_and_an_empty_day_has_no_yield(self):
        counts = desk.Desk._counts(True, dict(total=24, passed=23, failed=1, hold=0))
        self.assertEqual(dict(scanned=None, tested=24, passed=23, failed=1, hold=0, waiting=None, yield_pct=95.8), counts)
        self.assertIsNone(desk.Desk._counts(True, dict(total=0, passed=0, failed=0, hold=0))["yield_pct"])
        self.assertIsNone(desk.Desk._counts(True, None))

    def test_last_batch_carries_a_short_and_a_full_reason_for_pieces_not_accepted(self):
        full = "内阻偏高：实测 8.80 mΩ，允许 2.00 ≤ R < 8.00 mΩ，高于上限 0.80 mΩ"
        rows = [dict(slot=1, status="PASS", reason="电检合格"), dict(slot=2, status="FAIL", reason=full),
                dict(slot=3, status="HOLD", reason="无有效读数，请核查接触、极性和调零")]
        latest = desk.Desk._latest(dict(cycle=5, state="DONE", rows=rows))
        self.assertEqual([dict(slot=1, status="PASS", short="", reason=""), dict(slot=2, status="FAIL", short="内阻偏高", reason=full),
                          dict(slot=3, status="HOLD", short="无有效读数", reason="无有效读数，请核查接触、极性和调零")], latest["slots"])


class OneNumberEverywhere(TestCase):
    def test_table_and_reason_show_the_same_voltage(self):
        # Two readings above the limit: the table used to show 3.31 V while the reason said 3.40 V.
        volts, reason = m1_inspection.judged_voltage([3.31, 3.40, 3.25], 2.9, 3.3)
        self.assertEqual(3.40, volts)
        self.assertEqual("电压偏高：实测 3.400 V，允许 2.900 至 3.300 V，高于上限 0.100 V（3 组读数里 2 组超限，这是偏离最大的一组）", reason)
        self.assertEqual((2.5, True), (lambda v, r: (v, r.startswith("电压偏低：实测 2.500 V")))(*m1_inspection.judged_voltage([2.5, 3.4, 3.1], 2.9, 3.3)))
        self.assertEqual((3.08, "电压偏高：实测 3.080 V，允许 3.000 至 3.070 V，高于上限 0.010 V"), m1_inspection.judged_voltage([3.08], 3.0, 3.07))
        self.assertEqual((3.0, ""), m1_inspection.judged_voltage([3.1, 3.0, 3.2], 2.9, 3.3))

    def test_every_page_computes_the_yield_the_same_way(self):
        # Passed over tested, where a piece on hold counts as tested: 6 passed, 1 failed, 1 on hold is 75.0 %.
        self.assertEqual(75.0, desk.Desk._counts(True, dict(total=8, passed=6, failed=1, hold=1))["yield_pct"])
        pages = Path(desk.__file__).parent
        for name, formula in (("m1_line.html", "tested=data.passed+data.failed+data.hold"),
                              ("m2_line.html", "tested=data.passed+data.failed+data.hold"),
                              ("data.html", "const tested=passed+failed+(hold||0)")):
            text = (pages / name).read_text(encoding="utf8")
            self.assertIn(formula, text, name)
            self.assertNotIn("judged", text, name)
            self.assertNotIn("合格率", text, name)
