"""CMW100 BLE LE1M single-shot power over a verified SCPI socket. See docs/CMW100.md."""

from dataclasses import dataclass
from ipaddress import IPv4Address
import json
import math
from pathlib import Path
import re
import select
import socket
from . import wire
from time import monotonic


FREQUENCY_HZ = {"37": 2402000000, "38": 2426000000, "39": 2480000000}
POWER_FIELDS = {"nominal_power_dbm": 2, "peak_power_dbm": 3}


@dataclass(frozen=True)
class Route:
    connector: str
    converter: str
    attenuation_db: float


@dataclass(frozen=True)
class Profile:
    host: str
    port: int
    idn: str
    instance: int
    channel: str
    field: str
    trigger_s: float
    routes: dict[int, Route]


def _unique(items):
    obj = dict(items)
    if len(items) != len(obj):
        raise ValueError("CMW100 配方存在重复字段或端口")
    return obj


def load_profile(path):
    path = Path(path)
    if path.stat().st_size > 65536:
        raise ValueError("CMW100 配方过大")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("CMW100 配方嵌套层级错误") from exc
    if not isinstance(cfg, dict) or cfg.pop("enabled", None) is not True:
        raise ValueError("CMW100 自动读取未启用，请先核对现场参数")
    if set(cfg) != set(Profile.__annotations__):
        raise ValueError("CMW100 配方字段不符，参见 cmw.example.json")
    if not isinstance(cfg["host"], str) or IPv4Address(cfg["host"]).is_unspecified:
        raise ValueError("请填写经确认的 SCPI 服务 IPv4")
    if type(cfg["port"]) is not int or not 1 <= cfg["port"] <= 65535:
        raise ValueError("请填写经确认的 SCPI 服务端口")
    if type(cfg["instance"]) is not int or not 1 <= cfg["instance"] <= 8:
        raise ValueError("请填写 CMW100 蓝牙测量实例号")
    idn = cfg["idn"]
    if not isinstance(idn, str) or not re.fullmatch(r"[ -~]+", idn):
        raise ValueError("请填写完整的 CMW100 *IDN? 应答")
    parts = [x.strip().upper() for x in idn.split(",")]
    if (len(parts) < 4 or not all(parts) or parts[0].replace(" ", "") != "ROHDE&SCHWARZ"
            or not (parts[1] == "CMW100" or (parts[1] == "CMW" and parts[2].startswith("1201.0002K06/")))):
        raise ValueError("须核对 CMW100 型号、编号和软件版本")
    if not isinstance(cfg["channel"], str) or cfg["channel"] not in FREQUENCY_HZ:
        raise ValueError("请选择 LE1M 广播信道 37、38 或 39")
    if not isinstance(cfg["field"], str) or cfg["field"] not in POWER_FIELDS:
        raise ValueError("须明确使用 nominal_power_dbm 或 peak_power_dbm")
    if type(cfg["trigger_s"]) not in (int, float) or not 0.01 <= cfg["trigger_s"] < 120:
        raise ValueError("须指定有效的触发等待秒数")
    if not isinstance(cfg["routes"], dict) or not cfg["routes"]:
        raise ValueError("缺少已核对的射频口")
    routes = {}
    for key, item in cfg["routes"].items():
        if (not re.fullmatch("[1-8]", key) or not isinstance(item, dict)
                or set(item) != set(Route.__annotations__)):
            raise ValueError("射频口或路径格式不符")
        route = Route(**item)
        if (not isinstance(route.connector, str) or not re.fullmatch(r"[A-Z][A-Z0-9]{1,3}", route.connector)
                or not isinstance(route.converter, str) or not re.fullmatch(r"I?RX[1-4][1-4]?", route.converter)
                or type(route.attenuation_db) not in (int, float) or not -50 <= route.attenuation_db <= 90):
            raise ValueError(f"RF{key} 须核对接头、接收模块和外部衰减 dB")
        if any(r.connector == route.connector for r in routes.values()):
            raise ValueError("不同物理端口重复配置了同一接头")
        routes[int(key)] = route
    cfg["routes"] = routes
    return Profile(**cfg)


