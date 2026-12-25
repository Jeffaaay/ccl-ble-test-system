"""Offline product lifecycle tests using temporary databases and daily exports."""

from concurrent.futures import ThreadPoolExecutor
import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch

from ccl.m2_store import Store


DAY = "2026-12-21"
TOMORROW = "2026-12-22"
LIMITS = dict(v_min=2.9, v_max=3.4, r_min=0, r_max=120)
ORDER = list(range(8, 0, -1))


def readings():
    results = [dict(slot=i, volts=3.10, mohm=i, status="PASS", code=0, reason="合格")
               for i in range(1, 9)]
    results[0].update(status="FAIL", code=1, mohm=200, reason="超过上限")
    results[1].update(status="HOLD", code=None, volts=None, mohm=None, reason="未测得")
    return results


def parse(data):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))


class M2Store(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "Machine2_Inspection"
        self.store = Store(self.root)
        self.path = self.root / DAY / "Inspection_Report.csv"
        clock = patch("ccl.m2_store._now", return_value=DAY + "T23:59:59.999+08:00")
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def put(self, count=8, start=1):
        return [self.store.scan(f"S{i}", f"Q{i}", f"B{i}") for i in range(start, start + count)]

    def test_fifo_crosses_midnight_without_moving_or_appending_rows(self):
        self.put(5)
        self.now.return_value = TOMORROW + "T00:00:00.100+08:00"
        self.put(5, start=6)
        self.assertEqual([r["id"] for r in self.store.pending()], list(range(1, 9)))
        self.assertEqual([r["状态"] for r in parse(self.path.read_bytes())], ["WAIT"] * 5)
        rows = self.store.reserve("T", 99, LIMITS, ORDER)
        self.assertEqual([r["slot"] for r in rows], list(range(1, 9)))
        self.assertEqual([r["id"] for r in rows], ORDER)
        self.assertEqual([r["id"] for r in self.store.pending()], [9, 10])
        self.assertEqual(self.store.history(DAY)["busy"], 5)
        self.assertEqual(self.store.history(TOMORROW)["busy"], 3)
        done = self.store.finish("T", readings()[::-1])
        first = done["rows"][0]
        self.assertEqual((first["id"], first["volts"], first["mohm"], first["code"]), (8, 3.1, 200, 1))
        self.assertEqual(first["limits"], LIMITS)
        self.assertEqual(first["cycle"], 99)
        self.assertEqual(done["rows"][1]["mohm"], None)
        self.assertEqual(done["rows"][7]["measured_at"], self.now.return_value)
        before = parse(self.path.read_bytes())
        self.assertEqual([r["扫码事件ID"] for r in before], [f"S{i}" for i in range(1, 6)])
        self.assertEqual([r["槽位"] for r in before], ["8", "7", "6", "5", "4"])
        self.assertTrue(all(r["检测时间"].startswith(TOMORROW) for r in before))
        self.assertTrue(all(r["结果码"] == "0" for r in before))
        after = parse(self.store.csv(TOMORROW))
        self.assertEqual([r["状态"] for r in after], ["PASS", "HOLD", "FAIL", "WAIT", "WAIT"])
        self.assertEqual(after[1]["内阻(mΩ)"], "")
        self.assertEqual(after[2]["结果码"], "1")
        self.assertEqual(self.store.history(DAY)["passed"], 5)
        summary = self.store.history(TOMORROW)
        self.assertEqual([summary[k] for k in ("total", "passed", "failed", "hold", "waiting")],
                         [5, 1, 1, 1, 2])

    def test_event_replay_conflict_and_irreversible_reservation(self):
        first = self.put(7)[0]
        self.assertEqual(self.store.scan("S1", "Q1", "B1"), first)
        with self.assertRaises(ValueError):
            self.store.scan("S1", "Q1", "DIFFERENT")
        with self.assertRaises(ValueError):
            self.store.reserve("T", 1, LIMITS, ORDER)
        self.assertIsNone(self.store.latest())
        self.assertEqual(self.store.waiting(), 7)
        self.put(9, start=8)
        self.store.reserve("T", 1, LIMITS, ORDER)
        restarted = Store(self.root)
        self.assertEqual(restarted.active()["state"], "BUSY")
        self.assertEqual(restarted.scan("S1", "Q1", "B1")["slot"], 8)
        self.assertEqual(restarted.waiting(), 8)
        with self.assertRaises(ValueError):
            restarted.ack("T")
        with self.assertRaises(ValueError):
            restarted.reserve("NEW", 2, LIMITS, ORDER)
        done = restarted.finish("T", readings())
        self.assertEqual(done, restarted.finish("T", readings()[::-1]))
        self.assertEqual(done, Store(self.root).active())
        with self.assertRaises(ValueError):
            restarted.reserve("NEW", 2, LIMITS, ORDER)
        altered = readings()
        altered[3]["mohm"] = 80
        with self.assertRaises(ValueError):
            restarted.finish("T", altered)
        self.assertEqual(restarted.ack("T")["state"], "ACK")
        self.assertEqual(restarted.ack("T"), restarted.latest())
        self.assertIsNone(restarted.active())
        for trigger, cycle in (("T", 2), ("NEW", 1)):
            with self.assertRaises(ValueError):
                restarted.reserve(trigger, cycle, LIMITS, ORDER)
        restarted.reserve("NEW", 2, LIMITS, ORDER)
        restarted.ack("T")
        self.assertEqual(self.store.active()["trigger_id"], "NEW")
        self.assertEqual(self.store.latest()["trigger_id"], "NEW")
        self.assertEqual(self.store.batch("T")["rows"], done["rows"])

    def test_invalid_assignments_and_partial_or_corrupt_finish_are_atomic(self):
        self.put()
        for order in (ORDER[:-1], [1] * 8, ORDER[:-1] + [True], ORDER[1:] + [9]):
            with self.assertRaises(ValueError):
                self.store.reserve("T", 2, LIMITS, order)
        self.store.reserve("T", 2, LIMITS, ORDER)
        for change in ({"slot": 7}, {"slot": True}, {"volts": None}, {"code": False}, {"code": 1},
                       {"mohm": float("nan")}, {"status": "BUSY"}):
            rows = readings()
            rows[-1].update(change)
            with self.assertRaises(ValueError):
                self.store.finish("T", rows)
        with self.assertRaises(ValueError):
            self.store.finish("T", readings()[:-1])
        with self.assertRaises(ValueError):
            self.store.finish("X", readings())
        self.assertTrue(all(row["status"] == "BUSY" and row["volts"] is None
                            for row in self.store.active()["rows"]))
        self.assertEqual(self.store.finish("T", readings())["state"], "DONE")

    def test_exact_duplicates_in_either_position_exclude_na_and_later_scans(self):
        self.put()
        self.store.reserve("FIRST", 1, LIMITS, ORDER)
        self.store.finish("FIRST", readings())
        self.store.ack("FIRST")
        for i, pair in enumerate([("B1", "a"), ("b", "Q2"), ("q2", "NA"), ("NA", "NA"),
                                  ("x", "x"), ("c", "d"), ("d", "e"), ("last", "NA")]):
            self.store.scan(f"next{i}", *pair)
        self.store.reserve("SECOND", 2, LIMITS, ORDER)
        self.store.scan("later", "last", "NA")
        self.assertEqual(self.store.duplicated("FIRST"), set())
        self.assertEqual(self.store.duplicated("SECOND"), {8, 7, 4, 3, 2})

    def test_competing_windows_cannot_double_scan_or_double_reserve(self):
        other = Store(self.root)
        barrier = Barrier(2)

        def scan(store):
            barrier.wait(timeout=10)
            return store.scan("S", "X", "Y")

        def lock(pair):
            store, i = pair
            barrier.wait(timeout=10)
            try:
                return store.reserve(str(i), i, LIMITS, ORDER)
            except ValueError:
                return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(scan, (self.store, other)))
            self.assertEqual(rows[0], rows[1])
            self.assertEqual(self.store.waiting(), 1)
            self.put(15)
            winners = list(pool.map(lock, ((self.store, 1), (other, 2))))
        self.assertEqual(sorted(map(len, winners)), [0, 8])
        self.assertEqual(self.store.waiting(), 8)
        self.assertEqual([row["id"] for row in self.store.active()["rows"]], ORDER)
        self.assertEqual(len(parse(self.path.read_bytes())), 16)

    def test_stale_csv_is_repaired_on_restart_without_repeating_work(self):
        self.put()
        initial = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("Excel")):
            self.store.reserve("T", 1, LIMITS, ORDER)
            self.store.finish("T", readings())
            self.assertIn("CSV", self.store.warning)
            self.assertEqual(self.path.read_bytes(), initial)
            self.assertEqual(parse(self.store.csv(DAY))[-1]["状态"], "FAIL")
        reopened = Store(self.root)
        self.assertFalse(reopened.warning)
        self.assertEqual(reopened.waiting(), 0)
        self.assertEqual(reopened.active()["state"], "DONE")
        self.assertEqual(parse(self.path.read_bytes())[-1]["状态"], "FAIL")
        self.assertEqual(self.path.read_bytes(), reopened.csv(DAY))

    def test_export_quotes_formulas_without_altering_original_scans(self):
        scans = [('=1+1', 'NA'), ('  +SUM(1,2)', '@abc'), ('-2', '＝4'), ('0000123', 'a,"b"')]
        for i, pair in enumerate(scans):
            self.store.scan(str(i), *pair)
        self.assertEqual([(p["qr1"], p["qr2"]) for p in self.store.pending()], scans)
        self.assertTrue(self.store.csv(DAY).startswith(b"\xef\xbb\xbf"))
        rows = parse(self.store.csv(DAY))
        self.assertEqual([(r["二维码1"], r["二维码2"]) for r in rows],
                         [("'=1+1", "NA"), ("'  +SUM(1,2)", "'@abc"), ("'-2", "'＝4"), scans[-1]])

    def test_deferred_export_restarts_from_committed_scans_after_interrupted_replace(self):
        self.store = Store(self.root, deferred=True)
        self.put(8)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(parse(self.store.csv(DAY))), 8)
        self.assertFalse(self.path.exists())
        self.store.reserve("T1", 1, LIMITS, ORDER)
        with patch.object(Path, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.store.flush()
        restored = Store(self.root, deferred=True)
        self.assertEqual(restored.active()["state"], "BUSY")
        self.assertEqual(restored.stats(DAY), dict(total=8, busy=8, waiting=0, passed=0, failed=0, hold=0))
        restored.flush()
        self.assertEqual([r["状态"] for r in parse(self.path.read_bytes())], ["BUSY"] * 8)
        restored.finish("T1", readings())
        self.assertEqual(restored.stats(DAY), dict(total=8, busy=0, waiting=0, passed=6, failed=1, hold=1))
        self.assertEqual(parse(self.path.read_bytes())[-1]["状态"], "BUSY")
        restored.flush()
        self.assertEqual(parse(self.path.read_bytes())[-1]["状态"], "FAIL")

    def test_scans_continue_during_snapshot_and_a_slow_snapshot_cannot_overwrite_a_newer_one(self):
        self.store = Store(self.root, deferred=True)
        writer = Store(self.root, deferred=True)
        self.put(2)
        for publish_again in (False, True):
            blocked, release = Event(), Event()

            def slow_disk(_):
                if not blocked.is_set():
                    blocked.set()
                    self.assertTrue(release.wait(timeout=5))

            self.store.scan(f"start{publish_again}", "A", "B")
            count = writer.waiting()
            with patch("ccl.m2_store.os.fsync", side_effect=slow_disk), ThreadPoolExecutor(max_workers=1) as pool:
                job = pool.submit(self.store.flush)
                try:
                    self.assertTrue(blocked.wait(timeout=5))
                    writer.scan(f"late{publish_again}", "C", "D")
                    if publish_again:
                        writer.flush()
                finally:
                    release.set()
                job.result()
            self.assertEqual(len(parse(self.path.read_bytes())), count + int(publish_again))
            writer.flush()
            self.assertEqual(len(parse(self.path.read_bytes())), count + 1)
            self.assertFalse(list(self.path.parent.glob("*.tmp")))

    def test_history_pages_are_local_to_the_scan_day_and_export_is_complete(self):
        self.put(53)
        page = self.store.history(DAY)
        self.assertEqual((page["total"], page["pages"], page["waiting"]), (53, 2, 53))
        self.assertEqual([p["id"] for p in page["rows"]], list(range(53, 3, -1)))
        self.assertEqual([p["id"] for p in self.store.history(DAY, 2)["rows"]], [3, 2, 1])
        self.assertEqual(len(parse(self.store.csv(DAY))), 53)
        self.assertEqual(self.store.history(TOMORROW)["rows"], [])
        self.assertEqual(parse(self.store.csv(TOMORROW)), [])
        for bad in ("../" + DAY, "2026-02-30", "20261221", None):
            with self.assertRaises(ValueError):
                self.store.csv(bad)
