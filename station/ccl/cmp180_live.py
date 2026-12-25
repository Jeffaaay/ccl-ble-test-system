"""One exclusive CMP180 connection, one BLE advertising DUT at a time.

Adapted from the v0.5.0 reference implementation.
Importing this module never connects to equipment. See docs/CMP180.md.

Since v0.4.20 every capture is also checked against the frequency-deviation trace of the same
capture (ccl/id_reader.py), because the instrument's DPAYload result stops refreshing after an
RF2.x port has been used. CMP180(..., waveform=False) gives the plain three-read driver.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from math import floor, isclose
from pathlib import Path
import re
import select
import socket
from . import cmp180_routing as routes, id_reader, wire
import sys
from threading import Lock
from time import monotonic, sleep

from .cmp180_analysis import (DEFAULT_LIMITS, FREQUENCIES, MissedBurst, decide,
                              judge, majority, parse_modulation, parse_power,
                              valid_number, validate_limits)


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
    # Strict outside a waveform capture. Inside one, "0,NCAP,NCAP" reads as an empty payload.
    ("dpayload", "FETCh:BLUetooth:MEASurement:MEValuation:DPAYload:CURRent?", id_reader.parse_payload),
)
_MAX_RESPONSE = 4096
_TRIGGER_MARGIN_S = .05
_NEXT_CHANNEL_RESERVE_S = .07
_MIN_SHORT_RETRY_S = .10


def _temperature_diagnostic(raw):
    """Decode only this capture into a detached record. Never issue a verdict."""
    diagnostic = {}
    for name, _, parse in _READS:
        text = raw[name]
        code, sep, body = text.partition(",")
        # Leave the instrument replies untouched. Only the private decoding
        # copy may bypass code 99, retaining all frame and tag format checks.
        if sep and code.strip() in ("99", "099"):
            text = "0," + body
        try:
            diagnostic.update(parse(text))
        except MissedBurst:
            # NAV or an unrelated advertisement cannot supply this field.
            # Framing/transport errors still abort the session.
            continue
    return diagnostic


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


def is_cmp(identity):
    fields = [x.strip().upper() for x in identity.split(",")]
    return (len(fields) == 4 and all(fields) and fields[0].replace(" ", "") == "ROHDE&SCHWARZ"
            and fields[1] in {"CMP", "CMP180"})


def _route(rf_port, attenuation_db):
    if not isinstance(rf_port, str) or not re.fullmatch(r"RF ?[12]\.[1-8]", rf_port):
        raise ValueError("请指定 RF1.1 至 RF1.8 或 RF2.1 至 RF2.8")
    if not valid_number(attenuation_db) or not 0 <= attenuation_db <= 100:
        raise ValueError("请提供有效的外部衰减量 (dB)")
    return rf_port.replace(" ", ""), float(attenuation_db)


DEFAULT_RX = {"threshold": -20, "enpower": 0}


def receiver_settings(values):
    # Commissioning controls. The instrument must also confirm the requested values.
    if not isinstance(values, dict) or values.keys() != DEFAULT_RX.keys():
        raise ValueError("请填写完整的 CMP180 触发门限和预期标称功率")
    for key, title, low in (("threshold", "触发门限", -40), ("enpower", "预期标称功率", -30)):
        value = values[key]
        if type(value) not in (int, float) or not low <= value <= 0:
            raise ValueError(f"{title}应在 {low} 至 0 之间")
    return dict(values)


def _settings(port, attenuation, trigger_s, rx, rx_only):
    if not rx_only:
        group, index = port.split(".")
        usage = ", ".join("ON" if i == int(index) else "OFF" for i in range(1, 9))
        yield f'ROUTe:GPRF:GEN:SPATh "{group}.1-{group}.8"'
        yield f"CONFigure:GPRF:GEN:SPATh:USAGe {usage}"
    yield f'ROUT:BLU:MEAS:SPAT "{port}"'
    yield _RF + f"EATTenuation {attenuation:.10g}"
    yield _RF + f"ENPower {rx['enpower']:.10g}"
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
    yield _TRIG + f"TOUT {trigger_s:.10g}"
    yield _TRIG + f"THReshold {rx['threshold']:.10g}"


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
                 max_attempts=8, stop_on_trigger_miss=False, rx=None, trigger_retries=0, routing=None,
                 planned_ports=(), waveform=True):
        if not isinstance(host, str) or not host or host.strip() != host:
            raise ValueError("请提供 CMP180 主机地址")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("TCP 端口无效")
        if (not valid_number(timeout_s) or not valid_number(trigger_s)
                or not 0 < trigger_s < timeout_s <= 120):
            raise ValueError("要求 0 < 单频道触发秒数 < TCP 超时秒数 ≤ 120")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 100:
            raise ValueError("每频道每轮尝试次数必须为 1–100")
        if type(trigger_retries) is not int or not 0 <= trigger_retries <= 2:
            raise ValueError("触发超时重试次数必须为 0–2 的整数")
        if type(waveform) is not bool:
            raise ValueError("waveform 必须为 True 或 False")
        self.host, self.port = host, port
        self.timeout_s, self.trigger_s = timeout_s, trigger_s
        self.max_attempts = max_attempts
        self.trigger_retries = trigger_retries
        self.stop_on_trigger_miss = stop_on_trigger_miss
        self.waveform = waveform
        self._hard_budget = False
        self.routing = routes.routing_options({} if routing is None else routing)
        self._required_rf2 = {p for p in planned_ports if p.startswith("RF2.")}
        self.routing_log = []
        self.rx = receiver_settings(DEFAULT_RX if rx is None else rx)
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
            self._partial.pop("route_stage", None)
        except (OSError, ValueError) as exc:
            self.close()
            self._partial.update(status="HOLD", reason=str(exc), trace=self._trace)
            raise CMP180Error(str(exc), self._trace, self._partial) from exc
        except BaseException:
            self.close()
            raise
        finally:
            self._lock.release()

    def _connect_identified(self):
        timeout = min(self.timeout_s, _remaining(self._deadline))
        self._socket = wire.connect(socket.create_connection, (self.host, self.port), timeout=timeout)
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.identity = self._command("*IDN?")
        if not is_cmp(self.identity):
            raise ValueError("设备身份不匹配，未执行控制指令")

    def __enter__(self):
        if self._socket is not None:
            raise RuntimeError("CMP180 已连接")
        with self._exclusive():
            self._prepared = None
            self._instance = None
            self._rf2_ports = None
            self.routing_log.clear()
            self._connect_identified()
            self._command("*CLS;*RST")
            self._complete()
            self._check_errors()
            if self.routing["rx_only"]:
                self._partial.update(route_stage="gen", setup_unverified=True)
                state = self._command("SOUR:GPRF:GEN:STAT?").strip().upper()
                self._check_errors()
                if state != "OFF":
                    raise ValueError("纯接收要求 GPRF 发生器为 OFF，请核对仪器")
            self._startup = self._trace
        return self

    def __exit__(self, exc_type, *_):
        try:
            if (exc_type in (None, InterruptedError) and self._socket is not None and self.routing["release"]
                    and self._prepared and self._prepared["port"].startswith("RF2.")):
                with self._exclusive():
                    self._release("exit")
        finally:
            self.close()

    def close(self):
        if self._socket is not None:
            sock, self._socket = self._socket, None
            sock.close()

    def _command(self, command):
        command = routes.for_instance(command, self._instance)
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

    def _unread_input(self):
        """True when the instrument has sent something nobody asked for, or the line dropped."""
        return bool(select.select([self._socket], [], [], 0)[0])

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
            return dict(requested=self._prepared.copy(), readback=self._readback.copy())

    def _confirm_setting(self, key, query, requested, confirmed):
        raw = self._command(query).strip()
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[Ee][+-]?[0-9]+)?", raw):
            raise ValueError(f"CMP180 {key} 回读格式异常")
        value = float(raw)
        if not valid_number(value):
            raise ValueError(f"CMP180 {key} 回读数值无效")
        confirmed[key] = value
        if not isclose(value, requested[key], rel_tol=5e-7):
            raise ValueError(f"CMP180 {key} 回读不符，预期 {requested[key]}，实际 {raw[:40]}")

    @contextmanager
    def _bounded(self, seconds):
        previous = self._deadline
        self._deadline = min(previous, monotonic() + seconds)
        try:
            yield
        finally:
            self._deadline = previous

    def _wait_state(self, target):
        while True:
            reply = self._command(_FETCH + "STATe:ALL?")
            if routes.reached(reply, target):
                return reply.strip()
            sleep(min(.02, _remaining(self._deadline)))

    def _abort_measurement(self, entry):
        self._command("ABORt:BLUetooth:MEAS:MEValuation")
        self._complete()
        entry["state"] = self._wait_state("OFF")
        self._check_errors()

    def _release(self, stage):
        port = self._prepared["port"]
        self._partial.update(route_stage=stage, instance=self._instance or 1, setup_unverified=True)
        if stage == "exit":
            self._partial["port"] = port
        start = monotonic()
        entry = dict(stage=stage, port=port, instance=self._instance or 1, confirmed=False)
        self.routing_log.append(entry)
        offset = len(self._trace)
        try:
            with self._bounded(min(1.0, self.timeout_s)):
                self._abort_measurement(entry)
                entry["confirmed"] = True
        finally:
            entry.update(elapsed_ms=_elapsed(start), trace=self._trace[offset:])

    def _select_instance(self, port):
        group = int(port[2])
        if self.routing["release"] and self._prepared and self._prepared["port"][2] != port[2]:
            self._release("release")
        self._instance = group if self.routing["split"] else None
        self._partial["instance"] = self._instance or 1
        if self._instance == 2:
            self._partial["route_stage"] = "catalog"
            if self._rf2_ports is None:
                self._rf2_ports = routes.catalog_ports(self._command("CAT:BLU:MEAS2:SPAT1?"))
                self._check_errors()
            missing = (self._required_rf2 | {port}) - self._rf2_ports
            if missing:
                self._partial["requested_port"] = min(missing)
                raise ValueError(f"MEAS2 未列出 {', '.join(sorted(missing))}，请核对仪器支持情况")
        self._partial["route_stage"] = "route"

    def _prepare(self, route):
        if self._socket is None:
            raise OSError("CMP180 未连接或连接已失效")
        requested = dict(port=route[0], attenuation_db=route[1], trigger_s=self.trigger_s, **self.rx)
        if self._prepared == requested:
            return
        confirmed = {}
        self._partial.update(setup_unverified=True, requested_port=route[0], requested_rx=self.rx.copy(),
                             requested=requested, readback=confirmed, trigger_retries=self.trigger_retries)
        if any(self.routing.values()):
            self._select_instance(route[0])
        for command in _settings(*route, self.trigger_s, self.rx, self.routing["rx_only"]):
            self._command(command)
        if self.routing["release"]:
            self._command(_MEAS + "REPetition SING")
        self._complete()
        self._check_errors()
        raw = self._command("ROUT:BLU:MEAS:SPAT?").strip()
        confirmed["port"] = routes.port_name(raw)
        if confirmed.get("port") != route[0]:
            raise ValueError(f"CMP180 射频路径未确认，预期 {route[0]}，回读 {raw[:60]}")
        for key, query in (("threshold", _TRIG + "THReshold?"), ("enpower", _RF + "ENPower?"),
                           ("attenuation_db", _RF + "EATTenuation?"), ("trigger_s", _TRIG + "TOUT?")):
            self._confirm_setting(key, query, requested, confirmed)
        if self.routing["release"]:
            self._partial["route_stage"] = "single"
            if self._command(_MEAS + "REPetition?").strip().upper() not in {"SING", "SINGLESHOT"}:
                raise ValueError("未确认 CMP180 为单次测量模式")
        self._check_errors()
        self._partial.pop("setup_unverified")
        self._readback = confirmed
        self._prepared = requested
        self._config_trace = self._trace.copy()

    def _change_timeout(self, channel, seconds):
        change = dict(channel=channel, restore=seconds == self.trigger_s,
                      requested={"trigger_s": seconds}, readback={})
        self._partial.setdefault("trigger_adjustments", []).append(change)
        self._partial["setup_unverified"] = True
        self._command(_TRIG + f"TOUT {seconds:.10g}")
        self._confirm_setting("trigger_s", _TRIG + "TOUT?", change["requested"], change["readback"])
        self._check_errors()
        if change["restore"]:
            self._partial.pop("setup_unverified")

    def _capture(self, channel, attempt):
        if self.waveform:
            # The three reads below, then the packet in the capture's own trace (CRC-checked).
            return id_reader.capture(self, channel, attempt)
        return self._capture_scalar(channel, attempt)

    def _capture_scalar(self, channel, attempt):
        self._command(_RF + f"FREQuency {FREQUENCIES[channel]} MHz")
        self._command(_INIT)
        self._complete()
        if self.routing["release"]:
            self._partial["route_stage"] = "state"
            with self._bounded(self.trigger_s + .35):
                attempt["measurement_state"] = self._wait_state("RDY")
            self._partial["route_stage"] = "capture"
        for index, (name, command, parse) in enumerate(_READS):
            raw = self._command(command)
            attempt["raw"][name] = raw
            if name == "pvtime" and raw.partition(",")[0].strip() == "98":
                for other, query, _ in _READS[1:]:
                    attempt["raw"][other] = self._command(query)
                attempt["reference_only"] = compare_reference_98(attempt["raw"], self.limits)
                raise MissedBurst("可靠性码 98，数值只用于与旧版对照", 98, retry=False)
            try:
                attempt.update(parse(raw))
            except MissedBurst as exc:
                if exc.reliability != 99:
                    raise
                if name == "pvtime":
                    power = parse_power("0," + raw.partition(",")[2], allow_unavailable=True)
                    if None in power.values():
                        attempt.update(power_unavailable=True, temperature_diagnostic={})
                        raise MissedBurst("未测到", 99, retry=False) from exc
                for other, query, _ in _READS[index + 1:]:
                    attempt["raw"][other] = self._command(query)
                diagnostic = _temperature_diagnostic(attempt["raw"])
                for key in diagnostic:
                    # A later warning also invalidates earlier scalar readings.
                    attempt.pop(key, None)
                attempt.update(tag_id="", temperature_diagnostic=diagnostic)
                raise MissedBurst("温度告警 99，本次数据仅供诊断", 99,
                                  partial=True, retry=False) from exc
        judge(attempt, self.limits)

    def _channel(self, row, *, dissent=False, remaining_channels=0):
        start = monotonic()
        partial = None
        trigger_retry = 0
        attempts = 0
        window_s = self.trigger_s
        reserve = remaining_channels * _NEXT_CHANNEL_RESERVE_S
        while True:
            t = monotonic()
            attempts += 1
            attempt = dict(tag_id="", raw={}, dissent_retry=dissent, trigger_retry=trigger_retry, trigger_s=window_s)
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
            if attempt.get("reliability") == 6 and trigger_retry < self.trigger_retries:
                available = self._deadline - monotonic() - reserve - _TRIGGER_MARGIN_S
                if available < self.trigger_s:
                    if available < _MIN_SHORT_RETRY_S:
                        break
                    window_s = floor(available * 1000) / 1000
                    self._change_timeout(row["channel"], window_s)
                    if self._deadline - monotonic() < window_s + reserve + _TRIGGER_MARGIN_S / 2:
                        break
                trigger_retry += 1
                start = monotonic()
                attempts = 0
                continue
            if not retry or attempts >= self.max_attempts or monotonic() - start >= window_s:
                break
            if trigger_retry and self._deadline - monotonic() < window_s + reserve + _TRIGGER_MARGIN_S / 2:
                break
        # Preserve all attempts, including discarded captures. On a tie retain
        # the first complete capture.
        if not dissent or (attempt["tag_id"] and
                           attempt["nominal_power_dbm"] > row["nominal_power_dbm"]):
            row.update(attempt)
            row["selected_attempt"] = len(row["history"])
            if partial and attempt["outcome"] == "FAIL_NO_SIGNAL" and not attempt.get("power_unavailable"):
                row["outcome"] = "FAIL_PARTIAL"
                row["reason"] = row["history"][partial-1]["reason"]
                row["partial_attempt"] = partial
        row["attempts"] = len(row["history"])
        row["elapsed_ms"] = round(sum(r["elapsed_ms"] for r in row["history"]), 3)
        if window_s != self.trigger_s:
            self._change_timeout(row["channel"], self.trigger_s)

    def measure(self, rf_port, attenuation_db=0, *, budget_s=None, hard_budget=False):
        """Measure a single port. A hard timeout invalidates the connection.

        hard_budget: budget_s is a fixed hardware window (the selector's hold time). The waveform
        read then has to fit into it. Otherwise the waveform reads do not count against budget_s.
        """
        if type(hard_budget) is not bool or (hard_budget and budget_s is None):
            raise ValueError("hard_budget 需要同时给出 budget_s")
        if not self.waveform:
            return self._measure(rf_port, attenuation_db, budget_s=budget_s)
        self._hard_budget = hard_budget
        id_reader.before_measure()
        # A payload counts once: IDs read from a repeated (old) broadcast are withdrawn.
        return id_reader.after_measure(self._measure(rf_port, attenuation_db, budget_s=budget_s))

    def _measure(self, rf_port, attenuation_db=0, *, budget_s=None):
        route = _route(rf_port, attenuation_db)
        with self._exclusive(budget_s):
            start = monotonic()
            rows = []
            result = self._partial
            result.update(identity=self.identity, port=route[0], attenuation_db=route[1],
                          limits=self.limits.copy(), trigger_s=self.trigger_s, timeout_s=self.timeout_s,
                          budget_s=budget_s, max_attempts=self.max_attempts, trigger_retries=self.trigger_retries,
                          channels=rows,
                          started_at=datetime.now(timezone.utc).isoformat())
            self._prepare(route)
            if any(self.routing.values()):
                result.update(instance=self._instance or 1, routing=self.routing.copy(), route_stage="capture")
            result.update(startup=self._startup, configuration=self._config_trace,
                          requested=self._prepared.copy(), readback=self._readback.copy())
            self._trace = []
            for number, freq in FREQUENCIES.items():
                row = {"channel": number, "frequency_mhz": freq, "history": []}
                rows.append(row)
                self._channel(row, remaining_channels=len(FREQUENCIES) - len(rows))
                if row.get("reliability") == 6 and len(rows) < len(FREQUENCIES):
                    # A missed manual retry must not start another full timeout that
                    # cannot fit inside the selector watchdog. Preserve the actual 6.
                    left = _remaining(self._deadline)
                    budget_limited = self.trigger_retries > 0 and left < self.trigger_s + _TRIGGER_MARGIN_S
                    if not (self.stop_on_trigger_miss or budget_limited):
                        continue
                    reason = f"频道 {number} 未触发（可靠性码 6）"
                    if not self.stop_on_trigger_miss:
                        reason += "，剩余时间不足，后续频道未测"
                        result["budget_limited"] = True
                    result.update(state="RUN_INCOMPLETE", status="HOLD", tag_id="", confirmed_count=0,
                                  reason=reason,
                                  unmeasured_channels=list(FREQUENCIES)[len(rows):],
                                  elapsed_ms=_elapsed(start), trace=self._trace)
                    return result
            confirmed = majority(rows)
            if confirmed:
                for row in rows:
                    if row["tag_id"] and row["tag_id"] != confirmed:
                        self._channel(row, dissent=True)
            _remaining(self._deadline)
            result.update(decide(rows), elapsed_ms=_elapsed(start), trace=self._trace)
            return result


def release_measurement(host, port=5025, *, timeout_s=6.0):
    """Release only BLE MEAS1. The caller must hold the station equipment lock.

    Do not enter the regular measurement session: that would reset the instrument.
    A confirmed release says nothing about the freshness of a subsequent payload.
    """
    if not valid_number(timeout_s) or not 0 < timeout_s <= 120:
        raise ValueError("要求 0 < CMP180 释放超时秒数 ≤ 120")
    radio = CMP180(host, port)
    with radio._exclusive(timeout_s):
        start = monotonic()
        radio._instance = 1
        result = radio._partial
        result.update(instance=1, confirmed=False, state="", trace=radio._trace)
        try:
            radio._connect_identified()
            radio._abort_measurement(result)
        finally:
            result.update(identity=radio.identity, elapsed_ms=_elapsed(start))
            radio.close()
        result["confirmed"] = True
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
