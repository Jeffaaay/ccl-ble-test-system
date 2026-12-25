"""Offline cold-start, timestamp and slot isolation checks for one JS320."""
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
from ccl import m1_live as live
from test_m1_live import Stand


NOW = 300_000_000 << 30
LIMIT = 10 * live.js.time64.MILLISECOND


def block(offset, value=-5.0, count=16):
    return dict(utc=NOW + offset, field_id=live.js.Field.VOLTAGE, sample_rate=16000000,
                decimate_factor=16, sample_id=0, data=np.full(count, value, np.float32))


class ColdStream(Stand):
    def __init__(self):
        super().__init__()
        self.cfg.update(board=live.EIGHT_TO_ONE, serials={"P6": "ALPHA"})
        self.probe = None
        self.offsets = (LIMIT + 1, -1, 0, 1)

    def device_watch(self, added, removed):
        return nullcontext()

    @contextmanager
    def subscribe(self, topic, flags, cb, timeout):
        if self.ready:
            self.log.append("capture")
            with super().subscribe(topic, flags, cb, timeout):
                yield
            return
        self.log.append("probe")
        def probe(offset):
            data = block(0)
            data["sample_id"] = self.sample_id
            self.sample_id += getattr(self, "increment", 256)
            if offset is None:
                del data["utc"]
            else:
                data["utc"] = NOW + offset
            cb(topic, data)
        self.sample_id = 0
        self.probe = probe
        try:
            yield
        finally:
            self.probe = None
            self.log.append("unprobe")

    def publish(self, ctrl, state, timeout=None):
        super().publish(ctrl, state)
        self.log.append("start" if state else "stop")
        if state and self.probe:
            for offset in self.offsets:
                self.probe(offset)


class TestWarmup(TestCase):
    def setUp(self):
        self.bench = ColdStream()
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(live.m1_clock, "now", return_value=NOW))
        self.enterContext(patch.object(live.socket, "create_connection", return_value=nullcontext(self.bench)))
        self.enterContext(patch("tools.bench.switch_test.select.select", return_value=([], [], [])))
        self.driver = self.enterContext(patch.object(live.js, "Driver", return_value=nullcontext(self.bench)))
        self.enterContext(patch.object(live, "CMP180", side_effect=AssertionError("unexpected RF")))

    def batch(self, cycle, session=None, expected=0):
        folder = self.out / str(cycle)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            code = live.execute(self.bench.cfg, "voltage", [1], cycle, self.out, folder=folder,
                                usb_session=session)
        report = json.loads((folder / "report.json").read_bytes())
        self.assertEqual(code, expected, report["errors"])
        return report

    def test_cold_subscribe_before_stream_then_two_good_blocks_before_select(self):
        report = self.batch(1)
        self.assertEqual(self.bench.log[:9], ["HELLO", "STATUS", "probe", "start", "unprobe", "stop",
                                              "SELECT 1 1 0", "start", "capture"])
        self.assertEqual(self.bench.log[-1], "stop")
        warm = report["usb_warmup"]
        self.assertEqual((warm["blocks"], warm["stable"]), (2, True))
        event, = report["events"]
        self.assertEqual(event["usb_clock"]["discarded"], 1)
        self.assertTrue(event["off_confirmed"])
        self.assertEqual(event["idle"], "STATUS IDLE 0 0 0")
        row = report["slots"]["1"]
        samples = np.load(self.out / "1" / row["waveform"], allow_pickle=False)
        self.assertEqual(samples.shape, (200000,))
        self.assertTrue(np.all(samples > 2.9))
        self.assertEqual(row["first_utc"], event["ready_time64"])

    def test_wall_clock_ignored_even_for_field_offset_or_missing_utc(self):
        field = round(2024.13059 * (1 << 30))
        for cycle, offset in enumerate((field, -field, None, 0), 1):
            with self.subTest(offset=offset):
                self.bench.offsets = (offset, offset)
                self.bench.device_utc = None if offset is None else NOW + offset
                report = self.batch(cycle)
                part = report["slots"]["1"]
                self.assertEqual(part["count"], 200000)
                self.assertEqual(part["first_utc"], self.bench.device_utc)
                self.assertEqual(part["first"], report["events"][0]["usb_clock"]["boundary_id"])
                if offset is None:
                    self.assertIsNone(part["last_utc"])
                else:
                    self.assertAlmostEqual(report["usb_warmup"]["last_delta_ms"], offset*1000/(1<<30), 3)

    def test_missing_repeated_or_discontinuous_blocks_never_select(self):
        for cycle, (offsets, increment) in enumerate([((),256), ((0,),256), ((0,1),0), ((0,1),272)], 1):
            with self.subTest(increment=increment), patch.object(live, "WARMUP_S", .02):
                self.bench.log.clear()
                self.bench.offsets = offsets
                self.bench.increment = increment
                report = self.batch(cycle, expected=1)
                self.assertEqual(report["events"], [])
                self.assertEqual(self.bench.log, ["HELLO", "STATUS", "probe", "start", "unprobe", "stop"])
                self.assertEqual(report["usb_warmup"]["blocks"], len(offsets))
                self.assertIn("未收到连续" if offsets else "未收到数据", report["errors"][0])
                self.assertFalse(any(self.bench.active.values()))

    def test_replayed_previous_or_discontinuous_transition_fails(self):
        for start, second in [(0,256), (256,256), (256,528)]:
            window = live.RoutedWindow("u/js320/ALPHA", dict(step=16, next_id=256))
            window.receive(window.topic, dict(block(0), sample_id=start))
            window.receive(window.topic, dict(block(0, count=200000), sample_id=second))
            with self.assertRaises(ValueError):
                window.validate()
            self.assertEqual(window.count, 0)

    def test_restart_failure_closes_board(self):
        publish = self.bench.publish
        def fail_restart(ctrl, state, timeout=None):
            if self.bench.ready and state:
                raise TimeoutError("stream restart")
            publish(ctrl, state)
        with patch.object(self.bench, "publish", fail_restart):
            report = self.batch(1, expected=1)
        self.assertIn("OFF", self.bench.log)
        self.assertNotIn("capture", self.bench.log)
        self.assertIn("stream restart", report["errors"][0])

    def test_reused_stream_only_warms_once(self):
        session = live.VoltageSession()
        self.addCleanup(session.close)
        first = self.batch(1, session)
        second = self.batch(2, session)
        self.assertFalse(first["usb_reused"])
        self.assertTrue(first["usb_warmup"]["stable"])
        self.assertTrue(second["usb_reused"])
        self.assertNotIn("usb_warmup", second)
        self.assertEqual(self.bench.log.count("probe"), 1)
        self.assertEqual(self.bench.log.count("start"), 3)
        self.assertEqual(self.bench.log.count("capture"), 2)
        self.assertEqual(self.bench.log.count("stop"), 2)
        self.driver.assert_called_once()
        session.close()
        self.assertEqual(self.bench.log.count("stop"), 3)
