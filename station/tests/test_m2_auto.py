"""Machine 2 automatic production: the workbench opens the service and authorises the PLC by itself.

Desk + scanner WebSocket + ordinary PLC TCP + HP3561 protocol emulator, all on loopback.
"""
from http.client import HTTPConnection
import json
from pathlib import Path
from socket import create_connection, create_server
from socketserver import ThreadingTCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from websockets.sync.client import connect

from ccl import desk, m2_line
from test_desk import example, address
from test_m2_line import Meter, scan

LOCAL = "127.0.0.1"
FIRST, SECOND = b"10000001", b"11000000"


class AutoProduction(TestCase):
    def setUp(self):
        self.enterContext(patch.object(m2_line, "AUTO_RETRY_S", .05))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        example(self.root)
        self.hp = self.enterContext(ThreadingTCPServer((LOCAL, 0), Meter))
        self.hp.commands, self.hp.data = [], scan()
        thread = Thread(target=self.hp.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.hp.shutdown)
        settings = desk.read(self.root, desk.M23)
        settings["hp"].update(address(self.hp), cells_per_slot=2, channels=list(reversed(range(1, 9))))
        (self.root / desk.M23).write_bytes(desk.encode(settings))
        (self.root / desk.LAST).write_bytes(desk.encode(dict(mode="hp")))
        with create_server((LOCAL, 0)) as plc, create_server((LOCAL, 0)) as scanner:
            self.config = dict(v_min=3.1, v_max=3.2, r_min=2, r_max=8, order=[2, 1, 3, 4, 5, 6, 7, 8], host=LOCAL,
                               port=plc.getsockname()[1], scan_port=scanner.getsockname()[1],
                               plc_protocol="tcp", plc_ip=LOCAL)
        self.reachable, self.probed = True, []
        self.start()

    def start(self, produce=0):
        self.d = desk.Desk(self.root, "test", produce=produce)
        if self.d.line:
            self.d.line.probe = self.probe
        Thread(target=self.d.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(self.d.server_close)
        self.addCleanup(self.d.shutdown)
        self.state = self.api("state")
        self.d.line.probe = self.probe

    def probe(self, host, port):
        self.probed.append((host, port))
        return self.reachable

    def restart(self, produce=2):
        self.d.shutdown()
        self.d.server_close()
        self.start(produce)

    def api(self, path, data=None, code=200):
        http = HTTPConnection(self.d.address, timeout=6)
        headers = {"Origin": "http://" + self.d.address, "Content-Type": "application/json", "X-Panel": self.d.panel.token}
        http.request("GET" if data is None else "POST", path if path.startswith("/") else "/m2/" + path,
                     body=None if data is None else json.dumps(data), headers=headers)
        r = http.getresponse()
        raw = r.read()
        http.close()
        self.assertEqual(r.status, code, raw[:200])
        return json.loads(raw)

    def act(self, name, code=200, **fields):
        data = self.api(name, dict(confirmed=True, stamp=self.state["stamp"], **fields), code)
        if code == 200:
            self.state = data
        return data

    def until(self, test, text, seconds=4):
        deadline = monotonic() + seconds
        while True:
            self.state = self.api("state")
            if test(self.state):
                return self.state
            if monotonic() > deadline:
                self.fail(f"{text}: {self.state['message']} / {self.state['auto']}")
            sleep(.02)

    def enable(self, **extra):
        self.act("save", config=dict(self.config, auto_production=True, **extra))
        self.act("auto_start")
        self.assertTrue(self.state["auto"]["active"])

    def armed(self):
        return self.until(lambda s: s["armed"], "not authorised")

    def scanner(self, first=1, count=16):
        state = self.until(lambda s: s["gateway"]["running"], "service not opened")
        peer = self.enterContext(connect(f"ws://{LOCAL}:{self.config['scan_port']}/scan", proxy=None,
                                 additional_headers={"Authorization": "Bearer " + state["gateway"]["scan_token"]}, close_timeout=1))
        for i in range(first, first + count):
            peer.send(json.dumps(dict(scan_id=f"s{i}", qr1=f"A{i}", qr2=f"B{i}")))
            self.assertIs(json.loads(peer.recv(timeout=6))["ok"], True)
        return peer

    def client(self):
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        return self.enterContext(create_connection((LOCAL, self.config["port"]), timeout=4))

    def exchange(self, plc, sent, expected):
        plc.sendall(sent)
        if expected is None:
            from select import select
            self.assertFalse(select([plc], [], [], .15)[0])
            return
        got = b""
        while len(got) < len(expected):
            chunk = plc.recv(len(expected) - len(got))
            if not chunk:
                break
            got += chunk
        self.assertEqual(got, expected)

    def test_off_by_default_and_old_settings_files_stay_off(self):
        self.assertIs(self.state["config"]["auto_production"], False)
        self.assertEqual(self.state["auto"], dict(enabled=False, active=False, hold="", fatal=False, note="",
                                                  launched=False, instrument=None))
        self.assertIn("启用自动生产", self.act("auto_start", 400)["error"])
        # A file written before v0.4.22 has no such key. It loads unchanged and stays off.
        self.act("save", config=self.config)
        saved = (self.root / "m2-line.local.json").read_bytes()
        self.assertNotIn(b"auto_production", saved)
        self.restart(produce=2)
        self.assertEqual(self.state["config"], self.config)
        sleep(.6)
        state = self.api("state")
        self.assertFalse(state["gateway"]["running"])
        self.assertEqual((state["auto"]["enabled"], state["auto"]["active"], state["auto"]["launched"]), (False, False, True))
        self.assertEqual((self.root / "m2-line.local.json").read_bytes(), saved)
        self.assertEqual(self.probed, [])
        for bad in ("yes", 1, None):
            self.assertIn("自动生产", self.act("save", 400, config=dict(self.config, auto_production=bad))["error"])

    def test_production_entry_opens_the_service_authorises_and_keeps_running(self):
        self.act("save", config=dict(self.config, auto_production=True))
        self.restart(produce=2)
        home = self.api("/home/state")
        self.assertEqual((home["machine"], home["produce"], home["note"]), (2, 2, ""))
        waiting = self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.assertFalse(waiting["armed"])
        self.assertEqual(self.probed[0], (LOCAL, self.hp.server_address[1]))
        self.scanner()
        plc = self.client()
        state = self.armed()
        self.assertEqual((state["auto"]["active"], state["auto"]["hold"], state["auto"]["instrument"]), (True, "", True))
        self.assertIn("等待 PLC 信号", state["message"])
        self.exchange(plc, b"1", FIRST)
        self.hp.data = scan(1)
        self.exchange(plc, b"1", SECOND)
        state = self.until(lambda s: s["latest"]["state"] == "ACK" and not s["busy"], "second batch not closed")
        self.assertTrue(state["armed"])
        self.assertEqual((state["latest"]["cycle"], state["waiting"]), (2, 0))
        self.assertEqual(len(self.probed), 1)

    def test_start_button_does_the_same_without_the_production_entry(self):
        self.enable()
        self.assertFalse(self.state["auto"]["launched"])
        self.scanner(count=8)
        plc = self.client()
        self.armed()
        self.exchange(plc, b"1", FIRST)

    def test_reconnect_without_an_unfinished_batch_is_authorised_again(self):
        self.enable()
        self.scanner()
        plc = self.client()
        first = self.armed()["gateway"]["session"]
        self.exchange(plc, b"1", FIRST)
        plc.close()
        self.until(lambda s: not s["gateway"]["plc"] and not s["armed"], "authorisation kept after the PLC left")
        again = self.client()
        state = self.armed()
        self.assertNotEqual(state["gateway"]["session"], first)
        self.hp.data = scan(1)
        self.exchange(again, b"1", SECOND)

    def test_pausing_withdraws_the_authorisation_until_started_again(self):
        self.enable()
        plc = self.client()
        self.armed()
        self.assertIn("先暂停自动生产", self.act("arm_retest", 400, session=self.state["gateway"]["session"],
                                            queue_version=self.state["queue_version"])["error"])
        for name in ("auto_stop", "disarm"):
            self.act(name)
            self.assertEqual((self.state["armed"], self.state["auto"]["hold"]), (False, m2_line.AUTO_PAUSED))
            sleep(.4)
            self.assertFalse(self.api("state")["armed"])
            self.exchange(plc, b"1", None)
            self.act("auto_start")
            self.armed()

    def test_debug_retest_needs_a_pause_and_leaves_production_paused(self):
        self.enable()
        self.scanner(count=8)
        plc = self.client()
        self.armed()
        self.act("auto_stop")
        self.act("arm_retest", session=self.state["gateway"]["session"], queue_version=self.state["queue_version"])
        self.assertTrue(self.state["retest_armed"])
        self.exchange(plc, b"1", FIRST)
        state = self.until(lambda s: not s["armed"] and not s["busy"], "re-test authorisation kept")
        self.assertEqual((state["auto"]["active"], state["auto"]["hold"]), (True, m2_line.AUTO_PAUSED))
        sleep(.4)
        self.assertFalse(self.api("state")["armed"])

    def test_closing_the_service_pauses_until_started_again(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.act("close")
        self.assertEqual((self.state["gateway"]["running"], self.state["auto"]["hold"]), (False, m2_line.AUTO_PAUSED))
        sleep(.4)
        self.assertFalse(self.api("state")["gateway"]["running"])
        self.act("auto_start")
        self.until(lambda s: s["gateway"]["running"], "service not reopened")

    def test_batch_on_hold_stops_production_until_it_is_reset_on_this_pc(self):
        self.enable()
        self.scanner()
        plc = self.client()
        self.armed()
        self.hp.data = scan().replace(b",08", b",07")
        self.exchange(plc, b"1", None)
        held = self.until(lambda s: not s["busy"] and s["latest"]["state"] == "DONE", "batch not on hold")
        self.assertFalse(held["armed"])
        state = self.until(lambda s: "尚未结束" in s["auto"]["note"], "no reason shown")
        self.assertEqual((state["armed"], state["auto"]["active"], state["auto"]["hold"]), (False, True, ""))
        home = self.api("/home/state")["line"]
        self.assertEqual(home["pending"], dict(cycle=1, state="DONE"))
        sleep(.3)
        self.assertFalse(self.api("state")["armed"])
        self.hp.data = scan(1)
        self.act("ack", trigger_id=held["latest"]["trigger_id"])
        self.armed()
        self.exchange(plc, b"1", SECOND)

    def test_meter_out_of_reach_keeps_the_service_closed_until_it_answers(self):
        self.reachable = False
        self.enable()
        state = self.until(lambda s: "连不上" in s["auto"]["note"], "no reason shown")
        self.assertEqual((state["gateway"]["running"], state["auto"]["instrument"]), (False, False))
        self.reachable = True
        state = self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.assertIs(state["auto"]["instrument"], True)

    def test_preview_only_scanning_and_missing_limits_are_never_authorised(self):
        preview = dict(self.config, scan_protocol="tcp", scan_ip=LOCAL, scan_preview=True, auto_production=True)
        self.act("save", config=preview)
        self.assertIn("仅预览", self.act("auto_start", 400)["error"])
        self.act("save", config=dict(self.config, v_min=None, v_max=None, r_min=None, r_max=None, auto_production=True))
        self.assertIn("上下限", self.act("auto_start", 400)["error"])
        self.assertFalse(self.api("state")["auto"]["active"])

    def test_switching_the_setting_off_ends_it(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.act("close")
        self.act("save", config=self.config)
        self.assertEqual((self.state["auto"]["enabled"], self.state["auto"]["active"]), (False, True))
        state = self.until(lambda s: not s["auto"]["active"], "still active")
        self.assertFalse(state["gateway"]["running"])

    def test_storage_fault_stops_production_until_the_workbench_is_restarted(self):
        self.enable()
        self.scanner(count=8)
        plc = self.client()
        self.armed()
        with patch.object(self.d.line.store, "finish", side_effect=OSError("disk")):
            plc.sendall(b"1")
            state = self.until(lambda s: s["auto"]["fatal"], "fault not latched")
        self.assertEqual((state["armed"], state["auto"]["active"]), (False, True))
        self.assertIn("保存失败", state["auto"]["hold"])
        self.assertIn("重启工作台", self.act("auto_start", 400)["error"])

    def test_home_page_reports_machine_2(self):
        home = self.api("/home/state")
        self.assertEqual((home["machine"], home["line"]["machine"], home["line"]["pending"]), (2, 2, None))
        self.assertEqual((home["line"]["ready"], home["line"]["armed"], home["line"]["running"]), ("", False, False))
        self.assertEqual(home["line"]["auto"]["enabled"], False)
        self.act("save", config=self.config)
        self.act("scan", scan_id="manual-1", qr1="A1", qr2="B1")
        home = self.api("/home/state")
        self.assertEqual((home["line"]["pending"], home["line"]["stats"]["waiting"]), (None, 1))
