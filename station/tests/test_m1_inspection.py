"""M1 line acquisition through the real SCPI, USB and switch parsers, using in-memory devices."""

from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
import csv
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from ccl import m1_inspection as line, m1_live
from ccl.field_results import field_history
from test_cmp180_live import FakeSocket, GOOD, MISS, MOD, POWER, TAG, payload
from test_m1_live import Stand


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


class Inspection(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results = Path(tmp.name) / "Results"
        order = [3, 4, 5, 6, 7, 8, 2, 1]
        self.config = dict(voltage_mode="baseline", order=order, v_min=3, v_max=3.07,
                           dbm_min=-12, dbm_max=-9.5, host="127.0.0.1", port=8765, verify_port=8766)
        self.board = Stand()
        self.cfg = self.board.cfg
        self.cfg.update(board=m1_live.EIGHT_TO_ONE, serials={"P6": "ALPHA"},
                        rf_ports={str(s): port for s, port in zip(order, line.PORTS)},
                        attenuation_db={str(s): s / 10 for s in order})
        self.panel = SimpleNamespace(root=results / "m1", results=results, cfg=self.cfg)
        self.stop = Event()
        self.radio = FakeSocket()
        self.radio.captures = [(GOOD, MOD, payload(f"{slot:012x}")) for slot in range(1, 9) for _ in range(3)]

    @contextmanager
    def instruments(self):
        def connect(address, timeout):
            if address == (self.cfg["cmp_ip"], 5025):
                return self.radio
            self.assertEqual(address, (self.cfg["switch_ip"], 5500))
            self.assertTrue((self.panel.results / "batches/M1-21/batch.json").is_file())
            return nullcontext(self.board)

        def ready(readers, *_):
            return [s for s in readers if getattr(s, "pending", None)], [], []

        with (patch("socket.create_connection", side_effect=connect) as dial,
              patch("socket.socket", side_effect=AssertionError("real socket")),
              patch("select.select", side_effect=ready),
              patch.object(m1_live.js, "Driver", return_value=nullcontext(self.board)) as usb,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            yield dial, usb

    def scan(self):
        with self.instruments():
            rows, name, elapsed = line.measure(self.panel, "start-1", 21, self.config, self.stop)
        self.assertGreaterEqual(elapsed, 0)
        self.assertEqual(len(rows), 8)
        self.folder = self.panel.root / name
        self.report = read(self.folder / "report.json")
        return rows

    def test_explicit_layout_and_limits_required(self):
        original = deepcopy(self.cfg)
        checked = line.validate(self.cfg, self.config)
        self.assertEqual(self.cfg, original)
        self.assertEqual(line.order_for(checked), self.config["order"])
        self.assertEqual(checked["limits"]["peak_power_dbm"], [-12, -9.5])
        self.assertEqual(checked["limits"]["nominal_power_dbm"], [-12, -9.5])
        for cfg in (dict(self.cfg, board="2EN 0.1.1"), dict(self.cfg, diagnostic_id_only=True),
                    dict(self.cfg, attenuation_db={"1": 0}), dict(self.cfg, attenuation_db=dict.fromkeys("12345678")),
                    dict(self.cfg, rf_ports=self.cfg["rf_ports"] | {"1": "RF2.4"}),
                    dict(self.cfg, rf_ports=self.cfg["rf_ports"] | {"4": "RF1.1"})):
            with self.assertRaises(ValueError):
                line.validate(cfg, self.config)
        for change in (dict(v_min=None), dict(dbm_max=float("nan")), dict(v_min=6), dict(voltage_mode=""),
                       dict(order=list(range(1, 9))), dict(order=self.config["order"][:-1] + [True])):
            with self.assertRaises(ValueError):
                line.validate(self.cfg, self.config | change)

    def test_line_ignores_device_utc(self):
        self.board.device_utc = None
        rows = self.scan()
        self.assertEqual(self.report["errors"], [])
        self.assertEqual([r["code"] for r in rows], [0, 0, 0, 0, 0, 1, 0, 0])
        self.assertTrue(all(p["first_utc"] is None for p in self.report["slots"].values()))

    def test_eight_routes_aggregate_voltage_and_archive(self):
        rows = self.scan()
        self.assertEqual(self.report["errors"], [])
        self.assertEqual([r["port"] for r in rows], line.PORTS)
        self.assertEqual([r["channel"] for r in rows], self.config["order"])
        self.assertEqual([r["code"] for r in rows], [0, 0, 0, 0, 0, 1, 0, 0])
        self.assertEqual(rows[5]["reason"], "电压偏高：实测 3.080 V，允许 3.000 至 3.070 V，高于上限 0.010 V")
        self.assertEqual(rows[0]["power_dbm"], {"37": -12, "38": -12, "39": -12})
        self.assertEqual(rows[0]["peak_power_dbm"]["39"], -9.5)
        # The three frequency readings of each channel travel with the slot result.
        for row in rows:
            self.assertEqual(row["freq_khz"], {ch: dict(accuracy=5.0, drift=2.0, offset=3.0) for ch in ("37", "38", "39")})
        self.assertAlmostEqual(rows[0]["volts"], 3.03, places=5)
        self.assertAlmostEqual(rows[0]["ohms"], 5, places=3)
        self.assertEqual(self.report["inspection"]["rows"], rows)
        self.assertEqual(self.report["inspection"]["trigger_id"], "start-1")
        self.assertEqual(self.report["inspection"]["settings"]["v_max"], 3.07)
        self.assertEqual(self.report["slots"]["8"]["status"], "NG")
        self.assertEqual(self.report["slots"]["8"]["logical_slot"], 6)
        self.assertEqual(read(self.folder / "handoff.json")["ng_mask"], 128)
        with (self.folder / "summary.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.DictReader(stream))[7]["status"], "NG")
        self.assertEqual(field_history(self.panel.results, 1)["runs"][0]["slots"][7]["status"], "NG")
        self.assertEqual(len(list(self.folder.glob("*.npy"))), 8)
        self.assertEqual(self.radio.commands.count("*CLS;*RST"), 1)
        self.assertEqual(self.radio.commands.count("INIT:BLUetooth:MEAS:MEValuation"), 24)
        self.assertEqual([c for c in self.radio.commands if c.startswith("ROUT:BLU:")],
                         [cmd for p in line.PORTS for cmd in (f'ROUT:BLU:MEAS:SPAT "{p}"', 'ROUT:BLU:MEAS:SPAT?')])
        self.assertEqual([e["rf"]["attenuation_db"] for e in self.report["events"]],
                         [s / 10 for s in self.config["order"]])
        self.assertEqual(self.board.log.count("OFF"), 8)
        self.assertEqual([c for c in self.board.log if c.startswith("SELECT")],
                         [f"SELECT {i} {s} 0" for i, s in enumerate(self.config["order"], 1)])
        with self.instruments() as (dial, usb), self.assertRaises(ValueError):
            line.measure(self.panel, "start-2", 21, self.config, self.stop)
        dial.assert_not_called()
        usb.assert_not_called()

    def test_temperature_diagnostic_cannot_pass_or_create_a_duplicate(self):
        # Different MAC and payload. A diagnostic ID alone never votes against a reliable ID.
        self.radio.captures[:3] = [("99" + GOOD[1:], MOD, payload("000000000002", mac="02000000FF11"))] * 3
        rows = self.scan()
        self.assertEqual((rows[0]["status"], rows[0]["tag_id"], rows[0]["power_dbm"]), ("HOLD", "", {}))
        self.assertNotIn("observed_ids", rows[0])
        self.assertIn("温度告警 99", rows[0]["reason"])
        self.assertEqual(rows[1]["status"], "PASS")
        self.assertEqual(self.radio.commands.count("INIT:BLUetooth:MEAS:MEValuation"), 24)

    def test_peak_frequency_missing_and_duplicate(self):
        self.cfg["manual_trigger_retries"] = 0
        self.radio.captures[0] = ("0,0,-12,-8,-65,3", MOD, payload("000000000001"))
        self.radio.captures[4] = (GOOD, MOD.replace(",5000,", ",160000,"), payload("000000000002"))
        self.radio.captures[6] = (POWER, MOD, payload("000000000003"))
        self.radio.captures[7] = MISS
        self.radio.captures[9:12] = self.radio.captures[12:15]
        rows = self.scan()
        self.assertEqual([r["code"] for r in rows[:5]], [1, 1, None, None, None])
        self.assertIn("峰值功率偏高：实测", rows[0]["reason"])
        self.assertIn("频率准确度", rows[1]["reason"])
        self.assertIn("三频道", rows[2]["reason"])
        self.assertIn("串读", rows[4]["reason"])
        self.assertEqual(self.report["slots"]["5"]["status"], "HOLD")

    def test_manual_trigger_retry_and_receive_settings_for_all_routes(self):
        self.config["manual"] = True
        self.radio.captures.insert(0, MISS)
        rows = self.scan()
        self.assertEqual([r["code"] for r in rows], [0, 0, 0, 0, 0, 1, 0, 0])
        self.assertEqual(rows[5]["reason"], "电压偏高：实测 3.080 V，允许 3.000 至 3.070 V，高于上限 0.010 V")
        for event in self.report["events"]:
            rf = event["rf"]
            slot = str(event["slots"][0])
            expected = dict(port=self.cfg["rf_ports"][slot], attenuation_db=self.cfg["attenuation_db"][slot],
                            threshold=-20, enpower=0, trigger_s=.4)
            self.assertEqual(rf["requested"], expected)
            self.assertEqual(rf["readback"], expected)
            self.assertEqual(rf["trigger_retries"], 1)
        history = self.report["events"][0]["rf"]["channels"][0]["history"]
        self.assertEqual([a["reliability"] for a in history], [6, 0])
        self.assertEqual(self.radio.commands.count("INIT:BLUetooth:MEAS:MEValuation"), 25)

    def test_manual_retry_exhausted_keeps_slot_on_hold(self):
        self.config["manual"] = True
        self.radio.captures[:1] = [MISS, MISS]
        rows = self.scan()
        rf = self.report["events"][0]["rf"]
        self.assertEqual([c["reliability"] for c in rf["channels"]], [6, 0, 0])
        self.assertEqual([c["attempts"] for c in rf["channels"]], [2, 1, 1])
        self.assertEqual([r["code"] for r in rows], [None, 0, 0, 0, 0, 1, 0, 0])

    def test_plc_keeps_original_stop_even_with_manual_retries_enabled(self):
        self.config["manual"] = False
        self.cfg["manual_trigger_retries"] = 2
        self.radio.captures[:3] = [MISS]
        rows = self.scan()
        rf = self.report["events"][0]["rf"]
        self.assertEqual((rf["trigger_s"], rf["trigger_retries"]), (.4, 0))
        self.assertEqual(rf["unmeasured_channels"], [38, 39])
        self.assertEqual([c["attempts"] for c in rf["channels"]], [1])
        self.assertEqual([r["code"] for r in rows], [None, 0, 0, 0, 0, 1, 0, 0])
        self.assertEqual(self.radio.commands.count("INIT:BLUetooth:MEAS:MEValuation"), 22)

    def test_first_scan_rejects_conflicting_id_before_stronger_retry(self):
        self.radio.captures.insert(2, (POWER, MOD, payload("AABBCCDDEE11")))
        rows = self.scan()
        self.assertEqual(rows[0]["status"], "HOLD")
        self.assertEqual(rows[1]["status"], "PASS")

    def test_voltage_modes_include_every_used_set(self):
        self.config.update(voltage_mode="minimum", v_min=2.90, v_max=3.05)
        rows = self.scan()
        self.assertEqual(rows[0]["status"], "PASS")
        self.assertAlmostEqual(rows[0]["volts"], 3.03 - .0725, places=5)
        part = self.report["slots"]["3"]
        part["pulse"]["pulses"][1]["v_sleep"] = 3.2
        row = dict(rows[0])
        line._decide(row, part, self.report["events"][0], self.report["config"],
                     dict(self.config, voltage_mode="sleep"))
        self.assertEqual((row["code"], row["volts"], len(row["voltages"])), (1, 3.2, 3))

    def test_incomplete_pulses_override_even_rf_ng(self):
        self.board.fail = "flat"
        self.radio.captures[0] = (POWER, MOD, payload("000000000001"))
        self.assertTrue(all(r["status"] == "HOLD" and r["code"] is None for r in self.scan()))
        self.assertEqual(read(self.folder / "handoff.json")["hold_mask"], 255)

    def test_resistance_failure(self):
        self.board.fail = "deep"
        rows = self.scan()
        self.assertTrue(all(r["code"] == 1 and r["ohms"] > 10 for r in rows))
        self.assertTrue(all(r["reason"].startswith("压降电阻偏高：实测 ") and "上限 10.00 Ω" in r["reason"] for r in rows))

    def test_no_release_on_bad_off_or_cancel(self):
        self.board.fail = "off"
        self.assertTrue(all(r["code"] is None for r in self.scan()))
        self.assertTrue(self.report["errors"])
        self.assertEqual(self.board.log.count("SELECT 1 3 0"), 1)
        self.stop.set()
        with self.instruments() as (dial, usb):
            rows, _, _ = line.measure(self.panel, "start-3", 22, self.config, self.stop)
        self.assertTrue(all(r["code"] is None for r in rows))
        dial.assert_not_called()
        usb.assert_not_called()

    def test_plc_wrong_cmp_route_cannot_print_or_return_a_product_code(self):
        self.config["manual"] = False
        self.radio.replies["ROUT:BLU:MEAS:SPAT?"] = b'"RF2.4"\n'
        rows = self.scan()
        self.assertTrue(all(r.get("requires_review") and r["code"] is None for r in rows))
        self.assertFalse(any(c.startswith("SELECT ") for c in self.board.log))
        self.assertIn("射频路径未确认", rows[0]["reason"])

    def test_confirmed_receive_settings_survive_selector_failure_before_init(self):
        self.board.fail = "slot"
        rows = self.scan()
        event, = self.report["events"]
        self.assertNotIn("rf", event)
        self.assertNotIn("INIT:BLUetooth:MEAS:MEValuation", self.radio.commands)
        self.assertTrue(all(row["status"] == "HOLD" for row in rows))
        expected = dict(port="RF1.1", attenuation_db=.3, enpower=0, threshold=-20, trigger_s=.4)
        self.assertEqual(event["rf_setup"], dict(requested=expected, readback=expected))

    def test_plc_incomplete_voltage_requires_confirmed_shutdown(self):
        self.config["manual"] = False
        self.board.fail = "gap"
        rows = self.scan()
        event, = self.report["events"]
        self.assertTrue(event["off_confirmed"])
        self.assertEqual(event["idle"], "STATUS IDLE 0 0 0")
        self.assertEqual(self.board.log.count("OFF"), 1)
        self.assertLess(self.board.log.index("OFF"), self.board.log.index("unsubscribe"))
        self.assertTrue(all("JS320" in r["reason"] and not r.get("requires_review") for r in rows))
        self.assertIn("acquisition_error", self.report)

    def test_plc_timeout_followed_by_bad_off_stays_blocked(self):
        self.config["manual"] = False
        self.board.fail = "off"
        with patch.object(m1_live.CMP180, "measure", side_effect=TimeoutError("RF timeout")):
            rows = self.scan()
        event, = self.report["events"]
        self.assertFalse(event["off_confirmed"])
        self.assertIn("ERR OFF", event["shutdown_error"])
        self.assertEqual(self.board.log.count("OFF"), 1)
        self.assertTrue(all(r["requires_review"] and "RF timeout" in r["reason"] for r in rows))

    def test_plc_board_reports_fault_after_timeout(self):
        self.config["manual"] = False
        send = self.board.sendall
        def fail_idle(data):
            send(data)
            if self.board.log[-2:] == ["OFF", "STATUS"]:
                self.board.reply = b"STATUS FAULT 0 0 0\n"
        with (patch.object(self.board, "sendall", side_effect=fail_idle),
              patch.object(m1_live.CMP180, "measure", side_effect=TimeoutError("RF timeout"))):
            rows = self.scan()
        event, = self.report["events"]
        self.assertTrue(event["off_confirmed"])
        self.assertIn("FAULT", event["shutdown_error"])
        self.assertTrue(all(r["requires_review"] and r["code"] is None for r in rows))

    def test_plc_storage_failures_are_not_acquisition_errors(self):
        self.config["manual"] = False
        with patch.object(m1_live.np, "save", side_effect=OSError("disk full")):
            rows = self.scan()
        self.assertIn("disk full", self.report["errors"][0])
        self.assertNotIn("acquisition_error", self.report)
        self.assertTrue(all(r["requires_review"] and r["code"] is None for r in rows))

    def test_ninth_port_identity_only_does_not_consume_a_batch(self):
        self.radio.captures = [(POWER, MOD, payload())] * 2 + [MISS]
        with self.instruments() as (dial, usb):
            tag, folder = line.verify_id(self.panel, "read-1", self.stop)
        self.assertEqual(tag, TAG)
        self.assertEqual(dial.call_count, 1)
        usb.assert_not_called()
        self.assertEqual([c for c in self.radio.commands if c.startswith("ROUT:BLU:")],
                         ['ROUT:BLU:MEAS:SPAT "RF2.4"', 'ROUT:BLU:MEAS:SPAT?'])
        report = read(self.panel.root / folder / "report.json")
        self.assertEqual((report["request_id"], report["rf"]["status"]), ("read-1", "NG"))
        self.assertFalse((self.panel.results / "batches").exists())
        self.assertFalse(field_history(self.panel.results, 1)["runs"])

    def test_ninth_port_temperature_diagnostic_does_not_confirm_identity(self):
        self.radio.captures = [(GOOD, MOD, payload()), ("99" + GOOD[1:], MOD, payload()), MISS]
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-temp", self.stop)
        self.assertFalse(tag)
        rf = read(self.panel.root / folder / "report.json")["rf"]
        self.assertEqual(rf["confirmed_count"], 0)
        self.assertEqual([c["tag_id"] for c in rf["channels"]], [TAG, "", ""])
        self.assertEqual(rf["channels"][1]["temperature_diagnostic"]["tag_id"], TAG)

    def test_ninth_port_no_consensus_rejected_with_record(self):
        self.radio.captures = [MISS, (GOOD, MOD, payload()), MISS]
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-2", self.stop)
        self.assertFalse(tag)
        self.assertTrue(read(self.panel.root / folder / "report.json")["errors"])

    def test_ninth_port_one_disagreeing_identity_is_not_a_missing_burst(self):
        # Two broadcasts of the other tag: its counter moved on between the capture and the retry.
        # (The very same 26 bytes twice on one channel would be old instrument data instead.)
        another = [(GOOD, MOD, payload("AABBCCDDEE11", counter=n)) for n in (1, 2)]
        self.radio.captures = [(GOOD, MOD, payload(TAG.upper()))] * 2 + another
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-3", self.stop)
        self.assertFalse(tag)
        report = read(self.panel.root / folder / "report.json")
        self.assertEqual(report["rf"]["tag_id"], TAG)
        self.assertIn("冲突", report["errors"][0])

    def test_ninth_port_comm_failure_retains_folder(self):
        self.radio.replies["*OPC?"] = b""
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-4", self.stop)
        self.assertFalse(tag)
        report = read(self.panel.root / folder / "report.json")
        self.assertIn("rf_error", report)
        self.assertTrue(report["errors"])

    def test_ninth_port_conflict_cannot_disappear_after_stronger_retry(self):
        good = (GOOD, MOD, payload())
        self.radio.captures = [good, good, (POWER, MOD, payload("AABBCCDDEE11")), good]
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-5", self.stop)
        self.assertFalse(tag)
        report = read(self.panel.root / folder / "report.json")
        self.assertEqual(report["rf"]["confirmed_count"], 3)
        self.assertIn("冲突", report["errors"][0])

    def test_cannot_overlap_first_and_ninth(self):
        with line._exclusive(), self.instruments() as (dial, usb):
            with self.assertRaises(ValueError):
                line.verify_id(self.panel, "read-3", self.stop)
            with self.assertRaises(ValueError):
                line.measure(self.panel, "test", 21, self.config, self.stop)
        dial.assert_not_called()
        usb.assert_not_called()
