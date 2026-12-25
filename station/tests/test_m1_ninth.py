"""The ninth path (re-check after printing) and the first test on an instrument whose DPAYload is stuck.

Offline. The CMP180, the selector board and the JS320 are the in-memory devices of the other tests.
The PLC and the re-check client are real loopback connections.
"""

import json
from threading import Event
from unittest import TestCase

from ccl import m1_inspection as line, m1_rf_evidence, plc_tcp
import test_m1_inspection as acquisition
import test_m1_tcp as tcp
import test_verify_tcp as recheck
from test_cmp180_live import GOOD, MOD, TAG, TRACE, extra_reads, payload


OLD = payload("0000000000aa", counter=7)        # what DPAYload was stuck on
NINTH = ["RF1.6", "RF1.7", "RF1.8", "RF2.4", "RF2.5", "RF2.6", "RF2.7", "RF2.8"]
REQUEST, MATCH = recheck.REQUEST, recheck.MATCH


class StuckInstrument(TestCase):
    setUp = acquisition.Inspection.setUp
    instruments = acquisition.Inspection.instruments
    scan = acquisition.Inspection.scan

    def batch(self, *, silent=()):
        """Eight parts on an instrument that repeats OLD. For the slots in `silent` the trace holds no packet."""
        self.radio.captures = [
            (GOOD, MOD, OLD, None if slot in silent else payload(f"{slot:012x}", counter=10 * slot + n))
            for slot in range(1, 9) for n in range(3)]

    def test_first_test_reads_every_part_from_the_trace(self):
        self.batch()
        rows = self.scan()
        self.assertEqual(self.report["errors"], [])
        self.assertEqual([r["tag_id"] for r in rows], [f"{slot:012x}" for slot in range(1, 9)])
        self.assertEqual([r["code"] for r in rows], [0, 0, 0, 0, 0, 1, 0, 0])      # as on a healthy instrument
        self.assertEqual(rows[5]["reason"], "电压越限")
        self.assertEqual(extra_reads(self.radio.commands), [TRACE] * 24)
        for event in self.report["events"]:
            self.assertEqual(event["rf"]["id_guard"]["from_trace"], 3)
            self.assertFalse(event["rf"]["id_guard"]["stale"])
            self.assertEqual(event["rf"]["budget_s"] < .82, True)
        self.assertFalse(any(part.get("rf_duplicate") for part in self.report["slots"].values()))

    def test_old_broadcast_holds_the_part_with_its_own_reason(self):
        self.batch(silent=(3,))
        rows = self.scan()
        self.assertEqual(self.report["errors"], [])
        held = rows[2]
        self.assertEqual((held["status"], held["code"], held["tag_id"]), ("HOLD", None, ""))
        self.assertEqual(held["reason"], m1_rf_evidence.STALE_REASON)
        self.assertTrue(held["requires_review"])
        part = self.report["slots"][str(held["channel"])]
        self.assertEqual((part["rf_stale"], part["rf_duplicate"], part["status"]), (True, True, "HOLD"))
        self.assertEqual([r["code"] for r in rows], [0, 0, None, 0, 0, 1, 0, 0])
        self.assertEqual(self.report["events"][2]["rf"]["id_guard"]["withdrawn"], {"0000000000aa": "repeated"})

    def test_ninth_port_reads_the_tag_from_the_trace(self):
        self.radio.captures = [(GOOD, MOD, OLD, payload(counter=n)) for n in (1, 2, 3)]
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-9", self.stop)
        self.assertEqual(tag, TAG)
        report = acquisition.read(self.panel.root / folder / "report.json")
        self.assertEqual((report["port"], report["rf"]["port"], report["errors"]), ("RF2.4", "RF2.4", []))
        self.assertEqual(report["rf"]["id_guard"]["from_trace"], 3)

    def test_ninth_port_can_be_moved(self):
        self.radio.captures = [(GOOD, MOD, payload(counter=n)) for n in (1, 2, 3)]
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-10", self.stop, "RF2.5")
        self.assertEqual(tag, TAG)
        self.assertEqual([c for c in self.radio.commands if c.startswith("ROUT:BLU:")],
                         ['ROUT:BLU:MEAS:SPAT "RF2.5"', "ROUT:BLU:MEAS:SPAT?"])
        report = acquisition.read(self.panel.root / folder / "report.json")
        self.assertEqual((report["port"], report["rf"]["port"]), ("RF2.5", "RF2.5"))

    def test_ninth_port_is_never_a_first_test_port(self):
        self.assertEqual(line.VERIFY_PORTS, NINTH)
        self.assertEqual(line.VERIFY, "RF2.4")
        for port in ("RF1.1", "RF2.3", "RF2.9", "RF3.1", "rf2.4", "", None, 4):
            with self.subTest(port=port), self.assertRaises(ValueError):
                line.verify_id(self.panel, "read-11", self.stop, port)
        self.assertFalse(self.radio.commands)
        self.assertFalse(list(self.panel.root.glob("M1-verify-*")) if self.panel.root.exists() else [])
        wired = dict(self.cfg, rf_ports=self.cfg["rf_ports"] | {"1": "RF2.5"})
        with self.assertRaisesRegex(ValueError, "已接首测"):
            line.verify_port("RF2.5", wired)

    def test_ninth_port_old_broadcast_is_not_a_confirmation(self):
        first, second = payload(counter=1), payload(counter=2)
        # Channel 39 gets the bytes of channel 37 again and its trace holds no packet: old data.
        self.radio.captures = [(GOOD, MOD, first), (GOOD, MOD, second), (GOOD, MOD, first, None)]
        with self.instruments():
            tag, folder = line.verify_id(self.panel, "read-12", self.stop)
        self.assertFalse(tag)
        report = acquisition.read(self.panel.root / folder / "report.json")
        self.assertIn(m1_rf_evidence.STALE_REASON, report["errors"][0])
        self.assertTrue(report["rf"]["id_guard"]["stale"])


