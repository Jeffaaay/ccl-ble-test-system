"""Generate real M1 report shapes from a simulated bench, then review files offline."""

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ccl import m1_followup, m1_live
from ccl.inkjet import field_packet

if __package__:
    from . import test_m1_radio_integration as fixture
else:
    import test_m1_radio_integration as fixture


class FollowupTests(TestCase):
    @classmethod
    def setUpClass(cls):
        bench = fixture.SlotSixIntegration()
        cls.addClassCleanup(bench.doCleanups)
        cls.original = bench.execute_slot([fixture.PASS]*3)[1]
        cls.eight = bench.execute_slot([fixture.PASS]*3, eight_to_one=True)[1]
        cls.initial_ng = bench.execute_slot([fixture.PASS, (fixture.POWER, fixture.MOD, fixture.payload()),
                                             fixture.PASS])[1]
        cls.retest = cls.rf_report("RF2.6")
        cls.reread = cls.rf_report("RF1.1")

    @classmethod
    def rf_report(cls, port):
        sock = fixture.FakeSocket()
        sock.captures = [fixture.PASS]*3
        cfg = dict(cls.original["config"], rf_ports={"6":port})
        with (TemporaryDirectory() as tmp, redirect_stdout(StringIO()),
              patch("socket.socket", side_effect=AssertionError("unexpected socket")),
              patch("socket.create_connection", return_value=sock),
              patch("select.select", side_effect=lambda *_: ([sock] if sock.pending else [], [], []))):
            m1_live.execute(cfg, "rf", [6], 17, Path(tmp))
            report, = Path(tmp).glob("*/report.json")
            return json.loads(report.read_text(encoding="utf8"))

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch("socket.socket", side_effect=AssertionError("unexpected socket")))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("unexpected socket")))
        self.enterContext(redirect_stdout(StringIO()))

    def check_report(self, *, first=None, retest=None, reread=None, qr=fixture.TAG, grade="OK",
                     verify="RF1.1", slot=6, cycle=17, expected="HOLD"):
        output = self.root/"out"
        before = set(output.glob("*"))
        initial = self.root/"original.json"
        raw = json.dumps(first or self.original).encode()
        initial.write_bytes(raw)
        args = ["--cycle",str(cycle),"--slot",str(slot),"--out",str(output),"--report",str(initial)]
        for name, val in (("retest",retest), ("reread",reread)):
            if val is not None:
                path = self.root/f"{name}.json"
                path.write_text(json.dumps(val), encoding="utf8")
                args += [f"--{name}-json",str(path)]
        for name, val in (("--qr",qr),("--verify-port",verify),("--grade",grade)):
            if val is not None:
                args += [name,val]
        code = m1_followup.main(args)
        folder, = set(output.glob("*")) - before
        result = json.loads((folder/"followup.json").read_text(encoding="utf8"))
        self.assertEqual((result["status"], code), (expected, int(expected != "MATCH")), result)
        self.assertEqual(initial.read_bytes(), raw)
        self.assertEqual((folder/"first.json").read_bytes(), raw)
        self.assertFalse(result["automatic_release"])
        self.assertFalse(result["print_sent"])
        self.assertTrue(result["preview_only"])
        return result

    def test_preview_alone_is_incomplete(self):
        result = self.check_report(qr=None, grade=None, verify=None)
        self.assertEqual(result["preview"], dict(tag_id=fixture.TAG, field_packet_hex=field_packet(fixture.TAG).hex(" ")))

    def test_bound_retest_and_reread(self):
        result = self.check_report(retest=self.retest, reread=self.reread, expected="MATCH")
        self.assertEqual((result["first"]["status"], result["retest"]["state"]), ("OK","RUN_PASS"))
        self.assertTrue(result["reread"]["bound"])

    def test_8to1_p6_slot6_and_wrong_board_echo(self):
        self.check_report(first=self.eight, reread=self.reread, expected="MATCH")
        wrong = deepcopy(self.eight)
        wrong["board"] = "HELLO 2EN 0.1.1"
        self.check_report(first=wrong, reread=self.reread)
        wrong = deepcopy(self.eight)
        wrong["events"][0]["status"] = "STATUS READY 1 0 6"
        self.check_report(first=wrong, reread=self.reread)

    def test_initial_ng_cannot_be_replaced_by_good_retest(self):
        result = self.check_report(first=self.initial_ng, retest=self.retest, reread=self.reread)
        self.assertEqual((result["first"]["status"], result["retest"]["status"]), ("NG", "OK"))
        self.assertIsNone(result["preview"])

    def test_independent_cmp_file_never_confirms_the_slot(self):
        result = self.check_report(reread=self.reread["events"][0]["rf"])
        self.assertFalse(result["reread"]["bound"])
        self.assertIn("仅留作对照", result["reason"])

    def test_wrong_position_code_grade_or_port(self):
        for invalid in (dict(cycle=18), dict(slot=1), dict(qr="000000000000"), dict(qr=fixture.TAG[2:]),
                        dict(qr=" "+fixture.TAG), dict(grade="NG"), dict(verify="RF1.2"),
                        dict(verify="RF2.6",reread=self.retest)):
            with self.subTest(invalid=invalid):
                result = self.check_report(**({"reread":self.reread} | invalid))
                self.assertIsNone(result["preview"])

    def test_missing_grade_qr_or_reread_is_incomplete(self):
        self.check_report(reread=self.reread, qr=None)
        self.check_report(reread=self.reread, grade=None)
        self.check_report()

    def test_binding_errors_cannot_be_overridden(self):
        for invalid in (dict(cycle=16), dict(machine=2), dict(errors=["interrupted"]),
                        dict(slots={}), dict(mode="voltage"),dict(automatic_release=True)):
            with self.subTest(invalid=invalid):
                self.check_report(reread=self.reread | invalid)
        self.check_report(retest=self.reread,reread=self.reread)
        self.check_report(retest=self.retest["events"][0]["rf"],reread=self.reread)

    def test_forged_id_and_nonzero_reliability_even_with_ok_status(self):
        for field, value in (("dpayload",fixture.payload("11a1b2c3d4e5")),("pvtime","98,0,-12,-11,-65,1")):
            reread = deepcopy(self.reread)
            reread["events"][0]["rf"]["channels"][1]["raw"][field] = value
            self.assertIsNone(self.check_report(reread=reread)["preview"])

    def test_history_voltage_failure_and_batch_duplicate_id(self):
        for invalid in (dict(history_match=True), dict(count=0), dict(serial="OTHER"), dict(pulse={})):
            first = deepcopy(self.original)
            first["slots"]["6"].update(invalid)
            self.assertIsNone(self.check_report(first=first,reread=self.reread)["preview"])
        first = deepcopy(self.original)
        first["slots"]["5"] = dict(first["slots"]["6"], slot=5)
        self.assertIsNone(self.check_report(first=first,reread=self.reread)["preview"])
