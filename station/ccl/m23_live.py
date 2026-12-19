"""One bench run for M2/M3. No actuator, PLC, MES or simulated driver."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
import math
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from .hp_codes import read_cells
from .meters import judge_battery, judge_power, parse_scan
from .model import Piece
from .plc import Frame, Kind, handshake_preview
from .workflow import apply_cell_codes, check_unique, result_for, valid_code


MAX_RAW = 65536
TRIGGER = b"TRG\n"  # HP3561H V3.0, printed pp. 73, 77–78. RV and channels preset.


def _unique_object(items):
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError(f"JSON 重复字段 {key}")
        obj[key] = value
    return obj


def _json(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)


def _save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")


def _ms(start):
    return round((monotonic() - start) * 1000, 3)


def _copy_input(path, dest, limit=MAX_RAW):
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"{path} 须为不超过 {limit // 1024} KiB 的文件")
    raw = path.read_bytes()
    dest.write_bytes(raw)
    return raw


def _check_hp_stop(stop):
    if stop is not None and stop.is_set():
        raise InterruptedError("已停止本批电检，请确认仪表空闲后再开始新批次")


def _hp_capture(args, folder, report, *, stop=None):
    """A fresh TCP session per batch. No retry or FETCH of an older result."""
    response = folder / "hp.raw"
    _check_hp_stop(stop)
    if args.replay:
        return _copy_input(args.replay, response)
    buf = bytearray()
    trace = report["chunks"] = []
    with socket.create_connection((str(args.host), args.port), args.timeout) as sock:
        # Refuse a pre-existing stream. This cannot rule out late data from a
        # previous trigger, so the instrument must also be idle and exclusive.
        sock.settimeout(0.05)
        try:
            pending = sock.recv(4096)
        except TimeoutError:
            pass
        else:
            (folder / "pretrigger.raw").write_bytes(pending)
            raise ValueError("触发前已有数据或连接关闭，请检查广播模式与协议")
        sock.settimeout(args.timeout)
        _check_hp_stop(stop)
        (folder / "trigger.raw").write_bytes(TRIGGER)
        start = monotonic()
        sock.sendall(TRIGGER)
        complete_at = None
        try:
            while True:
                _check_hp_stop(stop)
                # Read past the eighth terminator briefly to catch extra channels.
                end = start + args.timeout if complete_at is None else complete_at + 0.1
                remaining = end - monotonic()
                if remaining <= 0:
                    break
                poll = stop is not None and remaining > 0.1
                sock.settimeout(0.1 if poll else remaining)
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    if poll:
                        continue
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                trace.append({"offset_ms": _ms(start), "bytes": len(chunk)})
                if len(buf) > MAX_RAW:
                    raise ValueError("HP 回包超过 64 KiB，检查连续广播")
                if complete_at is None and buf.count(b"\n") >= 8:
                    complete_at = monotonic()
                    report["trigger_to_eight_lines_ms"] = _ms(start)
                    if complete_at - start > args.timeout:
                        raise TimeoutError("八行回包超过时限")
        finally:
            response.write_bytes(buf)
        _check_hp_stop(stop)
        if complete_at is None:
            report["errors"].append(f"超时或提前断开，仅收到 {buf.count(10)} 个 LF")
    return bytes(buf)


def _battery(args, folder, report, pieces, *, stop=None):
    active = {s: p for s, p in pieces.items() if s not in args.empty}
    if args.qr_file:
        codes = _json(_copy_input(args.qr_file, folder / "codes.json"))
        count, rows = read_cells(args.cycle, active, codes)
        report["cells_per_slot"] = count
    raw = _hp_capture(args, folder, report, stop=stop)
    errors = report["errors"]
    if raw.count(b"\n") != 8 or not raw.endswith(b"\n"):
        errors.append("须收齐八行且每行以 LF 或 CRLF 结束，拒绝截断或额外数据")
    # Keep every valid reading for diagnosis, but a damaged scan never yields
    # an actionable subset. Use the shared parser for units and failure codes.
    mapped = dict(zip(args.channels, pieces.values()))
    missing = set(mapped)
    for line_no, row in enumerate(raw.removesuffix(b"\n").split(b"\n"), 1):
        suffix = row.removesuffix(b"\r").split(b",")[-1]
        if len(suffix) != 2 or not suffix.isdigit() or int(suffix) not in mapped:
            errors.append(f"第 {line_no} 行通道号错误或不在映射表内")
            continue
        ch = int(suffix)
        if ch not in missing:
            errors.append(f"第 {line_no} 行通道 {ch:02} 重复")
            continue
        missing.remove(ch)
        try:
            volts, ohms = parse_scan(row + b"\n", {ch})[ch]
        except ValueError as exc:
            errors.append(f"第 {line_no} 行通道 {ch:02}：{exc}")
            continue
        mapped[ch].values.update(volts=volts, ohms=ohms)
    if missing:
        errors.append(f"缺少通道 {sorted(missing)}")
    for p in pieces.values():
        if errors:
            p.decide("HOLD", "整批回包异常，核查原文")
        elif p.slot in args.empty:
            p.decide("HOLD", "声明为空位，仅记录实际回包")
        elif p.values["ohms"] <= 0:
            p.decide("HOLD", "零阻或负阻，复核接触、短路与调零")
        elif not args.voltage:
            p.decide("HOLD", "仅采集，未给判定配方")
        else:
            status = judge_battery(p.values["volts"], p.values["ohms"],
                                   *args.voltage, args.resistance_lt)
            p.decide(status, {"OK": "电检合格", "NG": "电压或电阻越限",
                              "HOLD": "读数无效，核查调零或接触"}[status])
        if p.slot in active:
            p.values["electrical"] = p.status

    frame = Frame(Kind.START, 2, args.cycle, sum(1 << (s - 1) for s in active))
    result = result_for(frame, {"slots": [asdict(p) for p in active.values()]})
    report["electrical_preview"] = {
        "preview_only": True, "active_mask": frame.mask,
        "ccl1_preview": handshake_preview(result),
        "ng_mask": result.ng, "hold_mask": result.hold,
        "would_mark": [s for s, p in active.items() if p.status == "NG"],
    }
    if args.qr_file:
        apply_cell_codes(active, rows, count)


def _interpreter(executable):
    if executable:
        python = executable.resolve(strict=True)
        if getattr(sys, "frozen", False) and python == Path(sys.executable).resolve():
            raise ValueError("请指定外部 Python 解释器")
        return [str(python)]
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    python = shutil.which("python")
    if python and "windowsapps" not in python.lower():
        return [python]
    launcher = shutil.which("py")
    if launcher:
        return [launcher, "-3"]
    raise ValueError("未找到 Python 3，请用 --python 指定解释器，或改用现场 .exe")


def _adapter(path, req, folder, timeout, python):
    """One trusted local program per request. Never interpret a shell command."""
    program = str(path.resolve(strict=True))
    if getattr(sys, "frozen", False) and Path(program) == Path(sys.executable).resolve():
        raise ValueError("现场程序不能指定为联调工具本身")
    cmd = [*_interpreter(python), "-B", "-X", "utf8", program] if path.suffix.lower() == ".py" else [program]
    payload = (json.dumps(req, ensure_ascii=False, allow_nan=False) + "\n").encode()
    base = folder / f"slot-{req['slot']}"
    base.with_suffix(".request.json").write_bytes(payload)
    with base.with_suffix(".stdout").open("xb") as out, base.with_suffix(".stderr").open("xb") as err:
        run = subprocess.run(cmd, input=payload, stdout=out, stderr=err, timeout=timeout,
                             shell=False, check=False)
    if run.returncode:
        raise ValueError(f"现场程序返回 {run.returncode}，见本槽 stderr")
    source = base.with_suffix(".stdout")
    if source.stat().st_size > MAX_RAW:
        raise ValueError("现场程序应答超过 64 KiB")
    return _json(source.read_bytes())


def _validate_reading(row, req, live):
    if not isinstance(row, dict):
        raise ValueError("应答须为 JSON 对象")
    for key in ("cycle", "slot", "port"):
        if type(row.get(key)) is not int or row[key] != req[key]:
            raise ValueError(f"应答 {key} 不符")
    if live and row.get("request_id") != req["request_id"]:
        raise ValueError("应答请求号不符，拒绝旧读数")
    if not isinstance(row.get("raw"), str) or not row["raw"].strip():
        raise ValueError("缺少仪器原文")
    if row.get("status") not in ("OK", "NO_SIGNAL", "TIMEOUT", "ERROR"):
        raise ValueError("仪器状态未知")
    if row["status"] != "OK":
        return
    for key in ("channel", "field"):
        if not valid_code(row.get(key)) or (req[key] and req[key] != row[key]):
            raise ValueError(f"测量条件 {key} 缺失或不符")
    if type(row.get("compensated")) is not bool:
        raise ValueError("须说明仪器是否已补偿")
    if type(row.get("dbm")) not in (float, int) or not math.isfinite(row["dbm"]):
        raise ValueError("dBm 必须是有限数")


def _manual(req, compensated):
    raw = input(f"槽 {req['slot']} / RF{req['port']} 请输入本次实测 dBm 或 NO_SIGNAL > ").strip()
    row = {**req, "status": "NO_SIGNAL" if raw == "NO_SIGNAL" else "OK",
           "raw": raw, "compensated": compensated}
    if row["status"] == "OK":
        row["dbm"] = float(raw)
    return row


def _bind_codes(args, folder, pieces):
    if args.qr_file:
        codes = _json(_copy_input(args.qr_file, folder / "codes.json"))
        if (not isinstance(codes, dict) or type(codes.get("cycle")) is not int
                or codes["cycle"] != args.cycle or not isinstance(codes.get("slots"), dict)
                or set(codes["slots"]) - {str(slot) for slot in pieces}):
            raise ValueError("二维码文件批次或槽位不符")
        for slot, p in pieces.items():
            qr = codes["slots"].get(str(slot))
            p.code = qr if valid_code(qr) else ""
    elif args.manual:
        for slot, p in pieces.items():
            qr = input(f"槽 {slot} 成品二维码，缺码按回车 > ")
            p.code = qr if valid_code(qr) else ""
        _save(folder / "codes.json", {"cycle": args.cycle,
              "slots": {str(slot): p.code for slot, p in pieces.items()}})


def load_cmw(args):
    from .cmw_live import load_profile
    profile = load_profile(args.scpi_profile)
    for key in ("channel", "field"):
        expected = getattr(profile, key)
        if getattr(args, key) not in (None, expected):
            raise ValueError(f"CMW100 {key} 与配方不一致")
        setattr(args, key, expected)
    ports = {port for slot, port in enumerate(args.ports, 1) if slot not in args.empty}
    if not ports <= profile.routes.keys():
        raise ValueError("CMW100 配方缺少所选射频口")
    if profile.trigger_s >= args.timeout:
        raise ValueError("CMW100 触发时限须小于单槽通信时限")
    if args.power and any(profile.routes[p].attenuation_db and
                          args.correction_db[0 if len(args.ports) == 1 else p - 1] for p in ports):
        raise ValueError("仪器已补偿，软件修正量必须为 0")
    return profile


def _power(args, folder, report, pieces, *, stop=None):
    profile = load_cmw(args) if args.scpi_profile else None
    live = bool(profile or args.adapter)
    if profile:
        report["config"].update(channel=args.channel, field=args.field)
    rows = {}
    if args.replay:
        readings = _json(_copy_input(args.replay, folder / "source.json", 16 * MAX_RAW))
        if not isinstance(readings, list):
            raise ValueError("回放文件须为逐槽 JSON 数组")
        for row in readings:
            slot = row.get("slot") if isinstance(row, dict) else None
            if type(slot) is not int or slot not in pieces or slot in rows:
                raise ValueError("回放含非法、额外或重复槽位")
            rows[slot] = row
    _bind_codes(args, folder, pieces)
    captured = []
    for slot, p in pieces.items():
        if stop is not None and stop.is_set():
            raise InterruptedError("已停止，取消后续槽位")
        port = p.values["port"]
        req = {"request_id": uuid4().hex, "cycle": args.cycle, "slot": slot,
               "port": port, "channel": args.channel, "field": args.field}
        start = monotonic()
        try:
            if profile:
                from .cmw_live import measure
                row = measure(profile, req, folder, args.timeout)
            elif args.adapter:
                row = _adapter(args.adapter, req, folder, args.timeout, args.python)
            elif args.manual:
                row = _manual(req, args.compensated)
            else:
                row = rows.get(slot)
            _validate_reading(row, req, live)
            p.values["acquisition"] = row["status"]
            if row["status"] != "OK":
                p.decide("HOLD", f"无有效信号：{row['status']}")
                report["errors"].append(f"槽 {slot}：{row['status']}")
                # A stale numeric field in a failure must never be reused.
                row = {k: row[k] for k in ("cycle", "slot", "port", "status", "raw")}
            else:
                p.values.update(raw_dbm=row["dbm"], channel=row["channel"], field=row["field"],
                                compensated=row["compensated"])
                if not args.power:
                    p.decide("HOLD", "仅采集，未给功率配方")
                else:
                    correction = args.correction_db[0 if len(args.ports) == 1 else port - 1]
                    if row["compensated"] and correction:
                        raise ValueError("仪器已补偿，软件修正量必须为 0")
                    status, value = judge_power(row["dbm"], correction, *args.power)
                    if status == "HOLD":
                        raise ValueError("功率或补偿无效")
                    p.values.update(correction_db=correction, dbm=value, rf=status)
                    p.decide(status, "功率合格" if status == "OK" else "功率越限")
            captured.append(row)
            _save(folder / "readings.json", captured)
            if row["status"] in ("TIMEOUT", "ERROR") and live:
                break
        except (OSError, ValueError, OverflowError, subprocess.TimeoutExpired, EOFError) as exc:
            p.decide("HOLD", str(exc) or "读取失败")
            report["errors"].append(f"槽 {slot}：{p.reason}")
            if live or isinstance(exc, EOFError):
                break  # Lost correlation. Do not issue another command or retry automatically.
        finally:
            if not args.replay:
                p.values["elapsed_ms"] = _ms(start)
    for p in pieces.values():
        if not p.code and p.status != "HOLD":
            p.decide("HOLD", "缺少有效成品二维码")
    check_unique(pieces, lambda _: False)


def _mapping(text):
    return [int(n) for n in text.split(",")]


def _arguments(argv):
    parser = argparse.ArgumentParser(description="二、三号机单批联调。仅保存本地结果，不发 PLC。")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--cycle", type=int, required=True)
    common.add_argument("--timeout", type=float, default=5)
    common.add_argument("--out", type=Path, default=Path("data/m23"))
    modes = parser.add_subparsers(dest="device", required=True)
    hp = modes.add_parser("hp", parents=[common], allow_abbrev=False, help="HP3561-12H 八路 R/V")
    source = hp.add_mutually_exclusive_group(required=True)
    source.add_argument("--host", type=IPv4Address)
    source.add_argument("--replay", type=Path)
    hp.add_argument("--port", type=int)
    hp.add_argument("--confirm-scpi", action="store_true", help="已确认多路 RV、空闲、ASCII SCPI")
    hp.add_argument("--channels", type=_mapping, default=list(range(1, 9)))
    hp.add_argument("--empty", type=_mapping, default=[], help="已知空槽，仍要求仪器返回八行")
    hp.add_argument("--qr-file", type=Path, help="按批次和原槽位绑定每槽 1 或 2 个电芯码")
    hp.add_argument("--voltage", type=float, nargs=2)
    hp.add_argument("--resistance-lt", type=float)
    cmw = modes.add_parser("cmw", parents=[common], allow_abbrev=False, help="CMW100 单口或八口")
    source = cmw.add_mutually_exclusive_group(required=True)
    source.add_argument("--adapter", type=Path, help="受信任的现场 .py 或 .exe 读取程序")
    source.add_argument("--scpi-profile", type=Path, help="已核实的 CMW100 SCPI 配方")
    source.add_argument("--manual", action="store_true")
    source.add_argument("--replay", type=Path)
    cmw.add_argument("--python", type=Path, help="现场 .py 适配器的 Python 解释器路径")
    cmw.add_argument("--confirm-scpi", action="store_true", help="确认 CMW100 空闲、独占并允许配置及触发")
    cmw.add_argument("--empty", type=_mapping, default=[], help="八口模式跳过的空槽号，逗号分隔")
    cmw.add_argument("--ports", type=_mapping, default=list(range(1, 9)))
    cmw.add_argument("--slot", type=int, help="单口时指定原槽位，默认等于端口")
    cmw.add_argument("--qr-file", type=Path)
    cmw.add_argument("--channel")
    cmw.add_argument("--field")
    cmw.add_argument("--compensated", action="store_true", help="人工读数已含仪器补偿")
    cmw.add_argument("--power", type=float, nargs=2)
    cmw.add_argument("--correction-db", type=float, nargs="+")
    a = parser.parse_args(argv)
    if not 1 <= a.cycle <= 0x7fffffff or not 0 < a.timeout <= 120:
        parser.error("检查批次号和超时秒数（最大 120）")
    if a.device == "hp":
        if a.host and not (a.confirm_scpi and a.port and 1 <= a.port <= 65535):
            parser.error("现场采集须指定 --port 和 --confirm-scpi")
        if len(a.channels) != 8 or len(set(a.channels)) != 8 or not set(a.channels) <= set(range(1,13)):
            parser.error("--channels 须为八个不同的 1–12 通道号，逗号分隔")
        if not set(a.empty) < set(range(1,9)) or len(a.empty) != len(set(a.empty)):
            parser.error("空槽须为不重复的 1–8，且至少有一槽非空")
        if a.voltage or a.resistance_lt is not None:
            if not (a.voltage and -20 <= a.voltage[0] < a.voltage[1] <= 20
                    and a.resistance_lt is not None and 0 < a.resistance_lt <= 31):
                parser.error("判定须同时给有效的 --voltage 和 --resistance-lt")
    else:
        if (len(a.ports) not in (1, 8) or len(set(a.ports)) != len(a.ports)
                or not set(a.ports) <= set(range(1,9))):
            parser.error("--ports 须为一个或八个不同的 1–8 端口号，逗号分隔")
        if a.slot is not None and (len(a.ports) != 1 or not 1 <= a.slot <= 8):
            parser.error("--slot 仅适用于单口测试")
        if a.empty and (len(a.ports) != 8 or len(set(a.empty)) != len(a.empty)
                        or not set(a.empty) < set(range(1, 9))):
            parser.error("--empty 仅适用于八口，至少保留一个有料槽")
        if bool(a.scpi_profile) != a.confirm_scpi:
            parser.error("CMW100 内置采集须同时给 --scpi-profile 与 --confirm-scpi")
        if a.adapter and a.adapter.suffix.lower() not in (".py", ".exe"):
            parser.error("只接受本机 .py 或 .exe")
        if a.python and (not a.adapter or a.adapter.suffix.lower() != ".py"):
            parser.error("--python 仅适用于 .py 现场程序")
        if a.compensated and not a.manual:
            parser.error("--compensated 只适用于人工抄录")
        if a.manual or (a.power and not a.scpi_profile):
            if not valid_code(a.channel) or not valid_code(a.field):
                parser.error("人工抄录或判定须明确 --channel 和 --field")
        if a.power or a.correction_db:
            if not (a.power and a.power[0] < a.power[1] and a.correction_db
                    and len(a.correction_db) == len(a.ports)
                    and all(map(math.isfinite, a.power + a.correction_db))):
                parser.error("须同时给 --power 和按物理端口顺序的 --correction-db")
    return a


def main(argv=None, *, stop=None, folder=None):
    args = _arguments(argv)
    hp = args.device == "hp"
    machine = 2 if hp else 3
    source = ("REPLAY" if args.replay else "HP_TCP" if hp else "MANUAL" if args.manual
              else "CMW_SCPI" if args.scpi_profile else "ADAPTER")
    mapping = args.channels if hp else args.ports
    slots = [args.slot or mapping[0]] if len(mapping) == 1 else list(range(1, 9))
    pieces = {s: Piece(s, values={"channel" if hp else "port": n}) for s,n in zip(slots, mapping)
              if hp or s not in args.empty}
    active = {s:p for s,p in pieces.items() if s not in args.empty}
    frame = Frame(Kind.START, machine, args.cycle, sum(1 << (s - 1) for s in active))
    folder = folder or args.out / f"M{machine}-{args.cycle}-{source}-{uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    start = monotonic()
    report = {"machine": machine, "cycle": args.cycle, "source": source,
              "started_utc": datetime.now(timezone.utc).isoformat(), "errors": [],
              "config": {k:str(v) if isinstance(v, (Path, IPv4Address)) else v
                         for k,v in vars(args).items()}}
    try:
        if stop is not None and stop.is_set():
            raise InterruptedError("启动已取消")
        (_battery if hp else _power)(args, folder, report, pieces, stop=stop)
        if stop is not None and stop.is_set():
            raise InterruptedError("本批已停止")
    except (OSError, ValueError, OverflowError, KeyboardInterrupt, EOFError) as exc:
        report.pop("electrical_preview", None)
        report["errors"].append(f"{type(exc).__name__} {exc}" if str(exc) else "操作中断或输入结束")
        for p in pieces.values():
            p.decide("HOLD", "本批异常，检查错误记录")
    report.update(elapsed_ms=_ms(start), slots=[asdict(p) for p in pieces.values()])
    result = result_for(frame, {"slots": [asdict(p) for p in active.values()]})
    ng = [p for p in active.values() if p.status == "NG"]
    handoff = {"preview_only": True, "source": source, "machine": machine, "cycle": args.cycle,
               "ccl1_preview": handshake_preview(result),
               "active_mask": frame.mask, "ng_mask": result.ng, "hold_mask": result.hold,
               "would_mark": [p.slot for p in ng],
               "label_preview": [{"slot": p.slot, "code": p.code or None, "reason": p.reason}
                                 for p in ng]}
    _save(folder / "report.json", report)
    _save(folder / "handoff.json", handoff)
    print(f"{source} · {folder.resolve()} · 未发送 PLC")
    for p in pieces.values():
        print(p.slot, p.status, p.reason, p.values)
    for error in report["errors"]:
        print(error, file=sys.stderr)
    return 1 if report["errors"] or result.hold else 0


if __name__ == "__main__":
    sys.exit(main())
