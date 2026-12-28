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
        first = self.send(plc, 1)
        self.assertEqual(first["results"], list(BINARY))
        self.act("close")
        self.listen()
        client = self.attach()
        self.exchange(client, b"1", TEXT)
        self.quiet(client)
        self.act("close")
        self.assertFalse(self.state["armed"])
        self.assertFalse(self.state["gateway"]["running"])
        self.listen("ws", "")
        self.act("arm")
        result = self.send(self.peer("plc"), 1)
        self.assertEqual(result["results"], list(BINARY))
        self.assertEqual(self.measure.call_count, 3)
        self.assertEqual(self.api("state")["stats"]["total"], 24)

    def test_config_requires_protocol_and_concrete_tcp_client(self):
        for protocol, ip in (("udp", LOCAL), ("tcp", "0.0.0.0"), ("tcp", "localhost"),
                             ("tcp", "224.1.1.1"), ("tcp_binary", "255.255.255.255")):
            with self.subTest(protocol=protocol, ip=ip):
                self.act("save", 400, config=dict(self.config, plc_protocol=protocol, plc_ip=ip))
        blank = dict(self.config, plc_protocol="tcp", plc_ip=LOCAL, voltage_mode="",
                     v_min=None, v_max=None, dbm_min=None, dbm_max=None)
        # Since v0.4.24 an address or a limit still to be decided may be stored. The service will not open on it.
        for unfinished in (dict(self.config, plc_protocol="tcp", plc_ip=""),
                           dict(self.config, plc_protocol="tcp_binary", plc_ip=""), dict(blank, v_min=2.8)):
            with self.subTest(unfinished=unfinished):
                self.act("save", config=unfinished)
                self.assertIn("补全", self.act("listen", 400)["error"])
        self.act("save", config=blank)
        self.act("listen")
        client = self.attach(arm=False)
        self.act("arm", 400, session=self.state["gateway"]["session"])
        client.sendall(b"1")
        self.quiet(client)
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
        self.quiet(plc)
        self.measure.assert_called_once()

    def test_active_client_authorization_and_two_batches_without_ack(self):
        self.listen()
        self.act("arm", 400)
        plc = self.attach(arm=False)
        self.act("arm", 400)
        self.act("arm", 400, session="stale")
        plc.sendall(b"1")
        self.quiet(plc)
        self.measure.assert_not_called()
        self.act("arm", session=self.state["gateway"]["session"])
        self.act("manual", 400)
        self.act("save", 400, config=dict(self.config, plc_protocol="ws"))
        self.exchange(plc, b"1", TEXT)
        self.quiet(plc)
        first = self.api("state")["latest"]
        self.assertEqual(first["state"], "ACK")
        self.exchange(plc, b"1", TEXT)
        self.assertNotEqual(self.api("state")["latest"]["trigger_id"], first["trigger_id"])
        self.assertEqual(self.measure.call_count, 2)
        self.quiet(plc)

    def reject(self, raw, binary=False):
        self.listen("tcp_binary" if binary else "tcp")
        plc = self.attach()
        plc.sendall(raw)
        self.expect_closed(plc)
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        self.measure.assert_not_called()

    def test_json_no_longer_starts_an_untracked_measurement(self):
        self.reject(b'{"trigger":1}')

    def test_ack_is_not_a_trigger(self):
        self.reject(b"ACK00100100")

    def test_wrong_encoding(self):
        self.reject(b"\x01")

    def test_binary_wrong_encoding(self):
        self.reject(b"1", binary=True)

    def test_malformed_request_does_not_consume_trailing_trigger(self):
        self.reject(b"01")

    def test_double_trigger_is_rejected(self):
        self.reject(b"11")

    def test_binary_result_is_exactly_eight_raw_bytes(self):
        self.listen("tcp_binary")
        plc = self.attach()
        self.exchange(plc, b"\x01", BINARY)
        self.quiet(plc)
        self.exchange(plc, b"\x01", BINARY)
        self.assertEqual(self.measure.call_count, 2)

    def test_revocation_before_send_preserves_results_for_local_review(self):
        self.listen()
        plc = self.attach()
        def cancel(gw, reply, send):
            self.act("disarm")
            self.d.line.deliver(gw, reply, send)
        self.d.line.gateway._deliver = cancel
        plc.sendall(b"1")
        deadline = monotonic() + 3
        while self.api("state")["armed"] and monotonic() < deadline:
            sleep(.01)
        self.quiet(plc)
        batch = self.api("state")["pending"]
        self.assertEqual(batch["state"], "DONE")
        self.act("arm", 400, session=self.state["gateway"]["session"])
        self.act("reset", trigger_id=batch["trigger_id"])
        self.assertIsNone(self.state["pending"])
        self.measure.assert_called_once()
    def test_second_request_during_measurement_cannot_start_another_batch(self):
        self.interrupted_batch(overlap=True)

    def test_lost_result_connection_does_not_repeat_the_physical_batch(self):
        self.interrupted_batch(overlap=False)

    def interrupted_batch(self, *, overlap):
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
            if overlap:
                plc.sendall(b"1")
                self.expect_closed(plc)
            else:
                plc.close()
            self.await_connection(False)
        finally:
            release.set()
        self.assertFalse(self.state["armed"])
        deadline = monotonic() + 4
        while self.state["busy"] and monotonic() < deadline:
            sleep(.01)
            self.state = self.api("state")
        self.assertEqual(self.state["pending"]["trigger_id"], pending["trigger_id"])
        self.assertEqual(self.state["pending"]["state"], "DONE")
        again = self.attach(arm=False)
        self.act("arm", 400, session=self.state["gateway"]["session"])
        again.sendall(b"1")
        self.quiet(again)
        self.measure.assert_called_once()
        self.act("reset", trigger_id=pending["trigger_id"])
        self.assertIsNone(self.state["pending"])

    def test_restart_does_not_replay_delivered_binary_result(self):
        self.listen("tcp_binary")
        plc = self.attach()
        self.exchange(plc, b"\x01", BINARY)
        before = self.api("state")["latest"]
        plc.close()
        self.await_connection(False)
        self.d.shutdown()
        self.d.server_close()
        self.start()
        self.assertFalse(self.state["gateway"]["running"])
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["latest"], before)
        self.assertEqual(self.state["config"]["plc_protocol"], "tcp_binary")
        self.act("listen")
        recovered = self.attach()
        self.exchange(recovered, b"\x01", BINARY)
        self.quiet(recovered)
        self.assertIsNone(self.api("state")["pending"])
        self.assertEqual(self.measure.call_count, 2)

    def test_missing_id_fails_only_its_position_then_advances(self):
        readings = ws.rows()
        readings[4].update(code=None, status="HOLD", reason="身份未确认", tag_id="", power_dbm={})
        self.measure.side_effect = [(readings, "test-missing-id", 2000), (ws.rows(), "next", 2100)]
        self.listen()
        plc = self.attach()
        expected = b"00101100"
        self.exchange(plc, b"1", expected)
        state = self.api("state")
        batch = state["latest"]
        self.assertTrue(state["armed"])
        self.assertEqual(batch["state"], "ACK")
        self.assertEqual(state["stats"], dict(total=8, passed=5, failed=3, hold=0))
        self.assertEqual([r["code"] for r in batch["rows"]], [0, 0, 1, 0, 1, 1, 0, 0])
        missing = batch["rows"][4]
        self.assertEqual((missing["slot"], missing["status"], missing["tag_id"]), (5, "FAIL", ""))
        self.assertIn("身份未确认", missing["reason"])
        self.quiet(plc)
        self.measure.assert_called_once()
        self.assertIsNone(self.api("state")["pending"])
        self.exchange(plc, b"1", TEXT)
        self.assertNotEqual(self.api("state")["latest"]["trigger_id"], batch["trigger_id"])
        self.assertEqual(self.measure.call_count, 2)
        self.quiet(plc)

    def test_acquisition_timeout_returns_eight_failures_without_fabricated_ids(self):
        self.measure.side_effect = TimeoutError("CMP180 连接超时")
        self.listen()
        plc = self.attach()
        self.exchange(plc, b"1", b"11111111")
        state = self.api("state")
        self.assertEqual(state["stats"], dict(total=8, passed=0, failed=8, hold=0))
        rows = state["latest"]["rows"]
        self.assertEqual([r["slot"] for r in rows], list(range(1, 9)))
        for row in rows:
            self.assertEqual((row["status"], row["code"], row["tag_id"]), ("FAIL", 1, ""))
            self.assertTrue(row["reason"])
        self.quiet(plc)
        self.assertIsNone(self.api("state")["pending"])
        self.measure.assert_called_once()

    def test_binary_failure_never_replayed_after_reconnect(self):
        self.measure.side_effect = ConnectionRefusedError("仪器未连接")
        self.listen("tcp_binary")
        plc = self.attach()
        failed = b"\x01" * 8
        self.exchange(plc, b"\x01", failed)
        batch = self.api("state")["latest"]
        plc.close()
        self.await_connection(False)
        again = self.attach(arm=False)
        again.sendall(b"\x01")
        self.quiet(again)
        self.act("arm", session=self.state["gateway"]["session"])
        self.exchange(again, b"\x01", failed)
        self.assertNotEqual(self.api("state")["latest"]["trigger_id"], batch["trigger_id"])
        self.quiet(again)
        self.assertIsNone(self.api("state")["pending"])
        self.assertEqual(self.measure.call_count, 2)

    def test_invalid_rf_mapping_disarms_and_requires_manual_reset(self):
        readings = ws.rows()
        readings[4]["port"] = "RF2.4"
        self.measure.return_value = (readings, "test-hold", 2000)
        self.listen()
        plc = self.attach()
        plc.sendall(b"1")
        self.quiet(plc)
        self.state = self.api("state")
        held = self.state["pending"]
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["stats"]["hold"], 8)
        self.assertTrue(all(r["status"] == "HOLD" and r["code"] is None for r in held["rows"]))
        plc.sendall(b"1")
        self.quiet(plc)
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
        first = self.api("state")["latest"]
        self.quiet(plc)
        entered, release = Event(), Event()

        def wait(*args):
            entered.set()
            release.wait(5)
            return "000000000001", "simulated"

        self.recheck.side_effect = wait
        verify.send(json.dumps(dict(request_id="verify-once", cycle=first["cycle"], slot=1, qr="000000000001")))
        try:
            self.assertTrue(entered.wait(2))
            plc.sendall(b"1")
            self.quiet(plc)
            self.measure.assert_called_once()
        finally:
            release.set()
        reply = json.loads(verify.recv(timeout=5))
        self.assertEqual(reply["state"], "MATCH")
        self.assertEqual(self.api("state")["stats"]["total"], 8)
