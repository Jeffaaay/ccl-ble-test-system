"""M1 field measurements. Explicit wiring profile, no PLC or print commands."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import csv
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
from math import isfinite
from pathlib import Path
import re
import socket
from . import FIELD_VERSION, m1_clock, m1_rf_evidence, wire
import sqlite3
import sys
from threading import Event
from time import perf_counter as monotonic
from uuid import uuid4

import numpy as np
import pyjoulescope_driver as js

from .cmp180_live import CMP180, DEFAULT_RX, receiver_settings
from .cmp180_routing import ID_ONLY
from .cmp180_analysis import validate_limits
from .limits import above
from .pulse_analysis import analyze_voltage, INVALID
from .plc import Frame, Kind, handshake_preview
from .workflow import result_for

# The field build includes the same acquisition and board clients as the USB kit.
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench.switch_test import BOARD_VERSION, Link
from tools.js320.js320_test import Window, select_devices, VERSION as USB_VERSION
from tools.js320.voltage_plot import render_svg

# Firmware stops both paths at 1 second. Leave margin for STATUS and OFF.
HOLD_S = 0.82
EIGHT_TO_ONE = "8TO1 0.1.0"
IDENTIFY_RX = {"threshold": -32, "enpower": 0}
IDENTIFY_TRIGGER_S = 1.0
MANUAL_TRIGGER_RETRIES = 1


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


def output_for(cfg, slot):
    if cfg["board"] == EIGHT_TO_ONE:
        return "P6"
    return "A" if slot <= 4 else "B"


def target_for(cfg, seq, slot):
    # 8TO1 has a single output. The last field is reserved and always zero.
    return f"{seq} 0 {slot}" if output_for(cfg, slot) == "B" else f"{seq} {slot} 0"


def validate_switch(cfg, slots, mode):
    """Do not infer PCB topology from the number of USB instruments."""
    if cfg.get("board") not in (BOARD_VERSION, EIGHT_TO_ONE):
        raise ValueError(f"请核对实板及固件。仅支持 {EIGHT_TO_ONE} 或 {BOARD_VERSION}。")
    IPv4Address(str(cfg["switch_ip"]))
    if mode == "probe":
        return
    serials = cfg["serials"]
    if not isinstance(serials, dict):
        raise ValueError("请在 serials 里填写实际仪表序列号")
    a, b = serials.get("A"), serials.get("B")
    if cfg["board"] == EIGHT_TO_ONE:
        if a or b or not isinstance(serials.get("P6"), str) or not re.fullmatch(r"[A-Za-z0-9_-]+", serials["P6"]):
            raise ValueError("八选一板只填 serials.P6 对应的一台 JS320，A、B 留空")
        return
    if serials.get("P6"):
        raise ValueError("2EN 双输出板只使用 A、B，请清空 P6 并核对板型")
    if a and b and str(a).upper() == str(b).upper():
        raise ValueError("原板两组不能填同一台 JS320。单台只填实际接线的组。")
    for group in {output_for(cfg, s) for s in slots}:
        sn = serials.get(group)
        if not isinstance(sn, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", sn):
            raise ValueError(f"{group} 组未绑定 JS320。2EN 板单台仅测接好的组。")


def validate(cfg, slots, mode):
    if not isinstance(cfg, dict) or mode not in ("probe", "voltage", "combined", "rf") or (mode == "probe" and slots):
        raise ValueError("模式或槽位参数错误")
    if mode == "probe":
        return validate_switch(cfg, slots, mode)
    if not slots or not all(type(s) is int and 1 <= s <= 8 for s in slots) or len(set(slots)) != len(slots):
        raise ValueError("请选择 1–8 中不重复的实际槽位")
    if mode != "rf":
        validate_switch(cfg, slots, mode)
        for name in ("reference_ma", "resistance_max_ohm"):
            n = cfg[name]
            if type(n) not in (int, float) or not isfinite(n) or n <= 0:
                raise ValueError("参考电流及电阻上限须为有限正数")
    if mode == "combined":
        retries = cfg.get("manual_trigger_retries", MANUAL_TRIGGER_RETRIES)
        if type(retries) is not int or not 0 <= retries <= 2:
            raise ValueError("手动联测码 6 重试次数须为 0–2 的整数")
    if mode in ("combined", "rf"):
        validate_limits(cfg.get("limits"))
        receiver_settings(cfg.get("rx", DEFAULT_RX))
        port = cfg.get("cmp_port", 5025)
        trigger = cfg.get("trigger_s", .4)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("射频通信端口错误")
        identify = mode == "rf" and cfg.get("diagnostic_id_only") is True
        if type(trigger) not in (float, int) or not (0 < trigger <= 1.0 if identify else 0 < trigger < HOLD_S):
            raise ValueError("仅验读码单频道触发时间应大于 0 且不超过 1 秒" if identify else
                             "联测及功率测试的触发时间应大于 0 且小于 0.82 秒")
        if not isinstance(cfg.get("tested_ids_db", ""), str):
            raise ValueError("历史查重文件应为本地路径或空字符串")
        IPv4Address(str(cfg["cmp_ip"]))
        if cfg["cmp_ip"] == cfg.get("switch_ip"):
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
            if identify and db != 0:
                raise ValueError("仅验读码的外部衰减须为 0 dB")


# Admit two increasing, recent voltage blocks before the first 8TO1 SELECT.
# Warm-up data never belongs to a part, even when the first slot is empty.
WARMUP_S = 1.5
MAX_LEAD = js.time64.MILLISECOND * 10


class _BlockClock:
    def __init__(self, after):
        self.after = after
        self.stats = dict(blocks=0, stale=0, future=0, clock=m1_clock.SOURCE)

    def check(self, block):
        stats = self.stats
        stats["blocks"] += 1
        now = m1_clock.now()
        utc = block["utc"]
        if isinstance(utc, bool) or not isinstance(utc, (int, np.integer)):
            raise ValueError("无效采样时间")
        utc = int(utc)
        lead_ms = round((utc - now) * 1000 / (1 << 30), 4)
        stats.setdefault("first_delta_ms", lead_ms)
        stats["last_delta_ms"] = lead_ms
        stats["max_delta_ms"] = max(lead_ms, stats.get("max_delta_ms", lead_ms))
        stats["last_utc"] = utc
        if utc < self.after:
            stats["stale"] += 1
            return utc, "stale"
        if utc > now + MAX_LEAD:
            stats["future"] += 1
            return utc, "future"
        return utc, ""


def _sample_block(expected, topic, block, stats):
    """Use the device sample counter as a sequence number, never as wall time."""
    stats["blocks"] += 1
    if topic != expected or block["field_id"] != js.Field.VOLTAGE:
        raise ValueError("JS320 电压来源异常")
    fields = (block["sample_rate"], block["decimate_factor"], block["sample_id"])
    if any(isinstance(v, bool) or not isinstance(v, (int, np.integer)) for v in fields):
        raise ValueError("JS320 采样编号或时基无效")
    rate, step, start = map(int, fields)
    data = block["data"]
    if (step < 1 or rate != 1000000 * step or start < 0
            or not isinstance(data, np.ndarray) or data.ndim != 1
            or data.dtype != np.float32 or not data.size):
        raise ValueError("JS320 需要有效的 1 MS/s 电压数据")
    utc = block.get("utc")
    if isinstance(utc, (int, np.integer)) and not isinstance(utc, bool) and -(1 << 63) <= int(utc) < 1 << 63:
        utc = int(utc)
        stats["last_utc"] = utc
        stats["last_delta_ms"] = round((utc - m1_clock.now()) * 1000 / (1 << 30), 3)
    else:
        utc = None
    return start, step, start + data.size * step, utc


class _StreamStart:
    def __init__(self, path):
        self.topic = path + "/s/v/!data"
        self.stats = dict(blocks=0, clock="perf_counter")
        self.previous = None
        self.ready = Event()
        self.error = ""

    def receive(self, topic, block):
        if self.ready.is_set():
            return
        try:
            start, step, end, _ = _sample_block(self.topic, topic, block, self.stats)
            if self.previous == (start, step):
                self.stats.update(stable=True, next_id=end, step=step)
                self.ready.set()
            self.previous = end, step
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            self.error = f"JS320 预热数据异常，{exc}"
            self.ready.set()

    def wait(self, deadline):
        if not self.ready.wait(max(0, deadline - monotonic())) or monotonic() > deadline:
            if not self.stats["blocks"]:
                raise TimeoutError("JS320 预热未收到数据，未选通板卡")
            raise TimeoutError("JS320 预热未收到连续的两块电压数据，未选通板卡")
        if self.error:
            raise ValueError(self.error)


class RoutedWindow(Window):
    """8TO1 only. Subscribe after a blocking stream restart following READY."""

    def __init__(self, path, previous):
        super().__init__(path)
        self.stats = dict(clock="perf_counter", blocks=0, discarded=0)
        self.previous = previous
        self.first_utc = None

    def receive(self, topic, block):
        if self.done.is_set():
            return
        try:
            start, step, end, utc = _sample_block(self.topic, topic, block, self.stats)
            if not self.stats["discarded"]:
                if step != self.previous["step"] or start < self.previous["next_id"]:
                    raise ValueError("采样编号回退或时基变化，无法确认当前槽位")
                # Discard the entire transition block, including any partial USB frame.
                self.stats.update(discarded=1, boundary_id=end, step=step)
                return
            if self.first is None:
                if (start, step) != (self.stats["boundary_id"], self.stats["step"]):
                    raise ValueError("选通后采样编号不连续")
                self.first_utc = utc
            self.stats["next_id"] = end
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            self.done.set()
            return
        super().receive(topic, block)


class FreshWindow(Window):
    """Ignore queued blocks acquired before READY. Never infer timing from USB arrival alone."""

    def __init__(self, path, after):
        super().__init__(path)
        self.clock = _BlockClock(after)
        self.first_utc = None
        self.last_block_utc = None

    def receive(self, topic, block):
        if self.done.is_set():
            return
        try:
            utc, issue = self.clock.check(block)
            if issue == "stale":
                if self.first is None:
                    return
                raise ValueError("采集中出现早于选通的数据")
            if issue == "future":
                raise ValueError(f"采样时间超前 {self.clock.stats['last_delta_ms']} ms，请检查时钟同步")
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
def streams(driver, paths, removed=None, *, warmup=None):
    # Open and warm the USB connections outside the selector watchdog.
    with ExitStack() as stack:
        for path in paths.values():
            stack.enter_context(wire.usb("open", driver.open, path, mode="restore"))
            ctrl = path + "/s/v/ctrl"
            active = wire.usb("query", driver.query, ctrl)
            if active not in (0, 1):
                raise ValueError("无法确定 USB 电压流状态")
            with ExitStack() as startup:
                if warmup is not None:
                    startup.enter_context(_timed_ms(warmup, "usb_warmup_ms"))
                    probe = _StreamStart(path)
                    warmup["usb_warmup"] = probe.stats
                    deadline = monotonic() + WARMUP_S
                    startup.enter_context(wire.usb("subscribe", driver.subscribe, probe.topic, "pub",
                                                   probe.receive, timeout=WARMUP_S))
                if active and warmup is not None:
                    def resume(topic=ctrl):
                        if (removed is None or not removed.is_set()) and not driver.query(topic):
                            wire.usb("publish", driver.publish, topic, 1)
                    stack.callback(resume)
                if not active:
                    def restore(topic=ctrl):
                        if removed is None or not removed.is_set():
                            wire.usb("publish", driver.publish, topic, 0)
                    stack.callback(restore)
                    wire.usb("publish", driver.publish, ctrl, 1)
                if warmup is not None:
                    probe.wait(deadline)
        yield


@contextmanager
def _timed_ms(record, key):
    start = monotonic()
    try:
        yield
    finally:
        record[key] = round((monotonic() - start) * 1000, 3)


@contextmanager
def _acquiring(record, device, errors=(OSError, RuntimeError, ValueError)):
    try:
        yield
    except errors as exc:
        if not isinstance(exc, InterruptedError):
            record["acquisition_error"] = f"{device} 采集失败，{type(exc).__name__} {exc}".strip()
        raise


def _off(link, event, start):
    link.sock.deadline = start + .96
    with _timed_ms(event, "off_ms"):
        link.request("OFF", "OFF")
    if monotonic() > link.sock.deadline:
        raise TimeoutError("关断应答超时")
    event["off_confirmed"] = True


def _idle(link, event):
    with _timed_ms(event, "idle_ms"):
        event["idle"] = link.request("STATUS", "STATUS IDLE 0 0 0")


def capture(link, driver, paths, seq, slot, cfg, rf, event, windows, *, confirm_abort=False, previous=None):
    if rf is not None:
        key = str(slot)
        port, attenuation = cfg["rf_ports"][key], cfg["attenuation_db"][key]
        with _acquiring(event, "CMP180"):
            # Keep the confirmed settings even if the selector fails before INIT.
            event["rf_setup"] = rf.prepare(port, attenuation_db=attenuation)
    output = output_for(cfg, slot)
    target = target_for(cfg, seq, slot)
    routed = cfg["board"] == EIGHT_TO_ONE
    if routed:
        ctrl = paths[output] + "/s/v/ctrl"
        # Stop and drain the preceding stream before starting the selector watchdog.
        with _acquiring(event, "JS320"), _timed_ms(event, "stream_stop_ms"):
            wire.usb("publish", driver.publish, ctrl, 0, timeout=.5)
    start = monotonic()
    end = start + HOLD_S
    event.update(target=target, off_confirmed=False, hardware_synchronized=False)
    link.sock.deadline = min(end, start + .5)
    with ExitStack() as stack:
        try:
            event["ready"] = link.request("SELECT " + target, "READY " + target)
            ready = monotonic()
            event.update(ready_time64=m1_clock.now(), ready_mono=ready, select_ms=round(1000 * (ready - start), 3))
            if routed:
                with _acquiring(event, "JS320"), _timed_ms(event, "stream_start_ms"):
                    remaining = end - monotonic()
                    if remaining <= .2:
                        raise TimeoutError("选通剩余时间不足，未启动电压流")
                    wire.usb("publish", driver.publish, ctrl, 1, timeout=remaining - .2)
                event["stream_mono"] = monotonic()
                windows[slot] = RoutedWindow(paths[output], previous)
                event["usb_clock"] = windows[slot].stats
            else:
                windows[slot] = FreshWindow(paths[output], event["ready_time64"])
                event["usb_clock"] = windows[slot].clock.stats
            with _acquiring(event, "JS320"), _timed_ms(event, "subscribe_ms"):
                for w in windows.values():
                    remaining = end - monotonic()
                    if remaining <= 0:
                        raise TimeoutError("选通剩余时间不足，未订阅电压")
                    stack.enter_context(wire.usb("subscribe", driver.subscribe, w.topic, "pub", w.receive, timeout=remaining))
            if rf is not None:
                with _acquiring(event, "CMP180"):
                    budget = end - monotonic()
                    if budget < .20:
                        raise TimeoutError("选通剩余时间不足，未发起射频测试")
                    event["rf_start_mono"] = monotonic()
                    event["rf_start_time64"] = m1_clock.now()
                    try:
                        # The selector releases at HOLD_S: the waveform read must fit into the budget.
                        event["rf"] = rf.measure(port, attenuation_db=attenuation, budget_s=budget,
                                                 hard_budget=True)
                        event.pop("rf_setup")
                    finally:
                        event["rf_end_mono"] = monotonic()
                        event["rf_end_time64"] = m1_clock.now()
                if event["rf"].get("port") != port:
                    raise ValueError("返回的射频口不匹配")
            with _acquiring(event, "JS320"), _timed_ms(event, "wait_ms"):
                for w in windows.values():
                    if not w.done.wait(max(0, end - monotonic())):
                        stats = event["usb_clock"]
                        raise TimeoutError(f"{w.serial} 选通后缺少新数据，收到 {w.count} 点，"
                                           f"回调 {stats['blocks']} 块，丢弃 {stats.get('discarded', stats.get('stale', 0))} 块")
                    w.validate()
                if monotonic() > end:
                    raise TimeoutError("本次测量超过选通时间预算")
            link.sock.deadline = start + .89
            with _timed_ms(event, "status_ms"):
                event["status"] = link.request("STATUS", "STATUS READY " + target)
            if monotonic() > link.sock.deadline:
                raise TimeoutError("选通状态确认超时")
            # OFF before unsubscription, waveform processing and disk I/O.
            _off(link, event, start)
        except Exception:
            if confirm_abort and event.get("acquisition_error"):
                try:
                    _off(link, event, start)
                    link.sock.deadline = None
                    _idle(link, event)
                except (OSError, ValueError) as error:
                    event["shutdown_error"] = str(error)
            raise
        finally:
            link.sock.deadline = None
            if not event["off_confirmed"]:
                link.abort()
            event["elapsed_ms"] = round(1000 * (monotonic() - start), 3)
    _idle(link, event)
    return windows


def evaluate(rf, pulse):
    if rf is None:
        if pulse.get("status") in INVALID:
            return "HOLD", pulse["detail"]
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
        # The verdict never depends on the wording: without both numbers the plain reason is used.
        ohms, limit = pulse.get("r_avg_ohm"), pulse.get("fail_threshold_ohm")
        if type(ohms) in (int, float) and type(limit) in (int, float):
            return "NG", above("压降电阻", ohms, limit, "Ω")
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


def radio_summary(result):
    power = {str(c["channel"]): c.get("nominal_power_dbm") for c in result.get("channels", [])
             if c.get("reliability") == 0 and c.get("tag_id") and c["tag_id"] == result.get("tag_id")}
    return dict(tag_id=(result.get("tag_id") or "").lower(), port=result["port"],
                rf_state=result["state"], power_dbm=power)


def _process_window(folder, slot, w, cfg, result, part, times):
    part.update(serial=w.serial, rate=w.rate, step=w.step,
                first=w.first, first_utc=w.first_utc, count=w.count,
                last_utc=None if w.first_utc is None else w.first_utc + round((w.count-1) * (1 << 30) / 1000000),
                min_v=float(w.data.min()), max_v=float(w.data.max()))
    stem = f"slot-{slot}-{w.serial}"
    with _timed_ms(times, "npy_ms"):
        np.save(folder / (stem + ".npy"), w.data, allow_pickle=False)
    part["waveform"] = stem + ".npy"
    with _timed_ms(times, "render_ms"):
        svg = render_svg(w.serial, w.data, False)
    with _timed_ms(times, "svg_write_ms"):
        (folder / (stem + ".svg")).write_text(svg, encoding="utf8")
    with _timed_ms(times, "analysis_ms"):
        part["pulse"] = analyze_voltage(w.data, assumed_current_ma=cfg["reference_ma"],
                                        fail_threshold_ohm=cfg["resistance_max_ohm"])
    if result:
        part.update(radio_summary(result))
    part["status"], part["reason"] = evaluate(result, part["pulse"])


def _merge_windows(pending):
    errors = []
    for future, (part, event, fields, times) in pending.items():
        try:
            future.result()
        except (Exception, KeyboardInterrupt) as exc:
            message = f"槽位 {part['slot']} 波形处理失败 {type(exc).__name__} {exc}"
            event["processing_error"] = message
            errors.append(message)
        part.update(fields)
        event.update(times)
    return errors


@contextmanager
def _window_worker(report, enabled):
    pending = {}
    if not enabled:
        yield None, pending
        return
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="M1-waveform") as worker:
            yield worker, pending
    except (Exception, KeyboardInterrupt):
        report["errors"].extend(_merge_windows(pending))
        raise
    errors = _merge_windows(pending)
    if errors:
        raise RuntimeError(" / ".join(errors))


def run_groups(link, driver, paths, rf, cfg, report, folder, stop=None, usb_session=None):
    parts = report["slots"]
    pipeline = report["mode"] == "voltage" and cfg["board"] == EIGHT_TO_ONE
    previous = usb_session.previous if usb_session is not None else report.get("usb_warmup")
    with _window_worker(report, pipeline) as (worker, pending):
        for seq, selected in enumerate(report.get("scan_order", sorted(parts)), 1):
            if stop is not None and stop.is_set():
                raise InterruptedError("已停止，不再测下一槽")
            if any(f.done() and f.exception() is not None for f in pending):
                break
            event = {"seq": seq, "slots": [selected]}
            report["events"].append(event)
            if report["mode"] == "rf":
                key = str(selected)
                port, db = cfg["rf_ports"][key], cfg["attenuation_db"][key]
                rf.prepare(port, attenuation_db=db)
                result = event["rf"] = rf.measure(port, attenuation_db=db, budget_s=6.0)
                if result.get("port") != port:
                    raise ValueError("返回的射频口不匹配")
                parts[selected].update(seq=seq, **radio_summary(result), reason="仅核对蓝牙读码，未补偿，不作功率验收" if cfg.get("diagnostic_id_only") else "仅测射频，未测电压")
                channels = result.get("channels", [])
                if ([c.get("channel") for c in channels] == [37, 38, 39]
                        and all(c.get("reliability") == 6 and not c.get("tag_id") for c in channels)):
                    parts[selected].update(no_trigger=True, reason="三频道均无有效读数（码 6），核对射频口和标签广播")
                continue
            windows = {}
            try:
                if usb_session is not None:
                    usb_session.check_connected()
                capture(link, driver, paths, seq, selected, cfg, rf, event, windows,
                        confirm_abort=report.get("plc_batch", False), previous=previous)
                if cfg["board"] == EIGHT_TO_ONE:
                    previous = event["usb_clock"]
                    if usb_session is not None:
                        usb_session.previous = previous
                if usb_session is not None:
                    usb_session.check_connected()
            except (Exception, KeyboardInterrupt):
                save_incomplete(folder, event, windows)
                raise
            for slot, w in windows.items():
                part = parts[slot]
                part["seq"] = seq
                if worker is None:
                    _process_window(folder, slot, w, cfg, event.get("rf"), part, event)
                    continue
                fields, times = {}, {}
                w.data.flags.writeable = False
                try:
                    future = worker.submit(_process_window, folder, slot, w, cfg, None, fields, times)
                except (Exception, KeyboardInterrupt):
                    save_incomplete(folder, event, windows)
                    raise
                pending[future] = part, event, fields, times
    if stop is not None and stop.is_set():
        raise InterruptedError("本批已停止")
    ids = Counter(p["tag_id"] for p in parts.values() if p.get("tag_id"))
    for p in parts.values():
        if ids[p.get("tag_id")] > 1:
            p.update(status="HOLD", reason="同批不同槽位读到相同 ID，请检查串读")


def _usb_paths(driver, cfg, banks, report):
    with _timed_ms(report, "usb_enumerate_ms"):
        devices = select_devices(wire.usb("device_paths", driver.device_paths), [cfg["serials"][b] for b in banks])
        return {b: dev.path for b, dev in zip(banks, devices)}


class VoltageSession:
    """Exclusive to one configured 8TO1 workbench. Never retains a sampling window."""

    def __init__(self):
        self.resources = None
        self.driver = self.path = None
        self.removed = Event()
        self.previous = self.preparation = None
        self.faulted = False

    @property
    def state(self):
        if self.faulted:
            return "fault"
        if self.resources is None:
            return "idle"
        return "removed" if self.removed.is_set() else "ready"

    def check_connected(self):
        if self.faulted:
            raise RuntimeError("JS320 释放异常，请退出工作台并检查设备")
        if self.removed.is_set():
            raise RuntimeError("JS320 已拔出或重新连接，请核对设备并重新准备")

    def close(self):
        resources, self.resources = self.resources, None
        self.driver = self.path = self.previous = self.preparation = None
        if resources is not None:
            try:
                resources.close()
            except BaseException:
                self.faulted = True
                raise

    def acquire(self, cfg, report):
        if cfg["board"] != EIGHT_TO_ONE:
            raise ValueError("仅八选一电压采集支持复用")
        report["usb_reused"] = self.resources is not None
        if self.faulted:
            raise RuntimeError("JS320 释放异常，请退出工作台并检查设备")
        if self.resources is not None:
            self.check_connected()
            paths = _usb_paths(self.driver, cfg, ["P6"], report)
            if paths["P6"] != self.path:
                raise RuntimeError("JS320 与已准备的设备不符")
            with _timed_ms(report, "usb_check_ms"):
                if self.driver.query(self.path + "/s/v/ctrl") != 1:
                    raise RuntimeError("JS320 电压流未运行，请重新准备")
            self.check_connected()
            if self.preparation is not None:
                report["usb_preparation"] = self.preparation
                self.preparation = None
            return self.driver, paths
        stack = self.resources = ExitStack()
        try:
            with _timed_ms(report, "usb_init_ms"):
                driver = stack.enter_context(js.Driver())
            removed = self.removed = Event()
            serial = cfg["serials"]["P6"].upper()

            def on_remove(path):
                if str(path).upper() == "U/JS320/" + serial:
                    removed.set()

            stack.enter_context(driver.device_watch(lambda path: None, on_remove))
            paths = _usb_paths(driver, cfg, ["P6"], report)
            self.check_connected()
            with _timed_ms(report, "usb_open_ms"):
                stack.enter_context(streams(driver, paths, removed, warmup=report))
            self.check_connected()
            self.previous = report["usb_warmup"]
            self.driver, self.path = driver, paths["P6"]
            return driver, paths
        except BaseException:
            self.close()
            raise

    def prepare(self, cfg):
        if self.resources is not None:
            raise ValueError("JS320 已准备，请先释放再重新准备")
        timing = {}
        with _timed_ms(timing, "usb_setup_ms"):
            self.acquire(cfg, timing)
        self.preparation = timing
        return timing["usb_setup_ms"]


def _compare_background(report, background_scan, reference):
    report["background_scan"] = background_scan
    if reference:
        report["background_ref"] = reference
    for event in report["events"]:
        slot, = event["slots"]
        part = report["slots"][slot]
        channels = event["rf"]["channels"]
        seen = {r["tag_id"].lower() for c in channels for r in [c, *c.get("history", [])]
                if r.get("reliability") == 0 and r.get("tag_id")}
        part["air_ids"] = sorted(seen)
        if background_scan:
            if seen:
                part["reason"] = "空槽读到 ID，请排查标签和射频隔离"
            elif part.get("no_trigger"):
                part["reason"] = "空槽本次三个频道均未触发（码 6）"
            else:
                part["reason"] = "空槽结果不确定，请展开核对各频道"
        elif reference:
            matches = seen.intersection(reference["ids"])
            if matches:
                part.update(background_hits=sorted(matches), status="HOLD",
                            reason="与空槽背景 ID 重合，不能确认来自本槽标签")


def execute(cfg, mode, slots, cycle, out, *, stop=None, folder=None, usb_session=None, line_review=None,
            plc_batch=False, background_scan=False, background_ref=None):
    if type(cycle) is not int or not 1 <= cycle <= 0x7fffffff:
        raise ValueError("批号超出范围")
    identify = mode == "rf" and isinstance(cfg, dict) and cfg.get("diagnostic_id_only") is True
    routing = {}
    if identify:
        cfg = {"rx": IDENTIFY_RX, "trigger_s": IDENTIFY_TRIGGER_S, **cfg}
        # The manual ID-only page always passes identify_routing. The full-device diagnosis
        # removes it on purpose and keeps the original set-up (generator path selected).
        if not plc_batch and cfg.get("identify_routing"):
            routing = dict(ID_ONLY)
    validate(cfg, slots, mode)
    if (background_scan or background_ref) and not identify:
        raise ValueError("空槽扫描仅限一号机手动读码")
    if line_review is not None and mode != "combined":
        raise ValueError("一号机产线判定仅用于蓝牙与电压联测")
    if usb_session is not None and (mode != "voltage" or cfg["board"] != EIGHT_TO_ONE):
        raise ValueError("USB 复用仅适用于八选一电压采集")
    folder = folder or out / f"M1-{cycle}-{mode}-{uuid4().hex[:10]}"
    folder.mkdir(parents=True)
    parts = {slot: dict(slot=slot, status="HOLD", reason="未完成") for slot in sorted(slots)}
    report = dict(machine=1, cycle=cycle, mode=mode, config=cfg, usb_version=USB_VERSION, ccl_version=FIELD_VERSION,
                  started=datetime.now(timezone.utc).isoformat(), events=[], slots=parts,
                  automatic_release=False, errors=[], time_unit="Joulescope time64", mono_unit="perf_counter seconds")
    if line_review is not None:
        report["scan_order"] = list(slots)
        report["plc_batch"] = plc_batch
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
            if stop is not None and stop.is_set():
                raise InterruptedError("启动已取消")
            link = driver = paths = None
            if mode != "rf":
                with _acquiring(report, "八选一板", (OSError,)), _timed_ms(report, "board_setup_ms"):
                    sock = stack.enter_context(wire.connect(socket.create_connection, (cfg["switch_ip"], 5500), timeout=2))
                    link = Link(BoardSocket(sock))
                    report["board"] = link.request("HELLO", "HELLO " + cfg["board"])
                    report["initial"] = link.request("STATUS", "STATUS IDLE 0 0 0")
                    print(report["board"], report["initial"], flush=True)
            if mode in ("voltage", "combined"):
                with _acquiring(report, "JS320"), _timed_ms(report, "usb_setup_ms"):
                    if usb_session is not None:
                        driver, paths = usb_session.acquire(cfg, report)
                    else:
                        report["usb_reused"] = False
                        with _timed_ms(report, "usb_init_ms"):
                            driver = stack.enter_context(js.Driver())
                        banks = sorted({output_for(cfg, s) for s in slots})
                        paths = _usb_paths(driver, cfg, banks, report)
                        with _timed_ms(report, "usb_open_ms"):
                            warmup = report if cfg["board"] == EIGHT_TO_ONE else None
                            stack.enter_context(streams(driver, paths, warmup=warmup))
            if mode != "probe":
                rf = None
                if mode in ("combined", "rf"):
                    with _acquiring(report, "CMP180"):
                        retries = (cfg.get("manual_trigger_retries", MANUAL_TRIGGER_RETRIES)
                                   if mode == "combined" and not plc_batch else 0)
                        planned = [cfg["rf_ports"][str(s)] for s in slots] if routing.get("split") else ()
                        radio = CMP180(cfg["cmp_ip"], port=cfg.get("cmp_port", 5025),
                                       trigger_s=cfg.get("trigger_s", 0.4),
                                       limits=cfg.get("limits"), rx=cfg.get("rx", DEFAULT_RX),
                                       stop_on_trigger_miss=plc_batch, trigger_retries=retries,
                                       routing=routing, planned_ports=planned)
                        if any(routing.values()):
                            report.update(routing=routing, routing_log=radio.routing_log)
                        rf = stack.enter_context(radio)
                    report["identity"] = rf.identity
                report["before_scan_ms"] = round(1000 * (monotonic() - start), 3)
                with _timed_ms(report, "scan_ms"):
                    run_groups(link, driver, paths, rf, cfg, report, folder, stop, usb_session=usb_session)
                    if usb_session is not None:
                        usb_session.check_connected()
                if history is not None:
                    check_history(history, parts)
        if background_scan or background_ref:
            _compare_background(report, background_scan, background_ref)
        if mode in ("combined", "rf"):
            m1_rf_evidence.mark_duplicates(report)
        if line_review is not None:
            line_review(report)
    except (Exception, KeyboardInterrupt) as exc:
        report["errors"].append(f"{type(exc).__name__} {exc}")
        if usb_session is not None:
            try:
                usb_session.close()
            except Exception as error:
                report["errors"].append(f"JS320 释放失败 {error}")
        if hasattr(exc, "partial"):
            report["rf_error"] = exc.partial
        for part in parts.values():
            if "pulse" in part:
                part["before_abort"] = {"status":part["status"], "reason":part["reason"]}
            part.update(status="HOLD", reason="本批未完成，请核实接线和设备状态")
        if mode in ("combined", "rf"):
            m1_rf_evidence.mark_duplicates(report)
        if line_review is not None and plc_batch:
            failure = report["events"][-1] if report["events"] else report
            if failure.get("acquisition_error"):
                report["acquisition_error"] = failure["acquisition_error"]
                line_review(report)
    report["elapsed_ms"] = round(1000 * (monotonic() - start), 3)
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf8")
    if parts:
        mask = sum(1 << (n-1) for n in parts)
        result = result_for(Frame(Kind.START, 1, cycle, mask), {"slots":list(parts.values())})
        preview = dict(preview_only=True, source=mode, machine=1, cycle=cycle, active_mask=mask,
                       ng_mask=result.ng, hold_mask=result.hold, would_mark=[],
                       ccl1_preview=handshake_preview(result))
        (folder/"handoff.json").write_text(json.dumps(preview, indent=2), encoding="utf8")
    print(folder.resolve())
    with (folder / "summary.csv").open("w", encoding="utf-8-sig", newline="") as f:
        table = csv.writer(f)
        table.writerow(["cycle", "slot", "tag_id", "serial", "port", "min_V", "max_V", "R_ohm",
                        "rf_state", "resistance_state", "history_match", "status", "reason",
                        "ch37_dBm", "ch38_dBm", "ch39_dBm"])
        for p in parts.values():
            row = [cycle, p["slot"], p.get("tag_id"), p.get("serial"), p.get("port"),
                   p.get("min_v"), p.get("max_v"), p.get("pulse", {}).get("r_avg_ohm"), p.get("rf_state"),
                   p.get("pulse", {}).get("overall") or p.get("pulse", {}).get("status"),
                   p.get("history_match"), p["status"], p["reason"],
                   *(p.get("power_dbm", {}).get(str(ch)) for ch in (37,38,39))]
            table.writerow(row)
            print(*row)
    for error in report["errors"]:
        print(error, file=sys.stderr)
    return int(bool(report["errors"]) or
               (mode == "combined" and any(p["status"] == "HOLD" for p in parts.values())))


def main(argv=None):
    parser = argparse.ArgumentParser(description="一号机独立联调，不触发 PLC 或喷码", allow_abbrev=False)
    parser.add_argument("mode", choices=("probe", "voltage", "combined", "rf"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cycle", type=int, required=True)
    parser.add_argument("--slots", type=int, nargs="+", default=[])
    parser.add_argument("--out", type=Path, default=Path("data/m1"))
    parser.add_argument("--confirm-wiring", action="store_true", help="确认板型、接线和测试台已准备好")
    parser.add_argument("--confirm-rf-reset", action="store_true", help="允许初始化专用 CMP180 并复位")
    a = parser.parse_args(argv)
    if a.cycle < 1 or not a.confirm_wiring or (a.mode in ("combined", "rf") and not a.confirm_rf_reset):
        parser.error("须提供正数批号，确认板卡接线，联测还须确认射频仪复位")
    if a.mode == "probe" and a.slots:
        parser.error("通信检查模式无需选择槽位")
    return execute(read_settings(a.config), a.mode, a.slots, a.cycle, a.out)


if __name__ == "__main__":
    sys.exit(main())