def _number(text):
    if not re.fullmatch(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", text):
        raise ValueError("CMW100 数值格式错误或缺少有效读数")
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("CMW100 数值无效")
    return value


def _power(raw, field):
    parts = [v.strip() for v in raw.split(",")]
    if len(parts) != 6 or not re.fullmatch(r"\+?[0-9]{1,3}", parts[0]):
        raise ValueError("CMW100 LE1M 功率结果须为六个字段")
    if int(parts[0]) != 0:
        raise ValueError(f"CMW100 可靠性码 {parts[0]}，已丢弃数值")
    if not 0 <= _number(parts[1]) <= 100:
        raise ValueError("CMW100 超限百分比异常")
    powers = [_number(x) for x in parts[2:]]
    if not all(-99.99 <= x <= 99.99 for x in powers):
        raise ValueError("CMW100 功率字段超出协议范围")
    return powers[POWER_FIELDS[field] - 2]


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError("CMW100 本槽测量超时")
    return left


def _command(sock, deadline, trace, cmd):
    if select.select([sock], [], [], 0)[0]:
        raise ValueError("CMW100 有残留应答或已断线")
    sock.settimeout(_remaining(deadline))
    trace.append({"command": cmd})
    sock.sendall((cmd + "\n").encode("ascii"))
    if not cmd.endswith("?"):
        return
    buf = bytearray()
    try:
        while b"\n" not in buf:
            sock.settimeout(_remaining(deadline))
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("CMW100 应答中断")
            buf.extend(chunk)
            if len(buf) > 4096:
                raise ValueError("CMW100 应答过长")
        if not re.fullmatch(rb"[ -~]+\r?\n", buf):
            raise ValueError("CMW100 预期单条 ASCII 应答")
        _remaining(deadline)
        return buf.decode("ascii").rstrip("\r\n")
    finally:
        trace[-1]["response"] = buf.decode("ascii", errors="backslashreplace")


def _capture(send, profile, route):
    def check_errors():
        error = send("SYSTem:ERRor?")
        if not re.fullmatch(r'\s*\+?0\s*,\s*"No error\.?"\s*', error, re.I):
            raise ValueError(f"CMW100 SCPI 异常 {error}")

    if send("*IDN?") != profile.idn:
        raise ValueError("CMW100 身份与现场配方不符")
    check_errors()
    base = f"BLUetooth:MEASurement{profile.instance}:"
    select_route = "ROUTe:" + base + "SCENario:SALone"
    cfg = "CONFigure:" + base
    rf = cfg + "RFSettings:"
    hz = FREQUENCY_HZ[profile.channel]
    send("ABORt:" + base + "MEValuation")
    send(f"{select_route} {route.connector},{route.converter}")
    send(rf + f"EATTenuation {route.attenuation_db}")
    send(rf + f"FREQuency {hz}")
    for value in ("DMODe AUTO", "BTYPe LE", "LENergy:PHY LE1M", "PTYPe:LENergy:LE1M ADV"):
        send(cfg + "ISIGnal:" + value)
    for value in ("REPetition SING", "MOEXception OFF", "RESult:PVTime ON", "SCOunt:PVTime 1",
                  f"TOUT {profile.trigger_s}"):
        send(cfg + "MEValuation:" + value)
    send("TRIGger:" + base + f"MEValuation:TOUT {profile.trigger_s}")
    if send("*OPC?").strip() not in ("1", "+1"):
        raise ValueError("CMW100 配置未完成")
    actual = tuple(s.strip().upper() for s in send(select_route + "?").split(","))
    if actual != (route.connector, route.converter):
        raise ValueError("CMW100 实际接头或接收模块不符")
    if (_number(send(rf + "FREQuency?").strip()) != hz
            or _number(send(rf + "EATTenuation?").strip()) != route.attenuation_db):
        raise ValueError("CMW100 频率或衰减回读不符")
    check_errors()
    raw = send("READ:" + base + "MEValuation:PVTime:LENergy:LE1M:CURRent?")
    check_errors()
    return raw


def measure(profile, req, folder, timeout):
    if (not isinstance(req, dict)
            or not isinstance(req.get("request_id"), str) or not req["request_id"].strip()
            or type(req.get("cycle")) is not int or not 1 <= req["cycle"] <= 0x7fffffff
            or type(req.get("slot")) is not int or not 1 <= req["slot"] <= 8
            or type(req.get("port")) is not int or req["port"] not in profile.routes):
        raise ValueError("CMW100 请求号、批次、槽位或端口无效")
    if req.get("channel") not in (None, profile.channel) or req.get("field") not in (None, profile.field):
        raise ValueError("CMW100 信道或字段与配方不一致")
    if type(timeout) not in (float, int) or not profile.trigger_s < timeout <= 120:
        raise ValueError("CMW100 单槽超时秒数须超过触发等待时间，最大 120")
    route = profile.routes[req["port"]]
    trace = {"request": req, "host": profile.host, "port": profile.port, "commands": []}
    path = Path(folder) / f"slot-{req['slot']}.scpi.json"
    with path.open("x", encoding="utf8") as output:
        deadline = monotonic() + timeout
        try:
            with wire.connect(socket.create_connection, (profile.host, profile.port), _remaining(deadline)) as sock:
                def send(cmd):
                    return _command(sock, deadline, trace["commands"], cmd)
                raw = _capture(send, profile, route)
            dbm = _power(raw, profile.field)
            return dict(req, channel=profile.channel, field=profile.field, raw=raw,
                        compensated=route.attenuation_db != 0, dbm=dbm, status="OK")
        except (ValueError, OSError) as exc:
            trace["error"] = str(exc)
            raise
        finally:
            json.dump(trace, output, ensure_ascii=False, indent=2, allow_nan=False)
