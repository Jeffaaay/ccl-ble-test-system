"""Project completed bench reports onto a small, read-only display schema."""
from datetime import datetime
import json
import math
from pathlib import Path
import re
import stat


SOURCES = {1: {"probe", "voltage", "rf", "combined"},
           2: {"HP_TCP"}, 3: {"ADAPTER", "CMW_SCPI", "MANUAL"}}
LIMIT = 30
MAX_BYTES = 8 * 1024 * 1024


def _stat(path):
    """Reject links and Windows junctions before descending into a directory."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("linked entry")
    return info


def _identifier(s):
    # A printed QR code may be a URL. Only display it as plain text.
    if not isinstance(s, str) or not s.isprintable():
        return None
    return s if len(s) <= 256 else s[:255] + "…"


def _text(s):
    # Never return arbitrary exceptions (these can include configuration paths).
    return None if isinstance(s, str) and ("\\" in s or "/" in s) else _identifier(s)


def _value(v):
    if type(v) in (int, float) and math.isfinite(v):
        return v
    return _text(v)


def _slot(machine, row, empty):
    number, status = row["slot"], row["status"]
    if type(number) is not int or not 1 <= number <= 8 or status not in ("OK", "NG", "HOLD"):
        raise ValueError
    item = dict(slot=number, status="EMPTY" if number in empty else status,
                reason=_text(row.get("reason")) or "详见本机报告")
    if machine == 1:
        fields = ("seq", "serial", "port", "rf_state", "min_v", "max_v")
        item.update({k: _value(row.get(k)) for k in fields})
        item["tag_id"] = _identifier(row.get("tag_id"))
        pulse = row.get("pulse", {})
        item["ohms"] = _value(pulse.get("r_avg_ohm"))
        item["pulse_sets"] = _value(pulse.get("sets_valid"))
        item["count"] = _value(row.get("count"))
        power = row.get("power_dbm") or {}
        item["power_dbm"] = {ch: _value(power.get(ch)) for ch in ("37", "38", "39")}
    elif machine == 2:
        values = row["values"]
        item.update({k: _value(values.get(k)) for k in ("channel", "volts", "ohms", "electrical")})
        cells = values.get("cells", [])
        if not isinstance(cells, list) or len(cells) > 2:
            raise ValueError
        item["cells"] = [_identifier(c) for c in cells]
    else:
        fields = ("port", "raw_dbm", "correction_db", "dbm", "channel", "field")
        item.update({k: _value(row["values"].get(k)) for k in fields})
        item["code"] = _identifier(row.get("code"))
    return item


def _valid_tag_id(tag):
    if isinstance(tag, str) and re.fullmatch("[0-9a-fA-F]{12}", tag) and tag != "000000000000":
        return tag.lower()


def _radio_id(reading):
    if type(reading.get("reliability")) is int and reading["reliability"] == 0:
        return _valid_tag_id(reading.get("tag_id"))


def radio_channels(slot, events, ports):
    number, port, seq = slot["slot"], slot.get("port"), slot.get("seq")
    if (not isinstance(events, list) or not isinstance(ports, dict)
            or not isinstance(port, str) or not re.fullmatch(r"RF[12]\.[1-8]", port)
            or ports.get(str(number)) != port or type(seq) is not int or not 1 <= seq <= 8):
        return []
    matches = [e for e in events if isinstance(e, dict) and e.get("slots") == [number]]
    if len(matches) != 1:
        return []
    event = matches[0]
    rf = event.get("rf")
    if (type(event["slots"][0]) is not int or type(event.get("seq")) is not int or event["seq"] != seq
            or not isinstance(rf, dict) or rf.get("port") != port or not isinstance(rf.get("channels"), list)):
        return []
    return rf_channel_details(rf["channels"])


def _channel_message(row, raw):
    code = row["reliability"]
    if code is None:
        return "可靠性码缺失"
    if code == 6:
        return "未触发（码 6）"
    if code == 99:
        return "码 99 诊断 · 未测到" if row.get("power_unavailable") else "码 99 诊断"
    if code != 0:
        return f"读数无效（码 {code}）"
    if row["tag_id"]:
        return "已读码（码 0）"
    if row["nominal_power_dbm"] is not None or (isinstance(raw, dict) and raw.get("dpayload")):
        return "已触发但无有效广播（码 0）"
    return "未测到（码 0）"


def rf_channel_details(channels, *, interrupted=False):
    if not isinstance(channels, list):
        return []
    by_channel = {}
    for c in channels:
        ch = c.get("channel") if isinstance(c, dict) else None
        if type(ch) is not int or ch not in (37, 38, 39) or ch in by_channel:
            return []
        history = c.get("history", [])
        if interrupted and "reliability" not in c and isinstance(history, list):
            # A hard deadline may expire during a retry, before the channel is summarized.
            c = next((a for a in reversed(history) if isinstance(a, dict) and "reliability" in a), c)
        code = c.get("reliability")
        if type(code) is not int or not 0 <= code <= 999:
            code = None
        if interrupted:
            row = by_channel[ch] = dict(channel=ch, reliability=code)
            if code is None:
                row["message"] = "采集中断，未测到"
            elif code == 0:
                row["message"] = "采集中断，未确认（码 0）"
            elif code == 99 and c.get("power_unavailable") is True:
                row["message"] = "码 99 诊断 · 未测到"
            else:
                row["message"] = _channel_message(row, None)
            continue
        mac, power = c.get("mac_address"), c.get("nominal_power_dbm")
        attempts = [c]
        if isinstance(history, list):
            attempts.extend(a for a in history if isinstance(a, dict))
        ids = {_radio_id(a) for a in attempts}
        by_channel[ch] = dict(channel=ch, reliability=code, tag_id=_radio_id(c),
                              conflict=len(ids - {None}) > 1,
                              mac_address=mac.lower() if code == 0 and isinstance(mac, str)
                              and re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac) else None,
                              nominal_power_dbm=power if code == 0 and type(power) in (int, float)
                              and math.isfinite(power) else None)
        row = by_channel[ch]
        if code == 99 and c.get("power_unavailable") is True:
            row["power_unavailable"] = True
        row["message"] = _channel_message(row, c.get("raw"))
        # Keep warnings from discarded attempts separate from trusted IDs and power.
        for attempt in attempts:
            if type(attempt.get("reliability")) is int and attempt["reliability"] == 99:
                diagnostics = row.setdefault("temperature_ids", [])
                if row.get("power_unavailable") or attempt.get("power_unavailable") is True:
                    continue
                fields = attempt.get("temperature_diagnostic")
                tag = _valid_tag_id(fields.get("tag_id")) if isinstance(fields, dict) else None
                if tag and tag not in diagnostics:
                    diagnostics.append(tag)
    return [by_channel.get(ch, dict(channel=ch, message="未测")) for ch in (37, 38, 39)]


def _interrupted_radio(data, slots, error):
    """Show partial codes only when the failed event and instrument route agree."""
    events = data.get("events")
    if (not data.get("errors") or not isinstance(events, list) or not events
            or not error.get("channels") or error.get("status") != "HOLD"):
        return
    by_slot = {s["slot"]: s for s in slots}
    order = data.get("scan_order", sorted(by_slot))
    if (not isinstance(order, list) or not all(type(n) is int for n in order)
            or sorted(order) != sorted(by_slot) or len(events) > len(order)):
        return
    for seq, event in enumerate(events, 1):
        if (not isinstance(event, dict) or type(event.get("seq")) is not int or event["seq"] != seq
                or event.get("slots") != [order[seq - 1]] or type(event["slots"][0]) is not int):
            return
    last = events[-1]
    if "rf" in last or not str(last.get("acquisition_error", "")).startswith("CMP180 采集失败"):
        return
    slot = by_slot[last["slots"][0]]
    port = error.get("port")
    ports = data.get("config", {}).get("rf_ports")
    if (slot["status"] != "HOLD" or slot["seq"] not in (None, last["seq"]) or slot["port"] not in (None, port)
            or not isinstance(port, str) or not re.fullmatch(r"RF[12]\.[1-8]", port)
            or not isinstance(ports, dict) or ports.get(str(slot["slot"])) != port
            or not isinstance(error.get("readback"), dict) or error["readback"].get("port") != port
            or not isinstance(error.get("requested"), dict) or error["requested"].get("port") != port
            or error.get("requested_port", port) != port):
        return
    channels = rf_channel_details(error["channels"], interrupted=True)
    if channels:
        slot.update(port=port, rf_interrupted=True, rf_channels=channels,
                    tag_id=None, rf_state=None, power_dbm={})


def _usb_note(stats):
    if not isinstance(stats, dict):
        return ""
    if stats.get("clock") == "perf_counter" and type(stats.get("blocks")) is int:
        blocks = stats["blocks"]
        note = f"电脑计时，共 {blocks} 块" if blocks else "未收到 USB 数据块"
        if stats.get("discarded") == 1:
            note += "，已丢弃切换首块"
        return note
    counts = [stats.get(k) for k in ("blocks", "stale", "future")]
    if not all(type(n) is int and 0 <= n <= 10**8 for n in counts):
        return ""
    blocks, stale, future = counts
    if not blocks:
        return "未收到 USB 数据块"
    text = f"共 {blocks} 块，过早 {stale} 块，超前 {future} 块"
    delta = stats.get("max_delta_ms")
    if type(delta) in (int, float) and math.isfinite(delta):
        text += f"，最大时差 {delta:+.2f} ms"
    return text


def _air_ids(ids):
    if not isinstance(ids, list):
        return []
    return [v for v in ids if isinstance(v, str) and re.fullmatch("[a-f0-9]{12}", v)][:48]


_ROUTE_ERRORS = {
    "gen": "未确认 GPRF 发生器已关闭，请核对仪器状态",
    "catalog": "未确认可用路径，请核对仪器是否支持该测量实例和射频口",
    "release": "未确认上一组资源已释放，已停止切组",
    "single": "未确认单次测量模式，请核对仪器设置",
    "state": "未确认测量完成，请核对仪器状态",
    "route": "射频设置或回读未确认，请核对端口和设置",
    "exit": "退出前未确认资源已释放，请核对仪器再切换软件",
    "capture": "采集中断，请核对本次触发和仪器回包",
}


def _rf_warning(error):
    stage = error.get("route_stage")
    if isinstance(stage, str) and stage in _ROUTE_ERRORS:
        instance = error.get("instance")
        label = f"MEAS{instance}" if type(instance) is int and instance in (1, 2) else "CMP180"
        message = f"{label} · {_ROUTE_ERRORS[stage]}。本批待核，请查看 report.json"
    elif error.get("setup_unverified"):
        message = "CMP180 设置或回读未确认，已停止测量。请查看本批 report.json"
    else:
        return None
    port = error.get("requested_port") or error.get("port")
    if isinstance(port, str) and re.fullmatch(r"RF[12][.][1-8]", port):
        return ("准备切换至 " if stage == "release" else "") + port + " · " + message
    return message


def _project(path, machine, cycle, source):
    with path.open("rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw.decode("utf-8-sig"))
    if (type(data["machine"]) is not int or type(data["cycle"]) is not int
            or data["machine"] != machine or data["cycle"] != cycle
            or data["mode" if machine == 1 else "source"] != source):
        raise ValueError
    started = datetime.fromisoformat(data["started" if machine == 1 else "started_utc"])
    empty = data.get("config", {}).get("empty", []) if machine == 2 else []
    rows = data["slots"]
    if machine == 1:
        if any(key != str(row["slot"]) for key, row in rows.items()):
            raise ValueError
        rows = rows.values()
    slots = [_slot(machine, row, empty) for row in rows]
    identify = machine == 1 and source == "rf" and data.get("config", {}).get("diagnostic_id_only") is True
    if machine == 1 and source in ("rf", "combined"):
        for slot in slots:
            slot["rf_channels"] = radio_channels(slot, data.get("events"), data.get("config", {}).get("rf_ports"))
            raw_slot = data["slots"][str(slot["slot"])]
            if raw_slot.get("rf_duplicate") is True:
                slot["rf_duplicate"] = True
            if identify:
                slot["air_ids"] = _air_ids(raw_slot.get("air_ids"))
                slot["background_hits"] = _air_ids(raw_slot.get("background_hits"))
    rf_error = data.get("rf_error")
    if machine == 1 and isinstance(rf_error, dict):
        if source == "combined":
            _interrupted_radio(data, slots, rf_error)
        # Keep the raw SCPI message in the report, display only the numeric code.
        match = re.match(r"^CMP180 SCPI 异常，\s*([+-]?[0-9]{1,6}),", str(rf_error.get("reason", "")))
        if match:
            detail = "指令缺少参数" if match[1] == "-109" else "指令执行出错"
            for slot in slots:
                if slot["status"] == "HOLD" and slot["reason"] == "本批未完成，请核实接线和设备状态":
                    slot["reason"] = f"CMP180 {detail}（{match[1]}），请保留本批记录"
    if (len(slots) != len({s["slot"] for s in slots})
            or (not slots) != (source == "probe")):
        raise ValueError
    run = dict(cycle=cycle, source=source, started=started.isoformat(),
               elapsed_ms=_value(data.get("elapsed_ms")), error_count=len(data["errors"]),
               supplemented=path.name == "supplement.json",
               slots=sorted(slots, key=lambda s: s["slot"]))
    if identify:
        run["background_scan"] = data.get("background_scan") is True
        ref = data.get("background_ref")
        if isinstance(ref, dict) and type(ref.get("cycle")) is int and isinstance(ref.get("slots"), list):
            run["background_ref"] = dict(cycle=ref["cycle"], ids=_air_ids(ref.get("ids")),
                                         slots=[n for n in ref["slots"] if type(n) is int and 1 <= n <= 8])
        for event in data.get("events", []):
            readback = event.get("rf", {}).get("readback", {})
            instance = event.get("rf", {}).get("instance")
            for slot in slots:
                if (slot["rf_channels"] and event.get("slots") == [slot["slot"]]
                        and readback.get("port") == slot["port"]
                        and all(type(readback.get(k)) in (float, int) and math.isfinite(readback[k])
                                for k in ("threshold", "enpower"))):
                    slot["readback"] = {k: readback[k] for k in ("port", "threshold", "enpower")}
                    if type(instance) is int and instance in (1, 2):
                        slot["instance"] = instance
    if machine == 1 and isinstance(rf_error, dict):
        if warning := _rf_warning(rf_error):
            run["rf_warning"] = warning
    if machine == 1 and source in ("voltage", "combined"):
        prepared = data.get("usb_preparation") or {}
        warmup = data.get("usb_warmup") or prepared.get("usb_warmup")
        if note := _usb_note(warmup):
            label = "JS320 预热通过" if warmup.get("stable") is True else "JS320 预热未通过，未选通"
            run["usb_note"] = label + " · " + note
        for event in data.get("events", []):
            if not isinstance(event, dict):
                continue
            note = _usb_note(event.get("usb_clock"))
            if not note:
                continue
            for slot in slots:
                if event.get("slots") == [slot["slot"]]:
                    slot["usb_note"] = note
                    if event.get("off_confirmed") is not True or event.get("idle") != "STATUS IDLE 0 0 0":
                        slot["check_off"] = True
    if machine == 2 and source == "HP_TCP" and data.get("hp_stage"):
        pre = data.get("hp_preflight", {})
        before = str(pre.get("before", "")).strip().upper()
        after = str(pre.get("after", "")).strip().upper()
        parts = []
        if before in ("MAN", "BUS"):
            parts.append("原模式 " + before)
        if pre.get("command") == "TRIG:SOUR BUS":
            parts.append("已回读 BUS" if after == "BUS" else "未确认 BUS")
        stage = data["hp_stage"]
        if stage in ("waiting", "received"):
            parts.append("已发送 1 次 TRG")
            if type(data.get("hp_lines")) is int:
                parts.append(f"收到 {data['hp_lines']} 行")
        else:
            parts.append("触发发送未确认" if stage == "sending" else "未发送 TRG")
        if data.get("freshness") == "possible_repeat":
            parts.append("与上次重复，待核")
        run["hp_status"] = "　·　".join(parts)
    if machine == 1 and source == "voltage" and type(data.get("usb_reused")) is bool:
        run["usb_reused"] = data["usb_reused"]
        for key in ("board_setup_ms", "usb_setup_ms", "scan_ms"):
            run[key] = _value(data.get(key))
    return run


def _matches(row, code):
    if "tag_id" in row:
        return code.casefold() == (row["tag_id"] or "").casefold()
    return code == row.get("code") or code in row.get("cells", [])


def field_history(root: Path, machine: int, cycle=None, code=""):
    """Read only existing machine reports. Never accept a client-supplied path."""
    records = dict(machine=machine, runs=[], skipped=0)
    base = root / ("m1" if machine == 1 else "m23")
    try:
        _stat(root)
        _stat(base)
    except FileNotFoundError:
        return records
    files = []
    for folder in base.iterdir():
        match = re.fullmatch(rf"M{machine}-([1-9][0-9]{{0,9}})-([A-Za-z_]+)-[0-9a-f]{{10,12}}", folder.name)
        if not match:
            continue
        batch, source = int(match[1]), match[2]
        if source not in SOURCES[machine] or cycle is not None and cycle != batch:
            continue
        try:
            if not stat.S_ISDIR(_stat(folder).st_mode):
                continue
            path = folder / "report.json"
            info = _stat(path)
            if machine == 2:
                try:
                    info = _stat(folder / "supplement.json")
                    path = folder / "supplement.json"
                except FileNotFoundError:
                    pass
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise ValueError
            files.append((info.st_mtime_ns, path, batch, source))
        except FileNotFoundError:
            continue  # A running test has not saved its report yet.
        except (OSError, ValueError):
            records["skipped"] += 1
    for _, path, batch, source in sorted(files, reverse=True):
        try:
            run = _project(path, machine, batch, source)
            if code:
                run["matches"] = [s["slot"] for s in run["slots"] if _matches(s, code)]
                if not run["matches"]:
                    continue
            records["runs"].append(run)
            if len(records["runs"]) >= LIMIT:
                break
        except (OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            records["skipped"] += 1
    return records
