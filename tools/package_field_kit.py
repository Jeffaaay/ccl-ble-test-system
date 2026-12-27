"""Build one reproducible offline handoff from the two checked Windows releases."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "tools/field_kit"
NAME = "CCL-Field"
DEFAULTS = {"settings.json", "stations.local.json", "cmw.local.json"}
PATTERNS = {
    "Station": r"CCL-Field-(v\d+\.\d+\.\d+)-Windows-x64\.zip",
    "M1-8TO1-PA3": r"CCL-Switch-8TO1-(v\d+\.\d+\.\d+)-Quickstart-Windows\.zip",
}


def components(folder):
    lines = (folder / "SHA256SUMS").read_text("ascii").splitlines()
    entries = {}
    for line in lines:
        digest, filename = line.split()
        for role, pattern in PATTERNS.items():
            match = re.fullmatch(pattern, filename)
            if match:
                break
        if not match or role in entries:
            raise ValueError(f"Unknown or repeated kit: {filename}")
        path = folder / filename
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Checksum mismatch: {filename}")
        entries[role] = path, match[1]
    if entries.keys() != PATTERNS.keys():
        raise ValueError("Expected one application and one 8TO1 firmware")
    return entries


def build(folder=ROOT / "windows", target=ROOT / "dist" / (NAME + ".zip")):
    entries = components(folder)
    app, firmware = (entries[key][1] for key in PATTERNS)
    seen = set()

    def add(name, data):
        if ("\\" in name or ":" in name or name != str(PurePosixPath(name))
                or any(part in ("", "..", ".") for part in name.split("/"))
                or name.casefold() in seen):
            raise ValueError(f"Invalid kit path: {name}")
        seen.add(name.casefold())
        out.writestr(ZipInfo(NAME + "/" + name), data, compress_type=ZIP_DEFLATED)

    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=".partial", delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        with ZipFile(pending, "w") as out:
            guide = (GUIDE / "guide.txt").read_text("utf8").format(app=app, firmware=firmware)
            add("先看这里.txt", guide.replace("\n", "\r\n").encode("utf-8-sig"))
            application = entries["Station"][0]
            with ZipFile(application) as station:
                size = station.getinfo(application.stem + "/_internal/base_library.zip").file_size
            launcher = (GUIDE / "Start.cmd").read_text("ascii").replace("@LIB_BYTES@", str(size)).replace("\n", "\r\n")
            for name, action in (("启动测试", "web"), ("启动排查", "manual"), ("调试工具", "menu"),
                                 ("启动一号机产线", "produce"), ("启动二号机产线", "produce2"), ("打开测试数据", "data")):
                add(name + ".cmd", launcher.replace('if "%~1"=="" goto web',
                                                  f'if "%~1"=="" goto {action}').encode("ascii"))
            for role in PATTERNS:
                path, version = entries[role]
                with ZipFile(path) as src:
                    for entry in sorted(src.infolist(), key=lambda v: v.filename):
                        if entry.is_dir():
                            continue
                        name = entry.filename
                        data = src.read(entry)
                        if role == "Station":
                            if not name.startswith(path.stem + "/"):
                                raise ValueError(f"Unexpected application layout: {name}")
                            name = name[len(path.stem) + 1:]
                            if name in DEFAULTS:
                                name = "defaults/" + name
                            elif name.lower().startswith(("results/", "data/")) or name.lower().endswith(
                                    ("settings.initial.json", ".local.json", ".db", ".sqlite", ".log")):
                                raise ValueError(f"Unexpected field data: {name}")
                        elif name.endswith((".hex", ".bin", ".sha256")) and not name.startswith(f"CCL-Switch-8TO1-{version}."):
                            raise ValueError("Mixed firmware versions")
                        elif name.endswith(".bin") and f"HELLO 8TO1 {version[1:]}\n".encode() not in data:
                            raise ValueError("Wrong firmware identity")
                        add(role + "/" + name, data)
                        if role == "Station" and name == "_internal/base_library.zip":
                            with ZipFile(BytesIO(data)) as library:
                                for module in library.infolist():
                                    if module.is_dir():
                                        continue
                                    if not re.fullmatch(r"(?:\w+/)*\w+\.pyc", module.filename):
                                        raise ValueError(f"Unexpected runtime module: {module.filename}")
                                    add("Station/_internal/" + module.filename, library.read(module))
        with ZipFile(pending) as check:
            files = set(check.namelist())
            required = {"Station/CCL-Field.exe", "M1-8TO1-PA3/先看这里.txt", "Station/现场先看.txt"}
            required.update("Station/_internal/" + name for name in
                            ("base_library.zip", "encodings/__init__.pyc", "encodings/utf_8.pyc", "codecs.pyc"))
            required.update(f"M1-8TO1-PA3/{command}-8TO1.{ext}"
                            for command in ("Flash", "Test") for ext in ("cmd", "ps1"))
            for ext in ("hex", "bin"):
                image = f"CCL-Switch-8TO1-{firmware}.{ext}"
                member = f"{NAME}/M1-8TO1-PA3/{image}"
                if check.read(member + ".sha256").decode("ascii").split() != [sha256(check.read(member)).hexdigest(), image]:
                    raise ValueError(f"Invalid {ext} checksum")
            required.update("Station/defaults/" + n for n in DEFAULTS)
            if check.testzip() or not all(NAME + "/" + n in files for n in required):
                raise ValueError("Incomplete field bundle")
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return target


if __name__ == "__main__":
    kit = build()
    print(sha256(kit.read_bytes()).hexdigest(), kit)
