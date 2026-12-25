"""Real loopback streams and HTTP actions against isolated workbench databases."""

import json
from socket import create_connection, create_server
from threading import Event
from time import monotonic, sleep
from unittest import TestCase

import test_m1_tcp as tcp
import test_m2_line as paired


LOCAL = tcp.LOCAL
REQUEST = b"V001,1,1,000000000001\r\n"
MATCH = b"V001,MATCH\r\n"


class PairedDefaults(TestCase):
    setUp = paired.PairedLine.setUp
    serve = paired.PairedLine.serve
    get = paired.PairedLine.get
    action = paired.PairedLine.action

    def test_fresh_m2_requires_addresses_and_starts_in_preview(self):
        cfg = self.state["config"]
        self.assertEqual((cfg["plc_protocol"], cfg["plc_ip"], cfg["port"]), ("tcp", "", 8000))
        self.assertEqual((cfg["scan_protocol"], cfg["scan_ip"], cfg["scan_port"]), ("tcp", "", 8001))
        self.assertEqual(cfg["scan_format"], "csv")
        self.assertIs(cfg["scan_preview"], True)
        self.action("listen", 400)
        self.assertFalse(self.get("state")["gateway"]["running"])


class VerifyTcp(TestCase):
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
    expect_closed = tcp.TcpWorkbench.expect_closed
    quiet = tcp.TcpWorkbench.quiet

    def setUp(self):
        tcp.TcpWorkbench.setUp(self)
        self.config.update(plc_protocol="tcp", plc_ip=LOCAL, verify_protocol="tcp", verify_ip=LOCAL)

    def verify_socket(self):
        return self.enterContext(create_connection((LOCAL, self.config["verify_port"]), timeout=4))

    def await_verify(self, connected):
        deadline = monotonic() + 4
        while True:
            self.state = self.api("state")
            if self.state["gateway"]["verify"] is connected:
                return self.state["gateway"]
            if monotonic() > deadline:
                self.fail(f"Verification connection did not change to {connected}")
            sleep(.01)

    def reject(self, request):
        sock = self.verify_socket()
        self.exchange(sock, request, b"ERR\r\n")
        self.expect_closed(sock)
        self.await_verify(False)
        self.assertTrue(self.state["armed"])

    def first_batch(self):
        self.listen()
        plc = self.attach()
        self.exchange(plc, b"1", tcp.TEXT)
        self.exchange(plc, b"ACK" + tcp.TEXT, b"ACK")
        return plc

    def test_fresh_m1_plc_only_and_disabled_verification_port(self):
        cfg = self.state["config"]
        self.assertEqual((cfg["plc_protocol"], cfg["plc_ip"], cfg["port"]), ("tcp", "", 8766))
        self.assertEqual((cfg["verify_protocol"], cfg["verify_ip"], cfg["verify_port"]), ("tcp", "", 8767))
        self.act("listen", 400)
        for change in (dict(verify_protocol="udp"), dict(verify_protocol="tcp_binary"),
                       dict(verify_ip=None), dict(verify_ip="0.0.0.0"), dict(verify_ip="localhost"),
                       dict(verify_ip="224.0.0.1"), dict(verify_port=self.config["port"])):
            with self.subTest(change=change):
                self.act("save", 400, config=self.config | change)
        self.config.update(verify_ip="")
        with create_server((LOCAL, self.config["verify_port"])):
            self.first_batch()
            gw = self.api("state")["gateway"]
            self.assertFalse(gw["verify"])
            self.assertFalse(gw["verify_token"])
            self.recheck.assert_not_called()

    def test_legacy_tcp_plc_file_keeps_websocket_verification(self):
        old = {k: v for k, v in self.config.items() if k not in ("verify_protocol", "verify_ip")}
        self.d.shutdown()
        self.d.server_close()
        path = self.root / "m1-line.local.json"
        original = json.dumps(old).encode()
        path.write_bytes(original)
        self.start()
        self.act("listen")
        plc = self.attach()
        self.exchange(plc, b"1", tcp.TEXT)
        self.exchange(plc, b"ACK" + tcp.TEXT, b"ACK")
        self.assertTrue(self.state["gateway"]["verify_token"])
        reply = self.send(self.peer("verify"), dict(request_id="old", cycle=1, slot=1, qr="000000000001"))
        self.assertEqual(reply["state"], "MATCH")
        self.assertEqual(path.read_bytes(), original)

    def test_source_and_single_client_with_independent_reconnect(self):
        self.config.update(verify_ip="127.0.0.2")
        self.listen()
        self.expect_closed(self.verify_socket())
        self.await_verify(False)
        self.act("close")
        self.config.update(verify_ip=LOCAL)
        self.first_batch()
        verify = self.verify_socket()
        gw = self.await_verify(True)
        self.assertIn(LOCAL, gw["verify_peer"])
        self.assertFalse(gw["verify_token"])
        self.expect_closed(self.verify_socket())
        self.exchange(verify, REQUEST, MATCH)
        verify.close()
        after = self.await_verify(False)
        self.assertEqual(after["session"], gw["session"])
        self.assertTrue(self.state["armed"])
        self.exchange(self.verify_socket(), REQUEST, MATCH)
        self.recheck.assert_called_once()

    def test_unarmed_prefix_stays_locked_after_arming_and_plc_loss_revokes_access(self):
        plc = self.first_batch()
        self.act("disarm")
        verify = self.verify_socket()
        self.exchange(verify, REQUEST, b"V001,LOCK\r\n")
        verify.sendall(REQUEST[:-2])
        self.quiet(verify)
        self.act("arm", session=self.state["gateway"]["session"])
        self.exchange(verify, b"\r\n", b"V001,LOCK\r\n")
        self.recheck.assert_not_called()
        self.exchange(verify, REQUEST, MATCH)
        plc.close()
        self.await_connection(False)
        self.exchange(verify, b"V002,1,1,000000000001\n", b"V002,LOCK\r\n")
        self.recheck.assert_called_once()

    def test_csv_fragmentation_idempotency_and_verdicts(self):
        self.first_batch()
        verify = self.verify_socket()
        verify.sendall(REQUEST[:8])
        self.quiet(verify)
        self.recheck.assert_not_called()
        self.exchange(verify, REQUEST[8:-1], MATCH)
        self.exchange(verify, b"\n" + REQUEST, MATCH)
        self.recheck.assert_called_once()
        self.exchange(verify, b"V002,1,1,000000000002\n", b"V002,MISMATCH\r\n")
        self.exchange(verify, b"V003,1,1,NA\r\n", b"V003,HOLD\r\n")
        self.exchange(verify, b"V001,1,1,changed\n", b"ERR\r\n")
        self.expect_closed(verify)
        self.exchange(self.verify_socket(), REQUEST, MATCH)
        self.assertEqual(self.recheck.call_count, 3)

    def test_requires_ack_pass_and_unambiguous_fields(self):
        self.listen()
        plc = self.attach()
        self.exchange(plc, b"1", tcp.TEXT)
        self.reject(REQUEST)
        self.exchange(plc, b"ACK" + tcp.TEXT, b"ACK")
        for packet in (b"V001,1,3,000000000003\n", b"000000000001\r\n", b"V001,1,1,\xff\n",
                       b"V001,1,9,000000000001\r", b"V001,2,1,000000000001\n",
                       b'{"request_id":"V001","cycle":1,"slot":3,"slot":1,"qr":"000000000001"}\n'):
            with self.subTest(packet=packet):
                self.reject(packet)
        self.recheck.assert_not_called()
        self.exchange(self.verify_socket(), REQUEST, MATCH)

    def test_websocket_plc_and_tcp_json_verification(self):
        self.listen("ws", "")
        self.act("arm")
        plc = self.peer("plc")
        result = self.send(plc, 1)
        self.send(plc, dict(trigger_id=result["trigger_id"], ack=result["results"]))
        verify = self.verify_socket()
        request = dict(request_id="V001", cycle=1, slot=1, qr="000000000001")
        verify.sendall(json.dumps(request).encode() + b"\n")
        with verify.makefile("rb") as stream:
            line = stream.readline(16384)
        self.assertTrue(line.endswith(b"\r\n"))
        reply = json.loads(line)
        for key, value in dict(request, ok=True, state="MATCH", tag_id="000000000001").items():
            self.assertEqual(reply[key], value)
        self.exchange(verify, REQUEST, MATCH)
        self.recheck.assert_called_once()

    def test_verification_and_plc_are_mutually_exclusive(self):
        plc = self.first_batch()
        verify = self.verify_socket()
        entered, release = Event(), Event()

        def wait(*args):
            entered.set()
            release.wait(5)
            return "000000000001", "simulated"

        self.recheck.side_effect = wait
        verify.sendall(REQUEST)
        try:
            self.assertTrue(entered.wait(2))
            self.exchange(plc, b"1", b"BUSY")
            self.measure.assert_called_once()
        finally:
            release.set()
        self.expect(verify, MATCH)
        entered.clear()
        release.clear()

        def measure(*args):
            entered.set()
            release.wait(5)
            return self.measure.return_value

        self.measure.side_effect = measure
        plc.sendall(b"1")
        try:
            self.assertTrue(entered.wait(2))
            self.exchange(verify, b"V002,1,1,000000000001\n", b"V002,BUSY\r\n")
            self.recheck.assert_called_once()
        finally:
            release.set()
        self.expect(plc, tcp.TEXT)
        self.exchange(plc, b"ACK" + tcp.TEXT, b"ACK")
        self.exchange(verify, b"V002,1,1,000000000001\n", b"V002,MATCH\r\n")

    def test_revocation_during_read_suppresses_match_until_authorized_replay(self):
        self.first_batch()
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
        self.state = self.api("state")
        self.act("arm", session=self.state["gateway"]["session"])
        self.exchange(verify, REQUEST, MATCH)
        self.recheck.assert_called_once()

    def test_json_lock_and_single_request_framing(self):
        self.listen()
        self.attach(arm=False)
        verify = self.verify_socket()
        data = dict(request_id="V1", cycle=1, slot=1, qr="000,001")
        verify.sendall(json.dumps(data).encode() + b"\n")
        with verify.makefile("rb") as stream:
            self.assertEqual(json.loads(stream.readline(16384)), dict(request_id="V1", state="LOCK"))
        self.act("arm", session=self.state["gateway"]["session"])
        self.exchange(verify, REQUEST + REQUEST, b"ERR\r\n")
        self.expect_closed(verify)
        self.await_verify(False)
        self.reject(b"V1,1,1,000,001\n")
        self.reject(b"A"*16385 + b"\n")
        self.recheck.assert_not_called()
