"""Local operator setup, saved per workstation. Saving never connects to hardware."""
import argparse
from contextlib import contextmanager
import errno
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs
from urllib.request import ProxyHandler, build_opener
import webbrowser

from . import cmp180_live, data_center, diagnostic, m1_live, m23_live
from . import limits
from .cmp180_routing import ID_ONLY, routing_options
from .live_panel import LiveHandler, Panel
from .web import FieldConsole

M1, M23, CMW, LAST = "settings.json", "stations.local.json", "cmw.local.json", "workbench.local.json"
MODES = {"identify": 1, "rf": 1, "combined": 1, "voltage": 1, "hp": 2, "cmw": 3}
RADIO = {"cmp_ip", "cmp_port", "rf_ports", "trigger_s", "limits"}
BOARD = {"board", "switch_ip", "serials", "reference_ma", "resistance_max_ohm"}
HP = {"host", "port", "channels", "cells_per_slot", "voltage", "resistance_lt"}
POWER = {"ports", "power", "correction_db"}
PROFILE = {"host", "port", "idn", "instance", "channel", "field", "trigger_s", "routes", "enabled"}
SLOTS = list(range(1, 9))


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def read(base, name):
    raw = (base / name).read_bytes()
    if len(raw) > 131072:
        raise ValueError(f"{name} 超过配置大小限制")
    data = m23_live._json(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{name} 无法读取，请恢复备份")
    encode(data)
    return data


def revision(base):
    h = sha256()
    for name in (M1, M23, CMW, LAST):
        path = base / name
        if path.is_file():
            h.update(name.encode())
            h.update(sha256(path.read_bytes()).digest())
    return h.hexdigest()


def fields(obj, keys):
    return {key: obj.get(key) for key in keys}


def check_ip(value):
    try:
        ip = IPv4Address(value if isinstance(value, str) else "")
    except ValueError:
        raise ValueError("请输入有效的设备 IPv4 地址") from None
    if ip.is_unspecified or ip.is_multicast or str(ip) == "255.255.255.255":
        raise ValueError("请核对设备地址，不能使用广播或未指定地址")


def check_map(obj, keys):
    if not isinstance(obj, dict) or not set(obj) <= set(keys):
        raise ValueError("请检查槽号和接线表")


def files(base, mode, values):
    if not isinstance(values, dict) or mode not in MODES:
        raise ValueError("请选择工位")
    if MODES[mode] == 1:
        cfg = read(base, M1)
        keys = set()
        if mode != "voltage":
            check_ip(values.get("cmp_ip"))
            keys.update(RADIO)
            if "rx" in values:
                keys.add("rx")
                m1_live.receiver_settings(values["rx"])
            ports = values["rf_ports"]
            check_map(ports, map(str, SLOTS))
            if set(ports) != set(map(str, SLOTS)):
                raise ValueError("请核对八槽射频口")
            if mode == "identify":
                if "identify_routing" in values:
                    # Sent by settings pages older than v0.4.18. Checked as before, then dropped:
                    # ID-only reading always runs "pure receive".
                    routing_options(values["identify_routing"])
                    keys.add("identify_routing")
                for k, port in ports.items():
                    if cfg["rf_ports"].get(k) != port:
                        cfg["attenuation_db"][k] = None
            else:
                keys.add("attenuation_db")
                check_map(values["attenuation_db"], map(str, SLOTS))
            if not isinstance(values["limits"], dict):
                raise ValueError("请核对射频限值")
        if mode in ("voltage", "combined"):
            check_ip(values.get("switch_ip"))
            keys.update(BOARD)
            check_map(values["serials"], ("A", "B", "P6"))
        if mode == "combined" and "manual_trigger_retries" in values:
            keys.add("manual_trigger_retries")
        if set(values) != keys:
            raise ValueError("一号机参数不完整")
        if mode == "identify":
            values = dict(values)
            values.pop("identify_routing", None)
            values["identify_trigger_s"] = values.pop("trigger_s")
            if "rx" in values:
                values["identify_rx"] = values.pop("rx")
        cfg.update(values)
        return {M1: cfg}
    cfg = read(base, M23)
    if mode == "hp":
        if set(values) != HP:
            raise ValueError("请检查电池仪设置")
        check_ip(values.get("host"))
        cfg["hp"].pop("fetch_delay_ms", None)
        cfg["hp"].update(values)
        return {M23: cfg}
    if set(values) != POWER | PROFILE:
        raise ValueError("请检查 CMW100 设置")
    cfg["cmw"].update(fields(values, POWER))
    return {M23: cfg, CMW: fields(values, PROFILE)}


def build_panel(base, mode, *, persistent=False):
    if mode not in MODES:
        raise ValueError("请选择正确的工位")
    machine = MODES[mode]
    p = Panel(base, machine, "rf" if mode == "identify" else mode)
    p.available = SLOTS[:]
    p.next_cycle = 1
    if machine == 1:
        c = p.cfg
        c.pop("identify_routing", None)
        if mode != "voltage":
            check_ip(c["cmp_ip"])
            p.available = [i for i in SLOTS if c["rf_ports"].get(str(i))]
            if not p.available:
                raise ValueError("请为至少一个槽位选择已连接的射频口")
            rx = (c.get("identify_rx", m1_live.IDENTIFY_RX) if mode == "identify"
                  else c.get("rx", m1_live.DEFAULT_RX))
            c["rx"] = m1_live.receiver_settings(rx)
            p.recipe["rx"] = c["rx"]
            if mode == "combined":
                p.recipe["manual_trigger_retries"] = c.get("manual_trigger_retries", m1_live.MANUAL_TRIGGER_RETRIES)
            if mode == "identify":
                p.title = "CMP180 蓝牙读码"
                c["diagnostic_id_only"] = True
                p.recipe["identify_routing"] = c["identify_routing"] = dict(ID_ONLY)
                c["trigger_s"] = c.get("identify_trigger_s", m1_live.IDENTIFY_TRIGGER_S)
                c["attenuation_db"] = {str(i): 0 if i in p.available else None for i in SLOTS}
                p.recipe["attenuation_db"] = c["attenuation_db"]
            p.recipe["trigger_s"] = c.get("trigger_s", .4)
        if mode in ("combined", "voltage"):
            check_ip(c["switch_ip"])
            if c["board"] == m1_live.BOARD_VERSION:
                p.available = [i for i in p.available if c["serials"].get(m1_live.output_for(c, i))]
    else:
        check_ip(p.recipe["host"])
        if machine == 3:
            routes = read(base, CMW)["routes"]
            p.available = [i for i in SLOTS if str(p.recipe["ports"][i-1]) in routes]
    if not p.available:
        raise ValueError("没有已配置的可用槽位")
    p.prepare(1, p.available, base / "check.json")
    if persistent and mode == "voltage" and p.cfg["board"] == m1_live.EIGHT_TO_ONE:
        p.usb_session = m1_live.VoltageSession()
    return p


def stage(base, tmp, mode, values):
    changes = files(base, mode, values)
    for name, obj in changes.items():
        (tmp / name).write_bytes(encode(obj))
    return build_panel(tmp, mode), changes


class Empty:
    busy = False
    worker = None

    def __init__(self):
        self.token = secrets.token_hex(24)

    def state(self):
        return {"setup": True, "token": self.token}

    def release_usb(self):
        pass


class Desk(FieldConsole):
    def __init__(self, base, version, port=0, produce=False):
        self.base = Path(base).resolve()
        self.version = version
        # produce: started from a production entry, 1 for machine 1 and 2 for machine 2, else 0.
        # The station then opens its line workbench with the saved settings and, when enabled there,
        # opens the service and authorises the PLC by itself.
        self.produce = 2 if produce == 2 and produce is not True else 1 if produce else 0
        self.produce_note = ""
        self.operation_lock = threading.Lock()
        self.line = None
        self.panel, self.mode, self.job = Empty(), "identify", None
        self.notice = ""
        self.closing = False
        self.radio_mode = "identify"
        self.stamp = revision(self.base)
        if (self.base / LAST).exists():
            try:
                last = read(self.base, LAST)
                self.mode = last["mode"]
                if last.get("radio_mode", self.mode) in ("rf", "combined"):
                    self.radio_mode = "rf"
                self.panel = build_panel(self.base, self.mode, persistent=True)
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as e:
                self.notice = "请重新核对上次设置。" + str(e)
                if not isinstance(self.mode, str) or self.mode not in MODES:
                    self.mode = "identify"
        wanted = {1: "combined", 2: "hp"}.get(self.produce)
        if wanted and (self.mode != wanted or isinstance(self.panel, Empty)):
            try:
                panel = build_panel(self.base, wanted, persistent=True)
                self.panel.release_usb()
                self.panel, self.mode, self.notice = panel, wanted, ""
                if wanted == "combined":
                    self.radio_mode = "rf"
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as e:
                self.produce_note = ("请先在工程设置保存一号机「蓝牙与电压联测」。" if wanted == "combined"
                                     else "请先在工程设置保存二号机「电池电检」。") + (str(e) if isinstance(e, ValueError) else "")
        super().__init__(self.base / "Results", port, handler=DeskHandler)
        if self.produce and not self.produce_note:
            try:
                (self.inspection() if self.produce == 1 else self.paired()).auto = True
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as e:
                self.produce_note = (f"{'一二'[self.produce - 1]}号机产线工作台未能打开。"
                                     + (str(e) if isinstance(e, (ValueError, OSError)) else ""))

    def server_close(self):
        with self.operation_lock:
            self.closing = True
            worker = self.line.worker if self.line else None
            if self.line:
                self.line.stop.set()
                self.line.close()
            if self.job and self.job.busy:
                self.job.stop.set()
                self.job.thread.join()
            if self.panel.worker:
                self.panel.stop.set()
                self.panel.worker.join()
            try:
                self.panel.release_usb()
            finally:
                super().server_close()
        if worker:
            worker.join()
        if self.line:
            self.line.shutdown()

    def paired(self):
        if self.mode != "hp" or isinstance(self.panel, Empty) or self.closing:
            raise ValueError("请先在工作台配置二号机")
        if self.line is None:
            from .m2_line import Line
            self.line = Line(self)
        return self.line

    def inspection(self):
        if self.mode != "combined" or isinstance(self.panel, Empty) or self.closing:
            raise ValueError("请先保存一号机的蓝牙与电压联测设置")
        if self.line is None:
            from .m1_line import Line
            self.line = Line(self)
        return self.line

    def home(self):
        """What the landing page shows: which station this is and where production stands."""
        machine = MODES.get(self.mode) if not isinstance(self.panel, Empty) else None
        out = dict(version=self.version, mode=self.mode, machine=machine, token=self.panel.token,
                   produce=self.produce, note=self.produce_note or self.notice,
                   results=str(self.results), line=None)
        line = self.line
        if line is not None and not self.closing:
            s = line.state()
            gateway = s["gateway"]
            # Machine 1 reports its unfinished batch as "pending". On machine 2 that name is the scan
            # queue, and the unfinished batch is the store's active one.
            first = self.mode == "combined"
            pending = s.get("pending") if first else line.store.active()
            out["line"] = dict(
                machine=1 if first else 2, stamp=s["stamp"], armed=s["armed"], busy=s["busy"],
                running=gateway["running"], plc=gateway["plc"], peer=gateway.get("peer", ""),
                ready=s.get("ready", ""), message=s["message"], warning=s.get("warning", ""),
                stats=s.get("stats"), auto=s.get("auto"),
                pending=dict(cycle=pending["cycle"], state=pending["state"]) if pending else None,
                latest=self._latest(s.get("latest")), devices=self._devices(first, s),
                counts=self._counts(first, s.get("stats")),
                queue=None if first or type(s.get("waiting")) is not int else s["waiting"])
        return out

    @staticmethod
    def _counts(first, stats):
        """Today's numbers for the landing page.

        Machine 2 counts a piece as soon as it is scanned. Those still waiting are shown apart, so
        that "tested" only holds pieces with a result. Yield is passed over tested; a piece on hold
        counts as tested, so the yield is never overstated.
        """
        if not isinstance(stats, dict):
            return None
        number = lambda key: stats.get(key) if type(stats.get(key)) is int else 0
        passed, failed, hold = number("passed"), number("failed"), number("hold")
        tested = passed + failed + hold
        waiting = None if first else number("waiting") + number("busy")
        return dict(scanned=None if first else tested + waiting, tested=tested, passed=passed, failed=failed,
                    hold=hold, waiting=waiting, yield_pct=round(100 * passed / tested, 1) if tested else None)

    @staticmethod
    def _latest(batch):
        """The last batch as eight slot verdicts for the landing page."""
        rows = batch.get("rows") if isinstance(batch, dict) else None
        if not isinstance(rows, list):
            return None
        slots = []
        for r in rows:
            if isinstance(r, dict):
                fine = r.get("status") in ("PASS", "OK")
                reason = "" if fine else str(r.get("reason") or "")
                slots.append(dict(slot=r.get("slot"), status=r.get("status"), short=limits.short(reason), reason=reason))
        return dict(cycle=batch.get("cycle"), state=batch.get("state"), slots=slots)

    @staticmethod
    def _devices(first, s):
        """Device tiles for the landing page. Each one only repeats what the station already knows."""
        gateway, auto = s["gateway"], s.get("auto") or {}
        def tile(name, kind, label):
            return dict(name=name, kind=kind, label=label)
        seen = auto.get("instrument")
        meter = tile("蓝牙仪器" if first else "内阻仪", "on" if seen is True else "off" if seen is False else "",
                     "可连接" if seen is True else "连不上" if seen is False else "未检查")
        plc = tile("PLC", "on" if gateway["plc"] else "wait" if gateway["running"] else "",
                   "已连接" if gateway["plc"] else "等待连接" if gateway["running"] else "接口未开启")
        if not first:
            return [meter, plc]
        batch = s.get("latest") or {}
        rows = [r for r in batch.get("rows") or [] if isinstance(r, dict)]
        # Only what the last batch shows: a reason naming the board or the meter, or a voltage that was read.
        failed = any(word in str(r.get("reason", "")) for r in rows for word in ("八选一", "JS320", "USB"))
        read = any(type(r.get("volts")) in (int, float) for r in rows)
        capture = tile("电压仪器与八选一板", "off" if failed else "on" if read else "",
                       "上批采集异常" if failed else "上批采集正常" if read else "尚无电压读数")
        printer = s.get("printer") or {}
        ink = tile("喷码机", "off" if printer.get("blocked") else "on" if s.get("print_enabled") else "",
                   "有任务待核对" if printer.get("blocked") else "已授权发送" if s.get("print_enabled") else "未发送")
        enabled = bool(s["config"].get("verify_ip")) or s["config"].get("verify_protocol") == "ws"
        check = tile("复检设备", "on" if gateway.get("verify") else "wait" if enabled and gateway["running"] else "",
                     "已连接" if gateway.get("verify") else "等待连接" if enabled and gateway["running"]
                     else "未启用" if not enabled else "接口未开启")
        return [meter, capture, plc, ink, check]

    def settings(self):
        result = dict(mode=self.mode, radio_mode=self.radio_mode, token=self.panel.token, stamp=revision(self.base),
                      active=not isinstance(self.panel, Empty), version=self.version, notice=self.notice)
        for name in (M1, M23, CMW):
            try:
                data = read(self.base, name)
                if name == M1:
                    result["m1"] = fields(data, BOARD | RADIO | {"attenuation_db"})
                    result["identify_trigger_s"] = data.get("identify_trigger_s", m1_live.IDENTIFY_TRIGGER_S)
                    result["identify_rx"] = data.get("identify_rx", m1_live.IDENTIFY_RX.copy())
                    result["m1"]["manual_trigger_retries"] = data.get("manual_trigger_retries", m1_live.MANUAL_TRIGGER_RETRIES)
                    result["m1"]["rx"] = data.get("rx", m1_live.DEFAULT_RX.copy())
                    result["identify_routing"] = dict(ID_ONLY)
                elif name == M23:
                    result["hp"] = fields(data["hp"], HP)
                    result["cmw"] = fields(data["cmw"], POWER)
                else:
                    result["profile"] = fields(data, PROFILE)
            except (KeyError, AttributeError, OSError, ValueError) as e:
                result["notice"] += f" {name} 读取失败，请从本机备份恢复。{e}"
        return result

    def state(self):
        state = self.panel.state()
        if "machine" in state:
            p = self.panel
            while (p.results / "batches" / f"M{p.machine}-{p.next_cycle}").exists():
                p.next_cycle += 1
            state.update(mode=self.mode, available=p.available, version=self.version, nextCycle=p.next_cycle)
        return state

    def save(self, data):
        mode = data["mode"]
        with TemporaryDirectory(dir=self.base, prefix=".setup-") as folder:
            tmp = Path(folder)
            _, changes = stage(self.base, tmp, mode, data["values"])
            radio = self.radio_mode
            if mode in ("rf", "combined", "identify"):
                radio = "identify" if mode == "identify" else "rf"
            (tmp / LAST).write_bytes(encode({"mode": mode, "radio_mode": radio}))
            if revision(self.base) != data["stamp"]:
                raise ValueError("另一窗口已修改设置，请刷新再保存")
            self.panel.release_usb()
            saved = {}
            try:
                for name in [*changes, LAST]:
                    dest = self.base / name
                    if dest.exists():
                        original = dest.read_bytes()
                        if original == (tmp / name).read_bytes():
                            continue
                        (tmp / (name + ".old")).write_bytes(original)
                    (tmp / name).replace(dest)
                    saved[name] = dest
                p = build_panel(self.base, mode, persistent=True)
                stamp = revision(self.base)
            except Exception:
                for name, dest in saved.items():
                    old = tmp / (name + ".old")
                    if old.exists():
                        old.replace(dest)
                    else:
                        dest.unlink(missing_ok=True)
                raise
        self.panel, self.mode, self.stamp, self.notice = p, mode, stamp, ""
        if self.line:
            self.line.shutdown()
        self.line = None
        self.radio_mode = radio

    def check(self, data):
        if data.get("stamp") != revision(self.base):
            raise ValueError("配置已更新，请刷新诊断页")
        encode(data)
        job = diagnostic.Job.fleet(self.base, self.version, data)
        self.panel.release_usb()
        job.start()
        self.job = job

    def release_meas1(self, data):
        """Called under operation_lock, with no production or diagnostic job active."""
        p = self.panel
        if self.mode != "identify" or p.machine != 1 or p.cfg.get("diagnostic_id_only") is not True:
            raise ValueError("仅一号机「仅验读码」可以释放 MEAS1")
        if p.busy:
            raise ValueError("正在测量，请等待本批结束")
        if set(data) != {"consent", "confirmed"} or data["confirmed"] is not True:
            raise ValueError("请先确认独占 CMP180，再释放 MEAS1")
        host, port = p.cfg["cmp_ip"], p.cfg.get("cmp_port", 5025)
        check_ip(host)
        now = datetime.now(timezone.utc)
        folder = p.results / "m1-maintenance"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"MEAS1-{now:%Y%m%dT%H%M%S%fZ}.json"
        record = dict(action="release_meas1", ccl_version=self.version, started=now.isoformat(),
                      cmp_ip=host, cmp_port=port)
        # Reserve the log before sending ABORt. Never allocate a measurement batch.
        log = path.open("xb")
        try:
            with log:
                try:
                    result = cmp180_live.release_measurement(host, port)
                except cmp180_live.CMP180Error as exc:
                    result = dict(exc.partial or {}, confirmed=False, reason=str(exc), trace=exc.trace)
                log.write(encode({**record, **result}))
        except OSError as exc:
            raise ValueError("操作已尝试，记录保存失败。请核对仪器状态，勿重复点击") from exc
        if not result["confirmed"]:
            raise ValueError(f"未确认 MEAS1 释放。{result['reason']}（{path.name}）")
        return dict(confirmed=True, state=result["state"], log=path.name,
                    message="MEAS1 已释放（OFF,ADJ,INV）。记录已保存到 Results/m1-maintenance。")


class DeskHandler(LiveHandler):
    def panel_state(self):
        if self.server.mode == "voltage" and self.server.panel.usb_session is not None:
            return self.server.state()
        return super().panel_state()

    def page(self, name):
        html = Path(__file__).with_name(name + ".html").read_text("utf8")
        controls = Path(__file__).with_name("session.html").read_text("utf8")
        if name in ("setup", "live_panel"):
            controls += Path(__file__).with_name("usb_test.html").read_text("utf8")
        if name not in ("m1_line", "m2_line", "home", "data"):
            html = html.replace("</html>", controls + "</html>")
        return self.reply(html.encode(), html=True)

    def line_get(self, machine):
        path, _, query = self.path.partition("?")
        try:
            with self.server.operation_lock:
                line = self.server.inspection() if machine == "m1" else self.server.paired()
                path = path[3:]
                if not path:
                    return self.page(machine + "_line")
                if path == "/state":
                    payload = line.state()
                elif path in ("/history", "/export"):
                    args = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                    if not set(args) <= {"day", "page"} or any(len(v) != 1 for v in args.values()):
                        raise ValueError("请检查日期与页号")
                    day = args["day"][0]
                    if path == "/history":
                        payload = line.store.history(day, int(args.get("page", ["1"])[0]))
                    else:
                        payload = line.store.csv(day)
                else:
                    return self.reply({}, 404)
        except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
            return self.reply({"error": str(exc) if isinstance(exc, ValueError) else "请核对日期、文件和存储"}, 400)
        if path != "/export":
            return self.reply(payload)
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="Inspection_Report-{day}.csv"')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        return self.wfile.write(payload)

    def do_GET(self):
        d = self.server
        if not self.local():
            return self.reply({}, 403)
        if self.path in ("/m1", "/m2") or self.path.startswith(("/m1/", "/m2/")):
            return self.line_get(self.path[1:3])
        if self.path == "/diagnostics":
            return self.page("diagnostics")
        if self.path == "/home":
            return self.page("home")
        if self.path == "/home/state":
            with d.operation_lock:
                return self.reply(d.home())
        if self.path == "/data" or self.path.startswith("/data/"):
            return data_center.get(self)
        if self.path == "/traffic":
            job = d.job
            if not job or not job.ready:
                return self.reply({}, 404)
            return self.reply({"events": job.events})
        if self.path.partition("?")[0] == "/setup" or (self.path == "/field" and isinstance(d.panel, Empty)):
            return self.page("setup")
        if self.path == "/field":
            return self.page("live_panel")
        if self.path in ("/settings", "/state", "/diagnosis"):
            with d.operation_lock:
                if self.path == "/settings":
                    return self.reply(d.settings())
                if self.path == "/state":
                    return self.reply(d.state())
                return self.reply(d.job.state() if d.job else {})
        if self.path.startswith("/usb-wave/"):
            job = d.job
            if not job or not job.ready or self.path != "/usb-wave/" + job.key:
                return self.reply({}, 404)
            wave = next((j.usb_wave for j in job.jobs if j.usb_wave), None)
            if not wave:
                return self.reply({}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.send_header("Content-Length", str(len(wave)))
            self.end_headers()
            return self.wfile.write(wave)
        if self.path.startswith("/download/"):
            job = d.job
            if not job or not job.ready or self.path != "/download/" + job.key:
                return self.reply({}, 404)
            payload = job.archive.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", 'attachment; filename="' + job.archive.name + '"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            return self.wfile.write(payload)
        super().do_GET()

    def action(self, data):
        d = self.server
        if d.closing:
            raise ValueError("工作台正在退出")
        if d.job and d.job.busy:
            raise ValueError("诊断运行中，请等待完成")
        if self.path.startswith(("/m1/", "/m2/")):
            line = d.inspection() if self.path.startswith("/m1/") else d.paired()
            line.action(self.path[4:], data)
            return self.reply(line.state())
        if self.path == "/data/open":
            return self.reply(data_center.open_folder(d, data))
        if d.line and d.line.worker:
            raise ValueError("产线工作台采集中，请等待结束")
        if d.line and d.line.gateway and self.path in ("/start", "/configure", "/diagnose", "/supplement",
                                                       "/api/release-meas1"):
            raise ValueError("请先在产线工作台关闭接口")
        if self.path == "/quit":
            if d.panel.busy or data.get("confirmed") is not True:
                raise ValueError("请先结束本批测试")
            d.panel.release_usb()
            if d.line:
                d.line.close()
            d.closing = True
            threading.Thread(target=d.shutdown, daemon=True).start()
            return self.reply({"ok": True})
        usb = getattr(d.panel, "usb_session", None)
        if usb is not None and usb.faulted:
            raise ValueError("JS320 释放异常，请退出工作台并检查设备后重启")
        if self.path in ("/configure", "/diagnose"):
            if d.panel.busy:
                raise ValueError("正在测量，请等待本批结束")
            if self.path == "/configure":
                d.save(data)
                return self.reply({"ok": True})
            d.check(data)
            return self.reply(d.job.state())
        if isinstance(d.panel, Empty):
            raise ValueError("请先保存设备设置")
        if self.path in ("/start", "/prepare-usb", "/api/release-meas1"):
            if data.get("consent") != d.mode or revision(d.base) != d.stamp:
                raise ValueError("请重新核对工位、接线和仪器授权")
        if self.path == "/api/release-meas1":
            return self.reply(d.release_meas1(data))
        if self.path in ("/prepare-usb", "/release-usb"):
            if d.panel.usb_session is None or data.get("confirmed") is not True:
                raise ValueError("请确认八选一电压采集和 JS320 独占操作")
            if self.path == "/prepare-usb":
                d.panel.prepare_usb()
            else:
                d.panel.release_usb()
            return self.reply(d.state())
        return super().action(data)


# The workbench answers at one fixed local address, so that pages can be bookmarked:
# /home, /m1, /m2, /field and /data. PLC and printer ports are set separately.
PORT = 8080


def occupant(port):
    """The version of a CCL workbench already answering on this port, or None for anything else."""
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/home/state", timeout=2) as reply:
            data = json.loads(reply.read(65536))
        version = data.get("version") if isinstance(data, dict) else None
        return version if isinstance(version, str) and data.get("machine") in (1, 2, 3, None) else None
    except (OSError, ValueError):
        return None


def wait_for_enter(text):
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            input(text)
        except (EOFError, KeyboardInterrupt):
            pass


def port_taken(port, auto, page, version):
    """Report why the fixed port could not be opened. Returns the process exit code."""
    other = occupant(port)
    if other is None:
        print(f"启动失败：本机 {port} 端口已被其他程序占用，工作台无法使用固定地址 127.0.0.1:{port}。", flush=True)
        print("请关闭占用该端口的程序后重新启动。", flush=True)
        print(f"临时改用其他端口：CCL-Field.exe desk --port {port + 1}（网页地址随之改变，收藏的地址需重新保存）。", flush=True)
        return 1
    print(f"127.0.0.1:{port} 上已有一个 CCL 工作台在运行（版本 {other}），它来自另一个文件夹。本次未启动新的。", flush=True)
    if other != version:
        print(f"注意：正在运行的是 {other}，本文件夹是 {version}。要换用本文件夹的版本，请先在网页点「退出」或关闭原窗口，再启动。", flush=True)
    show_workbench(f"127.0.0.1:{port}", auto, page)
    wait_for_enter("按回车关闭本提示，原工作台会继续运行。")
    return 0


def show_workbench(address, auto, page="/field"):
    url = f"http://{address}{page}"
    print(f"工作台地址  {url}", flush=True)
    if auto:
        try:
            if webbrowser.open(url):
                print("浏览器如未显示工作台，请将上面的网址复制到本机浏览器。", flush=True)
                return
        except (OSError, ValueError, webbrowser.Error):
            pass
        print("未能自动打开浏览器。", flush=True)
    print("请将上面的网址复制到本机浏览器。", flush=True)


@contextmanager
def instance(base, auto, page="/field"):
    if os.name != "nt":
        yield None
        return
    import msvcrt
    with (base / ".workbench.lock").open("a+b") as file:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            file.seek(1)
            addr = file.read(64).decode("ascii", "replace")
            match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", addr)
            if not match or int(match[1]) > 65535:
                raise ValueError("工作台启动中或目录已被占用，请检查原窗口，稍后重试") from None
            if not auto:
                raise ValueError(f"本目录已有工作台在运行。请使用原地址 http://{addr}/field") from None
            print("该目录已有工作台在运行，本次未启动新进程。请在网页上核对实际版本。", flush=True)
            if page != "/field":
                print("产线入口未生效。请在原工作台点「退出」后再启动，或在网页上启动自动生产。", flush=True)
            show_workbench(addr, auto, page)
            wait_for_enter("按回车关闭本提示，原工作台会继续运行。")
            yield False
            return
        yield file


def launch(args, version):
    parser = argparse.ArgumentParser(prog="desk", allow_abbrev=False)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--port", type=int, default=PORT, help=f"网页端口，默认固定为 {PORT}；0 为随机端口")
    parser.add_argument("--produce", action="store_true", help="产线入口：按已保存的设置进入自动生产")
    parser.add_argument("--machine", type=int, choices=(1, 2), default=1, help="产线入口对应的工位，默认一号机")
    parser.add_argument("--home", action="store_true", help="打开首页")
    options = parser.parse_args(args)
    produce = options.machine if options.produce else 0
    base = Path.cwd()
    page = "/home" if options.produce or options.home else "/field"
    with instance(base, not options.no_open, page) as lock:
        if lock is False:
            return 0
        try:
            workbench = Desk(base, version, options.port, produce=produce)
        except OSError as exc:
            # Only "address in use" is a port conflict (Windows reports 10048 or 10013).
            if not options.port or not (exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", 0) in (10048, 10013)):
                raise
            return port_taken(options.port, not options.no_open, page, version)
        with workbench as d:
            if lock:
                lock.seek(0)
                lock.truncate()
                lock.write(b" " + d.address.encode())
                lock.flush()
            print(f"CCL {version}   测试期间请保留此窗口。按 Ctrl+C 退出。", flush=True)
            if produce:
                print(f"{'一二'[produce - 1]}号机产线入口。" + (d.produce_note or "设置已加载，状态见网页。"), flush=True)
            show_workbench(d.address, not options.no_open, page)
            try:
                d.serve_forever()
            except KeyboardInterrupt:
                pass
    return 0
