"""Offline fixtures only. Every socket and instrument program launch is intercepted."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ccl.m23_live import main


def rv(ch):
    return f"{10 if ch == 3 else 4:+.5E},{3+ch/100:+.5E},{ch:02d}\r\n".encode()


HP = b"".join(rv(n) for n in range(8, 0, -1))
HP_LIMITS = ["--voltage", "2.8", "3.3", "--resistance-lt", "10"]
HP_TCP = ["--host", "192.0.2.1", "--port", "502", "--confirm-scpi"]
RF = ["--channel", "37", "--field", "demo_avg", "--power", "-20", "-8", "--correction-db"]


def cmw(slot, **overrides):
    info = dict(cycle=17, slot=slot, port=slot, status="OK", field="demo_avg",
                channel="37", raw="fixture -16", dbm=-16, compensated=False)
    info.update(overrides)
    return info


class BenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.out = self.path / "out"
        self.tcp = self.enterContext(patch("ccl.m23_live.socket.create_connection"))
        self.sock = self.tcp.return_value.__enter__.return_value
        self.process = self.enterContext(patch("ccl.m23_live.subprocess.run"))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def file(self, name, data):
        path = self.path / name
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        return str(path)

    def qr(self, codes, cycle=17):
        return ["--qr-file", self.file("qr.json", dict(cycle=cycle, slots=codes))]

    def invoke(self, device, *args):
        before = set(self.out.glob("*"))
        self.exit = main([device, "--cycle", "17", "--out", str(self.out), *args])
        self.folder, = set(self.out.glob("*")) - before
        self.report = json.loads((self.folder / "report.json").read_text(encoding="utf8"))
        self.mark = json.loads((self.folder / "handoff.json").read_text(encoding="utf8"))
        self.assertTrue(self.mark["preview_only"])
        self.assertEqual(self.report["source"], self.mark["source"])
        return self.report["slots"]

    def test_explicit_scpi_and_valid_mapping_required_before_connection(self):
        for args in [HP_TCP[:-1], HP_TCP + ["--channels", "1,2,3,4,4,6,7,8"],
                     HP_TCP + ["--channels", "1,2,3,4,5,6,7,13"], HP_TCP + ["--timeout", "nan"],
                     HP_TCP + ["--replay", "capture"], HP_TCP + ["--voltage", "2.8", "3.3"]]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                main(["hp", "--cycle", "17", *args])
        self.tcp.assert_not_called()

    def test_hp_tcp_fragments_order_by_channel_and_boundary(self):
        self.sock.recv.side_effect = [TimeoutError, HP[:7], HP[7:-1], HP[-1:], TimeoutError]
        rows = self.invoke("hp", *HP_TCP, "--channels", "3,2,1,4,5,6,7,8", *HP_LIMITS)
        self.sock.sendall.assert_called_once_with(b"TRG\n")
        self.assertEqual(self.report["source"], "HP_TCP")
        self.assertEqual(self.exit, 0)
        self.assertEqual((self.folder / "hp.raw").read_bytes(), HP)
        self.assertEqual(rows[0]["values"]["channel"], 3)
        self.assertEqual(rows[0]["values"]["volts"], 3.03)
        self.assertEqual(self.mark["would_mark"], [1])
        self.assertEqual(self.mark["ng_mask"], 1)
        self.assertEqual(len(self.report["chunks"]), 3)

    def test_pretrigger_data_never_sent_a_command(self):
        self.sock.recv.side_effect = [HP]
        self.invoke("hp", *HP_TCP)
        self.sock.sendall.assert_not_called()
        self.assertEqual(self.mark["hold_mask"], 255)
        self.assertEqual((self.folder / "pretrigger.raw").read_bytes(), HP)

    def test_partial_and_extra_responses_cannot_pass(self):
        for chunks in [[HP[:-1], TimeoutError], [HP[:70], ConnectionResetError],
                       [HP, rv(9), TimeoutError], [HP, rv(1), b""]]:
            with self.subTest(chunks=chunks):
                self.sock.recv.side_effect = [TimeoutError, *chunks]
                self.invoke("hp", *HP_TCP, *HP_LIMITS)
                self.assertEqual(self.mark["hold_mask"], 255)
                self.assertTrue(self.report["errors"])
                self.assertTrue((self.folder / "hp.raw").read_bytes())

    def test_replay_collects_multiple_errors_and_preserves_known_values(self):
        bad = HP.replace(rv(1), rv(2)).replace(rv(6), b"+10.0000E+8,+3.0000E+0,06\n")
        rows = self.invoke("hp", "--replay", self.file("hp.raw", bad), *HP_LIMITS)
        self.tcp.assert_not_called()
        self.assertEqual(self.report["source"], "REPLAY")
        for msg in ("重复", "过量程", "缺少"):
            self.assertIn(msg, str(self.report["errors"]))
        self.assertEqual(rows[2]["values"]["ohms"], 10.)
        self.assertEqual(self.mark["hold_mask"], 255)
        self.assertEqual(self.mark["would_mark"], [])

    def test_replay_preserves_truncated_live_status(self):
        for raw in [HP[:-1], HP[:-2], HP + b"\r\n", HP + b"partial"]:
            with self.subTest(raw=raw):
                self.invoke("hp", "--replay", self.file("partial.raw", raw), *HP_LIMITS)
                self.assertEqual(self.mark["hold_mask"], 255)
                self.assertTrue(self.report["errors"])
                self.assertEqual((self.folder / "hp.raw").read_bytes(), raw)

    def test_capture_without_limits_and_empty_slot(self):
        source = self.file("hp.raw", HP)
        self.invoke("hp", "--replay", source)
        self.assertEqual(self.mark["hold_mask"], 255)
        self.invoke("hp", "--replay", source, "--empty", "3", *HP_LIMITS)
        self.assertEqual(self.mark["active_mask"], 251)
        self.assertEqual(self.mark["ng_mask"], 0)

    def test_hp_zero_resistance_is_not_automatic_pass(self):
        raw = HP.replace(rv(1), b"+000.000E+0,+3.10000E+0,01\r\n")
        rows = self.invoke("hp", "--replay", self.file("zero.raw", raw), *HP_LIMITS)
        self.assertEqual(rows[0]["status"], "HOLD")
        self.assertEqual(self.mark["hold_mask"], 1)

    def test_cmw_manual_one_port_and_qr(self):
        with patch("builtins.input", side_effect=["code-5", "-22"]):
            row, = self.invoke("cmw", "--manual", "--ports", "8", "--slot", "5", *RF, "2")
        self.assertEqual(self.report["source"], "MANUAL")
        self.assertEqual((row["slot"], row["code"], row["status"]), (5, "code-5", "OK"))
        self.assertEqual(row["values"]["dbm"], -20.)
        self.assertEqual(self.mark["active_mask"], 16)
        self.process.assert_not_called()
        self.tcp.assert_not_called()

    def test_manual_capture_replay_uses_original_cycle_and_all_qr_slots(self):
        with patch("builtins.input", side_effect=[f"Q{x}" for x in range(1,9)] + ["-16"]*8):
            self.invoke("cmw", "--manual", "--channel", "37", "--field", "demo_avg")
        self.assertEqual(self.mark["hold_mask"], 255)
        capture = self.folder
        rows = self.invoke("cmw", "--replay", str(capture / "readings.json"), "--qr-file",
                           str(capture / "codes.json"), *RF, *(["0"]*8))
        self.assertEqual(self.report["source"], "REPLAY")
        self.assertEqual(self.exit, 0)
        self.assertEqual([r["code"] for r in rows], [f"Q{x}" for x in range(1,9)])
        self.process.assert_not_called()
        self.tcp.assert_not_called()

    def test_closed_manual_input_leaves_a_hold_record(self):
        with patch("builtins.input", side_effect=EOFError):
            self.invoke("cmw", "--manual", "--channel", "37", "--field", "demo_avg")
        self.assertEqual(self.mark["hold_mask"], 255)
        self.assertTrue(self.report["errors"])

    def test_eight_reversed_ports_physical_correction_and_qr_duplicate(self):
        codes = {k: str(k) for k in range(1, 8)}
        codes[4] = codes[5] = "duplicate"
        slots = [cmw(i, port=9-i, dbm=-22) for i in range(8, 0, -1)]
        rows = self.invoke("cmw", "--ports", "8,7,6,5,4,3,2,1",
                           "--replay", self.file("readings.json", slots), *self.qr(codes),
                           *RF, "0", "0", "0", "0", "0", "0", "0", "2")
        self.assertEqual(rows[0]["values"]["dbm"], -20)
        self.assertEqual(rows[0]["status"], "OK")
        self.assertEqual(self.mark["would_mark"], [2, 3, 6, 7])
        self.assertEqual(self.mark["hold_mask"], 8 | 16 | 128)
        self.assertEqual(rows[7]["values"]["rf"], "NG")
        self.process.assert_not_called()
        self.tcp.assert_not_called()

    def test_no_signal_stale_wrong_response_and_double_correction_hold(self):
        for overrides in [dict(status="NO_SIGNAL"), dict(compensated=True), dict(cycle=18),
                          dict(channel="38"), dict(port=2), dict(dbm=float("nan")),
                          dict(dbm=""), dict(field="wrong"), dict(status="TIMEOUT")]:
            with self.subTest(overrides=overrides):
                row, = self.invoke("cmw", "--ports", "1", *self.qr({1: "ABC"}),
                                   "--replay", self.file("source.json", [cmw(1, **overrides)]),
                                   *RF, "1")
                self.assertEqual(row["status"], "HOLD")
                self.assertNotIn("dbm", row["values"])
                self.assertEqual(self.mark["would_mark"], [])

    def test_wrong_qr_cycle_or_duplicate_rows(self):
        for cycle, rows in [(18, [cmw(1)]), (17, [cmw(1), cmw(1)])]:
            self.invoke("cmw", "--ports", "1", *self.qr({1: "ABC"}, cycle),
                        "--replay", self.file("source.json", rows), *RF, "0")
            self.assertTrue(self.report["errors"])
            self.assertEqual(self.mark["hold_mask"], 1)

    def test_adapter_correlates_requests_and_stops_on_stale_id(self):
        def script(cmd, *, input, stdout, stderr, **kw):
            req = json.loads(input)
            if req["slot"] == 3:
                req["request_id"] = "old"
            stdout.write(json.dumps({**req, **cmw(req["slot"])}).encode())
            return subprocess.CompletedProcess(cmd, 0)

        self.process.side_effect = script
        codes = {k:str(k) for k in range(1, 9)}
        rows = self.invoke("cmw", "--adapter", self.file("read.py", b""), *self.qr(codes),
                           *RF, *(["0"] * 8))
        self.assertEqual(self.process.call_count, 3)
        self.assertEqual(self.report["source"], "ADAPTER")
        self.assertEqual(self.mark["hold_mask"], 252)
        self.assertIn("请求号", rows[2]["reason"])
        self.assertTrue((self.folder / "slot-3.stdout").exists())

    def test_adapter_timeout_stops_no_retries(self):
        self.process.side_effect = subprocess.TimeoutExpired("read", 5)
        self.invoke("cmw", "--adapter", self.file("read.exe", b""))
        self.process.assert_called_once()
        self.assertEqual(self.mark["hold_mask"], 255)
        self.assertTrue(self.report["errors"])

    def test_frozen_never_launches_itself_for_python_adapter(self):
        adapter = self.file("现场读取.py", b"")
        self.process.side_effect = subprocess.TimeoutExpired("driver", 5)
        with patch.object(sys, "frozen", True, create=True):
            with patch("ccl.m23_live.shutil.which", return_value=None):
                self.invoke("cmw", "--adapter", adapter)
                self.process.assert_not_called()
                self.assertIn("--python", self.report["errors"][0])
            with patch("ccl.m23_live.shutil.which", side_effect={"python":None,"py":"external/py.exe"}.get):
                self.invoke("cmw", "--adapter", adapter)
                self.assertEqual(self.process.call_args.args[0][:2], ["external/py.exe", "-3"])
            with patch("ccl.m23_live.shutil.which", side_effect={"python":"external/python.exe","py":"broken/py.exe"}.get):
                self.invoke("cmw","--adapter",adapter)
                self.assertEqual(self.process.call_args.args[0][0],"external/python.exe")
            external = self.file("externalpython.exe", b"")
            self.invoke("cmw", "--python", external, "--adapter", adapter)
            self.assertEqual(self.process.call_args.args[0][0], str(Path(external).resolve()))
            self.invoke("cmw", "--python", sys.executable, "--adapter", adapter)
            self.assertEqual(self.process.call_count, 3)


if __name__ == "__main__":
    unittest.main()
