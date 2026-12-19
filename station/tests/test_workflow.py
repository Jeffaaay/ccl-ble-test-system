"""End-to-end checks of pure station logic, using no sockets or hardware."""

import unittest
from dataclasses import replace
from unittest.mock import Mock, call, patch

from ccl.inkjet import field_packet
from ccl.model import read_profile
from ccl.plc import Frame, Kind
from ccl.simulator import SimBench
from ccl.workflow import execute, result_for


class WorkflowTest(unittest.TestCase):
    cycle = 0xABC

    def setUp(self):
        self.cfg = read_profile()
        self.bench = SimBench(self.cycle, self.cfg, "normal")

    def batch(self, machine, mask=0xFF, **options):
        req = Frame(Kind.START, machine, self.cycle, mask)
        report = execute(req, self.cfg, self.bench, **options)
        reply = result_for(req, report)
        self.assertEqual((reply.machine, reply.cycle, reply.mask), (machine, self.cycle, mask))
        return {row["slot"]: row for row in report["slots"]}, reply

    def test_empty_carrier_triggers_no_devices(self):
        for machine in (1, 2, 3):
            with self.subTest(machine=machine):
                self.bench = Mock(spec=SimBench)
                rows, result = self.batch(machine, 0)
                self.assertEqual(rows, {})
                self.assertEqual(result, Frame(Kind.RESULT, machine, self.cycle))
                self.assertEqual(self.bench.mock_calls, [])

    def test_all_occupancy_masks_preserve_slot_numbers(self):
        for machine in (1, 2, 3):
            for mask in range(256):
                with self.subTest(machine=machine, mask=mask):
                    self.bench = SimBench(self.cycle, self.cfg, "normal")
                    rows, reply = self.batch(machine, mask)
                    slots = [n + 1 for n in range(8) if mask & (1 << n)]
                    self.assertEqual(list(rows), slots)
                    self.assertEqual((reply.hold, reply.ng, reply.mark), (0, 0, 0))
                    printed = [s for s, _ in self.bench.sent]
                    self.assertEqual(printed, slots if machine == 1 else [])

    def test_non_start_rejected_before_sampling(self):
        self.bench = Mock(spec=SimBench)
        with self.assertRaises(ValueError):
            execute(Frame(Kind.BUSY, 1, self.cycle, 0xFF), self.cfg, self.bench)
        self.assertEqual(self.bench.mock_calls, [])

    def test_duplicate_ids_block_both_slots_on_all_machines(self):
        for machine in (1, 2, 3):
            with self.subTest(machine=machine):
                self.bench = SimBench(self.cycle, self.cfg, "duplicate")
                rows, reply = self.batch(machine, 0x23)  # slots 1, 2, 6
                self.assertEqual((reply.hold, reply.ng, reply.mark), (0x22, 0, 0))
                self.assertEqual(rows[1]["status"], "OK")
                self.assertEqual([s for s, _ in self.bench.sent], [1] if machine == 1 else [])

    def test_history_check_includes_second_cell(self):
        for machine in (1, 2, 3):
            with self.subTest(machine=machine):
                self.bench = SimBench(self.cycle, self.cfg, "normal")
                seen = self.bench.tag(8)
                if machine == 2:
                    seen = self.bench.read_cells(8)[1]
                _, reply = self.batch(machine, 0x80, seen=lambda value: value == seen)
                self.assertEqual(reply.hold, 0x80)
                self.assertEqual(self.bench.sent, [])

    def test_m1_selects_and_disconnects_each_slot_before_the_next(self):
        bench = self.bench
        selections = []
        capture = bench.capture
        measure = bench.measure

        def observe_capture(slot, attempt, port):
            selections.append(bench.board.slots)
            return capture(slot, attempt, port)

        def observe_measure(slot):
            self.assertEqual(bench.board.slots, ())
            sample = measure(slot)
            self.assertEqual(bench.board.slots, ())
            return sample

        with patch.object(bench, "capture", observe_capture), patch.object(bench, "measure", observe_measure):
            rows, _ = self.batch(1)
        self.assertEqual(selections, [(1,), (2,), (3,), (4,), (5,), (6,), (7,), (8,)])
        self.assertEqual(bench.now_ms, 8 * self.cfg["station1"]["voltage_window_ms"])
        self.assertEqual(len({p["values"]["wave_v"] for p in rows.values()}), 8)

    def test_m1_disconnected_after_capture_error(self):
        with patch.object(self.bench, "capture", side_effect=OSError):
            with self.assertRaises(OSError):
                self.batch(1, 0x81)
        self.assertEqual(self.bench.board.slots, ())
        self.assertEqual(self.bench.sent, [])

    def test_m1_sequential_capture_with_holes_preserves_slot_fields(self):
        with patch.object(self.bench, "measure", wraps=self.bench.measure) as measure:
            rows, reply = self.batch(1, 0x95)
        self.assertEqual(measure.call_args_list, [call(1), call(3), call(5), call(8)])
        self.assertEqual(list(rows), [1, 3, 5, 8])
        self.assertEqual((reply.hold, reply.ng), (0, 0))
        self.assertEqual(
            self.bench.sent,
            [(s, field_packet(f"0000000abc{s:02x}")) for s in (1, 3, 5, 8)],
        )
        for step, (slot, row) in enumerate(rows.items(), 1):
            values = row["values"]
            self.assertEqual(row["code"], self.bench.tag(slot))
            self.assertEqual(values["serial"], self.cfg["station1"]["js_serials"][0])
            self.assertEqual(values["step"], step)
            self.assertEqual(row["attempts"][0]["port"], self.cfg["station1"]["ports"][slot - 1])
            self.assertEqual(values["min_v"], min(values["wave_v"]))
            self.assertEqual(values["qr"], values["reread"])
            self.assertEqual(values["sent_code"], row["code"])

    def test_m1_duplicate_or_missing_capture_aborts_before_printing(self):
        a = self.bench.measure(1)
        for response in (a, None, [a]):
            with self.subTest(response=response):
                with patch.object(self.bench, "measure", side_effect=[a, response]):
                    with self.assertRaises(ValueError):
                        self.batch(1, 0x11)
                self.assertEqual(self.bench.sent, [])

    def test_m1_bad_binding_data_or_timing_never_prints(self):
        a = self.bench.measure(1)
        b = self.bench.measure(5)
        for change in (
            {"cycle": self.cycle - 1}, {"attempt": 2}, {"port": b.port},
            {"js_serial": "OTHER-JS"}, {"wave_v": ()}, {"wave_v": (False,)},
            {"wave_v": (float("nan"),)}, {"elapsed_ms": -1}, {"elapsed_ms": float("nan")},
            {"powers": (-12.0, -12.0)}, {"powers": (-12.0, -12.0, float("inf"))},
            {"corrected_payloads": a.corrected_payloads[:2]},
            {"corrected_payloads": a.corrected_payloads[:2] + b.corrected_payloads[2:]},
        ):
            with self.subTest(change=change):
                with patch.object(self.bench, "measure", return_value=replace(a, **change)):
                    _, reply = self.batch(1, 1)
                self.assertEqual((reply.hold, reply.ng), (1, 0))
                self.assertEqual(self.bench.sent, [])

    def test_m1_unusable_waveforms_block_print_even_if_rf_passes(self):
        sample = self.bench.measure(1)
        for wave in (
            (3.2,), (3.2, 3.1), (3.2,) * 48, (0.0,) * 48,
            (3.2, 0.0, 3.2), (3.2, -0.1, 3.2),
        ):
            with self.subTest(wave=wave):
                with patch.object(self.bench, "measure", return_value=replace(sample, wave_v=wave)):
                    _, reply = self.batch(1, 1)
                self.assertEqual((reply.hold, reply.ng), (1, 0))
                self.assertEqual(self.bench.sent, [])

    def test_m1_retry_preserves_first_voltage_and_verifies_only_after_sending(self):
        self.bench = SimBench(self.cycle, self.cfg, "mixed")
        first_wave = self.bench.measure(2).wave_v
        with patch.object(self.bench, "retest", wraps=self.bench.retest) as retest:
            rows, reply = self.batch(1, 0x06)
        self.assertEqual(retest.call_args_list, [call(2, 2), call(3, 2)])
        self.assertEqual(rows[2]["values"]["wave_v"], first_wave)
        self.assertEqual(rows[2]["attempts"][1]["port"], self.cfg["station1"]["retest"])
        self.assertEqual(rows[2]["status"], "OK")
        self.assertEqual(self.bench.sent, [(2, field_packet(self.bench.tag(2)))])
        self.assertEqual((reply.ng, reply.hold, reply.mark), (4, 0, 0))

    def test_m1_retry_cannot_substitute_another_identity(self):
        self.bench = SimBench(self.cycle, self.cfg, "mixed")
        foreign = self.bench.retest(4, 2)
        with patch.object(self.bench, "retest", return_value=replace(foreign, slot=3)):
            rows, reply = self.batch(1, 4)
        self.assertEqual(rows[3]["code"], self.bench.tag(3))
        self.assertEqual(reply.hold, 4)
        self.assertEqual(self.bench.sent, [])

    def test_m1_timeout_respects_retry_limit(self):
        for retries in (0, 1, 3):
            with self.subTest(retries=retries):
                self.cfg["station1"]["retests"] = retries
                self.bench = SimBench(self.cycle, self.cfg, "timeout")
                rows, reply = self.batch(1, 4)
                self.assertEqual(len(rows[3]["attempts"]), retries + 1)
                self.assertEqual((reply.hold, reply.ng), (4, 0))
                self.assertEqual(self.bench.sent, [])

    def test_m1_lost_receipt_stops_queue_without_resending(self):
        self.bench = SimBench(self.cycle, self.cfg, "no_ack")
        with patch.object(self.bench, "verify", wraps=self.bench.verify) as verify:
            rows, reply = self.batch(1)
        self.assertEqual([s for s, _ in self.bench.sent], [1, 2, 3])
        self.assertEqual(verify.call_args_list, [call(1), call(2)])
        self.assertEqual((reply.hold, reply.ng), (0xFC, 0))
        self.assertIn("sent_code", rows[3]["values"])
        self.assertNotIn("sent_code", rows[4]["values"])

    def test_m1_rejected_or_corrupt_receipt_cannot_trigger_verification(self):
        for ack, state in (
            (bytes.fromhex("8B A1 06 00 02 2E"), "接收被拒"),
            (bytes.fromhex("8B A1 06 00 01 00"), "结果未知"),
        ):
            with self.subTest(ack=ack), patch.object(self.bench, "send_field", return_value=ack) as send:
                with patch.object(self.bench, "verify") as verify:
                    rows, reply = self.batch(1, 0x81)
                send.assert_called_once()
                verify.assert_not_called()
                self.assertEqual(rows[1]["values"]["print_state"], state)
                self.assertEqual(reply.hold, 0x81)

    def test_m1_failed_verification_blocks_next_label(self):
        good = self.bench.verify(1)
        for change in ({"slot": 2}, {"cycle": self.cycle - 1},
                       {"qr": self.bench.tag(2)}, {"tag": self.bench.tag(2)}):
            with self.subTest(change=change):
                self.bench = SimBench(self.cycle, self.cfg, "normal")
                with patch.object(self.bench, "verify", return_value=replace(good, **change)):
                    _, reply = self.batch(1, 3)
                self.assertEqual(reply.hold, 3)
                self.assertEqual([s for s, _ in self.bench.sent], [1])

    def test_m1_grade_separate_from_code_match(self):
        good = self.bench.verify(1)
        for change, status in (
            ({"grade_ok": False}, "NG"), ({"grade_ok": "NG"}, "HOLD"),
            ({"grade_ok": None}, "HOLD"), ({"qr": ""}, "HOLD"), ({"tag": ""}, "HOLD"),
        ):
            with self.subTest(change=change):
                with patch.object(self.bench, "verify", return_value=replace(good, **change)):
                    rows, _ = self.batch(1, 1)
                self.assertEqual(rows[1]["status"], status)

    def test_m2_reverse_scan_uses_channel_not_row_order(self):
        self.cfg["station2"]["channels"] = [12, 6, 9, 5, 1, 2, 8, 4]
        self.bench = SimBench(self.cycle, self.cfg, "mixed")
        rows, reply = self.batch(2, 0x4D)
        self.assertEqual([r["values"]["channel"] for r in rows.values()], [12, 9, 5, 8])
        self.assertEqual(rows[3]["values"]["ohms"], 10.0)
        self.assertEqual(rows[4]["values"]["volts"], 2.2)
        self.assertEqual(rows[7]["values"]["electrical"], "OK")
        self.assertEqual((reply.ng, reply.hold, reply.mark), (0x0C, 0x40, 0x0C))
        self.assertEqual(self.bench.sent, [])

    def test_m2_missing_channel_cannot_be_filled_by_another_slot(self):
        self.bench = SimBench(self.cycle, self.cfg, "timeout")
        with patch.object(self.bench, "read_cells") as read:
            with self.assertRaises(ValueError):
                self.batch(2, 0x0F)
            read.assert_not_called()

    def test_m3_one_port_at_a_time_with_signed_correction(self):
        self.cfg["station3"]["ports"] = list(range(8, 0, -1))
        self.cfg["limits"]["correction_db"][0] = -0.5
        self.bench = SimBench(self.cycle, self.cfg, "mixed")
        with patch.object(self.bench, "read_power", wraps=self.bench.read_power) as read:
            rows, reply = self.batch(3, 0x45)
        self.assertEqual(read.call_args_list, [call(1, 8), call(3, 6), call(7, 2)])
        self.assertAlmostEqual(rows[1]["values"]["dbm"], -14.0)
        self.assertEqual((reply.ng, reply.hold, reply.mark), (4, 0x40, 4))
        self.assertEqual(self.bench.sent, [])

    def test_m3_timeout_does_not_borrow_previous_power(self):
        self.bench = SimBench(self.cycle, self.cfg, "timeout")
        rows, reply = self.batch(3, 0x0E)
        self.assertEqual((reply.ng, reply.hold, reply.mark), (0, 4, 0))
        self.assertNotIn("dbm", rows[3]["values"])
        self.assertIn("dbm", rows[4]["values"])

    def test_m2_m3_whitespace_is_not_a_code(self):
        with patch.object(self.bench, "read_cells", return_value=("abc", "   ")):
            _, reply = self.batch(2, 1)
            self.assertEqual(reply.hold, 1)
        with patch.object(self.bench, "read_code", return_value="  "):
            _, reply = self.batch(3, 1)
            self.assertEqual(reply.hold, 1)
