"""USB-independent tests. All instrument operations use the fake below."""

import contextlib
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import numpy as np

if __package__:
    from . import js320_test as app
else:
    import js320_test as app


A, B = "u/js320/UNIT1", "u/js320/UNIT2"


def block(start=100, count=8192, volts=3., **kw):
    return dict(dict(field_id=2, sample_rate=1_000_000, decimate_factor=1,
                     sample_id=start, data=np.full(count, volts, dtype=np.float32)), **kw)


class FakeDriver:
    def __init__(self, paths=(B, A), active=(), fail=None, silent=False):
        self.paths, self.active = paths, active
        self.fail, self.silent = fail, silent
        self.callbacks, self.opened, self.writes = {}, set(), []

    def device_paths(self):
        return self.paths

    @contextlib.contextmanager
    def open(self, path, mode):
        assert mode == "restore" and path in self.paths
        self.opened.add(path)
        try:
            yield
        finally:
            self.opened.remove(path)

    def query(self, topic):
        assert topic.endswith("/s/v/ctrl")
        return int(topic.split("/s/")[0] in self.active)

    @contextlib.contextmanager
    def subscribe(self, topic, flags, fn):
        assert flags == "pub" and topic.endswith("/s/v/!data")
        self.callbacks[topic] = fn
        try:
            if topic.split("/s/")[0] in self.active:
                self.send(topic)
            yield
        finally:
            del self.callbacks[topic]

    def publish(self, ctrl, value):
        assert ctrl.endswith("/s/v/ctrl")
        self.writes.append((ctrl, value))
        if value and ctrl.startswith(self.fail or "none"):
            raise TimeoutError("write")
        if value and not self.silent:
            self.send(ctrl.replace("/ctrl", "/!data"))

    def send(self, topic):
        for i in range(0, app.COUNT, 8192):
            item = block(500 + i, volts=3. if topic.startswith(A) else 2.5)
            self.callbacks[topic](topic, item)
            item["data"][:] = -1  # the driver may reuse its memory


