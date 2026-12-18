"""Assemble the offline Windows commissioning kit. No local data, firmware sources or credentials."""
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware/stm32-switch"
BUILD = FW / "build"
IMAGE = BUILD / "CCL-Switch-A01-v0.1.0.hex"


def main():
    checksum = IMAGE.with_suffix(".hex.sha256")
    if sha256(IMAGE.read_bytes()).hexdigest() != checksum.read_text().split()[0]:
        raise ValueError("Firmware hash mismatch")
    files = [IMAGE, checksum, FW / "NOTICE.txt"]
    files += [ROOT / "tools/flash" / name for name in ("Flash-A01.cmd", "Flash-A01.ps1", "README.md", "START-HERE.html")]
    files += [BUILD / "licenses" / (name+".txt") for name in ("core","device","hal","kernel")]
    files += [ROOT / "tools/bench" / name for name in ("switch_test.py", "README.md", "test_switch_test.py", "Test-A01.cmd", "first_test.py")]
    kit = ROOT / "dist" / (IMAGE.stem + "-Quickstart-Windows.zip")
    kit.parent.mkdir(exist_ok=True)
    with ZipFile(kit,"w",ZIP_DEFLATED) as z:
        for f in files:
            path = f.parent.name + "/" + f.name if f.parent.name in ("licenses","bench") else f.name
            z.write(f, path)
    with ZipFile(kit) as z:
        if z.testzip() or len(z.namelist()) != len(files):
            raise ValueError("Invalid archive")
    print(kit, sha256(kit.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
