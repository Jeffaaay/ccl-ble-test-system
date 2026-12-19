from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from math import isfinite

from .ble import consensus, decode_tag_id
from .inkjet import accepted, field_packet
from .meters import judge_battery, judge_power, parse_scan
from .model import Bench, Capture, Piece, js_serial, occupied
from .plc import Frame, Kind


def valid_code(code):
    return isinstance(code, str) and code.isprintable() and bool(code) and code == code.strip()


def number(value):
    return type(value) in (int, float) and isfinite(value)


def evaluate_ble(p: Piece, sample: Capture, cycle: int, profile: dict) -> bool:
    """Return whether a single-unit RF retry is eligible. Never replace an identity."""
    cfg = profile["station1"]
    n = len(p.attempts) + 1
    port = cfg["ports"][p.slot - 1] if n == 1 else cfg["retest"]
    if (sample.cycle, sample.slot, sample.attempt, sample.port) != (cycle, p.slot, n, port):
        p.decide("HOLD", "采集批次、槽位或端口不符")
        return False
    if not number(sample.elapsed_ms) or sample.elapsed_ms < 0:
        p.decide("HOLD", "采集时间异常")
        return False
    log = {"attempt": n, "port": port, "elapsed_ms": sample.elapsed_ms}
    p.attempts.append(log)
    if n == 1:
        expected = cfg["js_serials"][0]
        wave = sample.wave_v
        if (sample.js_serial != expected or not wave or len(wave) < 3
                or not all(map(number, wave)) or not 0 < min(wave) < max(wave)):
            p.decide("HOLD", "电压波形缺失或仪表不符")
            return False
        p.values.update(serial=expected, window_ms=cfg["voltage_window_ms"],
                        wave_v=sample.wave_v, min_v=min(sample.wave_v))
    if sample.elapsed_ms > cfg["rf_timeout_ms"]:
        log["decision"] = "超时"
        p.decide("HOLD", "蓝牙超时，待核实")
        return True
    if len(sample.powers) != 3 or not all(map(number, sample.powers)):
        p.decide("HOLD", "缺少有效射频读数")
        return False
    log["dbm"] = sample.powers
    try:
        tag = consensus([decode_tag_id(data) for data in sample.corrected_payloads])
    except ValueError:
        p.decide("HOLD", "三频道身份无法确认")
        return False
    log["id"] = tag
    if p.code and tag != p.code:
        p.decide("HOLD", "复测身份与初测不符")
        return False
    p.code = tag
    lo, hi = profile["limits"]["ble_dbm"]
    passed = all(lo <= dbm <= hi for dbm in sample.powers)
    log["decision"] = "OK" if passed else "功率越限"
    if passed:
        p.decide("OK", "射频合格")
    else:
        p.decide("NG", "射频功率越限")
    return not passed


def check_unique(pieces: dict[int, Piece], seen: Callable[[str], bool]) -> None:
    codes = Counter(c for p in pieces.values() for c in p.values.get("cells", [p.code]) if c)
    for p in pieces.values():
        for c in p.values.get("cells", [p.code]):
            if c and (codes[c] > 1 or seen(c)):
                p.decide("HOLD", "编号重复，待核实")
                break


def run_ble(req: Frame, cfg: dict, bench: Bench, parts: dict[int, Piece], events: list, seen, record):
    retries = []
    serial = js_serial(cfg["station1"])
    for step, slot in enumerate(sorted(parts), 1):
        sample = bench.measure(slot)
        if not isinstance(sample, Capture) or sample.slot != slot:
            raise ValueError("单路响应与槽位不符")
        parts[slot].values["step"] = step
        events.append(f"第 {step} 步 · 槽 {slot} · {serial} 采集后断开")
        if evaluate_ble(parts[slot], sample, req.cycle, cfg):
            retries.append(slot)

    for slot in retries:
        for attempt in range(2, 2 + cfg["station1"]["retests"]):
            events.append(f"槽 {slot} · 单片射频复测")
            if not evaluate_ble(parts[slot], bench.retest(slot, attempt), req.cycle, cfg):
                break

    check_unique(parts, seen)
    blocked = False
    for slot in range(1, 9):
        p = parts.get(slot)
        if not p or p.status != "OK":
            events.append(f"槽 {slot} · 保留空位，不喷码")
            continue
        if blocked:
            p.decide("HOLD", "喷码队列待核对")
            continue
        packet = field_packet(p.code)
        record(slot, p.code, "PENDING")
        p.values.update(print_state="结果未知", sent_code=p.code)
        try:
            receipt = bench.send_field(slot, packet)
            if not accepted(receipt):
                record(slot, p.code, "REJECTED")
                p.values["print_state"] = "接收被拒"
                p.decide("HOLD", "喷码软件拒收，检查队列")
                blocked = True
                continue
        except (OSError, ValueError):
            p.decide("HOLD", "喷码回执异常，禁止重发")
            blocked = True
            continue
        record(slot, p.code, "RECEIVED")
        p.values["print_state"] = "已接收"
        try:
            result = bench.verify(slot)
        except (OSError, ValueError):
            p.decide("HOLD", "已接收喷码数据，核验结果未知")
            blocked = True
            continue
        if (result.cycle, result.slot) != (req.cycle, slot):
            p.decide("HOLD", "核验位置不符")
            blocked = True
            continue
        p.values.update(qr=result.qr, reread=result.tag, grade_ok=result.grade_ok,
                        verify_port=cfg["station1"]["verify"])
        if not valid_code(result.qr) or not valid_code(result.tag):
            p.decide("HOLD", "第九路未读全")
            blocked = True
        elif result.tag != p.code or result.qr != p.code:
            p.decide("HOLD", "二维码、复读身份与初测不一致")
            blocked = True
        elif type(result.grade_ok) is not bool:
            p.decide("HOLD", "评级缺失或无效")
        elif not result.grade_ok:
            p.decide("NG", "印刷质量不合格")
        else:
            record(slot, p.code, "VERIFIED")
            p.values["print_state"] = "已核验"
            p.decide("OK", "复测通过，核验一致" if len(p.attempts) > 1 else "身份核验一致")
        events.append(f"槽 {slot} · 第九路 · {p.reason}")


