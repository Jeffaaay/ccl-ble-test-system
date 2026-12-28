"""M1 workbench with two real loopback WebSockets, isolated storage and synthetic readings."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from http.client import HTTPConnection
import json
from pathlib import Path
from select import select
from time import monotonic, sleep
from ccl import m1_line
from socket import create_connection, create_server
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch, Mock

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from ccl import desk, m1_inspection, m1_live, cmp180_live
from ccl.m1_inspection import measure as acquire_eight, verify_id as read_tag
from test_m1_live import Stand
from test_cmp180_live import FakeSocket, GOOD, MISS, MOD, POWER, payload
from test_desk import example
from test_inkjet_live import serve, YES, NO, HOST, read_exact
from ccl.inkjet import field_packet, BLANK_PACKET, CLEAR_PACKET


def rows():
    return [dict(port=port, slot=i, channel=9-i, status="FAIL" if i in (3, 6) else "PASS",
                 code=int(i in (3, 6)), tag_id=f"0000000000{i:02x}", volts=3.1, ohms=5.5,
                 power_dbm={"37":-12, "38":-13, "39":-14}, reason="模拟")
            for i, port in enumerate(m1_inspection.PORTS, 1)]


class Workbench(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        example(self.root)
        cfg = desk.read(self.root, desk.M1)
        cfg.update(board="8TO1 0.1.0", serials={"P6":"ALPHA", "A":"", "B":""},
                   cmp_ip="192.0.2.1", switch_ip="192.0.2.2",
                   rf_ports={str(8-i):p for i,p in enumerate(m1_inspection.PORTS)},
                   attenuation_db={str(i):i/2 for i in range(1,9)})
        (self.root / desk.M1).write_bytes(desk.encode(cfg))
        (self.root / desk.LAST).write_bytes(desk.encode({"mode":"combined"}))
        self.measure = self.enterContext(patch.object(m1_inspection, "measure",
                                        return_value=(rows(), "M1-simulated", 2500)))
        self.recheck = self.enterContext(patch.object(m1_inspection, "verify_id",
                                        return_value=("000000000001", "RF24")))
        self.start()
        with create_server(("127.0.0.1",0)) as a, create_server(("127.0.0.1",0)) as b:
            self.config = dict(self.state["config"], voltage_mode="sleep", v_min=2.8, v_max=3.4,
                               plc_protocol="ws", verify_protocol="ws",
                               dbm_min=-18, dbm_max=-8, port=a.getsockname()[1], verify_port=b.getsockname()[1])

    def start(self):
        self.d = desk.Desk(self.root,"test")
        thread = Thread(target=self.d.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(self.d.server_close)
        self.addCleanup(self.d.shutdown)
        self.state = self.api("state")

    def api(self, path, data=None, code=200):
        http = HTTPConnection(self.d.address,timeout=6)
        headers={"Origin":"http://"+self.d.address, "Content-Type":"application/json","X-Panel":self.d.panel.token}
        http.request("GET" if data is None else "POST", path if path.startswith("/") else "/m1/"+path,
                     body=None if data is None else json.dumps(data), headers=headers)
        r=http.getresponse()
        raw=r.read()
        http.close()
        self.assertEqual(r.status,code,raw[:180])
        return json.loads(raw) if "json" in r.getheader("Content-Type") else raw

    def act(self, name, code=200, **fields):
        data = self.api(name, dict(confirmed=True, stamp=self.state["stamp"], **fields), code)
        if code == 200:
            self.state = data
        return data

    def peer(self, role, port=None):
        gw=self.state["gateway"]
        port=port or gw["port" if role=="plc" else "verify_port"]
        return self.enterContext(connect(f"ws://127.0.0.1:{port}/{role}", proxy=None,
                         additional_headers={"Authorization":"Bearer "+gw[role+"_token"]},close_timeout=1))

    def held(self, peer):
        peer.send("1")
        deadline = monotonic() + 6
        while monotonic() < deadline:
            pending = self.api("state")["pending"]
            if pending and pending["state"] == "DONE":
                with self.assertRaises(TimeoutError):
                    peer.recv(timeout=.12)
                return m1_line.response(pending)
            sleep(.02)
        self.fail("missing blocked batch")

    def send(self, peer, obj, ok=True):
        if obj == 1:
            peer.send("1")
            if not ok:
                with self.assertRaises(TimeoutError):
                    peer.recv(timeout=.12)
                return
            wire = peer.recv(timeout=6)
            self.assertRegex(wire, r"^[01]{8}\Z")
            return dict(results=list(map(int,wire)))
        peer.send(json.dumps(obj))
        reply=json.loads(peer.recv(timeout=6))
        self.assertIs(reply["ok"],ok,reply)
        return reply

    def listen(self):
        self.act("save",config=self.config)
        self.act("listen")
        self.act("arm")
        return self.peer("plc"),self.peer("verify")

    def printer_setup(self, tcp=False):
        server = self.enterContext(create_server((HOST, 0)))
        server.settimeout(4)
        self.pool = self.enterContext(ThreadPoolExecutor(1))
        self.target = dict(printer_host=HOST, printer_port=server.getsockname()[1])
        self.config.update(self.target)
        if tcp:
            self.config.update(plc_protocol="tcp",plc_ip=HOST,verify_protocol="tcp",verify_ip="")
        self.act("save",config=self.config)
        self.act("listen")
        if tcp:
            plc = self.enterContext(create_connection((HOST,self.config["port"]),timeout=5))
            plc.sendall(b"1")
            self.assertFalse(select([plc], [], [], .1)[0])
        else:
            plc = self.peer("plc")
        self.state = self.api("state")
        gateway = self.state["gateway"]
        data = dict(self.target, print_enabled=True, session=gateway["session"],
                    printer_connection=gateway["connection"])
        self.act("arm",400,**(data | {"printer_connection":"old"}))
        self.act("arm",400,**(data | {"printer_host":"127.0.0.2"}))
        self.act("arm",**data)
        self.assertTrue(self.state["print_enabled"])
        return server,plc

    def test_tcp_print_order_and_manual_never_resend(self):
        server,plc = self.printer_setup(tcp=True)
        sent = self.pool.submit(serve,server,[YES]*8)
        plc.sendall(b"1")
        self.assertEqual(read_exact(plc,8), b"00100100")
        self.assertEqual(sent.result(4),[BLANK_PACKET if r["code"] else field_packet(r["tag_id"]) for r in rows()])
        self.measure.assert_called_once()
        self.state=self.api("state")
        self.assertEqual(self.state["printer"]["last"]["accepted"],8)
        self.assertEqual(self.state["latest"]["state"],"ACK")
        self.act("close")
        self.assertFalse(self.state["print_enabled"])
        with patch.object(self.d.line.printer,"send_batch") as send:
            self.act("manual")
            if (worker:=self.d.line.worker):
                worker.join(3)
            self.state=self.api("state")
            self.act("verify",cycle=1,slot=1,qr="000000000001")
            if (worker:=self.d.line.worker):
                worker.join(3)
            self.assertEqual(self.api("state")["verification"]["state"],"MATCH")
            send.assert_not_called()

    def test_one_group_is_saved_without_the_others(self):
        base = self.state["config"]
        self.assertEqual(("tcp", "", None), (base["plc_protocol"], base["plc_ip"], base["v_min"]))
        order = dict(order=base["order"])
        verify = dict(verify_protocol="tcp", verify_port=base["verify_port"], verify_ip="", verify_rf="RF2.5")
        self.act("save", 400, group="other", config=verify | order)
        self.act("save", 400, group="verify", config=dict(verify_rf="RF2.5") | order)
        self.act("save", 400, group="verify", config=verify | order | dict(plc_ip="127.0.0.1"))
        self.act("save", 400, group="verify", config=verify | order | dict(verify_rf="RF1.1"))
        self.assertIn("复检参数", self.act("save", group="verify", config=verify | order)["message"])
        saved = self.api("state")["config"]
        self.assertEqual(base | dict(verify_rf="RF2.5"), saved)
        self.assertIn("PLC", self.act("listen", 400)["error"])
        plc = dict(host="127.0.0.1", plc_protocol="tcp", port=self.config["port"], plc_ip="127.0.0.1")
        self.act("save", 400, group="plc", config=plc | order | dict(port=base["verify_port"]))
        self.act("save", group="plc", config=plc | order)
        self.act("save", group="voltage", config=dict(voltage_mode="sleep", v_min=2.8, v_max=3.4) | order)
        self.assertIn("补全", self.act("listen", 400)["error"])
        self.act("save", 400, group="radio", config=dict(dbm_min=-8, dbm_max=-18) | order)
        self.act("save", group="radio", config=dict(dbm_min=-18, dbm_max=-8) | order)
        self.act("save", 400, group="auto", config=dict(auto_production=False, auto_print=True) | order)
        self.act("save", group="printer", config=dict(printer_host="192.0.2.9", printer_port=9100) | order)
        saved = self.api("state")["config"]
        self.assertEqual((2.8, -8, "RF2.5", "192.0.2.9", "127.0.0.1"),
                         (saved["v_min"], saved["dbm_max"], saved["verify_rf"], saved["printer_host"], saved["plc_ip"]))
        self.act("listen")
        self.act("close")
        self.d.shutdown()
        self.d.server_close()
        self.start()
        self.assertEqual(saved, self.state["config"])

    def test_recheck_debug_reads_the_ninth_port_without_a_first_test(self):
        self.assertIsNone(self.state["debug"])
        self.act("save", config=self.config)
        self.act("verify", 400, cycle=1, slot=1, qr="000000000001")
        self.act("verify_debug", 400, qr=" padded ")
        for qr, state in (("", "READ"), ("000000000001", "MATCH"), ("00000000000A", "MISMATCH")):
            self.act("verify_debug", qr=qr)
            if (worker := self.d.line.worker):
                worker.join(3)
            debug = self.api("state")["debug"]
            self.assertEqual((state, "000000000001", qr, None), (debug["state"], debug["tag_id"], debug["qr"], debug["first"]))
        self.recheck.return_value = ("", "RF24")
        self.act("verify_debug", qr="000000000001")
        if (worker := self.d.line.worker):
            worker.join(3)
        self.assertEqual("HOLD", self.api("state")["debug"]["state"])
        state = self.api("state")
        self.assertEqual((None, 0), (state["verification"], state["stats"]["total"]))
        self.act("listen")
        self.act("verify_debug", 400, qr="")

    def test_printer_rejection_retains_values_blocks_replay_and_requires_review(self):
        server,plc=self.printer_setup()
        sent=self.pool.submit(serve,server,[YES,NO])
        result=self.held(plc)
        self.assertEqual(len(sent.result(4)),2)
        self.assertEqual(result["state"],"HOLD")
        self.assertEqual(self.held(plc),result)
        self.measure.assert_called_once()
        self.state=self.api("state")
        self.assertTrue(self.state["printer"]["blocked"])
        self.assertEqual(self.state["printer"]["last"]["accepted"],1)
        self.assertFalse(self.state["print_enabled"])
        self.assertEqual(self.state["latest"]["rows"][2]["measured_status"],"FAIL")
        self.assertEqual(self.state["latest"]["rows"][2]["volts"],3.1)
        key=result["trigger_id"]
        self.act("reset",400,trigger_id=key)
        self.act("printer_resolve",400,key=key)
        self.act("close")
        self.act("printer_clear",400,**self.target,confirm="清空喷码队列")
        self.act("printer_resolve",400,key="wrong")
        self.act("printer_resolve",key=key)
        self.act("reset",trigger_id=key)
        self.assertEqual(self.state["printer"]["last"]["state"],"RESOLVED")
        self.assertEqual(self.state["stats"]["hold"],8)

    def test_m1_hold_never_prints_and_confirmed_clear_is_separate(self):
        server,plc=self.printer_setup()
        self.measure.return_value[0][3]["tag_id"] = self.measure.return_value[0][0]["tag_id"]
        with patch.object(self.d.line.printer,"send_batch") as send:
            result=self.held(plc)
            self.assertEqual(result["state"],"HOLD")
            send.assert_not_called()
        self.act("close")
        self.act("printer_clear",400,**self.target,confirm="清空喷码队列")
        self.act("reset",trigger_id=result["trigger_id"])
        self.act("printer_clear",400,**self.target)
        self.act("printer_clear",400,**self.target,confirm="清队列")
        sent=self.pool.submit(serve,server,[YES])
        self.act("printer_clear",**self.target,confirm="清空喷码队列")
        if (worker:=self.d.line.worker):
            worker.join(3)
        self.assertEqual(sent.result(4),[CLEAR_PACKET])
        self.assertEqual(self.api("state")["printer"]["last"]["state"],"RECEIVED")

    def test_upgrade_old_address_and_crash_between_stage_and_receipts(self):
        old={k:v for k,v in self.config.items() if not k.startswith("printer_")}
        self.d.shutdown()
        self.d.server_close()
        (self.root/"m1-line.local.json").write_bytes(desk.encode(old))
        self.start()
        self.assertFalse(self.state["printer_saved"])
        self.assertFalse(self.state["print_enabled"])
        self.assertEqual(self.state["config"],old|{"printer_host":"192.168.8.66","printer_port":5300})
        store=self.d.line.store
        store.begin("interrupted",7,dict(self.config,print_enabled=True,manual=False))
        store.stage_print("interrupted",rows(),"archive",77)
        self.assertEqual(store.active()["state"],"BUSY")
        with self.assertRaises(ValueError):
            store.ack("interrupted",[0,0,1,0,0,1,0,0])
        self.d.shutdown()
        self.d.server_close()
        self.start()
        self.assertFalse(self.state["armed"])
        self.assertIsNone(self.state["printer"]["last"])
        self.assertEqual(self.state["pending"]["folder"],"archive")
        self.assertEqual(self.state["pending"]["rows"][0]["volts"],3.1)
        self.assertEqual(self.state["stats"]["hold"],8)
        self.measure.assert_not_called()

    def test_routes_config_consent_and_failure_cleanup(self):
        self.assertIn("一号机产线工作台",self.api("/field").decode())
        self.assertIn("RF2.4",self.api("/m1").decode())
        self.api("/m2/state",code=400)
        self.assertEqual(self.config["order"],list(range(8,0,-1)))
        self.assertFalse(self.state["gateway"]["running"])
        self.assertTrue(self.state["ready"])
        self.act("manual",400)
        self.act("arm",400)
        for bad in (dict(dbm_max=False),dict(dbm_min=0),dict(v_min=3.4),
                    dict(order=list(range(1,9))),dict(port=self.config["verify_port"])):
            self.act("save",400,config=self.config|bad)
        # Unfinished limits may be stored since v0.4.24. They are refused when the service opens.
        for unfinished in (dict(v_min=None),dict(voltage_mode="")):
            self.act("save",config=self.config|unfinished)
            self.assertIn("补全",self.act("listen",400)["error"])
        self.act("save",config=self.config)
        with create_server(("127.0.0.1",self.config["verify_port"])):
            self.act("listen",400)
        self.act("listen")
        with self.assertRaises(InvalidStatus):
            self.peer("verify",self.config["port"])
        self.send(self.peer("plc"),1,False)
        self.act("manual",400)
        self.api("/start",dict(slots=[1],consent="combined",cycle=5,confirmed=True),400)
        self.api("/configure",{},400)
        self.act("close")
        self.assertFalse(self.state["gateway"]["running"])
        self.measure.assert_not_called()

    def test_trigger_followup_and_history(self):
        plc,verify=self.listen()
        reply=self.send(plc,1)
        self.assertEqual(reply["results"],[0,0,1,0,0,1,0,0])
        self.measure.assert_called_once()
        state=self.api("state")
        self.assertEqual(state["latest"]["config"]["limits"]["peak_power_dbm"],[-18,-8])
        self.assertEqual([s["print_value"] for s in state["latest"]["rows"]],
                         [s["tag_id"] if s["code"]==0 else "" for s in rows()])
        self.assertIsNone(state["pending"])
        query=dict(request_id="V01",cycle=1,slot=1,qr="000000000001")
        self.send(verify,dict(query,slot=3),False)
        result=self.send(verify,query)
        self.assertEqual(result["state"],"MATCH")
        self.assertEqual(self.send(verify,query),result)
        self.send(verify,dict(query,slot=2),False)
        self.recheck.assert_called_once()
        self.assertEqual(self.send(verify,dict(query,request_id="V02",qr="wrong"))["state"],"MISMATCH")
        self.recheck.return_value=("", "NO_SIGNAL")
        self.assertEqual(self.send(verify,dict(query,request_id="V03"))["state"],"HOLD")
        day=state["today"]
        history=self.api(f"history?day={day}")
        self.assertEqual((history["passed"],history["failed"]),(6,2))
        self.assertEqual(history["rows"][0]["verify_state"],"HOLD")
        self.assertIn(b"000000000001",self.api(f"export?day={day}"))
        self.api("export?day=bad",code=400)
        self.act("close")

    def test_reopen_and_acquisition_timeout(self):
        plc,_=self.listen()
        self.send(plc,1)
        self.act("close")
        self.act("listen")
        plc=self.peer("plc")
        self.send(plc,1,False)
        self.measure.assert_called_once()
        self.state=self.api("state")
        self.act("arm")
        self.measure.side_effect = TimeoutError("CMP180 超时")
        failed = self.send(plc, 1)
        self.assertEqual(failed["results"], [1]*8)
        self.assertEqual(self.measure.call_count, 2)
        self.assertIsNone(self.api("state")["pending"])

    def test_switch_not_connected_saves_real_failure_without_print_or_verify(self):
        _, plc = self.printer_setup()
        self.measure.side_effect = acquire_eight
        with (patch.object(m1_live.wire, "connect", side_effect=ConnectionRefusedError("板卡未连接")) as dial,
              patch.object(self.d.line.printer, "send_batch") as send):
            failed = self.send(plc, 1)
            self.assertEqual(failed["results"], [1]*8)
            dial.assert_called_once()
            send.assert_not_called()
        state = self.api("state")
        batch = state["latest"]
        self.assertEqual(state["stats"]["failed"], 8)
        for r in batch["rows"]:
            self.assertIn("板卡未连接", r["reason"])
            self.assertEqual((r["status"], r["code"], r["tag_id"], r["print_value"]), ("FAIL", 1, "", None))
        report = self.root / "Results" / "m1" / batch["folder"] / "report.json"
        self.assertIn("板卡未连接", json.loads(report.read_text(encoding="utf8"))["errors"][0])
        self.assertIn("板卡未连接", self.api("export?day="+state["today"]).decode("utf-8-sig"))
        self.send(self.peer("verify"), dict(request_id="bad",cycle=1,slot=1,qr="000000000001"), False)
        self.recheck.assert_not_called()

    def test_missing_usb_does_not_call_radio(self):
        plc, _ = self.listen()
        self.measure.side_effect = acquire_eight
        board = Stand()
        board.cfg = self.d.panel.cfg
        with (patch.object(m1_live.wire, "connect", return_value=nullcontext(board)),
              patch("tools.bench.switch_test.select", Mock(select=Mock(return_value=([], [], [])))),
              patch.object(m1_live.js, "Driver", return_value=nullcontext(board)),
              patch.object(board, "device_paths", return_value=[]),
              patch.object(m1_live, "CMP180") as radio):
            result = self.send(plc, 1)
            self.assertEqual(result["results"], [1]*8)
            self.assertIn("未发现 USB JS320", self.api("state")["latest"]["rows"][0]["reason"])
            radio.assert_not_called()
        self.assertEqual(board.log, ["HELLO", "STATUS"])

    def test_unavailable_report_storage_does_not_make_up_plc_results(self):
        plc, _ = self.listen()
        self.measure.side_effect = OSError("disk full")
        held = self.held(plc)
        self.assertEqual(held["state"], "HOLD")
        self.assertNotIn("results", held)
        self.assertFalse(self.api("state")["armed"])
        self.act("reset", trigger_id=held["trigger_id"])
        self.assertIsNone(self.state["pending"])

    def test_report_write_timeout_cannot_be_acknowledged_as_ng(self):
        plc, _ = self.listen()
        self.measure.side_effect = acquire_eight
        write = Path.write_text
        def write_report(path, *args, **kw):
            if path.name == "report.json":
                raise TimeoutError("disk timeout")
            return write(path, *args, **kw)
        with (patch.object(m1_live.wire, "connect", side_effect=ConnectionRefusedError("板卡未连接")),
              patch.object(Path, "write_text", write_report)):
            held = self.held(plc)
        self.assertEqual(held["state"], "HOLD")

    def test_one_unread_tag_skips_only_slot_three_then_finishes(self):
        server, plc = self.printer_setup(tcp=True)
        radio = FakeSocket()
        for i in range(1, 9):
            radio.captures.extend([MISS] if i == 3 else [(GOOD, MOD, payload(f"{i:012x}"))]*3)
        seventh, release = Event(), Event()

        def receipts():
            yield from [YES]*7
            seventh.set()
            if release.wait(3):
                yield YES

        sent = self.pool.submit(serve, server, receipts())
        with self.instruments(radio) as (board, _):
            plc.sendall(b"1")
            try:
                self.assertTrue(seventh.wait(4))
                self.assertFalse(select([plc], [], [], .075)[0])
            finally:
                release.set()
            self.assertEqual(read_exact(plc, 8), b"00100000")
            self.assertFalse(select([plc], [], [], .1)[0])
        self.assertEqual(board.log.count("OFF"), 8)
        self.assertEqual(radio.captures, [])
        self.assertEqual(sent.result(4), [BLANK_PACKET if i == 3 else field_packet(f"{i:012x}")
                                          for i in range(1, 9)])
        self.measure.assert_called_once()
        state = self.api("state")
        self.assertEqual(state["printer"]["last"]["accepted"], 8)
        self.assertEqual(state["stats"], dict(total=8, passed=7, failed=1, hold=0))
        self.assertIsNone(state["pending"])
        missed = state["latest"]["rows"][2]
        self.assertEqual((missed["status"], missed["print_value"], missed["tag_id"]), ("FAIL", "", ""))
        self.assertIn("可靠性码 6", missed["reason"])
        self.assertEqual(missed["channel"], 6)
        folder = self.root / "Results" / "m1" / state["latest"]["folder"]
        report = json.loads((folder / "report.json").read_text(encoding="utf8"))
        self.assertEqual(report["events"][2]["rf"]["unmeasured_channels"], [38, 39])
        self.assertEqual(report["slots"]["6"]["count"], 200000)
        self.assertTrue(all(e["idle"] == "STATUS IDLE 0 0 0" for e in report["events"]))
        self.act("close")
        self.act("verify", 400, cycle=1, slot=3, qr="000000000003")
        self.act("verify", cycle=1, slot=1, qr="000000000001")
        if (worker := self.d.line.worker):
            worker.join(3)
        self.assertEqual(self.api("state")["verification"]["state"], "MATCH")

    def test_no_signal_on_any_position_never_sends_skip_packets(self):
        _, plc = self.printer_setup()
        radio = FakeSocket()
        radio.captures = [MISS]*8
        with self.instruments(radio) as (board, _), patch.object(self.d.line.printer, "send_batch") as send:
            result = self.send(plc, 1)
            self.assertEqual(result["results"], [1]*8)
            self.assertEqual(board.log.count("OFF"), 8)
            send.assert_not_called()
        self.assertEqual(self.api("state")["stats"]["failed"], 8)

    def test_insufficient_pulses_reject_only_affected_slot(self):
        plc, _ = self.listen()
        radio = FakeSocket()
        radio.captures = [(GOOD, MOD, payload(f"{i:012x}")) for i in range(1, 9) for _ in range(3)]
        with self.instruments(radio) as (board, _):
            original = board.sendall

            def set_signal(data):
                if data.startswith(b"SELECT "):
                    board.fail = "flat" if data.startswith(b"SELECT 3 ") else ""
                original(data)

            with patch.object(board, "sendall", side_effect=set_signal):
                result = self.send(plc, 1)
        self.assertEqual(result["results"], [0, 0, 1, 0, 0, 0, 0, 0])
        missing = self.api("state")["latest"]["rows"][2]
        self.assertEqual((missing["tag_id"], missing["pulse_sets"]), ("000000000003", 0))
        self.assertIn("未捕获压降脉冲", missing["reason"])
        self.assertEqual(board.log.count("OFF"), 8)

    def test_unconfirmed_tag_seen_again_is_not_a_printable_pass(self):
        _, plc = self.printer_setup()
        radio = FakeSocket()
        for i in range(1, 9):
            if i == 3:
                radio.captures.extend([(GOOD, MOD, payload("000000000004")), MISS])
            else:
                radio.captures.extend([(GOOD, MOD, payload(f"{i:012x}"))]*3)
        with self.instruments(radio), patch.object(self.d.line.printer, "send_batch") as send:
            result = self.held(plc)
            self.assertEqual(result["state"], "HOLD")
            self.assertEqual(result["hold"], [3, 4])
            send.assert_not_called()

    def test_rejected_skip_stops_sending_and_blocks_all_results(self):
        server, plc = self.printer_setup()
        self.measure.return_value[0][2].update(code=None, status="HOLD", reason="未读到 ID", tag_id="")
        sent = self.pool.submit(serve, server, [YES, YES, NO])
        result = self.held(plc)
        self.assertEqual(sent.result(4), [field_packet("000000000001"), field_packet("000000000002"), BLANK_PACKET])
        self.assertEqual(result["state"], "HOLD")
        self.assertNotIn("results", result)
        self.assertEqual(self.held(plc), result)
        self.measure.assert_called_once()
        state = self.api("state")
        self.assertFalse(state["armed"])
        self.assertTrue(state["printer"]["blocked"])
        self.assertEqual(state["stats"]["hold"], 8)
        self.assertIn("未读到 ID", state["pending"]["rows"][2]["reason"])

    def test_manual_timeout_still_needs_local_review(self):
        self.measure.side_effect = TimeoutError("未连接")
        self.act("save", config=self.config)
        self.act("manual")
        if (worker := self.d.line.worker):
            worker.join(3)
        state = self.api("state")
        self.assertEqual(state["stats"]["hold"], 8)
        self.assertTrue(all(r["code"] is None for r in state["pending"]["rows"]))

    def test_independent_verify_cannot_preempt_acquisition(self):
        plc,verify=self.listen()
        first=self.send(plc,1)
        entered,release=Event(),Event()
        def wait(*args):
            entered.set()
            release.wait(3)
            return rows(),"batch2",3000
        self.measure.side_effect=wait
        plc.send("1")
        try:
            self.assertTrue(entered.wait(2))
            self.send(verify,dict(request_id="v",cycle=1,slot=1,qr="000000000001"),False)
            self.recheck.assert_not_called()
        finally:
            release.set()
        self.assertEqual(plc.recv(timeout=4),"00100100")
        self.assertEqual(self.send(verify,dict(request_id="v",cycle=1,slot=1,qr="000000000001"))["state"],"MATCH")

    def test_manual_interlock_and_external_settings_change(self):
        self.act("save",config=self.config)
        self.act("manual")
        worker=self.d.line.worker
        if worker:
            worker.join(3)
        self.state=self.api("state")
        self.assertEqual(self.state["latest"]["state"],"ACK")
        self.act("verify",cycle=1,slot=1,qr="000000000001")
        worker=self.d.line.worker
        if worker:
            worker.join(3)
        self.assertEqual(self.api("state")["verification"]["state"],"MATCH")
        self.state=self.api("state")
        self.act("listen")
        self.act("arm")
        plc=self.peer("plc")
        (self.root / desk.M1).write_bytes((self.root/desk.M1).read_bytes()+b" ")
        self.send(plc,1,False)
        self.assertFalse(self.api("state")["armed"])
        self.measure.assert_called_once()

    @contextmanager
    def instruments(self, *radios):
        self.measure.side_effect = acquire_eight
        board = Stand()
        board.cfg = self.d.panel.cfg
        devices = iter(radios)

        def dial(factory,address,**kwargs):
            if address==("192.0.2.1",5025):
                return next(devices)
            self.assertEqual(address,("192.0.2.2",5500))
            return nullcontext(board)

        select=Mock()
        select.select.side_effect=lambda readers,*a: ([s for s in readers if getattr(s,"pending",None)],[],[])
        with (patch.object(m1_live.wire,"connect",side_effect=dial),
              patch.object(cmp180_live,"select",select),
              patch("tools.bench.switch_test.select",select),
              patch.object(m1_live.js,"Driver",return_value=nullcontext(board)) as driver):
            yield board, driver

    def test_ws_through_production_parsers_to_storage_and_separate_reread(self):
        plc,verify=self.listen()
        self.recheck.side_effect=read_tag
        first,ninth=FakeSocket(),FakeSocket()
        first.captures=[(POWER if i in (3,6) else GOOD,MOD,payload(f"{i:012x}"))
                        for i in range(1,9) for _ in range(3)]
        ninth.captures=[(POWER,MOD,payload("000000000001"))]*3
        with self.instruments(first, ninth) as (board, driver):
            first_reply=self.send(plc,1)
            self.assertEqual(first_reply.get("results"),[0,0,1,0,0,1,0,0],first_reply)
            result=self.send(verify,dict(request_id="qr-001",cycle=1,slot=1,qr="000000000001"))
            self.assertEqual(result["state"],"MATCH")
            self.assertEqual(driver.call_count,1)
        active=self.api("state")
        batch=active["latest"]
        self.assertEqual(batch["rows"][0]["channel"],8)
        self.assertEqual(batch["rows"][2]["print_value"],"")
        self.assertEqual(batch["rows"][7]["print_value"],"000000000008")
        self.assertEqual(board.log.count("OFF"),8)
        self.assertEqual(len(list((self.root/"Results"/"m1"/batch["folder"]).glob("*.npy"))),8)
        self.assertIn('ROUT:BLU:MEAS:SPAT "RF2.4"',ninth.commands)

    def test_restart_has_no_auto_arm_or_auto_retest(self):
        self.act("save",config=self.config)
        self.d.line.store.begin("old",7,self.config)
        self.d.shutdown()
        self.d.server_close()
        self.start()
        self.assertFalse(self.state["armed"])
        self.assertFalse(self.state["gateway"]["running"])
        self.assertEqual(self.state["pending"]["cycle"],7)
        self.assertTrue(all(r["code"] is None for r in self.state["pending"]["rows"]))
        self.act("reset",trigger_id="old")
        self.measure.assert_not_called()
