from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .plc import Frame

DEFAULT_PROFILE = Path(__file__).resolve().parents[1] / "config" / "simulation.json"
SCENARIOS = ("normal", "mixed", "duplicate", "timeout", "wrong_code", "no_ack")


def read_profile(path: Path = DEFAULT_PROFILE) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return _validate(data)
    except (TypeError, KeyError, OverflowError) as ex:
        raise ValueError(f"仿真配方结构有误 · {ex}") from ex


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def js_serial(station1: dict) -> str:
    serials = station1["js_serials"]
    if (not isinstance(serials, list) or len(serials) != 1
            or not isinstance(serials[0], str) or not serials[0] or serials[0].strip() != serials[0]):
        raise ValueError("一号机需绑定一台 JS320")
    return serials[0]


def _validate(data: dict) -> dict:
    if data["profile"] != "simulation" or not isinstance(data["recipe"], str) or not data["recipe"].strip():
        raise ValueError("此版本仅支持仿真配方")
    limits = data["limits"]
    for name in ("battery_v", "ble_dbm", "bond_dbm"):
        lo, hi = limits[name]
        if not (_number(lo) and _number(hi) and lo < hi):
            raise ValueError(name)
    if not -20 <= limits["battery_v"][0] < limits["battery_v"][1] <= 20:
        raise ValueError("电压超出仿真量程")
    if not _number(limits["resistance_lt_ohm"]) or not 0 < limits["resistance_lt_ohm"] <= 31:
        raise ValueError("电阻门限超出仿真量程")
    offsets = limits["correction_db"]
    if len(offsets) != 8 or not all(map(_number, offsets)):
        raise ValueError("需八个补偿值")
    s = data["station1"]
    js_serial(s)
    ports = s["ports"] + [s["retest"], s["verify"]]
    if len(ports) != 10 or len(set(ports)) != 10 or any(
        not re.fullmatch(r"RF[12]\.[1-8]", p) for p in ports
    ):
        raise ValueError("CMP180 端口重复或无效")
    for key in ("rf_timeout_ms", "voltage_window_ms"):
        if type(s[key]) is not int or s[key] <= 0:
            raise ValueError(key)
    if type(s["retests"]) is not int or not 0 <= s["retests"] <= 3:
        raise ValueError("复测次数应为 0 到 3")
    if not isinstance(data["station2"], dict):
        raise ValueError("二号机仿真配置有误")
    count = data["station2"].get("cells_per_slot", 2)
    if type(count) is not int or count not in (1, 2):
        raise ValueError("二号机每槽需 1 或 2 个电芯码")
    for group, maximum in ((data["station2"]["channels"], 12), (data["station3"]["ports"], 8)):
        if len(group) != 8 or len(set(group)) != 8 or any(type(n) is not int or not 1 <= n <= maximum for n in group):
            raise ValueError("八个槽位必须有独立通道")
    return data


@dataclass
class Piece:
    slot: int
    status: str = "HOLD"
    reason: str = "未完成"
    code: str = ""
    values: dict = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)

    def decide(self, status: str, reason: str) -> None:
        if status not in ("OK", "NG", "HOLD"):
            raise ValueError(status)
        self.status, self.reason = status, reason


@dataclass(frozen=True)
class Capture:
    cycle: int
    slot: int
    attempt: int
    port: str
    corrected_payloads: tuple[bytes, ...]
    powers: tuple[float, ...]
    elapsed_ms: int
    js_serial: str = ""
    wave_v: tuple[float, ...] = ()


@dataclass(frozen=True)
class Verification:
    cycle: int
    slot: int
    qr: str
    tag: str
    grade_ok: bool


class Bench(Protocol):
    def measure(self, slot: int) -> Capture: ...
    def retest(self, slot: int, attempt: int) -> Capture: ...
    def send_field(self, slot: int, packet: bytes) -> bytes: ...
    def verify(self, slot: int) -> Verification: ...
    def scan_battery(self, slots: list[int]) -> bytes: ...
    def read_cells(self, slot: int) -> tuple[str, ...]: ...
    def read_power(self, slot: int, port: int) -> float: ...
    def read_code(self, slot: int) -> str: ...


def occupied(frame: Frame) -> list[int]:
    return [s for s in range(1, 9) if frame.mask & (1 << (s - 1))]
