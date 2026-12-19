"""Assemble the offline Windows commissioning kit. No local data, firmware sources or credentials."""
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware/stm32-switch"
BUILD = FW / "build"
IMAGE = BUILD / "CCL-Switch-2EN-PA3-PA8-v0.1.1.hex"


def main():
    checksum = IMAGE.with_suffix(".hex.sha256")
    digest = sha256(IMAGE.read_bytes()).hexdigest()
    if checksum.read_text(encoding="ascii").split() != [digest, IMAGE.name]:
        raise ValueError("Firmware name or hash mismatch")
    files = [IMAGE, checksum, FW / "NOTICE.txt"]
    files += [ROOT / "tools/flash" / name for name in ("Flash-2EN.cmd", "Flash-2EN.ps1", "README.md", "START-HERE.html")]
    files += [BUILD / "licenses" / (name+".txt") for name in ("core","device","hal","kernel")]
    files += [ROOT / "tools/bench" / name for name in ("switch_test.py", "README.md", "test_switch_test.py", "Test-2EN.cmd", "first_test.py")]
    kit = ROOT / "dist" / (IMAGE.stem + "-Quickstart-Windows.zip")
    kit.parent.mkdir(exist_ok=True)
    with ZipFile(kit,"w",ZIP_DEFLATED) as z:
        for f in files:
            path = f.parent.name + "/" + f.name if f.parent.name in ("licenses","bench") else f.name
            z.write(f, path)
    with ZipFile(kit) as z:
        if z.testzip() or len(z.namelist()) != len(files) or sha256(z.read(IMAGE.name)).hexdigest() != digest:
            raise ValueError("Invalid archive")
    print(kit, sha256(kit.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
