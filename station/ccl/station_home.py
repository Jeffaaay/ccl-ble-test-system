"""Where this PC keeps its settings and records.

Up to v0.4.20 the packaged program kept them in its own folder. A newer copy unpacked into another
folder then started without the saved settings, the duplicate-ID store and the history.

From v0.4.21 the packaged program keeps them in one fixed folder (C:\\CCL-Data\\Station) that every
copy on this PC uses. The first start copies what the program folder holds; nothing there is moved
or deleted. Two ways keep the old behaviour: an empty file named data-here.txt next to the program,
or the environment variable CCL_HOME naming another folder.

Running from source is not affected: this module is only entered by the packaged program.
"""

import os
from pathlib import Path
import shutil

DEFAULT_HOME = Path("C:/CCL-Data/Station")
ENV = "CCL_HOME"
MARKER = "data-here.txt"
NOTE = "本机数据位置.txt"
DEFAULTS = ("settings.json", "stations.local.json", "cmw.local.json")
# Shipped with the program. Everything else in the program folder belongs to this PC.
PROGRAM = {"ccl-field.exe", "_internal", "licenses", "docs", "defaults", "config", "现场先看.txt", "技术说明.txt",
           MARKER, NOTE.casefold()}
# Entries that keep their state in the station folder. Other subcommands leave the caller's folder alone.
STATEFUL = {"desk", "ui", "history", "panel", "data-folder"}


def choose(program, environ=None, default=None):
    """The folder to work in, and why: 'env', 'here' (kept next to the program) or 'fixed'."""
    program = Path(program)
    default = DEFAULT_HOME if default is None else default
    environ = os.environ if environ is None else environ
    named = (environ.get(ENV) or "").strip()
    if named:
        home = Path(named)
        if not home.is_absolute():
            raise ValueError(f"环境变量 {ENV} 须为完整路径")
        return home, "env"
    if (program / MARKER).exists():
        return program, "here"
    return Path(default), "fixed"


def local_entries(program):
    """Settings and records in the program folder that were written on this PC."""
    program = Path(program)
    found = []
    for path in sorted(program.iterdir()):
        name = path.name.casefold()
        if name in PROGRAM or name.startswith((".workbench.lock", ".setup-")):
            continue
        if path.is_file() and path.name in DEFAULTS:
            shipped = program / "defaults" / path.name
            if shipped.is_file() and shipped.read_bytes() == path.read_bytes():
                continue
        found.append(path)
    return found


def _in_use(program):
    """True when a workbench started from the program folder still holds its lock (Windows only)."""
    lock = Path(program) / ".workbench.lock"
    if os.name != "nt" or not lock.exists():
        return False
    import msvcrt
    try:
        with lock.open("r+b") as file:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        return False
    except OSError:
        return True


def _copy(entries, home, report):
    """Copy into a new folder beside the target and rename it into place, so a partial copy is never used."""
    partial = home.with_name(home.name + f".partial-{os.getpid()}")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    try:
        for path in entries:
            report(f"  复制 {path.name}")
            if path.is_dir():
                shutil.copytree(path, partial / path.name)
            else:
                shutil.copy2(path, partial / path.name)
        os.replace(partial, home)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def enter(program, *, environ=None, default=None, report=print, in_use=_in_use, chdir=os.chdir, require_home=False):
    """Select the station folder, bring existing data over once, and work there. Returns the folder.

    Production startup must not switch to a different database on a storage error.
    """
    program = Path(program).resolve()
    home, why = choose(program, environ, default)
    if why != "here":
        try:
            home = _prepare(program, home, report, in_use)
        except ValueError:
            raise
        except OSError as exc:
            if require_home:
                raise ValueError(f"无法使用数据位置 {home}，已阻止自动生产。请核对原记录和磁盘权限。{exc}") from exc
            report(f"未能使用数据位置 {home}（{exc}）。本次仍使用程序所在文件夹，数据未改动。")
            home = program
    for name in DEFAULTS:
        target, shipped = home / name, program / "defaults" / name
        if not target.exists() and shipped.is_file():
            shutil.copyfile(shipped, target)
    chdir(home)
    if home != program:
        report(f"本机数据位置  {home}")
        _note(program, home)
    return home


def _note(program, home):
    """Leave a pointer in the program folder, so nobody edits the unused files there by mistake."""
    text = (f"本机的设置和测试记录保存在 {home}\r\n"
            "程序从那里读写。本文件夹里的 settings.json 等文件是出厂默认值或升级前的备份，程序不再使用。\r\n"
            "如需把设置和记录留在本文件夹，在 CCL-Field.exe 旁新建空文件 data-here.txt。\r\n")
    try:
        path = program / NOTE
        if not path.is_file() or path.read_text(encoding="utf-8-sig") != text.replace("\r\n", "\n"):
            path.write_text(text, encoding="utf-8-sig", newline="")
    except (OSError, UnicodeError):
        pass


def _prepare(program, home, report, in_use):
    if home.exists():
        if not home.is_dir():
            raise OSError("同名文件已存在")
        if not (program / NOTE).exists() and local_entries(program):
            # Never merged: two sets of records cannot be combined safely. Say so and keep both.
            report("注意：程序所在文件夹里另有一份设置或记录，未使用也未改动。本机数据以固定位置为准。")
        return home.resolve()
    entries = local_entries(program)
    if not entries:
        home.mkdir(parents=True)
        return home.resolve()
    if in_use(program):
        raise ValueError("原工作台仍在运行。请先在原工作台点「退出」，再启动新版，数据才能完整复制")
    report(f"首次使用固定数据位置，正在把本机设置和记录复制到 {home}。只需一次，原文件保留不动。")
    home.parent.mkdir(parents=True, exist_ok=True)
    _copy(entries, home, report)
    return home.resolve()


def applies(argv):
    """Whether this command line keeps its state in the station folder."""
    return not argv or argv[0] in STATEFUL


def show(folder, launch=None, report=print):
    """Open the records folder (or the station folder while no record exists) in the file manager."""
    folder = Path(folder)
    target = folder / "Results" if (folder / "Results").is_dir() else folder
    report(f"测试数据位置  {target}")
    launch = launch or getattr(os, "startfile", None)
    if launch is not None:
        try:
            launch(str(target))
        except OSError as exc:
            report(f"未能打开文件夹，请手动打开上面的路径。{exc}")
    return 0
