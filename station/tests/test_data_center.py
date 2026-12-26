"""The read-only data page queries, against temporary record files written by the real stores."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ccl import data_center as dc, m1_store, m2_store
import test_m1_store as one
import test_m2_store as two

DAY = one.DAY
FOLDER = "M1-31-combined-0123456789ab"


class Reply:
    """What a request handler needs for data_center.get: the path, the server and a place for the answer."""

    def __init__(self, results, path):
        self.path, self.sent, self.headers, self.body = path, None, [], b""
        self.server = type("Server", (), dict(results=results, mode="combined", version="t",
                                                panel=type("Panel", (), dict(token="k"))()))()
        self.wfile = type("Out", (), dict(write=lambda _, data: setattr(self, "body", data)))()

    def reply(self, payload, code=200, html=False):
        self.sent = (code, payload)

    def page(self, name):
        self.sent = (200, "page:" + name)

    def send_response(self, code):
        self.sent = (code, None)

    def send_header(self, key, value):
        self.headers.append((key, value))

    def end_headers(self):
        pass


class DataCenter(TestCase):
    def setUp(self):
        self.results = Path(self.enterContext(TemporaryDirectory())) / "Results"
        self.enterContext(patch("ccl.m1_store._now", return_value=DAY + "T10:00:00.000+08:00"))
        self.enterContext(patch("ccl.m2_store._now", return_value=DAY + "T10:00:00.000+08:00"))

    def machine1(self):
        store = m1_store.Store(self.results / "Machine1_Inspection")
        store.begin("A", 31, dict(one.CONFIG))
        store.finish("A", one.measurements(), FOLDER, 2250.5)
        store.ack("A", one.CODES)
        store.begin("B", 32, dict(one.CONFIG))
        rows = one.measurements()
        for row in rows:
            row["tag_id"] = row["tag_id"].replace("aa00", "bb11")
        store.finish("B", rows, "M1-folder", 2100)
        store.ack("B", one.CODES)
        return store

    def machine2(self):
        store = m2_store.Store(self.results / "Machine2_Inspection")
        for i in range(1, 9):
            store.scan(f"S{i}", f"QR-A-{i:03d}", f"QR-B-{i:03d}")
        store.reserve("T", 99, two.LIMITS, two.ORDER)
        store.finish("T", two.readings())
        return store

    def test_nothing_is_created_or_changed_by_looking(self):
        self.assertTrue(dc.m1_records(self.results, day=DAY)["missing"])
        self.assertTrue(dc.m2_records(self.results, day=DAY)["missing"])
        self.assertEqual(dc.overview(self.results)["machines"][0]["exists"], False)
        self.assertFalse(self.results.exists())
        self.machine1().flush()
        path = dc.database(self.results, 1)
        before = sha256(path.read_bytes()).hexdigest()
        dc.overview(self.results)
        dc.m1_records(self.results, day=DAY)
        dc.m1_records(self.results, tag="cc03")
        dc.export(self.results, 1, DAY)
        self.assertEqual(sha256(path.read_bytes()).hexdigest(), before)

    def test_machine_1_by_day_batch_and_tag(self):
        store = self.machine1()
        day = dc.m1_records(self.results, day=DAY)
        self.assertEqual((len(day["rows"]), day["total"], day["passed"], day["failed"], day["pages"]), (16, 16, 14, 2, 1))
        self.assertEqual([r["cycle"] for r in day["rows"]], [32] * 8 + [31] * 8)
        self.assertEqual(day["rows"], [dict(r, folder=f, elapsed_ms=e) for r, f, e in
                                       zip(store.history(DAY)["rows"], ["M1-folder"] * 8 + [FOLDER] * 8, [2100] * 8 + [2250.5] * 8)])
        batch = dc.m1_records(self.results, cycle=31)
        self.assertEqual([(r["slot"], r["tag_id"], r["status"]) for r in batch["rows"]][:2],
                         [(1, "aa00bb00cc01", "PASS"), (2, "aa00bb00cc02", "FAIL")])
        self.assertEqual(batch["rows"][1]["reason"], "电压越限")
        self.assertEqual(dc.m1_records(self.results, cycle=77)["rows"], [])
        found = dc.m1_records(self.results, tag="aa00bb00cc03")
        self.assertEqual([(r["cycle"], r["slot"]) for r in found["rows"]], [(31, 3)])
        self.assertEqual(len(dc.m1_records(self.results, tag="cc03")["rows"]), 2)
        self.assertEqual(dc.m1_records(self.results, tag="ffff")["rows"], [])
        self.assertEqual(dc.m1_records(self.results, day="2026-01-01")["rows"], [])

    def test_export_equals_the_workbench_export(self):
        first, second = self.machine1(), self.machine2()
        self.assertEqual(dc.export(self.results, 1, DAY), first.csv(DAY))
        self.assertEqual(dc.export(self.results, 2, DAY), second.csv(DAY))
        with self.assertRaises(ValueError):
            dc.export(self.results.parent / "empty", 1, DAY)

    def test_machine_2_by_day_and_qr(self):
        store = self.machine2()
        day = dc.m2_records(self.results, day=DAY)
        self.assertEqual(day["rows"], store.history(DAY)["rows"])
        self.assertEqual(len(day["rows"]), 8)
        found = dc.m2_records(self.results, qr="QR-B-003")
        self.assertEqual([(r["qr1"], r["qr2"]) for r in found["rows"]], [("QR-A-003", "QR-B-003")])
        self.assertEqual(len(dc.m2_records(self.results, qr="QR-A")["rows"]), 8)
        self.assertEqual(dc.m2_records(self.results, qr="nothing")["rows"], [])

    def test_overview_lists_days_and_today(self):
        self.machine1()
        self.machine2()
        with patch("ccl.data_center.date") as today:
            today.today.return_value.isoformat.return_value = DAY
            today.fromisoformat = __import__("datetime").date.fromisoformat
            info = dc.overview(self.results)
        m1, m2 = info["machines"]
        self.assertEqual((m1["exists"], m1["today"]["total"], m1["days"]), (True, 16, [dict(day=DAY, passed=14, failed=2, hold=0)]))
        self.assertEqual((m2["exists"], m2["today"]["total"], m2["days"][0]["day"]), (True, 8, DAY))
        self.assertEqual(m1["database"], str(self.results / "Machine1_Inspection" / "m1.sqlite3"))
        self.assertEqual(m1["raw"], str(self.results / "m1"))

    def test_waveform_only_from_a_batch_folder_this_program_wrote(self):
        self.machine1()
        folder = self.results / "m1" / FOLDER
        folder.mkdir(parents=True)
        (folder / "slot-2-ALPHA.svg").write_bytes(b"<svg>2</svg>")
        (folder / "report.json").write_bytes(b"{}")
        self.assertEqual(dc.waveform(self.results, 31, 2), b"<svg>2</svg>")
        self.assertIsNone(dc.waveform(self.results, 31, 3))
        (self.results / "m1" / "M1-folder").mkdir()
        (self.results / "m1" / "M1-folder" / "slot-2-ALPHA.svg").write_bytes(b"<svg>other</svg>")
        self.assertIsNone(dc.waveform(self.results, 32, 2))
        self.assertIsNone(dc.waveform(self.results, 99, 2))
        self.assertEqual(dc.batch_folder(self.results, 31), folder)

    def test_open_folder_accepts_known_folders_only(self):
        self.machine1()
        (self.results / "m1" / FOLDER).mkdir(parents=True)
        desk, opened = type("Desk", (), dict(results=self.results))(), []
        self.assertEqual(dc.open_folder(desk, dict(target="results"), opened.append),
                         dict(ok=True, path=str(self.results), opened=True))
        self.assertEqual(dc.open_folder(desk, dict(target="batch", cycle=31), opened.append)["path"], str(self.results / "m1" / FOLDER))
        self.assertEqual(opened, [str(self.results), str(self.results / "m1" / FOLDER)])
        for bad in (dict(target="../x"), dict(target="m2"), dict(target="batch", cycle=32), dict(target="batch", cycle="31"), {}):
            with self.assertRaises(ValueError):
                dc.open_folder(desk, bad, opened.append)
        self.assertEqual(len(opened), 2)

        def refuse(path):
            raise OSError("no file manager")
        self.assertIs(dc.open_folder(desk, dict(target="m1"), refuse)["opened"], False)

    def test_http_routes(self):
        self.machine1()

        def ask(path):
            handler = Reply(self.results, path)
            dc.get(handler)
            return handler
        self.assertEqual(ask("/data").sent, (200, "page:data"))
        info = ask("/data/overview").sent[1]
        self.assertEqual((info["token"], info["machine"], info["line"]), ("k", 1, "/m1"))
        self.assertEqual(len(ask(f"/data/m1?day={DAY}").sent[1]["rows"]), 16)
        self.assertEqual(len(ask("/data/m1?cycle=31").sent[1]["rows"]), 8)
        self.assertEqual(len(ask("/data/m1?tag=AA:00:BB:00:CC:03").sent[1]["rows"]), 1)
        for bad in ("/data/m1", f"/data/m1?day={DAY}&cycle=31", "/data/m1?day=2026-13-40", "/data/m1?cycle=0", "/data/m1?tag=zz",
                    "/data/m1?tag=abc", f"/data/m1?day={DAY}&page=0", "/data/m2?qr=ab", "/data/wave?cycle=31&slot=9",
                    "/data/export?machine=3&day=" + DAY, "/data/overview?x=1", f"/data/m1?day={DAY}&day={DAY}"):
            self.assertEqual(ask(bad).sent[0], 400, bad)
        self.assertEqual(ask("/data/wave?cycle=31&slot=2").sent[0], 404)
        self.assertEqual(ask("/data/unknown").sent[0], 404)
        csv = ask("/data/export?machine=1&day=" + DAY)
        self.assertEqual((csv.sent[0], csv.body), (200, dc.export(self.results, 1, DAY)))
        self.assertIn(("Content-Disposition", f'attachment; filename="Inspection_Report-M1-{DAY}.csv"'), csv.headers)
