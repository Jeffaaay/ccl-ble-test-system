"""One M1 slot, actual production parsers and sequencing, no hardware or network."""

from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import csv
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from ccl import m1_live as m1

if __package__:
    from .test_cmp180_live import FakeSocket, GOOD, MOD, PASS, POWER, TAG, payload
else:
    from test_cmp180_live import FakeSocket, GOOD, MOD, PASS, POWER, TAG, payload


class Selector(FakeSocket):
    """Only B6 is connected. Status tracks whether this path is enabled."""

    selected = False
    board = "2EN 0.1.1"
    target = "1 0 6"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def sendall(self, data):
        command = data.decode("ascii").removesuffix("\n")
        self.commands.append(command)
        if command == "HELLO":
            reply = "HELLO " + self.board
        elif command == "STATUS":
            reply = "STATUS READY " + self.target if self.selected else "STATUS IDLE 0 0 0"
        elif command == "SELECT " + self.target and not self.selected:
            self.selected = True
            reply = "READY " + self.target
        elif command == "OFF":
            self.selected = False
            reply = "OFF"
        else:
            raise AssertionError(command)
        self.pending.extend((reply + "\n").encode())


class VoltageDriver:
    path = "u/js320/DEMO-B"

    def __init__(self):
        self.writes = []
        self.receiver = None
        self.now = 42 << 30
        self.samples = np.full(200_000, 3.0, dtype=np.float32)
        for i in (10_000, 65_000, 145_000):
            self.samples[i:i + 900] -= .125
        self.index = 0

    def device_paths(self):
        return ["u/js320/UNRELATED", self.path]

    def open(self, path, mode):
        assert (path, mode) == (self.path, "restore")
        return nullcontext()

    def query(self, topic):
        assert topic == self.path + "/s/v/ctrl"
        return 0

    def publish(self, topic, value, timeout=None):
        assert topic == self.path + "/s/v/ctrl"
        self.writes.append(value)

    def emit(self, start, stop, utc):
        self.receiver(self.path + "/s/v/!data", {
            "field_id": m1.js.Field.VOLTAGE, "sample_rate": 2_000_000,
            "decimate_factor": 2, "sample_id": 4000 + 2 * start,
            "data": self.samples[start:stop], "utc": utc,
        })

    @contextmanager
    def subscribe(self, topic, mode, receiver, timeout):
        assert topic == self.path + "/s/v/!data" and mode == "pub" and timeout > 0
        if not self.writes:
            for i in range(2):
                receiver(topic, dict(field_id=m1.js.Field.VOLTAGE, utc=self.now + i, data=self.samples[:1],
                                     sample_id=i*2, sample_rate=2000000, decimate_factor=2))
            yield
            return
        self.receiver = receiver
        # A pre-READY fragment, if incorrectly accepted, breaks continuity.
        if len(self.writes) == 3:
            receiver(topic, dict(field_id=m1.js.Field.VOLTAGE, utc=0, data=self.samples[:50],
                                 sample_id=3900, sample_rate=2000000, decimate_factor=2))
        else:
            self.emit(900, 950, 0)
        self.origin = m1.m1_clock.now()
        try:
            yield
        finally:
            self.receiver = None

    def next_block(self):
        start, stop = self.index, min(self.index + 70_000, self.samples.size)
        self.now = self.origin + round(stop * (1 << 30) / 1_000_000)
        self.emit(start, stop, self.origin + round(start * (1 << 30) / 1_000_000))
        self.index = stop


class MeasuringSocket(FakeSocket):
    def __init__(self, board, usb, captures):
        super().__init__()
        self.board = board
        self.usb = usb
        self.captures = list(captures)

    def sendall(self, data):
        if data.startswith(b"ROUT:BLU:"):
            assert not self.board.selected
        if data == b"INIT:BLUetooth:MEAS:MEValuation\n":
            assert self.board.selected and self.usb.receiver is not None
            # Deliver voltage chunks during the three real RF measurement calls.
            self.usb.next_block()
        super().sendall(data)


