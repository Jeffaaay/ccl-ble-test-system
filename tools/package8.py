"""Build the standalone eight-to-one switch kit from the dedicated firmware output."""
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


TOOLS = Path(__file__).resolve().parent
FW = TOOLS.parent / "firmware/stm32-switch"
BUILD = FW / "build-8to1"
NAME = "CCL-Switch-8TO1-v0.1.0"
KIT = TOOLS.parent / "dist" / f"{NAME}-Quickstart-Windows.zip"


def bundle():
    files = {}
    for ext in ("hex", "bin"):
        name = f"{NAME}.{ext}"
        files[name] = (BUILD / name).read_bytes()
        check = name + ".sha256"
        files[check] = (BUILD / check).read_bytes()
        if files[check].decode("ascii").split() != [sha256(files[name]).hexdigest(), name]:
            raise ValueError(f"Invalid checksum for {name}")
    raw = files[NAME + ".bin"]
    for command in (b"HELLO ", b"VERSION "):
        if raw.count(command) != 1 or command + b"8TO1 0.1.0\n\0" not in raw:
            raise ValueError("Wrong firmware variant")
    for name in ("先看这里.txt", "Flash-8TO1.cmd", "Flash-8TO1.ps1", "Test-8TO1.cmd", "Test-8TO1.ps1"):
        text = (TOOLS / "flash8" / name).read_text(encoding="utf-8-sig")
        files[name] = text.replace("\n", "\r\n").encode("ascii" if name.endswith(".cmd") else "utf-8-sig")
    files["NOTICE.txt"] = (FW / "NOTICE.txt").read_bytes().replace(b"CCL 2EN ", b"CCL 8TO1 ")
    for part in ("core", "device", "hal", "kernel"):
        name = f"licenses/{part}.txt"
        files[name] = (BUILD / name).read_bytes()
    return files


def main():
    files = bundle()
    KIT.parent.mkdir(exist_ok=True)
    with ZipFile(KIT, "w") as z:
        for name, data in files.items():
            z.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    with ZipFile(KIT) as z:
        if z.testzip() or z.namelist() != list(files) or any(z.read(n) != b for n, b in files.items()):
            raise ValueError("Package verification failed")
    print(KIT, sha256(KIT.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
