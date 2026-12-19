import math
import unittest

from ccl.meters import judge_battery, judge_power, parse_scan


class ScanTests(unittest.TestCase):
    first = b"+01.0062E-3,+3.98002E+0,01"
    second = b"+00.9952E-3,+3.99151E+0,02"

    def test_manual_examples_reversed_channel_order(self):
        raw = self.second + b"\r\n" + self.first + b"\n+019.930E-3,+0.00002E+0,24"
        self.assertEqual(parse_scan(raw, {1, 2, 24}), {
            1: (3.98002, .0010062),
            2: (3.99151, .0009952),
            24: (.00002, .01993),
        })

    def test_positive_space_negative_voltage_and_bounds(self):
        raw = b" 021.92E-3,-03.9876E+0,08\n 031.000E+0, 20.0000E+0,12\r\n"
        self.assertEqual(parse_scan(raw, {8, 12}), {8: (-3.9876, .02192), 12: (20., 31.)})

    def test_simulated_eight_channels(self):
        raw = b"".join(f"{n:+.5E},{3:+.5E},{n:02d}\r\n".encode() for n in range(1, 9))
        self.assertEqual(parse_scan(raw, set(range(1, 9))), {n: (3., n) for n in range(1, 9)})

    def test_any_invalid_channel_rejects_scan(self):
        for raw, expected in [
            (self.first, set()), (self.first, {True}), (self.first, {1, 2}),
            (self.first[:-2] + b"00", {0}), (self.first[:-2] + b"25", {25}),
            (self.first + b"\n" + self.second, {1}),
            (self.first + b"\n" + self.first, {1}),
        ]:
            with self.subTest(raw=raw, expected=expected), self.assertRaises(ValueError):
                parse_scan(raw, expected)

    def test_broken_rv_records(self):
        for raw in [
            None, self.first.decode(), b"", self.first[:-1], self.first[:-3],
            self.first + b"\n\n", b"\n" + self.first, self.first + b"\r", self.first + b",02",
            self.first.replace(b"+3.98002E+0", b"nan"), self.first.replace(b"E-3", b"E-"),
            self.first.replace(b"01.", b"0_1."), self.first.replace(b"+", b"\xff"),
            b"+031.001E+0,+03.1000E+0,01", b"+003.000E+0,-20.0001E+0,01",
        ]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_scan(raw, {1})

    def test_status_codes_in_either_field_reject_whole_batch(self):
        for code, reason in [
            ("1000.00E+6", "过量程"), ("1000.00E+7", "测量失败"),
            ("10.0000E+8", "过量程"), ("10.0000E+9", "测量失败"),
            ("100.000E+7", "过量程"), ("100.000E+8", "测量失败"),
        ]:
            for sign in ("+", "-", " "):
                for field in (0, 1):
                    fields = self.second.split(b",")
                    fields[field] = (sign + code).encode()
                    raw = self.first + b"\n" + b",".join(fields)
                    with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, reason):
                        parse_scan(raw, {1, 2})


class JudgmentTests(unittest.TestCase):
    def test_battery_boundaries(self):
        for v, r, status in [
            (2.8, 9.999, "OK"), (3.3, 4, "OK"), (3, 10, "NG"), (3, 11, "NG"),
            (2.79, 4, "NG"), (3.31, 4, "NG"), (-3., 4, "NG"), (3., -.1, "HOLD"),
            (3., 32, "HOLD"), (21., 4, "HOLD"),
        ]:
            with self.subTest(v=v, r=r):
                self.assertEqual(judge_battery(v, r, 2.8, 3.3, 10), status)

    def test_invalid_limits(self):
        for limits in [(3., 3., 10), (4., 3., 10), (2., 4., 0), (2., 4., 32)]:
            self.assertEqual(judge_battery(3., 4., *limits), "HOLD")
        for limits in [(-9., -10.), (-10., -10.)]:
            self.assertEqual(judge_power(-10., 0., *limits), ("HOLD", 0.))

    def test_power_signed_correction_once_and_inclusive_limits(self):
        for power, offset, result in [
            (-22., 2., ("OK", -20.)), (-9., 1., ("OK", -8.)), (-6., -2., ("OK", -8.)),
            (-15., 0., ("OK", -15.)), (-22.1, 2., ("NG", -20.1)), (-7., 0., ("NG", -7.)),
        ]:
            with self.subTest(power=power, offset=offset):
                self.assertEqual(judge_power(power, offset, -20., -8.), result)

    def test_invalid_numeric_inputs_hold_and_never_return_nan(self):
        for func, args, held in [
            (judge_battery, [3., 4., 2.8, 3.3, 10], "HOLD"),
            (judge_power, [-12., 1., -20., -8.], ("HOLD", 0.)),
        ]:
            for index in range(len(args)):
                for bad in [math.nan, math.inf, -math.inf, True, None, "3.0", 10**400]:
                    values = args.copy()
                    values[index] = bad
                    with self.subTest(func=func.__name__, index=index, bad=bad):
                        self.assertEqual(func(*values), held)
        self.assertEqual(judge_power(1e308, 1e308, -20., -8.), ("HOLD", 0.))


if __name__ == "__main__":
    unittest.main()
