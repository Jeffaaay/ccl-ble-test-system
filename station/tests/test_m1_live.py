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

    def publish(self, ctrl, state, timeout=None):
        self.active[ctrl] = state

    @contextmanager
    def subscribe(self, topic, flags, cb, timeout):
        if not self.ready:
            self.warmups = getattr(self, "warmups", 0) + 1
            utc = m.m1_clock.now()
            for i in range(2):
                cb(topic, dict(field_id=2, utc=utc+i, data=np.zeros(1, np.float32),
                               sample_id=i*16, sample_rate=16000000, decimate_factor=16))
            yield
            return
        _, seq, a, b = self.ready.split()
        slot = int(a if "ALPHA" in topic else b)
        v = np.full(200000, 3+slot/100, np.float32)
        if self.fail != "flat":
            for i in (20000,70000,120000):
                v[i:i+1000] -= .20 if self.fail == "deep" else .0725
        utc = m.m1_clock.now()
        block = dict(field_id=2, sample_rate=16000000, decimate_factor=16, sample_id=10000000*int(seq),
                     data=v[:100000], utc=utc)
        if self.cfg["board"] == m.EIGHT_TO_ONE:
            self.counter = getattr(self, "counter", 0) + 10000000
            block.update(sample_id=self.counter, utc=getattr(self, "device_utc", utc))
            cb(topic, dict(block, sample_id=self.counter-3200000, data=np.zeros(200000,np.float32)))
        else:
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

    def measure(self, port, attenuation_db, budget_s, hard_budget=False):
        self.log.append("measure "+port)
        self.hard_budgets = getattr(self, "hard_budgets", []) + [hard_budget]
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

    def test_independent_outputs_always_one_at_a_time(self):
        code, report, folder = self.measure(range(1,9), "voltage")
        self.assertEqual((0,8), (code,self.log.count("OFF")))
        self.assertEqual([e["slots"] for e in report["events"]], [[s] for s in range(1,9)])
        for k, p in report["slots"].items():
            self.assertEqual((p["status"], p["serial"].upper(), p["step"]),
                             ("HOLD","ALPHA" if int(k) < 5 else "BETA",16))
            v = np.load(folder/p["waveform"], allow_pickle=False)
            self.assertEqual(len(v),200000)
            self.assertAlmostEqual(v[0],3+int(k)/100,places=5)

    def test_eight_combined(self):
        code, report, _ = self.measure(range(8,0,-1))
        self.assertEqual((0,8,[]), (code,self.log.count("OFF"),report["errors"]))
        self.assertEqual([e["slots"] for e in report["events"]], [[s] for s in range(1,9)])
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
        self.bench.cfg["serials"]["A"] = ""
        with patch.object(self.bench, "device_paths", return_value=["u/js320/beta"]):
            code, report, _ = self.measure((8,5))
        self.assertEqual((code, [e["target"] for e in report["events"]]), (0,["1 0 5","2 0 8"]))
        self.assertEqual([p["serial"].upper() for p in report["slots"].values()], ["BETA"]*2)

    def test_unconfirmed_rewiring_no_hardware(self):
        with patch.object(m.socket, "create_connection") as net:
            for serials, slots in [({"A":"alpha","B":"ALPHA"},[1]), ({"A":"alpha","B":""},[1,5])]:
                with self.assertRaises(ValueError):
                    m.execute(dict(self.bench.cfg, serials=serials), "voltage", slots, 9, self.out)
            net.assert_not_called()

    def test_8to1_one_usb_open_eight_single_selections(self):
        self.bench.cfg.update(board="8TO1 0.1.0", serials={"P6":"ALPHA"})
        with (patch.object(self.bench, "device_paths", return_value=["u/js320/ALPHA"]),
              patch.object(self.bench, "open", wraps=self.bench.open) as usb):
            code, report, folder = self.measure(range(8,0,-1))
        self.assertEqual((code, report["errors"]), (0, []))
        usb.assert_called_once_with("u/js320/ALPHA", mode="restore")
        self.assertEqual(report["board"], "HELLO 8TO1 0.1.0")
        self.assertEqual([c for c in self.log if c.startswith("SELECT") or c=="OFF"],
                         [c for i in range(1,9) for c in (f"SELECT {i} {i} 0","OFF")])
        for s, p in report["slots"].items():
            self.assertEqual((p["status"],p["seq"],p["serial"],p["count"]), ("OK",int(s),"ALPHA",200000))
            self.assertAlmostEqual(np.load(folder/p["waveform"],allow_pickle=False)[0],3+int(s)/100,places=5)

    def test_8to1_sparse_single_output(self):
        self.bench.cfg.update(board="8TO1 0.1.0", serials={"P6":"ALPHA", "A":"", "B":""})
        code, report, _ = self.measure([8,1,5], "voltage")
        self.assertEqual(code, 0)
        self.assertEqual([e["target"] for e in report["events"]], ["1 1 0","2 5 0","3 8 0"])
        self.assertTrue(all(p["status"]=="HOLD" for p in report["slots"].values()))

    def test_8to1_mixed_settings_refused_before_dial(self):
        with patch.object(m.socket, "create_connection") as net:
            for serials in ({"A":"ALPHA"}, {"P6":""}, {"P6":"ALPHA","B":"BETA"}):
                with self.assertRaises(ValueError):
                    m.execute(dict(self.bench.cfg, board="8TO1 0.1.0", serials=serials),
                              "voltage",[1],9,self.out)
            net.assert_not_called()

    def test_8to1_rejects_dual_firmware_before_select(self):
        self.bench.cfg.update(board="8TO1 0.1.0",serials={"P6":"ALPHA"})
        send = self.bench.sendall
        def wrong_board(data):
            send(data)
            if data == b"HELLO\n":
                self.bench.reply = b"HELLO 2EN 0.1.1\n"
        with patch.object(self.bench,"sendall",side_effect=wrong_board):
            code,report,_ = self.measure([5])
        self.assertEqual((code,self.log,report["events"]), (1,["HELLO"],[]))
        self.assertEqual(report["slots"]["5"]["status"],"HOLD")

    def test_rf_without_board_or_meter(self):
        self.bench.cfg = {k:v for k,v in self.bench.cfg.items() if k not in ("switch_ip", "serials", "board")}
        code, report, _ = self.measure((8,2), "rf")
        self.assertEqual(code, 0)
        self.assertEqual(self.log, ["prepare RF1.2","measure RF1.2","prepare RF1.8","measure RF1.8"])
        self.assertTrue(all(p["status"] == "HOLD" and p["rf_state"] == "RUN_PASS"
                            for p in report["slots"].values()))
        preview = json.loads((next(self.out.iterdir())/"handoff.json").read_text(encoding="utf8"))
        self.assertEqual(preview["hold_mask"], 130)
        self.assertTrue(preview["preview_only"])
        self.assertEqual(preview["ccl1_preview"]["RESULT"].split()[-4:], ["82","00","82","00"])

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
        # Since v0.4.24 a trace with no battery voltage gets no resistance verdict at all.
        self.assertEqual((pulse["status"],pulse["overall"],pulse["r_avg_ohm"]),("no_voltage",None,None))
        result = m.evaluate(dict(tag_id="00a1b2c3d4e5", status="OK", state="RUN_PASS"), pulse)
        self.assertEqual(result,("HOLD",pulse["detail"]))
        self.assertEqual(m.evaluate(None, pulse),("HOLD",pulse["detail"]))
        self.assertIn("未检测到有效电压",pulse["detail"])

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
        s.deadline = 1.0625
        with patch.object(m, "monotonic", side_effect=[1.0, 1.0625, 1.125]):
            s.settimeout(.5)
            self.assertEqual(self.bench.waits[-1], .0625)
            for _ in range(2):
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
