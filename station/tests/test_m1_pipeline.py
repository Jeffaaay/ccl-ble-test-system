"""Offline 8TO1 voltage pipeline checks with a simulated switch and JS320."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from ccl import m1_live as m
from test_m1_live import Stand


class TestVoltagePipeline(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.bench = Stand()
        self.bench.cfg.update(board=m.EIGHT_TO_ONE, serials={"P6": "ALPHA"})

    def measure(self, slots, mode="voltage"):
        folder = self.root / f"batch-{len(list(self.root.iterdir()))}"
        with (patch.object(m.socket, "create_connection", return_value=nullcontext(self.bench)),
              patch("tools.bench.switch_test.select.select", return_value=([], [], [])),
              patch.object(m.js, "Driver", return_value=nullcontext(self.bench)),
              patch.object(m, "CMP180", return_value=nullcontext(self.bench)),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            code = m.execute(self.bench.cfg, mode, list(slots), 9, self.root, folder=folder)
        report = json.loads((folder / "report.json").read_text(encoding="utf8"))
        return code, report, folder

    def test_overlap_one_worker_per_batch_and_slot_identity(self):
        drawing, second_selected = Event(), Event()
        draw_threads = set()
        send, render = self.bench.sendall, m.render_svg

        def sendall(data):
            send(data)
            if data == b"SELECT 2 2 0\n":
                self.assertTrue(drawing.wait(2))
                second_selected.set()

        def draw(*args):
            draw_threads.add(get_ident())
            if not drawing.is_set():
                drawing.set()
                self.assertTrue(second_selected.wait(2))
            return render(*args)

        with patch.object(self.bench, "sendall", sendall), patch.object(m, "render_svg", draw):
            code, report, folder = self.measure(range(8, 0, -1))
        self.assertEqual((code, report["errors"]), (0, []))
        self.assertTrue(second_selected.is_set())
        self.assertEqual(len(draw_threads), 1)
        self.assertNotIn(get_ident(), draw_threads)
        self.assertEqual(self.bench.log, ["HELLO", "STATUS"] + [
            cmd for s in range(1, 9)
            for cmd in (f"SELECT {s} {s} 0", "STATUS", "OFF", "unsubscribe", "STATUS")])
        for s, event in enumerate(report["events"], 1):
            self.assertTrue(event["off_confirmed"])
            self.assertEqual(event["idle"], "STATUS IDLE 0 0 0")
            for key in ("select", "subscribe", "wait", "status", "off", "idle", "npy",
                        "render", "svg_write", "analysis", "elapsed"):
                self.assertGreaterEqual(event[key + "_ms"], 0)
            part = report["slots"][str(s)]
            self.assertEqual((part["seq"], part["count"], part["status"]), (s, 200000, "HOLD"))
            self.assertEqual(part["first"], event["usb_clock"]["boundary_id"])
            self.assertAlmostEqual(part["pulse"]["r_avg_ohm"], 5, places=3)
            path = folder / part["waveform"]
            self.assertTrue(path.with_suffix(".svg").is_file())
            self.assertAlmostEqual(np.load(path, allow_pickle=False)[0], 3 + s / 100, places=5)

    def test_idle_mismatch_only_saves_diagnostics(self):
        send = self.bench.sendall

        def sendall(data):
            send(data)
            if self.bench.log[-3:] == ["OFF", "unsubscribe", "STATUS"]:
                self.bench.reply = b"STATUS FAULT 0 0 0\n"

        with patch.object(self.bench, "sendall", sendall), patch.object(m, "render_svg") as draw:
            code, report, folder = self.measure((3, 6))
        self.assertEqual(code, 1)
        draw.assert_not_called()
        event, = report["events"]
        self.assertTrue(event["off_confirmed"])
        self.assertNotIn("idle", event)
        self.assertIn("idle_ms", event)
        self.assertNotIn("waveform", report["slots"]["3"])
        self.assertTrue((folder / event["incomplete_usb"][0]["diagnostic_only"]).is_file())

    def test_capture_and_background_failures_are_both_reported(self):
        second_selected = Event()
        send = self.bench.sendall

        def sendall(data):
            if data == b"SELECT 2 6 0\n":
                self.bench.fail = "off"
                second_selected.set()
            send(data)

        def draw(*args):
            self.assertTrue(second_selected.wait(2))
            raise OSError("render failed")

        with patch.object(self.bench, "sendall", sendall), patch.object(m, "render_svg", draw):
            code, report, folder = self.measure((3, 6, 8))
        self.assertEqual(code, 1)
        self.assertIn("render failed", str(report["errors"]))
        self.assertIn("ERR OFF", str(report["errors"]))
        first, second = report["events"]
        self.assertIn("render failed", first["processing_error"])
        self.assertTrue((folder / report["slots"]["3"]["waveform"]).exists())
        self.assertTrue((folder / second["incomplete_usb"][0]["diagnostic_only"]).exists())
        self.assertFalse(second["off_confirmed"])
        self.assertTrue(all(p["status"] == "HOLD" for p in report["slots"].values()))

    def test_last_worker_error_cannot_be_silently_dropped(self):
        with patch.object(m.np, "save", side_effect=OSError("disk full")):
            code, report, folder = self.measure((5,))
        self.assertEqual(code, 1)
        self.assertIn("disk full", str(report["errors"]))
        self.assertIn("npy_ms", report["events"][0])
        self.assertNotIn("waveform", report["slots"]["5"])
        preview = json.loads((folder / "handoff.json").read_text(encoding="utf8"))
        self.assertEqual(preview["hold_mask"], 1 << 4)

    def test_writer_failure_during_next_capture_stops_after_safe_completion(self):
        second_selected, failed = Event(), Event()
        send, render, submit = self.bench.sendall, m.render_svg, m.ThreadPoolExecutor.submit

        def observe(pool, *args):
            future = submit(pool, *args)
            future.add_done_callback(lambda f: failed.set() if f.exception() else None)
            return future

        def sendall(data):
            send(data)
            if data == b"SELECT 2 6 0\n":
                second_selected.set()
                self.assertTrue(failed.wait(2))

        def draw(*args):
            if not failed.is_set():
                self.assertTrue(second_selected.wait(2))
                raise OSError("render failed")
            return render(*args)

        with (patch.object(self.bench, "sendall", sendall), patch.object(m, "render_svg", draw),
              patch.object(m.ThreadPoolExecutor, "submit", observe)):
            code, report, folder = self.measure((3, 6, 8))
        self.assertEqual(code, 1)
        self.assertIn("render failed", str(report["errors"]))
        self.assertEqual(self.bench.log.count("OFF"), 2)
        self.assertNotIn("SELECT 3 8 0", self.bench.log)
        self.assertEqual(report["events"][1]["idle"], "STATUS IDLE 0 0 0")
        self.assertTrue((folder / report["slots"]["6"]["waveform"]).is_file())
        self.assertTrue(all(p["status"] == "HOLD" for p in report["slots"].values()))

    def test_other_boards_and_modes_stay_serial(self):
        draw_threads = []
        render = m.render_svg

        def draw(*args):
            draw_threads.append(get_ident())
            return render(*args)

        with patch.object(m, "render_svg", draw):
            self.assertEqual(self.measure((1, 2), "combined")[0], 0)
            self.bench = Stand()
            self.assertEqual(self.measure((2, 5))[0], 0)
        self.assertEqual(draw_threads, [get_ident()] * 4)

    def test_disconnect_before_or_after_capture(self):
        for before in (True, False):
            with self.subTest(before=before):
                self.bench.log.clear()
                session = Mock(previous=dict(step=16, next_id=32))
                session.check_connected.side_effect = ([] if before else [None]) + [ConnectionError("USB lost")]
                report = dict(slots={s: dict(slot=s, status="HOLD") for s in (3, 6)},
                              mode="voltage", events=[], errors=[])
                with (patch("tools.bench.switch_test.select.select", return_value=([], [], [])),
                      self.assertRaisesRegex(ConnectionError, "USB lost")):
                    m.run_groups(m.Link(m.BoardSocket(self.bench)), self.bench, {"P6": "u/js320/ALPHA"},
                                 None, self.bench.cfg, report, self.root, usb_session=session)
                self.assertEqual(self.bench.log.count("OFF"), 0 if before else 1)
                self.assertNotIn("waveform", report["slots"][3])
                if not before:
                    entry, = report["events"][0]["incomplete_usb"]
                    self.assertTrue((self.root / entry["diagnostic_only"]).exists())
