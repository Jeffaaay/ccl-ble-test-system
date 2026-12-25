"""Only the confirmed waiting queue may be cleared, preserving the original product history."""

import csv
from datetime import date, timedelta
import io
import json
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from ccl import m2_line
import test_m2_line as paired


class ClearQueue(TestCase):
    setUp = paired.PairedLine.setUp
    serve = paired.PairedLine.serve
    get = paired.PairedLine.get
    action = paired.PairedLine.action
    endpoints = paired.PairedLine.endpoints
    feed = paired.PairedLine.feed
    ask = paired.PairedLine.ask

    def scan(self, i, status=200):
        return self.action("scan", status, scan_id=f"q{i}", qr1=f"L{i}", qr2=f"R{i}")

    def clear(self, status=200, **changes):
        fields = dict(queue_version=self.state["queue_version"])
        return self.action("clear_queue", status, **(fields | changes))

    def export(self, day):
        raw = self.get("export?day=" + day)
        return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline="")))

    def test_empty_or_unconfirmed_or_stale_requests_never_clear_products(self):
        self.clear(400)
        for i in range(8):
            self.scan(i)
        previous = self.state
        self.scan(8)
        self.assertEqual(previous["pending"], self.state["pending"])
        self.assertNotEqual(previous["queue_version"], self.state["queue_version"])
        for changes in (dict(confirmed=False), dict(stamp="stale"), dict(queue_version=None),
                        dict(queue_version=previous["queue_version"])):
            with self.subTest(changes=changes):
                self.clear(400, **changes)
                state = self.get("state")
                self.assertEqual(state["waiting"], 9)
                self.assertEqual(state["pending"], previous["pending"])
        self.action("clear_queue", 400)
        self.assertEqual(self.get("state")["waiting"], 9)
        old_version = self.state["queue_version"]
        self.clear()
        self.assertEqual(self.state["waiting"], 0)
        self.clear(400)
        for i in range(9, 18):
            self.scan(i)
        self.assertEqual(self.state["waiting"], 9)
        self.clear(400, queue_version=old_version)
        self.assertEqual(self.get("state")["pending"][0]["scan_id"], "q9")
        self.assertFalse(self.hp.commands)

    def test_all_waiting_products_preserved_across_history_pages_restart_and_csv(self):
        for i in range(53):
            self.desk.line.store.scan(f"q{i}", f"L{i}", f"R{i}")
        self.state = self.get("state")
        day = self.state["today"]
        self.assertEqual(len(self.state["pending"]), 8)
        self.assertEqual(self.state["waiting"], 53)
        self.clear()
        self.assertEqual(self.state["pending"], [])
        self.assertEqual(self.state["waiting"], 0)
        self.assertEqual(self.state["stats"]["total"], 0)
        self.assertEqual(self.state["stats"]["cleared"], 53)
        self.assertEqual(self.state["stats"]["hold"], 0)
        self.desk.shutdown()
        self.desk.server_close()
        self.desk = self.serve(paired.desk.Desk(self.root, "test"))
        self.state = self.get("state")
        self.assertEqual(self.state["waiting"], 0)
        self.assertEqual(self.state["stats"]["cleared"], 53)
        first = self.get(f"history?day={day}&page=1")
        self.assertGreater(first["pages"], 1)
        rows = list(first["rows"])
        for page in range(2, first["pages"] + 1):
            rows.extend(self.get(f"history?day={day}&page={page}")["rows"])
        self.assertEqual([r["scan_id"] for r in rows], [f"q{i}" for i in reversed(range(53))])
        self.assertTrue(all(r["status"] == "CLEARED" and r["code"] is None and r["slot"] is None
                            and r["volts"] is None and r["mohm"] is None for r in rows))
        exported = self.export(day)
        self.assertEqual(len(exported), 53)
        self.assertEqual([(r["二维码1"], r["二维码2"]) for r in exported],
                         [(f"L{i}", f"R{i}") for i in range(53)])
        self.assertTrue(all(r["状态"] == "CLEARED" and r["结果码"] == "" for r in exported))
        report = self.root / "Results" / "Machine2_Inspection" / day / "Inspection_Report.csv"
        self.assertEqual(report.read_bytes(), self.get("export?day=" + day))
        self.scan(0, 400)
        self.assertEqual(self.get("state")["waiting"], 0)
        self.action("scan", scan_id="fresh", qr1="L0", qr2="R0")
        self.assertEqual(self.state["waiting"], 1)
        self.assertEqual(self.state["pending"][0]["scan_id"], "fresh")
        self.assertEqual(self.state["stats"]["total"], 1)
        self.assertEqual(self.state["stats"]["cleared"], 53)
        self.assertFalse(self.hp.commands)

    def test_clear_updates_each_original_scan_day(self):
        today = self.state["today"]
        yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
        with patch("ccl.m2_store._now", return_value=yesterday + "T23:59:59.000+08:00"):
            self.scan(1)
            self.scan(2)
        self.scan(3)
        self.assertEqual(self.state["waiting"], 3)
        self.clear()
        self.assertEqual(self.state["waiting"], 0)
        self.assertEqual(self.state["stats"]["cleared"], 1)
        for day, count in ((yesterday, 2), (today, 1)):
            history = self.get(f"history?day={day}")
            self.assertEqual(len(history["rows"]), count)
            self.assertTrue(all(r["status"] == "CLEARED" for r in history["rows"]))
            self.assertEqual([r["状态"] for r in self.export(day)], ["CLEARED"] * count)

    def test_busy_blocks_clear_then_auto_completed_batch_keeps_measured_rows(self):
        scanner, plc = self.endpoints()
        self.feed(scanner, 1, 12)
        self.state = self.get("state")
        self.assertEqual(self.state["waiting"], 11)
        self.clear(400)
        self.action("arm")
        self.clear(400)
        entered, release = Event(), Event()
        measure = m2_line.measure

        def delayed(*args, **kwargs):
            entered.set()
            release.wait(5)
            return measure(*args, **kwargs)

        request = dict(trigger_id="batch-1", trigger=1)
        with patch.object(m2_line, "measure", side_effect=delayed):
            plc.send(json.dumps(request))
            try:
                self.assertTrue(entered.wait(2))
                self.state = self.get("state")
                self.assertTrue(self.state["busy"])
                self.assertEqual(self.state["waiting"], 3)
                self.clear(400)
            finally:
                release.set()
            result = json.loads(plc.recv(timeout=6))
        self.assertEqual(result["results"], [1, 0, 0, 0, 0, 0, 0, 1])
        self.action("close")
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.state["latest"]["state"], "ACK")
        self.assertEqual(self.get("state")["waiting"], 3)
        _, plc = self.endpoints()
        self.assertEqual(self.ask(plc, **request)["state"], "ACK")
        self.action("close")
        measured = self.state["latest"]
        day = self.state["today"]
        before = self.export(day)
        self.clear()
        self.assertEqual(self.state["latest"], measured)
        self.assertEqual(self.state["waiting"], 0)
        stats = self.state["stats"]
        self.assertEqual([stats[k] for k in ("total", "passed", "failed", "hold", "cleared")], [8, 6, 2, 0, 3])
        after = self.export(day)
        self.assertEqual(after[:8], before[:8])
        self.assertEqual([r["状态"] for r in after[8:]], ["CLEARED"] * 3)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)
