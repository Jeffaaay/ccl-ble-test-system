"""Offline tests for the shipped kit and in-place upgrades, no hardware calls."""
from hashlib import sha256
import os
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
        launch()
        for name in DEFAULTS:
            self.assertEqual((station/name).read_bytes(), (station/"defaults"/name).read_bytes())
        preserved = [*DEFAULTS, "settings.initial.json", "Results/m1/batches/sample.txt",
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
