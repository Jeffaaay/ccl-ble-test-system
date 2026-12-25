"""One-batch retests use the same FIFO and results, with independent traceability."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ccl.m2_store import Store
from test_m2_store import DAY, TOMORROW, LIMITS, ORDER, parse, readings


class M2RetestStore(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root, deferred=True)
        self.now = self.enterContext(patch("ccl.m2_store._now", return_value=DAY + "T23:59:59+08:00"))

    def enqueue(self, prefix, count=8, pairs=None):
        ids = [f"{prefix}{i}" for i in range(count)]
        for i, key in enumerate(ids):
            self.store.scan(key, *(pairs or {}).get(i, (key + "L", key + "R")))
        return ids

    def complete(self, key):
        self.store.finish(key, readings())
        return self.store.ack(key)

    def test_queue_bound_by_fifo_event_order_and_recovered_after_restart(self):
        ids = self.enqueue("scan")
        self.enqueue("later", count=1)
        for wrong in ([], ids[:7], ids + ["later0"], ids[::-1], [ids[0]] * 8, "scan0", True):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.store.reserve("RT", 1, LIMITS, ORDER, retest_ids=wrong)
            self.assertIsNone(self.store.latest())
            self.assertEqual(self.store.waiting(), 9)
        rows = self.store.reserve("RT", 1, LIMITS, ORDER, retest_ids=ids,
                                  plc_protocol="tcp", plc_ip="127.0.0.1")
        self.assertEqual([row["scan_id"] for row in rows], ids[::-1])
        self.assertTrue(all(row["retest"] is True for row in rows))
        self.assertEqual(self.store.stats(DAY), dict(total=1, waiting=1, busy=0, passed=0,
                                                     failed=0, hold=0, retested=8))
        self.store = Store(self.root, deferred=True)
        self.assertIs(self.store.active()["retest"], True)
        self.assertEqual(self.store.active()["config"]["plc_ip"], "127.0.0.1")
        self.assertIs(self.store.scan("scan0", "scan0L", "scan0R")["retest"], True)
        self.assertEqual(self.store.waiting(), 1)
        self.assertNotIn("retest", self.store.pending()[0])
        done = self.complete("RT")
        self.assertIs(done["retest"], True)
        self.assertEqual(self.store.latest(), done)
        self.assertEqual(self.store.stats(DAY), dict(total=1, waiting=1, busy=0, passed=0,
                                                     failed=0, hold=0, retested=8))

    def test_upgrade_keeps_legacy_marks_read_only_and_bound_to_original_scans(self):
        old = self.enqueue("old")
        self.store.reserve("P", 1, LIMITS, ORDER)
        results = readings()
        results[0].update(reason="现场确认缺电池", mohm=5)
        self.store.finish("P", results)
        original = self.store.ack("P")
        current = self.enqueue("current")
        trial = self.enqueue("trial")
        marks = {key: self.now.return_value for key in (old[-1], current[0], trial[2])}
        with self.store._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS battery_marks (
                scan_id TEXT PRIMARY KEY NOT NULL REFERENCES products(scan_id) ON DELETE CASCADE,
                confirmed_at TEXT NOT NULL)""")
            db.executemany("INSERT INTO battery_marks VALUES (?,?)", marks.items())

        self.store = Store(self.root, deferred=True)
        self.assertFalse(hasattr(self.store, "mark_missing"))
        self.assertEqual(self.store.batch("P"), original)
        self.assertEqual(parse(self.store.csv(DAY))[7]["原因"], "现场确认缺电池")
        fresh = self.enqueue("fresh", pairs={0: ("current0L", "current0R")})
        for number, ids in enumerate((current, trial, fresh), 2):
            pending = self.store.pending()
            self.assertEqual([r["scan_id"] for r in pending], ids)
            key = f"T{number}"
            rows = self.store.reserve(key, number, LIMITS, ORDER, retest_ids=ids if ids == trial else None)
            for row in pending + rows:
                self.assertIs(row["battery_missing"], row["scan_id"] in marks)
                self.assertEqual(row.get("missing_confirmed_at"), marks.get(row["scan_id"]))
            self.complete(key)
        with self.store._db() as db:
            self.assertEqual(dict(db.execute("SELECT scan_id, confirmed_at FROM battery_marks")), marks)

    def test_production_history_survives_retests_and_retest_codes_never_block_production(self):
        self.enqueue("original")
        self.store.reserve("P", 1, LIMITS, ORDER)
        original = self.complete("P")
        # All original codes are eligible for retest, even in a different position.
        ids = self.enqueue("sample", pairs={0: ("original0R", "original0L"),
                                            1: ("shared", "NA"), 2: ("NA", "shared"),
                                            3: ("both", "both")})
        self.store.reserve("RT", 2, LIMITS, ORDER, retest_ids=ids)
        self.assertEqual(self.store.duplicated("RT"), {7, 6, 5})
        self.complete("RT")
        self.store = Store(self.root, deferred=True)
        self.enqueue("fresh", pairs={0: ("original0L", "a"), 1: ("b", "sample4L"),
                                      2: ("shared", "c"), 3: ("d", "original7R")})
        self.store.reserve("P2", 3, LIMITS, ORDER)
        self.assertEqual(self.store.duplicated("P2"), {8, 5})
        self.assertNotIn("retest", self.store.active())
        self.assertEqual(self.store.duplicated("RT"), {7, 6, 5})
        self.assertEqual(self.store.batch("P"), original)
        self.assertEqual(self.store.stats(DAY), dict(total=16, waiting=0, busy=8, passed=6,
                                                     failed=1, hold=1, retested=8))

    def test_history_csv_and_counters_use_scan_days_even_across_midnight(self):
        self.enqueue("discard", count=46)
        self.store.clear_queue(self.store.queue_snapshot()[1])
        ids = self.enqueue("before", count=5)
        self.now.return_value = TOMORROW + "T00:00:00+08:00"
        ids.extend(self.enqueue("after", count=3))
        self.store.reserve("RT", 1, LIMITS, ORDER, retest_ids=ids)
        self.complete("RT")
        self.store = Store(self.root)
        first, last = self.store.history(DAY), self.store.history(DAY, 2)
        self.assertEqual((first["total"], first["cleared"], first["retested"], first["pages"]), (0, 46, 5, 2))
        self.assertEqual([r["id"] for r in last["rows"]], [1])
        self.assertTrue(all(r["retest"] is True for r in first["rows"][:5]))
        self.assertNotIn("retest", last["rows"][0])
        self.assertEqual(self.store.history(TOMORROW)["retested"], 3)
        self.assertEqual(self.store.stats(TOMORROW)["total"], 0)
        data = self.store.csv(TOMORROW)
        self.assertEqual(data, (self.root / TOMORROW / "Inspection_Report.csv").read_bytes())
        report = parse(data)
        self.assertEqual([row["状态"] for row in report], ["PASS", "HOLD", "FAIL"])
        self.assertEqual([row["结果码"] for row in report], ["0", "", "1"])
        self.assertTrue(all(row["原因"].startswith("调试复测 · ") for row in report))
        self.assertEqual(len(report[0]), 18)

    def test_upgrade_adds_retest_support_without_reclassifying_previous_batches(self):
        self.enqueue("old")
        self.store.reserve("P", 1, LIMITS, ORDER)
        original = self.complete("P")
        ids = self.enqueue("trial")
        history = self.store.history(DAY)
        csv = self.store.csv(DAY)
        with self.store._db(write=True) as db:
            db.execute("DROP TRIGGER inspected_retest")
            db.execute("DROP TABLE retest_days")
            db.execute("DROP TABLE retest_batches")
        self.store = Store(self.root, deferred=True)
        self.assertEqual(self.store.latest(), original)
        self.assertEqual(self.store.history(DAY), history)
        self.assertEqual(self.store.csv(DAY), csv)
        self.store.reserve("RT", 2, LIMITS, ORDER, retest_ids=ids)
        self.assertEqual(self.store.stats(DAY)["retested"], 8)
