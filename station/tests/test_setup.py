import json
from contextlib import chdir, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, Mock

import field


class SetupTest(TestCase):
    def setUp(self):
        self.path = Path("settings.json")
        self.template = Path(field.__file__).with_name("settings.example.json").read_bytes()
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(root))
        self.enterContext(redirect_stdout(StringIO()))
        self.path.write_bytes(self.template)
        self.driver = Mock()
        self.driver.device_paths.return_value = ["u/js320/EXAMPLE"]
        self.enterContext(patch.object(field.m1_live.js, "Driver", return_value=nullcontext(self.driver)))
        self.probe = self.enterContext(patch.object(field.m1_live, "execute", return_value=0))
        self.enterContext(patch("builtins.input",side_effect=["","OK","SAVE"]))

    def test_fresh_kit(self):
        self.assertEqual(field.setup_selector(), 0)
        self.assertEqual(self.probe.call_args.args[1:3], ("probe", []))
        self.driver.open.assert_not_called()
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved["serials"]["P6"], "EXAMPLE")
        self.assertEqual(saved["board"], "8TO1 0.1.0")
        self.assertEqual(Path("settings.initial.json").read_bytes(), self.template)
        with self.assertRaises(ValueError):
            field.setup_selector()
        self.probe.assert_called_once()

    def test_two_usb_devices_do_not_guess(self):
        self.driver.device_paths.return_value.append("u/js320/SECOND")
        with self.assertRaises(ValueError):
            field.setup_selector()
        self.assertEqual(self.path.read_bytes(), self.template)

    def test_no_settings_saved_on_wrong_board(self):
        self.probe.return_value = 1
        with self.assertRaises(ValueError):
            field.setup_selector()
        self.driver.device_paths.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.template)
