"""Loopback scanner streams, M2 workbench and PLC with the HP3561 emulator."""

from socket import create_connection
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

import test_m2_line as paired
import test_m2_tcp as tcp


OK = b"OK\r\n"
ERROR = b"ERR\r\n"
PREVIEW = b"PREVIEW\r\n"


class ScanTcp(TestCase):
    serve = paired.PairedLine.serve
    get = paired.PairedLine.get
    action = paired.PairedLine.action
    ask = paired.PairedLine.ask
    await_connection = tcp.TcpPairs.await_connection
    attach = tcp.TcpPairs.attach
    exchange = tcp.TcpPairs.exchange
    quiet = tcp.TcpPairs.quiet

    def setUp(self):
        tcp.TcpPairs.setUp(self)
        self.config.update(scan_protocol="tcp", scan_ip=tcp.LOCAL, scan_format="csv", scan_preview=False)

    def listen(self):
        self.assertEqual(tcp.TcpPairs.listen(self), "")

    def await_scan(self, connected):
        deadline = monotonic() + 4
        while True:
            self.state = self.get("state")
            gateway = self.state["gateway"]
            if gateway["scan"] is connected:
                return gateway
            if monotonic() > deadline:
                self.fail(f"Scanner connection did not change to {connected}")
            sleep(.01)

    def connect_scan(self):
        return self.enterContext(create_connection((tcp.LOCAL, self.config["scan_port"]), timeout=4))

    def gun(self):
        sock = self.connect_scan()
        gateway = self.await_scan(True)
        self.assertIn(tcp.LOCAL, gateway["scan_peer"])
        self.assertFalse(gateway["scan_token"])
        return sock

    def reject_peer(self):
        client = self.connect_scan()
        try:
            self.assertEqual(client.recv(1), b"")
        except ConnectionError:
            pass

    def test_preview_default_displays_escaped_unparsed_input_and_blocks_arming(self):
        del self.config["scan_preview"], self.config["scan_format"]
        self.listen()
        gun = self.gun()
        plc = self.attach(arm=False)
        self.exchange(gun, b"000739\t000740\r\n", PREVIEW)
        state = self.get("state")
        self.assertIn(r"000739\t000740", state["gateway"]["scan_sample"])
        self.assertTrue(state["gateway"]["scan_note"])
        self.exchange(gun, b"one-code\r000739,000740\n", PREVIEW * 2)
        self.action("arm", 400, session=state["gateway"]["session"])
        self.exchange(plc, b"1", b"LOCK")
        state = self.get("state")
        self.assertEqual(state["waiting"], 0)
        self.assertEqual(state["stats"]["total"], 0)
        self.assertIsNone(state["latest"])
        self.assertFalse(self.hp.commands)
        self.action("close")
        self.config.update(scan_preview=False)
        self.listen()
        self.exchange(self.gun(), b"000739,000740\r\n", OK)
        self.assertEqual(self.get("state")["waiting"], 1)

    def test_two_tcp_streams_keep_pairs_in_order_without_ack(self):
        self.listen()
        gun = self.gun()
        plc = self.attach(arm=False)
        self.exchange(gun, b"000739,000740\r", OK)
        gun.sendall(b"\n0007")
        self.quiet(gun)
        self.assertEqual(self.get("state")["waiting"], 1)
        tail = b"41,000742\n" + b"".join(f"s{i:03d},A{i},B{i}\r\n".encode() for i in range(3, 9))
        self.exchange(gun, tail, OK * 7)
        self.quiet(gun)
        state = self.get("state")
        self.assertEqual(state["waiting"], 8)
        self.assertEqual(len({p["scan_id"] for p in state["pending"]}), 8)
        self.assertEqual(state["pending"][-1]["scan_id"], "s008")
        self.assertFalse(self.hp.commands)
        self.action("arm", session=state["gateway"]["session"])
        self.exchange(plc, b"1", tcp.TEXT)
        self.exchange(gun, b"s009,A9,B9\r\n", OK)
        self.exchange(plc, b"1", b"ERR")
        self.exchange(gun, b"s008,A8,B8\n", OK)
        state = self.get("state")
        self.assertEqual(state["latest"]["state"], "ACK")
        self.assertEqual(state["waiting"], 1)
        self.assertEqual(state["pending"][0]["scan_id"], "s009")
        self.assertEqual(state["stats"]["total"], 9)
        rows = state["latest"]["rows"]
        self.assertEqual([(r["qr1"], r["qr2"]) for r in rows[:2]],
                         [("000741", "000742"), ("000739", "000740")])
        self.assertEqual([r["code"] for r in rows], list(tcp.BINARY))
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_websocket_plc_keeps_auth_and_does_not_also_accept_scanner(self):
        self.config.update(plc_protocol="ws", plc_ip="", scan_format="pipe")
        self.listen()
        gun = self.gun()
        gateway = self.state["gateway"]
        url = f"ws://{tcp.LOCAL}:{self.config['port']}"
        self.assertTrue(gateway["plc_token"])
        headers = {"Authorization": "Bearer " + gateway["plc_token"]}
        with self.assertRaises(InvalidStatus):
            self.enterContext(connect(url + "/plc", proxy=None, close_timeout=1))
        with self.assertRaises(InvalidStatus):
            self.enterContext(connect(url + "/scan", proxy=None, additional_headers=headers, close_timeout=1))
        plc = self.enterContext(connect(url + "/plc", proxy=None, additional_headers=headers, close_timeout=1))
        self.exchange(gun, b"".join(f"event-{i}|L{i}|R{i}\n".encode() for i in range(8)), OK * 8)
        self.action("arm")
        result = self.ask(plc, trigger=1, trigger_id="web-batch", scan_ids=[f"event-{i}" for i in range(8)])
        self.assertEqual(result["results"], list(tcp.BINARY))
        self.assertEqual(self.ask(plc, trigger_id="web-batch", ack=result["results"])["state"], "ACK")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_legacy_settings_keep_both_websockets_on_one_port(self):
        self.config = {k: v for k, v in self.config.items() if not k.startswith(("scan_", "plc_"))}
        self.action("save", config=self.config)
        self.desk.shutdown()
        self.desk.server_close()
        self.desk = self.serve(paired.desk.Desk(self.root, "test"))
        self.state = self.get("state")
        self.assertEqual(self.state["config"].get("scan_protocol", "ws"), "ws")
        gateway = self.action("listen")["gateway"]
        url = f"ws://{tcp.LOCAL}:{self.config['port']}"
        clients = {}
        for role in ("scan", "plc"):
            headers = {"Authorization": "Bearer " + gateway[role + "_token"]}
            clients[role] = self.enterContext(connect(url + "/" + role, proxy=None,
                                                      additional_headers=headers, close_timeout=1))
        self.ask(clients["scan"], scan_id="legacy", qr1="000739", qr2="000740")
        self.ask(clients["plc"], False, trigger_id="locked", trigger=1)
        self.assertEqual(self.get("state")["waiting"], 1)
        self.assertFalse(self.hp.commands)

    def test_tcp_scanner_configuration_and_source_ip(self):
        for change in (dict(scan_ip=""), dict(scan_ip="0.0.0.0"), dict(scan_ip="localhost"),
                       dict(scan_ip="224.0.0.1"), dict(scan_protocol="udp"), dict(scan_format="auto"),
                       dict(scan_preview=1), dict(scan_port=self.config["port"]),
                       dict(plc_protocol="ws", plc_ip="", scan_port=self.config["port"])):
            with self.subTest(change=change):
                self.action("save", 400, config=self.config | change)
        self.config.update(scan_ip="127.0.0.2")
        self.listen()
        self.reject_peer()
        self.await_scan(False)
        self.assertEqual(self.state["waiting"], 0)
        self.action("close")
        self.config.update(scan_ip=tcp.LOCAL)
        self.listen()
        first = self.gun()
        self.reject_peer()
        self.exchange(first, b"first,000739,000740\n", OK)
        self.assertEqual(self.get("state")["pending"][0]["scan_id"], "first")

    def test_utf8_tab_pairs_survive_byte_splits_but_not_disconnects(self):
        self.config.update(scan_format="tab")
        self.listen()
        gun = self.gun()
        sample = "首码\t000740\r".encode()
        gun.sendall(sample[:1])
        self.quiet(gun)
        self.exchange(gun, sample[1:], OK)
        gun.sendall(b"discarded-prefix\t")
        self.quiet(gun)
        gun.close()
        self.await_scan(False)
        self.assertEqual(self.state["waiting"], 1)
        self.exchange(self.gun(), b"event-2\t000741\t000742\n", OK)
        records = self.get("state")["pending"]
        self.assertEqual([(p["qr1"], p["qr2"]) for p in records], [("首码", "000740"), ("000741", "000742")])
        self.assertEqual(records[1]["scan_id"], "event-2")

    def test_json_explicit_replay_and_conflict_after_reconnect(self):
        self.config.update(scan_format="json")
        self.listen()
        gun = self.gun()
        row = b'{"scan_id":"s001","qr1":"000739","qr2":"000740"}\r\n'
        self.exchange(gun, row, OK)
        gun.close()
        self.await_scan(False)
        again = self.gun()
        self.exchange(again, row, OK)
        self.exchange(again, row.replace(b"000740", b"000741"), ERROR)
        state = self.get("state")
        self.assertEqual(state["waiting"], 1)
        self.assertEqual(state["pending"][0]["qr2"], "000740")
        self.assertFalse(self.hp.commands)

    def test_unnumbered_duplicate_pair_still_advances_queue_after_reconnect(self):
        self.listen()
        gun = self.gun()
        pair = b"000739,000740\r\n"
        self.exchange(gun, pair, OK)
        original = self.get("state")["pending"]
        gun.close()
        self.await_scan(False)
        self.exchange(self.gun(), b"000739, 000740\r\n", OK)
        state = self.get("state")
        self.assertEqual(state["pending"][:1], original)
        self.assertEqual(state["waiting"], 2)
        self.assertEqual(state["stats"]["total"], 2)
        self.assertNotEqual(state["pending"][1]["scan_id"], original[0]["scan_id"])
        self.assertFalse(self.hp.commands)

    def test_single_code_lines_never_form_an_implicit_pair(self):
        self.listen()
        self.exchange(self.gun(), b"000739\r\n000740\r\n", OK * 2)
        state = self.get("state")
        self.assertEqual(state["waiting"], 2)
        self.assertEqual([(r["qr1"], r["qr2"]) for r in state["pending"]],
                         [("000739", "NA"), ("000740", "NA")])
        self.assertFalse(self.hp.commands)

    def test_every_noread_and_single_code_keeps_its_place_and_fails_only_its_slot(self):
        self.config.update(r_min=0, r_max=9)
        self.listen()
        gun = self.gun()
        gun.sendall(b"NoRe")
        self.quiet(gun)
        self.exchange(gun, b"ad\r\nnoread\nNOREAD\r000731\n000732, 000733\r\n"
                           b"000734,000735\n000736, 000737\n000738,000739\r\n", OK * 8)
        state = self.get("state")
        self.assertEqual(state["waiting"], 8)
        self.assertEqual(len({r["scan_id"] for r in state["pending"]}), 8)
        self.assertEqual([(r["qr1"], r["qr2"]) for r in state["pending"]],
                         [("NA", "NA")] * 3 + [("000731", "NA"), ("000732", "000733"),
                                                 ("000734", "000735"), ("000736", "000737"),
                                                 ("000738", "000739")])
        self.assertFalse(self.hp.commands)
        plc = self.attach()
        self.exchange(plc, b"1", b"11110000")
        self.exchange(plc, b"ACK11110000", b"ACK")
        state = self.get("state")
        self.assertTrue(state["armed"])
        self.assertEqual(state["waiting"], 0)
        self.assertEqual(state["stats"]["hold"], 0)
        rows = state["latest"]["rows"]
        self.assertEqual([r["status"] for r in rows], ["FAIL"] * 4 + ["PASS"] * 4)
        self.assertEqual([r["code"] for r in rows], [1] * 4 + [0] * 4)
        self.assertEqual(rows[3]["qr1"], "000731")
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_complete_pair_repeats_are_new_products_but_same_event_retries_are_not(self):
        self.config.update(r_min=0, r_max=9)
        self.listen()
        gun = self.gun()
        repeat = b"one,0001,0002\r\n"
        self.exchange(gun, repeat * 2 + b"0003,0004\r\n0003,0004\r\nNoRead\r\n0005\r\n"
                      b"0006,0007\r\n0008,0009\r\n0010,0011\r\n", OK * 9)
        state = self.get("state")
        self.assertEqual(state["waiting"], 8)
        plc = self.attach()
        self.exchange(plc, b"1", b"10111000")
        self.exchange(plc, b"ACK10111000", b"ACK")
        rows = self.get("state")["latest"]["rows"]
        self.assertEqual([r["qr1"] for r in rows], ["0003", "0001", "0003", "NA", "0005", "0006", "0008", "0010"])
        self.assertEqual([r["code"] for r in rows], [1, 0, 1, 1, 1, 0, 0, 0])

    def test_single_read_repeats_and_field_examples_each_take_one_position(self):
        self.listen()
        gun = self.gun()
        left, right = "BX1-19_261107-19003643", "BX1-19_261107-19003644"
        payload = f"NoRead\r\n{right}\r\n{right}\r\n{left}， {right}\r\nNA\r\ne5,NoRead,000007\r\n"
        self.exchange(gun, payload.encode(), OK * 6)
        rows = self.get("state")["pending"]
        self.assertEqual([(r["qr1"], r["qr2"]) for r in rows],
                         [("NA", "NA"), (right, "NA"), (right, "NA"), (left, right), ("NA", "NA"), ("NA", "000007")])
        self.assertFalse(self.hp.commands)

    def test_cleared_pairs_can_be_scanned_and_measured_again(self):
        lines = b"".join(f"A{i}, B{i}\r\n".encode() for i in range(8))
        self.listen()
        self.exchange(self.gun(), lines, OK * 8)
        self.action("close")
        self.action("clear_queue", queue_version=self.state["queue_version"])
        self.assertEqual(self.state["waiting"], 0)
        self.assertEqual(self.state["stats"]["cleared"], 8)
        self.listen()
        self.exchange(self.gun(), lines, OK * 8)
        plc = self.attach()
        self.exchange(plc, b"1", tcp.TEXT)
        self.exchange(plc, b"ACK" + tcp.TEXT, b"ACK")
        state = self.get("state")
        self.assertEqual(state["stats"]["cleared"], 8)
        self.assertEqual(state["stats"]["total"], 8)
        self.assertEqual(state["stats"]["hold"], 0)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_invalid_lines_never_enter_the_queue(self):
        self.listen()
        for line in (b",000740", b"000740,", b"x,y,z,q", b"\xff,000740", b"A" * 257 + b",2",
                     b"GET /scan HTTP/1.1", b"000739|000740", b'{"qr1":"x","qr2":"y"}', b"X" * 16385):
            with self.subTest(length=len(line), prefix=line[:4]):
                gun = self.gun()
                self.exchange(gun, line + b"\n", ERROR)
                gun.close()
                self.await_scan(False)
                self.assertEqual(self.state["waiting"], 0)
                self.assertEqual(self.state["stats"]["total"], 0)
        self.assertFalse(self.hp.commands)

    def test_storage_failure_rejects_pair_without_losing_plc_session(self):
        self.listen()
        plc = self.attach(arm=False)
        session = self.state["gateway"]["session"]
        gun = self.gun()
        with patch.object(self.desk.line.store, "scan", side_effect=OSError("storage unavailable")):
            self.exchange(gun, b"s001,000739,000740\r\n", ERROR)
        gateway = self.await_scan(False)
        self.assertIn("保存", gateway["scan_note"])
        self.assertEqual(gateway["session"], session)
        self.exchange(plc, b"1", b"LOCK")
        self.assertFalse(self.hp.commands)
        self.assertEqual(self.state["waiting"], 0)
        self.exchange(self.gun(), b"s001,000739,000740\r\n", OK)
        self.assertEqual(self.get("state")["waiting"], 1)
