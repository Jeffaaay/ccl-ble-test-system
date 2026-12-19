import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event

from ccl.model import read_profile
from ccl.plc import Frame, Kind
from ccl.simulator import SimBench
from ccl.station import Station


START = Frame(Kind.START, 2, 42, 0x45)
BUSY = replace(START, kind=Kind.BUSY)
RESULT = Frame(Kind.RESULT, 2, 42, 0x45, ng=0x04, hold=0x40, mark=0x04)
ACK = replace(RESULT, kind=Kind.ACK)
DONE = replace(RESULT, kind=Kind.DONE)
ERROR = Frame(Kind.ERROR, 2, 42)


class StationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.station = Station(self.root, 2)

    def test_heartbeat_and_invalid_requests_have_no_effect(self):
        ping = Frame(Kind.HEARTBEAT, 2, 42)
        self.assertEqual(self.station.receive(ping), ping)
        for request in (BUSY, RESULT, ACK, DONE, ERROR):
            with self.subTest(kind=request.kind):
                self.assertEqual(self.station.receive(request), ERROR)
        self.assertEqual(self.station.receive(replace(START, machine=1)), Frame(Kind.ERROR, 1, 42))
        self.assertEqual(self.station.receive(START, "unknown"), ERROR)
        self.assertFalse(self.station.work(42))
        self.assertEqual(self.station.history(), [])
        with self.assertRaises(ValueError):
            self.station.report(42)

    def test_m1_historical_dual_meter_rows_remain_readable(self):
        station = Station(self.root, 1)
        profile = read_profile()
        profile["station1"]["js_serials"] = ["old-A", "old-B"]
        historical = {"slots": [{"slot": 5, "status": "OK", "values": {"serial": "old-B"}}],
                      "events": ["第 1 轮 · 5"]}
        with station.db(True) as db:
            db.execute("INSERT INTO runs(cycle,mask,state,scenario,profile,report) VALUES(?,?,?,?,?,?)",
                       (1, 16, "DONE", "normal", json.dumps(profile), json.dumps(historical)))
        reopened = Station(self.root, 1)
        self.assertEqual(reopened.report(1)["slots"], historical["slots"])
        self.assertEqual(reopened.report(1)["profile"], profile)
        current = reopened.simulate(2, mask=0x11)
        self.assertEqual([row["values"]["step"] for row in current["slots"]], [1, 2])
        self.assertEqual(len({row["values"]["serial"] for row in current["slots"]}), 1)

    def test_m1_old_queued_recipe_cannot_silently_change_binding(self):
        profile = read_profile()
        profile["station1"]["js_serials"] = ["old-A", "old-B"]
        Station(self.root, 1, profile).receive(Frame(Kind.START, 1, 1, 0x11))
        resumed = Station(self.root, 1).simulate(1, mask=0x11)
        self.assertEqual(resumed["result"]["hold"], 0x11)
        self.assertEqual(resumed["print_orders"], [])

    def test_poll_and_ack_replay_across_restarts(self):
        self.assertEqual(self.station.receive(START, "mixed"), BUSY)
        reopened = Station(self.root, 2)
        self.assertEqual(reopened.receive(START, "normal"), BUSY)
        self.assertTrue(reopened.work(42))
        pending = reopened.report(42)
        self.assertEqual(pending["scenario"], "mixed")
        self.assertEqual(pending["state"], "RESULT")
        reconnected = Station(self.root, 2)
        self.assertEqual(reconnected.receive(START), RESULT)
        self.assertFalse(reconnected.work(42))
        self.assertEqual(reconnected.receive(ACK), DONE)
        restarted = Station(self.root, 2)
        self.assertEqual(restarted.receive(ACK), DONE)
        self.assertEqual(restarted.receive(START), RESULT)
        self.assertFalse(restarted.work(42))
        final = restarted.report(42)
        self.assertEqual(final["slots"], pending["slots"])
        self.assertEqual(final["result"], pending["result"])
        self.assertEqual([e["state"] for e in final["transitions"]],
                         ["QUEUED", "RUNNING", "RESULT", "DONE"])
        self.assertEqual(len(restarted.history()), 1)

    def test_conflicting_mask_and_early_or_modified_ack(self):
        changed = replace(START, mask=0xC5)
        self.assertEqual(self.station.receive(START, "mixed"), BUSY)
        self.assertEqual(self.station.receive(changed), ERROR)
        self.assertEqual(self.station.receive(ACK), ERROR)
        self.assertEqual(self.station.report(42)["state"], "QUEUED")
        self.station.work(42)
        for invalid in (
            changed, replace(ACK, mask=0xC5), replace(ACK, ng=0x05),
            replace(ACK, hold=0), replace(ACK, mark=0),
        ):
            with self.subTest(frame=invalid):
                self.assertEqual(self.station.receive(invalid), ERROR)
                self.assertEqual(self.station.report(42)["state"], "RESULT")
        self.assertEqual(self.station.receive(ACK), DONE)
        self.assertEqual(self.station.receive(changed), ERROR)
        self.assertEqual(self.station.receive(replace(ACK, hold=0)), ERROR)
        self.assertEqual(self.station.receive(START), RESULT)

    def test_no_preemption_or_cycle_rollback(self):
        later = replace(START, cycle=44)
        self.station.receive(START, "mixed")
        self.assertEqual(self.station.receive(later), Frame(Kind.ERROR, 2, 44))
        self.station.work(42)
        self.assertEqual(self.station.receive(later), Frame(Kind.ERROR, 2, 44))
        self.station.receive(ACK)
        self.assertEqual(self.station.receive(later), replace(later, kind=Kind.BUSY))
        self.assertEqual(self.station.receive(ACK), DONE)
        self.assertEqual(self.station.report(44)["state"], "QUEUED")
        self.station.simulate(44, START.mask)
        self.assertEqual(self.station.receive(replace(START, cycle=43)), Frame(Kind.ERROR, 2, 43))
        self.assertEqual([r["cycle"] for r in self.station.history()], [44, 42])

    def test_competing_starts_only_one_claims_the_cycle(self):
        barrier = Barrier(2)

        def submit(mask):
            station = Station(self.root, 2)
            barrier.wait(timeout=5)
            return station.receive(replace(START, mask=mask))

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(submit, [1, 128]))
        self.assertCountEqual([f.kind for f in replies], [Kind.BUSY, Kind.ERROR])
        accepted = next(f for f in replies if f.kind == Kind.BUSY)
        self.assertEqual(self.station.report(42)["mask"], accepted.mask)
        self.assertEqual(len(self.station.report(42)["transitions"]), 1)

    def test_second_worker_cannot_repeat_in_flight_measurement(self):
        entered, release = Event(), Event()
        scans = []

        class PausedBench(SimBench):
            def scan_battery(self, slots):
                scans.append(slots)
                entered.set()
                if not release.wait(timeout=10):
                    raise AssertionError("test did not release simulated instrument")
                return super().scan_battery(slots)

        peer = Station(self.root, 2)
        self.station.receive(START, "mixed")
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(self.station.work, 42, PausedBench)
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(peer.receive(START), BUSY)
                self.assertEqual(peer.receive(replace(START, mask=0)), ERROR)
                self.assertEqual(peer.receive(ACK), ERROR)
                self.assertEqual(peer.receive(replace(START, cycle=43)), Frame(Kind.ERROR, 2, 43))
                self.assertFalse(peer.work(42, PausedBench))
            finally:
                release.set()
            self.assertTrue(work.result(timeout=5))
        self.assertEqual(scans, [[1, 3, 7]])
        self.assertEqual(peer.receive(START), RESULT)

    def test_interrupt_after_simulated_print_needs_explicit_isolation(self):
        sent = []

        class PowerLoss(BaseException):
            pass

        class InterruptedBench(SimBench):
            def send_field(self, slot, packet):
                sent.append(slot)
                raise PowerLoss

        req = Frame(Kind.START, 1, 11, 0x81)
        first = Station(self.root, 1)
        first.receive(req)
        with self.assertRaises(ValueError):
            first.isolate(11)
        with self.assertRaises(PowerLoss):
            first.work(11, InterruptedBench)
        restarted = Station(self.root, 1)
        self.assertEqual(restarted.report(11)["state"], "RUNNING")
        pending = restarted.report(11)["print_orders"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "PENDING")
        self.assertEqual(restarted.history(pending[0]["code"])[0]["cycle"], 11)
        self.assertEqual(restarted.receive(req), replace(req, kind=Kind.BUSY))
        self.assertFalse(restarted.work(11, InterruptedBench))
        self.assertEqual(restarted.receive(replace(req, cycle=12)), Frame(Kind.ERROR, 1, 12))
        restarted.isolate(11)
        held = Frame(Kind.RESULT, 1, 11, 0x81, hold=0x81)
        self.assertEqual(restarted.receive(req), held)
        with self.assertRaises(ValueError):
            restarted.isolate(11)
        self.assertEqual(restarted.receive(replace(held, kind=Kind.ACK)), replace(held, kind=Kind.DONE))
        self.assertEqual(Station(self.root, 1).receive(req), held)
        self.assertEqual(sent, [1])

    def test_verify_timeout_does_not_allow_reprinting_under_a_new_cycle(self):
        attempts = []

        class MissingVerification(SimBench):
            def tag(self, slot):
                return f"0123456789a{slot}"

            def send_field(self, slot, packet):
                attempts.append(slot)
                return super().send_field(slot, packet)

            def verify(self, slot):
                raise TimeoutError

        for cycle in (1, 2):
            station = Station(self.root, 1)
            req = Frame(Kind.START, 1, cycle, 1)
            station.receive(req)
            station.work(cycle, MissingVerification)
            result = station.receive(req)
            self.assertEqual(result.hold, 1)
            station.receive(replace(result, kind=Kind.ACK))
        self.assertEqual(attempts, [1])
        first = station.report(1)
        self.assertEqual(first["print_orders"][0]["state"], "RECEIVED")
        self.assertEqual(first["slots"][0]["values"]["print_state"], "已接收")
        self.assertEqual(len(station.history("0123456789a1")), 2)

    def test_saved_recipe_and_cell_lookup_survive_restart(self):
        cfg = read_profile()
        cfg["recipe"] = "frozen-for-42"
        Station(self.root, 2, cfg).receive(START)
        cfg["recipe"] = "next"
        cfg["limits"]["resistance_lt_ohm"] = 1
        reopened = Station(self.root, 2, cfg)
        report = reopened.simulate(42, START.mask)
        self.assertEqual(report["profile"]["recipe"], "frozen-for-42")
        self.assertEqual(report["result"]["ng"], 0)
        second_code = report["slots"][0]["values"]["cells"][1]
        self.assertEqual([r["cycle"] for r in self.station.history(second_code)], [42])
        self.assertEqual(reopened.simulate(43, 1)["result"]["ng"], 1)

    def test_duplicate_cell_across_restarts_holds_only_matching_slot(self):
        first = self.station.simulate(42, 1)
        previous = first["slots"][0]["values"]["cells"][1]

        class ReusedCellBench(SimBench):
            def read_cells(self, slot):
                a, b = super().read_cells(slot)
                return (previous if slot == 8 else a), b

        restarted = Station(self.root, 2)
        req = Frame(Kind.START, 2, 43, 0x82)
        restarted.receive(req)
        restarted.work(43, ReusedCellBench)
        self.assertEqual(restarted.receive(req), Frame(Kind.RESULT, 2, 43, 0x82, hold=0x80))
        self.assertEqual([r["cycle"] for r in restarted.history(previous)], [43, 42])

    def test_empty_cycles_and_independent_machines(self):
        for machine in (1, 2, 3):
            with self.subTest(machine=machine):
                report = Station(self.root, machine).simulate(1, mask=0)
                self.assertEqual(report["slots"], [])
                self.assertEqual(report["machine"], machine)
                self.assertEqual(report["state"], "DONE")
                self.assertEqual([report["result"][k] for k in ("mask", "ng", "hold", "mark")],
                                 [0, 0, 0, 0])

    def test_instrument_io_failure_persists_hold_for_occupied_slots(self):
        def unavailable(*args):
            raise OSError("instrument unavailable")

        self.station.receive(START)
        self.assertTrue(self.station.work(42, unavailable))
        reopened = Station(self.root, 2)
        self.assertEqual(reopened.receive(START), Frame(Kind.RESULT, 2, 42, 0x45, hold=0x45))
        self.assertFalse(reopened.work(42))
        self.assertEqual([p["slot"] for p in reopened.report(42)["slots"]], [1, 3, 7])
