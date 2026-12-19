"""Offline M1 switching, acquisition and recovery tests. No hardware."""
from contextlib import contextmanager, nullcontext, redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
from ccl import m1_live as m


class Stand:
    def __init__(self):
        self.cfg = dict(board="2EN 0.1.1", switch_ip="192.0.2.1", cmp_ip="192.0.2.2",
                        serials={"A":"ALPHA", "B":"BETA"}, reference_ma=14.5, resistance_max_ohm=10,
                        rf_ports={str(i):f"RF1.{i}" for i in range(1,9)},
                        attenuation_db={str(i):1.5 for i in range(1,9)})
        self.log = []
        self.ready = ""
        self.reply = b""
        self.fail = ""
        self.identity = "CMP180"
        self.active = {}
        self.waits = []

    def settimeout(self, seconds):
        self.waits.append(seconds)

    def sendall(self, data):
        cmd = data.decode("ascii").strip()
        self.log.append(cmd)
        if cmd == "HELLO":
            answer = "HELLO " + ("A01 0.1.0" if self.fail == "board" else self.cfg["board"])
        elif cmd == "STATUS":
            answer = "STATUS " + (self.ready or "IDLE 0 0 0")
            if self.fail == "status" and self.ready:
                answer = "STATUS FAULT 0 0 0"
        elif cmd.startswith("SELECT "):
            self.ready = cmd.replace("SELECT", "READY")
            answer = self.ready if self.fail != "slot" else "READY 1 4 8"
        elif cmd == "OFF":
            self.ready = ""
            answer = "ERR OFF" if self.fail == "off" else "OFF"
        else:
            raise AssertionError(cmd)
        self.reply = (answer + "\n").encode("ascii")

    def recv(self, _):
        chunk, self.reply = self.reply[:5], self.reply[5:]
        return chunk

    def device_paths(self):
        return ["u/js320/beta", "u/js320/ALPHA"]

    def open(self, path, mode):
        return nullcontext()

    def query(self, ctrl):
        return self.active.get(ctrl,0)

    def publish(self, ctrl, state):
        self.active[ctrl] = state

    @contextmanager
    def subscribe(self, topic, flags, cb, timeout):
        _, seq, a, b = self.ready.split()
        slot = int(a if "ALPHA" in topic else b)
        v = np.full(200000, 3+slot/100, np.float32)
        if self.fail != "flat":
            for i in (20000,70000,120000):
                v[i:i+1000] -= .20 if self.fail == "deep" else .0725
        utc = int(m.js.time64.now())
        block = dict(field_id=2, sample_rate=16000000, decimate_factor=16, sample_id=10000000*int(seq),
                     data=v[:100000], utc=utc)
        cb(topic, dict(block, utc=utc-(1<<30), data=np.zeros(200000,np.float32)))
        cb(topic, block)
        block.update(sample_id=block["sample_id"]+1600000, data=v[100000:])
        if self.fail == "gap":
            block["sample_id"] += 16
        elif self.fail == "invalid_time":
            block["utc"] = None
        elif self.fail == "future":
            block["utc"] += 5 * (1<<30)
        elif self.fail == "past":
            block["utc"] -= 1<<30
        cb(topic, block)
        try:
            yield
        finally:
            self.log.append("unsubscribe")

    def prepare(self, port, attenuation_db):
        self.log.append("prepare "+port)

    def measure(self, port, attenuation_db, budget_s):
        self.log.append("measure "+port)
        if self.fail == "timeout":
            raise TimeoutError("RF timeout")
        return dict(port="RF2.8" if self.fail == "port" else port,
                    status="OK", tag_id=f"{1 if self.fail == 'same' else int(port[-1]):012x}",
                    state="RUN_PASS", reason="test")


