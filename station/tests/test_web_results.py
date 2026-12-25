"""Local-only report viewer. Fixtures contain no hardware measurements."""
from http.client import HTTPConnection
import json
from pathlib import Path
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import quote

from ccl.field_results import field_history
from ccl.web import FieldConsole, FieldHandler


class QuietHandler(FieldHandler):
    def log_message(self, *args):
        pass


class FieldTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "Results"

    def report(self, machine, source, rows, cycle=12, **options):
        base = "m1" if machine == 1 else "m23"
        folder = self.root / base / f"M{machine}-{cycle}-{source}-aa0000000000"
        folder.mkdir(parents=True)
        data = dict(machine=machine, cycle=cycle, errors=[], config={"local": "private"},
                    started_utc="2026-12-19T10:11:12+00:00", source=source, slots=rows)
        if machine == 1:
            data.update(started=data.pop("started_utc"), mode=data.pop("source"),
                        slots={str(r["slot"]):r for r in rows})
        data.update(options)
        path = folder / "report.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_cmp_setup_failure_identifies_error_without_private_trace(self):
        self.report(1, "rf", [dict(slot=1, status="HOLD", reason="本批未完成，请核实接线和设备状态"),
                              dict(slot=2, status="HOLD", reason="已有结果待核")],
                    rf_error={"reason": 'CMP180 SCPI 异常，-109,"Missing parameter;private/path"'})
        run, = field_history(self.root, 1)["runs"]
        failed, other = run["slots"]
        self.assertIn("CMP180", failed["reason"])
        self.assertIn("-109", failed["reason"])
        self.assertIn("缺少参数", failed["reason"])
        self.assertNotIn("private", str(run))
        self.assertEqual(other["reason"], "已有结果待核")

    def test_voltage_combined_rf_and_probe_reports(self):
        self.report(1, "probe", [], 1)
        self.report(1, "rf", [dict(slot=4, status="HOLD", rf_state="RUN_PASS")], 2)
        self.report(1, "voltage", [dict(slot=7, status="HOLD", serial="demo")], 3)
        self.report(1, "combined", [dict(slot=6, seq=2, serial="demo", status="OK",
                                         min_v=3.1, max_v=3.3, pulse={"r_avg_ohm": 2.7},
                                         waveform="private", rf_state="RUN_PASS", tag_id="A6",
                                         power_dbm={"39": -11.8, "37": -13.1})])
        self.assertEqual(len(field_history(self.root, 1)["runs"]), 4)
        run, = field_history(self.root, 1, 12)["runs"]
        row, = run["slots"]
        self.assertEqual((row["slot"], row["ohms"], row["seq"], row["tag_id"]), (6, 2.7, 2, "A6"))
        self.assertEqual(row["power_dbm"], {"37": -13.1, "38": None, "39": -11.8})
        self.assertEqual(field_history(self.root, 1, code="a6")["runs"][0]["matches"], [6])
        self.assertFalse(field_history(self.root, 1, code="A")["runs"])
        self.assertNotIn("private", str(run))

    def test_supplement_replaces_view_preserving_empty_cells_and_meter_result(self):
        path = self.report(2, "HP_TCP", [
            dict(slot=1, status="HOLD", values=dict(channel=2, volts=3.2, ohms=1, electrical="OK")),
            dict(slot=2, status="HOLD", values=dict(channel=1))], config={"empty": [2]})
        full = json.loads(path.read_bytes())
        full["slots"][0].update(status="OK")
        full["slots"][0]["values"].update(cells=["A", "B"])
        extra = path.with_name("supplement.json")
        extra.write_text(json.dumps(full), encoding="utf-8")
        run, = field_history(self.root, 2)["runs"]
        self.assertTrue(run["supplemented"])
        first, second = run["slots"]
        self.assertEqual((first["cells"], first["status"], first["electrical"]), (["A", "B"], "OK", "OK"))
        self.assertEqual(second["status"], "EMPTY")
        for code in ("A", "B"):
            self.assertEqual(field_history(self.root, 2, code=code)["runs"][0]["matches"], [1])
        extra.write_bytes(b"{")
        self.assertEqual(field_history(self.root, 2), {"machine": 2, "runs": [], "skipped": 1})

    def test_m3_manual_is_distinct_and_replay_is_excluded(self):
        row = dict(slot=7, status="NG", code="P007", values=dict(port=1, raw_dbm=-11, dbm=-12))
        for source in ("REPLAY", "CMW_SCPI", "ADAPTER", "MANUAL"):
            self.report(3, source, [row])
        runs = field_history(self.root, 3)["runs"]
        self.assertEqual({r["source"] for r in runs}, {"CMW_SCPI", "ADAPTER", "MANUAL"})
        for r in runs:
            part, = r["slots"]
            self.assertEqual((part["slot"], part["code"], part["dbm"]), (7, "P007", -12))
        self.assertFalse(field_history(self.root, 2)["runs"])

    def test_duplicates_incomplete_mismatched_or_corrupt_reports(self):
        row = dict(slot=4, status="OK", values={})
        self.report(3, "ADAPTER", [row, row], 1)
        self.report(3, "ADAPTER", [], 2)
        self.report(3, "MANUAL", [row], 3).write_bytes(b"{")
        path = self.report(3, "MANUAL", [row], 4)
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), source="REPLAY")))
        self.assertEqual(field_history(self.root, 3), {"machine": 3, "runs": [], "skipped": 4})

    def test_search_includes_older_batches_beyond_recent_limit(self):
        for cycle in range(1, 34):
            self.report(3, "MANUAL", [dict(slot=7, status="OK", values={}, code=f"ABC{cycle}")], cycle)
        latest = field_history(self.root, 3)["runs"]
        self.assertEqual(len(latest), 30)
        old = next(n for n in range(1, 34) if n not in {r["cycle"] for r in latest})
        self.assertEqual(field_history(self.root, 3, code=f"ABC{old}")["runs"][0]["matches"], [7])

    def test_no_linked_reports(self):
        link = self.report(1, "probe", [], 2)
        lstat = Path.lstat
        for info in (SimpleNamespace(st_mode=stat.S_IFLNK),
                     SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            with patch.object(Path, "lstat", lambda p: info if p == link else lstat(p)):
                self.assertEqual(field_history(self.root, 1)["skipped"], 1)

    def test_read_only_loopback_with_fixed_filters_no_config_or_paths(self):
        qr = "https://example.invalid/产品/01"
        self.report(3, "ADAPTER", [dict(slot=1, code=qr, status="HOLD", reason=r"C:\private\adapter",
                                          values=dict(port=2))], errors=["/private/file"])
        server = self.enterContext(FieldConsole(self.root, handler=QuietHandler))
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0], "127.0.0.1")

        def request(path, expected, method="GET", **headers):
            conn = HTTPConnection(server.address, timeout=3)
            try:
                conn.request(method, path, headers=headers)
                response = conn.getresponse()
                self.assertEqual(response.status, expected, path)
                return response.read().decode()
            finally:
                conn.close()

        self.assertIn("本机只读", request("/", 200))
        raw = request("/records?machine=3&cycle=12", 200)
        self.assertNotIn("private", raw)
        self.assertEqual(json.loads(raw)["runs"][0]["error_count"], 1)
        self.assertFalse(json.loads(raw)["panel"])
        headers = {"X-CCL-Search": quote(qr)}
        found, = json.loads(request("/records?machine=3", 200, **headers))["runs"]
        self.assertEqual(found["slots"][0]["code"], qr)
        self.assertEqual(found["matches"], [1])
        self.assertFalse(json.loads(request("/records?machine=3&cycle=13", 200, **headers))["runs"])
        request("/records?machine=3", 400, **{"X-CCL-Search": "%0A"})
        request("/records?machine=3", 403, Host="example.invalid")
        for path in ("", "machine=4", "machine=1&machine=2", "machine=2&cycle=0", "machine=1&path=local"):
            request("/records?"+path, 400)
        request("/report.json", 404)
        request("/simulate", 405, "POST")
        request("/run", 405, "POST")


if __name__ == "__main__":
    unittest.main()
