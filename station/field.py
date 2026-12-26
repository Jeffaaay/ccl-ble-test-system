"""Portable field utility. No hardware access on startup or self-test."""
from ipaddress import IPv4Address
import argparse
import json
import os
from pathlib import Path
import sys
import threading
import webbrowser

import numpy as np
from ccl import m1_live, cmp180_live, m23_live
from ccl import FIELD_VERSION as VERSION
from ccl.cmp180_analysis import parse_power, parse_payload, parse_modulation, judge, DEFAULT_LIMITS, decide
from ccl.meters import parse_scan, judge_power
from tools.js320 import js320_test

BANNER = f"CCL 三机现场联调 {VERSION}    工程菜单仅试测，一、二号机产线工作台请用启动测试.cmd"
HELP = """CCL-Field.exe [--self-test | js | m1 | cmp | hp | cmw | desk | ui | history | panel | followup] [参数]
不带参数启动中文菜单。子命令后面加 --help 查看用法。
js 直连 JS320    m1 切换板及一号机联测    cmp 独立 CMP180
hp 二号机电池仪    cmw 三号机 SCPI、手动、回放或现场适配器
ui 三机模拟    history 查看现场结果    panel 单机现场工作台    followup 一号机单片复核"""


def offline():
    from ccl.m2_line import DEFAULT, validate
    validate(dict(DEFAULT, plc_ip="127.0.0.1", scan_ip="127.0.0.1"))
    from ccl.m1_line import validate_config, DEFAULT as m1_default
    validate_config(dict(m1_default, plc_ip="127.0.0.1", verify_ip="127.0.0.1"), required=False)
    print("模拟自检，不连接仪器")
    w, = js320_test.self_test()
    v = np.full(200000, 3.1, np.float32)
    for i in (20000, 70000, 120000):
        v[i:i+1000] -= .0725
    p = m1_live.analyze_voltage(v, assumed_current_ma=14.5)
    if w.count != 200000 or w.step != 16 or p["overall"] != "PASS" or abs(p["r_avg_ohm"] - 5) > .001:
        raise RuntimeError("JS320 或压降算法自检失败")
    packet = bytes.fromhex("01000000000213FFE0000F1A0A") + bytes.fromhex("e5d4c3b2a100") + bytes(7)
    reply = "0,26," + ",".join(format(b, "08b")[::-1] for b in packet)
    rows = []
    for channel in (37, 38, 39):
        row = {"channel": channel, **parse_payload(reply)}
        row.update(parse_power("0,0,-12,-10,-60,2"))
        row.update(parse_modulation("0,0,210000,5000,2000,1000,250000,240000,260000,215000,205000,225000,-20,0.86,3000,NCAP"))
        judge(row, DEFAULT_LIMITS)
        rows.append(row)
    result = decide(rows)
    if result["tag_id"] != "00a1b2c3d4e5" or m1_live.evaluate(result, p)[0] != "OK":
        raise RuntimeError("射频算法自检失败")
    scan = "".join(f"+1.50E+0,+3.10E+0,{i:02d}\n" for i in range(8, 0, -1))
    if parse_scan(scan.encode("ascii"), set(range(1,9)))[1] != (3.1, 1.5):
        raise RuntimeError("电池仪解析自检失败")
    if judge_power(-12, 1, -15, -10) != ("OK", -11):
        raise RuntimeError("功率判定自检失败")
    print("离线自检通过。JS320 200,000 点，三组压降，三频道射频，八路电池，功率补偿。")
    return 0


def ask(label, default=""):
    value = input(label + (f" [回车用 {default}]" if default else "") + " > ").strip() or default
    if not value or value.startswith("--") or value in ("-h", "-"):
        raise ValueError("输入无效")
    return value


def confirm(prompt, word):
    if input(prompt + f"。输入 {word} 继续，其他任意键取消 > ").strip() != word:
        raise ValueError("已取消操作")


def browser(command, argv):
    from ccl.web import Console, FieldConsole
    from ccl.station import Station
    from ccl.live_panel import LiveHandler, Panel

    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-open", action="store_true")
    if command == "panel":
        parser.add_argument("--machine", type=int, choices=[1,2,3], required=True)
        parser.add_argument("--mode", choices=["voltage","rf","combined"], help="仅一号机")
    options = parser.parse_args(argv)
    path, panel = "/", None
    if command == "ui":
        server = Console({n: Station(Path("data/demo"),n) for n in (1,2,3)}, options.port)
        title = "离线模拟"
    elif command == "history":
        server = FieldConsole(Path("Results"), options.port)
        title = "本机现场记录（只读）"
    else:
        if bool(options.mode) != (options.machine == 1):
            parser.error("仅一号机必须指定 --mode")
        panel = Panel(Path.cwd(), options.machine, options.mode)
        title = f"{panel.machine} 号机 · {panel.title}"
        print(title, panel.recipe)
        print("网页每次启动均会访问仪器。保持独占，核实接线、端口、配方及仪器预设。")
        if options.machine == 1:
            if options.mode != "rf":
                print("仅用于已确认的 8TO1 或 2EN 板，连接会全关。自行飞线的板请勿运行。")
            if options.mode != "voltage":
                print("每批会初始化并复位专用 CMP180。")
        elif options.machine == 2:
            print("请确认 ASCII SCPI、八路 R+V、开启广播。启动测量会切换并保持 BUS，触发一次，试测待核。")
        else:
            print("须确认 CMW100 SCPI 服务和已标定的端口。将重新配置并触发测量。")
        confirm("核对完成，允许本机网页控制上述仪器", "START")
        server = FieldConsole(panel.results, options.port, handler=LiveHandler)
        server.panel = panel
        server.operation_lock = threading.Lock()
        path = "/field"
    with server:
        url = f"http://{server.address}{path}"
        print(f"{title} {url}    Ctrl+C 退出", flush=True)
        if not options.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if panel and panel.worker:
                panel.stop.set()
                panel.worker.join()
    return 0


