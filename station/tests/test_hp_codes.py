from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from ccl.hp_codes import supplement
from ccl.m23_live import main
from ccl.model import read_profile
from ccl.station import Station


SCAN = b"".join(f"{10 if ch == 3 else 4:+.5E},{3+ch/100:+.5E},{ch:02d}\r\n".encode()
                for ch in reversed(range(1, 9)))


def codes(slots, count=2):
    return {"cycle": 51, "cells_per_slot": count, "slots": slots}


class CellTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.tcp = self.enterContext(patch("ccl.m23_live.socket.create_connection"))
        self.sock = self.tcp.return_value.__enter__.return_value
        self.batch = self.root / "batch"

    def run_batch(self, payload=None, raw=SCAN, limits=True, stop=None):
        args = ["hp", "--cycle", "51", "--channels", "3,2,1,4,5,6,7,8", "--empty", "2,4,5,6,7,8"]
        if payload is not None:
            path = self.root / "codes.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            args += ["--qr-file", str(path)]
        if limits:
            args += ["--voltage", "2.8", "3.3", "--resistance-lt", "10"]
        if raw is None:
            args += ["--host", "192.0.2.1", "--port", "502", "--confirm-scpi", "--set-bus"]
        else:
            source = self.root / "hp.raw"
            source.write_bytes(raw)
            args += ["--replay", str(source)]
        self.exit = main(args, stop=stop, folder=self.batch)
        self.preview = json.loads((self.batch / "handoff.json").read_text(encoding="utf-8"))
        return json.loads((self.batch / "report.json").read_text(encoding="utf-8"))

    def test_slot_binding_ignores_physical_channel_and_wire_order(self):
        report = self.run_batch(codes({"3": "Q3", "1": ["Q1"]}, 1))
        first, empty, third = report["slots"][:3]
        self.assertEqual(self.exit, 0)
        self.assertEqual((first["code"], first["values"]["channel"], first["status"]), ("Q1", 3, "NG"))
        self.assertEqual((third["code"], third["values"]["channel"], third["status"]), ("Q3", 1, "OK"))
        self.assertNotIn("cells", empty["values"])
        self.assertEqual(self.preview["active_mask"], 5)
        self.assertEqual(self.preview["would_mark"], [1])
        self.assertEqual(self.preview["label_preview"][0]["code"], "Q1")
        self.assertEqual(report["cells_per_slot"], 1)
        self.tcp.assert_not_called()

    def test_invalid_code_batch_rejected_before_trigger(self):
        for i, payload in enumerate((
            {"cycle": 52, "slots": {}}, codes({"2": ["A", "B"]}), codes({"03": ["A", "B"]}),
            codes({"1": ["A"]}), codes({"1": ["A", 0]}), codes({"1": [" A", "B"]}),
            codes({}, True), codes({}, 3), codes({"1": "AB"}),
        )):
            with self.subTest(payload=payload):
                self.batch = self.root / str(i)
                report = self.run_batch(payload, raw=None)
                self.assertTrue(report["errors"])
                self.assertEqual(self.preview["hold_mask"], 5)
                self.tcp.assert_not_called()

    def test_duplicate_codes_hold_all_affected_slots_only(self):
        for i, (values, mask) in enumerate((
            ({"1": ["A", "B"], "3": ["B", "C"]}, 5),
            ({"1": ["A", "A"], "3": ["B", "C"]}, 1),
            ({"1": ["A", "B"], "3": ["C", "B"]}, 5),
        )):
            with self.subTest(slots=values):
                self.batch = self.root / str(i)
                report = self.run_batch(codes(values))
                self.assertEqual(report["electrical_preview"]["would_mark"], [1])
                self.assertEqual((self.preview["hold_mask"], self.preview["would_mark"]), (mask, []))
                self.assertEqual(report["slots"][0]["values"]["electrical"], "NG")
                self.assertEqual(self.exit, 1)

    def test_supplement_preserves_raw_results_and_supports_multiple_steps(self):
        initial = self.run_batch({"cycle": 51, "slots": {"1": ["A", ""]}})
        self.assertEqual(initial["electrical_preview"]["ng_mask"], 1)
        self.assertEqual(self.preview["hold_mask"], 5)
        originals = {p: p.read_bytes() for p in self.batch.iterdir()}
        first = supplement(self.batch, codes({"1": ["A", "B"], "3": ["C", ""]}))
        self.assertEqual([p["status"] for p in first["slots"][:3]], ["NG", "HOLD", "HOLD"])
        second = supplement(self.batch, codes({"3": ["", "D"]}))
        self.assertEqual(second["slots"][2]["values"]["cells"], ["C", "D"])
        self.assertEqual(second["slots"][2]["status"], "OK")
        self.assertEqual(second["slots"][0]["code"], "A")
        self.assertEqual(second["electrical_preview"], initial["electrical_preview"])
        self.assertEqual(len(second["supplements"]), 2)
        self.assertEqual(json.loads((self.batch / "supplement.json").read_text(encoding="utf-8")), second)
        self.assertTrue(all(p.read_bytes() == raw for p, raw in originals.items()))
        self.tcp.assert_not_called()

    def test_reject_overwrite_repeated_code_wrong_cycle_and_empty_slot_atomically(self):
        self.run_batch(codes({"1": "Q1"}, 1))
        for payload in (codes({"3": "Q3", "1": "OTHER"}, 1), codes({"1": "Q1"}, 1),
                        codes({"3": "Q1"}, 1), codes({"2": "Q2"}, 1), codes({"3": ["X", "Y"]}),
                        {"cycle": 52, "slots": {"3": "Q3"}}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                supplement(self.batch, payload)
            self.assertFalse((self.batch / "supplement.json").exists())
        added = supplement(self.batch, {"cycle": 51, "slots": {"3": "Q3"}})
        self.assertEqual(added["slots"][2]["code"], "Q3")

    def test_two_requests_do_not_lose_each_others_codes(self):
        self.run_batch(codes({}, 1))
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(supplement, self.batch, codes({str(s): f"Q{s}"}, 1)) for s in (1, 3)]
            for future in futures:
                future.result()
        final = json.loads((self.batch / "supplement.json").read_text(encoding="utf-8"))
        self.assertEqual([final["slots"][i]["code"] for i in (0, 2)], ["Q1", "Q3"])

    def test_supplement_does_not_convert_bad_measurements_to_pass(self):
        self.run_batch(limits=False)
        final = supplement(self.batch, codes({"3": "Q3"}, 1))
        self.assertEqual(final["slots"][2]["status"], "HOLD")
        self.batch = self.root / "incomplete"
        self.run_batch(raw=SCAN[:-1])
        with self.assertRaises(ValueError):
            supplement(self.batch, codes({"3": "Q3"}, 1))

    def test_stop_during_read_preserves_raw_bytes_without_retriggering(self):
        stop = Event()

        replies = iter([TimeoutError, b"Hopetech,3561,V4.2.1\n", b"RV\n", b"BUS\n", b"BUS\n", TimeoutError])
        def receive(_):
            if self.sock.sendall.call_count < 6:
                item = next(replies)
                if item is TimeoutError:
                    raise TimeoutError
                return item
            stop.set()
            return SCAN[:25]

        self.sock.recv.side_effect = receive
        report = self.run_batch(codes({}), raw=None, stop=stop)
        self.assertEqual([call.args[0] for call in self.sock.sendall.call_args_list].count(b"TRG\n"), 1)
        self.assertEqual(self.preview["hold_mask"], 5)
        self.assertEqual((self.batch / "hp.raw").read_bytes(), SCAN[:25])
        self.assertTrue(report["errors"])

    def test_simulated_one_cell_mode_preserves_missing_slot_and_lookup(self):
        cfg = read_profile()
        cfg["station2"]["cells_per_slot"] = 1
        station = Station(self.root, 2, cfg)
        report = station.simulate(51, mask=0x45, scenario="mixed")
        self.assertEqual(report["result"]["hold"], 0x40)
        self.assertEqual(report["result"]["ng"], 4)
        self.assertEqual([row["slot"] for row in report["slots"]], [1, 3, 7])
        first = report["slots"][0]
        self.assertEqual(first["values"]["cells"], [first["code"]])
        self.assertEqual(station.history(first["code"])[0]["cycle"], 51)
