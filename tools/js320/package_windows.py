"""Build the USB-only field kit in an isolated staging directory and smoke-test it."""

from importlib.metadata import distribution
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from js320_test import VERSION


HERE = Path(__file__).resolve().parent
OUT = HERE.parents[1] / "dist"
NAME = f"CCL-JS320-USB-v{VERSION}-Windows-x64"


def notices(archive):
    archive.write(Path(sys.base_prefix) / "LICENSE.txt", f"{NAME}/Licenses/Python.txt")
    for lib in ("pyjoulescope_driver", "numpy", "pyinstaller", "pywin32", "psutil", "packaging",
                "requests", "urllib3", "idna", "certifi", "charset_normalizer"):
        pkg = distribution(lib)
        files = [f for f in pkg.files if ".dist-info/" in str(f) and
                 ("/licenses/" in str(f) or f.name.lower().startswith(("license", "notice", "copying")))]
        if not files:
            raise FileNotFoundError(f"License missing for {lib}")
        for item in files:
            relative = str(item).split("/", 1)[1].removeprefix("licenses/")
            archive.write(item.locate(), f"{NAME}/Licenses/{lib}-{pkg.version}/{relative}")


def build():
    OUT.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=OUT) as root:
        stage = Path(root)
        subprocess.run([sys.executable, "-m", "PyInstaller", "--log-level", "WARN",
                        "--onedir", "--console", "--noupx", "--name", "Test-JS320",
                        "--workpath", stage / "build", "--specpath", stage,
                        "--distpath", stage, HERE / "js320_test.py"], check=True)
        app = stage / "Test-JS320"
        release = stage / f"{NAME}.zip"
        with ZipFile(release, "x", ZIP_DEFLATED) as z:
            for file in sorted(app.rglob("*")):
                if file.is_file():
                    z.write(file, f"{NAME}/{file.relative_to(app).as_posix()}")
            z.writestr(f"{NAME}/先看这里.txt", (HERE / "先看这里.txt").read_bytes().decode("utf-8-sig").encode("utf-8-sig"))
            notices(z)
        check = stage / "解压 测试"
        with ZipFile(release) as z:
            z.extractall(check)
        subprocess.run([check / NAME / "Test-JS320.exe", "--self-test"], check=True, cwd=check)
        result, = (check / NAME / "Results").glob("*SIMULATED*COMPLETE.zip")
        with ZipFile(result) as z:
            if z.testzip() or len(z.read("SIMULATED-DEMO.csv").splitlines()) != 200001:
                raise RuntimeError("Failed output integrity check")
        # Files moved directly from a Windows TemporaryDirectory keep its
        # owner-only permissions. Create the copy under dist to inherit its ACL.
        pending = OUT / (stage.name + ".partial")
        copyfile(release, pending)
        pending.replace(OUT / release.name)
        print(OUT / release.name)


if __name__ == "__main__":
    build()