class Acquisition(unittest.TestCase):
    def test_filter_and_order(self):
        paths = ["u/js220/OLD", B, "u/&js320/BOOT", A]
        self.assertEqual([B, A], [w.path for w in app.select_devices(paths, ["unit2", "UNIT1"])])
        self.assertEqual([A], [w.path for w in app.select_devices(paths, ["UNIT1"])])

    def test_no_guessing(self):
        for paths, serials in [([], []), ([A], ["X"]), ([A, B], ["UNIT1", "unit1"]),
                               ([A, A], []), ([A, B, "u/js320/OTHER"], [])]:
            with self.subTest(paths=paths), self.assertRaises((RuntimeError, ValueError)):
                app.select_devices(paths, serials)

    def test_two_devices_and_cleanup(self):
        driver = FakeDriver()
        a, b = app.select_devices(driver.device_paths(), None)
        app.acquire(driver, [a, b])
        self.assertEqual((a.first, a.count), (500, app.COUNT))
        self.assertTrue(np.all(a.data == 3.) and np.all(b.data == 2.5))
        self.assertEqual(driver.writes, [(p + "/s/v/ctrl", state)
                                        for p, state in [(A, 1), (B, 1), (B, 0), (A, 0)]])
        self.assertFalse(driver.opened or driver.callbacks)

    def test_leave_running_stream_alone(self):
        driver = FakeDriver(active=(A,))
        app.acquire(driver, [app.Window(A)])
        self.assertFalse(driver.writes)

    def test_release_on_partial_start_and_timeout(self):
        for driver in (FakeDriver(fail=B), FakeDriver(silent=True)):
            with self.assertRaises(TimeoutError):
                app.acquire(driver, [app.Window(A), app.Window(B)], timeout=0.001)
            self.assertEqual([n for _, n in driver.writes], [1, 1, 0, 0])
            self.assertFalse(driver.opened or driver.callbacks)

    def test_discontinuities_are_not_spliced(self):
        for start, reason in [(8296, "缺少 4"), (8289, "回退 3")]:
            w = app.Window(A)
            w.receive(w.topic, block())
            w.receive(w.topic, block(start))
            w.receive(w.topic, block(8292, app.COUNT))
            with self.assertRaisesRegex(ValueError, reason):
                w.validate()

    def test_two_timebases_variable_blocks_and_last_slice(self):
        a, b = app.Window(A), app.Window(B)
        for w, step in [(a, 16), (b, 1)]:
            first = 2**54 + 123
            for offset in range(0, app.COUNT, 7027):
                w.receive(w.topic, block(np.uint64(first + step * offset), 7027,
                                         volts=offset, sample_rate=step * app.RATE,
                                         decimate_factor=np.int32(step)))
            w.validate()
            self.assertEqual((w.first, w.count, w.step), (first, app.COUNT, step))
            self.assertEqual(w.data[-1], ((app.COUNT - 1) // 7027) * 7027)

    def test_source_tick_errors(self):
        for delta, reason in [(16, "缺少 1"), (-32, "回退 2"), (1, "未对齐"), (-1, "未对齐")]:
            w = app.Window(A)
            for start in (13, 13 + 8192 * 16 + delta):
                w.receive(w.topic, block(start, sample_rate=16_000_000, decimate_factor=16))
            with self.assertRaisesRegex(ValueError, reason):
                w.validate()

    def test_changed_or_invalid_timebase(self):
        for rate, step in [(16_000_000, 16), (0, 0), (-app.RATE, -1), (app.RATE, True),
                           (app.RATE, 1.0), (16_000_001, 16), (16_000_000, 8)]:
            w = app.Window(A)
            w.receive(w.topic, block())
            w.receive(w.topic, block(8292, sample_rate=rate, decimate_factor=step))
            with self.assertRaises(ValueError):
                w.validate()

    def test_metadata_and_invalid_samples(self):
        for item in [block(field_id=1), block(sample_rate=500_000), block(decimate_factor=2),
                     block(count=0), block(count=app.COUNT, volts=np.nan),
                     block(count=app.COUNT, volts=np.inf)]:
            w = app.Window(A)
            w.receive(w.topic, item)
            with self.assertRaises(ValueError):
                w.validate()

    def test_zero_volts_is_valid_data(self):
        w = app.Window(A)
        w.receive(w.topic, block(count=app.COUNT, volts=0))
        w.validate()
        ET.fromstring(app.render_svg(w.serial, w.data, False))

    def test_result_contents_and_error_log(self):
        for paths in [(), (A, B)]:
            with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(StringIO()), \
                    patch.object(app.js, "Driver", return_value=contextlib.nullcontext(FakeDriver(paths))):
                self.assertEqual(app.main(["--output", temp]), 0 if paths else 1)
                path, = Path(temp).glob("*.zip")
                with ZipFile(path) as z:
                    self.assertIsNone(z.testzip())
                    summary = z.read("summary.txt").decode("utf-8-sig")
                    if not paths:
                        self.assertIn("失败", summary)
                        self.assertEqual(z.namelist(), ["summary.txt"])
                    else:
                        self.assertIn("采集完整", summary)
                        for serial in ["UNIT1", "UNIT2"]:
                            data = z.read(f"USB-{serial}.csv").splitlines()
                            self.assertEqual(len(data), app.COUNT + 1)
                            self.assertTrue(data[-1].startswith(b"199999,"))
                            ET.fromstring(z.read(f"USB-{serial}.svg"))

    def test_simulation_never_opens_usb(self):
        with patch.object(app.js, "Driver", side_effect=AssertionError) as drv, \
                tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(StringIO()):
            self.assertEqual(app.main(["--self-test", "--output", temp]), 0)
            drv.assert_not_called()
            path, = Path(temp).glob("*SIMULATED*.zip")
            with ZipFile(path) as z:
                self.assertIn("模拟", z.read("summary.txt").decode("utf-8-sig"))
                self.assertIn("编号步长  16", z.read("summary.txt").decode("utf-8-sig"))
                self.assertIn("模拟数据", z.read("SIMULATED-DEMO.svg").decode())


if __name__ == "__main__":
    unittest.main()
