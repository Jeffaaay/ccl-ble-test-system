"""Offline SCPI tests. No connection is made, even when the CLI is exercised."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ccl import cmp180_live as rf, fdev, id_reader
from ccl.cmp180_analysis import FREQUENCIES, MissedBurst, parse_modulation, parse_payload


POWER = "0,0.0,-24,-21,-65,3"
GOOD = "0,0,-1.2000E+01,-9.5,-65,3"
MOD = ("0,0,220000,5000,2000,1000,240000,245000,250000,"
       "255000,260000,265000,-24,0.90,3000,NCAP")
TAG = "00a1b2c3d4e5"
OTHER = "00a1b2c3d4e6"


def payload(tag=TAG, *, mac=None, counter=0):
    """DPAYload text of one broadcast. A real tag raises the counter with every advertising event."""
    if mac is None:
        mac = (0x020000000001 ^ int(TAG, 16) ^ int(tag, 16)).to_bytes(6, "little")
    else:
        mac = bytes.fromhex(mac.replace(":", ""))[::-1]
    corrected = (mac + bytes.fromhex("13 ff e0 00 0f 1a 0a") + bytes.fromhex(tag)[::-1]
                 + counter.to_bytes(2, "little") + bytes(5))
    return "0,26," + ",".join(f'"{b:08b}"'[::-1] for b in corrected)


PASS = (GOOD, MOD, payload())
MISS = ("6,NAV,NAV,NAV,NAV,NAV",)
TRACE = id_reader.TRACE_QUERY
ADDRESS = id_reader.ADDRESS_QUERY
_TRACES = {}


def trace(on_air, channel):
    """The frequency-deviation trace of a capture whose packet carried the bytes of this DPAYload text.

    None or a text without bytes gives a capture without a packet (noise only)."""
    key = on_air, channel
    if key not in _TRACES:
        data = fdev.payload_from_dpayload_reply(on_air) if on_air else None
        rng = Random(repr(key))
        if data:
            values = fdev.simulate_trace(fdev.make_pdu(data), channel, rng)
        else:
            values = [rng.uniform(-2e6, 2e6) for _ in range(1600)]
        _TRACES[key] = "0," + ",".join(f"{v:.0f}" for v in values)
    return _TRACES[key]


def extra_reads(commands):
    """Commands the waveform check adds to the driver's own (see ccl/id_reader.py)."""
    return [c for c in commands if c in (TRACE, ADDRESS)]


