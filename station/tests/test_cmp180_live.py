"""Offline SCPI tests. No connection is made, even when the CLI is exercised."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ccl import cmp180_live as rf
from ccl.cmp180_analysis import MissedBurst, parse_modulation, parse_payload


POWER = "0,0.0,-24,-21,-65,3"
GOOD = "0,0,-1.2000E+01,-9.5,-65,3"
MOD = ("0,0,220000,5000,2000,1000,240000,245000,250000,"
       "255000,260000,265000,-24,0.90,3000,NCAP")
TAG = "00a1b2c3d4e5"
OTHER = "00a1b2c3d4e6"


def payload(tag=TAG):
    corrected = bytes.fromhex("01 00 00 00 00 02 13 ff e0 00 0f 1a 0a") + bytes.fromhex(tag)[::-1] + bytes(7)
    return "0,26," + ",".join(f'"{b:08b}"'[::-1] for b in corrected)


PASS = (GOOD, MOD, payload())
MISS = ("6,NAV,NAV,NAV,NAV,NAV",)


class FakeSocket:
    def __init__(self):
        self.commands = []
        self.captures = []
        self.replies = {}
        self.pending = bytearray()
        self.closed = False
        self.identity = "Rohde&Schwarz,CMP,TEST/DEMO,1.0"
        self.error = '0,"No error"'

    def close(self):
        self.closed = True

    def setsockopt(self, *_):
        pass

    def settimeout(self, timeout):
        assert timeout > 0

    def sendall(self, data):
        assert not self.closed
        assert data.endswith(b"\n") and data.count(b"\n") == 1
        command = data[:-1].decode("ascii")
        self.commands.append(command)
        if command == "INIT:BLUetooth:MEAS:MEValuation":
            self.current = self.captures.pop(0)
        if not command.endswith("?"):
            return
        if command in self.replies:
            self.pending.extend(self.replies[command])
            return
        if command == "*IDN?":
            value = self.identity
        elif command == "*OPC?":
            value = "1"
        elif command == "SYSTem:ERRor?":
            value = self.error
        elif ":PVTime:" in command:
            value = self.current[0]
        elif ":MODulation:" in command:
            value = self.current[1]
        elif ":DPAYload:" in command:
            value = self.current[2]
        else:
            raise AssertionError(command)
        self.pending.extend((value + "\r\n").encode("ascii"))

    def recv(self, size):
        n = min(size, 19)  # Split even good replies over several packets.
        part = bytes(self.pending[:n])
        del self.pending[:n]
        return part


class RadioTests(unittest.TestCase):
    def setUp(self):
        self.sock = FakeSocket()
        dial = patch.object(rf.socket, "create_connection", return_value=self.sock)
        self.connect = dial.start()
        self.addCleanup(dial.stop)
        ready = patch.object(rf.select, "select", side_effect=lambda *_:
                             ([self.sock] if self.sock.pending else [], [], []))
        ready.start()
        self.addCleanup(ready.stop)

    def run_one(self, captures, **kwargs):
        self.sock.captures = list(captures)
        with rf.CMP180("fake", **kwargs) as radio:
            result = radio.measure("RF1.2", attenuation_db=0)
        self.assertTrue(self.sock.closed)
        self.assertFalse(self.sock.captures)
        json.dumps(result, allow_nan=False)
        return result

    def test_single_port_reuse_and_configuration(self):
        self.sock.captures = [PASS] * 6
        with rf.CMP180("fake", timeout_s=2, trigger_s=.4) as radio:
            radio.prepare("RF 1.2", 0)
            before = len(self.sock.commands)
            r = radio.measure("RF1.2", 0)
            self.assertTrue(self.sock.commands[before].endswith("2402 MHz"))
            radio.measure("RF2.4", 12)
        self.connect.assert_called_once_with(("fake", 5025), timeout=2)
        self.assertEqual(self.sock.commands.count("*CLS;*RST"), 1)
        self.assertIn('ROUT:BLU:MEAS:SPAT "RF2.4"', self.sock.commands)
        self.assertIn("CONFigure:BLUetooth:MEAS:RFSettings:EATTenuation 12", self.sock.commands)
        self.assertIn("TRIGger:BLUetooth:MEAS:MEValuation:TOUT 0.4", self.sock.commands)
        self.assertEqual(r["state"], "RUN_PASS")
        self.assertEqual((r["status"], r["tag_id"]), ("OK", TAG))
        self.assertEqual([c["frequency_mhz"] for c in r["channels"]], [2402, 2426, 2480])
        self.assertEqual([e["command"].split()[-2] for e in r["trace"]
                          if "FREQuency" in e["command"]], ["2402", "2426", "2480"])
        c = r["channels"][0]
        self.assertEqual([c[k] for k in rf.DEFAULT_LIMITS], [-12, -9.5, 5, 2, 3])
        self.assertEqual(c["mac_address"], "02:00:00:00:00:01")
        self.assertEqual(c["raw"]["dpayload"], payload())
        self.assertEqual(c["attempts"], 1)
        self.assertEqual(len(c["checks"]), 5)

    def test_out_of_spec_and_one_missing_is_ng(self):
        result = self.run_one([(POWER, MOD, payload()), MISS, PASS])
        self.assertEqual((result["state"], result["status"]), ("RUN_FAIL", "NG"))
        self.assertIn("peak_power_dbm", result["reason"])
        self.assertIn("nominal_power_dbm", result["reason"])
        self.assertEqual(result["confirmed_count"], 2)
        self.assertEqual(result["missing"], [38])

    def test_all_limits_are_inclusive(self):
        power = "0,0,-17,-9,-90,8"
        mod = MOD.replace("5000,2000,", "150000,-100000,").replace(",3000,", ",100000,")
        self.assertEqual(self.run_one([(power, mod, payload())] * 3)["status"], "OK")

    def test_frequency_offset_alone_can_fail(self):
        bad = MOD.replace(",3000,", ",-100001,")
        r = self.run_one([PASS, (GOOD, bad, payload()), PASS])
        self.assertEqual(r["status"], "NG")
        self.assertIn("freq_offset_khz", r["reason"])

    def test_soft_retries_retain_evidence(self):
        partial = (GOOD, MOD, '0,2,"11001001","01011001"')
        r = self.run_one([("8,NAV,NAV,NAV,NAV,NAV",), partial, PASS, PASS, PASS])
        ch = r["channels"][0]
        self.assertEqual(ch["attempts"], 3)
        self.assertEqual([h["outcome"] for h in ch["history"]],
                         ["FAIL_NO_SIGNAL", "FAIL_PARTIAL", "PASS"])
        self.assertEqual(ch["history"][0]["reliability"], 8)
        self.assertEqual(r["status"], "OK")

    def test_complete_packets_with_unrelated_lengths_can_retry(self):
        packets = [(GOOD, MOD, f"0,{n}" + ',"00000000"' * n) for n in (37, 28, 25)]
        result = self.run_one(packets + [PASS] * 3)
        self.assertEqual(result["status"], "OK")
        self.assertEqual([a["outcome"] for a in result["channels"][0]["history"]],
                         ["FAIL_PARTIAL"] * 3 + ["PASS"])

    def test_no_majority_and_no_false_accept_on_status_98(self):
        raw = tuple("98" + part[1:] for part in PASS)
        r = self.run_one([raw, PASS, MISS])
        self.assertEqual((r["state"], r["status"], r["tag_id"]), ("RUN_NOT_CONFIRMED", "HOLD", ""))
        self.assertEqual(r["channels"][0]["reliability"], 98)
        self.assertEqual(r["channels"][0]["reference_only"]["outcome"],"PASS")
        self.assertEqual(tuple(r["channels"][0]["raw"].values()), raw)
        self.assertFalse(r["channels"][0]["tag_id"])

    def test_partial_then_timeout_preserves_partial(self):
        partial = (GOOD, MOD, '0,2,"11001001","01011001"')
        r = self.run_one([partial,MISS,PASS,PASS])
        ch = r["channels"][0]
        self.assertEqual((ch["outcome"],ch["reliability"],ch["partial_attempt"]),("FAIL_PARTIAL",6,1))
        self.assertEqual(ch["history"][-1]["outcome"],"FAIL_NO_SIGNAL")

    def test_mixed_status_98_is_not_valid(self):
        with self.assertRaises(rf.CMP180Error):
            self.run_one([("98" + GOOD[1:],MOD,payload()),PASS,PASS])

    def test_nav_in_98_does_not_mask_later_corruption(self):
        with self.assertRaises(rf.CMP180Error):
            self.run_one([("98,NAV,NAV,NAV,NAV,NAV", "98"+MOD[1:], '98,26,"00000000"'),PASS,PASS])

    def test_missing_data_never_passes_on_two_votes(self):
        r = self.run_one([PASS, PASS, MISS])
        self.assertEqual((r["state"], r["status"]), ("RUN_INCOMPLETE", "HOLD"))
        self.assertEqual(r["channels"][2]["attempts"], 1)

    def test_soft_retries_bounded(self):
        bad = ("8,NAV,NAV,NAV,NAV,NAV",)
        r = self.run_one([bad, bad, PASS, PASS], max_attempts=2)
        self.assertEqual(r["status"], "HOLD")
        self.assertEqual(r["channels"][0]["attempts"], 2)

    def test_mismatch_recapture_stronger_majority_keeps_both_frames(self):
        other = (GOOD.replace("-1.2000E+01", "-16"), MOD, payload(OTHER))
        r = self.run_one([PASS, other, PASS, PASS])
        self.assertEqual(r["status"], "OK")
        self.assertEqual(r["channels"][1]["selected_attempt"], 2)
        self.assertEqual(r["channels"][1]["history"][0]["tag_id"], OTHER)

    def test_same_power_on_conflict_retains_original_and_holds(self):
        r = self.run_one([PASS, (GOOD, MOD, payload(OTHER)), PASS, PASS])
        self.assertEqual((r["status"], r["dissenting"]), ("HOLD", [38]))
        self.assertEqual(r["channels"][1]["selected_attempt"], 1)

    def test_wrong_instrument_never_reset(self):
        self.sock.identity = "Example,NOTCMP180,DEMO,1"
        with self.assertRaises(rf.CMP180Error):
            self.run_one([])
        self.assertEqual(self.sock.commands, ["*IDN?"])
        self.assertTrue(self.sock.closed)

    def test_invalid_args_never_connect(self):
        for kwargs in ({"port": True}, {"trigger_s": 6}, {"timeout_s": float("nan")},
                       {"limits": {}}, {"max_attempts": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                rf.CMP180("fake", **kwargs)
        for args in ([], ["--live", "--host", "fake", "--rf-port", "RF1.2;*RST",
                          "--attenuation-db", "0"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                rf.main(args)
        self.connect.assert_not_called()

    def test_partial_or_extra_reply_never_carried_to_next_query(self):
        for frame in (b"1", b"1\n1\n", b"1\r1\n", b"\xff\n", b"0\n", b"x" * 4097):
            self.sock.closed = False
            self.sock.pending.clear()
            self.sock.replies["*OPC?"] = frame
            with self.subTest(frame=frame[:8]), self.assertRaises(rf.CMP180Error):
                self.run_one([])
            self.assertTrue(self.sock.closed)

    def test_scpi_errors_close_session(self):
        with rf.CMP180("fake") as radio:
            self.sock.error = '-222,"Data out of range"'
            with self.assertRaises(rf.CMP180Error) as caught:
                radio.prepare("RF2.1")
            self.assertIn("-222", str(caught.exception))
            self.assertTrue(self.sock.closed)
            with self.assertRaises(rf.CMP180Error):
                radio.measure("RF2.1")
        self.assertNotIn(rf._INIT, self.sock.commands)

    def test_wrong_frame_cannot_be_a_clean_error_queue(self):
        for bad in (GOOD, MOD, payload(), '0,"00000000"', '0,"No error",0'):
            with self.subTest(frame=bad[:15]), self.assertRaises(rf.CMP180Error):
                self.sock.closed = False
                self.sock.error = bad
                self.run_one([PASS] * 3)
            self.assertTrue(self.sock.closed)
            self.assertNotIn(rf._INIT, self.sock.commands)

    def test_bad_payload_frame_never_retriggers_or_reads_following_dut(self):
        for bad in (GOOD, MOD, '0,26,"00000000"', '0,1,"0101000"', '8,NAV,EXTRA',
                    '0,0,"01010000"', payload() + ',"00000000"'):
            with self.subTest(frame=bad[:15]), self.assertRaises(rf.CMP180Error) as caught:
                self.sock.commands.clear()
                self.sock.closed = False
                self.run_one([(GOOD, MOD, bad)] + [PASS] * 3)
            self.assertTrue(self.sock.closed)
            self.assertEqual(caught.exception.partial["status"], "HOLD")
            self.assertEqual(self.sock.commands.count(rf._INIT), 1)
            self.assertEqual(self.sock.captures, [PASS] * 3)

    def test_wrong_response_shape_is_fatal_and_keeps_partial_data(self):
        with self.assertRaises(rf.CMP180Error) as caught:
            self.run_one([PASS, (MOD,)])
        error = caught.exception
        self.assertEqual(error.partial["status"], "HOLD")
        self.assertEqual(error.partial["channels"][0]["tag_id"], TAG)
        self.assertEqual(error.trace[-1]["reply"], MOD + "\r\n")
        self.assertTrue(self.sock.closed)

    def test_budget_and_stale_response_stop_before_init(self):
        with rf.CMP180("fake") as radio:
            radio.prepare("RF1.2")
            with self.assertRaises(rf.CMP180Error):
                radio.measure("RF1.2", budget_s=1e-20)
            self.assertTrue(self.sock.closed)
        self.assertNotIn(rf._INIT, self.sock.commands)

    def test_pending_data_stops_before_init(self):
        with rf.CMP180("fake") as radio:
            radio.prepare("RF1.2")
            self.sock.pending.extend(b"1\n")
            with self.assertRaises(rf.CMP180Error):
                radio.measure("RF1.2")
            self.assertTrue(self.sock.closed)
        self.assertNotIn(rf._INIT, self.sock.commands)

    def test_network_timeout_not_retried(self):
        with rf.CMP180("fake") as radio:
            radio.prepare("RF1.2")
            self.sock.captures = [PASS]
            with patch.object(self.sock, "recv", side_effect=TimeoutError()), self.assertRaises(rf.CMP180Error):
                radio.measure("RF1.2")
        self.assertEqual(self.sock.commands.count(rf._INIT), 1)
        self.connect.assert_called_once()
        self.assertTrue(self.sock.closed)

    def test_missing_values_and_non_finite_fields(self):
        for value in ("NaN", "Inf", "-Inf", "1E+400", "1_000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_modulation(MOD.replace("5000,2000", value + ",2000"))
        for data in ("6,0", "0,NAV", "0,0", payload("0" * 12), "98" + payload()[1:]):
            with self.subTest(value=data[:8]), self.assertRaises(MissedBurst):
                parse_payload(data)

    def test_cli_records_failure_as_json(self):
        args = ["--live", "--host", "fake", "--rf-port", "RF1.2", "--attenuation-db", "0"]
        self.sock.captures = [(MOD,)]
        with TemporaryDirectory() as temp, redirect_stdout(StringIO()):
            self.assertEqual(rf.main(args + ["--output", temp]), 3)
            path, = Path(temp).glob("cmp180-*.json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "HOLD")
