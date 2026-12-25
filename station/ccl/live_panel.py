"""One operator, one local instrument set."""
from hashlib import sha256
from ipaddress import IPv4Address
import json
import math
from pathlib import Path
import re
import secrets
import threading
from uuid import uuid4

from . import m1_live, m23_live
from .field_results import _project, _stat
from .station import dump
from .web import FieldHandler
from .workflow import valid_code


def cycle_number(value):
    if type(value) is not int or not 1 <= value <= 0x7fffffff:
        raise ValueError("批号须为正整数，最大 2147483647")
    return value


def numbers(values, size):
    if (not isinstance(values, list) or len(values) != size or
            not all(type(v) in (int, float) and math.isfinite(v) for v in values)):
        raise ValueError(f"配方需要 {size} 个有效数字")
    return list(map(str, values))


def mapping(items, high):
    if (not isinstance(items, list) or len(items) != 8 or
            not all(type(v) is int and 1 <= v <= high for v in items) or len(set(items)) != 8):
        raise ValueError("请核对八个通道或端口，不能重复")
    return ",".join(map(str, items))


class Panel:
    def __init__(self, directory, machine, mode=None):
        self.base = Path(directory).resolve()
        self.results = self.base / "Results"
        self.machine = machine
        self.source = {1: mode, 2: "HP_TCP", 3: "CMW_SCPI"}[machine]
        self.width = int(machine == 3)
        self.root = self.results / ("m1" if machine == 1 else "m23")
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.busy = False
        self.cycle = None
        self.worker = None
        self.usb_session = None
        self.background_ref = None
        self.message = "待机，未连接仪器"
        self.run = None
        self.token = secrets.token_hex(24)
        self.title, self.recipe = self.configure()

    def configure(self):
        if self.machine == 1:
            self.cfg = m1_live.read_settings(self.base / "settings.json")
            label = {"voltage": "JS320 电压", "combined": "CMP180 与 JS320 联测", "rf": "CMP180 射频"}[self.source]
            if self.source != "rf":
                m1_live.validate_switch(self.cfg, [], "probe")
            if self.source != "voltage":
                IPv4Address(str(self.cfg["cmp_ip"]))
            fields = []
            if self.source != "rf":
                fields.extend(["board", "switch_ip", "serials", "reference_ma", "resistance_max_ohm"])
            if self.source != "voltage":
                fields.extend(["cmp_ip", "cmp_port", "rf_ports", "attenuation_db", "limits"])
            return label, {k: self.cfg.get(k) for k in fields}
        cfg = m23_live._json((self.base / "stations.local.json").read_bytes())
        if self.machine == 2:
            hp = cfg["hp"]
            self.width = hp["cells_per_slot"]
            if type(self.width) is not int or self.width not in (1, 2):
                raise ValueError("请先确认每个槽位扫描 1 个还是 2 个码")
            host = str(IPv4Address(str(hp["host"])))
            if type(hp["port"]) is not int or not 1 <= hp["port"] <= 65535:
                raise ValueError("请填写已确认的电池仪 SCPI 端口")
            self.args = ["hp","--host",host,"--port",str(hp["port"]),"--confirm-scpi","--set-bus",
                         "--channels",mapping(hp["channels"],12)]
            if hp["voltage"] is not None or hp["resistance_lt"] is not None:
                self.args.extend(["--voltage", *numbers(hp["voltage"],2),
                                  "--resistance-lt", *numbers([hp["resistance_lt"]],1)])
            recipe = {k: hp[k] for k in
                      ("host","port","channels","cells_per_slot","voltage","resistance_lt")}
            return "HP3561-12H 电检", recipe
        cmw = cfg["cmw"]
        self.profile = self.base / "cmw.local.json"
        self.snapshot = self.profile.read_bytes()
        self.digest = sha256(self.snapshot).digest()
        self.args = ["cmw","--scpi-profile",str(self.profile),"--confirm-scpi",
                     "--ports",mapping(cmw["ports"],8)]
        if cmw["power"] is not None or cmw["correction_db"] is not None:
            self.args.extend(["--power", *numbers(cmw["power"],2),
                              "--correction-db", *numbers(cmw["correction_db"],8)])
        from .cmw_live import load_profile
        profile = load_profile(self.profile)
        if self.profile.read_bytes() != self.snapshot:
            raise ValueError("请在配方保存完毕后重新启动")
        return "CMW100 射频", dict(ports=cmw["ports"], power=cmw["power"], correction_db=cmw["correction_db"],
                                  host=profile.host, port=profile.port, idn=profile.idn,
                                  channel=profile.channel, field=profile.field)

    def state(self):
        with self.lock:
            usb_state = self.usb_session.state if self.usb_session is not None else None
            return dict(machine=self.machine, source=self.source, title=self.title, width=self.width,
                        recipe=self.recipe, busy=self.busy, cycle=self.cycle, message=self.message,
                        run=self.run, token=self.token, usb_state=usb_state)

    def prepare_usb(self):
        with self.lock:
            if self.busy or self.usb_session is None:
                raise ValueError("请先在空闲工位选择八选一电压采集")
            try:
                elapsed = self.usb_session.prepare(self.cfg)
            except Exception as exc:
                self.message = "准备未完成，请核对 JS320 连接和占用状态"
                raise ValueError(f"{self.message} · {exc}") from exc
            self.message = f"JS320 准备耗时 {elapsed:.1f} ms，未选通板卡"

    def release_usb(self):
        with self.lock:
            usb = self.usb_session
            if usb is None:
                return
            if self.busy:
                raise ValueError("请等本批测量结束后再释放 JS320")
            if usb.state in ("ready", "removed"):
                try:
                    usb.close()
                except Exception as exc:
                    self.message = "JS320 释放异常，请退出工作台并检查设备"
                    raise ValueError(self.message) from exc
                self.message = "已释放 JS320"

    def codes(self, data, slots):
        codes = data.get("codes", {})
        if not isinstance(codes, dict) or not codes.keys() <= {str(s) for s in slots}:
            raise ValueError("扫码槽位与有料槽位不一致")
        result = {}
        for key, vals in codes.items():
            if (not self.width or not isinstance(vals, list) or len(vals) != self.width or
                    any(v != "" and (not valid_code(v) or len(v) > 256) for v in vals)):
                raise ValueError(f"槽 {key} 扫码数量或内容有误")
            result[key] = vals if self.machine == 2 else vals[0]
        return dict(cycle=data["cycle"], slots=result, cells_per_slot=self.width)

    def prepare(self, cycle, slots, qr):
        if self.machine == 1:
            m1_live.validate(self.cfg, slots, self.source)
            return None
        argv = [*self.args, "--cycle", str(cycle), "--qr-file",str(qr)]
        if len(slots) < 8:
            argv.extend(["--empty", ",".join(str(n) for n in range(1,9) if n not in slots)])
        try:
            args = m23_live._arguments(argv)
        except SystemExit as exc:
            raise ValueError("检查配方上下限、通道映射和补偿值") from exc
        if self.machine == 3:
            if sha256(self.profile.read_bytes()).digest() != self.digest:
                raise ValueError("CMW100 配方已修改，请重新打开工作台")
            m23_live.load_cmw(args)
        return argv

    def start(self, data):
        cycle, slots = cycle_number(data["cycle"]), data["slots"]
        background = data.get("background_scan", False)
        identify = self.source == "rf" and self.machine == 1 and self.cfg.get("diagnostic_id_only") is True
        if type(background) is not bool or (background and not identify):
            raise ValueError("请在一号机仅验读码模式进行空槽扫描")
        if (not isinstance(slots, list) or not slots or
                not all(type(s) is int and 1 <= s <= 8 for s in slots) or len(set(slots)) != len(slots)):
            raise ValueError("请选择有料槽位 1–8")
        if data.get("confirmed") is not True:
            raise ValueError("请核对接线、仪器独占与配方")
        if self.machine == 2 and data.get("set_bus") is not True:
            raise ValueError("请刷新页面，确认由电脑设置 BUS 并触发一次")
        slots = sorted(slots)
        codes = self.codes(data, slots)
        with self.lock:
            if self.busy:
                raise ValueError("已有一批正在测量")
            key = f"M{self.machine}-{cycle}"
            reservation = self.results / "batches" / key
            qr = reservation / "codes.json"
            argv = self.prepare(cycle, slots, qr)
            # Reserve before any I/O. A lost browser response must not start a second test.
            try:
                reservation.mkdir(parents=True)
            except FileExistsError:
                raise ValueError("该机批号已使用，查记录后换新批号") from None
            folder = self.root / f"{key}-{self.source}-{uuid4().hex[:12]}"
            if self.machine == 3:
                pinned = reservation / "cmw.local.json"
                pinned.write_bytes(self.snapshot)
                argv[argv.index("--scpi-profile")+1] = str(pinned)
            qr.write_text(dump(codes), encoding="utf8")
            (reservation / "batch.json").write_text(dump(dict(folder=folder.name, slots=slots)), encoding="utf8")
            if identify:
                if background:
                    self.background_ref = None
                argv = dict(background_scan=background, background_ref=self.background_ref)
            self.busy, self.cycle, self.run = True, cycle, None
            self.message = ("正在切换 BUS 并等待仪表上传，请勿按面板测量键"
                            if self.machine == 2 else "采集中，请保持工件和接线不动")
            self.stop.clear()
            try:
                self.worker = threading.Thread(target=self._collect, args=(cycle, slots, folder, argv), daemon=False)
                self.worker.start()
            except (RuntimeError, OSError) as exc:
                self.busy, self.worker = False, None
                self.message = "无法启动采集任务，原批号已保留，请检查电脑后换新批号"
                raise ValueError(self.message) from exc

    def measure(self, cycle, slots, folder, argv):
        if self.machine == 1:
            return m1_live.execute(self.cfg, self.source, slots, cycle, self.root, stop=self.stop, folder=folder,
                                   usb_session=self.usb_session, **(argv or {}))
        return m23_live.main(argv, stop=self.stop, folder=folder)

    def _collect(self, cycle, slots, folder, argv):
        run = None
        try:
            self.measure(cycle, slots, folder, argv)
            run = _project(folder / "report.json", self.machine, cycle, self.source)
            message = "采集有异常，请检查记录" if run["error_count"] else "已保存，请按槽位核对"
            if self.machine == 2:
                message = ("本批待核，请查看下方原因" if run["error_count"]
                           else "已收到八路回包，试测待核")
        except (Exception, SystemExit) as exc:
            print(f"批次 {cycle} 未完成 {type(exc).__name__} {exc}", flush=True)
            message = "未完成，详见启动窗口，禁止按上批结果放行"
        with self.lock:
            if self.usb_session is not None and (not run or run["error_count"] or self.stop.is_set()):
                try:
                    self.usb_session.close()
                except Exception as exc:
                    print(f"JS320 释放异常 {exc}", flush=True)
                if self.usb_session.faulted:
                    message = "JS320 释放异常，请退出工作台并检查设备"
            if run and run.get("background_scan") and not run["error_count"] and not self.stop.is_set():
                self.background_ref = dict(cycle=cycle, slots=slots,
                                           ids=sorted({i for s in run["slots"] for i in s.get("air_ids", [])}))
                message = ("空槽读到广播，请先排查干扰" if self.background_ref["ids"]
                           else "空槽扫描结束，本次未解出可靠 ID")
            self.message = message
            self.busy, self.run = False, run

    def supplement(self, data):
        if self.machine != 2:
            raise ValueError("仅二号机可以补电芯码")
        from .hp_codes import supplement
        cycle = cycle_number(data["cycle"])
        with self.lock:
            if self.busy:
                raise ValueError("测量中，请结束后补码")
            prefix = f"M2-{cycle}"
            reg = self.results / "batches" / prefix / "batch.json"
            if not reg.is_file():
                raise ValueError("没有这个网页试机批次")
            batch = json.loads(reg.read_text(encoding="utf8"))
            if not re.fullmatch(prefix + "-HP_TCP-[0-9a-f]{12}", batch["folder"]):
                raise ValueError("原始记录无效")
            folder = self.root / batch["folder"]
            _stat(folder)
            _stat(folder / "report.json")
            codes = self.codes(data, batch["slots"])
            supplement(folder, codes)
            self.run = _project(folder / "supplement.json", 2, cycle, self.source)
            self.cycle, self.message = cycle, "已补码，保留原始电检记录"

    def cancel(self, cycle):
        with self.lock:
            if not self.busy or cycle_number(cycle) != self.cycle:
                raise ValueError("没有匹配的运行批次")
            self.stop.set()
            self.message = "正在停止，等待当前测量退出"