class SlotSixIntegration(unittest.TestCase):
    def execute_slot(self, captures, *, eight_to_one=False):
        cfg = dict(board="2EN 0.1.1", switch_ip="192.0.2.1", cmp_ip="192.0.2.2",
                   rf_ports={"6": "RF2.6"}, attenuation_db={"6": 7.5},
                   serials={"B": "DEMO-B"}, reference_ma=14.5, resistance_max_ohm=10)
        board, usb = Selector(), VoltageDriver()
        if eight_to_one:
            board.board, board.target = "8TO1 0.1.0", "1 6 0"
            cfg.update(board=board.board, serials={"P6":"DEMO-B"})
        radio = MeasuringSocket(board, usb, captures)
        endpoints = {(cfg["switch_ip"], 5500): board, (cfg["cmp_ip"], 5025): radio}

        def dial(address, timeout):
            return endpoints.pop(address)

        def ready(readers, *_):
            return [s for s in readers if s.pending], [], []

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name)
        with (patch("socket.create_connection", side_effect=dial),
              patch("socket.socket", side_effect=AssertionError("unexpected real socket")),
              patch("select.select", side_effect=ready),
              patch.object(m1.js, "Driver", return_value=nullcontext(usb)),
              patch.object(m1.m1_clock, "now", side_effect=lambda: usb.now),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            code = m1.execute(cfg, "combined", [6], 17, out)
        self.assertFalse(endpoints)
        self.assertTrue(board.closed and radio.closed)
        self.assertFalse(board.selected)
        self.assertEqual(board.commands.count("OFF"), 1)
        self.assertEqual(usb.writes, [1, 0, 1, 0] if eight_to_one else [1, 0])
        self.assertIsNone(usb.receiver)
        self.assertIn('ROUT:BLU:MEAS:SPAT "RF2.6"', radio.commands)
        self.assertIn("CONFigure:BLUetooth:MEAS:RFSettings:EATTenuation 7.5", radio.commands)
        folder, = out.iterdir()
        report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(report["automatic_release"])
        with (folder / "summary.csv").open(encoding="utf-8-sig", newline="") as f:
            csv_row, = csv.DictReader(f)
        self.assertEqual((csv_row["cycle"], csv_row["slot"]), ("17", "6"))
        return code, report, folder, csv_row, board, radio, usb

    def test_selected_b6_to_csv_and_raw_trace(self):
        code, report, folder, row, board, _, usb = self.execute_slot([PASS] * 3)
        self.assertEqual((code, report["errors"]), (0, []))
        self.assertEqual(board.commands, ["HELLO", "STATUS", "SELECT 1 0 6", "STATUS", "OFF", "STATUS"])
        event, = report["events"]
        self.assertEqual((event["ready"], event["status"]), ("READY 1 0 6", "STATUS READY 1 0 6"))
        self.assertTrue(event["off_confirmed"])
        self.assertFalse(event["hardware_synchronized"])
        rf = event["rf"]
        self.assertEqual((rf["state"], rf["tag_id"]), ("RUN_PASS", TAG))
        self.assertEqual([c["channel"] for c in rf["channels"]], [37, 38, 39])
        for c in rf["channels"]:
            self.assertEqual((c["tag_id"], len(c["checks"])), (TAG, 5))
            self.assertEqual(c["raw"]["dpayload"], payload())
        part = report["slots"]["6"]
        self.assertEqual((part["status"], part["first"], part["count"]), ("OK", 4000, 200_000))
        self.assertGreaterEqual(part["first_utc"], event["ready_time64"])
        self.assertEqual(part["pulse"]["sets_valid"], 3)
        self.assertEqual(part["pulse"]["overall"], "PASS")
        self.assertEqual((row["status"], row["tag_id"], row["serial"], row["port"]),
                         ("OK", TAG, "DEMO-B", "RF2.6"))
        self.assertAlmostEqual(float(row["R_ohm"]), 125 / 14.5)
        samples = folder / part["waveform"]
        np.testing.assert_array_equal(np.load(samples, allow_pickle=False), usb.samples)
        self.assertTrue(samples.with_suffix(".svg").is_file())

    def test_one_channel_below_limit_is_ng_despite_good_voltage(self):
        _, report, _, row, _, _, _ = self.execute_slot([PASS, (POWER, MOD, payload()), PASS])
        event, = report["events"]
        self.assertTrue(event["off_confirmed"])
        self.assertEqual(event["rf"]["state"], "RUN_FAIL")
        self.assertEqual(report["slots"]["6"]["pulse"]["overall"], "PASS")
        self.assertEqual((row["tag_id"], row["status"]), (TAG, "NG"))
        self.assertEqual(set(report["slots"]["6"]["power_dbm"]), {"37","38","39"})
        self.assertIn("38", row["reason"])
        self.assertIn("38 频道功率偏低：实测 -24.00 dBm，允许 -17.00 至 -9.00 dBm，低于下限 7.00 dBm", row["reason"])

    def test_bad_rf_frame_aborts_without_reusing_following_reply(self):
        broken = (GOOD, MOD, '0,26,"00000000"')
        code, report, _, row, board, radio, _ = self.execute_slot([PASS, broken, PASS])
        self.assertNotEqual(code, 0)
        self.assertTrue(report["errors"])
        self.assertEqual(board.commands, ["HELLO", "STATUS", "SELECT 1 0 6", "OFF"])
        self.assertFalse(report["events"][0]["off_confirmed"])
        self.assertEqual(radio.captures, [PASS])
        self.assertEqual(report["rf_error"]["status"], "HOLD")
        self.assertEqual(report["rf_error"]["channels"][0]["tag_id"], TAG)
        self.assertIn(broken[2], report["rf_error"]["trace"][-1]["reply"])
        self.assertEqual((row["status"], row["tag_id"], row["R_ohm"]), ("HOLD", "", ""))