def apply_cell_codes(parts, rows, count, seen=lambda _: False):
    for slot, p in parts.items():
        cells = rows[slot]
        p.values["cells"] = cells
        p.code = ""
        status = p.values.get("electrical", "HOLD")
        if status in ("OK", "NG"):
            p.decide(status, "电检合格" if status == "OK" else "电压或电阻越限")
        if len(cells) == count and all(map(valid_code, cells)):
            p.code = cells[0]
        elif status != "HOLD":
            p.decide("HOLD", "电芯码缺失")
    check_unique(parts, seen)


def run_battery(req, cfg, bench, parts, events, seen):
    mapping = cfg["station2"]["channels"]
    limits = cfg["limits"]
    if not parts:
        return
    events.append("电检 · 按返回的通道号匹配槽位")
    data = parse_scan(bench.scan_battery(list(parts)), {mapping[n-1] for n in parts})
    for slot, p in parts.items():
        channel = mapping[slot-1]
        volts, ohms = data[channel]
        result = judge_battery(volts, ohms, *limits["battery_v"], limits["resistance_lt_ohm"]) if ohms > 0 else "HOLD"
        p.values.update(channel=channel, volts=volts, ohms=ohms, electrical=result)
        p.decide(result, {"OK": "电检合格", "NG": "电压或阻值越限", "HOLD": "无效读数"}[result])
    events.append("记录贴标需求 · 下游补录电芯码")
    cells = {s: bench.read_cells(s) for s in parts}
    apply_cell_codes(parts, cells, cfg["station2"].get("cells_per_slot", 2), seen)


def run_power(req, cfg, bench, parts, events, seen):
    limits = cfg["limits"]
    for slot, p in parts.items():
        port = cfg["station3"]["ports"][slot-1]
        offset = limits["correction_db"][slot-1]
        events.append(f"槽 {slot} · RF{port}")
        p.values.update(port=f"RF{port}", correction_db=offset)
        try:
            raw = bench.read_power(slot, port)
            status, value = judge_power(raw, offset, *limits["bond_dbm"])
            if status != "HOLD":
                p.values.update(raw_dbm=raw, dbm=round(value, 5))
            p.decide(status, {"OK": "功率合格", "NG": "功率越限", "HOLD": "读数异常"}[status])
        except TimeoutError:
            p.decide("HOLD", "射频读取超时")
        p.code = bench.read_code(slot)
        if not valid_code(p.code):
            p.decide("HOLD", "二维码缺失")
    check_unique(parts, seen)


def execute(req: Frame, cfg: dict, bench: Bench, seen=lambda code: False,
            record=lambda slot, code, state: None) -> dict:
    if req.kind != Kind.START:
        raise ValueError("仅接受 START")
    parts = {s: Piece(s) for s in occupied(req)}
    events = []
    if req.machine == 1:
        run_ble(req, cfg, bench, parts, events, seen, record)
    else:
        run = {2: run_battery, 3: run_power}[req.machine]
        run(req, cfg, bench, parts, events, seen)
    return {"slots": [asdict(p) for p in parts.values()], "events": events}


def result_for(req: Frame, report: dict) -> Frame:
    slots = report["slots"]
    if [p["slot"] for p in slots] != occupied(req):
        raise ValueError("槽位结果不完整")
    ng = hold = 0
    for p in slots:
        bit = 1 << (p["slot"] - 1)
        if p["status"] == "NG":
            ng |= bit
        elif p["status"] == "HOLD":
            hold |= bit
        elif p["status"] != "OK":
            raise ValueError("未知判定")
    return Frame(Kind.RESULT, req.machine, req.cycle, req.mask, ng, hold, ng if req.machine != 1 else 0)