class LiveHandler(FieldHandler):
    panel_url = "/field"

    def panel_state(self):
        return self.server.panel.state()

    def do_GET(self):
        if not self.local():
            return self.reply({}, 403)
        if self.path == "/field":
            return self.reply(Path(__file__).with_name("live_panel.html").read_bytes(), html=True)
        if self.path == "/state":
            return self.reply(self.server.panel.state())
        super().do_GET()

    def action(self, data):
        p = self.server.panel
        if self.path == "/start":
            p.start(data)
        elif self.path == "/stop":
            p.cancel(data["cycle"])
        elif self.path == "/supplement":
            p.supplement(data)
        else:
            return self.reply({}, 404)
        return self.reply(self.panel_state())

    def do_POST(self):
        if (not self.local() or self.headers.get_all("Origin") != ["http://" + self.server.address] or
                self.headers.get("Content-Type") != "application/json" or
                len(self.headers.get_all("X-Panel", [])) != 1):
            return self.reply({"error": "请从本机工作台操作"}, 403)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 32768:
                raise ValueError("数据长度无效")
            data = m23_live._json(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("无效请求")
            with self.server.operation_lock:
                if self.headers.get("X-Panel") != self.server.panel.token:
                    return self.reply({"error": "设置已更改，请刷新工作台"}, 403)
                return self.action(data)
        except (KeyError, ValueError, TypeError, OSError, OverflowError, RecursionError) as exc:
            return self.reply({"error": str(exc) if isinstance(exc, ValueError) else "检查设置和本机记录"}, 400)
