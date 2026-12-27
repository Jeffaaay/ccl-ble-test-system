"""Exercise the M1 result and verification lifecycle using temporary directories."""

from concurrent.futures import ThreadPoolExecutor
import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch

from ccl import m1_store as store
from ccl.m1_store import Store


DAY = "2026-12-21"
NEXT = "2026-12-22"
PORTS = ["RF1.1", "RF1.2", "RF1.3", "RF1.4", "RF1.5", "RF2.1", "RF2.2", "RF2.3"]
CONFIG = dict(order=list(range(8, 0, -1)), voltage_mode="minimum", v_min=2.7, v_max=3.3,
              dbm_min=-17, dbm_max=-9, reference_ma=14.5, resistance_max_ohm=10,
              limits={"peak_power_dbm": [-17, -9]}, attenuation_db={str(i): i + .5 for i in range(1, 9)})
CODES = [0, 1, 0, 0, 0, 0, 0, 0]


def measurements():
    rows = [dict(slot=i, channel=9-i, port=port, tag_id=f"aa00bb00cc0{i}", volts=3.05, ohms=5.0,
                 power_dbm={"37": -13.1, "38": -16, "39": -12}, peak_power_dbm={"37": -10.1},
                 voltages=[3.05, 3.06, 3.07], pulse_sets=3, status="PASS", code=0, reason="通过")
            for i, port in enumerate(PORTS, 1)]
    rows[1].update(status="FAIL", code=1, reason="电压越限", volts=2.6, print_value="禁止打印")
    return rows


def check(**changes):
    record = dict(request_id="V1", cycle=31, slot=1, state="BUSY", expected="aa00bb00cc01",
                  qr="aa00bb00cc01", tag_id="", reason="复读中", folder="")
    return dict(record, **changes)


def parse(data):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))


