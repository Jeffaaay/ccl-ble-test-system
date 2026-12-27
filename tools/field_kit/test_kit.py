"""Offline tests for the shipped kit and in-place upgrades, no hardware calls."""
from hashlib import sha256
from io import BytesIO
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from package_field_kit import build, components, DEFAULTS, ROOT


class FieldKit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = Path(cls.tmp.name) / "现场 联调"
        cls.archive = build(target=cls.base / "CCL-Field.zip")

    def test_layout(self):
        with ZipFile(self.archive) as z:
            for m in (1, 2):
                self.assertIn(f"CCL-Field/Station/_internal/ccl/m{m}_line.html", z.namelist())
                self.assertIn(f"CCL-Field/Station/docs/M{m}-WebSocket.md", z.namelist())
            for name in z.namelist():
                self.assertTrue(name.startswith("CCL-Field/"))
                if name.lower().endswith(".zip"):
                    self.assertEqual(name, "CCL-Field/Station/_internal/base_library.zip")
                self.assertNotIn("2EN", name)
                self.assertNotIn(name, {"CCL-Field/Station/" + item for item in DEFAULTS})
            for role, (path, _) in components(ROOT / "windows").items():
                with ZipFile(path) as src:
                    for name in src.namelist():
                        if name.endswith("/"):
                            continue
                        child = name.removeprefix(path.stem + "/")
                        child = "defaults/" + child if child in DEFAULTS else child
                        self.assertEqual(src.read(name), z.read(f"CCL-Field/{role}/{child}"))

    def test_each_launcher_runs_its_own_command_by_default(self):
        expected = {"启动测试": "web", "启动排查": "manual", "调试工具": "menu", "启动一号机产线": "produce",
                    "启动二号机产线": "produce2", "打开测试数据": "data"}
        commands = {"web": "desk", "manual": "desk --no-open", "menu": "", "produce": "desk --produce",
                    "produce2": "desk --produce --machine 2", "data": "data-folder"}
        with ZipFile(self.archive) as z:
            for name, action in expected.items():
                code = z.read(f"CCL-Field/{name}.cmd").decode("ascii")
                self.assertIn(f'if "%~1"=="" goto {action}\r\n', code)
                self.assertNotIn("\n", code.replace("\r\n", ""))
                command = ('".\\CCL-Field.exe" ' + commands[action]).rstrip()
                self.assertRegex(code, rf"\r\n:{action}\r\n(echo [^\r\n]*\r\n)?" + re.escape(command) + r"\r\n")

    def test_runtime_fallback_matches_embedded_library(self):
        prefix = "CCL-Field/Station/_internal/"
        with ZipFile(self.archive) as z, ZipFile(BytesIO(z.read(prefix + "base_library.zip"))) as library:
            self.assertIn("encodings/__init__.pyc", library.namelist())
            for item in library.infolist():
                if not item.is_dir():
                    self.assertEqual(z.read(prefix + item.filename), library.read(item))

    @unittest.skipUnless(os.name == "nt", "Requires Windows")
    def test_launch_with_missing_and_truncated_nested_zip(self):
        with TemporaryDirectory() as folder, ZipFile(self.archive) as z:
            name = "CCL-Field/Station/_internal/base_library.zip"
            z.extractall(folder, members=[item for item in z.namelist() if item != name])
            site = Path(folder) / "CCL-Field"
            for damaged in (False, True):
                with self.subTest(truncated=damaged):
                    if damaged:
                        (Path(folder) / name).write_bytes(z.read(name)[:4000])
                    p = subprocess.run([str(site / "启动测试.cmd"), "--self-test"], cwd=folder,
                                       capture_output=True, stdin=subprocess.DEVNULL, timeout=45)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertIn("离线自检通过".encode(), p.stdout)
                    if damaged:
                        backup, = (Path(folder) / name).parent.glob("base_library.zip.incomplete-*")
                        self.assertEqual(backup.read_bytes(), z.read(name)[:4000])

    def test_bad_input_keeps_prior_kit(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            before = sha256(self.archive.read_bytes()).digest()
            for f in (ROOT / "windows").glob("*.zip"):
                (root/f.name).write_bytes(b"partial")
            shutil.copyfile(ROOT / "windows/SHA256SUMS", root / "SHA256SUMS")
            with self.assertRaises(ValueError):
                build(root, self.archive)
            self.assertEqual(before, sha256(self.archive.read_bytes()).digest())

    @unittest.skipUnless(os.name == "nt", "Requires Windows")
    def test_launchers_report_missing_files_and_native_exit_codes(self):
        with TemporaryDirectory() as folder, ZipFile(self.archive) as archive:
            base = Path(folder)
            station = base / "Station"
            station.mkdir()
            for name, command in (("启动测试.cmd", "desk"), ("启动排查.cmd", "desk --no-open"),
                                  ("启动一号机产线.cmd", "desk --produce"),
                                  ("启动二号机产线.cmd", "desk --produce --machine 2"), ("打开测试数据.cmd", "data-folder")):
                launcher = base / name
                code = archive.read("CCL-Field/" + name).decode("ascii")
                launcher.write_bytes(code.encode("ascii"))
                def run():
                    return subprocess.run([os.environ["COMSPEC"], "/d", "/c", name], cwd=base,
                                          input=b"\r\n", capture_output=True, timeout=10)
                if not (station / "CCL-Field.exe").exists():
                    result = run()
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(b"Missing program files", result.stdout)
                    (station / "_internal").mkdir()
                    for item in [*DEFAULTS, "CCL-Field.exe", "_internal/python312.dll", "_internal/base_library.zip"]:
                        (station / item).touch()
                for error in (2, -1073741515):
                    mocked = code.replace(f'".\\CCL-Field.exe" {command}\r\n',
                                          f'"%COMSPEC%" /d /c exit /b {error}\r\n')
                    self.assertNotEqual(mocked, code)
                    launcher.write_bytes(mocked.encode("ascii"))
                    result = run()
                    self.assertEqual(result.returncode, error & 0xffffffff)
                    self.assertIn(f"exited with code {error}".encode(), result.stdout)

    @unittest.skipUnless(os.name == "nt", "Requires Windows")
    def test_overlay_preserves_station_data(self):
        site = self.base / "CCL-Field"
        station = site / "Station"
        def launch():
            with ZipFile(self.archive) as z:
                z.extractall(self.base)
            p = subprocess.run([str(site / "启动测试.cmd"), "--self-test"], cwd=self.base,
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=45)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("离线自检通过".encode(), p.stdout)
            self.assertTrue((station / "_internal/base_library.zip").is_file())
            self.assertFalse(list((station / "_internal").glob("base_library.zip.incomplete-*")))
        launch()
        for name in DEFAULTS:
            self.assertEqual((station/name).read_bytes(), (station/"defaults"/name).read_bytes())
        preserved = [*DEFAULTS, "settings.initial.json", "Results/m1/batches/sample.txt",
                     "m1-line.local.json", "m2-line.local.json", "workbench.local.json",
                     "Results/Machine1_Inspection/m1.sqlite3", "Results/Machine2_Inspection/inspection.sqlite3",
                     "data/history.sqlite", "local-ids.db", "notes.txt"]
        for name in preserved:
            f = station/name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"existing data")
        launch()
        for name in preserved:
            self.assertEqual((station/name).read_bytes(), b"existing data")
        fw = site / "M1-8TO1-PA3"
        p = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned",
                            "-File", str(fw / "Flash-8TO1.ps1"), "-CheckOnly"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(b"HELLO 8TO1", p.stdout)
