"""Loopback operator tests. The switch, USB device and hotplug events are simulated."""
from contextlib import contextmanager, nullcontext, redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from ccl import desk, m1_live as m
import test_desk
from test_m1_live import Stand


class Bench(Stand):
    def __init__(self):
        super().__init__()
        self.cfg.update(board=m.EIGHT_TO_ONE, serials={"P6": "ALPHA"})
        self.calls = []
        self.paths = ["u/js320/ALPHA"]

    @contextmanager
    def driver(self):
        self.calls.append("driver")
        try:
            yield self
        finally:
            self.calls.append("finalize")

    @contextmanager
    def device_watch(self, on_add, on_remove):
        self.remove = on_remove
        for path in self.paths:
            on_add(path)
        try:
            yield
        finally:
            self.remove = None
            self.calls.append("unwatch")

    def device_paths(self):
        self.calls.append("enumerate")
        return self.paths

    @contextmanager
    def open(self, path, mode):
        self.calls.append((path, mode))
        try:
            yield
        finally:
            self.calls.append("close")

    def publish(self, ctrl, state, timeout=None):
        self.calls.append(("stream", state))
        super().publish(ctrl, state)


class TestVoltageSession(TestCase):
    serve = test_desk.Desktop.serve
    request = test_desk.Desktop.request
    save = test_desk.Desktop.save
    allow = {"consent": "voltage", "confirmed": True}

    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.b = Bench()
        self.enterContext(patch.object(m.js, "Driver", side_effect=self.b.driver))
        self.connect = self.enterContext(patch.object(m.wire, "connect", return_value=nullcontext(self.b)))
        self.enterContext(patch("tools.bench.switch_test.select")).select.return_value = ([], [], [])
        test_desk.example(self.base)
        self.server = self.serve(desk.Desk(self.base, "test"))
        self.s = self.request("/settings")
        self.cfg = test_desk.fixture("voltage", desk.fields(self.b.cfg, desk.BOARD))
        self.save(self.cfg)

    def batch(self, cycle, slots=(1,)):
        self.request("/start", dict(self.allow, cycle=cycle, slots=list(slots)))
        self.server.panel.worker.join(4)
        state = self.request("/state")
        self.assertFalse(state["busy"])
        path, = (self.base / "Results/m1").glob(f"M1-{cycle}-voltage-*/report.json")
        return state, json.loads(path.read_bytes())

    def test_explicit_prepare_is_local_authorized_and_outside_cycle(self):
        self.assertEqual(self.request("/state")["usb_state"], "idle")
        self.request("/prepare-usb", {}, 400)
        self.request("/prepare-usb", dict(self.allow, confirmed=False), 400)
        self.request("/prepare-usb", self.allow, 403, {"X-Panel": "old"})
        self.assertFalse(self.b.calls)
        initial = self.request("/prepare-usb", self.allow)
        self.assertEqual((initial["usb_state"], initial["nextCycle"]), ("ready", 1))
        self.assertFalse((self.base / "Results").exists())
        self.connect.assert_not_called()
        state, report = self.batch(1, (5, 1))
        self.assertTrue(report["usb_reused"])
        self.assertGreaterEqual(report["usb_preparation"]["usb_open_ms"], 0)
        self.assertEqual(state["run"]["slots"][0]["pulse_sets"], 3)
        self.assertEqual(state["run"]["slots"][0]["count"], 200000)
        self.assertEqual(state["run"]["slots"][0]["status"], "HOLD")
        self.assertEqual(self.request("/release-usb", self.allow)["usb_state"], "idle")
        self.assertEqual(self.b.calls[-4:], [("stream", 0), "close", "unwatch", "finalize"])

    def test_eight_slots_cold_then_five_warm_revalidate_every_batch(self):
        for n in range(1, 7):
            state, report = self.batch(n, range(8, 0, -1))
            self.assertFalse(report["errors"])
            self.assertEqual((state["usb_state"], report["usb_reused"]), ("ready", n > 1))
            for k in ("board_setup_ms", "usb_setup_ms", "usb_enumerate_ms", "before_scan_ms",
                      "scan_ms", "elapsed_ms", "usb_init_ms" if n == 1 else "usb_check_ms"):
                self.assertGreaterEqual(report[k], 0)
            self.assertEqual([e["target"] for e in report["events"]], [f"{i} {i} 0" for i in range(1, 9)])
            self.assertTrue(all(e["off_confirmed"] and e["idle"] == "STATUS IDLE 0 0 0" for e in report["events"]))
            self.assertTrue(all(p["count"] == 200000 for p in report["slots"].values()))
        self.assertEqual(self.connect.call_count, 6)
        self.assertEqual(self.b.calls.count("driver"), 1)
        self.assertEqual(self.b.calls.count(("u/js320/ALPHA", "restore")), 1)
        self.assertEqual(self.b.calls.count("enumerate"), 6)
        self.assertEqual(self.b.log.count("HELLO"), 6)
        self.assertEqual(self.b.log.count("OFF"), 48)
        self.assertEqual(self.b.log.count("unsubscribe"), 48)
        self.assertEqual(self.b.warmups, 1)
        self.request("/start", dict(self.allow, cycle=6, slots=[1]), 400)
        self.assertEqual(self.connect.call_count, 6)
        self.save(self.cfg)
        self.assertEqual(self.b.calls[-1], "finalize")

    def test_removed_even_if_same_serial_returns_no_select_or_stale_restore(self):
        self.request("/prepare-usb", self.allow)
        self.b.remove("u/js320/other")
        self.assertEqual(self.request("/state")["usb_state"], "ready")
        self.b.remove("u/js320/ALPHA")
        self.assertEqual(self.request("/state")["usb_state"], "removed")
        state, report = self.batch(1)
        self.assertEqual((state["usb_state"], self.b.log), ("idle", ["HELLO", "STATUS"]))
        self.assertTrue(report["errors"])
        self.assertNotIn(("stream", 0), self.b.calls)
        self.assertEqual(self.b.calls[-1], "finalize")

    def test_changed_device_or_disabled_stream_stops_before_select(self):
        self.request("/prepare-usb", self.allow)
        self.b.paths = ["u/js320/beta"]
        self.assertTrue(self.batch(1)[1]["errors"])
        self.b.paths = ["u/js320/ALPHA"]
        self.request("/prepare-usb", self.allow)
        self.b.active.clear()
        self.assertTrue(self.batch(2)[1]["errors"])
        self.assertEqual(self.b.log, ["HELLO", "STATUS"] * 2)
        self.assertEqual(self.b.calls.count("finalize"), 2)

    def test_failure_evicts_session_without_automatic_retry(self):
        self.b.fail = "gap"
        state, report = self.batch(1, (1, 2))
        self.assertEqual((state["usb_state"], self.b.log.count("OFF")), ("idle", 1))
        self.assertTrue(report["errors"])
        self.assertEqual(self.b.calls[-1], "finalize")
        self.b.fail = ""
        state, report = self.batch(2)
        self.assertFalse(report["usb_reused"])
        self.assertEqual(self.b.calls.count("driver"), 2)
        self.assertEqual(self.b.log.count("OFF"), 2)

    def test_busy_rejects_release_config_diagnosis_and_stop_releases(self):
        started, proceed = Event(), Event()
        subscribe = self.b.subscribe

        def delayed(*args, **kwargs):
            if not self.b.ready:
                return subscribe(*args, **kwargs)
            started.set()
            self.assertTrue(proceed.wait(3))
            return subscribe(*args, **kwargs)

        with patch.object(self.b, "subscribe", delayed):
            try:
                self.request("/start", dict(self.allow, cycle=1, slots=[1, 2]))
                self.assertTrue(started.wait(2))
                self.request("/release-usb", self.allow, 400)
                self.request("/prepare-usb", self.allow, 400)
                self.request("/configure", {}, 400)
                self.request("/diagnose", {}, 400)
                self.request("/stop", {"cycle": 1})
                self.assertNotIn("close", self.b.calls)
            finally:
                proceed.set()
            self.server.panel.worker.join(3)
        state = self.request("/state")
        self.assertEqual(state["usb_state"], "idle")
        self.assertTrue(state["run"]["error_count"])
        self.assertEqual(self.b.log.count("OFF"), 1)
        self.assertNotIn("SELECT 2 2 0", self.b.log)
        self.assertEqual(self.b.calls[-1], "finalize")

    def test_diagnostic_cannot_overlap_and_quit_preserves_preexisting_stream(self):
        self.b.active["u/js320/ALPHA/s/v/ctrl"] = 1
        self.request("/prepare-usb", self.allow)
        usb = dict(test_desk.fixture("usb", {"serials": {}}), measure=False)
        self.request("/diagnose", {"stamp": self.s["stamp"], "devices": {"usb": usb}})
        self.server.job.thread.join(4)
        self.assertEqual([v for v in self.b.calls if v in ("driver", "finalize")],
                         ["driver", "finalize", "driver", "finalize"])
        self.request("/prepare-usb", self.allow)
        self.request("/quit", {"confirmed": True})
        self.assertEqual(self.b.calls.count("finalize"), 3)
        self.assertNotIn(("stream", 0), self.b.calls)
        self.assertNotIn(("stream", 1), self.b.calls)

    def test_failed_preparation_releases_all_resources(self):
        with patch.object(self.b, "publish", side_effect=[TimeoutError("stream"), None]) as publish:
            self.request("/prepare-usb", self.allow, 400)
        self.assertEqual([call.args[1] for call in publish.call_args_list], [1, 0])
        self.assertEqual(self.b.calls[-3:], ["close", "unwatch", "finalize"])
        self.assertEqual(self.request("/state")["usb_state"], "idle")
        self.connect.assert_not_called()

    def test_failed_finalize_blocks_reopen_and_diagnostics_until_exit(self):
        @contextmanager
        def faulty():
            yield self.b
            raise RuntimeError("driver close failed")

        with patch.object(m.js, "Driver", side_effect=faulty) as driver:
            self.request("/prepare-usb", self.allow)
            self.request("/release-usb", self.allow, 400)
            self.assertEqual(self.request("/state")["usb_state"], "fault")
            for path in ("/prepare-usb", "/start", "/configure", "/diagnose"):
                error = self.request(path, dict(self.allow, cycle=1, slots=[1]), 400)
                self.assertIn("释放异常", error["error"])
            self.assertEqual(driver.call_count, 1)
            self.connect.assert_not_called()
            self.request("/quit", {"confirmed": True})
