"""Local workbench HTTP and batch lifecycle tests with simulated instrument boundaries."""

from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from ccl import m23_live
from ccl.live_panel import LiveHandler, Panel
from ccl.m1_live import BOARD_VERSION
from ccl.web import FieldConsole


SCAN = b"".join(f"{10 if ch == 3 else 4:+.5E},+3.00000E+00,{ch:02d}\r\n".encode()
                for ch in reversed(range(1, 9)))
START = {"cycle": 11, "slots": [8, 3, 1], "confirmed": True}
HP_START = START | {"set_bus": True}
HP_COMMANDS = [b"*IDN?\n", b"FUNC?\n", b"TRIG:SOUR?\n", b"TRIG:SOUR BUS\n", b"TRIG:SOUR?\n", b"TRG\n"]
HP_READY = [TimeoutError, b"Hopetech,3561,V4.2.1\n", b"RV\n", b"MAN\n", b"BUS\n", TimeoutError]


class QuietLiveHandler(LiveHandler):
    def log_message(self, *args):
        pass


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.hp = self.enterContext(patch("ccl.m23_live.socket")).create_connection
        self.sock = self.hp.return_value.__enter__.return_value
        self.sock.recv.side_effect = [*HP_READY, SCAN[:19], SCAN[19:], b""]
        self.m1 = self.enterContext(patch("ccl.m1_live.execute"))
        self.cmw = self.enterContext(patch("ccl.cmw_live.measure"))
        self.cmw.side_effect = lambda profile, req, folder, timeout: {
            **req, "raw": "fixture", "status": "OK", "dbm": -13, "compensated": True,
        }
        settings = {
            "hp": dict(host="192.0.2.1", port=502, channels=list(range(1, 9)),
                       cells_per_slot=2, voltage=[2.8, 3.3], resistance_lt=10),
            "cmw": dict(ports=list(range(8, 0, -1)), power=[-20, -8], correction_db=[0] * 8),
        }
        (self.base / "stations.local.json").write_text(json.dumps(settings), encoding="utf-8")
        self.panel = Panel(self.base, 2)

    def cmw_config(self, channel="38"):
        profile = dict(enabled=True, host="192.0.2.2", port=9999, idn="Rohde&Schwarz,CMW100,TEST,4.0.0",
                       instance=1, channel=channel, field="nominal_power_dbm", trigger_s=.3,
                       routes={str(n): dict(connector=f"RF{n}C", converter="RX1", attenuation_db=1.5)
                               for n in range(1, 9)})
        (self.base / "cmw.local.json").write_text(json.dumps(profile), encoding="utf-8")

    def serve(self):
        server = self.enterContext(FieldConsole(self.panel.results, handler=QuietLiveHandler))
        server.panel = self.panel
        server.operation_lock = threading.Lock()
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        self.address = server.address
        self.headers = {"Origin": "http://" + self.address, "Content-Type": "application/json",
                        "X-Panel": self.request("/state")["token"]}

    def request(self, url, payload=None, status=200, headers=None):
        conn = HTTPConnection(self.address, timeout=3)
        try:
            if payload is None:
                conn.request("GET", url, headers=headers or {})
            else:
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                conn.request("POST", url, raw, headers=self.headers if headers is None else headers)
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, (url, data))
            return json.loads(data)
        finally:
            conn.close()

    def done(self):
        self.panel.worker.join(3)
        self.assertFalse(self.panel.worker.is_alive())
        state = self.panel.state()
        self.assertFalse(state["busy"])
        return state["run"]

    def assert_one_scan(self):
        self.hp.assert_called_once()
        self.assertEqual([c.args[0] for c in self.sock.sendall.call_args_list], HP_COMMANDS)

    def test_control_requires_local_host_origin_content_type_and_current_panel_token(self):
        self.serve()
        self.request("/state", status=403, headers={"Host": "other.invalid"})
        for change in ({"Host": "other.invalid"}, {"Origin": "http://other.invalid"},
                       {"Content-Type": "text/plain"}, {"X-Panel": Panel(self.base, 2).token}):
            with self.subTest(change=change):
                self.request("/start", START, 403, self.headers | change)
        for path in ("/start", "/stop", "/supplement"):
            self.request(path, START, 403, {})
        self.request("/simulate", START, 404)
        self.request("/start", b'{"cycle":1,"cycle":2}', 400)
        self.assertFalse(self.panel.results.exists())
        self.hp.assert_not_called()

    def test_invalid_inputs_do_not_consume_the_cycle_number(self):
        for change in (dict(cycle=True), dict(cycle=0), dict(cycle=2**31), dict(confirmed=1),
                       dict(slots=[]), dict(slots=[1, 1]), dict(slots=[False]), dict(slots=[9]),
                       dict(codes={"2": ["a", "b"]}), dict(codes={"1": ["a"]}),
                       dict(codes={"1": ["x"*257, "b"]}), dict(codes={"1": [" a", "b"]})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.panel.start(HP_START | change)
        self.assertFalse(self.panel.results.exists())
        self.hp.assert_not_called()
        self.panel.start(HP_START)
        self.assertEqual(self.done()["cycle"], START["cycle"])
        self.assert_one_scan()

    def test_hp_missing_bus_permission_does_not_reserve_or_connect(self):
        self.serve()
        for change in ({}, {"set_bus": False}, {"set_bus": 1}, {"set_bus": "true"}):
            with self.subTest(change=change):
                self.request("/start", START | change, 400)
        self.assertFalse(self.panel.results.exists())
        self.hp.assert_not_called()

    def test_hp_failed_bus_readback_and_early_frame_do_not_trigger(self):
        for cycle, replies in enumerate(([*HP_READY[:4], b"MAN\n"], [*HP_READY[:-1], SCAN]), 11):
            with self.subTest(cycle=cycle):
                self.sock.reset_mock()
                self.sock.recv.side_effect = replies
                self.panel.start(HP_START | {"cycle": cycle})
                run = self.done()
                self.assertTrue(run["error_count"])
                self.assertEqual([c.args[0] for c in self.sock.sendall.call_args_list], HP_COMMANDS[:-1])
                self.assertTrue(all(row["ohms"] is None for row in run["slots"]))

    def test_hp_disconnect_after_trigger_does_not_fetch_last_result(self):
        self.sock.recv.side_effect = [*HP_READY, b""]
        self.panel.start(HP_START)
        run = self.done()
        self.assert_one_scan()
        self.assertTrue(run["error_count"])
        self.assertTrue(all(row["ohms"] is None for row in run["slots"]))
        self.assertEqual({row["status"] for row in run["slots"]}, {"HOLD", "EMPTY"})
        self.assertIn("TRG", run["slots"][0]["reason"])
        self.assertIn("已发送 1 次 TRG", run["hp_status"])
        self.assertIn("收到 0 行", run["hp_status"])

    def test_hp_repeat_across_restart_retains_raw_but_does_not_display_stale_readings(self):
        self.panel.start(HP_START)
        self.assertEqual(self.done()["slots"][0]["volts"], 3)
        self.panel = Panel(self.base, 2)
        repeated = b"\n".join(reversed(SCAN.splitlines())) + b"\n"
        self.sock.recv.side_effect = [*HP_READY, repeated, b""]
        self.panel.start(HP_START | {"cycle": 12})
        run = self.done()
        self.assertEqual(run["cycle"], 12)
        self.assertTrue(run["error_count"])
        self.assertIn("重复", run["slots"][0]["reason"])
        self.assertIn("收到 8 行", run["hp_status"])
        self.assertIn("与上次重复", run["hp_status"])
        self.assertTrue(all(row["volts"] is None and row["ohms"] is None for row in run["slots"]))
        self.assertEqual({row["status"] for row in run["slots"]}, {"HOLD", "EMPTY"})
        raw, = self.panel.root.glob("M2-12-*/hp.raw")
        self.assertEqual(raw.read_bytes(), repeated)
        self.assertEqual([c.args[0] for c in self.sock.sendall.call_args_list], HP_COMMANDS * 2)

    def test_partial_codes_supplement_after_restart_and_local_history(self):
        self.panel.start(HP_START | {"codes": {"1": ["A", ""], "8": ["Y", "Z"]}})
        first = self.done()
        self.assertEqual([r["status"] for r in first["slots"] if r["status"] != "EMPTY"],
                         ["HOLD", "HOLD", "HOLD"])
        self.assertEqual(first["slots"][2]["electrical"], "HOLD")
        self.assertEqual(first["slots"][2]["ohms"], 10)
        self.panel = Panel(self.base, 2)
        self.serve()
        self.request("/start", HP_START, 400)
        self.request("/supplement", {"cycle": 12, "codes": {"3": ["C", "D"]}}, 400)
        self.request("/supplement", {"cycle": 11, "codes": {"2": ["C", "D"]}}, 400)
        self.request("/supplement", {"cycle": 11, "codes": {"1": ["", "Z"]}}, 400)
        self.request("/supplement", {"cycle": 11, "codes": {"1": ["", "B"]}})
        current = self.request("/supplement", {"cycle": 11, "codes": {"3": ["C", "D"]}})["run"]
        self.assertEqual(current["slots"][0]["cells"], ["A", "B"])
        self.assertEqual(current["slots"][2]["cells"], ["C", "D"])
        self.assertEqual(current["slots"][0]["status"], "HOLD")
        self.assertEqual(current["slots"][2]["status"], "HOLD")
        self.assertEqual(current["slots"][2]["electrical"], "HOLD")
        self.assertEqual(current["slots"][2]["ohms"], 10)
        self.assertTrue(current["supplemented"])
        self.assertEqual(self.request("/records?machine=2&cycle=11")["runs"], [current])
        self.assert_one_scan()

    def test_in_flight_cancel_and_duplicate_starts_do_not_retrigger(self):
        entered, release = threading.Event(), threading.Event()
        preflight = iter(HP_READY)

        def blocked(_):
            if not self.sock.sendall.called or self.sock.sendall.call_args.args[0] != b"TRG\n":
                data = next(preflight)
                if data is TimeoutError:
                    raise TimeoutError
                return data
            entered.set()
            if not release.wait(5):
                raise AssertionError("measurement not released")
            return SCAN

        self.sock.recv.side_effect = blocked
        self.serve()
        try:
            self.request("/start", HP_START)
            self.assertTrue(entered.wait(3))
            self.assertTrue(self.request("/state")["busy"])
            self.request("/start", HP_START, 400)
            self.request("/start", HP_START | {"cycle": 12}, 400)
            self.request("/supplement", {"cycle": 11, "codes": {"1": ["A", "B"]}}, 400)
            self.request("/stop", {"cycle": 12}, 400)
            self.assertFalse(self.panel.stop.is_set())
            self.request("/stop", {"cycle": 11})
        finally:
            release.set()
        run = self.done()
        self.assertTrue(run["error_count"])
        self.assertEqual({r["status"] for r in run["slots"]}, {"HOLD", "EMPTY"})
        self.request("/stop", {"cycle": 11}, 400)
        self.request("/start", HP_START, 400)
        self.assert_one_scan()

    def test_hp_duplicate_in_second_position_and_missing_code_hold(self):
        self.panel.start(HP_START | {"codes": {"1": ["A", "B"], "3": ["C", "B"]}})
        run = self.done()
        self.assertEqual([r["status"] for r in run["slots"] if r["status"] != "EMPTY"],
                         ["HOLD", "HOLD", "HOLD"])
        self.assertEqual([r["electrical"] for r in run["slots"] if r["status"] != "EMPTY"],
                         ["HOLD", "HOLD", "HOLD"])
        self.assertEqual([r["ohms"] for r in run["slots"] if r["status"] != "EMPTY"],
                         [4, 10, 4])
        for index in (0, 2):
            self.assertIn("编号重复", run["slots"][index]["reason"])

    def test_failed_worker_never_displays_a_previous_batch(self):
        self.panel.start(HP_START)
        self.assertIsNotNone(self.done())
        with patch.object(m23_live, "main", side_effect=OSError("offline")):
            self.panel.start(HP_START | {"cycle": 12})
            self.assertIsNone(self.done())
        self.assertEqual(self.panel.state()["cycle"], 12)
        with self.assertRaises(ValueError):
            self.panel.start(HP_START | {"cycle": 12})

    def test_thread_start_failure_releases_busy_but_preserves_reservation(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("no worker")):
            with self.assertRaisesRegex(ValueError, "无法启动"):
                self.panel.start(HP_START)
        state = self.panel.state()
        self.assertFalse(state["busy"])
        self.assertIsNone(state["run"])
        self.assertIsNone(self.panel.worker)
        self.assertIn("无法启动", state["message"])
        with self.assertRaisesRegex(ValueError, "批号已使用"):
            self.panel.start(HP_START)
        self.hp.assert_not_called()
        self.panel.start(HP_START | {"cycle": 12})
        self.assertEqual(self.done()["cycle"], 12)
        self.assert_one_scan()

    def test_cmw_uses_original_slots_and_requires_unique_codes(self):
        self.cmw_config()
        self.panel = Panel(self.base, 3)
        self.panel.start(START | {"slots": [8, 3, 6, 1], "codes": {"1": ["X"], "8": ["X"], "3": ["Y"]}})
        run = self.done()
        self.assertEqual([(r["slot"], r["port"], r["status"]) for r in run["slots"]],
                         [(1, 8, "HOLD"), (3, 6, "OK"), (6, 3, "HOLD"), (8, 1, "HOLD")])
        self.assertEqual(self.cmw.call_count, 4)
        with self.assertRaises(ValueError):
            self.panel.supplement({"cycle": 11, "codes": {"6": ["Z"]}})
        self.hp.assert_not_called()

    def test_cmw_modified_profile_rejected_before_reservation(self):
        self.cmw_config()
        self.panel = Panel(self.base, 3)
        self.cmw_config("39")
        with self.assertRaises(ValueError):
            self.panel.start(START)
        self.cmw.assert_not_called()
        self.assertFalse(self.panel.results.exists())

    def test_cmw_cannot_run_a_different_channel_after_confirmation(self):
        self.cmw_config()
        self.panel = Panel(self.base, 3)
        collect = m23_live.main

        def after_start(*args, **kwargs):
            self.cmw_config("39")
            return collect(*args, **kwargs)

        with patch.object(m23_live, "main", after_start):
            self.panel.start(START | {"slots": [1], "codes": {"1": ["A"]}})
            report = self.done()
        if self.cmw.called:
            self.assertEqual(self.cmw.call_args.args[0].channel, "38")
        else:
            self.assertTrue(report is None or report["error_count"])

    def test_original_m1_only_accepts_wired_group_and_forwards_sorted_selection(self):
        cfg = dict(board=BOARD_VERSION, switch_ip="192.0.2.3", serials={"A": "JS-A", "B": ""},
                   reference_ma=14.5, resistance_max_ohm=10)
        (self.base / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.panel = Panel(self.base, 1, "voltage")
        with self.assertRaises(ValueError):
            self.panel.start(START)
        self.m1.assert_not_called()
        self.m1.side_effect = OSError("offline")
        self.panel.start(START | {"slots": [3, 1]})
        self.assertIsNone(self.done())
        self.m1.assert_called_once()
        self.assertEqual(self.m1.call_args.args[1:4], ("voltage", [1, 3], 11))
        self.assertIs(self.m1.call_args.kwargs["stop"], self.panel.stop)
        self.hp.assert_not_called()
