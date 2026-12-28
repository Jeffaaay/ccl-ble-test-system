"""One M1 line acquisition, with separate ID-only verification at the ninth RF port."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import re
from threading import Lock
from time import perf_counter
from uuid import uuid4

from . import cmp180_analysis as radio, field_results, m1_live, m1_rf_evidence
from . import limits
from .m1_store import PORTS
from .station import dump


# The ninth path: default port, and the ports it may be moved to (every port the first test does not use).
VERIFY = "RF2.4"
VERIFY_PORTS = [f"RF{group}.{n}" for group in (1, 2) for n in range(1, 9) if f"RF{group}.{n}" not in PORTS]
_SLOTS = list(range(1, 9))
_CODES = {"PASS": 0, "FAIL": 1, "HOLD": None}
# The three frequency readings of each channel, kept with the slot result under these short names.
FREQUENCY = (("accuracy", "freq_accuracy_khz"), ("drift", "freq_drift_khz"), ("offset", "freq_offset_khz"))
_DEVICE = Lock()


@contextmanager
def _exclusive():
    if not _DEVICE.acquire(blocking=False):
        raise ValueError("一号机正在采集或复读，请等待仪器空闲")
    try:
        yield
    finally:
        _DEVICE.release()


def order_for(cfg):
    ports = cfg.get("rf_ports")
    if not isinstance(ports, dict) or set(ports) != set(map(str, _SLOTS)):
        raise ValueError("请在联测设置中完整填写八槽射频口")
    by_slot = [ports[str(s)] for s in _SLOTS]
    if not all(port in by_slot for port in PORTS):
        raise ValueError("首测须使用 RF1.1–RF1.5、RF2.1–RF2.3，其余端口留给复读")
    return [by_slot.index(port) + 1 for port in PORTS]


def validate(cfg, config):
    if not isinstance(cfg, dict) or cfg.get("board") != m1_live.EIGHT_TO_ONE or cfg.get("diagnostic_id_only"):
        raise ValueError("请使用已配置路径衰减的八选一蓝牙与电压联测")
    if not isinstance(config, dict) or config.get("voltage_mode") not in ("baseline", "sleep", "minimum"):
        raise ValueError("请选择基线、休眠或发射谷值作为判定电压")
    for lo, hi, caption in (("v_min", "v_max", "电压"), ("dbm_min", "dbm_max", "功率")):
        if (not all(radio.valid_number(config.get(k)) for k in (lo, hi))
                or config[lo] >= config[hi] or (lo == "v_min" and config[lo] < 0)):
            raise ValueError(f"请核对{caption}上下限")
    expected = order_for(cfg)
    order = config.get("order", expected)
    if not isinstance(order, list) or any(type(n) is not int for n in order) or order != expected:
        raise ValueError("射频顺序与实际 JS320 槽位不符，请核对联测设置")
    settings = deepcopy(cfg)
    try:
        m1_live.validate(settings, order, "combined")
    except (KeyError, TypeError) as exc:
        raise ValueError("请填写完整的联测设置、八路衰减和仪器地址") from exc
    limits = radio.validate_limits(settings.get("limits"))
    for field in ("nominal_power_dbm", "peak_power_dbm"):
        limits[field] = (config["dbm_min"], config["dbm_max"])
    settings["limits"] = {k: list(v) for k, v in limits.items()}
    return settings


def _row(slot, channel, reason):
    return dict(slot=slot, port=PORTS[slot-1], channel=channel, tag_id="", volts=None,
                voltages=[], ohms=None, power_dbm={}, peak_power_dbm={}, status="HOLD",
                code=None, reason=reason)


def _observed_ids(channels):
    return {attempt["tag_id"].lower() for c in channels for attempt in c.get("history", [])
            if attempt.get("reliability") == 0 and attempt.get("tag_id")}


def _rf_complete(rf, tag, cfg):
    channels = rf["channels"]
    return (rf["tag_id"] == tag and re.fullmatch(r"[0-9a-f]{12}", tag)
            and tag != "000000000000"
            and [c["channel"] for c in channels] == list(radio.FREQUENCIES)
            and all(c.get("reliability") == 0 and c.get("tag_id") == tag
                    and c.get("outcome") in ("PASS", "FAIL_SPEC")
                    and all(radio.valid_number(c.get(k)) for k in cfg["limits"]) for c in channels))


def judged_voltage(values, low, high):
    """The one reading that stands for the piece, and the reject reason if any reading is outside.

    The table and the reason must show the same number. It is the reading farthest outside the
    limits, or the lowest reading when all are inside.
    """
    outside = [v for v in values if not low <= v <= high]
    if not outside:
        return min(values), ""
    worst = max(outside, key=lambda v: max(low - v, v - high))
    text = limits.outside("电压", worst, low, high, "V", digits=3)
    if len(outside) > 1:
        text += f"（{len(values)} 组读数里 {len(outside)} 组超限，这是偏离最大的一组）"
    return worst, text


def _decide(row, part, event, cfg, config):
    rf, pulse = event["rf"], part["pulse"]
    channel = row["channel"]
    tag = part.get("tag_id", "")
    row.update(tag_id=tag, ohms=pulse["r_avg_ohm"], power_dbm=part["power_dbm"],
               pulse_sets=pulse["n_pulses_used"])
    if (event["slots"] != [channel] or event["seq"] != part["seq"]
            or event["off_confirmed"] is not True or event["idle"] != "STATUS IDLE 0 0 0"
            or part["serial"].upper() != cfg["serials"]["P6"].upper()
            or part["count"] != 200000 or part["rate"] != part["step"] * 1000000
            or event["usb_clock"]["discarded"] != 1
            or part["first"] != event["usb_clock"]["boundary_id"]
            or part["step"] != event["usb_clock"]["step"]
            or not event["ready_mono"] <= event["stream_mono"] <= event["rf_start_mono"] <= event["rf_end_mono"]):
        row.update(reason="选路、关断或本次波形未确认", requires_review=True)
        return
    if rf["port"] != row["port"] or rf["attenuation_db"] != cfg["attenuation_db"][str(channel)]:
        row.update(reason="实测射频口或衰减与接线表不符", requires_review=True)
        return
    row["rf_channels"] = field_results.rf_channel_details(rf["channels"])
    ids = _observed_ids(rf["channels"]) | {
        c["tag_id"].lower() for c in rf["channels"] if c.get("reliability") == 0 and c.get("tag_id")}
    if ids and not tag:
        row["observed_ids"] = sorted(ids)
    if part.get("rf_duplicate"):
        reason = m1_rf_evidence.STALE_REASON if part.get("rf_stale") else m1_rf_evidence.DUPLICATE_REASON
        row.update(status="HOLD", code=None, reason=reason, requires_review=True)
        return
    if len(ids) > 1 or (tag and ids - {tag}):
        row.update(reason="三频道标签 ID 冲突，请核查串读", requires_review=True)
        return
    if not _rf_complete(rf, tag, cfg):
        row["reason"] = "未取得同一标签的三频道完整读数"
        if rf.get("reason") and rf["status"] != "OK":
            row["reason"] += "，" + rf["reason"]
        return
    row["peak_power_dbm"] = {str(c["channel"]): c["peak_power_dbm"] for c in rf["channels"]}
    row["freq_khz"] = {str(c["channel"]): {name: c[key] for name, key in FREQUENCY if radio.valid_number(c.get(key))}
                       for c in rf["channels"]}
    pulses = pulse["pulses"]
    if (pulse["status"] != "ok" or pulse["overall"] not in ("PASS", "FAIL")
            or not 3 <= len(pulses) <= 10 or len(pulses) != pulse["n_pulses_used"]
            or not radio.valid_number(row["ohms"]) or row["ohms"] <= 0):
        row["reason"] = pulse["detail"] or "有效压降组数不足"
        return
    if pulse["baseline_v"] <= 0 or any(p["v_min"] <= 0 or p["v_sleep"] <= 0 for p in pulses):
        row["reason"] = "直流基线或发射电压非正，请核对极性和接线"
        return
    mode = config["voltage_mode"]
    if mode == "baseline":
        values = [pulse["baseline_v"]]
    else:
        key = "v_sleep" if mode == "sleep" else "v_min"
        values = [p[key] for p in pulses]
    if not all(map(radio.valid_number, values)):
        row["reason"] = "判定电压缺失"
        return
    worst, voltage_fault = judged_voltage(values, config["v_min"], config["v_max"])
    row.update(volts=worst, voltages=values)
    if part["status"] not in ("OK", "NG"):
        row["reason"] = part["reason"]
        return
    failed = [part["reason"]] if part["status"] == "NG" else []
    if voltage_fault:
        failed.append(voltage_fault)
    status = "FAIL" if failed else "PASS"
    row.update(status=status, code=_CODES[status],
               reason=limits.SEPARATOR.join(failed) or "电压、压降电阻和射频通过")


def measure(panel, trigger_id, cycle, config, stop):
    config = deepcopy(config)
    cfg = validate(panel.cfg, config)
    if type(cycle) is not int or not 1 <= cycle <= 0x7fffffff:
        raise ValueError("一号机批号超出范围")
    order = config["order"] = order_for(cfg)
    folder = panel.root / f"M1-{cycle}-combined-{uuid4().hex[:12]}"
    reservation = panel.results / "batches" / f"M1-{cycle}"
    info = dict(trigger_id=trigger_id, order=order, ports=PORTS, settings=config)
    rows = []

    def review(report):
        if report.get("acquisition_error"):
            reason = report["acquisition_error"]
            last = report["events"][-1] if report["events"] else {}
            unconfirmed = "target" in last and not (last.get("off_confirmed") and last.get("idle") == "STATUS IDLE 0 0 0")
            if unconfirmed:
                reason += "，未确认关断和空闲状态，请核对板卡"
            if unconfirmed or report.get("rf_error", {}).get("setup_unverified"):
                rows.extend(dict(_row(i, s, reason), requires_review=True) for i, s in enumerate(order, 1))
            else:
                for i, s in enumerate(order, 1):
                    row = _row(i, s, reason)
                    if report["slots"][s].get("rf_duplicate"):
                        stale = report["slots"][s].get("rf_stale")
                        row.update(reason=m1_rf_evidence.STALE_REASON if stale else m1_rf_evidence.DUPLICATE_REASON,
                                   requires_review=True)
                    rows.append(row)
            report["inspection"] = dict(info, rows=rows)
            return
        if stop is not None and stop.is_set():
            raise InterruptedError("已停止一号机联测")
        if len(report["events"]) != 8:
            raise ValueError("本批未完成八槽联测")
        completed = []
        for slot, channel in enumerate(order, 1):
            part = report["slots"][channel]
            row = _row(slot, channel, "联测待核")
            _decide(row, part, report["events"][slot-1], cfg, config)
            completed.append(row)
        for row in completed:
            part = report["slots"][row["channel"]]
            part.update(status={"PASS": "OK", "FAIL": "NG", "HOLD": "HOLD"}[row["status"]],
                        reason=row["reason"], volts=row["volts"], logical_slot=row["slot"])
        report["inspection"] = dict(info, rows=completed)
        rows.extend(completed)

    with _exclusive():
        try:
            reservation.mkdir(parents=True)
            (reservation / "batch.json").write_text(
                dump(dict(folder=folder.name, slots=_SLOTS, inspection=info)), encoding="utf8")
            start = perf_counter()
            m1_live.execute(cfg, "combined", order, cycle, panel.root, folder=folder, stop=stop,
                            line_review=review, plc_batch=config.get("manual") is False)
            elapsed = round(1000 * (perf_counter() - start), 3)
        except FileExistsError:
            raise ValueError("一号机批号已使用，禁止重复触发") from None
        except OSError as exc:
            raise OSError("一号机联测记录写入失败") from exc
    if len(rows) != 8 or (stop is not None and stop.is_set()):
        rows = [dict(_row(i, s, "本批未完成，请检查原始报告"), requires_review=True)
                for i, s in enumerate(order, 1)]
    return rows, folder.name, elapsed


def verify_port(port, cfg=None):
    """The ninth-path port, checked: a real port that no first-test slot is wired to."""
    if port not in VERIFY_PORTS:
        raise ValueError("复核射频口须为 " + "、".join(VERIFY_PORTS) + " 之一，不能占用首测端口")
    ports = cfg.get("rf_ports") if isinstance(cfg, dict) else None
    if isinstance(ports, dict) and port in ports.values():
        raise ValueError(f"{port} 已接首测槽位，不能同时用于复核")
    return port


def verify_id(panel, request_id, stop, port=VERIFY):
    port = verify_port(port, panel.cfg)
    cfg = dict(panel.cfg, rf_ports={"1": port}, attenuation_db={"1": 0})
    m1_live.validate(cfg, [1], "rf")
    folder = panel.root / f"M1-verify-{uuid4().hex[:12]}"
    report = dict(machine=1, mode="verify", request_id=request_id, port=port,
                  started=datetime.now(timezone.utc).isoformat(), tag_id="", errors=[])
    with _exclusive():
        folder.mkdir(parents=True)
        try:
            if stop is not None and stop.is_set():
                raise InterruptedError("复读已停止")
            with m1_live.CMP180(cfg["cmp_ip"], port=cfg.get("cmp_port", 5025),
                                trigger_s=cfg.get("trigger_s", .4), limits=cfg.get("limits")) as device:
                device.prepare(port, attenuation_db=0)
                if stop is not None and stop.is_set():
                    raise InterruptedError("复读已停止")
                rf = report["rf"] = device.measure(port, attenuation_db=0, budget_s=6.0)
            if stop is not None and stop.is_set():
                raise InterruptedError("复读已停止")
            channels = rf["channels"]
            if rf["port"] != port or [c["channel"] for c in channels] != list(radio.FREQUENCIES):
                raise ValueError(f"{port} 复读返回的端口或频道不符")
            guard = rf.get("id_guard")
            if isinstance(guard, dict) and guard.get("stale"):
                # An ID was withdrawn because the instrument repeated an old broadcast. Whatever
                # the other channels say, this reading does not confirm the part on the fixture.
                raise ValueError(f"{port} {m1_rf_evidence.STALE_REASON}")
            ids = [c["tag_id"].lower() for c in channels if c.get("reliability") == 0 and c.get("tag_id")]
            if len(_observed_ids(channels).union(ids)) > 1:
                raise ValueError(f"{port} 各频道标签 ID 冲突，请核查串读")
            if (len(ids) < 2 or not re.fullmatch(r"[a-f0-9]{12}", ids[0])
                    or ids[0] == "000000000000" or ids[0] != rf["tag_id"].lower()):
                raise ValueError(f"{port} 未取得至少两个频道一致的可靠标签 ID")
            report["tag_id"] = ids[0]
        except (OSError, ValueError) as exc:
            report["errors"].append(f"{type(exc).__name__} {exc}")
            if hasattr(exc, "partial"):
                report["rf_error"] = exc.partial
        finally:
            (folder / "report.json").write_text(dump(report), encoding="utf8")
    return report["tag_id"], folder.name
