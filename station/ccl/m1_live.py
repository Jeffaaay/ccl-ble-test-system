"""M1 field measurements. Explicit wiring profile, no PLC or print commands."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
import csv
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
from math import isfinite
from pathlib import Path
import re
import socket
import sqlite3
import sys
from time import monotonic
from uuid import uuid4

import numpy as np
import pyjoulescope_driver as js

from .cmp180_live import CMP180
from .cmp180_analysis import validate_limits
from .pulse_analysis import analyze_voltage

# The field build includes the same acquisition and board clients as the USB kit.
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench.switch_test import BOARD_VERSION, Link, PAIRS
from tools.js320.js320_test import Window, select_devices, VERSION as USB_VERSION
from tools.js320.voltage_plot import render_svg

# Firmware stops both paths at 1 second. Leave margin for STATUS and OFF.
HOLD_S = 0.82


class BoardSocket:
    """Preserve the bench client's framing while bounding each socket wait."""
    def __init__(self, sock):
        self.sock = sock
        self.deadline = None

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def settimeout(self, seconds):
        if self.deadline is not None:
            left = self.deadline - monotonic()
            if left <= 0:
                raise TimeoutError("切换板应答时间已用尽")
            seconds = min(seconds, left)
        self.sock.settimeout(seconds)


def read_settings(path):
    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("配置文件存在重复字段或槽位")
        return obj
    cfg = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    if not isinstance(cfg, dict):
        raise ValueError("请检查配置文件格式")
    if isinstance(cfg.get("tested_ids_db"), str) and cfg["tested_ids_db"]:
        dbfile = Path(cfg["tested_ids_db"])
        if dbfile.anchor and not dbfile.is_absolute():
            raise ValueError("请用完整路径或配置目录下的相对路径指定查重库")
        cfg["tested_ids_db"] = str((path.resolve().parent / dbfile).resolve())
    json.dumps(cfg, allow_nan=False)
    return cfg


def bank(slot):
    return "A" if slot <= 4 else "B"


def routes(slots, combined):
    """The single CMP measurement instance needs one fresh window per DUT."""
    for pair in PAIRS:
        group = tuple(s for s in pair if s in slots)
        if combined:
            for slot in group:
                yield (slot,)
        elif group:
            yield group


def validate(cfg, slots, mode):
    if mode not in ("probe", "voltage", "combined") or (mode == "probe" and slots):
        raise ValueError("模式或槽位参数错误")
    if not isinstance(cfg, dict) or cfg.get("board") != BOARD_VERSION:
        raise ValueError(f"仅支持 {BOARD_VERSION}。请核实板上接线和固件，勿直接改配置跳过核对。")
    IPv4Address(str(cfg["switch_ip"]))
    if mode == "probe":
        return
    if not slots or not all(type(s) is int and 1 <= s <= 8 for s in slots) or len(set(slots)) != len(slots):
        raise ValueError("请选择 1–8 中不重复的实际槽位")
    serials = [cfg["serials"][b] for b in sorted(set(map(bank, slots)))]
    if not all(isinstance(sn, str) and re.fullmatch(r"[A-Za-z0-9_-]+", sn) for sn in serials):
        raise ValueError("请填写所选 A/B 对应仪器序列号")
    if len({sn.upper() for sn in serials}) != len(serials):
        raise ValueError("两组不能使用同一台仪器")
    for name in ("reference_ma", "resistance_max_ohm"):
        n = cfg[name]
        if type(n) not in (int, float) or not isfinite(n) or n <= 0:
            raise ValueError("参考电流及电阻上限须为有限正数")
    if mode == "combined":
        validate_limits(cfg.get("limits"))
        port = cfg.get("cmp_port", 5025)
        trigger = cfg.get("trigger_s", .4)
        if type(port) is not int or not 1 <= port <= 65535 or type(trigger) not in (float, int) or not 0 < trigger < HOLD_S:
            raise ValueError("射频通信端口或触发时间错误")
        if not isinstance(cfg.get("tested_ids_db", ""), str):
            raise ValueError("历史查重文件应为本地路径或空字符串")
        IPv4Address(str(cfg["cmp_ip"]))
        if cfg["cmp_ip"] == cfg["switch_ip"]:
            raise ValueError("射频仪和切换板地址重复")
        ports = [cfg["rf_ports"][str(s)] for s in slots]
        if not all(isinstance(p, str) and re.fullmatch(r"RF[12]\.[1-8]", p) for p in ports):
            raise ValueError("请按实际线束填写各槽位射频口")
        if len(ports) != len(set(ports)):
            raise ValueError("不同槽位配置了同一射频口")
        for s in slots:
            db = cfg["attenuation_db"][str(s)]
            if type(db) not in (int, float) or not 0 <= db <= 100:
                raise ValueError("各口衰减量必须为 0–100 dB")