class NinthPathLine(TestCase):
    start = tcp.TcpWorkbench.start
    api = tcp.TcpWorkbench.api
    act = tcp.TcpWorkbench.act
    peer = tcp.TcpWorkbench.peer
    send = tcp.TcpWorkbench.send
    listen = tcp.TcpWorkbench.listen
    attach = tcp.TcpWorkbench.attach
    await_connection = tcp.TcpWorkbench.await_connection
    client = tcp.TcpWorkbench.client
    exchange = tcp.TcpWorkbench.exchange
    expect = tcp.TcpWorkbench.expect
    quiet = tcp.TcpWorkbench.quiet
    setUp = recheck.VerifyTcp.setUp
    verify_socket = recheck.VerifyTcp.verify_socket
    first_batch = recheck.VerifyTcp.first_batch

    def test_defaults(self):
        cfg = self.state["config"]
        self.assertEqual((cfg["verify_rf"], cfg["verify_notify"]), ("RF2.4", False))
        self.assertEqual(self.state["verify_ports"], NINTH)

    def test_file_from_an_older_version_gets_the_defaults_and_is_not_rewritten(self):
        old = {k: v for k, v in self.config.items() if k not in ("verify_rf", "verify_notify")}
        self.d.shutdown()
        self.d.server_close()
        path = self.root / "m1-line.local.json"
        original = json.dumps(old).encode()
        path.write_bytes(original)
        self.start()
        cfg = self.state["config"]
        self.assertEqual((cfg["verify_rf"], cfg["verify_notify"]), ("RF2.4", False))
        self.assertEqual(path.read_bytes(), original)
        self.act("save", config=old)                                  # a page that does not know the two fields
        self.assertEqual(self.state["config"]["verify_rf"], "RF2.4")

    def test_invalid_ninth_path_settings_are_refused(self):
        for change in (dict(verify_rf="RF1.1"), dict(verify_rf="RF2.3"), dict(verify_rf="RF2.9"),
                       dict(verify_rf=None), dict(verify_notify="yes"), dict(verify_notify=1)):
            with self.subTest(change=change):
                self.act("save", 400, config=self.config | change)
        self.assertEqual(self.api("state")["config"]["verify_rf"], "RF2.4")

    def test_recheck_runs_on_the_saved_port(self):
        self.config.update(verify_rf="RF2.5")
        self.first_batch()
        self.assertIn("RF2.5", self.state["message"])
        self.exchange(self.verify_socket(), REQUEST, MATCH)
        self.assertEqual(self.recheck.call_args.args[3], "RF2.5")
        done = self.api("state")["verification"]
        self.assertEqual((done["port"], done["state"], done["notify"]), ("RF2.5", "MATCH", False))
        self.assertIn("RF2.5", done["reason"])

    def test_plc_hears_nothing_unless_switched_on(self):
        plc = self.first_batch()
        self.exchange(self.verify_socket(), REQUEST, MATCH)
        self.quiet(plc)
        self.assertNotIn("PLC", self.api("state")["message"])

    def test_text_plc_gets_one_notice_per_recheck(self):
        self.config.update(verify_notify=True)
        plc = self.first_batch()
        verify = self.verify_socket()
        self.exchange(verify, REQUEST, MATCH)
        self.expect(plc, b"V10")
        self.assertIn("已通知 PLC", self.api("state")["message"])
        self.assertIn("已通知复核结果", self.api("state")["gateway"]["tcp_note"])
        self.exchange(verify, REQUEST, MATCH)                         # same number again: a query, no new notice
        self.quiet(plc)
        self.exchange(verify, b"V002,1,2,000000000001\n", b"V002,MISMATCH\r\n")
        self.expect(plc, b"V21")
        self.exchange(verify, b"V003,1,1,NA\r\n", b"V003,HOLD\r\n")
        self.expect(plc, b"V12")
        self.quiet(plc)
        self.exchange(plc, b"1", tcp.TEXT)                            # the PLC conversation is intact
        self.exchange(plc, b"ACK" + tcp.TEXT, b"ACK")

    def test_binary_plc_notice(self):
        self.config.update(verify_notify=True)
        self.listen("tcp_binary")
        plc = self.attach()
        self.exchange(plc, b"\x01", tcp.BINARY)
        self.exchange(plc, b"ACK" + tcp.BINARY, b"ACK")
        self.exchange(self.verify_socket(), REQUEST, MATCH)
        self.expect(plc, bytes([0x56, 1, 0]))
        self.quiet(plc)

    def test_websocket_plc_notice(self):
        self.config.update(verify_notify=True)
        self.listen("ws", "")
        self.act("arm")
        plc = self.peer("plc")
        result = self.send(plc, 1)
        self.send(plc, dict(trigger_id=result["trigger_id"], ack=result["results"]))
        self.exchange(self.verify_socket(), REQUEST, MATCH)
        notice = json.loads(plc.recv(timeout=4))
        self.assertEqual(set(notice), {"verify"})
        for key, value in dict(ok=True, request_id="V001", cycle=1, slot=1, state="MATCH",
                               tag_id="000000000001", qr="000000000001").items():
            self.assertEqual(notice["verify"][key], value)

    def test_no_notice_after_the_authorisation_was_withdrawn(self):
        self.config.update(verify_notify=True)
        plc = self.first_batch()
        verify = self.verify_socket()
        entered, release = Event(), Event()

        def read(*args):
            entered.set()
            release.wait(5)
            return "000000000001", "simulated"

        self.recheck.side_effect = read
        verify.sendall(REQUEST)
        try:
            self.assertTrue(entered.wait(2))
            self.act("disarm")
        finally:
            release.set()
        self.expect(verify, b"V001,LOCK\r\n")
        self.quiet(plc)
        self.assertIn("未能通知 PLC", self.api("state")["message"])

    def test_manual_recheck_never_reaches_the_plc(self):
        self.config.update(verify_notify=True)
        self.first_batch()
        self.act("disarm")
        self.act("close")
        self.act("verify", cycle=1, slot=1, qr="000000000001")
        if (worker := self.d.line.worker):
            worker.join(3)
        done = self.api("state")["verification"]
        self.assertEqual((done["state"], done["notify"], done["port"]), ("MATCH", False, "RF2.4"))
        self.assertNotIn("PLC", self.api("state")["message"])


class Notice(TestCase):
    def test_wire_format(self):
        for state, code in (("MATCH", 0), ("MISMATCH", 1), ("HOLD", 2)):
            record = dict(slot=8, state=state)
            self.assertEqual(plc_tcp.verify_notice(record, False), f"V8{code}".encode())
            self.assertEqual(plc_tcp.verify_notice(record, True), bytes([0x56, 8, code]))
        for record in (dict(slot=0, state="MATCH"), dict(slot=9, state="MATCH"), dict(slot=True, state="MATCH")):
            with self.assertRaises(ValueError):
                plc_tcp.verify_notice(record, False)
        with self.assertRaises(KeyError):
            plc_tcp.verify_notice(dict(slot=1, state="BUSY"), False)
