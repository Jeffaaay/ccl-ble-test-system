"""Compare saved M1 measurements and operator scans locally. Never send a print job."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from uuid import uuid4

from . import cmp180_analysis as analysis, id_reader
from .inkjet import field_packet
from .m1_live import output_for, target_for, validate_switch


def _unique(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError("输入报告含重复字段或槽位")
    return obj


def _copy(path, target):
    with path.open("rb") as source:
        raw = source.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("输入报告超过 8 MiB")
    with target.open("xb") as f:
        f.write(raw)
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    json.dumps(data, allow_nan=False)
    if not isinstance(data, dict):
        raise ValueError("预期一份 JSON 测量报告")
    return data


def _time(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("报告缺少测量时区")
    return value


def _slot(data, args, mode):
    key = str(args.slot)
    if (type(data["machine"]) is not int or data["machine"] != 1 or data["mode"] != mode
            or type(data["cycle"]) is not int or data["cycle"] != args.cycle
            or data["errors"] != [] or data["automatic_release"] is not False
            or key not in data["slots"]):
        raise ValueError("须为同批同槽的完整一号机报告，请核对批号、槽号与测量模式")
    slots = data["slots"]
    if mode == "rf" and len(slots) != 1:
        raise ValueError("请提供只测本槽的独立射频报告")
    if any(type(p["slot"]) is not int or not 1 <= p["slot"] <= 8 or str(p["slot"]) != k
           for k,p in slots.items()):
        raise ValueError("报告槽号不一致")
    part = slots[key]
    events = [e for e in data["events"] if args.slot in e["slots"]]
    if (len(events) != 1 or events[0]["slots"] != [args.slot] or type(events[0]["slots"][0]) is not int
            or type(part["seq"]) is not int or type(events[0]["seq"]) is not int
            or part["seq"] != events[0]["seq"]):
        raise ValueError("无法确认本槽唯一的测量记录")
    event = events[0]
    rf = event["rf"]
    if (part["port"] != rf["port"] or part["port"] != data["config"]["rf_ports"][key]
            or rf["attenuation_db"] != data["config"]["attenuation_db"][key]
            or analysis.validate_limits(rf["limits"]) != analysis.validate_limits(data["config"].get("limits"))
            or not re.fullmatch(r"RF[12]\.[1-8]", part["port"])
            or rf["identity"] != data["identity"] or part["rf_state"] != rf["state"]
            or part["tag_id"] != rf["tag_id"] or _time(rf["started_at"]) < _time(data["started"])):
        raise ValueError("报告中的射频口、身份或时间不一致")
    if mode == "combined":
        if event.get("off_confirmed") is not True:
            raise ValueError("首测未确认关断")
        cfg = data["config"]
        validate_switch(cfg, [args.slot], mode)
        target = target_for(cfg, part["seq"], args.slot)
        if (data["board"] != "HELLO " + cfg["board"] or event["target"] != target
                or event["ready"] != "READY " + target or event["status"] != "STATUS READY " + target):
            raise ValueError("首测板型、选路或状态不匹配")
        expected = cfg["serials"][output_for(cfg, args.slot)]
        if not expected or expected.upper() != part["serial"].upper():
            raise ValueError("首测电压仪序列号不一致")
    return part, rf


def _valid_pass(rf, tag):
    if (rf.get("tag_id") != tag or rf.get("state") != "RUN_PASS" or rf.get("status") != "OK"
            or [c["channel"] for c in rf["channels"]] != [37, 38, 39]):
        raise ValueError("射频三频道未通过或身份与首测不一致")
    limits = analysis.validate_limits(rf["limits"])
    for channel in rf["channels"]:
        raw = channel["raw"]
        check = channel.get("id_check")
        if isinstance(check, dict) and check.get("source") == "trace":
            # The ID was read from the capture's own trace because DPAYload was old or empty.
            # Decode the stored trace again (CRC) and apply the same payload rules.
            packet = id_reader.stored_packet(rf, channel)
            values = analysis.parse_payload(id_reader.as_dpayload_text(packet))
        else:
            values = analysis.parse_payload(raw["dpayload"])
        values.update(analysis.parse_modulation(raw["modulation"]))
        values.update(analysis.parse_power(raw["pvtime"]))
        analysis.judge(values, limits)
        if (values["tag_id"] != tag or channel["tag_id"] != tag
                or channel["frequency_mhz"] != analysis.FREQUENCIES[channel["channel"]]
                or values["outcome"] != "PASS" or channel["outcome"] != "PASS"
                or channel["reliability"] != 0 or any(values[k] != channel[k] for k in limits)):
            raise ValueError("射频原始数据与本槽身份或合格结论不符")


def _review(args, sources, result):
    first = sources["first"]
    part, initial = _slot(first, args, "combined")
    tag = part["tag_id"]
    result["first"] = {k: part[k] for k in ("status","reason","tag_id","port","rf_state")}
    if (not re.fullmatch(r"[a-f0-9]{12}", tag) or tag == "000000000000"
            or sum(p.get("tag_id", "").lower() == tag for p in first["slots"].values()) != 1):
        raise ValueError("首测编号缺失、无效或批内重复")
    previous = _time(initial["started_at"])
    for name in ("retest", "reread"):
        if name not in sources:
            continue
        data = sources[name]
        bound = "machine" in data
        if bound:
            _, rf = _slot(data, args, "rf")
        elif name == "reread" and not any(k in data for k in ("cycle","slot","slots","mode")):
            rf = data
        else:
            raise ValueError("复测须为同批同槽的单片射频报告")
        result[name] = dict(bound=bound, **{k: rf.get(k) for k in ("port","tag_id","state","status","started_at")})
        if _time(rf["started_at"]) <= previous or rf["identity"] != initial["identity"]:
            raise ValueError("复测或复读时间未更新，或仪器身份不符")
        previous = _time(rf["started_at"])
        _valid_pass(rf, tag)
        if name == "reread":
            if (not args.verify_port or args.verify_port != rf["port"]
                    or rf["port"] in first["config"]["rf_ports"].values()):
                raise ValueError("请核对第九路实物端口，不能套用初测端口")
            if not bound:
                raise ValueError("独立 CMP180 读数身份一致，但没有批号和槽号，仅留作对照")
    if (part["status"] != "OK" or type(first["history_check"]) is not bool
            or part.get("history_match", first["history_check"]) is not False
            or "before_abort" in part or part["count"] != 200000
            or part["pulse"]["status"] != "ok" or part["pulse"]["overall"] != "PASS"
            or part["pulse"]["baseline_v"] <= 0 or len(part["pulse"]["pulses"]) < 3
            or any(p["v_min"] <= 0 for p in part["pulse"]["pulses"])):
        raise ValueError("首测不合格或不完整，单片复测仅供对照")
    _valid_pass(initial, tag)
    if args.qr is not None and args.qr != tag:
        raise ValueError("扫码原文与首测 Tag ID 不一致")
    if args.grade == "NG":
        raise ValueError("人工印刷评级未通过")
    result["preview"] = dict(tag_id=tag, field_packet_hex=field_packet(tag).hex(" "))
    if args.qr is None or args.grade != "OK" or "reread" not in result:
        raise ValueError("仅预览，尚缺扫码、印刷评级或第九路复读")
    result.update(status="MATCH", reason="扫码原文、首测和第九路编号一致，人工评级通过，仅供核对")


def main(argv=None):
    parser = argparse.ArgumentParser(description="一号机单槽离线复核，保留首测，不发送喷码或放行命令", allow_abbrev=False)
    parser.add_argument("--report", type=Path, required=True, help="首测 combined 的 report.json")
    parser.add_argument("--cycle", type=int, required=True)
    parser.add_argument("--slot", type=int, required=True, choices=range(1, 9))
    parser.add_argument("--retest-json", type=Path, help="同批同槽单片射频复测报告")
    parser.add_argument("--reread-json", type=Path, help="第九路单片射频复读报告")
    parser.add_argument("--verify-port", help="现场确认的第九路端口")
    parser.add_argument("--qr", help="扫码原文，保留前导零")
    parser.add_argument("--grade", choices=("OK","NG"), help="现场印刷质量评级结论")
    parser.add_argument("--out", type=Path, default=Path("Results/m1-followup"))
    args = parser.parse_args(argv)
    if not 1 <= args.cycle <= 0x7fffffff:
        parser.error("批号超出范围")
    folder = args.out / f"M1-{args.cycle}-slot-{args.slot}-{uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    result = dict(machine=1, cycle=args.cycle, slot=args.slot, reviewed_at=datetime.now(timezone.utc).isoformat(),
                  qr=args.qr, grade=args.grade, verify_port=args.verify_port, status="HOLD", preview=None,
                  automatic_release=False, preview_only=True, print_sent=False)
    paths = dict(first=args.report, retest=args.retest_json, reread=args.reread_json)
    try:
        sources = {k:_copy(v, folder/f"{k}.json") for k,v in paths.items() if v is not None}
        _review(args, sources, result)
    except (ValueError, OSError, analysis.MissedBurst) as exc:
        result["reason"] = str(exc)
    except (AttributeError, IndexError, KeyError, TypeError, OverflowError, RecursionError):
        result["reason"] = "报告缺少有效原始记录或字段格式错误"
    with (folder/"followup.json").open("x", encoding="utf8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2, allow_nan=False)
    if result["preview"]:
        print("旧版单字段预览，未发送", result["preview"])
    print(result["status"], result["reason"], "不自动放行")
    print(folder.resolve())
    return int(result["status"] != "MATCH")
