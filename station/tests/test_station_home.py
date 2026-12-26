import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ccl import station_home as sh


def program(root, *, used=False):
    """A program folder as unpacked from the kit, optionally with settings and records written on this PC."""
    folder = Path(root) / "kit" / "Station"
    (folder / "_internal").mkdir(parents=True)
    (folder / "defaults").mkdir()
    (folder / "CCL-Field.exe").write_bytes(b"exe")
    for name in sh.DEFAULTS:
        (folder / "defaults" / name).write_text('{"default": true}', encoding="utf8")
    if used:
        (folder / "settings.json").write_text('{"cmp_ip": "192.0.2.81"}', encoding="utf8")
        (folder / "stations.local.json").write_bytes((folder / "defaults" / "stations.local.json").read_bytes())
        (folder / "m1-line.local.json").write_text('{"port": 8766}', encoding="utf8")
        (folder / "Results" / "Machine1_Inspection").mkdir(parents=True)
        (folder / "Results" / "Machine1_Inspection" / "m1.sqlite3").write_bytes(b"records")
        (folder / ".workbench.lock").write_bytes(b" 127.0.0.1:5000")
    return folder


class StationHome(unittest.TestCase):
    def enter(self, folder, home, **kwargs):
        said, went = [], []
        result = sh.enter(folder, environ=kwargs.pop("environ", {}), default=home, report=said.append,
                          chdir=went.append, in_use=kwargs.pop("in_use", lambda _: False), **kwargs)
        return result, said, went

    def test_new_pc_uses_the_fixed_folder_with_default_settings(self):
        with TemporaryDirectory() as root:
            folder, home = program(root), Path(root) / "CCL-Data" / "Station"
            result, said, went = self.enter(folder, home)
            self.assertEqual(result, home.resolve())
            self.assertEqual(went, [home.resolve()])
            for name in sh.DEFAULTS:
                self.assertEqual((home / name).read_text("utf8"), '{"default": true}')
            self.assertIn(str(home.resolve()), (folder / sh.NOTE).read_text("utf-8-sig"))
            self.assertFalse(any("复制" in line for line in said))

    def test_first_start_copies_this_pcs_data_and_leaves_the_program_folder_untouched(self):
        with TemporaryDirectory() as root:
            folder, home = program(root, used=True), Path(root) / "CCL-Data" / "Station"
            before = {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
            result, said, _ = self.enter(folder, home)
            self.assertEqual(result, home.resolve())
            self.assertEqual((home / "settings.json").read_text("utf8"), '{"cmp_ip": "192.0.2.81"}')
            self.assertEqual((home / "m1-line.local.json").read_text("utf8"), '{"port": 8766}')
            self.assertEqual((home / "Results/Machine1_Inspection/m1.sqlite3").read_bytes(), b"records")
            # A settings file that still equals the shipped default is not "data": it comes from defaults again.
            self.assertEqual((home / "stations.local.json").read_text("utf8"), '{"default": true}')
            for name in ("CCL-Field.exe", "_internal", "defaults", ".workbench.lock"):
                self.assertFalse((home / name).exists(), name)
            after = {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
            self.assertEqual({k: v for k, v in after.items() if k.name != sh.NOTE}, before)
            self.assertTrue(any("复制" in line for line in said))
            self.assertFalse(list(home.parent.glob("*.partial-*")))

    def test_a_second_copy_of_the_program_finds_the_same_data(self):
        with TemporaryDirectory() as root:
            home = Path(root) / "CCL-Data" / "Station"
            self.enter(program(root, used=True), home)
            (home / "Results/Machine1_Inspection/m1.sqlite3").write_bytes(b"newer records")
            other = program(Path(root) / "elsewhere")
            result, said, _ = self.enter(other, home)
            self.assertEqual(result, home.resolve())
            self.assertEqual((home / "Results/Machine1_Inspection/m1.sqlite3").read_bytes(), b"newer records")
            self.assertEqual((home / "settings.json").read_text("utf8"), '{"cmp_ip": "192.0.2.81"}')
            self.assertFalse(any("复制" in line for line in said))

    def test_other_data_in_a_program_folder_is_reported_and_left_alone(self):
        with TemporaryDirectory() as root:
            home = Path(root) / "CCL-Data" / "Station"
            self.enter(program(root), home)
            (home / "settings.json").write_text('{"cmp_ip": "192.0.2.81"}', encoding="utf8")
            other = program(Path(root) / "old", used=True)
            (other / "settings.json").write_text('{"cmp_ip": "10.0.0.9"}', encoding="utf8")
            result, said, _ = self.enter(other, home)
            self.assertEqual(result, home.resolve())
            self.assertTrue(any("另有一份" in line for line in said))
            self.assertEqual((home / "settings.json").read_text("utf8"), '{"cmp_ip": "192.0.2.81"}')
            self.assertEqual((other / "settings.json").read_text("utf8"), '{"cmp_ip": "10.0.0.9"}')
            _, said, _ = self.enter(other, home)
            self.assertFalse(any("另有一份" in line for line in said))

    def test_marker_keeps_everything_next_to_the_program(self):
        with TemporaryDirectory() as root:
            folder, home = program(root, used=True), Path(root) / "CCL-Data" / "Station"
            (folder / sh.MARKER).touch()
            result, _, went = self.enter(folder, home)
            self.assertEqual(result, folder.resolve())
            self.assertEqual(went, [folder.resolve()])
            self.assertFalse(home.exists())
            self.assertFalse((folder / sh.NOTE).exists())

    def test_environment_variable_names_the_folder(self):
        with TemporaryDirectory() as root:
            folder, named = program(root), Path(root) / "D" / "ccl"
            result, _, _ = self.enter(folder, Path(root) / "unused", environ={sh.ENV: str(named)})
            self.assertEqual(result, named.resolve())
            with self.assertRaises(ValueError):
                self.enter(folder, Path(root) / "unused", environ={sh.ENV: "relative/path"})

    def test_running_old_workbench_blocks_the_copy(self):
        with TemporaryDirectory() as root:
            folder, home = program(root, used=True), Path(root) / "CCL-Data" / "Station"
            with self.assertRaises(ValueError):
                self.enter(folder, home, in_use=lambda _: True)
            self.assertFalse(home.exists())

    def test_failed_copy_falls_back_to_the_program_folder_and_leaves_no_partial_folder(self):
        with TemporaryDirectory() as root:
            folder, blocker = program(root, used=True), Path(root) / "file"
            blocker.write_bytes(b"not a folder")
            result, said, went = self.enter(folder, blocker / "Station")
            self.assertEqual(result, folder.resolve())
            self.assertEqual(went, [folder.resolve()])
            self.assertTrue(any("仍使用程序所在文件夹" in line for line in said))
            self.assertEqual((folder / "settings.json").read_text("utf8"), '{"cmp_ip": "192.0.2.81"}')

    def test_production_cannot_fall_back_to_a_different_store(self):
        with TemporaryDirectory() as root:
            folder, blocker = program(root, used=True), Path(root) / "file"
            blocker.write_bytes(b"not a folder")
            with self.assertRaisesRegex(ValueError, "自动生产"):
                self.enter(folder, blocker / "Station", require_home=True)

    def test_interrupted_copy_is_never_taken_for_the_data(self):
        with TemporaryDirectory() as root:
            folder, home = program(root, used=True), Path(root) / "CCL-Data" / "Station"
            original = sh.shutil.copytree

            def fail(*args, **kwargs):
                original(*args, **kwargs)
                raise OSError("disk full")
            sh.shutil.copytree = fail
            try:
                result, _, _ = self.enter(folder, home)
            finally:
                sh.shutil.copytree = original
            self.assertEqual(result, folder.resolve())
            self.assertFalse(home.exists())
            self.assertFalse(list(home.parent.glob("*.partial-*")))

    def test_only_stateful_commands_change_folder(self):
        for argv, expected in (([], True), (["desk"], True), (["desk", "--produce"], True), (["data-folder"], True),
                               (["--self-test"], False), (["m1", "--help"], False), (["followup", "--report", "x"], False)):
            self.assertEqual(sh.applies(argv), expected, argv)

    def test_show_opens_the_records_folder(self):
        with TemporaryDirectory() as root:
            opened, said = [], []
            sh.show(root, launch=opened.append, report=said.append)
            self.assertEqual(opened, [str(Path(root))])
            (Path(root) / "Results").mkdir()
            sh.show(root, launch=opened.append, report=said.append)
            self.assertEqual(opened[-1], str(Path(root) / "Results"))


if __name__ == "__main__":
    unittest.main()