class FreshWindow(Window):
    """Ignore queued blocks acquired before READY. Never infer timing from USB arrival alone."""

    def __init__(self, path, after):
        super().__init__(path)
        self.after = after
        self.first_utc = None
        self.last_block_utc = None

    def receive(self, topic, block):
        if self.done.is_set():
            return
        try:
            utc = block["utc"]
            if isinstance(utc, bool) or not isinstance(utc, (int, np.integer)):
                raise ValueError("无效采样时间")
            utc = int(utc)
            if utc < self.after:
                if self.first is None:
                    return
                raise ValueError("采集中出现早于选通的数据")
            if utc > int(js.time64.now()) + js.time64.MILLISECOND * 10:
                raise ValueError("仪器时间晚于电脑，请检查时钟同步")
            if self.last_block_utc is not None and utc < self.last_block_utc:
                raise ValueError("采样时间倒退")
            if self.first is None:
                self.first_utc = utc
            self.last_block_utc = utc
        except Exception as exc:
            self.error = f"采样时间异常 {exc}"
            self.done.set()
            return
        super().receive(topic, block)


@contextmanager
def streams(driver, paths):
    # Open and warm the USB connections outside the selector watchdog.
    with ExitStack() as stack:
        for path in paths.values():
            stack.enter_context(driver.open(path, mode="restore"))
            ctrl = path + "/s/v/ctrl"
            active = driver.query(ctrl)
            if active not in (0, 1):
                raise ValueError("无法确定 USB 电压流状态")
            if not active:
                stack.callback(driver.publish, ctrl, 0)
                driver.publish(ctrl, 1)
        yield


def capture(link, driver, paths, seq, group, cfg, rf, event, windows):
    if rf is not None:
        if len(group) != 1:
            raise ValueError("一台射频测量实例每次测一个槽位")
        key = str(group[0])
        port, attenuation = cfg["rf_ports"][key], cfg["attenuation_db"][key]
        rf.prepare(port, attenuation_db=attenuation)
    addr = {bank(s): s for s in group}
    target = f"{seq} {addr.get('A', 0)} {addr.get('B', 0)}"
    start = monotonic()
    end = start + HOLD_S
    event.update(target=target, off_confirmed=False, hardware_synchronized=False)
    link.sock.deadline = min(end, start + .5)
    with ExitStack() as stack:
        try:
            event["ready"] = link.request("SELECT " + target, "READY " + target)
            after = int(js.time64.now())
            event.update(ready_time64=after, select_ms=round(1000 * (monotonic() - start), 3))
            windows.update({slot: FreshWindow(paths[bank(slot)], after) for slot in group})
            for w in windows.values():
                remaining = end - monotonic()
                if remaining <= 0:
                    raise TimeoutError("选通剩余时间不足，未订阅电压")
                stack.enter_context(driver.subscribe(w.topic, "pub", w.receive, timeout=remaining))
            if rf is not None:
                budget = end - monotonic()
                if budget < .20:
                    raise TimeoutError("选通剩余时间不足，未发起射频测试")
                event["rf_start_time64"] = int(js.time64.now())
                try:
                    event["rf"] = rf.measure(port, attenuation_db=attenuation, budget_s=budget)
                finally:
                    event["rf_end_time64"] = int(js.time64.now())
                if event["rf"].get("port") != port:
                    raise ValueError("返回的射频口不匹配")
            for w in windows.values():
                if not w.done.wait(max(0, end - monotonic())):
                    raise TimeoutError(f"{w.serial} 选通后缺少新数据，收到 {w.count} 点")
                w.validate()
            if monotonic() > end:
                raise TimeoutError("本次测量超过选通时间预算")
            link.sock.deadline = start + .89
            event["status"] = link.request("STATUS", "STATUS READY " + target)
            if monotonic() > link.sock.deadline:
                raise TimeoutError("选通状态确认超时")
            # OFF before unsubscription, waveform processing and disk I/O.
            link.sock.deadline = start + .96
            link.request("OFF", "OFF")
            if monotonic() > link.sock.deadline:
                raise TimeoutError("关断应答超时")
            event["off_confirmed"] = True
        finally:
            link.sock.deadline = None
            if not event["off_confirmed"]:
                link.abort()
            event["elapsed_ms"] = round(1000 * (monotonic() - start), 3)
    link.request("STATUS", "STATUS IDLE 0 0 0")
    return windows


