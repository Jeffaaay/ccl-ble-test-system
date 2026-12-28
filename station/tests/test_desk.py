"""Exercise the same web endpoints as the packaged operator UI, using loopback devices."""
from contextlib import nullcontext, redirect_stdout, redirect_stderr
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep
from unittest import TestCase
from unittest.mock import patch, Mock
from zipfile import ZipFile

from ccl import desk
from ccl.m1_live import js
from test_cmp180_live import FakeSocket, PASS, TAG
from test_cmw_live import Instrument, ID, READ

BASE = Path(__file__).resolve().parents[1]
SCAN = b"".join(f"+1.5000E+0,+3.10E+0,{s:02d}\r\n".encode() for s in range(8,0,-1))
HP_COMMANDS = [b"*IDN?\n", b"FUNC?\n", b"TRIG:SOUR?\n", b"TRIG:SOUR BUS\n", b"TRIG:SOUR?\n", b"TRG\n"]


class Loop(StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(4)
        cmp = FakeSocket()
        cmp.captures = [PASS] * 3
        cmw = Instrument({})
        session = []
        source = b"MAN\n" if self.server.name == "hp421" else b"BUS\n"
        for line in self.rfile:
            dev = self.server.name
            if not session:
                self.server.sessions.append(session)
            session.append(line)
            self.server.log.append(line)
            if dev == "cmp":
                cmp.sendall(line)
                if cmp.pending:
                    self.wfile.write(cmp.pending)
                    cmp.pending.clear()
            elif dev in ("hp", "hp421"):
                if line == b"TRIG:SOUR BUS\n":
                    source = b"BUS\n"
                    continue
                reply = {b"*IDN?\n": b"Hopetech,3561,V4.2.1\n", b"FUNC?\n": b"RV\n",
                         b"TRIG:SOUR?\n": source, b"TRG\n": SCAN}.get(line)
                if reply is None:
                    return
                self.wfile.write(reply)
            elif dev == "bad":
                self.wfile.write(b"Other,Wrong,Serial,Version\r\n")
            elif dev == "cmw":
                cmw.sendall(line)
                if cmw.data:
                    self.wfile.write(cmw.data)
                    cmw.data = b""
            else:
                self.wfile.write(b"HELLO 2EN 0.1.1\n")


def address(server):
    return dict(host="127.0.0.1", port=server.server_address[1])


def example(base):
    base.mkdir(exist_ok=True)
    for name, source in [(desk.M1, "settings.example.json"), (desk.M23, "config/stations.example.json"),
                         (desk.CMW, "config/cmw.example.json")]:
        (base / name).write_bytes((BASE / source).read_bytes())


def fixture(mode, values, slots=None):
    return dict(mode=mode, values=values, slots=slots or [1], measure=True, consent=mode, scpi=True)


class Desktop(TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        example(self.root)
        self.server = self.serve(desk.Desk(self.root, "test"))
        self.s = self.request("/settings")
        self.cmp = self.device("cmp")
        self.hp = self.device("hp")
        self.cmw = self.device("cmw")
        m = desk.fields(self.s["m1"], desk.RADIO)
        m.update(cmp_ip="127.0.0.1", cmp_port=self.cmp.server_address[1])
        m["rf_ports"]["1"] = "RF1.1"
        self.one = fixture("identify", m)
        self.two = fixture("hp", dict(self.s["hp"], **address(self.hp), cells_per_slot=1))
        self.two["set_bus"] = True
        self.three = fixture("cmw", dict(self.s["cmw"], **address(self.cmw), enabled=True,
                instance=1, idn=ID, channel="38", field="nominal_power_dbm", trigger_s=.3,
                routes={"1":dict(connector="RF1C",converter="RX1",attenuation_db=1.5)}))

    def serve(self, server):
        self.enterContext(server)
        thread = Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def device(self, name):
        s = ThreadingTCPServer(("127.0.0.1", 0), Loop)
        s.name, s.log, s.sessions = name, [], []
        return self.serve(s)

    def request(self, url, data=None, code=200, extra=None):
        http = HTTPConnection(self.server.address, timeout=7)
        headers = {"Origin":"http://"+self.server.address, "Content-Type":"application/json"}
        if data is not None:
            headers["X-Panel"] = self.s["token"]
        headers.update(extra or {})
        http.request("GET" if data is None else "POST", url, None if data is None else json.dumps(data), headers)
        r = http.getresponse()
        raw = r.read()
        http.close()
        self.assertEqual(r.status, code, raw[:280])
        return json.loads(raw) if "json" in r.getheader("Content-Type", "") else raw

    def save(self, data, code=200):
        self.request("/configure", dict(data, stamp=self.s["stamp"]), code)
        self.s = self.request("/settings")

    def diagnose(self, **devices):
        self.request("/diagnose", dict(stamp=self.s["stamp"], devices=devices))
        self.server.job.thread.join(10)
        state = self.request("/diagnosis")
        self.assertTrue(state["ready"], state)
        self.assertFalse(state["busy"])
        self.assertEqual(state["error"], "")
        self.assertEqual(len(state["steps"]), len(devices)*4)
        self.assertTrue(all(row["reason"] and row["ms"] >= 0 for row in state["steps"]))
        body = self.request("/download/"+state["key"])
        self.assertEqual(body, self.server.job.archive.read_bytes())
        with ZipFile(self.server.job.archive) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(json.loads(z.read("diagnosis.json"))["steps"],state["steps"])
            self.traffic = json.loads(z.read("traffic.json"))
            self.exc = json.loads(z.read("exceptions.json"))
            self.files = z.namelist()
        return {k:[row["status"] for row in state["steps"] if row["group"]==k] for k in devices}

    def test_release_meas1_is_scoped_and_keeps_last_batch(self):
        self.save(self.one)
        panel = self.server.panel
        panel.run = {"cycle": 5, "slots": []}
        before = self.request("/state")
        path = "/api/release-meas1"
        data = dict(confirmed=True, consent="identify")
        success = dict(confirmed=True, instance=1, state="OFF,ADJ,INV", trace=[dict(command="*IDN?")])
        with patch.object(desk.cmp180_live, "release_measurement", return_value=success) as release:
            result = self.request(path, data)
            self.assertTrue(result["confirmed"])
            self.assertEqual(result["state"], success["state"])
            release.assert_called_once_with("127.0.0.1", self.cmp.server_address[1])
        self.assertEqual(self.request("/state"), before)
        self.assertFalse((panel.results/"batches").exists())
        self.assertFalse((panel.results/"m1").exists())
        file, = (panel.results/"m1-maintenance").glob("MEAS1-*.json")
        record = json.loads(file.read_bytes())
        self.assertEqual(record["ccl_version"], "test")
        self.assertEqual(record["trace"], success["trace"])
        self.assertTrue(record["confirmed"])

    def test_release_meas1_failure_keeps_trace_without_claiming_recovery(self):
        self.save(self.one)
        trace = [dict(command="*IDN?", reply="wrong instrument")]
        error = desk.cmp180_live.CMP180Error("设备身份不匹配", trace, dict(instance=1))
        with patch.object(desk.cmp180_live, "release_measurement", side_effect=error):
            result = self.request("/api/release-meas1", dict(confirmed=True, consent="identify"), 400)
        self.assertIn("未确认", result["error"])
        file, = (self.root/"Results/m1-maintenance").glob("*.json")
        record = json.loads(file.read_bytes())
        self.assertFalse(record["confirmed"])
        self.assertEqual(record["trace"], trace)
        self.assertIn("身份", record["reason"])

    def test_release_meas1_guards_before_io(self):
        path = "/api/release-meas1"
        data = dict(confirmed=True, consent="identify")
        with patch.object(desk.cmp180_live, "release_measurement") as release:
            self.request(path, data, 400)
            self.save(self.one)
            self.request(path, data, 403, {"X-Panel": "stale"})
            self.request(path, data, 403, {"Origin": "http://localhost:9"})
            for bad in ({}, dict(data, confirmed=1), dict(data, confirmed=False),
                        dict(data, consent="rf"), dict(data, cmp_ip="127.0.0.2")):
                self.request(path, bad, 400)
            for obj, attr, val in [(self.server.panel, "busy", True), (self.server, "closing", True),
                                   (self.server, "job", Mock(busy=True)), (self.server, "stamp", "obsolete"),
                                   (self.server, "line", Mock(worker=True)),
                                   (self.server, "line", Mock(worker=None, gateway=True))]:
                with patch.object(obj, attr, val):
                    self.request(path, data, 400)
            self.save(self.two)
            self.request(path, dict(data, consent="hp"), 400)
            release.assert_not_called()
            self.assertFalse((self.root/"Results/m1-maintenance").exists())

    def test_first_run_save_restore_and_no_reset_on_entry(self):
        self.assertIn("设备设置".encode(), self.request("/field"))
        self.assertIn("JS320 单独测试".encode(), self.request("/field"))
        self.assertIn("全设备诊断".encode(), self.request("/diagnostics"))
        old = self.s["token"]
        self.save(self.one)
        self.assertNotEqual(self.s["token"], old)
        self.assertIsNone(self.s["m1"]["attenuation_db"]["1"])
        self.assertIn("启动本批".encode(), self.request("/field"))
        self.assertIn("JS320 单独测试".encode(), self.request("/field"))
        self.assertEqual(self.request("/state")["available"], [1])
        self.request("/start",dict(cycle=1,slots=[1],confirmed=True),400)
        self.request("/start",{},403,{"X-Panel":old})
        self.assertEqual(self.cmp.log, [])
        self.assertFalse((self.root/"Results").exists())
        with desk.Desk(self.root, "test") as second:
            self.assertEqual(second.mode,"identify")
            self.assertEqual(second.panel.cfg["attenuation_db"]["1"], 0)
        self.request("/start",dict(cycle=1,slots=[1],confirmed=True,consent="identify"))
        self.server.panel.worker.join(8)
        state=self.request("/state")
        self.assertEqual(state["nextCycle"],2)
        self.assertEqual(state["run"]["slots"][0]["tag_id"],TAG)
        self.assertEqual(state["run"]["slots"][0]["status"],"HOLD")
        self.assertEqual(self.cmp.log.count(b"*CLS;*RST\n"),1)

    def test_invalid_and_stale_and_privacy(self):
        before=(self.root/desk.M1).read_bytes()
        self.one["values"]["tested_ids_db"]="other.db"
        self.save(self.one,400)
        self.assertEqual(before,(self.root/desk.M1).read_bytes())
        self.request("/diagnose",{},403,{"Origin":"http://another.invalid"})
        self.request("/download/no-such-zip",code=404)
        self.request("/settings",code=403,extra={"Host":"remote.invalid"})
        self.request("/configure",dict(self.two,stamp="old"),400)
        self.assertFalse(self.request("/settings")["active"])
        self.save(self.two)
        self.save(self.three)
        self.assertEqual(self.s["hp"]["port"], self.hp.server_address[1])
        self.assertEqual(self.s["profile"]["idn"],ID)
        self.assertFalse(self.cmw.log or self.hp.log)

    def test_diagnostics_real_tcp_no_production_record(self):
        status=self.diagnose(cmp=self.one,hp=self.two,cmw=self.three)
        for dev in status:
            self.assertEqual(status[dev],["成功"]*4,self.request("/diagnosis"))
        self.assertIn(b"*CLS;*RST\n",self.cmp.log)
        self.assertIn((READ+"\n").encode(),self.cmw.log)
        self.assertEqual(self.hp.sessions, [[b"*IDN?\n"], HP_COMMANDS])
        self.assertTrue(any(f.endswith("hp.raw") for f in self.files))
        self.assertTrue(any(f.endswith(".scpi.json") for f in self.files))
        self.assertFalse((self.root/"Results/batches").exists())
        for k,s in (("cmp",self.cmp),("hp",self.hp),("cmw",self.cmw)):
            self.assertEqual([bytes.fromhex(e["hex"]) for e in self.traffic if e["group"]==k and e["op"]=="sendall"],s.log)
        self.assertIn(SCAN.hex(), "".join(e.get("hex","") for e in self.traffic))
        self.assertIsNone(self.s["hp"]["port"])

    def test_hp421_diagnostic_and_saved_batch(self):
        device = self.device("hp421")
        values = self.two["values"]
        values.update(**address(device), voltage=[2.8,3.3], resistance_lt=10)
        self.save(self.two)
        self.assertEqual(device.log, [])
        self.assertNotIn("fetch_delay_ms", self.s["hp"])
        status = self.diagnose(hp=self.two)
        self.assertEqual(status["hp"], ["成功"]*4, self.request("/diagnosis"))
        self.assertEqual(device.sessions, [[b"*IDN?\n"], HP_COMMANDS])
        with ZipFile(self.server.job.archive) as z:
            self.assertEqual(z.read("hp/measurement/hp.raw"), SCAN)
            self.assertEqual(z.read("hp/measurement/trigger.raw"), b"TRG\n")
            self.assertNotIn("hp/measurement/fetch.raw", z.namelist())
            report = json.loads(z.read("hp/measurement/report.json"))
            self.assertEqual(report["hp_preflight"], {"*IDN?": "Hopetech,3561,V4.2.1", "FUNC?": "RV",
                                                     "before": "MAN", "command": "TRIG:SOUR BUS", "after": "BUS"})
        self.request("/start",dict(cycle=1,slots=[1],confirmed=True,consent="hp",set_bus=True,codes={"1":["CELL"]}))
        self.server.panel.worker.join(6)
        row = self.request("/state")["run"]["slots"][0]
        self.assertEqual((row["status"], row["electrical"], row["ohms"]), ("HOLD","HOLD",1.5))
        self.assertEqual((row["volts"], row["cells"]), (3.1, ["CELL"]))
        self.request("/start", dict(cycle=2, slots=[1], confirmed=True, consent="hp"), 400)
        self.assertEqual(self.request("/state")["nextCycle"], 2)
        self.assertEqual(device.sessions, [[b"*IDN?\n"], HP_COMMANDS, HP_COMMANDS])

    def test_hp_permission_for_bus_write_required_per_measurement(self):
        self.save(self.two)
        start = dict(cycle=1, slots=[1], confirmed=True, consent="hp")
        for change in ({}, {"set_bus": False}, {"set_bus": 1}, {"set_bus": True, "consent": ""}):
            with self.subTest(change=change):
                self.request("/start", start | change, 400)
        self.assertEqual(self.request("/state")["nextCycle"], 1)
        self.assertEqual(self.hp.log, [])
        old = dict(self.two)
        del old["set_bus"]
        for fixture_data in (old, dict(self.two, set_bus=False), dict(self.two, measure=False),
                             dict(self.two, consent="")):
            with self.subTest(job=fixture_data):
                self.hp.log.clear()
                status = self.diagnose(hp=fixture_data)
                self.assertEqual(status["hp"], ["成功", "成功", "成功", "未测试"])
                self.assertEqual(self.hp.log, [b"*IDN?\n"])
                self.assertNotIn("hp/measurement/hp.raw", self.files)
        self.assertFalse((self.root/"Results/batches").exists())

    def test_hp_old_query_setting_does_not_fetch_or_require_resaving(self):
        path = self.root / desk.M23
        config = json.loads(path.read_bytes())
        config["hp"].update(self.two["values"], fetch_delay_ms=1000)
        path.write_bytes(desk.encode(config))
        (self.root / desk.LAST).write_bytes(desk.encode({"mode": "hp"}))
        self.server = self.serve(desk.Desk(self.root, "test"))
        self.s = self.request("/settings")
        self.assertTrue(self.s["active"])
        self.assertNotIn("fetch_delay_ms", self.s["hp"])
        self.assertNotIn("fetch_delay_ms", self.request("/state")["recipe"])
        self.assertEqual(self.hp.log, [])
        self.request("/start", dict(cycle=1, slots=[1], confirmed=True, consent="hp", set_bus=True))
        self.server.panel.worker.join(6)
        self.assertEqual(self.hp.sessions, [HP_COMMANDS])
        self.assertEqual(self.request("/state")["run"]["slots"][0]["ohms"], 1.5)
        path_report, = self.server.panel.root.glob("M2-1-*/report.json")
        report = json.loads(path_report.read_bytes())
        self.assertEqual(report["hp_preflight"]["before"], "BUS")
        self.assertNotIn("fetch_delay_ms", report["config"])
        self.save(self.two)
        self.assertNotIn("fetch_delay_ms", self.s["hp"])
        self.assertNotIn("fetch_delay_ms", json.loads(path.read_bytes())["hp"])
        self.assertEqual(self.hp.sessions, [HP_COMMANDS])

    def test_failure_does_not_cancel_next_device(self):
        bad=self.device("bad")
        self.one["values"]["cmp_port"]=bad.server_address[1]
        self.three["values"]["routes"]={}
        state=self.diagnose(cmp=self.one,hp=self.two,cmw=self.three)
        self.assertEqual(state["cmp"],["成功","成功","失败","未测试"])
        self.assertEqual(state["hp"],["成功"]*4)
        self.assertEqual(state["cmw"],["失败","成功","成功","未测试"])
        self.assertTrue(self.exc)
        self.assertEqual(bad.log,[b"*IDN?\n"])
        self.assertEqual(self.cmw.log,[b"*IDN?\n"])

    def test_no_permission_blocks_commands(self):
        usb=fixture("usb",{"serials":{}})
        usb["consent"] = ""
        board=fixture("voltage",desk.fields(self.s["m1"],desk.BOARD))
        board["measure"]=False
        with patch.object(js,"Driver",side_effect=RuntimeError("USB device not found")):
            state=self.diagnose(cmp=dict(self.one,consent=""),hp=dict(self.two,scpi=False),
                                usb=usb,switch=board,cmw=dict(self.three,measure=False))
        self.assertEqual(state["switch"],["失败","未测试","未测试","未测试"])
        self.assertEqual(state["usb"],["成功","失败","未测试","未测试"])
        self.assertEqual(state["hp"],["成功","成功","未测试","未测试"])
        self.assertEqual(self.hp.log,[])
        self.assertEqual(self.cmp.log,[b"*IDN?\n"])
        self.assertEqual(self.cmw.log,[b"*IDN?\n"])

    def test_identify_routing_is_fixed_and_does_not_change_diagnostics(self):
        # Since v0.4.18 ID-only reading always runs "pure receive". Switches sent by an older
        # settings page are checked, then neither stored nor used.
        fixed = dict(release=False, split=False, rx_only=True)
        self.assertEqual(self.s["identify_routing"], fixed)
        options = dict(release=True, split=True, rx_only=False)
        self.save(fixture("identify", dict(self.one["values"], identify_routing=options)))
        self.assertEqual(self.s["identify_routing"], fixed)
        self.assertNotIn("identify_routing", self.s["m1"])
        self.assertNotIn("identify_routing", desk.read(self.root, desk.M1))
        self.assertEqual(self.request("/state")["recipe"]["identify_routing"], fixed)
        with desk.Desk(self.root, "test") as other:
            self.assertEqual(other.panel.cfg["identify_routing"], fixed)
        self.assertFalse(self.cmp.log)
        self.assertEqual(self.diagnose(cmp=self.one)["cmp"], ["成功"] * 4)
        self.assertIn(b'ROUT:BLU:MEAS:SPAT "RF1.1"\n', self.cmp.log)
        self.assertIn(b'ROUTe:GPRF:GEN:SPATh "RF1.1-RF1.8"\n', self.cmp.log)
        self.assertEqual(self.server.panel.cfg["identify_routing"], fixed)

    def test_identify_routing_invalid_values_do_not_commit_or_connect(self):
        before = (self.root / desk.M1).read_bytes()
        for invalid in (None, [], 0, {"release": 1}, {"split": "off"}, {"rx_only": None}, {"extra": True}):
            with self.subTest(value=invalid):
                self.save(fixture("identify", dict(self.one["values"], identify_routing=invalid)), 400)
                self.assertEqual(before, (self.root / desk.M1).read_bytes())
        self.assertFalse(self.cmp.log)

    def test_radio_mode_survives_station_change_and_restart(self):
        radio = dict(self.one["values"],attenuation_db={str(n):None for n in range(1,9)})
        radio["attenuation_db"]["1"] = 7.25
        self.save(fixture("rf", radio))
        self.save(self.two)
        self.save(self.three)
        with desk.Desk(self.root,"test") as other:
            self.assertEqual(other.mode, "cmw")
            self.assertEqual(other.settings()["radio_mode"], "rf")
        self.save(self.one)
        self.assertEqual(self.s["radio_mode"],"identify")
        self.assertEqual(self.s["m1"]["attenuation_db"]["1"],7.25)
        self.assertEqual(self.server.panel.cfg["attenuation_db"]["1"],0)
        self.assertFalse(self.cmp.log or self.hp.log or self.cmw.log)

    def test_all_five_in_one_job(self):
        from test_m1_live import Stand
        from ccl import wire
        import numpy as np
        board = Stand()
        board.cfg.update(board="8TO1 0.1.0", serials=dict(P6="ALPHA", A="", B=""))
        board.close = lambda: None
        board.device_paths = lambda: ["u/js320/ALPHA"]
        factory = wire.connect
        def open_board(fn, endpoint, *args, **kwargs):
            if endpoint == ("192.0.2.1", 5500):
                fn = lambda *a, **kw: board
            return factory(fn, endpoint, *args, **kwargs)
        def subscribe(topic, kind, cb, **kwargs):
            if kwargs:
                return Stand.subscribe(board, topic, kind, cb, **kwargs)
            cb(topic, dict(field_id=2, sample_rate=16000000, decimate_factor=16, sample_id=123,
                           data=np.full(200000, 3.1, dtype=np.float32)))
            return nullcontext()
        board.subscribe = subscribe
        board_config = fixture("voltage", desk.fields(board.cfg,desk.BOARD), [1,5])
        with (patch.object(js, "Driver", return_value=nullcontext(board)),
              patch.object(wire, "connect", side_effect=open_board),
              patch("tools.bench.switch_test.select") as poll):
            poll.select.return_value = ([],[],[])
            states = self.diagnose(cmp=self.one, usb=fixture("usb", {"serials":{"P6":"ALPHA"}}),
                                   switch=board_config, hp=self.two, cmw=self.three)
        self.assertTrue(all(row==["成功"]*4 for row in states.values()), self.request("/diagnosis"))
        self.assertEqual(board.log.count("OFF"), 2)
        self.assertEqual(board.ready,"")
        self.assertEqual(sum(f.endswith(".npy") for f in self.files),3)
        self.assertTrue(any(r.get("text")=="SELECT 2 5 0\n" for r in self.traffic))

    def test_usb_standalone(self):
        import numpy as np
        initial = self.request("/settings")
        driver=Mock()
        driver.device_paths.return_value=["u/js320/DEMO"]
        driver.open.return_value=nullcontext()
        driver.query.return_value=0
        def data(topic,kind,cb):
            cb(topic,dict(field_id=2,sample_rate=16000000,decimate_factor=16,sample_id=123,
                          data=np.full(200000,3.1,dtype=np.float32)))
            return nullcontext()
        driver.subscribe.side_effect=data
        with patch.object(js,"Driver",return_value=nullcontext(driver)):
            status=self.diagnose(usb=fixture("usb",{"serials":{}}))
        self.assertEqual(status["usb"],["成功"]*4,self.request("/diagnosis"))
        self.assertTrue(any(f.endswith(".npy") for f in self.files))
        self.assertEqual(driver.publish.call_count,2)
        self.assertEqual(initial, self.request("/settings"))
        self.assertFalse((self.root/"Results"/"batches").exists())
        self.assertEqual(self.cmp.log, [])
        state = self.request("/diagnosis")
        reading, = state["usb_readings"]
        self.assertEqual((reading["serial"], reading["count"], reading["rate_hz"]), ("DEMO", 200000, 1000000))
        for key in ("min_v", "mean_v", "max_v"):
            self.assertAlmostEqual(reading[key], 3.1, places=5)
        self.request("/usb-wave/wrong-key", code=404)
        with ZipFile(self.server.job.archive) as z:
            svg = z.read("usb/JS320-DEMO.svg")
            self.assertIn(b"<polyline", svg)
            self.assertEqual(self.request("/usb-wave/"+state["key"]), svg)
            self.assertEqual(json.loads(z.read("diagnosis.json"))["devices"]["usb"]["usb_readings"], [reading])

    def test_usb_unbound_multiple_or_missing_never_starts(self):
        driver = Mock()
        with patch.object(js, "Driver", return_value=nullcontext(driver)):
            for serials in ([], ["A","B"], ["A","B","C"]):
                driver.device_paths.return_value = ["u/js320/"+sn for sn in serials]
                status = self.diagnose(usb=fixture("usb", {"serials":{}}))
                self.assertEqual(status["usb"][-1], "未测试")
                state = self.request("/diagnosis")
                self.assertFalse(state["usb_readings"])
                self.assertNotIn("--serial", str(state))
                self.request("/usb-wave/"+state["key"], code=404)
            driver.device_paths.return_value = ["u/js320/A"]
            self.diagnose(usb=dict(fixture("usb", {"serials":{}}), consent=""))
        driver.open.assert_not_called()

    def test_usb_rechecks_devices_before_opening(self):
        driver = Mock()
        with patch.object(js, "Driver", return_value=nullcontext(driver)):
            for later in [[], ["u/js320/OTHER"], ["u/js320/DEMO","u/js320/OTHER"]]:
                driver.device_paths.side_effect = [["u/js320/DEMO"], later]
                state = self.diagnose(usb=fixture("usb", {"serials":{}}))
                self.assertEqual(state["usb"], ["成功","成功","成功","失败"])
                self.assertFalse(self.request("/diagnosis")["usb_readings"])
        driver.open.assert_not_called()

    def test_usb_invalid_samples_never_show_a_good_reading(self):
        import numpy as np
        driver = Mock()
        driver.device_paths.return_value = ["u/js320/DEMO"]
        driver.open.return_value = nullcontext()
        driver.query.return_value = 0
        def data(topic, kind, cb):
            cb(topic, dict(field_id=2, sample_rate=16000000, decimate_factor=16, sample_id=1,
                           data=np.full(200000, np.nan, dtype=np.float32)))
            return nullcontext()
        driver.subscribe.side_effect = data
        with patch.object(js, "Driver", return_value=nullcontext(driver)):
            status = self.diagnose(usb=fixture("usb", {"serials":{}}))
        self.assertEqual(status["usb"][-1], "失败")
        state = self.request("/diagnosis")
        self.assertFalse(state["usb_readings"])
        self.assertIn("usb/JS320-DEMO.npy", self.files)
        self.assertNotIn("usb/JS320-DEMO.svg", self.files)
        self.request("/usb-wave/"+state["key"], code=404)

class HomeTiles(TestCase):
    """The landing page repeats what the station already knows. It never probes a device by itself."""
    def state(self, **over):
        s = dict(gateway=dict(running=False, plc=False, verify=False), auto={}, latest=None, printer={},
                 print_enabled=False, config=dict(verify_ip="", verify_protocol="tcp"))
        s.update(over)
        return s

    def test_machine_1_tiles(self):
        idle = {t["name"]: (t["kind"], t["label"]) for t in desk.Desk._devices(True, self.state())}
        self.assertEqual({"蓝牙仪器": ("", "未检查"), "电压仪器与八选一板": ("", "尚无电压读数"), "PLC": ("", "接口未开启"),
                          "喷码机": ("", "未发送"), "复检设备": ("", "未启用")}, idle)
        rows = [dict(slot=1, status="PASS", volts=3.01, reason="电压、压降电阻和射频通过"),
                dict(slot=2, status="FAIL", volts=None, acquisition_ng=True, reason="未取得同一标签的三频道完整读数")]
        busy = self.state(gateway=dict(running=True, plc=True, verify=True), auto=dict(instrument=True),
                          latest=dict(cycle=7, state="ACK", rows=rows), printer=dict(blocked=True),
                          config=dict(verify_ip="192.0.2.7", verify_protocol="tcp"))
        tiles = {t["name"]: (t["kind"], t["label"]) for t in desk.Desk._devices(True, busy)}
        self.assertEqual({"蓝牙仪器": ("on", "可连接"), "电压仪器与八选一板": ("on", "上批采集正常"), "PLC": ("on", "已连接"),
                          "喷码机": ("off", "有任务待核对"), "复检设备": ("on", "已连接")}, tiles)
        rows[0].update(volts=None, reason="八选一板 采集失败，TimeoutError timed out")
        self.assertEqual(("off", "上批采集异常"), tuple(desk.Desk._devices(True, busy)[1][k] for k in ("kind", "label")))
        waiting = self.state(gateway=dict(running=True, plc=False, verify=False), auto=dict(instrument=False),
                             config=dict(verify_ip="", verify_protocol="ws"))
        tiles = {t["name"]: t["label"] for t in desk.Desk._devices(True, waiting)}
        self.assertEqual(("连不上", "等待连接", "等待连接"), (tiles["蓝牙仪器"], tiles["PLC"], tiles["复检设备"]))

    def test_machine_2_tiles_and_last_batch(self):
        self.assertEqual(["内阻仪", "PLC"], [t["name"] for t in desk.Desk._devices(False, self.state())])
        self.assertIsNone(desk.Desk._latest(None))
        batch = dict(cycle=3, state="DONE", rows=[dict(slot=i, status="OK" if i != 4 else "NG", volts=1.5) for i in range(1, 9)])
        latest = desk.Desk._latest(batch)
        self.assertEqual((3, "DONE", [(i, "OK" if i != 4 else "NG") for i in range(1, 9)]),
                         (latest["cycle"], latest["state"], [(s["slot"], s["status"]) for s in latest["slots"]]))