class TestLive(TestCase):
    def setUp(self):
        self.bench = Stand()
        self.log = self.bench.log
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.out = Path(root.name)

    def measure(self, slots=(1,), mode="combined"):
        with (patch.object(m.socket, "create_connection", return_value=nullcontext(self.bench)),
              patch("tools.bench.switch_test.select.select", return_value=([],[],[])),
              patch.object(m.js, "Driver", return_value=nullcontext(self.bench)),
              patch.object(m, "CMP180", return_value=nullcontext(self.bench)),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            code = m.execute(self.bench.cfg, mode, list(slots), 9, self.out)
        folder, = self.out.iterdir()
        report = json.loads((folder/"report.json").read_text(encoding="utf8"))
        self.assertFalse(report["automatic_release"])
        self.assertFalse(any(self.bench.active.values()))
        self.assertTrue((folder/"summary.csv").exists())
        return code, report, folder

    def test_probe(self):
        code, report, _ = self.measure((), "probe")
        self.assertEqual((code, self.log,report["events"]), (0, ["HELLO","STATUS"], []))

    def test_dual_four_pairs(self):
        code, report, folder = self.measure(range(1,9), "voltage")
        self.assertEqual((0,4), (code,self.log.count("OFF")))
        self.assertEqual([e["slots"] for e in report["events"]], [[1,5],[2,6],[3,7],[4,8]])
        for k, p in report["slots"].items():
            self.assertEqual((p["status"], p["serial"].upper(), p["step"]),
                             ("HOLD","ALPHA" if int(k) < 5 else "BETA",16))
            v = np.load(folder/p["waveform"], allow_pickle=False)
            self.assertEqual(len(v),200000)
            self.assertAlmostEqual(v[0],3+int(k)/100,places=5)

    def test_eight_combined(self):
        code, report, _ = self.measure(range(8,0,-1))
        self.assertEqual((0,8,[]), (code,self.log.count("OFF"),report["errors"]))
        self.assertEqual([e["slots"] for e in report["events"]],[[1],[5],[2],[6],[3],[7],[4],[8]])
        for k,p in report["slots"].items():
            self.assertEqual((p["status"],p["port"],p["tag_id"]), ("OK","RF1."+k,k.zfill(12)))
            self.assertAlmostEqual(p["pulse"]["r_avg_ohm"],5,places=3)
        for e in report["events"]:
            self.assertTrue(e["off_confirmed"])
            self.assertFalse(e["hardware_synchronized"])
            self.assertLessEqual(e["ready_time64"], e["rf_start_time64"])
            self.assertLessEqual(e["rf_start_time64"], e["rf_end_time64"])

    def test_duplicate_ids(self):
        self.bench.fail = "same"
        code, report, _ = self.measure((2,5))
        self.assertEqual(code,1)
        self.assertTrue(all(p["status"] == "HOLD" for p in report["slots"].values()))

    def test_single_b(self):
        code, report, _ = self.measure((8,))
        self.assertEqual((code, report["events"][0]["target"]), (0,"1 0 8"))

    def test_bad_profile_no_select(self):
        self.bench.fail = "board"
        code, report, _ = self.measure()
        self.assertEqual((code,self.log), (1,["HELLO"]))
        self.assertTrue(report["errors"])

    def test_retired_profile_is_rejected_before_any_connection(self):
        cfg = dict(self.bench.cfg, board="A01 0.1.0")
        for mode, slots in (("probe", []), ("voltage", [3]), ("combined", [3])):
            with self.subTest(mode=mode), patch.object(m.socket, "create_connection") as net:
                with self.assertRaisesRegex(ValueError, "2EN"):
                    m.execute(cfg, mode, slots, 9, self.out)
                net.assert_not_called()

    def test_no_selected_rf(self):
        self.assertEqual(m.evaluate(None, {})[0],"HOLD")
        self.assertEqual(m.evaluate(dict(tag_id="000000000000",status="OK"), {})[0],"HOLD")

    def test_config_errors_before_connect(self):
        with patch.object(m.socket, "create_connection", side_effect=AssertionError) as net:
            for key, value in [("board",""), ("serials",dict(A="a",B="A")), ("trigger_s",True),
                               ("limits",{}), ("cmp_port",0), ("rf_ports",{"1":"RF1.1","5":"RF1.1"})]:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    m.execute(dict(self.bench.cfg, **{key:value}), "combined",[1,5],9,self.out)
            net.assert_not_called()

    def test_duplicate_config(self):
        path = self.out/"cfg.json"
        for data in ('{"a": 5, "a": 4}', '{"b":NaN}'):
            path.write_text(data)
            with self.assertRaises(ValueError):
                m.read_settings(path)

    def test_flat_or_excess(self):
        self.bench.fail = "flat"
        code, report, _ = self.measure()
        self.assertEqual((code,report["slots"]["1"]["status"]), (1,"HOLD"))

    def test_high_resistance(self):
        self.bench.fail = "deep"
        code, report, _ = self.measure()
        self.assertEqual((code,report["slots"]["1"]["status"]), (0,"NG"))

    def test_zero_reference_never_passes_even_with_valid_pulses(self):
        values = np.zeros(200000,dtype=np.float32)
        for offset in (20000,70000,120000):
            values[offset:offset+1000] = -.125
        pulse = m.analyze_voltage(values)
        self.assertEqual(pulse["overall"],"PASS")
        result = m.evaluate(dict(tag_id="00a1b2c3d4e5", status="OK", state="RUN_PASS"), pulse)
        self.assertEqual(result[0],"HOLD")

    def test_history_read_only(self):
        from contextlib import closing
        from hashlib import sha256
        path = self.out/"历史"/"tested_ids.db"
        path.parent.mkdir()
        with closing(m.sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE tested_ids (device_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO tested_ids VALUES('000000000001')")
            db.commit()
        before = sha256(path.read_bytes()).hexdigest()
        self.bench.cfg["tested_ids_db"] = str(path)
        self.out = self.out/"runs"
        code, report, _ = self.measure((1,2))
        self.assertEqual((code, report["slots"]["1"]["status"], report["slots"]["2"]["status"]), (0,"NG","OK"))
        self.assertTrue(report["slots"]["1"]["history_match"])
        self.assertEqual(sha256(path.read_bytes()).hexdigest(),before)

    def test_db_is_relative_to_configuration(self):
        cfg = self.out/"local.json"
        cfg.write_text('{"tested_ids_db":"refs/id.db"}')
        self.assertEqual(Path(m.read_settings(cfg)["tested_ids_db"]),self.out/"refs"/"id.db")

    def test_missing_history_file_no_select(self):
        self.bench.cfg["tested_ids_db"] = str(self.out/"absent.db")
        code, report, _ = self.measure()
        self.assertEqual((code, self.log),(1,[]))
        self.assertTrue(report["errors"])

    def test_deadline(self):
        s = m.BoardSocket(self.bench)
        s.deadline = m.monotonic()+.05
        s.settimeout(.5)
        self.assertLessEqual(self.bench.waits[-1], .05)
        s.deadline = m.monotonic()-.01
        with self.assertRaises(TimeoutError):
            s.settimeout(.5)

    def test_abort_before_unsubscribe_and_no_next_slot(self):
        parent = self.out
        for failure in ("timeout","port","status","slot","gap","off","invalid_time","future","past"):
            with self.subTest(failure=failure):
                self.out = parent/failure
                self.bench = Stand()
                self.bench.fail = failure
                code, report, _ = self.measure((1,2))
                log = self.bench.log
                self.assertEqual((code,log.count("OFF")), (1,1))
                self.assertTrue(report["errors"])
                self.assertEqual(len(report["events"]),1)
                if failure == "timeout":
                    record, = report["events"][0]["incomplete_usb"]
                    self.assertTrue(record["diagnostic_only"].startswith("UNVERIFIED-"))
                    self.assertNotIn("waveform",report["slots"]["1"])
                self.assertTrue(all(p["status"] == "HOLD" for p in report["slots"].values()))
                if "unsubscribe" in log:
                    self.assertLess(log.index("OFF"),log.index("unsubscribe"))
