"""CMW100 transcript and CLI tests. Mocked sockets and local loopback only."""
from contextlib import nullcontext, redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from socketserver import StreamRequestHandler, TCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from ccl import cmw_live as cmw
from ccl.m23_live import main


ID = "Rohde&Schwarz,CMW100,TEST-UNIT,4.0.0"
READ = "READ:BLUetooth:MEASurement1:MEValuation:PVTime:LENergy:LE1M:CURRent?"
ROUTE = "ROUTe:BLUetooth:MEASurement1:SCENario:SALone"
GOOD = "0,0,-1.3500E1,-11.2,-54,2.3"


class Instrument:
    def __init__(self, overrides):
        self.overrides = overrides
        self.log = []
        self.data = b""
        self.route = ""
        self.aborted = False

    def settimeout(self, seconds):
        if seconds <= 0:
            raise AssertionError("invalid timeout")

    def sendall(self, line):
        cmd = line.decode("ascii").removesuffix("\n")
        self.log.append(cmd)
        if cmd.startswith(ROUTE + " "):
            self.route = cmd.split(" ")[1]
        if cmd == "ABORt:BLUetooth:MEASurement1:MEValuation":
            self.aborted = True
        if not cmd.endswith("?"):
            return
        if cmd == READ and (not self.aborted or not self.route):
            raise AssertionError("missing abort or route")
        responses = {
            "*IDN?": ID, "*OPC?": "1", "SYSTem:ERRor?": '0,"No error"',
            ROUTE + "?": self.route,
            "CONFigure:BLUetooth:MEASurement1:RFSettings:FREQuency?": "2.426E+09",
            "CONFigure:BLUetooth:MEASurement1:RFSettings:EATTenuation?": "1.5",
            READ: GOOD,
        }
        result = self.overrides.get(cmd, responses[cmd])
        if isinstance(result, Exception):
            raise result
        self.data = (result + "\r\n").encode("ascii")

    def recv(self, _):
        chunk, self.data = self.data[:24], self.data[24:]
        return chunk


class CmwTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cfg = dict(enabled=True, host="192.0.2.15", port=9999, idn=ID, instance=1, channel="38",
                        field="nominal_power_dbm", trigger_s=.3,
                        routes={str(n): dict(connector=f"RF{n}C", converter="RX1", attenuation_db=1.5)
                                for n in range(1,9)})
        self.req = dict(request_id="new-id", cycle=15, slot=3, port=2, channel="38", field="nominal_power_dbm")
        self.connections = []
        self.overrides = {}
        self.enterContext(patch.object(cmw.socket, "create_connection", side_effect=self.connect))
        self.ready = self.enterContext(patch.object(cmw.select, "select", return_value=([],[],[])))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def connect(self, address, timeout):
        self.assertEqual(("192.0.2.15",9999), address)
        instrument = Instrument(self.overrides)
        self.connections.append(instrument)
        return nullcontext(instrument)

    def profile_path(self, **kwargs):
        path = self.folder / "cmw.local.json"
        path.write_text(json.dumps(self.cfg | kwargs), encoding="utf8")
        return path

    def test_profile_guard(self):
        template = Path(__file__).resolve().parents[1]/"config"/"cmw.example.json"
        with self.assertRaisesRegex(ValueError, "未启用"):
            cmw.load_profile(template)
        route = self.cfg["routes"]["1"]
        for bad in (dict(enabled=1), dict(idn=ID.replace("CMW100", "CMP180")), dict(host="unknown"),
                    dict(port=True), dict(instance=None), dict(channel="40"), dict(field="other"),
                    dict(trigger_s=float("nan")), dict(routes={"1":route, "2":route}),
                    dict(routes={"1":route | {"connector":"RF1C;*RST"}}),
                    dict(routes={"1":route | {"attenuation_db":None}})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cmw.load_profile(self.profile_path(**bad))
        path = self.profile_path()
        path.write_text('{"enabled":true,"enabled":true}')
        with self.assertRaisesRegex(ValueError, "重复"):
            cmw.load_profile(path)
        self.assertEqual(self.connections, [])

    def test_measure_trace_and_new_read(self):
        profile = cmw.load_profile(self.profile_path())
        row = cmw.measure(profile, self.req, self.folder, 2)
        self.assertEqual(row, self.req | dict(raw=GOOD, status="OK", dbm=-13.5, compensated=True))
        self.assertIn(ROUTE + " RF2C,RX1", self.connections[0].log)
        self.assertEqual(self.connections[0].log.count(READ), 1)
        events = json.loads((self.folder/"slot-3.scpi.json").read_text(encoding="utf8"))
        self.assertEqual(events["request"], self.req)
        self.assertEqual(events["commands"][-2], dict(command=READ, response=GOOD+"\r\n"))
        with self.assertRaises(FileExistsError):
            cmw.measure(profile, self.req, self.folder, 2)
        self.assertEqual(len(self.connections), 1)

    def test_request_guard_before_socket(self):
        profile = cmw.load_profile(self.profile_path())
        for bad in (dict(slot=True), dict(port=9), dict(channel="37"), dict(field="peak_power_dbm"),
                    dict(request_id=""), dict(cycle=0)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cmw.measure(profile, self.req | bad, self.folder, 2)
        with self.assertRaises(ValueError):
            cmw.measure(profile, self.req, self.folder, .2)
        self.assertEqual(self.connections, [])

    def test_refuses_bad_or_unreliable_readings(self):
        for raw in ("98,0,-13,-11,-50,2", "1,0,-13,-11,-50,2", "0,0,NAV,-11,-50,2",
                    "0,0,-13,nan,-50,2", "0,0,-13,1e368,-50,2", "0,0,-13,-11,-50",
                    "0,0,-13,-11,-50,2,3", "0,0,-13,-11,-500,2", "0,101,-13,-11,-50,2"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                cmw._power(raw, "nominal_power_dbm")

    def test_transport_stops_on_bad_state(self):
        profile = cmw.load_profile(self.profile_path())
        for index, bad in enumerate(({"*IDN?":ID.replace("TEST-UNIT", "OTHER")},
                                     {ROUTE+"?":"RF7C,RX1"}, {"*OPC?":"0"},
                                     {"SYSTem:ERRor?":'-100,"invalid"'},
                                     {"CONFigure:BLUetooth:MEASurement1:RFSettings:FREQuency?":"2402000000"},
                                     {"CONFigure:BLUetooth:MEASurement1:RFSettings:EATTenuation?":"0"},
                                     {READ:TimeoutError("timeout")}, {READ:GOOD+"\nnew"})):
            self.overrides = bad
            folder = self.folder/str(index)
            folder.mkdir()
            with self.subTest(bad=bad), self.assertRaises((ValueError, OSError)):
                cmw.measure(profile, self.req, folder, 2)
            self.assertEqual(self.connections[-1].log.count(READ), int(READ in bad))
            self.assertIn("error", json.loads((folder/"slot-3.scpi.json").read_text(encoding="utf8")))
        self.ready.return_value = ([object()],[],[])
        with self.assertRaisesRegex(ValueError, "残留"):
            cmw.measure(profile, self.req, self.folder, 2)
        self.assertEqual(self.connections[-1].log, [])

    def batch(self):
        qr = self.folder/"qr.json"
        qr.write_text(json.dumps(dict(cycle=15, slots={str(i): f"QR{i}" for i in range(1,9)})))
        code = main(["cmw","--scpi-profile",str(self.profile_path(field="peak_power_dbm")),
                     "--confirm-scpi","--cycle","15","--ports","2,1,3,4,5,6,7,8","--qr-file",str(qr),
                     "--out",str(self.folder),"--power","-12","-9","--correction-db",*(["0"]*8)])
        report, = self.folder.glob("M3-*/report.json")
        return code, json.loads(report.read_text(encoding="utf8"))

    def test_cli_eight_fresh_reads_and_physical_mapping(self):
        code, report = self.batch()
        self.assertEqual((code, report["source"], len(self.connections)), (0, "CMW_SCPI", 8))
        for index, port in enumerate([2,1,3,4,5,6,7,8]):
            log = self.connections[index].log
            self.assertEqual(log.count(READ), 1)
            self.assertIn(ROUTE + f" RF{port}C,RX1", log)
            item = report["slots"][index]
            self.assertEqual((item["values"]["dbm"], item["status"], item["code"]),
                             (-11.2, "OK", f"QR{index+1}"))

    def test_cli_refuses_partial_profile_before_starting(self):
        del self.cfg["routes"]["8"]
        code, report = self.batch()
        self.assertEqual((code, len(self.connections)), (1, 0))
        self.assertEqual({p["status"] for p in report["slots"]}, {"HOLD"})

    def test_cli_rejects_invalid_conditions_before_socket(self):
        args = ["cmw","--scpi-profile",str(self.profile_path()),"--cycle","15",
                "--ports","8","--slot","4","--out",str(self.folder)]
        with self.assertRaises(SystemExit):
            main(args)
        for extra in (["--channel","37"], ["--field","peak_power_dbm"], ["--timeout","0.3"],
                      ["--power","-16","-9","--correction-db","2.0"]):
            with self.subTest(extra=extra):
                self.assertEqual(main([*args, "--confirm-scpi", *extra]), 1)
        self.assertEqual(self.connections, [])

    def test_cli_timeout_with_stale_values_stops(self):
        self.overrides[READ] = "1,0,-13,-11,-50,2"
        code, report = self.batch()
        self.assertEqual((code, len(self.connections)), (1, 1))
        self.assertEqual({p["status"] for p in report["slots"]}, {"HOLD"})
        self.assertFalse(any("dbm" in p["values"] for p in report["slots"]))


class LoopbackTests(TestCase):
    def test_two_present_slots_on_different_ports(self):
        logs = []

        class Handler(StreamRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                fake = Instrument({READ: GOOD if not logs else "0,0,-19,-16,-54,3"})
                logs.append(fake.log)
                for line in self.rfile:
                    fake.sendall(line)
                    if fake.data:
                        self.wfile.write(fake.data)
                        fake.data = b""

        with TemporaryDirectory() as temp, TCPServer(("127.0.0.1", 0), Handler) as server:
            folder = Path(temp)
            config = dict(enabled=True, host="127.0.0.1", port=server.server_address[1],
                          idn=ID, instance=1, channel="38", field="nominal_power_dbm", trigger_s=.3,
                          routes={str(n): dict(connector=f"RF{n}C", converter="RX1", attenuation_db=1.5)
                                  for n in (2, 8)})
            profile = folder/"cmw.local.json"
            profile.write_text(json.dumps(config))
            qr = folder/"qr.json"
            qr.write_text(json.dumps(dict(cycle=3, slots={"1":"A", "7":"B"})))
            worker = Thread(target=server.serve_forever, args=(.02,), daemon=True)
            worker.start()
            try:
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    rc = main(["cmw","--scpi-profile",str(profile),"--confirm-scpi","--cycle","3",
                               "--ports","8,7,6,5,4,3,2,1","--empty","2,3,4,5,6,8","--out",temp,
                               "--qr-file",str(qr),"--power","-16","-9","--correction-db",*(["0"]*8)])
            finally:
                server.shutdown()
                worker.join(4)
            report, = folder.glob("M3-*/report.json")
            data = json.loads(report.read_text(encoding="utf8"))
            self.assertEqual((rc, data["errors"]), (0, []))
            self.assertEqual(len(logs), 2)
            self.assertIn(ROUTE + " RF8C,RX1", logs[0])
            self.assertIn(ROUTE + " RF2C,RX1", logs[1])
            self.assertEqual([(p["slot"], p["values"]["dbm"], p["status"]) for p in data["slots"]],
                             [(1, -13.5, "OK"), (7, -19, "NG")])
            handoff = json.loads((report.parent/"handoff.json").read_text(encoding="utf8"))
            self.assertTrue(handoff["preview_only"])
            self.assertEqual(handoff["would_mark"], [7])
