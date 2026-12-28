"""Local-only workbench start and duplicate launch checks."""
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from socket import create_server
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch

from ccl import desk


class WorkbenchStart(TestCase):
    def setUp(self):
        # The fixed port may be busy on the build machine. These tests use a free one unless they say otherwise.
        self.enterContext(patch.object(desk, "PORT", 0))

    def test_address_is_fixed_unless_another_port_is_asked_for(self):
        self.assertIn("\nPORT = 8080\n", Path(desk.__file__).read_text("utf8"))
        for args, port in (([], 8080), (["--port", "8123"], 8123), (["--port", "0"], 0)):
            with self.subTest(args=args), TemporaryDirectory() as td, \
                    patch.object(desk, "PORT", 8080), patch.object(desk.Path, "cwd", return_value=Path(td)), \
                    patch.object(desk, "Desk") as made, patch.object(desk, "show_workbench"), \
                    redirect_stdout(StringIO()):
                # On Windows the launcher writes the address into its lock file, so the stand-in needs a real one.
                made.return_value.__enter__.return_value.address = f"127.0.0.1:{port}"
                self.assertEqual(desk.launch(args + ["--no-open"], "test"), 0)
                self.assertEqual(port, made.call_args.args[2])

    def test_address_is_written_to_the_lock_file_on_every_platform(self):
        # Windows holds a lock file while the workbench runs. Stand in for it here so that this path
        # is exercised on the build machine and on Linux alike.
        @contextmanager
        def locked(base, auto, page):
            with (base / ".workbench.lock").open("a+b") as file:
                yield file

        with TemporaryDirectory() as td, patch.object(desk.Path, "cwd", return_value=Path(td)), \
                patch.object(desk, "instance", locked), patch.object(desk, "Desk") as made, \
                patch.object(desk, "show_workbench") as shown, redirect_stdout(StringIO()):
            made.return_value.__enter__.return_value.address = "127.0.0.1:8080"
            self.assertEqual(desk.launch(["--port", "8080", "--no-open"], "test"), 0)
            self.assertEqual(b" 127.0.0.1:8080", (Path(td) / ".workbench.lock").read_bytes())
            shown.assert_called_once_with("127.0.0.1:8080", False, "/field")

    def test_port_held_by_another_program_is_reported_and_nothing_starts(self):
        with create_server(("127.0.0.1", 0)) as other, TemporaryDirectory() as td, \
                patch.object(desk.Path, "cwd", return_value=Path(td)), \
                patch.object(desk.webbrowser, "open") as opening, \
                patch.object(desk.Desk, "serve_forever") as serve, redirect_stdout(StringIO()) as output:
            port = other.getsockname()[1]
            self.assertEqual(desk.launch(["--port", str(port)], "test"), 1)
            serve.assert_not_called()
            opening.assert_not_called()
            self.assertIn(f"{port} 端口已被其他程序占用", output.getvalue())
            self.assertIn(f"--port {port + 1}", output.getvalue())

    def test_second_copy_opens_the_workbench_already_running_on_the_port(self):
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            running = desk.Desk(Path(first), "0.4.23")
            Thread(target=running.serve_forever, args=(.01,), daemon=True).start()
            try:
                port = running.server_port
                self.assertEqual("0.4.23", desk.occupant(port))
                with patch.object(desk.Path, "cwd", return_value=Path(second)), \
                        patch.object(desk.webbrowser, "open", return_value=True) as opening, \
                        patch.object(desk.sys, "stdin", StringIO()), \
                        patch.object(desk.Desk, "serve_forever") as serve, redirect_stdout(StringIO()) as output:
                    self.assertEqual(desk.launch(["--port", str(port), "--home"], "0.4.24"), 0)
                    serve.assert_not_called()
                    opening.assert_called_once_with(f"http://127.0.0.1:{port}/home")
                    self.assertIn("已有一个 CCL 工作台在运行（版本 0.4.23）", output.getvalue())
                    self.assertIn("本文件夹是 0.4.24", output.getvalue())
            finally:
                running.shutdown()
                running.server_close()

    def test_other_start_errors_are_not_mistaken_for_a_busy_port(self):
        with TemporaryDirectory() as td, patch.object(desk.Path, "cwd", return_value=Path(td)), \
                patch.object(desk, "Desk", side_effect=PermissionError(13, "denied")), redirect_stdout(StringIO()):
            with self.assertRaises(PermissionError):
                desk.launch(["--port", "8080", "--no-open"], "test")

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
