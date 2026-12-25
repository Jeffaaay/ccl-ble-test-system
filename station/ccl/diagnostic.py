"""A diagnostic session owns its log, disposable recipe and measurement folder."""
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import socket
import threading
from time import monotonic, perf_counter_ns
import traceback
from zipfile import ZipFile, ZIP_DEFLATED

from . import cmp180_live, field_results, m1_live, wire


def text_error(exc):
    return f"{type(exc).__name__} · {exc}"


def identity(sock, kind, target):
    if kind == "板卡":
        link = m1_live.Link(sock)
        hello = link.request("HELLO")
        if hello != "HELLO " + target or target not in (m1_live.EIGHT_TO_ONE, m1_live.BOARD_VERSION):
            raise ValueError(f"板型或固件不符，收到 {hello}")
        return hello + " · " + link.request("STATUS", "STATUS IDLE 0 0 0")
    deadline = monotonic() + 3.0
    sock.settimeout(3.0)
    sock.sendall(b"*IDN?\n")
    response = bytearray()
    while b"\n" not in response:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("仪器身份应答超时")
        sock.settimeout(remaining)
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("身份回包不完整，设备已断开")
        response.extend(chunk)
        if len(response) > 4096:
            raise ValueError("身份回包过长")
    if not re.fullmatch(rb"[ -~]+\r?\n", response):
        raise ValueError("身份回包不是一行 ASCII，请核对协议和广播状态")
    result = response.decode("ascii").strip()
    if kind == "CMP180":
        matched = cmp180_live.is_cmp(result)
    elif kind == "CMW100":
        matched = result == target and re.match(r"^ROHDE&SCHWARZ,CMW(?:100,|,1201\.0002K06/)", result.replace(" ", "").upper())
    else:
        matched = (re.search(r"(?<![A-Z0-9])HP3561(?:-12H|H-12H)?(?![-A-Z0-9])", result.upper())
                   or re.fullmatch(r"HOPETECH,3561,V[0-9]+\.[0-9]+\.[0-9]+", result.upper()))
    if not matched:
        raise ValueError(f"请核对 {kind} 型号或配置，收到 {result}")
    return result


def check_readings(report, machine, mode, slots):
    if report["errors"]:
        raise ValueError(" / ".join(map(str, report["errors"])))
    parts = report["slots"]
    rows = parts if isinstance(parts, list) else parts.values()
    seen, details, errors = set(), [], []
    for part in rows:
        slot = part["slot"]
        if slot not in slots:
            continue
        seen.add(slot)
        values = part.get("values", {})
        if machine == 1:
            if mode != "voltage":
                channels = set(part.get("power_dbm", {}))
                if part.get("rf_duplicate") is True:
                    errors.append(f"槽 {slot} {part['reason']}")
                elif part.get("no_trigger") is True:
                    errors.append(f"槽 {slot} {part['port']} 三频道均无有效读数（码 6），核对射频口和标签广播")
                elif not part.get("tag_id") or channels != {"37", "38", "39"}:
                    readings = field_results.radio_channels(
                        part, report.get("events"), report.get("config", {}).get("rf_ports"))
                    warnings = [r for r in readings if "temperature_ids" in r]
                    if warnings:
                        for r in warnings:
                            if r.get("power_unavailable"):
                                errors.append(f"槽 {slot} 频道 {r['channel']} 码 99 诊断 · 未测到")
                                continue
                            ids = "、".join(r["temperature_ids"]) or "未读到"
                            errors.append(f"槽 {slot} 频道 {r['channel']} 温度告警 99，诊断 ID {ids}，仅供排查")
                    else:
                        errors.append(f"槽 {slot} 未收齐同一标签的三个频道，核对广播和 RF 接线")
                else:
                    details.append(f"槽 {slot} · ID {part['tag_id']} · 37/38/39")
            if mode not in ("rf", "identify"):
                if part.get("count") != 200000:
                    errors.append(f"槽 {slot} 电压采样不完整")
                else:
                    details.append(f"槽 {slot} · 200000 点")
        elif machine == 2:
            if not values.get("volts") or values.get("ohms") is None or values["ohms"] <= 0:
                errors.append(f"槽 {slot} 电压或内阻读数无效，请检查接触")
            else:
                details.append(f"槽 {slot} · {values['volts']:g} V / {values['ohms']:g} Ω")
        elif values.get("raw_dbm") is None:
            errors.append(f"槽 {slot} 没有有效功率")
        else:
            details.append(f"槽 {slot} · {values['raw_dbm']:g} dBm")
    if seen != set(slots):
        errors.append("缺少所选槽位的记录")
    if errors:
        raise ValueError(" / ".join(errors))
    if machine == 2 and report.get("freshness") == "unverified":
        return "，".join(details) + "。BUS 触发后收齐八路，须整排移位验证，待核"
    return "，".join(details) + "。仅表示采集成功，不作产品合格判定"