def setup_selector():
    """Bind a fresh kit to one USB serial. Never issue a SELECT or modify a configured station."""
    path = Path("settings.json")
    original = path.read_bytes()
    cfg = json.loads(original.decode("utf-8-sig"))
    if (cfg.get("board") != "未核实" or cfg.get("switch_ip") or
            any(cfg.get("serials", {}).values()) or path.with_suffix(".initial.json").exists()):
        raise ValueError("已有切换板设置或备份。已保留原文件，请人工核对。")
    print("只适用于 U18/U19 共用 PA3 的八选一板，P6 接一台 JS320。")
    host = str(IPv4Address(ask("八选一板 IP", "192.168.8.180")))
    confirm("已确认实板和烧录版本，允许连接并全关，检查 USB 序列号", "OK")
    cfg.update(board=m1_live.EIGHT_TO_ONE, switch_ip=host)
    if m1_live.execute(cfg, "probe", [], 1, Path("Results/m1")):
        raise ValueError("未确认 8TO1 固件和空闲状态，未保存设置")
    with m1_live.js.Driver() as driver:
        devices = m1_live.select_devices(driver.device_paths(), [])
    if len(devices) != 1:
        raise ValueError("请仅连接实际接到 P6 的那一台 JS320，或手工配置序列号")
    cfg["serials"] = {"P6":devices[0].serial, "A":"", "B":""}
    m1_live.validate(cfg, list(range(1,9)), "voltage")
    confirm(f"请核对 P6 所接的 JS320 序列号 {devices[0].serial}，确认写入 settings.json", "SAVE")
    if original != path.read_bytes():
        raise ValueError("设置已变化，取消保存")
    with path.with_suffix(".initial.json").open("xb") as backup:
        backup.write(original)
    temp = path.with_suffix(".local.json")
    with temp.open("x", encoding="utf8") as out:
        json.dump(cfg, out, ensure_ascii=False, indent=2)
    temp.replace(path)
    print("设置已保存。本次未选通。完成空载检查并核对参考信号后，选 3 逐槽测试。")
    return 0


