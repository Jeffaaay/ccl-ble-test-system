"""Local-only workbench start and duplicate launch checks."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from ccl import desk


class WorkbenchStart(TestCase):
    def test_unavailable_browser_still_prints_url_and_serves(self):
        for failure in (False, OSError("no browser"), ValueError("bad BROWSER")):
            with self.subTest(failure=failure), TemporaryDirectory() as td, \
                    patch.object(desk.Path, "cwd", return_value=Path(td)), \
                    patch.object(desk.webbrowser, "open", side_effect=[failure]) as opening, \
                    patch.object(desk.Desk, "serve_forever", autospec=True) as serve, \
                    redirect_stdout(StringIO()) as output:
                self.assertEqual(desk.launch([], "test"), 0)
                serve.assert_called_once()
                address = serve.call_args.args[0].address
                opening.assert_called_once_with(f"http://{address}/field")
                self.assertIn(f"http://{address}/field", output.getvalue())
                self.assertIn("未能自动打开", output.getvalue())

    def test_manual_launch_shows_address_without_browser(self):
        with TemporaryDirectory() as td, patch.object(desk.Path, "cwd", return_value=Path(td)), \
                patch.object(desk.webbrowser, "open") as opening, \
                patch.object(desk.Desk, "serve_forever", autospec=True) as serve, \
                redirect_stdout(StringIO()) as output:
            self.assertEqual(desk.launch(["--no-open"], "test"), 0)
            opening.assert_not_called()
            serve.assert_called_once()
            self.assertIn("http://" + serve.call_args.args[0].address + "/field", output.getvalue())

    @skipUnless(os.name == "nt", "Windows workbench directory lock")
    def test_duplicate_points_to_existing_station_and_does_not_serve_again(self):
        with TemporaryDirectory() as td, patch.object(desk.Path, "cwd", return_value=Path(td)), \
                desk.instance(Path(td), False) as lock, patch.object(desk.Desk, "serve_forever") as serve, \
                patch.object(desk.webbrowser, "open", return_value=False) as opening, \
                patch.object(desk.sys, "stdin", StringIO()), redirect_stdout(StringIO()) as output:
            lock.write(b" 127.0.0.1:57890")
            lock.flush()
            self.assertEqual(desk.launch([], "test"), 0)
            url = "http://127.0.0.1:57890/field"
            self.assertIn(url, output.getvalue())
            self.assertIn("已有工作台", output.getvalue())
            with self.assertRaisesRegex(ValueError, "127.0.0.1:57890/field"):
                desk.launch(["--no-open"], "test")
            serve.assert_not_called()
            opening.assert_called_once_with(url)
