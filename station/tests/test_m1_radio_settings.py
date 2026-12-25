"""Run the workbench settings through the real M1 batch path with a simulated CMP180."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ccl import desk, m1_live
from test_cmp180_live import FakeSocket, MISS, PASS
from test_desk import example


class RadioSettings(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        example(self.root)
        self.cfg = desk.read(self.root, desk.M1)
        self.cfg.update(cmp_ip="192.0.2.1", switch_ip="192.0.2.2", board=m1_live.EIGHT_TO_ONE,
                        serials={"P6": "ALPHA"})
        self.cfg["rf_ports"]["1"] = "RF1.1"
        self.cfg["attenuation_db"]["1"] = 12
        self.settings_path = self.root / desk.M1
        self.settings_path.write_bytes(desk.encode(self.cfg))

    def run_identify(self, captures):
        panel = desk.build_panel(self.root, "identify")
        instrument = FakeSocket()
        instrument.captures = list(captures)
        with (patch("socket.create_connection", return_value=instrument),
              patch("socket.socket", side_effect=AssertionError("unexpected network")),
              patch("select.select", side_effect=lambda seq, *_: ([s for s in seq if s.pending], [], [])),
              redirect_stdout(StringIO())):
            code = m1_live.execute(panel.cfg, "rf", [1], 1, panel.root)
        self.assertEqual(code, 0)
        report = json.loads(next(panel.root.glob("*/report.json")).read_text(encoding="utf8"))
        return instrument.commands, report["events"][0]["rf"]

    def test_identify_sends_its_own_defaults_and_records_confirmations(self):
        commands, rf = self.run_identify([MISS, PASS, PASS])
        expected = dict(port="RF1.1", threshold=-32, enpower=0, attenuation_db=0, trigger_s=1.0)
        self.assertEqual(rf["requested"], expected)
        self.assertEqual(rf["readback"], expected)
        self.assertEqual(rf["trigger_retries"], 0)
        self.assertEqual([c["attempts"] for c in rf["channels"]], [1, 1, 1])
        self.assertEqual(commands.count("*CLS;*RST"), 1)
        for cmd in ("TRIGger:BLUetooth:MEAS:MEValuation:THReshold -32",
                    "TRIGger:BLUetooth:MEAS:MEValuation:TOUT 1",
                    "CONFigure:BLUetooth:MEAS:RFSettings:EATTenuation 0",
                    "CONFigure:BLUetooth:MEAS:RFSettings:ENPower 0"):
            self.assertIn(cmd, commands)
            self.assertIn(cmd.split()[0] + "?", commands)
        self.assertEqual(desk.read(self.root, desk.M1)["attenuation_db"]["1"], 12)

    def test_legacy_file_preserves_explicit_values_and_separates_modes(self):
        for key in ("identify_rx", "identify_trigger_s", "manual_trigger_retries"):
            self.cfg.pop(key)
        self.settings_path.write_bytes(desk.encode(self.cfg))
        with desk.Desk(self.root, "test") as server:
            settings = server.settings()
        self.assertEqual((settings["identify_rx"]["threshold"], settings["identify_trigger_s"]), (-32, 1))
        self.assertEqual(settings["m1"]["manual_trigger_retries"], 1)
        radio = desk.fields(self.cfg, desk.RADIO)
        radio.update(rx=dict(threshold=-27, enpower=-3), trigger_s=.75)
        changes = desk.files(self.root, "identify", radio)
        self.settings_path.write_bytes(desk.encode(changes[desk.M1]))
        _, rf = self.run_identify([PASS] * 3)
        self.assertEqual(rf["readback"], dict(port="RF1.1", threshold=-27, enpower=-3, trigger_s=.75, attenuation_db=0))
        formal = desk.build_panel(self.root, "combined")
        self.assertEqual((formal.cfg["rx"]["threshold"], formal.cfg["trigger_s"]), (-20, .4))
        self.assertEqual(formal.cfg["attenuation_db"]["1"], 12)

    def test_identify_routing_is_isolated_from_other_m1_modes(self):
        options = dict(release=False, split=True, rx_only=False)
        fixed = dict(release=False, split=False, rx_only=True)
        radio = desk.fields(self.cfg, desk.RADIO)
        panel, _ = desk.stage(self.root, self.root, "identify", dict(radio, identify_routing=options))
        self.assertEqual(panel.cfg["identify_routing"], fixed)
        self.assertEqual(panel.recipe["identify_routing"], fixed)
        board = desk.fields(self.cfg, desk.BOARD)
        radio["attenuation_db"] = self.cfg["attenuation_db"]
        for mode, values in (("rf", radio), ("combined", radio | board), ("voltage", board)):
            with self.subTest(mode=mode):
                other, _ = desk.stage(self.root, self.root, mode, values)
                self.assertNotIn("identify_routing", other.cfg)
                self.assertNotIn("identify_routing", other.recipe)
                with self.assertRaises(ValueError):
                    desk.files(self.root, mode, dict(values, identify_routing=options))
        self.assertEqual(desk.build_panel(self.root, "identify").cfg["identify_routing"], fixed)

    def test_manual_retry_control_validates_before_instrument_use(self):
        fields = desk.fields(self.cfg, desk.RADIO | desk.BOARD | {"attenuation_db"})
        for n in (0, 1, 2):
            panel, changes = desk.stage(self.root, self.root, "combined", dict(fields, manual_trigger_retries=n))
            self.assertEqual(changes[desk.M1]["manual_trigger_retries"], n)
            self.assertEqual(panel.recipe["manual_trigger_retries"], n)
        for n in (None, -1, 3, .5, True, "1"):
            with self.subTest(n=n), self.assertRaisesRegex(ValueError, "重试次数"):
                desk.stage(self.root, self.root, "combined", dict(fields, manual_trigger_retries=n))
