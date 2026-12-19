"""Build a Cortex-M3 image with the Arm GNU Toolchain. No IDE or Python packages needed."""
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile
from shutil import copyfileobj
import argparse
import hashlib
import os
import subprocess

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
DEPS = Path(".deps")
TARGETS = {
    "2EN": (Path("build"), "CCL-Switch-2EN-PA3-PA8-v0.1.1", "2EN 0.1.1", []),
    "8TO1": (Path("build-8to1"), "CCL-Switch-8TO1-v0.1.0", "8TO1 0.1.0", ["-DCCL_BOARD_8TO1"]),
}
LOCK = {
    "device": ("STMicroelectronics/cmsis-device-f1", "v4.3.5", "0561e49540ca8b951b1bec7e9039ccfa056b8c76fc341df586eae3e4b25f28f4"),
    "hal": ("STMicroelectronics/stm32f1xx-hal-driver", "v1.1.10", "76fe7723907f429e5518ab4a3b40c89a10b065504eb6f20b0f6a5cebe741d3da"),
    "kernel": ("FreeRTOS/FreeRTOS-Kernel", "V11.2.0", "faeabe1e7443208d83232870a6072ec72982ddd219a8dfa74eda8c1eadb97819"),
    "core": ("ARM-software/CMSIS_5", "5.9.0", "3d4bfaf8783c633149510d098630a9d2f273dc090ea5e807103cc9b7acbb6708"),
}


def get(name, output):
    repo, tag, digest = LOCK[name]
    src = DEPS / (name + ".zip")
    if not src.exists():
        print("Fetching", repo, tag, flush=True)
        part = src.with_suffix(".part")
        with urlopen(f"https://codeload.github.com/{repo}/zip/refs/tags/{tag}", timeout=150) as response, part.open("wb") as out:
            copyfileobj(response, out)
        if hashlib.sha256(part.read_bytes()).hexdigest() != digest:
            raise ValueError(f"{name} download hash mismatch")
        part.replace(src)
    if hashlib.sha256(src.read_bytes()).hexdigest() != digest:
        raise ValueError(f"{src} hash mismatch")
    with ZipFile(src) as z:
        folder = z.namelist()[0].split("/")[0]
        for f in z.namelist():
            rel = f[len(folder)+1:]
            if rel.lower() in ("license.txt", "license.md"):
                (output / "licenses" / (name + ".txt")).write_bytes(z.read(f))
            if name == "core" and not rel.startswith("CMSIS/Core/Include/"):
                continue
            if name == "kernel" and rel.startswith("portable/") and not rel.startswith("portable/GCC/ARM_CM3/"):
                continue
            if not f.endswith("/"):
                z.extract(f, DEPS)
    return DEPS / folder


def run(*args):
    subprocess.run([str(a) for a in args], check=True)


def build(board):
    output, name, identity, flags = TARGETS[board]
    (output / "licenses").mkdir(parents=True, exist_ok=True)
    DEPS.mkdir(exist_ok=True)
    dev, hal, kernel, core = [get(n, output) for n in LOCK]
    port = kernel / "portable/GCC/ARM_CM3"
    src = dev / "Source/Templates"
    dirs = [Path("include"), dev/"Include", core/"CMSIS/Core/Include", hal/"Inc", kernel/"include", port]
    vendor = [src/"gcc/startup_stm32f103xb.s", src/"system_stm32f1xx.c", hal/"Src/stm32f1xx_hal_gpio.c",
              kernel/"tasks.c", kernel/"list.c", kernel/"queue.c", port/"port.c"]
    app = sorted(Path("src").glob("*.c"))
    arch = ["-mcpu=cortex-m3", "-mthumb", "-mfloat-abi=soft"]
    common = [*arch, "-DSTM32F103xB", "-DUSE_HAL_DRIVER", "-Os", "-g3", "-ffunction-sections", "-fdata-sections",
              "-fstack-usage", "-fno-common", "-ffile-prefix-map=" + str(ROOT) + "=.", *["-I"+str(d) for d in dirs]]
    objects = []
    for f in vendor + app:
        obj = output / (f.stem + ".o")
        options = [*flags, "-std=c11", "-Wall", "-Wextra", "-Werror"] if f in app else []
        run("arm-none-eabi-gcc", *common, *options, "-c", f, "-o", obj)
        objects.append(obj)
    elf = output / (name + ".elf")
    run("arm-none-eabi-gcc", *arch, "-nostartfiles", "--specs=nano.specs", "--specs=nosys.specs",
        "-T", "f103c8.ld", f"-Wl,--gc-sections,--print-memory-usage,-Map={output}/image.map", *objects, "-o", elf)
    run("arm-none-eabi-size", elf)
    for ext, fmt in [("hex", "ihex"), ("bin", "binary")]:
        target = elf.with_suffix("." + ext)
        run("arm-none-eabi-objcopy", "-O", fmt, elf, target)
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
        target.with_suffix("." + ext + ".sha256").write_bytes((sha + "  " + target.name + "\n").encode())
        print(target, sha)
    raw = elf.with_suffix(".bin").read_bytes()
    for command in ("HELLO", "VERSION"):
        if f"{command} {identity}\n\0".encode("ascii") not in raw:
            raise ValueError(f"Firmware identity does not match {board} wiring")
    if not (len(raw) <= 65536 and int.from_bytes(raw[:4],"little")==0x20005000):
        raise ValueError("Unexpected image bounds or initial stack pointer")
    for i in [1,3,11,14,15,16+23,16+28]:
        addr = int.from_bytes(raw[4*i:4*i+4],"little")
        if not (addr & 1 and 0x8000000 < addr < 0x8000000+len(raw)):
            raise ValueError(f"Invalid vector {i}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--board", choices=TARGETS, required=True)
    build(parser.parse_args().board)