def menu():
    print(BANNER)
    print("""  0   离线自检
  1   JS320 直连 USB，采集 200 ms
  2   8TO1 / 2EN 切换板通信检查，连接时全关，核对身份和状态
  3   切换板 + JS320，按槽位测电压
  4   CMP180 单口测试，会复位仪器，使用 默认限值
  5   一号机联测，会复位 CMP180，逐片切换
  6   二号机 HP3561-12H 八路采集
  7   三号机 CMW100 手动录入实测结果
  8   三机离线模拟网页，不连接仪器
  9   现场工作台网页，选择本机设备后启动
  10  查看现场记录，只读
  11  首次设置八选一板，检查固件、绑定一台 JS320
  回车退出""")
    pick = input("选择一项 > ").strip()
    if not pick:
        return 0
    if pick == "0":
        return offline()
    if pick == "11":
        return setup_selector()
    if pick in ("8", "10"):
        return browser("ui" if pick == "8" else "history", [])
    if pick == "9":
        machine = ask("当前机号 1、2 或 3")
        args = ["--machine", machine]
        if machine == "1":
            choice = ask("1 仅 CMP180 射频（不需要板）  2 切换板电压  3 切换板联测")
            args.extend(["--mode", {"1":"rf","2":"voltage","3":"combined"}[choice]])
        return browser("panel", args)
    if pick == "1":
        return dispatch(["js"])
    if pick in ("2","3","5"):
        print("连接会关断切换板，须独占测试台。自行飞线的板请勿运行。")
        mode = {"2":"probe", "3":"voltage", "5":"combined"}[pick]
        if not Path("settings.json").is_file():
            raise ValueError("请先将 settings.example.json 复制为 settings.json，再填写现场参数")
        cfg = m1_live.read_settings(Path("settings.json"))
        print(f"配置文件 settings.json  板型 {cfg.get('board')}  地址 {cfg.get('switch_ip')}")
        slots = []
        if pick != "2":
            slots = [int(i) for i in ask("实际接好的槽位，空格分隔。八选一可选 1 至 8，2EN 单台限已接组").split()]
            print("仪器序列号", cfg["serials"])
        m1_live.validate(cfg, slots, mode)
        cycle = int(ask("本次批号，正整数"))
        if cycle < 1:
            raise ValueError("批号应为正整数")
        if pick == "5":
            print("射频地址", cfg["cmp_ip"], "外部衰减单位 dB")
            for s in map(str, slots):
                print("槽位", s, cfg["rf_ports"][s], cfg["attenuation_db"][s])
            print("参考电流 mA", cfg["reference_ma"], "电阻上限 Ω", cfg["resistance_max_ohm"])
            print("单频道触发秒数", cfg.get("trigger_s", .4), "三频道共用选通时限，采集最多 820 ms。")
            print("历史查重", cfg.get("tested_ids_db") or "未启用。仅核查同批重复 ID。")
            print("务必用已知 ID 逐槽核对接线，交换样品复验。")
            confirm("核对接线、配方，确认独占并允许复位 CMP180", "RESET")
        confirm("已核对板型、接线和仪器。设备静止且无人操作", "OK")
        return m1_live.execute(cfg, mode, slots, cycle, Path("Results/m1"))
    if pick == "4":
        print("本项用 程序的五项默认限值及 1 秒触发窗口，不读取 settings.json。")
        host = str(IPv4Address(ask("CMP180 的 IP")))
        port = str(int(ask("SCPI TCP 端口", "5025")))
        rf = ask("接有标签的射频口，如 RF1.1").upper()
        db = str(float(ask("该路径确认的外部衰减量 dB")))
        confirm(f"确认独占 {host}，允许复位 CMP180 并使用 {rf} 口，衰减 {db} dB", "RESET")
        return dispatch(["cmp","--host",host,"--port",port,"--rf-port",rf,"--attenuation-db",db,"--live"])
    if pick == "6":
        print("本项只采集，未设配方时显示 HOLD。请核对八路实际读数。")
        host = str(IPv4Address(ask("HP3561-12H 的 IP")))
        port = str(int(ask("已验证支持 ASCII SCPI 的 TCP 端口")))
        cycle = str(int(ask("本次批号，正整数")))
        channels = ask("按槽位顺序输入八个通道号", "1,2,3,4,5,6,7,8")
        confirm(f"{host} 已确认 ASCII SCPI、八路 R+V、开广播、空闲独占，允许切换并保持 BUS 并触发一次", "SCPI")
        return dispatch(["hp","--host",host,"--port",port,"--cycle",cycle,"--confirm-scpi",
                         "--channels",channels,"--set-bus"])
    if pick == "7":
        print("本项只记录，未设配方时显示 HOLD。单口默认槽号等于端口号，改线时请用命令行 --slot。")
        cycle = str(int(ask("本次批号，正整数")))
        ports = ask("单个 RF 端口号，或按槽位顺序输入八个端口号，英文逗号分隔")
        channel, field = ask("实际信道"), ask("仪器功率字段名")
        comp = ask("仪器读数已补偿请填 Y，未补偿填 N").upper()
        if comp not in ("Y","N"):
            raise ValueError("补偿状态应为 Y 或 N")
        return dispatch(["cmw","--manual","--cycle",cycle,"--ports",ports,"--channel",channel,
                         "--field",field] + (["--compensated"] if comp == "Y" else []))
    raise ValueError("菜单选项无效")


def dispatch(argv):
    if not argv:
        return menu()
    if argv in (["-h"], ["--help"]):
        print(BANNER, HELP, sep="\n")
        return 0
    if argv == ["--self-test"]:
        return offline()
    name, args = argv[0], argv[1:]
    if name == "desk":
        from ccl.desk import launch
        return launch(args, VERSION)
    if name == "data-folder":
        from ccl import station_home
        return station_home.show(Path.cwd())
    if name in ("ui", "history", "panel"):
        return browser(name, args)
    if name == "followup":
        from ccl.m1_followup import main as followup
        return followup(args)
    if name == "m1":
        return m1_live.main(["--out","Results/m1",*args])
    if name == "cmp":
        return cmp180_live.main(["--output","Results/cmp180",*args])
    if name == "js":
        return js320_test.main(["--output","Results/js320",*args])
    if name in ("hp","cmw"):
        return m23_live.main([name,"--out","Results/m23",*args])
    print(HELP, file=sys.stderr)
    return 2


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        if getattr(sys, "frozen", False):
            from ccl import station_home
            if station_home.applies(sys.argv[1:]):
                # Settings and records live in one fixed folder on this PC (ccl/station_home.py).
                station_home.enter(Path(sys.executable).resolve().parent, require_home="--produce" in sys.argv[1:])
        elif len(sys.argv) == 1:
            os.chdir(Path(__file__).resolve().parent)
        return dispatch(sys.argv[1:])
    except SystemExit as exc:
        return exc.code
    except (Exception, KeyboardInterrupt) as exc:
        print(f"未完成，请保留截图。{type(exc).__name__} {exc}", file=sys.stderr)
        return 2
    finally:
        if len(sys.argv) == 1 and sys.stdin.isatty():
            try:
                input("按回车关闭窗口……")
            except (EOFError, KeyboardInterrupt):
                pass


if __name__ == "__main__":
    sys.exit(main())
