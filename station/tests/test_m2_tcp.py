"""M2 paired scanner WebSocket, ordinary PLC TCP stream and a simulated HP3561 on loopback."""

import json
from select import select
from socket import create_connection, create_server, socket
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

import test_m2_line as paired


LOCAL = "127.0.0.1"
TEXT = b"10000001"
BINARY = bytes([1, 0, 0, 0, 0, 0, 0, 1])
TRIGGER = b'{"trigger_id":"b1","trigger":1}'
ACK = b'{"trigger_id":"b1","ack":[1,0,0,0,0,0,0,1]}'


class TcpPairs(TestCase):
    serve = paired.PairedLine.serve
    get = paired.PairedLine.get
    action = paired.PairedLine.action
    feed = paired.PairedLine.feed
    ask = paired.PairedLine.ask

    def setUp(self):
        paired.PairedLine.setUp(self)
        with create_server((LOCAL, 0)) as plc, create_server((LOCAL, 0)) as scanner:
            self.config.update(port=plc.getsockname()[1], scan_port=scanner.getsockname()[1],
                               plc_protocol="tcp", plc_ip=LOCAL)

    def listen(self):
        self.action("save", config=self.config)
        gateway = self.action("listen")["gateway"]
        self.assertTrue(gateway["running"])
        self.assertEqual(gateway["port"], self.config["port"])
        self.assertEqual(gateway["scan_port"], self.config["scan_port"])
        self.assertFalse(self.state["armed"])
        return gateway["scan_token"]

    def scanner(self, token):
        return self.enterContext(connect(f"ws://{LOCAL}:{self.config['scan_port']}/scan", proxy=None,
                                 additional_headers={"Authorization": "Bearer " + token}, close_timeout=1))

    def await_connection(self, connected):
        deadline = monotonic() + 4
        while True:
            self.state = self.get("state")
            if self.state["gateway"]["plc"] is connected:
                return self.state["gateway"]["session"]
            if monotonic() > deadline:
                self.fail(f"PLC connection did not change to {connected}")
            sleep(.01)

    def attach(self, *, arm=True):
        sock = self.enterContext(create_connection((LOCAL, self.config["port"]), timeout=5))
        session = self.await_connection(True)
        self.assertTrue(session)
        self.assertFalse(self.state["armed"])
        if arm:
            self.action("arm", session=session)
            self.assertTrue(self.state["armed"])
        return sock

    def exchange(self, sock, message, expected):
        sock.sendall(message)
        data = bytearray()
        while len(data) < len(expected):
            block = sock.recv(len(expected) - len(data))
            self.assertTrue(block, f"Unexpected EOF after {bytes(data)!r}")
            data.extend(block)
        self.assertEqual(bytes(data), expected)

    def quiet(self, sock):
        self.assertFalse(select([sock], [], [], .075)[0], "Unexpected data or dropped connection")

    def test_each_trigger_consumes_exactly_eight_without_ack(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach()
        self.exchange(plc, b"1", TEXT)
        self.hp.data = paired.scan(1)
        self.exchange(plc, b"1", b"11000000")
        self.quiet(plc)
        state = self.get("state")
        self.assertEqual(state["waiting"], 0)
        self.assertEqual(state["latest"]["state"], "ACK")
        self.assertEqual(state["latest"]["cycle"], 2)
        self.assertNotIn("等待 ACK", state["gateway"]["tcp_note"])
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)
        self.exchange(plc, b"1", b"ERR")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)

    def test_binary_next_trigger_does_not_replay_previous_result(self):
        self.config["plc_protocol"] = "tcp_binary"
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach()
        self.exchange(plc, b"\x01", BINARY)
        self.hp.data = paired.scan(1)
        self.exchange(plc, b"\x01", bytes([1, 1, 0, 0, 0, 0, 0, 0]))
        self.quiet(plc)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)
        self.assertEqual(self.get("state")["waiting"], 0)

    def test_separate_scanner_auth_and_client_authorization(self):
        for change in (dict(plc_ip=""), dict(scan_port=None), dict(scan_port=self.config["port"]),
                       dict(scan_port=False), dict(scan_port=65536)):
            self.action("save", 400, config=self.config | change)
        token = self.listen()
        with self.assertRaises(InvalidStatus) as denied:
            self.scanner(token + "x")
        self.assertEqual(denied.exception.response.status_code, 401)
        scanner = self.scanner(token)
        self.feed(scanner)
        self.action("arm", 400)
        plc = self.attach(arm=False)
        self.action("arm", 400, session="other")
        self.exchange(plc, b"1", b"LOCK")
        self.assertEqual(self.get("state")["waiting"], 8)
        self.assertFalse(self.hp.commands)
        self.action("arm", session=self.state["gateway"]["session"])
        self.exchange(plc, b"1", TEXT)
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_seven_products_wait_for_eighth_and_explicit_trigger(self):
        scanner = self.scanner(self.listen())
        plc = self.attach()
        self.feed(scanner, 1, 8)
        self.feed(scanner, 1, 2)
        self.exchange(plc, b"1", b"ERR")
        self.assertEqual(self.get("state")["waiting"], 7)
        self.assertFalse(self.hp.commands)
        self.feed(scanner, 8, 10)
        self.assertEqual(self.get("state")["waiting"], 9)
        self.assertFalse(self.hp.commands)
        self.exchange(plc, b"1\r\n", TEXT)
        self.quiet(plc)
        state = self.get("state")
        self.assertEqual(state["waiting"], 1)
        self.assertEqual(state["pending"][0]["scan_id"], "s9")
        self.assertEqual(state["latest"]["state"], "ACK")
        rows = state["latest"]["rows"]
        self.assertEqual([(r["slot"], r["qr1"], r["mohm"]) for r in rows[:2]], [(1, "A2", 8), (2, "A1", 7)])
        self.exchange(plc, b"ACK00000000", b"ERR")
        self.assertEqual(self.get("state")["latest"], state["latest"])
        plc.sendall(b"AC")
        self.quiet(plc)
        self.exchange(plc, b"K" + TEXT, b"ACK")
        self.exchange(plc, b"1", b"ERR")
        self.assertEqual(self.get("state")["latest"]["state"], "ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_fragmented_json_and_exact_ack_replay_do_not_consume_the_next_eight(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach()
        for part in (b'{"trig', b'ger_id":"b1","trigger":1'):
            plc.sendall(part)
            self.quiet(plc)
            self.assertFalse(self.hp.commands)
        self.exchange(plc, b"}\x00", TEXT)
        latest = self.get("state")["latest"]
        self.assertEqual(latest["trigger_id"], "b1")
        self.assertEqual(latest["state"], "ACK")
        self.assertEqual(self.get("state")["waiting"], 8)
        self.exchange(plc, ACK.replace(b"b1", b"b2"), b"ERR")
        self.assertEqual(self.get("state")["latest"], latest)
        plc.sendall(ACK[:23])
        self.quiet(plc)
        self.exchange(plc, ACK[23:] + b"\n", b"ACK")
        self.hp.data = paired.scan(1)
        self.exchange(plc, TRIGGER + b"\r\n", b"ACK")
        self.assertEqual(self.get("state")["waiting"], 8)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)
        self.exchange(plc, TRIGGER.replace(b"b1", b"b2"), b"11000000")
        self.exchange(plc, b"ACK11000000", b"ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)
        self.assertEqual(self.get("state")["waiting"], 0)

    def test_json_without_id_is_complete_at_the_closing_brace(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        plc = self.attach()
        self.exchange(plc, b'{"trigger":1}', TEXT)
        self.exchange(plc, b'{"trigger":1}\x00', b"ERR")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_failed_new_request_invalidates_previous_raw_ack(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        plc = self.attach()
        self.exchange(plc, TRIGGER, TEXT)
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        self.exchange(plc, b"ACK" + TEXT, b"ACK")
        confirmed = self.get("state")["latest"]
        self.exchange(plc, b'{"trigger_id":"b2","trigger":1}', b"ERR")
        self.exchange(plc, b"ACK" + TEXT, b"ERR")
        self.assertEqual(self.get("state")["latest"], confirmed)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_write_failure_blocks_advance_and_requires_local_review(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach()
        target = self.desk.line.gateway._client
        original = socket.sendall
        def fail(sock, payload, *args):
            if sock is target:
                raise ConnectionResetError
            return original(sock, payload, *args)
        with patch.object(socket, "sendall", fail):
            plc.sendall(b"1")
            self.assertEqual(plc.recv(8), b"")
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["latest"]["state"], "DONE")
        self.assertEqual(self.state["waiting"], 8)
        key = self.state["latest"]["trigger_id"]
        again = self.attach(arm=False)
        session = self.state["gateway"]["session"]
        self.action("arm", 400, session=session)
        self.exchange(again, b"1", b"LOCK")
        self.action("ack", trigger_id=key)
        self.action("arm", session=session)
        self.hp.data = paired.scan(1)
        self.exchange(again, b"1", b"11000000")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)

    def test_disarm_before_send_prevents_delivery(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach()
        line = self.desk.line
        def cancel(gateway, reply, send):
            self.action("disarm")
            line.deliver(gateway, reply, send)
        with patch.object(line.gateway, "_deliver", cancel):
            self.exchange(plc, b"1", b"LOCK")
        self.assertEqual(self.get("state")["latest"]["state"], "DONE")
        self.exchange(plc, b"1", b"LOCK")
        self.assertEqual(self.get("state")["waiting"], 8)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_after_send_database_error_never_resends_the_data(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner, 1, 17)
        plc = self.attach()
        with patch.object(self.desk.line.store, "ack", side_effect=OSError("write failed")):
            self.exchange(plc, TRIGGER, TEXT)
            self.quiet(plc)
            self.state = self.get("state")
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["latest"]["state"], "DONE")
        self.assertEqual(self.state["waiting"], 8)
        self.exchange(plc, b"ACK" + TEXT, b"LOCK")
        self.exchange(plc, b"1", b"LOCK")
        self.exchange(plc, b"ACK" + TEXT, b"ERR")
        self.action("ack", trigger_id="b1")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_restart_cannot_reassign_pending_batch_to_changed_client_or_protocol(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        plc = self.attach()
        line = self.desk.line
        line.receive(line.gateway, "plc", json.loads(TRIGGER), session=line.plc_session, received=line.armed_at + 1)
        original = self.get("state")["latest"]
        self.assertEqual(original["state"], "DONE")
        plc.close()
        scanner.close()
        path = self.root / "m2-line.local.json"
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        for change in (dict(plc_ip="127.0.0.2"), dict(plc_protocol="ws", plc_ip="")):
            with self.subTest(change=change):
                self.desk.shutdown()
                self.desk.server_close()
                path.write_text(json.dumps(config | change), encoding="utf8")
                self.desk = self.serve(paired.desk.Desk(self.root, "test"))
                self.state = self.get("state")
                self.action("listen", 400)
                self.action("ack", 400, trigger_id="different")
                restored = self.get("state")
                self.assertFalse(restored["gateway"]["running"])
                self.assertFalse(restored["armed"])
                self.assertEqual(restored["latest"], original)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_oversized_json_cannot_trigger_or_drop_a_pair(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        plc = self.attach()
        over = b"{" + b" " * (16385 - len(TRIGGER)) + TRIGGER[1:]
        self.exchange(plc, over, b"ERR")
        self.assertFalse(self.hp.commands)
        self.assertEqual(self.get("state")["waiting"], 8)
        self.assertIsNone(self.get("state")["latest"])

    def test_binary_result_completes_before_disconnect_without_ack(self):
        self.config["plc_protocol"] = "tcp_binary"
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        plc = self.attach()
        old = self.state["gateway"]["session"]
        self.exchange(plc, b"\x01", BINARY)
        original = self.get("state")["latest"]
        plc.close()
        self.await_connection(False)
        self.assertFalse(self.state["armed"])
        self.action("ack", 400, trigger_id=original["trigger_id"])
        again = self.attach(arm=False)
        session = self.state["gateway"]["session"]
        self.assertNotEqual(old, session)
        self.action("arm", 400, session=old)
        self.exchange(again, b"\x01", b"LOCK")
        self.action("arm", session=session)
        self.exchange(again, b"\x01", b"ERR")
        self.assertEqual(self.get("state")["latest"], original)
        self.exchange(again, b"ACK" + BINARY, b"ERR")
        self.assertEqual(self.get("state")["latest"]["state"], "ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_one_missing_code_returns_one_at_mapped_slot_and_allows_plc_ack(self):
        self.config.update(r_min=0, r_max=10)
        scanner = self.scanner(self.listen())
        self.ask(scanner, scan_id="s1", qr1="NA", qr2="B1")
        self.feed(scanner, 2, 9)
        plc = self.attach()
        self.exchange(plc, TRIGGER, b"01000000")
        current = self.get("state")
        self.assertTrue(current["armed"])
        self.assertEqual(current["stats"]["failed"], 1)
        self.assertEqual(current["stats"]["passed"], 7)
        row = current["latest"]["rows"][1]
        self.assertEqual([row[k] for k in ("slot", "qr1", "qr2", "status", "code")],
                         [2, "NA", "B1", "FAIL", 1])
        self.exchange(plc, b"ACK01000000", b"ACK")
        self.exchange(plc, TRIGGER, b"ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_duplicate_channel_disarms_preserves_positions_and_allows_local_ack_only(self):
        scanner = self.scanner(self.listen())
        self.feed(scanner)
        self.hp.data = paired.scan().replace(b",08", b",07")
        plc = self.attach()
        self.exchange(plc, TRIGGER, b"HOLD")
        self.state = self.get("state")
        held = self.state["latest"]
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["stats"]["hold"], 8)
        self.assertEqual([r["qr1"] for r in held["rows"]], ["A2", "A1", "A3", "A4", "A5", "A6", "A7", "A8"])
        self.assertTrue(all(r["status"] == "HOLD" and r["code"] is None for r in held["rows"]))
        self.action("arm", 400, session=self.state["gateway"]["session"])
        self.action("ack", trigger_id=held["trigger_id"])
        self.assertEqual(self.state["latest"]["state"], "ACK")
        self.assertEqual(self.state["latest"]["rows"], held["rows"])
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)
