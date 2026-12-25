"""Desk + two real loopback WebSockets + HP3561 protocol emulator."""
import csv
from http.client import HTTPConnection
import io
import json
from pathlib import Path
from socket import create_server
from socketserver import StreamRequestHandler, ThreadingTCPServer
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch

from websockets.sync.client import connect
from ccl import desk
from test_desk import example, address, HP_COMMANDS


def scan(start=0):
    return b"".join(f"+{i+start}.000E-3,+3.100E+0,{i:02d}\r\n".encode() for i in reversed(range(1, 9)))


class Meter(StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        source = b"MAN\n"
        for line in self.rfile:
            self.server.commands.append(line)
            if line == b"TRIG:SOUR BUS\n":
                source = b"BUS\n"
                continue
            self.wfile.write({b"*IDN?\n": b"Hopetech,3561,V4.2.1\n", b"FUNC?\n": b"RV\n",
                              b"TRIG:SOUR?\n": source, b"TRG\n": self.server.data}[line])


class PairedLine(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        example(self.root)
        self.hp = self.serve(ThreadingTCPServer(("127.0.0.1", 0), Meter))
        self.hp.commands, self.hp.data = [], scan()
        settings = desk.read(self.root, desk.M23)
        settings["hp"].update(address(self.hp), cells_per_slot=2, channels=list(reversed(range(1, 9))))
        (self.root / desk.M23).write_bytes(desk.encode(settings))
        (self.root / desk.LAST).write_bytes(desk.encode(dict(mode="hp")))
        self.desk = self.serve(desk.Desk(self.root, "test"))
        with create_server(("127.0.0.1", 0)) as sock:
            self.config = dict(v_min=3.1, v_max=3.2, r_min=2, r_max=8,
                               order=[2, 1, 3, 4, 5, 6, 7, 8], port=sock.getsockname()[1], host="127.0.0.1")
        self.state = self.get("state")

    def serve(self, server):
        self.enterContext(server)
        thread = Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def get(self, path, body=None, status=200):
        http = HTTPConnection(self.desk.address, timeout=6)
        headers = {"Origin": "http://" + self.desk.address, "Content-Type": "application/json",
                   "X-Panel": self.desk.panel.token}
        http.request("GET" if body is None else "POST", path if path.startswith("/") else "/m2/"+path,
                     body=None if body is None else json.dumps(body), headers=headers)
        r = http.getresponse()
        raw = r.read()
        http.close()
        self.assertEqual(r.status, status, raw[:200])
        return json.loads(raw) if "json" in r.getheader("Content-Type") else raw

    def action(self, path, status=200, **kw):
        obj = self.get(path, {"confirmed":True, "stamp":self.state["stamp"], **kw}, status)
        if status == 200:
            self.state = obj
        return obj

    def endpoints(self):
        self.action("save", config=self.config)
        gw = self.action("listen")["gateway"]
        def peer(role):
            return self.enterContext(connect(f"ws://127.0.0.1:{gw['port']}/{role}", proxy=None,
                        additional_headers={"Authorization":"Bearer " + gw[role + "_token"]}, close_timeout=1))
        return peer("scan"), peer("plc")

    def ask(self, peer, good=True, **obj):
        peer.send(json.dumps(obj))
        data = json.loads(peer.recv(timeout=6))
        self.assertIs(data["ok"], good, data)
        return data

    def feed(self, scanner, a=1, b=9):
        for i in range(a, b):
            self.ask(scanner, scan_id=f"s{i}", qr1=f"A{i}", qr2=f"B{i}")

    def test_two_websocket_batches_without_ack(self):
        scanner, plc = self.endpoints()
        self.feed(scanner, 1, 17)
        self.action("arm")
        first = self.ask(plc, trigger_id="first", trigger=1)
        self.assertEqual(first["results"], [1, 0, 0, 0, 0, 0, 0, 1])
        self.hp.data = scan(1)
        second = self.ask(plc, trigger_id="second", trigger=1)
        self.assertEqual(second["results"], [1, 1, 0, 0, 0, 0, 0, 0])
        self.assertEqual(self.hp.commands, HP_COMMANDS * 2)
        self.assertEqual(self.get("state")["latest"]["state"], "ACK")

    def test_lost_websocket_before_result_is_not_credited_as_sent(self):
        scanner, plc = self.endpoints()
        self.feed(scanner, 1, 17)
        self.action("arm")
        line = self.desk.line
        entered, release, finished = Event(), Event(), Event()
        def delay(gateway, reply, send):
            entered.set()
            release.wait(5)
            line.deliver(gateway, reply, send)
            finished.set()
        with patch.object(line.gateway, "_deliver", delay):
            plc.send(json.dumps(dict(trigger=1, trigger_id="lost")))
            try:
                self.assertTrue(entered.wait(3))
                plc.close()
            finally:
                release.set()
            self.assertTrue(finished.wait(3))
        state = self.get("state")
        self.assertFalse(state["armed"])
        self.assertEqual(state["latest"]["state"], "DONE")
        self.assertEqual(state["waiting"], 8)
        self.assertIn("发送中断", state["message"])
        self.action("arm", 400)
        self.action("ack", trigger_id="lost")
        self.assertEqual(self.hp.commands, HP_COMMANDS)

    def test_pair_mapping_limits_ack_and_restart(self):
        scanner, plc = self.endpoints()
        trigger = dict(trigger_id="LINE-001", trigger=1)
        self.ask(plc, False, **trigger)
        self.action("arm")
        self.action("save", 400, config=self.config)
        self.get("/start", dict(consent="hp", confirmed=True, set_bus=True, slots=[1], cycle=7), 400)
        self.feed(scanner, 1, 8)
        self.feed(scanner, 1, 2)
        self.ask(scanner, False, scan_id="s1", qr1="A1", qr2="CORRUPT")
        self.ask(plc, False, **trigger)
        self.assertFalse(self.hp.commands)
        self.feed(scanner, 8, 10)
        self.ask(plc, False, trigger_id="BAD", trigger=True)
        reply = self.ask(plc, **trigger)
        self.assertEqual(reply["state"], "RESULT")
        self.assertEqual(reply["results"], [1, 0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(self.ask(plc, **trigger)["state"], "ACK")
        self.assertEqual(self.hp.commands, HP_COMMANDS)
        state = self.get("state")
        self.assertEqual(state["waiting"], 1)
        self.assertEqual(state["stats"]["passed"], 6)
        self.assertIn("收到八路", state["meter"])
        rows = state["latest"]["rows"]
        self.assertEqual([(r["slot"],r["qr1"],r["mohm"]) for r in rows[:2]], [(1,"A2",8), (2,"A1",7)])
        self.assertEqual(rows[0]["limits"]["r_min"], 2)
        self.assertEqual(rows[0]["volts"], 3.1)
        self.assertEqual(state["pending"][0]["qr2"], "B9")
        self.assertEqual(len(self.get("history?day="+state["today"]+"&page=1")["rows"]), 9)
        raw = self.get("export?day="+state["today"])
        csv_rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(len(csv_rows), 10)
        self.assertEqual(csv_rows[1][3:5], ["A1","B1"])
        self.assertEqual(csv_rows[1][11:13], ["PASS","0"])
        self.ask(plc, False, trigger_id="LINE-001", ack=[1]*8)
        self.ask(plc, False, trigger_id="LINE-002", trigger=1)
        self.action("close")
        self.assertFalse(self.get("state")["armed"])
        self.desk.shutdown()
        self.desk.server_close()
        self.desk = self.serve(desk.Desk(self.root, "test"))
        self.state = self.get("state")
        self.assertFalse(self.state["gateway"]["running"])
        self.assertEqual(self.state["config"], self.config)
        self.assertEqual(self.state["latest"]["rows"], rows)
        scanner, plc = self.endpoints()
        self.assertEqual(self.ask(plc, **trigger)["state"], "ACK")
        self.assertEqual(self.ask(plc, trigger_id="LINE-001", ack=reply["results"])["state"], "ACK")
        self.assertEqual(self.ask(plc, **trigger)["state"], "ACK")
        self.assertEqual(self.hp.commands, HP_COMMANDS)

    def test_missing_duplicate_and_single_channel_fail_but_stale_scan_blocks_results(self):
        scanner, plc = self.endpoints()
        # Keep every valid reading in range so missing and duplicate codes determine the outcome.
        self.hp.data = scan().replace(b"+8.000E-3", b"+7.000E-3").replace(b"+1.000E-3", b"+2.000E-3")
        self.ask(scanner, scan_id="n", qr1="NA", qr2="NA")
        self.feed(scanner, 2, 8)
        self.ask(scanner, scan_id="d", qr1="B2", qr2="B8")
        self.action("arm")
        res = self.ask(plc, trigger_id="NA", trigger=1)
        self.assertEqual(res["state"], "RESULT")
        self.assertEqual(res["results"], [1, 1, 0, 0, 0, 0, 0, 1])
        self.assertTrue(self.get("state")["armed"])
        self.ask(plc, False, trigger_id="NA", ack=[0]*8)
        self.assertEqual(self.ask(plc, trigger_id="NA", ack=res["results"])["state"], "ACK")
        self.feed(scanner, 9, 17)
        stale = self.ask(plc, trigger_id="stale", trigger=1)
        self.assertEqual(stale["state"], "HOLD")
        self.assertEqual(stale["hold"], list(range(1, 9)))
        self.assertNotIn("results", stale)
        self.assertFalse(self.get("state")["armed"])
        self.ask(plc, False, trigger_id="stale", ack=[1]*8)
        self.action("arm", 400)
        self.action("ack", trigger_id="stale")
        self.action("arm")
        self.hp.data = scan(1).replace(b"+2.000E-3", b"+1.000E+10")
        self.feed(scanner, 17, 25)
        error = self.ask(plc, trigger_id="bad", trigger=1)
        self.assertEqual(error["state"], "RESULT")
        self.assertEqual(error["results"], [1, 1, 0, 0, 0, 0, 0, 1])
        rows = self.get("state")["latest"]["rows"]
        self.assertEqual([r["code"] for r in rows], error["results"])
        self.assertEqual(rows[-1]["status"], "FAIL")
        self.assertIsNone(rows[-1]["mohm"])
        self.assertEqual(self.ask(plc, trigger_id="bad", ack=error["results"])["state"], "ACK")
        self.assertEqual(self.hp.commands, HP_COMMANDS*3)

    def test_settings_and_scan_validation(self):
        for values in [dict(v_max=3.1),dict(r_min=-1),dict(r_max=None),dict(order=[1]*8),
                       dict(host="0.0.0.0"),dict(port=True),dict(v_min=False)]:
            self.action("save", 400, config=dict(self.config, **values))
        self.action("save", 400, config=self.config, stamp="stale")
        self.action("scan", 400, qr1="x", qr2="", scan_id="s1")
        self.action("scan", qr1="000739", qr2="000740", scan_id="manual-1")
        self.assertEqual(self.state["waiting"], 1)
        self.assertEqual(self.state["pending"][0]["qr1"], "000739")
        self.get("export?day=../no", status=400)
        self.action("arm", 400)
        self.assertFalse(self.hp.commands)

    def test_interrupted_reservation_never_retriggered(self):
        for i in range(8):
            self.action("scan", scan_id=str(i), qr1=str(i), qr2="Y"+str(i))
        store = self.desk.line.store
        store.reserve("cut", 123, self.config, self.config["order"])
        self.desk.shutdown()
        self.desk.server_close()
        self.desk = self.serve(desk.Desk(self.root, "test"))
        state = self.get("state")
        self.assertEqual(state["latest"]["state"], "DONE")
        self.assertEqual(state["stats"]["hold"], 8)
        self.assertFalse(state["armed"])
        self.assertFalse(self.hp.commands)

    def test_modified_hp_settings_revoke_arm(self):
        scanner, plc = self.endpoints()
        self.action("arm")
        self.feed(scanner)
        with (self.root/desk.M23).open("a") as f:
            f.write(" ")
        self.ask(plc, False, trigger=1, trigger_id="changed")
        self.assertFalse(self.get("state")["armed"])
        self.assertFalse(self.hp.commands)

    def test_reopened_service_rejects_stale_consent_and_shifted_batch(self):
        self.action("save", config=self.config)
        stale = self.action("listen")["stamp"]
        self.action("close")
        self.action("listen")
        self.action("arm", 400, stamp=stale)
        self.assertFalse(self.get("state")["armed"])
        self.action("arm")
        line = self.desk.line
        keys = [str(i) for i in range(1, 10)]
        for key in keys:
            line.receive(line.gateway, "scan", dict(scan_id=key, qr1="a"+key, qr2="b"+key))
        with self.assertRaisesRegex(ValueError, "扫码事件顺序"):
            line.receive(line.gateway, "plc", dict(trigger=1, trigger_id="t", scan_ids=keys[1:]))
        self.assertFalse(self.hp.commands)
        result = line.receive(line.gateway, "plc", dict(trigger=1, trigger_id="t", scan_ids=keys[:8]))
        self.assertEqual(result["state"], "RESULT")
        self.assertEqual(self.hp.commands, HP_COMMANDS)
        self.assertEqual(self.get("state")["waiting"], 1)
