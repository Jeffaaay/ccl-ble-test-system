"""Real loopback PLC streams, workbench HTTP actions and synthetic M1 instrument calls."""

import json
from select import select
from socket import create_connection
from threading import Event
from time import monotonic, sleep
from unittest import TestCase

import test_m1_line as ws


LOCAL = "127.0.0.1"
TEXT = b"00100100"
BINARY = bytes([0, 0, 1, 0, 0, 1, 0, 0])


class TcpWorkbench(TestCase):
    setUp = ws.Workbench.setUp
    start = ws.Workbench.start
    api = ws.Workbench.api
    act = ws.Workbench.act
    peer = ws.Workbench.peer
    send = ws.Workbench.send

    def listen(self, protocol="tcp", ip=LOCAL):
        self.config.update(plc_protocol=protocol, plc_ip=ip)
        self.act("save", config=self.config)
        self.act("listen")
        self.assertTrue(self.state["gateway"]["running"])
        self.assertFalse(self.state["armed"])

    def await_connection(self, connected):
        deadline = monotonic() + 4
        while True:
            self.state = self.api("state")
            if self.state["gateway"]["plc"] is connected:
                return self.state["gateway"]["session"]
            if monotonic() > deadline:
                self.fail(f"PLC connection did not change to {connected}")
            sleep(.01)

    def client(self):
        return self.enterContext(create_connection((LOCAL, self.config["port"]), timeout=4))

    def attach(self, *, arm=True):
        plc = self.client()
        session = self.await_connection(True)
        self.assertTrue(session)
        self.assertIn(LOCAL, str(self.state["gateway"]["peer"]))
        self.assertIn("tcp_note", self.state["gateway"])
        self.assertFalse(self.state["armed"])
        if arm:
            self.act("arm", session=session)
            self.assertTrue(self.state["armed"])
        return plc

    def expect(self, sock, expected):
        data = bytearray()
        while len(data) < len(expected):
            block = sock.recv(len(expected) - len(data))
            self.assertTrue(block, f"Unexpected EOF after {bytes(data)!r}")
            data.extend(block)
        self.assertEqual(bytes(data), expected)

    def exchange(self, sock, request, expected):
        sock.sendall(request)
        self.expect(sock, expected)

    def quiet(self, sock):
        self.assertFalse(select([sock], [], [], .075)[0], "Unexpected data or dropped connection")

    def expect_closed(self, sock):
        try:
            data = sock.recv(1)
        except ConnectionError:
            return
        self.assertEqual(data, b"")

    def test_legacy_ws_file_switch_to_tcp_and_back(self):
        old = {k: v for k, v in self.config.items() if k not in ("plc_ip", "plc_protocol")}
        self.d.shutdown()
        self.d.server_close()
        (self.root / "m1-line.local.json").write_text(json.dumps(old), encoding="utf8")
        self.start()
        self.assertEqual(self.state["config"]["plc_protocol"], "ws")
        self.assertEqual(self.state["config"]["order"], old["order"])
        self.act("listen")
        self.act("arm")
        plc = self.peer("plc")
        first = self.send(plc, dict(trigger_id="test-old", trigger=1))
        self.assertEqual(first["results"], list(BINARY))
        self.send(plc, dict(trigger_id="test-old", ack=list(BINARY)))
        self.act("close")
        self.listen()
        client = self.attach()
        self.exchange(client, b"1", TEXT)
        self.exchange(client, b"ACK" + TEXT, b"ACK")
        self.act("close")
        self.assertFalse(self.state["armed"])
        self.assertFalse(self.state["gateway"]["running"])
        self.listen("ws", "")
        self.act("arm")
        result = self.send(self.peer("plc"), dict(trigger_id="test-old", trigger=1))
        self.assertEqual(result["state"], "ACK")
        self.assertEqual(self.measure.call_count, 2)
        self.assertEqual(self.state["stats"]["total"], 16)

    def test_config_requires_protocol_and_concrete_tcp_client(self):
        for protocol, ip in (("udp", LOCAL), ("tcp", ""), ("tcp", "0.0.0.0"), ("tcp", "localhost"),
                             ("tcp", "224.1.1.1"), ("tcp_binary", ""), ("tcp_binary", "255.255.255.255")):
            with self.subTest(protocol=protocol, ip=ip):
                self.act("save", 400, config=dict(self.config, plc_protocol=protocol, plc_ip=ip))
        blank = dict(self.config, plc_protocol="tcp", plc_ip=LOCAL, voltage_mode="",
                     v_min=None, v_max=None, dbm_min=None, dbm_max=None)
        self.act("save", 400, config=dict(blank, v_min=2.8))
        self.act("save", config=blank)
        self.act("listen")
        client = self.attach(arm=False)
        self.act("arm", 400, session=self.state["gateway"]["session"])
        self.exchange(client, b"1", b"LOCK")
        self.measure.assert_not_called()

    def test_client_ip_and_single_session_enforced(self):
        self.listen(ip="127.0.0.2")
        self.expect_closed(self.client())
        self.await_connection(False)
        self.act("arm", 400)
        self.act("close")
        self.listen()
        plc = self.attach()
        original = self.state["gateway"]["session"]
        self.expect_closed(self.client())
        state = self.api("state")
        self.assertTrue(state["armed"])
        self.assertEqual(state["gateway"]["session"], original)
        self.measure.assert_not_called()
        self.exchange(plc, b"1", TEXT)
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        self.measure.assert_called_once()

    def test_active_client_authorization_fragmented_ack_and_repeat(self):
        self.listen()
        self.act("arm", 400)
        plc = self.attach(arm=False)
        self.act("arm", 400)
        self.act("arm", 400, session="stale")
        self.exchange(plc, b"1", b"LOCK")
        self.measure.assert_not_called()
        self.act("arm", session=self.state["gateway"]["session"])
        self.act("manual", 400)
        self.act("save", 400, config=dict(self.config, plc_protocol="ws"))
        self.exchange(plc, b"1", TEXT)
        self.quiet(plc)
        batch = self.api("state")["pending"]
        self.assertEqual(batch["state"], "DONE")
        self.assertEqual([s["channel"] for s in batch["rows"]], list(range(8, 0, -1)))
        self.assertEqual([s["code"] for s in batch["rows"]], list(BINARY))
        self.exchange(plc, b"1", TEXT)
        self.measure.assert_called_once()
        self.assertEqual(self.api("state")["pending"], batch)
        for fragment in (b"A", b"CK0", b"010010"):
            plc.sendall(fragment)
            self.quiet(plc)
            self.assertEqual(self.api("state")["pending"], batch)
        self.exchange(plc, b"0", b"ACK")
        self.quiet(plc)
        self.assertIsNone(self.api("state")["pending"])
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        self.assertEqual(self.api("state")["stats"]["total"], 8)
        self.exchange(plc, b"1", TEXT)
        self.assertEqual(self.measure.call_count, 2)
        self.assertNotEqual(self.api("state")["pending"]["trigger_id"], batch["trigger_id"])
        self.exchange(plc, b"ACK" + TEXT, b"ACK")

    def test_unarmed_json_prefix_cannot_be_completed_after_arming(self):
        self.listen()
        plc = self.attach(arm=False)
        plc.sendall(b'{"trigger_id":"before-arm","trigger":')
        self.quiet(plc)
        self.act("arm", session=self.state["gateway"]["session"])
        self.exchange(plc, b"1}", b"LOCK")
        self.measure.assert_not_called()
        self.assertIsNone(self.api("state")["latest"])
        self.exchange(plc, b'{"trigger_id":"after-arm","trigger":1}', TEXT)
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        self.measure.assert_called_once()

    def test_binary_data_wrong_ack_and_same_batch_recovery(self):
        self.listen("tcp_binary")
        plc = self.attach()
        self.exchange(plc, b"\x01", BINARY)
        batch = self.api("state")["pending"]
        self.exchange(plc, b"ACK" + bytes(8), b"ERR")
        self.assertEqual(self.api("state")["pending"], batch)
        self.exchange(plc, b"\x01", BINARY)
        self.measure.assert_called_once()
        plc.sendall(b"ACK" + BINARY[:6])
        self.quiet(plc)
        self.exchange(plc, BINARY[6:], b"ACK")
        self.quiet(plc)
        state = self.api("state")
        self.assertIsNone(state["pending"])
        self.assertEqual(state["latest"]["state"], "ACK")

    def test_invalid_encoding_drops_stream_before_trailing_trigger(self):
        self.listen("tcp_binary")
        plc = self.attach()
        self.exchange(plc, b"1\x01", b"ERR")
        self.expect_closed(plc)
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        self.assertIsNone(self.state["latest"])
        self.measure.assert_not_called()

    def test_reconnect_requires_fresh_session_before_retrieving_result(self):
        self.listen()
        plc = self.attach()
        old = self.state["gateway"]["session"]
        self.exchange(plc, b"1", TEXT)
        saved = self.api("state")["pending"]
        plc.close()
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        again = self.attach(arm=False)
        new = self.state["gateway"]["session"]
        self.assertNotEqual(new, old)
        self.act("arm", 400, session=old)
        self.exchange(again, b"1", b"LOCK")
        self.assertEqual(self.api("state")["pending"], saved)
        self.act("arm", session=new)
        self.exchange(again, b"ACK" + TEXT, b"ERR")
        self.assertEqual(self.api("state")["pending"], saved)
        self.exchange(again, b"1", TEXT)
        self.assertEqual(self.api("state")["pending"], saved)
        self.exchange(again, b"ACK" + TEXT, b"ACK")
        self.assertIsNone(self.api("state")["pending"])
        self.measure.assert_called_once()

    def test_partial_ack_cancelled_on_disconnect(self):
        self.listen()
        plc = self.attach()
        self.exchange(plc, b"1", TEXT)
        saved = self.api("state")["pending"]
        plc.sendall(b"ACK" + TEXT[:-1])
        self.quiet(plc)
        plc.close()
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["pending"], saved)
        again = self.attach()
        self.exchange(again, b"1", TEXT)
        self.exchange(again, b"ACK" + TEXT, b"ACK")
        self.assertIsNone(self.api("state")["pending"])
        self.measure.assert_called_once()

    def test_lost_result_connection_does_not_repeat_the_physical_batch(self):
        entered, release = Event(), Event()

        def measure(*args):
            entered.set()
            release.wait(5)
            return ws.rows(), "simulated", 2150

        self.measure.side_effect = measure
        self.listen()
        plc = self.attach()
        plc.sendall(b"1")
        try:
            self.assertTrue(entered.wait(2))
            pending = self.api("state")["pending"]
            self.assertEqual(pending["state"], "BUSY")
            plc.close()
        finally:
            release.set()
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        deadline = monotonic() + 4
        while self.state["busy"] and monotonic() < deadline:
            sleep(.01)
            self.state = self.api("state")
        self.assertEqual(self.state["pending"]["trigger_id"], pending["trigger_id"])
        self.assertEqual(self.state["pending"]["state"], "DONE")
        again = self.attach()
        self.exchange(again, b"1", TEXT)
        self.exchange(again, b"ACK" + TEXT, b"ACK")
        self.measure.assert_called_once()

    def test_restart_reopens_pending_batch_without_retest(self):
        self.listen("tcp_binary")
        plc = self.attach()
        self.exchange(plc, b"\x01", BINARY)
        before = self.api("state")["pending"]
        plc.close()
        self.await_connection(False)
        self.d.shutdown()
        self.d.server_close()
        self.start()
        self.assertFalse(self.state["gateway"]["running"])
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["pending"], before)
        self.assertEqual(self.state["config"]["plc_protocol"], "tcp_binary")
        self.act("listen")
        recovered = self.attach()
        self.exchange(recovered, b"\x01", BINARY)
        self.exchange(recovered, b"ACK" + BINARY, b"ACK")
        self.assertIsNone(self.api("state")["pending"])
        self.measure.assert_called_once()

    def test_missing_id_fails_only_its_position_and_requires_exact_ack(self):
        readings = ws.rows()
        readings[4].update(code=None, status="HOLD", reason="身份未确认", tag_id="", power_dbm={})
        self.measure.side_effect = [(readings, "test-missing-id", 2000), (ws.rows(), "next", 2100)]
        self.listen()
        plc = self.attach()
        expected = b"00101100"
        self.exchange(plc, b"1", expected)
        state = self.api("state")
        batch = state["pending"]
        self.assertTrue(state["armed"])
        self.assertEqual(batch["state"], "DONE")
        self.assertEqual(state["stats"], dict(total=8, passed=5, failed=3, hold=0))
        self.assertEqual([r["code"] for r in batch["rows"]], [0, 0, 1, 0, 1, 1, 0, 0])
        missing = batch["rows"][4]
        self.assertEqual((missing["slot"], missing["status"], missing["tag_id"]), (5, "FAIL", ""))
        self.assertIn("身份未确认", missing["reason"])
        self.exchange(plc, b"ACK" + TEXT, b"ERR")
        self.assertEqual(self.api("state")["pending"], batch)
        self.exchange(plc, b"1", expected)
        self.measure.assert_called_once()
        self.exchange(plc, b"ACK" + expected, b"ACK")
        self.assertIsNone(self.api("state")["pending"])
        self.exchange(plc, b"1", TEXT)
        self.assertNotEqual(self.api("state")["pending"]["trigger_id"], batch["trigger_id"])
        self.assertEqual(self.measure.call_count, 2)
        self.exchange(plc, b"ACK" + TEXT, b"ACK")

    def test_acquisition_timeout_returns_eight_failures_without_fabricated_ids(self):
        self.measure.side_effect = TimeoutError("CMP180 连接超时")
        self.listen()
        plc = self.attach()
        self.exchange(plc, b"1", b"11111111")
        state = self.api("state")
        self.assertEqual(state["stats"], dict(total=8, passed=0, failed=8, hold=0))
        rows = state["pending"]["rows"]
        self.assertEqual([r["slot"] for r in rows], list(range(1, 9)))
        for row in rows:
            self.assertEqual((row["status"], row["code"], row["tag_id"]), ("FAIL", 1, ""))
            self.assertTrue(row["reason"])
        self.exchange(plc, b"ACK11111111", b"ACK")
        self.assertIsNone(self.api("state")["pending"])
        self.measure.assert_called_once()

    def test_binary_disconnected_instrument_replays_failures_after_reconnect(self):
        self.measure.side_effect = ConnectionRefusedError("仪器未连接")
        self.listen("tcp_binary")
        plc = self.attach()
        failed = b"\x01" * 8
        self.exchange(plc, b"\x01", failed)
        batch = self.api("state")["pending"]
        plc.close()
        self.await_connection(False)
        again = self.attach(arm=False)
        self.exchange(again, b"\x01", b"LOCK")
        self.act("arm", session=self.state["gateway"]["session"])
        self.exchange(again, b"\x01", failed)
        self.assertEqual(self.api("state")["pending"], batch)
        self.exchange(again, b"ACK" + failed, b"ACK")
        self.assertIsNone(self.api("state")["pending"])
        self.measure.assert_called_once()

    def test_invalid_rf_mapping_disarms_and_requires_manual_reset(self):
        readings = ws.rows()
        readings[4]["port"] = "RF2.4"
        self.measure.return_value = (readings, "test-hold", 2000)
        self.listen()
        plc = self.attach()
        self.exchange(plc, b"1", b"HOLD")
        self.state = self.api("state")
        held = self.state["pending"]
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["stats"]["hold"], 8)
        self.assertTrue(all(r["status"] == "HOLD" and r["code"] is None for r in held["rows"]))
        self.exchange(plc, b"ACK11111111", b"ERR")
        self.exchange(plc, b"1", b"LOCK")
        self.assertEqual(self.api("state")["pending"], held)
        self.act("arm", 400, session=self.state["gateway"]["session"])
        self.act("reset", trigger_id=held["trigger_id"])
        self.assertIsNone(self.state["pending"])
        self.assertEqual(self.state["latest"]["rows"], held["rows"])
        self.assertFalse(self.state["armed"])
        self.measure.assert_called_once()

    def test_tcp_first_scan_and_websocket_verification_share_the_instruments(self):
        self.listen()
        plc = self.attach()
        verify = self.peer("verify")
        self.exchange(plc, b"1", TEXT)
        first = self.api("state")["pending"]
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        entered, release = Event(), Event()

        def wait(*args):
            entered.set()
            release.wait(5)
            return "000000000001", "simulated"

        self.recheck.side_effect = wait
        verify.send(json.dumps(dict(request_id="verify-once", cycle=first["cycle"], slot=1, qr="000000000001")))
        try:
            self.assertTrue(entered.wait(2))
            self.exchange(plc, b"1", b"BUSY")
            self.measure.assert_called_once()
        finally:
            release.set()
        reply = json.loads(verify.recv(timeout=5))
        self.assertEqual(reply["state"], "MATCH")
        self.assertEqual(self.api("state")["stats"]["total"], 8)