class FakeSocket:
    """A healthy instrument by default: DPAYload and the trace of a capture hold the same packet.

    A capture is (PVTime, MODulation, DPAYload[, on air]). The fourth item is the DPAYload text
    of the packet that was really received, for an instrument whose DPAYload is stuck on old data.
    None there means the capture holds no packet."""

    def __init__(self):
        self.commands = []
        self.captures = []
        self.replies = {}
        self.pending = bytearray()
        self.closed = False
        self.identity = "Rohde&Schwarz,CMP,TEST/DEMO,1.0"
        self.error = '0,"No error"'
        self.frequency = 2402
        self.generator = "OFF"
        # Every test starts with an instrument the program knows nothing about.
        id_reader.reset()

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
        if (command.startswith("CONFigure:BLUetooth:MEAS:MEValuation:FRANge:BRATe:MEASurement ")
                and command.count(",") < 2):
            self.error = f'-109,"Missing parameter;{command}"'
        if command == "INIT:BLUetooth:MEAS:MEValuation":
            self.current = self.captures.pop(0)
        if command.startswith(rf._RF + "FREQuency "):
            self.frequency = int(command.split()[-2])
        if command.startswith('ROUT:BLU:MEAS:SPAT '):
            self.route = command.split(" ", 1)[1]
        if command.startswith(rf._TRIG + "THReshold "):
            self.threshold = command.split()[-1]
        if command.startswith(rf._RF + "ENPower "):
            self.enpower = command.split()[-1]
        if command.startswith(rf._RF + "EATTenuation "):
            self.attenuation = command.split()[-1]
        if command.startswith(rf._TRIG + "TOUT "):
            self.trigger_s = command.split()[-1]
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
        elif command == "SOUR:GPRF:GEN:STAT?":
            value = self.generator
        elif command == "ROUT:BLU:MEAS:SPAT?":
            value = self.route
        elif command == rf._TRIG + "THReshold?":
            value = f"{float(self.threshold):+.6E}"
        elif command == rf._RF + "ENPower?":
            value = self.enpower
        elif command == rf._RF + "EATTenuation?":
            value = f"{float(self.attenuation):+.6E}"
        elif command == rf._TRIG + "TOUT?":
            value = f"{float(self.trigger_s):+.6E}"
        elif ":PVTime:" in command:
            value = self.current[0]
        elif ":MODulation:" in command:
            value = self.current[1]
        elif ":DPAYload:" in command:
            value = self.current[2]
        elif command in (TRACE, ADDRESS):
            on_air = self.current[3] if len(self.current) > 3 else self.current[2]
            data = fdev.payload_from_dpayload_reply(on_air) if on_air else None
            if command == TRACE:
                channel = next(n for n, mhz in FREQUENCIES.items() if mhz == self.frequency)
                value = trace(on_air, channel)
            else:
                value = "#H" + data[:6][::-1].hex().upper() if data and len(data) >= 6 else "INV"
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

    def test_le1m_setup_reaches_three_channels_without_basic_rate_range(self):
        self.sock.captures = [PASS] * 3
        with rf.CMP180("fake", trigger_s=.4) as radio:
            radio.prepare("RF1.1", 0)
            result = radio.measure("RF1.1", 0)
        self.assertEqual(result["tag_id"], TAG)
        self.assertEqual([c["channel"] for c in result["channels"]], [37, 38, 39])
        self.assertFalse(any("FRANge:BRATe" in c for c in self.sock.commands))

    def test_other_setup_error_still_stops_before_trigger(self):
        with rf.CMP180("fake", trigger_s=.4) as radio:
            self.sock.error = '-109,"Missing parameter;OTHER"'
            with self.assertRaisesRegex(rf.CMP180Error, "-109"):
                radio.prepare("RF1.1", 0)
        self.assertNotIn("INIT:BLUetooth:MEAS:MEValuation", self.sock.commands)

    def test_single_port_reuse_and_configuration(self):
        self.sock.captures = [PASS] * 6
        with rf.CMP180("fake", timeout_s=2, trigger_s=.4) as radio:
            radio.prepare("RF 1.2", 0)
            before = len(self.sock.commands)
            r = radio.measure("RF1.2", 0)
            self.assertTrue(self.sock.commands[before].endswith("2402 MHz"))
            second = radio.measure("RF2.4", 12)
        self.connect.assert_called_once_with(("fake", 5025), timeout=2)
        self.assertEqual(self.sock.commands.count("*CLS;*RST"), 1)
        for report, port, attenuation in ((r, "RF1.2", 0), (second, "RF2.4", 12)):
            self.assertEqual(report["requested"], dict(port=port, attenuation_db=attenuation,
                                                       trigger_s=.4, threshold=-20, enpower=0))
            self.assertEqual(report["readback"], report["requested"])
        self.assertEqual(self.sock.commands.count(rf._RF + "EATTenuation?"), 2)
        self.assertEqual(self.sock.commands.count(rf._TRIG + "TOUT?"), 2)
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
        self.assertIn("频道峰值功率偏低：实测", result["reason"])
        self.assertIn("频道功率偏低：实测", result["reason"])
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
        self.assertIn("38 频道频偏", r["reason"])
        self.assertNotIn("限 0.00 kHz", r["reason"])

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

    def test_99_reads_same_trigger_without_voting_or_retrying(self):
        # Field PVTime (RF1.1, channel 37). Later queries were not sent by
        # the old version, so supply simulated replies from this trigger.
        power = "99,0.000000E+00,-1.770154E+01,-1.723196E+01,-6.173554E+01,4.695758E-01"
        raw = (power, "99" + MOD[1:], "99" + payload()[1:])
        r = self.run_one([raw, (power, MOD, payload(OTHER)), MISS])
        self.assertEqual((r["status"], r["tag_id"], r["confirmed_count"]), ("HOLD", "", 0))
        self.assertIn("温度告警 99", r["reason"])
        for ch, tag in zip(r["channels"], (TAG, OTHER)):
            self.assertEqual((ch["tag_id"], ch["reliability"], ch["attempts"]), ("", 99, 1))
            self.assertNotIn("checks", ch)
            self.assertNotIn("nominal_power_dbm", ch)
            diagnostic = ch["temperature_diagnostic"]
            self.assertEqual(diagnostic["tag_id"], tag)
            self.assertAlmostEqual(diagnostic["nominal_power_dbm"], -17.70154)
            self.assertEqual(diagnostic["freq_accuracy_khz"], 5)
        self.assertEqual(tuple(r["channels"][0]["raw"].values()), raw)
        self.assertEqual(self.sock.commands.count(rf._INIT), 3)
        self.assertEqual([self.sock.commands.count(cmd) for _, cmd, _ in rf._READS], [3, 2, 2])

    def test_99_at_later_stage_never_completes_a_pass(self):
        r = self.run_one([PASS, (GOOD, "99" + MOD[1:], payload()), PASS])
        self.assertEqual((r["status"], r["tag_id"], r["confirmed_count"]), ("HOLD", TAG, 2))
        self.assertEqual(r["channels"][1]["temperature_diagnostic"]["tag_id"], TAG)
        self.assertEqual(self.sock.commands.count(rf._INIT), 3)

    def test_99_empty_or_unrelated_payload_never_reuses_an_id(self):
        r = self.run_one([(GOOD, MOD, "99" + payload()[1:]),
                          ("99,NAV,NAV,NAV,NAV,NAV", "99," + ",".join(["NAV"]*15), "99,NAV"),
                          ("99" + GOOD[1:], MOD, '0,2,"11001001","01011001"')])
        self.assertEqual((r["tag_id"], r["confirmed_count"]), ("", 0))
        self.assertEqual(r["channels"][0]["temperature_diagnostic"]["tag_id"], TAG)
        for ch in r["channels"][1:]:
            self.assertEqual(ch["reliability"], 99)
            self.assertFalse(ch["temperature_diagnostic"].get("tag_id"))

    def test_malformed_frame_after_99_stops_before_next_trigger(self):
        with self.assertRaises(rf.CMP180Error):
            self.run_one([("99" + GOOD[1:], MOD, '99,26,"00000000"'), PASS, PASS])
        self.assertEqual(self.sock.commands.count(rf._INIT), 1)

    def test_99_unavailable_power_never_fetches_a_possible_stale_payload(self):
        frames = ["99,NAV,NAV,NAV,NAV,NAV", "99,0,INV,-10,-65,1", "099,0,-11,NCAP,-65,1"]
        result = self.run_one([(frame, MOD, payload()) for frame in frames], trigger_retries=2)
        self.assertEqual((result["tag_id"], result["status"]), ("", "HOLD"))
        self.assertEqual([self.sock.commands.count(cmd) for _, cmd, _ in rf._READS], [3, 0, 0])
        for row, frame in zip(result["channels"], frames):
            self.assertEqual(row["attempts"], 1)
            for item in (row, row["history"][0]):
                self.assertEqual(item["raw"], {"pvtime": frame})
                self.assertEqual((item["reason"], item["reliability"], item["tag_id"]), ("未测到", 99, ""))
                self.assertTrue(item["power_unavailable"])
                self.assertEqual(item["temperature_diagnostic"], {})

    def test_99_malformed_power_is_not_a_missing_reading(self):
        for frame in ("99,NAV", "99,0,NAV,NaN,-65,1", "99,0,1E+400,INV,-65,1", "99,0,-11,-10,-65,1,0"):
            self.sock.closed = False
            self.sock.commands.clear()
            with self.subTest(frame=frame), self.assertRaises(rf.CMP180Error) as caught:
                self.run_one([(frame, MOD, payload()), PASS, PASS])
            self.assertEqual(caught.exception.partial["channels"][0]["history"][0]["raw"], {"pvtime": frame})
            self.assertEqual([self.sock.commands.count(cmd) for _, cmd, _ in rf._READS], [1, 0, 0])

    def test_only_unavailable_actual_power_suppresses_99_payload(self):
        r = self.run_one([("99,0,-12,-10,NAV,INV", MOD, payload()),
                          ("0,0,NAV,-10,-65,1",), ("0,0,-10,INV,-65,1",), PASS, PASS])
        warning, second, third = r["channels"]
        self.assertEqual(warning["temperature_diagnostic"]["tag_id"], TAG)
        self.assertFalse(warning["tag_id"])
        self.assertEqual((second["attempts"], third["attempts"]), (3, 1))
        self.assertEqual([self.sock.commands.count(cmd) for _, cmd, _ in rf._READS], [5, 3, 3])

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

    def test_code_6_retries_same_channel_before_plc_early_exit(self):
        r = self.run_one([MISS, PASS, MISS, MISS, MISS], trigger_retries=2, stop_on_trigger_miss=True)
        self.assertEqual((r["trigger_retries"], r["unmeasured_channels"]), (2, [39]))
        self.assertEqual((r["status"], r["tag_id"]), ("HOLD", ""))
        self.assertEqual([e["command"].split()[-2] for e in r["trace"] if "FREQuency" in e["command"]],
                         ["2402", "2402", "2426", "2426", "2426"])
        self.assertEqual(self.sock.commands.count("*CLS;*RST"), 1)
        for row, codes in zip(r["channels"], ([6, 0], [6, 6, 6])):
            self.assertEqual([h["reliability"] for h in row["history"]], codes)
            self.assertEqual([h["trigger_retry"] for h in row["history"]], list(range(len(codes))))
            self.assertEqual(row["selected_attempt"], len(codes))

    def test_trigger_retry_does_not_extend_soft_attempts(self):
        empty = GOOD, MOD, "0,0"
        sync = ("8,NAV,NAV,NAV,NAV,NAV",)
        r = self.run_one([sync, sync, empty, empty, MISS, PASS], trigger_retries=1, max_attempts=2)
        self.assertEqual([c["attempts"] for c in r["channels"]], [2, 2, 2])
        self.assertEqual([c["trigger_retry"] for c in r["channels"]], [0, 0, 1])

    def test_trigger_retry_keeps_original_budget_and_reserves_later_channels(self):
        now = 0.0
        send = self.sock.sendall

        def elapse_trigger(data):
            nonlocal now
            send(data)
            if b":PVTime:" in data:
                now += .4

        with patch.object(rf, "monotonic", lambda: now), patch.object(self.sock, "sendall", elapse_trigger):
            for budget, attempts in ((.65, 1), (1.02, 2), (1.5, 3)):
                self.sock.closed = False
                self.sock.commands.clear()
                self.sock.captures = [MISS] * 3
                with self.subTest(budget=budget), rf.CMP180(
                        "fake", trigger_s=.4, trigger_retries=2, stop_on_trigger_miss=True) as radio:
                    radio.prepare("RF1.2")
                    r = radio.measure("RF1.2", budget_s=budget)
                    self.assertEqual(self.sock.commands.count(rf._INIT), attempts)
                    self.assertEqual(r["channels"][0]["reliability"], 6)
                    self.assertEqual(r["unmeasured_channels"], [38, 39])
                    self.assertEqual(r["elapsed_ms"], 400 * attempts)

    def test_code_6_short_retry_restores_timeout_before_next_channel(self):
        now = 0.0
        send = self.sock.sendall

        def elapse_trigger(data):
            nonlocal now
            send(data)
            if b":PVTime:" in data:
                now += float(self.sock.trigger_s) if self.sock.current == MISS else .05

        self.sock.captures = [MISS, PASS, PASS, PASS]
        with patch.object(rf, "monotonic", lambda: now), patch.object(self.sock, "sendall", elapse_trigger):
            with rf.CMP180("fake", trigger_s=.4, trigger_retries=2) as radio:
                radio.prepare("RF1.2")
                r = radio.measure("RF1.2", budget_s=.82)
        self.assertEqual((r["status"], r["tag_id"]), ("OK", TAG))
        self.assertEqual(r["requested"]["trigger_s"], .4)
        self.assertEqual(r["readback"]["trigger_s"], .4)
        self.assertEqual([h["reliability"] for h in r["channels"][0]["history"]], [6, 0])
        duration = r["channels"][0]["history"][1]["trigger_s"]
        self.assertTrue(.1 <= duration <= .23)
        self.assertEqual([c["trigger_s"] for c in r["channels"][1:]], [.4, .4])
        self.assertEqual(r["trigger_adjustments"],
                         [dict(channel=37, restore=restore, requested={"trigger_s": seconds},
                               readback={"trigger_s": seconds}) for restore, seconds in ((False, duration), (True, .4))])
        self.assertEqual([e["command"] for e in r["trace"] if "TOUT" in e["command"] or e["command"] == rf._INIT],
                         [rf._INIT, rf._TRIG + f"TOUT {duration:g}", rf._TRIG + "TOUT?", rf._INIT,
                          rf._TRIG + "TOUT 0.4", rf._TRIG + "TOUT?", rf._INIT, rf._INIT])
        self.assertNotIn("setup_unverified", r)
        self.assertEqual(self.sock.commands.count("*CLS;*RST"), 1)

    def test_manual_second_real_timeout_does_not_start_an_overbudget_channel(self):
        now = 0.0
        send = self.sock.sendall

        def elapse(data):
            nonlocal now
            send(data)
            if b":PVTime:" in data:
                now += float(self.sock.trigger_s) if self.sock.current == MISS else .05

        self.sock.captures = [MISS, MISS, PASS, PASS, PASS]
        with patch.object(rf, "monotonic", lambda: now), patch.object(self.sock, "sendall", elapse):
            with rf.CMP180("fake", trigger_s=.4, trigger_retries=1) as radio:
                first = radio.measure("RF1.2", budget_s=.82)
                self.assertEqual(self.sock.commands.count(rf._INIT), 2)
                self.assertEqual(float(self.sock.trigger_s), .4)
                second = radio.measure("RF1.3", budget_s=.82)
        self.assertEqual(first["status"], "HOLD")
        self.assertTrue(first["budget_limited"])
        self.assertEqual(first["unmeasured_channels"], [38, 39])
        self.assertEqual([h["reliability"] for h in first["channels"][0]["history"]], [6, 6])
        self.assertLess(first["elapsed_ms"], 820)
        self.assertEqual(second["status"], "OK")

    def test_short_retry_and_restore_both_require_confirmed_timeout(self):
        for fail_restore in (False, True):
            self.sock.closed = False
            self.sock.commands.clear()
            self.sock.replies.clear()
            self.sock.captures = [MISS, PASS, PASS, PASS]
            send = self.sock.sendall

            def wrong_readback(data):
                if data.startswith((rf._TRIG + "TOUT ").encode()):
                    restoring = data.endswith(b" 0.4\n")
                    if restoring == fail_restore:
                        self.sock.replies[rf._TRIG + "TOUT?"] = b"1\n"
                send(data)

            with self.subTest(restore=fail_restore), rf.CMP180("fake", trigger_s=.4, trigger_retries=1) as radio:
                radio.prepare("RF1.2")
                with patch.object(self.sock, "sendall", wrong_readback), self.assertRaises(rf.CMP180Error) as err:
                    radio.measure("RF1.2", budget_s=.42)
                self.assertTrue(err.exception.partial["setup_unverified"])
                self.assertEqual(err.exception.partial["channels"][0]["history"][0]["reliability"], 6)
                change = err.exception.partial["trigger_adjustments"][-1]
                self.assertEqual((change["restore"], change["readback"]), (fail_restore, {"trigger_s": 1}))
                self.assertEqual(self.sock.commands.count(rf._INIT), 2 if fail_restore else 1)
                self.assertTrue(self.sock.closed)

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
                       {"limits": {}}, {"max_attempts": False},
                       *({"trigger_retries": x} for x in (-1, 3, True, 1.0, "1"))):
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

    def test_receive_settings_written_and_read_back_before_init(self):
        r = self.run_one([PASS] * 3, rx={"threshold": -18, "enpower": -3})
        self.assertEqual(r["readback"], dict(port="RF1.2", threshold=-18, enpower=-3,
                                              attenuation_db=0, trigger_s=1))
        self.assertEqual(r["requested"], r["readback"])
        for cmd in ("ROUT:BLU:MEAS:SPAT?", rf._TRIG + "THReshold -18", rf._TRIG + "THReshold?",
                    rf._RF + "ENPower -3", rf._RF + "ENPower?",
                    rf._RF + "EATTenuation?", rf._TRIG + "TOUT?"):
            self.assertLess(self.sock.commands.index(cmd), self.sock.commands.index(rf._INIT))

    def test_partial_setup_preserves_actual_mismatch_and_prior_readbacks(self):
        with rf.CMP180("fake", trigger_s=.4) as radio:
            radio.prepare("RF1.1", 13)
            self.sock.replies[rf._TRIG + "TOUT?"] = b"1.000000E+00\n"
            with self.assertRaises(rf.CMP180Error) as err:
                radio.prepare("RF2.3", 0)
        p = err.exception.partial
        self.assertTrue(p["setup_unverified"])
        self.assertEqual(p["requested"], dict(port="RF2.3", threshold=-20, enpower=0,
                                              attenuation_db=0, trigger_s=.4))
        self.assertEqual(p["readback"], dict(p["requested"], trigger_s=1))
        self.assertNotIn(rf._INIT, self.sock.commands)
        self.assertTrue(self.sock.closed)

    def test_bad_settings_never_connect_and_mismatch_prevents_capture(self):
        for x in [dict(threshold=-20, enpower=False), dict(threshold=-41, enpower=0),
                  dict(threshold=-20, enpower=float("nan")), dict(threshold="-20", enpower=0)]:
            with self.assertRaises(ValueError):
                rf.CMP180("fake", rx=x)
        self.connect.assert_not_called()
        for k, v in [("ROUT:BLU:MEAS:SPAT?", b'"RF1.1"'), ("ROUT:BLU:MEAS:SPAT?", b'"RF1.2","RF1.3"'),
                     (rf._RF + "ENPower?", b"-1"), (rf._TRIG + "THReshold?", b"-19"),
                     (rf._TRIG + "THReshold?", b"NaN"), (rf._RF + "EATTenuation?", b"13"),
                     (rf._RF + "EATTenuation?", b"0,0"), (rf._TRIG + "TOUT?", b"1E+400"),
                     (rf._TRIG + "TOUT?", b"1 s"), (rf._TRIG + "TOUT?", b"0.999")]:
            self.sock.closed = False
            self.sock.replies = {k: v + b"\n"}
            with self.subTest(query=k, value=v), self.assertRaises(rf.CMP180Error) as err:
                self.run_one([PASS] * 3)
            self.assertTrue(err.exception.partial["setup_unverified"])
            self.assertEqual(err.exception.partial["requested"]["port"], "RF1.2")
            json.dumps(err.exception.partial, allow_nan=False)
            self.assertNotIn(rf._INIT, self.sock.commands)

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