def evaluate(rf, pulse):
    if rf is None:
        return "HOLD", "只测电压，不作整片判定"
    tag = rf.get("tag_id")
    if not isinstance(tag, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", tag) or tag == "000000000000":
        return "HOLD", "未确认标签身份"
    if rf["status"] == "NG":
        return "NG", rf["reason"]
    if rf["status"] != "OK" or rf["state"] != "RUN_PASS":
        return "HOLD", rf["reason"]
    if pulse["status"] != "ok" or pulse["overall"] not in ("PASS", "FAIL"):
        return "HOLD", pulse["detail"]
    if pulse["baseline_v"] <= 0 or any(p["v_min"] <= 0 for p in pulse["pulses"]):
        return "HOLD", "直流基线或发射电压非正，核对极性及测量方式"
    if pulse["overall"] == "FAIL":
        return "NG", "发射压降计算电阻超限"
    return "OK", "射频和压降电阻通过"


def save_incomplete(folder, event, windows):
    """Keep completed USB data for debugging, never bind an aborted selection to a product."""
    diagnostics = event["incomplete_usb"] = []
    for slot, w in windows.items():
        item = dict(slot=slot, serial=w.serial, count=w.count, first_utc=w.first_utc)
        diagnostics.append(item)
        try:
            w.validate()
            path = folder/f"UNVERIFIED-slot-{slot}-{w.serial}.npy"
            np.save(path, w.data, allow_pickle=False)
            item["diagnostic_only"] = path.name
        except (OSError, ValueError, TimeoutError) as exc:
            item["error"] = str(exc)


def check_history(db, parts):
    for p in parts.values():
        if p.get("rf_state") not in ("RUN_PASS","RUN_FAIL") or not p.get("tag_id"):
            continue
        query = "SELECT 1 FROM tested_ids WHERE device_id = ? COLLATE NOCASE LIMIT 1"
        p["history_match"] = db.execute(query, (p["tag_id"],)).fetchone() is not None
        if p["history_match"] and p["status"] != "HOLD":
            p.update(status="NG", reason="E105 历史已测编号重复")


def run_groups(link, driver, paths, rf, cfg, report, folder):
    parts = report["slots"]
    for seq, group in enumerate(routes(parts, rf is not None), 1):
        event = {"seq": seq, "slots": list(group)}
        report["events"].append(event)
        windows = {}
        try:
            capture(link, driver, paths, seq, group, cfg, rf, event, windows)
        except (Exception, KeyboardInterrupt):
            save_incomplete(folder, event, windows)
            raise
        for slot, w in windows.items():
            p = parts[slot]
            p.update(seq=seq, serial=w.serial, rate=w.rate, step=w.step,
                     first=w.first, first_utc=w.first_utc, count=w.count,
                     last_utc=w.first_utc + round((w.count-1) * (1 << 30) / 1000000),
                     min_v=float(w.data.min()), max_v=float(w.data.max()))
            stem = f"slot-{slot}-{w.serial}"
            np.save(folder / (stem + ".npy"), w.data, allow_pickle=False)
            (folder / (stem + ".svg")).write_text(render_svg(w.serial, w.data, False), encoding="utf8")
            p["waveform"] = stem + ".npy"
            p["pulse"] = analyze_voltage(w.data, assumed_current_ma=cfg["reference_ma"],
                                         fail_threshold_ohm=cfg["resistance_max_ohm"])
            result = event.get("rf")
            if result:
                p["tag_id"] = (result.get("tag_id") or "").lower()
                p["port"] = result["port"]
                p["rf_state"] = result["state"]
            p["status"], p["reason"] = evaluate(result, p["pulse"])
    ids = Counter(p["tag_id"] for p in parts.values() if p.get("tag_id"))
    for p in parts.values():
        if ids[p.get("tag_id")] > 1:
            p.update(status="HOLD", reason="同批不同槽位读到相同 ID，请检查串读")


def execute(cfg, mode, slots, cycle, out):
    if type(cycle) is not int or not 1 <= cycle <= 0x7fffffff:
        raise ValueError("批号超出范围")
    validate(cfg, slots, mode)
    folder = out / f"M1-{cycle}-{mode}-{uuid4().hex[:10]}"
    folder.mkdir(parents=True)
    parts = {slot: dict(slot=slot, status="HOLD", reason="未完成") for slot in slots}
    report = dict(machine=1, cycle=cycle, mode=mode, config=cfg, usb_version=USB_VERSION,
                  started=datetime.now(timezone.utc).isoformat(), events=[], slots=parts,
                  automatic_release=False, errors=[], time_unit="Joulescope time64")
    start = monotonic()
    try:
        with ExitStack() as stack:
            history = None
            if mode == "combined" and cfg.get("tested_ids_db"):
                dbfile = Path(cfg["tested_ids_db"]).resolve(strict=True)
                history = stack.enter_context(closing(sqlite3.connect(dbfile.as_uri()+"?mode=ro",uri=True)))
                history.execute("PRAGMA trusted_schema=OFF")
                history.execute("SELECT device_id FROM tested_ids LIMIT 0")
            report["history_check"] = history is not None
            # Verify identity before any SELECT or any RF setup.
            sock = stack.enter_context(socket.create_connection((cfg["switch_ip"], 5500), timeout=2))
            link = Link(BoardSocket(sock))
            report["board"] = link.request("HELLO", "HELLO " + cfg["board"])
            report["initial"] = link.request("STATUS", "STATUS IDLE 0 0 0")
            print(report["board"], report["initial"], flush=True)
            if mode != "probe":
                driver = stack.enter_context(js.Driver())
                banks = sorted(set(map(bank, slots)))
                devices = select_devices(driver.device_paths(), [cfg["serials"][b] for b in banks])
                paths = {b: dev.path for b, dev in zip(banks, devices)}
                stack.enter_context(streams(driver, paths))
                rf = None
                if mode == "combined":
                    rf = stack.enter_context(CMP180(cfg["cmp_ip"], port=cfg.get("cmp_port", 5025),
                                                    trigger_s=cfg.get("trigger_s", 0.4),
                                                    limits=cfg.get("limits")))
                    report["identity"] = rf.identity
                run_groups(link, driver, paths, rf, cfg, report, folder)
                if history is not None:
                    check_history(history, parts)
    except (Exception, KeyboardInterrupt) as exc:
        report["errors"].append(f"{type(exc).__name__} {exc}")
        if hasattr(exc, "partial"):
            report["rf_error"] = exc.partial
        for part in parts.values():
            if "pulse" in part:
                part["before_abort"] = {"status":part["status"], "reason":part["reason"]}
            part.update(status="HOLD", reason="本批未完成，请核实接线和设备状态")
    report["elapsed_ms"] = round(1000 * (monotonic() - start), 3)
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf8")
    print(folder.resolve())
    with (folder / "summary.csv").open("w", encoding="utf-8-sig", newline="") as f:
        table = csv.writer(f)
        table.writerow(["cycle", "slot", "tag_id", "serial", "port", "min_V", "max_V", "R_ohm",
                        "rf_state", "resistance_state", "history_match", "status", "reason"])
        for p in parts.values():
            row = [cycle, p["slot"], p.get("tag_id"), p.get("serial"), p.get("port"),
                   p.get("min_v"), p.get("max_v"), p.get("pulse", {}).get("r_avg_ohm"), p.get("rf_state"),
                   p.get("pulse", {}).get("overall") or p.get("pulse", {}).get("status"),
                   p.get("history_match"), p["status"], p["reason"]]
            table.writerow(row)
            print(*row)
    for error in report["errors"]:
        print(error, file=sys.stderr)
    return int(bool(report["errors"]) or
               (mode == "combined" and any(p["status"] == "HOLD" for p in parts.values())))


def main(argv=None):
    parser = argparse.ArgumentParser(description="一号机独立联调，不触发 PLC 或喷码", allow_abbrev=False)
    parser.add_argument("mode", choices=("probe", "voltage", "combined"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cycle", type=int, required=True)
    parser.add_argument("--slots", type=int, nargs="+", default=[])
    parser.add_argument("--out", type=Path, default=Path("data/m1"))
    parser.add_argument("--confirm-wiring", action="store_true", help="确认板型、接线和测试台已准备好")
    parser.add_argument("--confirm-rf-reset", action="store_true", help="允许初始化专用 CMP180 并复位")
    a = parser.parse_args(argv)
    if a.cycle < 1 or not a.confirm_wiring or (a.mode == "combined" and not a.confirm_rf_reset):
        parser.error("须提供正数批号，确认板卡接线，联测还须确认射频仪复位")
    if a.mode == "probe" and a.slots:
        parser.error("通信检查模式无需选择槽位")
    return execute(read_settings(a.config), a.mode, a.slots, a.cycle, a.out)


if __name__ == "__main__":
    sys.exit(main())
