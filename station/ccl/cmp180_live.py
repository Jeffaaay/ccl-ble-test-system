"""One CMP180 SCPI measurement instance, one BLE advertising DUT at a time.

Adapted from the v0.5.0 reference implementation.
Importing this module never connects to equipment. See docs/CMP180.md.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import select
import socket
import sys
from threading import Lock
from time import monotonic

from .cmp180_analysis import (DEFAULT_LIMITS, FREQUENCIES, MissedBurst, decide,
                              judge, majority, parse_modulation, parse_payload,
                              parse_power, valid_number, validate_limits)


_RF = "CONFigure:BLUetooth:MEAS:RFSettings:"
_SIG = "CONFigure:BLUetooth:MEAS:ISIGnal:"
_MEAS = "CONFigure:BLUetooth:MEAS:MEValuation:"
_TRIG = "TRIGger:BLUetooth:MEAS:MEValuation:"
_FETCH = "FETCh:BLUetooth:MEAS:MEValuation:"
_INIT = "INIT:BLUetooth:MEAS:MEValuation"
_ERROR = "SYSTem:ERRor?"
_READS = (
    ("pvtime", _FETCH + "PVTime:LENergy:LE1M:CURRent?", parse_power),
    ("modulation", _FETCH + "MODulation:LENergy:LE1M:CURRent?", parse_modulation),
    ("dpayload", "FETCh:BLUetooth:MEASurement:MEValuation:DPAYload:CURRent?", parse_payload),
)
_MAX_RESPONSE = 4096


def compare_reference_98(raw, limits):
    """Recreate the legacy numeric verdict *only* in a detached diagnostic record.

    The v0.5.0 reference read all three fields regardless of reliability. Our normal parsers
    reject nonzero codes. Keep original replies unchanged and never feed this
    comparison to live identity, retry selection or the pass/fail decision.
    """
    old = {}
    missing = None
    for name, _, parse in _READS:
        code, sep, payload = raw[name].partition(",")
        if not sep or code.strip() != "98":
            raise ValueError("同次响应可靠性码不一致，无法对照旧版")
        try:
            old.update(parse("0," + payload))
        except MissedBurst as exc:
            # Even after NAV, validate the remaining frames before continuing.
            missing = dict(outcome=exc.outcome, reason=str(exc), reliability=98)
    if missing:
        return missing
    judge(old, limits)
    return dict(outcome=old["outcome"], checks=old["checks"], reason=old["reason"], reliability=98)


class CMP180Error(OSError):
    """No valid decision can be issued. Reopen the session after inspection."""

    def __init__(self, message, trace, partial):
        super().__init__(message)
        self.trace = trace
        self.partial = partial


def _route(rf_port, attenuation_db):
    if not isinstance(rf_port, str) or not re.fullmatch(r"RF ?[12]\.[1-8]", rf_port):
        raise ValueError("请指定 RF1.1 至 RF1.8 或 RF2.1 至 RF2.8")
    if not valid_number(attenuation_db) or not 0 <= attenuation_db <= 100:
        raise ValueError("请提供有效的外部衰减量 (dB)")
    return rf_port.replace(" ", ""), float(attenuation_db)


def _settings(port, attenuation, trigger_s):
    group, index = port.split(".")
    usage = ", ".join("ON" if i == int(index) else "OFF" for i in range(1, 9))
    yield f'ROUTe:GPRF:GEN:SPATh "{group}.1-{group}.8"'
    yield f"CONFigure:GPRF:GEN:SPATh:USAGe {usage}"
    yield f'ROUT:BLU:MEAS:SPAT "{port}"'
    yield _RF + f"EATTenuation {attenuation:g}"
    yield _RF + "ENPower 0"
    for setting in ("DMODe AUTO", "BTYPe LE", "LENergy:PHY LE1M", "PTYPe:LENergy:LE1M ADV"):
        yield _SIG + setting
    yield _RF + "FREQuency 2402 MHz"
    yield _MEAS + "SCONdition NONE"
    yield _MEAS + "MOEXception OFF"
    yield _MEAS + "RESult:ALL " + ",".join(["OFF"] * 15)
    for result in ("MSCalar", "PSCalar", "SACP", "FDEViation", "PVTime"):
        yield _MEAS + f"RESult:{result} ON"
    for item in ("MODulation", "PVTime", "SACP"):
        yield _MEAS + f"SCOunt:{item} 1"
    yield _MEAS + "RESult:DPAYload ON"
    yield _MEAS + "FRANge:BRATe:MEASurement -10"
    yield _TRIG + f"TOUT {trigger_s:g}"
    yield _TRIG + "THReshold -20"


def _remaining(end):
    left = end - monotonic()
    if left <= 0:
        raise TimeoutError("CMP180 操作超出时限")
    return left


def _elapsed(start):
    return round((monotonic() - start) * 1000, 3)


class CMP180:
    """Use one exclusive connection. Entering resets the identified instrument."""

    def __init__(self, host, port=5025, *, timeout_s=6.0, trigger_s=1.0, limits=None,
                 max_attempts=8):
        if not isinstance(host, str) or not host or host.strip() != host:
            raise ValueError("请提供 CMP180 主机地址")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("TCP 端口无效")
        if (not valid_number(timeout_s) or not valid_number(trigger_s)
                or not 0 < trigger_s < timeout_s <= 120):
            raise ValueError("要求 0 < 单频道触发秒数 < TCP 超时秒数 ≤ 120")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 100:
            raise ValueError("每频道每轮尝试次数必须为 1–100")
        self.host, self.port = host, port
        self.timeout_s, self.trigger_s = timeout_s, trigger_s
        self.max_attempts = max_attempts
        self.limits = validate_limits(limits)
        self.identity = ""
        self._lock = Lock()
        self._socket = None

    @contextmanager
    def _exclusive(self, budget_s=None):
        if budget_s is not None and (not valid_number(budget_s) or budget_s <= 0):
            raise ValueError("budget_s 必须是正数")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("该 CMP180 测量实例正忙，禁止并行访问")
        try:
            self._deadline = monotonic() + budget_s if budget_s is not None else float("inf")
            self._partial = {}
            self._trace = []
            yield
        except (OSError, ValueError) as exc:
            self.close()
            self._partial.update(status="HOLD", reason=str(exc), trace=self._trace)
            raise CMP180Error(str(exc), self._trace, self._partial) from exc
        except BaseException:
            self.close()
            raise
        finally:
            self._lock.release()

    def __enter__(self):
        if self._socket is not None:
            raise RuntimeError("CMP180 已连接")
        with self._exclusive():
            self._prepared = None
            self._socket = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
            self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.identity = self._command("*IDN?")
            fields = [x.strip().upper() for x in self.identity.split(",")]
            if (len(fields) != 4 or not all(fields)
                    or fields[0].replace(" ", "") != "ROHDE&SCHWARZ"
                    or fields[1] not in {"CMP", "CMP180"}):
                raise ValueError("设备身份不匹配，未执行复位")
            self._command("*CLS;*RST")
            self._complete()
            self._check_errors()
            self._startup = self._trace
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._socket is not None:
            sock, self._socket = self._socket, None
            sock.close()

    def _command(self, command):
        sock = self._socket
        if sock is None:
            raise OSError("CMP180 未连接或连接已失效")
        start = monotonic()
        end = min(start + self.timeout_s, self._deadline)
        event = {"command": command}
        self._trace.append(event)
        received = bytearray()
        try:
            if select.select([sock], [], [], 0)[0]:
                raise OSError("检测到非预期残留应答或断线")
            sock.settimeout(_remaining(end))
            sock.sendall((command + "\n").encode("ascii"))
            if command.endswith("?"):
                while b"\n" not in received:
                    sock.settimeout(_remaining(end))
                    chunk = sock.recv(_MAX_RESPONSE)
                    if not chunk:
                        raise OSError("应答未结束，仪器已断开")
                    received.extend(chunk)
                    if len(received) > _MAX_RESPONSE:
                        raise ValueError("SCPI 应答过长")
                if not re.fullmatch(rb"[ -~]+\r?\n", received):
                    raise ValueError("预期单条 ASCII 应答，可能有错帧或粘包")
                _remaining(end)
                return received.decode("ascii").rstrip("\r\n")
            _remaining(end)
        except (OSError, ValueError) as exc:
            raise OSError(f"{command} 通信异常，{exc}") from exc
        finally:
            event["ms"] = _elapsed(start)
            if received:
                event["reply"] = received.decode("ascii", errors="backslashreplace")

    def _complete(self):
        if self._command("*OPC?").strip() not in {"1", "+1"}:
            raise ValueError("未收到 *OPC? 操作完成确认")

    def _check_errors(self):
        error = self._command(_ERROR)
        # Successful FETCh frames also begin with 0,. Require the queue's
        # actual zero-code message before consuming another measurement.
        if not re.fullmatch(r'\s*\+?0\s*,\s*"No error\.?"\s*', error, flags=re.I):
            raise ValueError(f"CMP180 SCPI 异常，{error}")

    def prepare(self, rf_port, attenuation_db=0):
        """Configure ahead of fixture activation. No acquisition yet."""
        route = _route(rf_port, attenuation_db)
        with self._exclusive():
            self._prepare(route)

    def _prepare(self, route):
        if self._socket is None:
            raise OSError("CMP180 未连接或连接已失效")
        if self._prepared != route:
            for command in _settings(*route, self.trigger_s):
                self._command(command)
            self._complete()
            self._check_errors()
            self._prepared = route
            self._config_trace = self._trace.copy()

    def _capture(self, channel, attempt):
        self._command(_RF + f"FREQuency {FREQUENCIES[channel]} MHz")
        self._command(_INIT)
        self._complete()
        for name, command, parse in _READS:
            raw = self._command(command)
            attempt["raw"][name] = raw
            if name == "pvtime" and raw.partition(",")[0].strip() == "98":
                for other, query, _ in _READS[1:]:
                    attempt["raw"][other] = self._command(query)
                attempt["reference_only"] = compare_reference_98(attempt["raw"], self.limits)
                raise MissedBurst("可靠性码 98，数值只用于与旧版对照", 98, retry=False)
            attempt.update(parse(raw))
        judge(attempt, self.limits)

    def _channel(self, row, *, dissent=False):
        start = monotonic()
        partial = None
        for _ in range(self.max_attempts):
            t = monotonic()
            attempt = {"tag_id": "", "raw": {}, "dissent_retry": dissent}
            row["history"].append(attempt)
            try:
                self._capture(row["channel"], attempt)
                retry = False
            except MissedBurst as exc:
                attempt.update(outcome=exc.outcome, reason=str(exc), reliability=exc.reliability)
                if exc.outcome == "FAIL_PARTIAL":
                    partial = len(row["history"])
                retry = exc.retry
            finally:
                attempt["elapsed_ms"] = _elapsed(t)
            self._check_errors()
            if not retry or monotonic() - start >= self.trigger_s:
                break
        # Preserve all attempts, including discarded captures. On a tie retain
        # the first complete capture.
        if not dissent or (attempt["tag_id"] and
                           attempt["nominal_power_dbm"] > row["nominal_power_dbm"]):
            row.update(attempt)
            row["selected_attempt"] = len(row["history"])
            if partial and attempt["outcome"] == "FAIL_NO_SIGNAL":
                row["outcome"] = "FAIL_PARTIAL"
                row["reason"] = row["history"][partial-1]["reason"]
                row["partial_attempt"] = partial
        row["attempts"] = len(row["history"])
        row["elapsed_ms"] = round(sum(r["elapsed_ms"] for r in row["history"]), 3)

    def measure(self, rf_port, attenuation_db=0, *, budget_s=None):
        """Measure a single port. A hard timeout invalidates the connection."""
        route = _route(rf_port, attenuation_db)
        with self._exclusive(budget_s):
            start = monotonic()
            rows = []
            result = self._partial
            result.update(identity=self.identity, port=route[0], attenuation_db=route[1],
                          limits=self.limits.copy(), trigger_s=self.trigger_s, timeout_s=self.timeout_s,
                          budget_s=budget_s, max_attempts=self.max_attempts, channels=rows,
                          started_at=datetime.now(timezone.utc).isoformat())
            self._prepare(route)
            result.update(startup=self._startup, configuration=self._config_trace)
            self._trace = []
            for number, freq in FREQUENCIES.items():
                row = {"channel": number, "frequency_mhz": freq, "history": []}
                rows.append(row)
                self._channel(row)
            confirmed = majority(rows)
            if confirmed:
                for row in rows:
                    if row["tag_id"] and row["tag_id"] != confirmed:
                        self._channel(row, dissent=True)
            _remaining(self._deadline)
            result.update(decide(rows), elapsed_ms=_elapsed(start), trace=self._trace)
            return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="独占一台 CMP180，复位并测试一个端口的 37/38/39 频道。仅做射频检测。",
        allow_abbrev=False,
    )
    parser.add_argument("--live", action="store_true", required=True, help="确认设备独占并允许复位")
    parser.add_argument("--host", required=True, help="CMP180 主机地址")
    parser.add_argument("--port", type=int, default=5025, help="SCPI TCP 端口")
    parser.add_argument("--rf-port", required=True, help="如 RF1.2，请核对实物接线")
    parser.add_argument("--attenuation-db", type=float, required=True, help="该路径已确认的外部衰减")
    parser.add_argument("--timeout-s", type=float, default=6.0, help="单条 SCPI 通信超时秒数")
    parser.add_argument("--trigger-s", type=float, default=1.0, help="单频道触发窗口秒数")
    parser.add_argument("--budget-s", type=float, help="准备完成后，整片测量硬时限秒数")
    parser.add_argument("--max-attempts", type=int, default=8, help="每频道每轮尝试次数上限")
    parser.add_argument("--limits", type=Path, help="含五组上下限的 UTF-8 JSON")
    parser.add_argument("--output", type=Path, default=Path("data/cmp180"), help="原始记录目录")
    args = parser.parse_args(argv)
    try:
        route = _route(args.rf_port, args.attenuation_db)
        if args.budget_s is not None and (not valid_number(args.budget_s) or args.budget_s <= 0):
            raise ValueError("测量硬时限必须是正数")
        limits = DEFAULT_LIMITS
        if args.limits:
            limits = validate_limits(json.loads(args.limits.read_text(encoding="utf-8-sig")))
        radio = CMP180(args.host, args.port, trigger_s=args.trigger_s, timeout_s=args.timeout_s,
                       max_attempts=args.max_attempts, limits=limits)
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))
    filename = datetime.now(timezone.utc).strftime("cmp180-%Y%m%dT%H%M%S-%fZ.json")
    path = args.output / filename
    try:
        args.output.mkdir(exist_ok=True, parents=True)
        with path.open("x", encoding="utf-8") as output:
            try:
                with radio:
                    radio.prepare(*route)
                    result = radio.measure(*route, budget_s=args.budget_s)
            except CMP180Error as exc:
                result = exc.partial
                result.update(identity=radio.identity, port=route[0], attenuation_db=route[1])
            json.dump(result, output, indent=2, ensure_ascii=False, allow_nan=False)
    except OSError as exc:
        print(f"记录文件异常，不能放行。{exc}", file=sys.stderr)
        return 3
    print(f"{result['status']}  {result.get('tag_id') or '无已确认编号'}  {result['reason']}")
    for ch in result.get("channels", []):
        print(ch["channel"], ch.get("outcome", "未完成"), ch.get("tag_id", ""),
              " ".join(f"{key}={ch[key]:g}" for key in limits if key in ch))
    print(f"记录保存在 {path}")
    return {"OK": 0, "NG": 1, "HOLD": 3}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