class Job:
    def __init__(self, base, version, mode, machine, values, data):
        self.base, self.mode, self.machine, self.values = base, mode, machine, values
        self.slots = data.get("slots", [])
        if (not isinstance(self.slots, list) or len(self.slots) > 8 or
                any(type(n) is not int or not 1 <= n <= 8 for n in self.slots)
                or len(set(self.slots)) != len(self.slots)):
            raise ValueError("请核对诊断槽位")
        self.active = data.get("measure") is True and data.get("consent") == mode
        if machine == 2 and data.get("set_bus") is not True:
            self.active = False
        self.protocol = machine == 1 or data.get("scpi") is True
        self.key = secrets.token_hex(12)
        self.group = data.get("group", mode)
        self.selected_usb = []
        self.usb_wave = None
        now = datetime.now(timezone.utc)
        name = f"CCL-Diag-All-{now:%Y%m%d-%H%M%S}-{self.key[:8]}"
        self.root = base / "Results" / "diagnostics" / name
        self.archive = self.root.with_suffix(".zip")
        self.events, self.exceptions, self.steps = [], [], []
        self.metadata = dict(version=version, machine=machine, mode=mode, slots=self.slots,
                             measure_confirmed=self.active, protocol_confirmed=self.protocol,
                             started=now.isoformat(), clock_ns=perf_counter_ns(), automatic_release=False)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.run, daemon=False)
        self.busy, self.ready, self.error = True, False, ""
        self.jobs = [self]

    def start(self):
        self.root.mkdir(parents=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.busy = False
            raise

    def state(self):
        with self.lock:
            return dict(key=self.key, busy=self.busy, ready=self.ready, error=self.error,
                        machine=self.machine, mode=self.mode, groups=[j.group for j in self.jobs],
                        usb_readings=[r for j in self.jobs for r in j.metadata.get("usb_readings", [])],
                        steps=[s.copy() for s in self.steps])

    def step(self, name, action, skip=""):
        start = monotonic()
        row = dict(name=name, group=self.group, status="运行中", reason="", ms=0)
        with self.lock:
            self.steps.append(row)
        if self.stop.is_set():
            skip = "已请求停止"
        try:
            reason = skip or str(action())
            status = "未测试" if skip else "成功"
        except (Exception, SystemExit) as e:
            self.exceptions.append(dict(group=self.group, step=name, error=text_error(e), traceback=traceback.format_exc()))
            status, reason = "失败", text_error(e)
        with self.lock:
            row.update(status=status, reason=reason, ms=round((monotonic()-start)*1000, 2))
        return status == "成功"

    def device(self, kind, host, port, target=""):
        from .desk import check_ip
        with ExitStack() as stack:
            def open_socket():
                nonlocal sock
                check_ip(host)
                if type(port) is not int or not 1 <= port <= 65535:
                    raise ValueError("请填写有效的 TCP 端口")
                sock = stack.enter_context(wire.connect(socket.create_connection, (host, port), 3))
                return f"{host}:{port} 已连接"
            sock = None
            reason = ""
            if kind == "板卡" and not self.active:
                reason = "板卡建连会全关选路，须确认设备空闲并允许实测"
            connected = self.step(kind + " · TCP 连接", open_socket, reason)
            if not connected:
                reason = reason or "TCP 未连通，检查地址、端口和接线"
            elif not self.protocol:
                reason = "尚未确认 ASCII SCPI 协议，未发送命令"
            return self.step(kind + " · 身份核对", lambda: identity(sock, kind, target), reason)

    def usb(self, *, single=False):
        found = []
        def enumerate_usb():
            with m1_live.js.Driver() as driver:
                found.extend(wire.usb("device_paths", driver.device_paths))
            devices = m1_live.select_devices(found, [], single=single)
            return "找到 " + "、".join(d.serial for d in devices)
        def match():
            serials = self.values.get("serials", {})
            selected = [s for s in serials.values() if s]
            if self.mode == "usb" and not selected:
                devices = m1_live.select_devices(found, [])
                if len(devices) == 1:
                    selected = [devices[0].serial]
            if not selected:
                raise ValueError("请按实际接线绑定 JS320 序列号")
            devices = m1_live.select_devices(found, selected)
            self.selected_usb = [d.serial for d in devices]
            return "已核对 " + "、".join(self.selected_usb)
        ok = self.step("JS320 · USB 连接", enumerate_usb)
        return self.step("JS320 · 序列号", match, "" if ok else "未发现可用 JS320")

    def usb_only(self):
        from tools.js320.js320_test import acquire
        single = not any(self.values.get("serials", {}).values())

        class Driver:
            def __init__(self, device):
                self.device = device

            def __getattr__(self, key):
                return lambda *args, **kwargs: wire.usb(key, getattr(self.device, key), *args, **kwargs)

        def config():
            chosen = [sn for sn in self.values["serials"].values() if sn]
            if len(chosen) > 2 or len(set(chosen)) != len(chosen):
                raise ValueError("JS320 序列号重复或过多")
            if not all(re.fullmatch(r"[A-Za-z0-9_-]+", sn) for sn in chosen):
                raise ValueError("JS320 序列号格式不正确")
            return "指定 " + "、".join(chosen) if chosen else "仅在唯一一台 JS320 时识别"

        def collect():
            with m1_live.js.Driver() as raw:
                driver = Driver(raw)
                windows = m1_live.select_devices(driver.device_paths(), self.selected_usb, single=single)
                try:
                    acquire(driver, windows)
                finally:
                    for w in windows:
                        m1_live.np.save(self.root / f"JS320-{w.serial}.npy", w.data[:w.count], allow_pickle=False)
                        self.events.append(dict(device="JS320", op="samples", topic=w.topic, count=w.count,
                                                first=w.first, sample_rate=w.rate, step=w.step, error=w.error))
            readings, summary = [], []
            for w in windows:
                mean = float(w.data.mean(dtype=m1_live.np.float64))
                low, high = float(w.data.min()), float(w.data.max())
                readings.append(dict(serial=w.serial, count=w.count, rate_hz=w.rate // w.step,
                                     mean_v=mean, min_v=low, max_v=high))
                svg = m1_live.render_svg(w.serial, w.data, False).encode("utf-8")
                (self.root / f"JS320-{w.serial}.svg").write_bytes(svg)
                if len(windows) == 1:
                    self.usb_wave = svg
                summary.append(f"{w.serial} · {w.count:,} 点 · 平均 {mean:.6f} V · 最低 {low:.6f} V · 最高 {high:.6f} V")
            with self.lock:
                self.metadata["usb_readings"] = readings
            return "。".join(summary) + "。仅验证 USB 采集"

        valid = self.step("USB 采集配置", config)
        ok = self.usb(single=single)
        self.step("USB 实际采集", collect, "未授权实际测量" if not self.active else
                  "" if valid and ok else "请核对 JS320 连接和序列号")

    def checks(self, temp):
        from .desk import stage, encode
        if self.mode == "usb":
            return self.usb_only()
        panel = None
        args = None
        def configure():
            nonlocal panel, args
            panel, _ = stage(self.base, temp, self.mode, self.values)
            if self.machine == 1:
                panel.cfg["tested_ids_db"] = ""
                panel.cfg.pop("identify_routing", None)
            if self.active and not self.slots:
                raise ValueError("实测须勾选有料槽位")
            if not set(self.slots) <= set(panel.available):
                raise ValueError("所选槽位缺少接线或端口配置")
            slots = self.slots or panel.available
            qr = temp / "check-codes.json"
            qr.write_bytes(encode(panel.codes({"cycle": 1}, slots)))
            args = panel.prepare(1, slots, qr)
            return panel.title + " · 配置可用，槽位 " + "、".join(map(str, slots))
        valid = self.step("配置与槽位", configure)
        v = self.values
        checks = []
        if self.mode in ("rf", "identify"):
            checks.append(self.device("CMP180", v.get("cmp_ip"), v.get("cmp_port")))
        if self.mode == "voltage":
            checks.append(self.device("板卡", v.get("switch_ip"), 5500, v.get("board")))

        if self.machine in (2, 3):
            kind = "HP3561" if self.machine == 2 else "CMW100"
            checks.append(self.device(kind, v.get("host"), v.get("port"), v.get("idn")))
        reason = ("未授权实际测量" if not self.active else "配置或槽位检查失败" if not valid else
                  "设备连接、身份或协议尚未通过" if not all(checks) else "")
        path = self.root / "measurement"
        def measure():
            panel.stop = self.stop
            panel.measure(1, self.slots, path, args)
            report = json.loads((path / "report.json").read_bytes())
            return check_readings(report, self.machine, self.mode, self.slots)
        self.step("实际测量与回包检查", measure, reason)

    def export(self):
        from .desk import encode
        self.metadata["error"] = self.error
        self.metadata["elapsed_ms"] = (perf_counter_ns() - self.metadata["clock_ns"]) / 1e6
        for name, obj in (("diagnosis", {**self.metadata, "steps": self.steps}),
                          ("settings", self.values), ("exceptions", self.exceptions), ("traffic", self.events)):
            (self.root / (name + ".json")).write_bytes(encode(obj))
        lines = [f"CCL {self.metadata['version']}  ·  全设备诊断  ·  {self.metadata['started']}",
                 "诊断记录不用于产品放行。traffic.json 中 hex 为收发原始字节。"]
        lines.extend(f"{s['group']}  {s['status']}  {s['name']}  {s['ms']} ms  {s['reason']}" for s in self.steps)
        (self.root / "诊断结果.txt").write_text("\n".join(lines), encoding="utf-8-sig")
        partial = self.archive.with_suffix(".partial")
        with ZipFile(partial, "x", ZIP_DEFLATED) as z:
            for file in self.root.rglob("*"):
                if file.is_file() and not file.is_symlink():
                    z.write(file, file.relative_to(self.root).as_posix())
        partial.replace(self.archive)
        self.ready = True

    def run(self):
        from tempfile import TemporaryDirectory
        token = wire.capture.set(self.events)
        try:
            try:
                for job in self.jobs:
                    if self.stop.is_set():
                        self.error = "操作者已请求停止，剩余项目未测"
                        break
                    start = len(self.events)
                    try:
                        if job is not self:
                            job.root.mkdir()
                        with TemporaryDirectory(dir=self.base, prefix=".setup-") as tmp:
                            job.checks(Path(tmp))
                    except (Exception, SystemExit) as exc:
                        self.exceptions.append(dict(group=job.group, error=text_error(exc), traceback=traceback.format_exc()))
                        with self.lock:
                            self.steps.append(dict(group=job.group, name="运行异常", status="失败", ms=0, reason=text_error(exc)))
                    finally:
                        for event in self.events[start:]:
                            event["group"] = job.group
            except (Exception, SystemExit) as e:
                self.exceptions.append(dict(error=text_error(e), traceback=traceback.format_exc()))
                self.error = "诊断未完成。" + text_error(e)
            self.export()
        except Exception as exc:
            self.error = "保存诊断失败，请检查磁盘空间和文件夹权限。" + text_error(exc)
        finally:
            wire.capture.reset(token)
            self.busy = False

    @classmethod
    def fleet(cls, base, version, data):
        allowed = {"cmp": ("identify", "rf"), "usb": ("usb",), "switch": ("voltage",),
                   "hp": ("hp",), "cmw": ("cmw",)}
        devices = data["devices"]
        if not isinstance(devices, dict) or not devices or not set(devices) <= allowed.keys():
            raise ValueError("请选择要诊断的设备")
        group = cls(base, version, "all", 0, {}, {})
        group.jobs = []
        group.metadata["devices"] = {}
        for name, modes in allowed.items():
            if name not in devices:
                continue
            item = devices[name]
            if item["mode"] not in modes or not isinstance(item["values"], dict):
                raise ValueError("设备类型错误")
            number = {"hp": 2, "cmw": 3}.get(name, 1)
            job = cls(base, version, item["mode"], number, item["values"], dict(item, group=name))
            job.root = group.root / name
            job.lock, job.stop = group.lock, group.stop
            job.steps, job.exceptions, job.events = group.steps, group.exceptions, group.events
            group.metadata["devices"][name] = job.metadata
            group.values[name] = job.values
            group.jobs.append(job)
        return group
