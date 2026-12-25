"""Tag IDs read from the capture's own trace. Offline: a scripted CMP180, no connection.

The instrument modelled here is the one the station has: after an RF2.x port was used,
DPAYload keeps the last payload it decoded (or goes empty) while the trace stays live.
"""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from ccl import cmp180_live as rf, id_reader, m1_followup, m1_rf_evidence
from ccl.cmp180_analysis import parse_payload
from test_cmp180_live import (ADDRESS, FakeSocket, GOOD, MISS, MOD, OTHER, TAG, TRACE,
                              extra_reads, payload)


OLD = payload("0000000000aa", counter=7)        # what DPAYload was stuck on


def fresh(tag=TAG, start=100):
    """Three broadcasts of one tag: the counter rises with every advertising event."""
    return [payload(tag, counter=start + n) for n in range(3)]


def stuck(tag=TAG, dpayload=OLD, start=100):
    """Captures of a tag on an instrument whose DPAYload no longer refreshes."""
    return [(GOOD, MOD, dpayload, on_air) for on_air in fresh(tag, start)]


class WaveformIds(unittest.TestCase):
    def setUp(self):
        self.sock = FakeSocket()
        self.enterContext(patch.object(rf.socket, "create_connection", return_value=self.sock))
        self.enterContext(patch.object(rf.select, "select", side_effect=lambda *_:
                                       ([self.sock] if self.sock.pending else [], [], [])))

    def measure(self, captures, port="RF1.2", *, measure=None, **kwargs):
        self.sock.closed = False
        self.sock.commands.clear()
        self.sock.captures = list(captures)
        with rf.CMP180("fake", **kwargs) as radio:
            result = radio.measure(port, attenuation_db=0, **(measure or {}))
        self.assertFalse(self.sock.captures)
        json.dumps(result, allow_nan=False)
        return result

    def test_healthy_instrument_is_confirmed_by_the_trace_and_keeps_its_result(self):
        result = self.measure([(GOOD, MOD, text) for text in fresh()])
        self.assertEqual((result["status"], result["tag_id"]), ("OK", TAG))
        self.assertEqual(extra_reads(self.sock.commands), [TRACE] * 3)
        for row in result["channels"]:
            self.assertEqual((row["id_check"]["source"], row["id_check"]["trace"]), ("dpayload", "match"))
        guard = result["id_guard"]
        self.assertEqual((guard["stale"], guard["trace_crc_ok"], guard["from_trace"]), (False, 3, 0))
        self.assertEqual(len(result["fdev"]), 3)

    def test_stuck_dpayload_is_replaced_by_the_packet_on_air(self):
        result = self.measure(stuck())
        self.assertEqual((result["state"], result["status"], result["tag_id"]), ("RUN_PASS", "OK", TAG))
        self.assertEqual(result["id_guard"]["stale"], False)
        self.assertEqual(result["id_guard"]["from_trace"], 3)
        for row, on_air in zip(result["channels"], fresh()):
            self.assertEqual(row["tag_id"], TAG)
            self.assertEqual(row["corrected_hex"], parse_payload(on_air)["corrected_hex"])
            self.assertEqual(row["raw"]["dpayload"], OLD)            # the instrument's reply is kept as it came
            self.assertEqual(row["id_check"]["source"], "trace")
            self.assertEqual(row["id_check"]["dpayload"], "differs")
            self.assertEqual((row["outcome"], row["reliability"]), ("PASS", 0))

    def test_empty_dpayload_is_filled_from_the_trace(self):
        for start, empty in ((100, "0,0"), (200, "0,NCAP,NCAP")):
            with self.subTest(dpayload=empty):
                result = self.measure(stuck(dpayload=empty, start=start))
                self.assertEqual((result["status"], result["tag_id"]), ("OK", TAG))
                self.assertEqual([row["id_check"]["source"] for row in result["channels"]], ["trace"] * 3)
                self.assertEqual([row["id_check"]["dpayload"] for row in result["channels"]], ["empty"] * 3)

    def test_plain_driver_still_stops_on_a_three_field_empty_payload(self):
        with self.assertRaises(rf.CMP180Error):
            self.measure(stuck(dpayload="0,NCAP,NCAP"), waveform=False)
        self.assertEqual(extra_reads(self.sock.commands), [])

    def test_plain_driver_sends_no_extra_command_and_keeps_old_data(self):
        result = self.measure(stuck(), waveform=False)
        self.assertEqual(extra_reads(self.sock.commands), [])
        self.assertEqual(result["tag_id"], "0000000000aa")
        self.assertNotIn("id_guard", result)

    def test_old_broadcast_without_a_trace_is_withdrawn(self):
        self.sock.replies[TRACE] = b"0," + b",".join([b"NCAP"] * 16) + b"\n"      # a trace without samples
        result = self.measure(stuck())
        self.assertEqual((result["status"], result["tag_id"], result["confirmed_count"]), ("HOLD", "", 0))
        self.assertIn(id_reader.STALE_RESULT_NOTE, result["reason"])
        guard = result["id_guard"]
        self.assertTrue(guard["stale"])
        self.assertEqual(guard["withdrawn"], {"0000000000aa": "repeated"})
        for row in result["channels"]:
            self.assertEqual((row["tag_id"], row["stale_tag_id"]), ("", "0000000000aa"))

    def test_broadcast_seen_in_an_earlier_measurement_is_old(self):
        self.sock.replies[TRACE] = b"0," + b",".join([b"NCAP"] * 16) + b"\n"
        once = payload(OTHER, counter=5)
        self.sock.captures = [(GOOD, MOD, once), MISS, MISS, (GOOD, MOD, once), MISS, MISS]
        with rf.CMP180("fake") as radio:
            first = radio.measure("RF1.1")
            second = radio.measure("RF1.2")
        self.assertEqual(first["channels"][0]["tag_id"], OTHER)
        self.assertFalse(first["id_guard"]["stale"])
        self.assertEqual(second["id_guard"]["withdrawn"], {OTHER: "seen_before"})
        self.assertEqual(second["channels"][0]["tag_id"], "")

    def test_same_broadcast_confirmed_on_two_channels_is_not_old(self):
        constant = payload()                                         # a tag whose broadcast never changes
        result = self.measure([(GOOD, MOD, constant)] * 3)
        self.assertEqual((result["status"], result["tag_id"]), ("OK", TAG))
        self.assertFalse(result["id_guard"]["stale"])

    def test_only_id_only_reading_asks_for_the_advertiser_address(self):
        self.measure([(GOOD, MOD, text) for text in fresh()])
        self.assertNotIn(ADDRESS, self.sock.commands)
        result = self.measure([(GOOD, MOD, text) for text in fresh(start=200)],
                              routing=dict(release=False, split=False, rx_only=True))
        self.assertEqual(extra_reads(self.sock.commands), [TRACE, ADDRESS] * 3)
        self.assertEqual(result["channels"][0]["raw"]["adv_address"], "#H020000000001")

    def test_hard_budget_skips_the_trace_when_time_is_short(self):
        captures = [(GOOD, MOD, text) for text in fresh()]
        with patch.object(id_reader, "HARD_MIN_SECONDS", 60):         # never enough time left
            hard = self.measure(captures, measure=dict(budget_s=.82, hard_budget=True))
        self.assertEqual(extra_reads(self.sock.commands), [])
        self.assertEqual((hard["status"], hard["tag_id"]), ("OK", TAG))
        self.assertEqual([row["id_check"]["trace"] for row in hard["channels"]], ["no_time"] * 3)
        self.assertEqual(id_reader.status()["asked"]["trace"], 0)
        id_reader.reset()                                             # the same broadcasts, read afresh
        with patch.object(id_reader, "HARD_MIN_SECONDS", 60):
            soft = self.measure(captures, measure=dict(budget_s=6.0))
        self.assertEqual(extra_reads(self.sock.commands), [TRACE] * 3)
        self.assertEqual([row["id_check"]["trace"] for row in soft["channels"]], ["match"] * 3)

    def test_hard_budget_reads_the_trace_when_there_is_time(self):
        result = self.measure(stuck(), measure=dict(budget_s=.82, hard_budget=True))
        self.assertEqual((result["status"], result["tag_id"]), ("OK", TAG))
        self.assertEqual(extra_reads(self.sock.commands), [TRACE] * 3)

    def test_hard_budget_needs_a_budget(self):
        with rf.CMP180("fake") as radio, self.assertRaises(ValueError):
            radio.measure("RF1.2", hard_budget=True)

    def test_unknown_trace_query_is_switched_off_and_reading_continues(self):
        self.sock.replies[TRACE] = b""                                # no reply ...
        send, receive = self.sock.sendall, self.sock.recv

        def sendall(data):
            if data.strip().decode() == TRACE:
                self.sock.error = '-113,"Undefined header"'           # ... and a command error in the queue
            send(data)
            if data.strip() == b"SYSTem:ERRor?":
                self.sock.error = '0,"No error"'

        def recv(size):
            if not self.sock.pending:                                 # a silent line, not a closed one
                raise TimeoutError
            return receive(size)

        with (patch.object(self.sock, "sendall", side_effect=sendall), patch.object(self.sock, "recv", side_effect=recv),
              patch.object(id_reader, "FIRST_SECONDS", .05), patch.object(id_reader, "TRACE_SECONDS", .05)):
            result = self.measure([(GOOD, MOD, text) for text in fresh()])
        self.assertEqual((result["status"], result["tag_id"]), ("OK", TAG))
        self.assertEqual(extra_reads(self.sock.commands), [TRACE])   # asked once, then left alone
        self.assertEqual(id_reader.status()["off_because"], {"trace": "unsupported"})
        self.assertEqual(result["id_guard"]["trace_enabled"], False)

    def test_duplicate_evidence_uses_the_packet_on_air(self):
        result = self.measure(stuck())
        row = result["channels"][0]
        on_air = bytes.fromhex(row["corrected_hex"])
        self.assertEqual(list(m1_rf_evidence._evidence(row)), [on_air, on_air[:6]])
        plain = self.measure([(GOOD, MOD, text) for text in fresh(start=200)])["channels"][0]
        self.assertEqual(list(m1_rf_evidence._evidence(plain))[0].hex(), plain["corrected_hex"])

    def test_report_keeps_the_trace_and_it_decodes_again(self):
        result = json.loads(json.dumps(self.measure(stuck())))        # as read back from report.json
        for row in result["channels"]:
            packet = id_reader.stored_packet(result, row)
            self.assertEqual(packet.hex(), row["corrected_hex"])
        broken = dict(result, fdev=[dict(r, reply_zlib_b64=None, int16_100hz_zlib_b64=None) for r in result["fdev"]])
        with self.assertRaisesRegex(ValueError, "未保存"):
            id_reader.stored_packet(broken, result["channels"][0])
        with self.assertRaisesRegex(ValueError, "频道不符"):
            id_reader.stored_packet(result, dict(result["channels"][0], channel=38))
        with self.assertRaisesRegex(ValueError, "缺少"):
            id_reader.stored_packet(dict(result, fdev=[]), result["channels"][0])

    def test_compact_trace_record_decodes_again(self):
        with patch.object(id_reader, "RAW_FIRST", 0):                 # store samples, not the reply text
            result = json.loads(json.dumps(self.measure([(GOOD, MOD, text) for text in fresh()])))
        self.assertTrue(all("int16_100hz_zlib_b64" in record for record in result["fdev"]))
        for row in result["channels"]:
            self.assertEqual(id_reader.stored_packet(result, row).hex(), row["corrected_hex"])

    def test_followup_accepts_an_id_that_came_from_the_trace(self):
        result = json.loads(json.dumps(self.measure(stuck())))
        m1_followup._valid_pass(result, TAG)
        with self.assertRaisesRegex(ValueError, "不一致"):
            m1_followup._valid_pass(result, OTHER)
        tampered = json.loads(json.dumps(result))
        tampered["fdev"] = []
        with self.assertRaisesRegex(ValueError, "波形"):
            m1_followup._valid_pass(tampered, TAG)


class Packaging(unittest.TestCase):
    def test_new_modules_are_in_the_field_build(self):
        script = (Path(__file__).resolve().parents[1] / "package_field.py").read_text(encoding="utf8")
        for module in ("fdev", "id_reader"):
            self.assertIn(f'"{module}"', script)

    def test_decoder_self_test(self):
        from ccl import fdev
        self.assertTrue(fdev.self_test(verbose=False))


if __name__ == "__main__":
    unittest.main()
