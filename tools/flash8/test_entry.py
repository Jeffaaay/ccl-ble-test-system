"""Test the field launcher on Windows without allowing access to CubeProgrammer."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


WINDOWS = Path(__file__).resolve().parents[2] / "windows"
ENTRY = "Flash-M1-8TO1-PA3"
ZIP = "CCL-Switch-8TO1-v0.1.0-Quickstart-Windows.zip"


@unittest.skipUnless(os.name == "nt", "Windows PowerShell and cmd required")
class EntryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "M1 八选一"
        self.folder.mkdir()
        for name in (ENTRY + ".cmd", ENTRY + ".ps1", ZIP):
            shutil.copyfile(WINDOWS / name, self.folder / name)

    def run_entry(self, *args):
        env = dict(os.environ, TEMP=str(self.folder), TMP=str(self.folder),
                   CCL_CUBEPROGRAMMER_CLI=str(self.folder / "missing" / "STM32_Programmer_CLI.exe"))
        return subprocess.run([str(self.folder / (ENTRY + ".cmd")), *args], env=env,
                              input=b"", capture_output=True, timeout=20)

    def test_default_and_explicit_check_are_offline(self):
        for args in ((), ("-CheckOnly",)):
            result = self.run_entry(*args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(b"HELLO 8TO1 0.1.0", result.stdout)

    def test_missing_or_changed_zip_never_falls_back(self):
        archive = self.folder / ZIP
        archive.rename(self.folder / "older.zip")
        self.assertNotEqual(self.run_entry().returncode, 0)
        archive.write_bytes(b"not this release")
        self.assertNotEqual(self.run_entry().returncode, 0)
        self.assertFalse(list(self.folder.glob("CCL-M1-8TO1-*")))

    def test_conflicting_modes_and_piped_flash_rejected(self):
        for args in (("-Flash", "-CheckOnly"), ("-Wrong",), ("-Flash",)):
            self.assertNotEqual(self.run_entry(*args).returncode, 0)
        self.assertFalse(list(self.folder.glob("CCL-M1-8TO1-*")))
