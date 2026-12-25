"""Per-product M2 decisions through the local panel, TCP PLC and simulated HP3561."""

import csv
import io
import json
from unittest import TestCase
from unittest.mock import patch

import test_m2_line as paired
import test_m2_tcp as tcp


class Decisions(TestCase):
    serve = tcp.TcpPairs.serve
    get = tcp.TcpPairs.get
    action = tcp.TcpPairs.action
    feed = tcp.TcpPairs.feed
    ask = tcp.TcpPairs.ask
    listen = tcp.TcpPairs.listen
    scanner = tcp.TcpPairs.scanner
    await_connection = tcp.TcpPairs.await_connection
    attach = tcp.TcpPairs.attach
    exchange = tcp.TcpPairs.exchange

    def setUp(self):
        tcp.TcpPairs.setUp(self)
        self.config.update(r_min=0, r_max=10)

    def legacy_mark(self, index):
        key = self.state["pending"][index]["scan_id"]
        with self.desk.line.store._db(write=True) as db:
            db.execute("INSERT INTO battery_marks VALUES (?,?)", (key, "2026-12-23T12:00:00+08:00"))
        self.state = self.get("state")

    def rejected_mark(self, index, missing=True, **changes):
        fields = dict(scan_id=self.state["pending"][index]["scan_id"], slot=self.config["order"][index],
                      missing=missing, queue_version=self.state["queue_version"])
        return self.action("mark_missing", 400, **(fields | changes))

    def test_slot_three_legacy_mark_history_and_next_batch_without_ack(self):
        # Eighth scan -> slot 3 -> HP channel 06. The next eight have independent marks.
        self.config["order"] = [2, 1, 4, 5, 6, 7, 8, 3]
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach(arm=False)
        self.legacy_mark(7)
        self.assertIs(self.state["pending"][7]["battery_missing"], True)
        self.action("arm", session=self.state["gateway"]["session"])
        self.hp.data = paired.scan().replace(b"+6.000E-3", b"+1.000E+10")
        self.exchange(plc, b"1", b"00100000")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)
        state = self.get("state")
        self.assertEqual(state["latest"]["state"], "ACK")
        self.assertEqual([state["stats"][k] for k in ("passed", "failed", "hold")], [7, 1, 0])
        self.assertEqual(state["waiting"], 8)
        self.assertFalse(any(row["battery_missing"] for row in state["pending"]))
        self.hp.data = paired.scan(1)
        self.exchange(plc, b"1", b"00000000")
        self.exchange(plc, b"ACK00100000", b"ERR")
        self.exchange(plc, b"ACK00000000", b"ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)
        history = self.get("history?day=" + state["today"])["rows"]
        by_id = {r["scan_id"]: r for r in history}
        self.assertEqual(len(by_id), 16)
        self.assertEqual(by_id["s16"]["code"], 0)
        row = by_id["s8"]
        self.assertEqual([row[k] for k in ("slot", "qr1", "qr2", "mohm", "status", "code")],
                         [3, "A8", "B8", None, "FAIL", 1])
        self.assertIn("缺电池", row["reason"])
        raw = self.get("export?day=" + state["today"])
        exported = {r["扫码事件ID"]: r for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))}
        self.assertEqual([exported["s8"][k] for k in ("槽位", "二维码1", "二维码2", "内阻(mΩ)", "状态", "结果码")],
                         ["3", "A8", "B8", "", "FAIL", "1"])
        self.assertEqual(float(exported["s16"]["电压(V)"]), 3.1)
        self.assertEqual(float(exported["s16"]["内阻(mΩ)"]), 7)

    def test_confirmed_missing_takes_priority_over_noread_and_one_code(self):
        scanner = self.scanner(self.listen())
        self.ask(scanner, scan_id="s1", qr1="NA", qr2="NA")
        self.ask(scanner, scan_id="s2", qr1="A2", qr2="NA")
        self.feed(scanner, 3, 9)
        self.state = self.get("state")
        self.legacy_mark(0)
        self.legacy_mark(1)
        self.hp.data = paired.scan().replace(b"+7.000E-3", b"+1.000E+10")
        plc = self.attach()
        self.exchange(plc, b"1", b"11000000")
        rows = self.get("state")["latest"]["rows"]
        self.assertEqual([r["qr1"] for r in rows[:2]], ["A2", "NA"])
        self.assertTrue(all("缺电池" in r["reason"] for r in rows[:2]))

    def test_legacy_mark_alone_fails_only_that_product_with_otherwise_valid_readings(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        self.state = self.get("state")
        self.legacy_mark(2)
        plc = self.attach()
        self.exchange(plc, b"1", b"00100000")
        row = self.get("state")["latest"]["rows"][2]
        self.assertIn("缺电池", row["reason"])
        self.assertEqual((row["volts"], row["mohm"], row["code"]), (3.1, 6, 1))

    def test_removed_mark_action_cannot_add_or_cancel_even_with_current_queue(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        old = self.get("state")["queue_version"]
        self.feed(scanner, 9, 17)
        self.state = self.get("state")
        for change in ({}, dict(scan_id="s9"), dict(slot=1), dict(queue_version=old),
                       dict(stamp="stale"), dict(confirmed=False), dict(missing=1)):
            with self.subTest(change=change):
                self.rejected_mark(0, **change)
        self.assertFalse(any(r["battery_missing"] for r in self.get("state")["pending"]))
        self.legacy_mark(0)
        self.rejected_mark(0, False)
        self.assertIs(self.get("state")["pending"][0]["battery_missing"], True)
        plc = self.attach()
        self.rejected_mark(0)
        self.exchange(plc, b"1", b"01000000")
        self.state = self.get("state")
        self.rejected_mark(0)
        self.action("disarm")
        self.rejected_mark(0)
        self.assertEqual(self.state["pending"][0]["scan_id"], "s9")
        self.assertFalse(self.get("state")["pending"][0]["battery_missing"])
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_pending_mark_survives_restart_but_never_transfers_after_clearing(self):
        self.action("save", config=self.config)
        self.action("scan", scan_id="old", qr1="A", qr2="B")
        self.legacy_mark(0)
        self.desk.shutdown()
        self.desk.server_close()
        self.desk = self.serve(paired.desk.Desk(self.root, "test"))
        self.state = self.get("state")
        self.assertIs(self.state["pending"][0]["battery_missing"], True)
        self.action("clear_queue", queue_version=self.state["queue_version"])
        self.action("scan", scan_id="new", qr1="A", qr2="B")
        self.assertIs(self.state["pending"][0]["battery_missing"], False)
        self.rejected_mark(0, scan_id="old")
        self.assertFalse(self.hp.commands)

    def test_out_of_limits_and_code_defects_keep_all_reasons(self):
        self.config.update(r_min=2, r_max=8)
        scanner = self.scanner(self.listen())
        self.ask(scanner, scan_id="s1", qr1="NA", qr2="NA")  # slot 2, low V
        self.ask(scanner, scan_id="s2", qr1="A2", qr2="B2")  # slot 1, upper R boundary
        self.feed(scanner, 3, 8)
        self.ask(scanner, scan_id="s8", qr1="A2", qr2="B8")  # slot 8, low R
        self.hp.data = paired.scan().replace(b"+3.100E+0,07", b"+3.099E+0,07")
        plc = self.attach()
        self.exchange(plc, b"1", b"11000001")
        state = self.get("state")
        self.assertEqual(state["stats"]["failed"], 3)
        rows = state["latest"]["rows"]
        for row in (rows[0], rows[7]):
            self.assertIn("内阻", row["reason"])
            self.assertIn("重复", row["reason"])
        self.assertIn("电压", rows[1]["reason"])
        self.assertIn("未识别", rows[1]["reason"])

    def test_mixed_defects_always_return_per_slot_results(self):
        scanner = self.scanner(self.listen())
        self.ask(scanner, scan_id="s1", qr1="NA", qr2="NA")  # slot 2
        self.feed(scanner, 2, 5)
        self.ask(scanner, scan_id="s5", qr1="A3", qr2="B5")  # slots 3 and 5
        self.feed(scanner, 6, 9)
        self.hp.data = (paired.scan()
                        .replace(b"+3.100E+0,05", b"+3.300E+0,05")  # slot 4, voltage NG
                        .replace(b"+3.000E-3", b"+1.000E+10")  # slot 6, measurement failure
                        .replace(b"+3.100E+0,02", b"+0.000E+0,02"))  # slot 7, zero volts
        plc = self.attach()
        self.exchange(plc, b"1", b"01111110")
        state = self.get("state")
        self.assertEqual([r["code"] for r in state["latest"]["rows"]], [0, 1, 1, 1, 1, 1, 1, 0])
        self.assertTrue(state["armed"])
        self.assertEqual([state["stats"][k] for k in ("passed", "failed", "hold")], [2, 6, 0])

    def test_unmarked_single_channel_failure_returns_one_without_claiming_missing_battery(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        self.hp.data = paired.scan().replace(b"+6.000E-3", b"+1.000E+10")
        plc = self.attach()
        self.exchange(plc, b"1", b"00100000")
        row = self.get("state")["latest"]["rows"][2]
        self.assertEqual((row["volts"], row["mohm"], row["code"]), (None, None, 1))
        self.assertIn("测量失败", row["reason"])
        self.assertNotIn("缺电池", row["reason"])

    def test_seven_invalid_channels_are_not_a_broken_batch(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        self.hp.data = (paired.scan()
                        .replace(b"+8.000E-3", b"+1.000E+10")
                        .replace(b"+3.100E+0,07", b"+1.000E+10,07")
                        .replace(b"+6.000E-3", b"+1.000E+9")
                        .replace(b"+3.100E+0,05", b"+1.000E+9,05")
                        .replace(b"+3.100E+0,04", b"+0.000E+0,04")
                        .replace(b"+3.000E-3", b"+0.000E-3")
                        .replace(b"+2.000E-3", b"-2.000E-3"))
        plc = self.attach()
        self.exchange(plc, b"1", b"11111110")
        rows = self.get("state")["latest"]["rows"]
        self.assertEqual([r["status"] for r in rows], ["FAIL"] * 7 + ["PASS"])
        self.assertEqual([(r["volts"], r["mohm"]) for r in rows],
                         [(None, None), (None, None), (3.1, None), (None, None),
                          (0, 4), (3.1, 0), (3.1, -2), (3.1, 1)])

    def test_previous_batch_duplicate_fails_current_product_without_rewriting_history(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        plc = self.attach()
        self.exchange(plc, b"1", b"00000000")
        self.ask(scanner, scan_id="s9", qr1="A9", qr2="A2")
        self.feed(scanner, 10, 17)
        self.hp.data = paired.scan(1)
        self.exchange(plc, b"1", b"01000000")
        history = self.get("history?day=" + self.state["today"])["rows"]
        by_id = {r["scan_id"]: r for r in history}
        self.assertEqual((by_id["s2"]["code"], by_id["s9"]["code"]), (0, 1))
        self.assertIn("重复", by_id["s9"]["reason"])

    def test_all_valid_out_of_limits_return_eight_ones(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        self.hp.data = paired.scan().replace(b"+3.100E+0", b"+3.301E+0")
        plc = self.attach()
        self.exchange(plc, b"1", b"11111111")
        state = self.get("state")
        self.assertEqual(state["stats"]["failed"], 8)
        self.assertEqual(state["hp_warning"], "")

    def test_all_invalid_readings_return_eight_ones_and_warn_even_on_repeated_scan(self):
        scanner = self.scanner(self.listen())
        plc = self.attach()
        failed = paired.scan().replace(b"+3.100E+0", b"+1.000E+10")
        zero = paired.scan().replace(b"+3.100E+0", b"+0.000E+0")
        overrange = paired.scan().replace(b"+3.100E+0", b"+1.000E+9")
        mixed = (zero.replace(b"+8.000E-3", b"+1.000E+10")
                 .replace(b"+7.000E-3", b"+1.000E+9")
                 .replace(b"+6.000E-3,+0.000E+0", b"-6.000E-3,+3.100E+0")
                 .replace(b"+5.000E-3,+0.000E+0", b"+0.000E-3,+3.100E+0"))
        reordered = b"\n".join(reversed(failed.splitlines())) + b"\n"
        for i, data in enumerate((failed, failed, reordered, zero, overrange, mixed, mixed)):
            with self.subTest(case=i):
                self.feed(scanner, 8*i+1, 8*i+9)
                self.hp.data = data
                self.exchange(plc, b"1", b"11111111")
                self.exchange(plc, b"ACK00000000", b"ERR")
                self.exchange(plc, b"ACK11111111", b"ACK")
                self.exchange(plc, b"1", b"ERR")
                state = self.get("state")
                batch = state["latest"]
                self.assertTrue(state["armed"])
                self.assertEqual(batch["state"], "ACK")
                self.assertEqual(state["stats"]["failed"], 8*(i+1))
                self.assertEqual(state["stats"]["hold"], 0)
                self.assertTrue(all(r["status"] == "FAIL" and r["code"] == 1 for r in batch["rows"]))
                self.assertIn("八路均无有效读数", state["hp_warning"])
                repeated = i in (1, 2, 6)
                self.assertEqual("重复" in state["hp_warning"], repeated)
                path, = self.desk.panel.root.glob(f"M2-{batch['cycle']}-*/report.json")
                report = json.loads(path.read_text(encoding="utf8"))
                self.assertEqual(report["errors"], [])
                self.assertEqual(report["hp_warning"], state["hp_warning"])
                self.assertEqual(report["freshness"] == "possible_repeat", repeated)
                self.assertEqual((path.parent / "hp.raw").read_bytes(), data)
                self.assertEqual(self.hp.commands, paired.HP_COMMANDS * (i+1))
        self.feed(scanner, 57, 65)
        self.hp.data = paired.scan()
        self.exchange(plc, b"1", b"00000000")
        self.assertEqual(self.get("state")["hp_warning"], "")

    def test_even_one_valid_but_out_of_limits_reading_blocks_a_repeat(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        self.hp.data = (paired.scan().replace(b"+3.100E+0", b"+1.000E+10")
                        .replace(b"+1.000E+10,06", b"+3.400E+0,06"))
        plc = self.attach()
        self.exchange(plc, b"1", b"11111111")
        self.assertEqual(self.get("state")["hp_warning"], "")
        self.exchange(plc, b"1", b"HOLD")
        state = self.get("state")
        self.assertFalse(state["armed"])
        self.assertEqual(state["hp_warning"], "")
        self.assertEqual(state["stats"]["hold"], 8)
        for row in state["latest"]["rows"]:
            self.assertIn("重复", row["reason"])
            self.assertEqual((row["status"], row["code"], row["volts"], row["mohm"]),
                             ("HOLD", None, None, None))

    def test_malformed_frame_overrides_mark_and_all_invalid_readings(self):
        scanner = self.scanner(self.listen())
        plc = self.attach(arm=False)
        failed = paired.scan().replace(b"+3.100E+0", b"+1.000E+10")
        malformed = failed.replace(b"+6.000E-3", b"invalid")
        for i, data in enumerate((malformed, malformed, failed.replace(b",06", b",07"),
                                  failed.replace(b",06", b",09"), failed + b"extra\n")):
            with self.subTest(case=i):
                self.feed(scanner, 8*i+1, 8*i+9)
                self.state = self.get("state")
                self.legacy_mark(2)
                self.hp.data = data
                self.action("arm", session=self.state["gateway"]["session"])
                self.exchange(plc, b"1", b"HOLD")
                self.state = self.get("state")
                self.assertFalse(self.state["armed"])
                self.assertEqual(self.state["hp_warning"], "")
                batch = self.state["latest"]
                self.assertEqual([r["status"] for r in batch["rows"]], ["HOLD"] * 8)
                self.assertEqual([r["code"] for r in batch["rows"]], [None] * 8)
                self.action("ack", trigger_id=batch["trigger_id"])

    def test_communication_failure_holds_even_confirmed_missing_slot(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        self.state = self.get("state")
        self.legacy_mark(2)
        plc = self.attach()
        with patch("ccl.m23_live._hp_capture", side_effect=TimeoutError("simulated timeout")):
            self.exchange(plc, b"1", b"HOLD")
        state = self.get("state")
        self.assertFalse(state["armed"])
        self.assertEqual(state["hp_warning"], "")
        self.assertEqual(state["stats"]["hold"], 8)
        self.assertTrue(all(r["code"] is None for r in state["latest"]["rows"]))
