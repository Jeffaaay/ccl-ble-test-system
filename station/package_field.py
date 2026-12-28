"""Create a portable Windows distribution and run an offline test from the extracted zip."""
from hashlib import sha256
from importlib.metadata import distribution
import json
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
USB = ROOT.parent / "tools"
OUT = ROOT / "dist"
sys.path.insert(0, str(USB / "js320"))
import package_windows
from field import VERSION

NAME = f"CCL-Field-v{VERSION}-Windows-x64"


def check(exe, args, rc=0, stdin=None):
    run = subprocess.run([exe,*args], cwd=exe.parent, input=stdin, capture_output=True,
                         encoding="utf8",errors="replace",timeout=40)
    if run.returncode != rc:
        raise RuntimeError(f"{args} {run.returncode}\n{run.stdout}\n{run.stderr}")
    return run.stdout


def verify(exe):
    base = exe.parent
    if "离线自检通过" not in check(exe,["--self-test"]):
        raise RuntimeError("Missing offline test confirmation")
    for command in ("cmp", "hp", "cmw", "m1", "js", "panel", "desk", "ui", "history", "followup"):
        check(exe,[command, "--help"])
    check(exe,["m1", "probe", "--config", "settings.json", "--cycle", "1", "--confirm-wiring"],2)
    if (base/"Results").exists():
        raise RuntimeError("Unexpected acquisition during self-test")
    check(exe,["js","--self-test"])
    simulated, = (base/"Results/js320").glob("*SIMULATED*COMPLETE.zip")
    with ZipFile(simulated) as z:
        if z.testzip() or len(z.read("SIMULATED-DEMO.csv").splitlines()) != 200001:
            raise RuntimeError("USB result integrity check failed")
    (base/"scan.raw").write_bytes(b"".join(f"+1.50E+0,+3.10E+0,{n:02d}\r\n".encode() for n in range(8,0,-1)))
    check(exe,["hp","--cycle","41","--replay","scan.raw","--voltage","2.8","3.3","--resistance-lt","10"])
    (base/"qr.json").write_text('{"cycle":42,"slots":{"1":"TEST-1"}}')
    row = dict(cycle=42,slot=1,port=2,channel="37",field="demo",compensated=False,
               status="OK", dbm=-16,raw="simulated")
    (base/"rf.json").write_text(json.dumps([row]))
    check(exe,["cmw","--cycle","42","--ports","2","--slot","1","--replay","rf.json","--qr-file","qr.json",
               "--channel","37","--field","demo","--power","-20","-8","--correction-db","0"])
    for machine, size in [(2,8),(3,1)]:
        path, = (base/"Results/m23").glob(f"M{machine}-*REPLAY*/report.json")
        info = json.loads(path.read_text(encoding="utf8"))
        if len(info["slots"]) != size or any(p["status"] != "OK" for p in info["slots"]):
            raise RuntimeError(f"Replay verification failure M{machine}")
    print("Extracted ZIP passed offline checks: algorithms, invalid profile, USB, HP8, CMW replay, 10 commands.")