class M1Store(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "Machine1_Inspection"
        self.store = Store(self.root)
        self.csv_path = self.root / DAY / "Inspection_Report.csv"
        clock = patch("ccl.m1_store._now", return_value=DAY + "T23:59:59.999+08:00")
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def test_locks_physical_order_and_print_placeholders_and_requires_exact_ack(self):
        self.assertEqual(self.store.max_cycle(), 0)
        self.assertIsNone(self.store.active())
        cfg = dict(CONFIG)
        self.store.begin("A", 31, cfg)
        cfg["dbm_max"] = 5
        busy = Store(self.root).active()
        self.assertEqual(busy["config"]["dbm_max"], -9)
        self.assertEqual([s["port"] for s in busy["rows"]], PORTS)
        self.assertEqual([s["channel"] for s in busy["rows"]], CONFIG["order"])
        self.assertTrue(all(r["status"] == "BUSY" and r["print_value"] is None for r in busy["rows"]))
        with self.assertRaises(ValueError):
            self.store.ack("A", CODES)
        with self.assertRaises(ValueError):
            self.store.begin("B", 32, CONFIG)
        done = self.store.finish("A", measurements()[::-1], "M1-folder", 2250.5)
        self.assertEqual(done, self.store.finish("A", measurements(), "M1-folder", 2250.5))
        self.assertEqual(done["state"], "DONE")
        self.assertEqual(done, self.store.by_cycle(31))
        self.assertEqual(done, Store(self.root).latest())
        self.assertEqual([s["print_value"] for s in done["rows"]],
                         ["aa00bb00cc01", "", *(f"aa00bb00cc0{i}" for i in range(3, 9))])
        with self.assertRaises(ValueError):
            self.store.reset("A")
        with self.assertRaises(ValueError):
            self.store.begin("B", 32, CONFIG)
        for bad in (CODES[:-1], [0]*8, [False]+CODES[1:], [0.0]+CODES[1:], "01000000", CODES[::-1]):
            with self.assertRaises(ValueError):
                self.store.ack("A", bad)
        self.assertEqual(self.store.ack("A", CODES)["state"], "ACK")
        self.assertIsNone(self.store.active())
        for key, number in (("A", 32), ("B", 31)):
            with self.assertRaises(ValueError):
                self.store.begin(key, number, CONFIG)
        self.store.begin("B", 32, CONFIG)
        self.assertEqual(self.store.ack("A", CODES), self.store.batch("A"))
        self.assertEqual(self.store.active()["trigger_id"], "B")
        self.assertEqual(self.store.max_cycle(), 32)
        with self.assertRaises(ValueError):
            self.store.ack("A", [0]*8)
        changed = measurements()
        changed[3]["volts"] = 2.56
        with self.assertRaises(ValueError):
            self.store.finish("A", changed, "M1-folder", 2250.5)

    def test_no_partial_batches_or_forged_readings(self):
        for bad in ([1]*8, [True]+list(range(2, 9)), list(range(8)), None):
            with self.assertRaises(ValueError):
                self.store.begin("A", 31, dict(CONFIG, order=bad))
        self.assertIsNone(self.store.latest())
        self.store.begin("A", 31, CONFIG)
        for change in (dict(slot=2), dict(slot=True), dict(channel=1), dict(port="RF2.4"), dict(tag_id=""),
                       dict(tag_id="000000000000"), dict(status="OK"), dict(code=False), dict(code=1),
                       dict(volts=True), dict(ohms=None), dict(power_dbm={"37": -10}),
                       dict(power_dbm={"37": -11, "38": -12, "39": float("nan")}),
                       dict(extra=float("inf"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                rows = measurements()
                rows[0].update(change)
                self.store.finish("A", rows)
        with self.assertRaises(ValueError):
            self.store.finish("A", measurements()[:-1])
        self.assertEqual(self.store.stats(DAY)["total"], 0)
        self.assertTrue(all(s["status"] == "BUSY" for s in self.store.active()["rows"]))
        with self.assertRaises(ValueError):
            self.store.reset("A")

    def test_missing_id_rejection_is_only_valid_for_failed_plc_acquisitions(self):
        rows = measurements()
        missing = dict(status="FAIL", code=1, tag_id="", reason="未读到 ID",
                       acquisition_ng=True, power_dbm={}, ohms=None, volts=None)
        self.store.begin("A", 31, dict(CONFIG, manual=False, print_enabled=True))
        for r in rows:
            r.update(missing)
        with self.assertRaises(ValueError):
            self.store.stage_print("A", rows, "", 1000)
        for change in (dict(status="PASS", code=0), dict(acquisition_ng=False),
                       dict(measured_status="PASS"), dict(requires_review=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.store.finish("A", [dict(rows[0], **change)] + rows[1:])
        saved = self.store.finish("A", rows)
        self.assertTrue(all(r["print_value"] is None for r in saved["rows"]))
        self.store.ack("A", [1]*8)
        self.store.begin("B", 32, dict(CONFIG, manual=True))
        with self.assertRaises(ValueError):
            self.store.finish("B", rows)

    def test_hold_has_no_code_and_manual_reset_preserves_original_results(self):
        self.store.begin("A", 31, CONFIG)
        rows = measurements()
        rows[2].update(status="HOLD", code=None, tag_id="", ohms=None, power_dbm={}, reason="中断")
        self.store.finish("A", rows)
        for codes in (CODES, [0, 1, None, 0, 0, 0, 0, 0], [0, 1, 1, 0, 0, 0, 0, 0]):
            with self.assertRaises(ValueError):
                self.store.ack("A", codes)
        with self.assertRaises(ValueError):
            self.store.reset("B")
        self.store.reset("A")
        self.assertIsNone(self.store.active())
        saved = self.store.batch("A")["rows"][2]
        self.assertEqual([saved[k] for k in ("status", "code", "print_value")], ["HOLD", None, None])
        self.assertEqual(self.store.stats(DAY), dict(total=8, passed=6, failed=1, hold=1))

    def test_verification_preserves_first_read_and_updates_only_its_original_day(self):
        self.assertIsNone(self.store.last_verification())
        self.assertIsNone(self.store.verification("V1"))
        self.store.begin("A", 31, CONFIG)
        with self.assertRaises(ValueError):
            self.store.save_verification(check())
        self.now.return_value = NEXT + "T00:01:02.001+08:00"
        self.store.finish("A", measurements())
        first = self.store.ack("A", CODES)
        self.store.begin("B", 32, CONFIG)
        self.store.finish("B", measurements())
        self.store.save_verification(check())
        for changed in (dict(cycle=32), dict(slot=2), dict(qr="different"), dict(expected="other")):
            with self.assertRaises(ValueError):
                self.store.save_verification(check(state="MATCH", **changed))
        matched = check(state="MATCH", tag_id="aa00bb00cc01", reason="一致", folder="M1-verify")
        self.store.save_verification(matched)
        self.store.save_verification(matched)
        with self.assertRaises(ValueError):
            self.store.save_verification(check(state="HOLD"))
        again = check(request_id="V2", qr="raw", state="MISMATCH", tag_id="aa00bb00cc03", reason="复核不符")
        self.store.save_verification(again)
        self.assertEqual(self.store.verification("V1"), matched)
        self.assertEqual(self.store.last_verification(), again)
        self.assertEqual(self.store.batch("A"), first)
        self.assertEqual(self.store.stats(DAY), self.store.stats(NEXT))
        self.assertEqual(self.store.history(NEXT)["rows"][0]["verify_state"], "")
        item = self.store.history(DAY)["rows"][0]
        self.assertEqual((item["verify_state"], item["qr"], item["reread"]), ("MISMATCH", "raw", again["tag_id"]))
        self.assertEqual(parse(self.csv_path.read_bytes())[0]["复核状态"], "MISMATCH")

    def test_interrupted_verification_stays_hold_on_restart(self):
        self.store.begin("A", 31, CONFIG)
        self.store.finish("A", measurements())
        self.store.save_verification(check())
        recovered = Store(self.root)
        self.assertEqual(recovered.last_verification()["state"], "HOLD")
        self.assertEqual(parse(self.csv_path.read_bytes())[0]["复核状态"], "HOLD")
        with self.assertRaises(ValueError):
            recovered.save_verification(check(state="MATCH"))
        self.assertEqual(recovered.active()["state"], "DONE")

    def test_csv_escapes_untrusted_text_keeps_limits_and_retries_when_blocked(self):
        self.store.begin("=T", 31, CONFIG)
        data = measurements()
        data[0]["reason"] = "  +A1"
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.store.finish("=T", data, "M1-31", 2222)
            self.store.save_verification(check(qr="@CMD", state="HOLD", reason="＝A1"))
            self.assertIn("CSV", self.store.warning)
            self.assertFalse(self.csv_path.exists())
        db = Store(self.root)
        self.assertFalse(db.warning)
        raw = self.csv_path.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(db.csv(DAY), raw)
        row = parse(raw)[0]
        self.assertNotIn(None, row)
        self.assertEqual([row[k] for k in ("触发ID", "原因", "二维码", "复核原因")],
                         ["'=T", "'  +A1", "'@CMD", "'＝A1"])
        self.assertEqual([row[k] for k in ("频道37(dBm)", "峰值37(dBm)", "电压下限(V)", "功率上限(dBm)",
                                           "路径衰减(dB)", "原始记录")],
                         ["-13.1", "-10.1", "2.7", "-9", "8.5", "M1-31"])
        self.assertEqual(db.verification("V1")["qr"], "@CMD")

    def test_frequency_readings_fill_the_last_nine_report_columns(self):
        rows = measurements()
        rows[0]["freq_khz"] = {"37": dict(accuracy=5.5, drift=-2.25, offset=3.0), "38": dict(accuracy=6.5),
                               "39": dict(accuracy=7.5, drift=1.0, offset=-4.0)}
        self.store.begin("A", 1, dict(CONFIG))
        self.store.finish("A", rows)
        with io.StringIO(self.store.csv(DAY).decode("utf-8-sig"), newline="") as stream:
            head, first, second = list(csv.reader(stream))[:3]
        self.assertEqual(len(head), len(first))
        self.assertEqual(head[:41], list(store._HEADER[:41]))
        self.assertEqual(head[41:], ["频率准确度37(kHz)", "频率准确度38(kHz)", "频率准确度39(kHz)", "频率漂移37(kHz)",
                                    "频率漂移38(kHz)", "频率漂移39(kHz)", "频偏37(kHz)", "频偏38(kHz)", "频偏39(kHz)"])
        self.assertEqual(first[41:], ["5.5", "6.5", "7.5", "-2.25", "", "1.0", "3.0", "", "-4.0"])
        # A record saved before v0.4.22 has no frequency readings: the columns stay empty.
        self.assertEqual(second[41:], [""] * 9)
        self.assertEqual(self.store.latest()["rows"][0]["freq_khz"]["39"], dict(accuracy=7.5, drift=1.0, offset=-4.0))

    def test_pages_keep_batches_together_and_database_isolated(self):
        self.store = Store(self.root, deferred=True)
        for i in range(1, 8):
            self.store.begin(str(i), i, CONFIG)
            self.store.finish(str(i), measurements())
            self.store.ack(str(i), CODES)
        self.assertFalse(self.csv_path.exists())
        first = self.store.history(DAY)
        self.assertEqual((first["total"], first["pages"], first["page"]), (56, 2, 1))
        self.assertEqual([r["slot"] for r in first["rows"]], list(range(1, 9))*6)
        self.assertEqual([r["cycle"] for r in self.store.history(DAY, 999)["rows"]], [1]*8)
        self.store.flush()
        self.assertEqual(len(parse(self.csv_path.read_bytes())), 56)
        self.assertEqual(self.store.history(NEXT)["rows"], [])
        self.assertEqual(parse(self.store.csv(NEXT)), [])
        self.assertFalse((self.root / "inspection.sqlite3").exists())
        for bad in ("../" + DAY, "2026-02-30", "20261221", None):
            with self.assertRaises(ValueError):
                self.store.csv(bad)

    def test_two_windows_cannot_both_reserve_and_old_csv_cannot_replace_newer_snapshot(self):
        a, b = Store(self.root, deferred=True), Store(self.root, deferred=True)
        gate = Barrier(2)

        def begin(store, index):
            gate.wait(timeout=5)
            try:
                store.begin(str(index), index, CONFIG)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(begin, db, n) for db, n in [(a, 1), (b, 2)]]
            self.assertEqual(sum(job.result() for job in jobs), 1)
        key = a.active()["trigger_id"]
        a.finish(key, measurements())
        a.ack(key, CODES)
        entering, release = Event(), Event()

        def pause(_):
            if not entering.is_set():
                entering.set()
                self.assertTrue(release.wait(timeout=5))

        with patch("ccl.m1_store.os.fsync", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(a.flush)
            try:
                self.assertTrue(entering.wait(timeout=5))
                b.begin("B", 3, CONFIG)
                b.finish("B", measurements())
                b.flush()
            finally:
                release.set()
            job.result()
        self.assertEqual(len(parse(self.csv_path.read_bytes())), 16)
        self.assertFalse(list(self.csv_path.parent.glob("*.tmp")))
