"""Offline JS320 clock checks."""

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import sys
import time
from unittest import TestCase
from unittest.mock import patch

from ccl import m1_clock as clock


class TestClock(TestCase):
    def test_filetime_epoch_and_fractional_ticks(self):
        origin = datetime(1601, 1, 1, tzinfo=timezone.utc)
        epoch = datetime(2018, 1, 1, tzinfo=timezone.utc)
        base = (epoch - origin).days * 86400 * 10_000_000

        def read(pointer):
            stamp = ctypes.cast(pointer, ctypes.POINTER(wintypes.FILETIME)).contents
            stamp.dwHighDateTime = ticks >> 32
            stamp.dwLowDateTime = ticks & 0xffffffff

        with patch.object(clock, "_read", read):
            for offset, expected in ((0, 0), (1, 107), (5_000_000, 1 << 29),
                                     (10_000_000, 1 << 30), (3_000_000_000_000_001, (300_000_000 << 30) + 107)):
                with self.subTest(offset=offset):
                    ticks = base + offset
                    self.assertEqual(clock.now(), expected)

    def test_fallback(self):
        with patch.object(clock, "_read", None), patch.object(clock.js.time64, "now", return_value=123456):
            self.assertEqual(clock.now(), 123456)
        with patch.object(sys, "platform", "linux"):
            self.assertIsNone(clock._windows_clock())
        with patch.object(sys, "platform", "win32"), patch.object(ctypes, "WinDLL", create=True,
                                                                 side_effect=OSError("unavailable")):
            self.assertIsNone(clock._windows_clock())

    def test_host_utc(self):
        before = time.time()
        stamp = clock.now()
        after = time.time()
        self.assertIs(type(stamp), int)
        utc = clock.js.time64.as_timestamp(stamp)
        self.assertGreaterEqual(utc, before - 0.1)
        self.assertLessEqual(utc, after + 0.1)
        source = "GetSystemTimePreciseAsFileTime" if clock._read is not None else "pyjoulescope_driver.time64.now"
        self.assertEqual(clock.SOURCE, source)