def build():
    OUT.mkdir(exist_ok=True)
    config = json.loads((ROOT/"settings.example.json").read_text(encoding="utf-8-sig"))
    safe = dict(board="未核实", switch_ip="", serials={"P6":"","A":"","B":""}, reference_ma=14.5,
                resistance_max_ohm=10, cmp_ip="", cmp_port=5025, trigger_s=.4,
                identify_trigger_s=1.0, identify_rx=dict(threshold=-32, enpower=0),
                manual_trigger_retries=1, tested_ids_db="",
                rf_ports={str(i):"" for i in range(1,9)}, attenuation_db={str(i):None for i in range(1,9)},
                limits=dict(nominal_power_dbm=[-17,-9], peak_power_dbm=[-17,-9], freq_accuracy_khz=[-150,150],
                            freq_drift_khz=[-100,100], freq_offset_khz=[-100,100]))
    if config != safe:
        raise ValueError("Only the blank default configuration can be distributed")
    with TemporaryDirectory(dir=OUT) as tmp:
        stage = Path(tmp)
        src = stage / "src"
        for path in ["tools","tools/bench","tools/js320","ccl"]:
            (src/path).mkdir(exist_ok=True,parents=True)
            (src/path/"__init__.py").touch()
        for name in ["bench/switch_test.py","js320/js320_test.py","js320/voltage_plot.py"]:
            copyfile(USB/name,src/"tools"/name)
        for name in ["__init__","ble","cmp180_analysis","cmp180_live","cmp180_routing","fdev","id_reader","m1_clock","m1_live","m23_live","meters","model",
                     "hp_codes","cmw_live","field_results","live_panel","web","station","simulator","m1_followup",
                     "desk","diagnostic","wire","plc","pulse_analysis","workflow","inkjet","inkjet_live","switch","transport",
                     "m1_store","m1_inspection","m1_rf_evidence","m1_line","m2_store","m2_socket","m2_line","plc_tcp","line_tcp",
                     "scan_tcp","verify_tcp","data_center","station_home","limits"]:
            copyfile(ROOT/"ccl"/f"{name}.py",src/"ccl"/f"{name}.py")
        copyfile(ROOT/"field.py",src/"field.py")
        data = []
        for file in ["ccl/session.html","ccl/setup.html","ccl/usb_test.html","ccl/diagnostics.html","ccl/live_panel.html",
                     "ccl/m1_line.html","ccl/m2_line.html","ccl/field_console.html","ccl/console.html",
                     "ccl/home.html","ccl/data.html","config/simulation.json"]:
            target = src/file
            target.parent.mkdir(exist_ok=True)
            copyfile(ROOT/file, target)
            data.extend(["--add-data",f"{target}:{Path(file).parent}"])
        skin = ROOT/"ui_skin"
        subprocess.run([sys.executable, "-B", skin/"build.py", "apply", src/"ccl"], check=True)
        subprocess.run([sys.executable,"-m","PyInstaller","--log-level","WARN","--onedir","--console",
                        "--noupx","--name","CCL-Field","--workpath",stage/"build","--specpath",stage,
                        "--distpath",stage,*data,src/"field.py"],check=True,cwd=src)
        app = stage/"CCL-Field"
        release = stage/f"{NAME}.zip"
        with ZipFile(release,"x",ZIP_DEFLATED) as z:
            for file in sorted(app.rglob("*")):
                if file.is_file():
                    z.write(file,f"{NAME}/{file.relative_to(app).as_posix()}")
            for doc in ["现场先看.txt","技术说明.txt"]:
                z.writestr(f"{NAME}/{doc}",(ROOT/"docs"/doc).read_text(encoding="utf-8-sig").replace("\n","\r\n").encode("utf-8-sig"))
            z.writestr(f"{NAME}/settings.json",json.dumps(safe,ensure_ascii=False,indent=2).encode("utf8"))
            for file in ["docs/CMP180.md", "docs/CMW100.md", "docs/HP3561.md", "docs/M1复核.md", "docs/PLC.md", "docs/M1-WebSocket.md", "docs/M2-WebSocket.md",
                         "docs/HP3561-12H-四线接线核对.png",
                         "config/cmw.example.json","config/stations.example.json"]:
                z.write(ROOT/file, f"{NAME}/{file}")
            for device in ["cmw","stations"]:
                z.write(ROOT/"config"/f"{device}.example.json",f"{NAME}/{device}.local.json")
            package_windows.NAME = NAME
            package_windows.notices(z)
            z.write(skin/"LICENSE-DADS.txt", f"{NAME}/Licenses/DADS-MIT.txt")
            ws = distribution("websockets")
            z.writestr(f"{NAME}/Licenses/websockets-{ws.version}/LICENSE", ws.read_text("LICENSE").encode("utf8"))
        with ZipFile(release) as z:
            if z.testzip():
                raise RuntimeError("Package CRC error")
            z.extractall(stage/"解压 测试")
        verify(stage/"解压 测试"/NAME/"CCL-Field.exe")
        pending = OUT/(stage.name+".partial")
        copyfile(release,pending)
        pending.replace(OUT/release.name)
        print(OUT/release.name, sha256(release.read_bytes()).hexdigest())


if __name__ == "__main__":
    build()
