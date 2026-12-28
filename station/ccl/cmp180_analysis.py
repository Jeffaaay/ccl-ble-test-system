"""Offline parsing and single-DUT RF decisions based on the v0.5.0 reference."""

from collections import Counter
from math import isfinite
import re

from .ble import decode_mac_address, decode_tag_id, parse_cmp180_response
from .limits import SEPARATOR, outside


FREQUENCIES = {37: 2402, 38: 2426, 39: 2480}
DEFAULT_LIMITS = {
    "nominal_power_dbm": (-17.0, -9.0),
    "peak_power_dbm": (-17.0, -9.0),
    "freq_accuracy_khz": (-150.0, 150.0),
    "freq_drift_khz": (-100.0, 100.0),
    "freq_offset_khz": (-100.0, 100.0),
}
UNAVAILABLE = {"NAV", "NCAP", "INV"}


class MissedBurst(Exception):
    """A complete reply, but no usable advertising burst."""

    def __init__(self, message, reliability=None, *, partial=False, retry=True):
        super().__init__(message)
        self.reliability = reliability
        self.outcome = "FAIL_PARTIAL" if partial else "FAIL_NO_SIGNAL"
        self.retry = retry


def valid_number(value):
    return type(value) in (int, float) and isfinite(value)


def validate_limits(limits):
    if limits is None:
        limits = DEFAULT_LIMITS
    if not isinstance(limits, dict) or limits.keys() != DEFAULT_LIMITS.keys():
        raise ValueError("射频限值需包含完整的五项指标")
    checked = {}
    for name, pair in limits.items():
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or not all(map(valid_number, pair)) or pair[0] > pair[1]):
            raise ValueError(f"{name} 上下限无效")
        checked[name] = tuple(pair)
    return checked


def _reliability(field, signal):
    if field in UNAVAILABLE:
        raise MissedBurst(f"{signal} 未取得可靠性码 {field}")
    if not re.fullmatch(r"[0-9]{1,3}", field):
        raise ValueError(f"{signal} 可靠性码格式不符")
    code = int(field)
    if code:
        # 6 already spent the trigger window. Numeric data can accompany
        # other nonzero codes (e.g. 98); never pass those values through.
        raise MissedBurst(f"{signal} 可靠性码 {code}", code, retry=code == 8)


def _numbers(text, signal, expected, *, allow_unavailable=False):
    fields = [x.strip().upper() for x in text.split(",")]
    if len(fields) != expected:
        raise ValueError(f"{signal} 应有 {expected} 个字段，实际 {len(fields)}，可能错帧")
    _reliability(fields[0], signal)
    values = [0]
    for index, field in enumerate(fields[1:], 1):
        # The final, unused initial frequency drift can legitimately be NCAP.
        if signal == "MODulation" and index == 15 and field == "NCAP":
            break
        if field in UNAVAILABLE:
            if allow_unavailable:
                values.append(None)
                continue
            raise MissedBurst(f"{signal} 字段 {index} 为 {field}", 0)
        if not re.fullmatch(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:E[+-]?[0-9]+)?", field):
            raise ValueError(f"{signal} 字段 {index} 数字格式无效")
        value = float(field)
        if not isfinite(value):
            raise ValueError(f"{signal} 字段 {index} 超出范围")
        values.append(value)
    return values


def parse_power(text, *, allow_unavailable=False):
    power = _numbers(text, "PVTime", 6, allow_unavailable=allow_unavailable)
    return {"nominal_power_dbm": power[2], "peak_power_dbm": power[3]}


def parse_modulation(text):
    mod = _numbers(text, "MODulation", 16)
    return {
        "freq_accuracy_khz": mod[3] / 1000,
        "freq_drift_khz": mod[4] / 1000,
        "freq_offset_khz": mod[14] / 1000,
    }


def parse_payload(text):
    fields = [value.strip() for value in text.split(",")]
    if len(fields) < 2:
        raise ValueError("DPAYload 应答过短")
    count = fields[1].upper()
    # Check the entire envelope before deciding whether another trigger is
    # allowed. PVTime can start with 0,0 too. A truncated payload is a frame
    # error, not a complete but unrelated advertising packet.
    if count in UNAVAILABLE or count == "0":
        if len(fields) != 2:
            raise ValueError("DPAYload 空包后存在额外字段，可能错帧")
        _reliability(fields[0].upper(), "DPAYload")
        raise MissedBurst("未捕获广播数据", 0)
    if not re.fullmatch(r"[1-9][0-9]*", count) or int(count) != len(fields) - 2:
        raise ValueError("DPAYload 声明长度与实际字节数不符，可能错帧")
    if any(not re.fullmatch(r'(?:"[01]{8}"|[01]{8})', byte) for byte in fields[2:]):
        raise ValueError("DPAYload 字节格式异常，可能错帧")
    _reliability(fields[0].upper(), "DPAYload")
    try:
        corrected = parse_cmp180_response(text)
        return {"corrected_hex": corrected.hex(), "tag_id": decode_tag_id(corrected),
                "mac_address": decode_mac_address(corrected)}
    except ValueError as exc:
        raise MissedBurst(f"广播内容异常，{exc}", 0, partial=True) from exc


# Customer wording of each judged RF reading: name, unit, and the words for below and above the limits.
NAMES = dict(nominal_power_dbm=("功率", "dBm", ("偏低", "偏高")), peak_power_dbm=("峰值功率", "dBm", ("偏低", "偏高")),
             freq_accuracy_khz=("频率准确度", "kHz", ("低于下限", "高于上限")),
             freq_drift_khz=("频率漂移", "kHz", ("低于下限", "高于上限")),
             freq_offset_khz=("频偏", "kHz", ("低于下限", "高于上限")))


def _worded(key, value, low, high):
    name, unit, words = NAMES.get(key, (key, "", ("偏低", "偏高")))
    return outside(name, value, low, high, unit, words=words)


def judge(s, limits):
    s["checks"] = {key: lo <= s[key] <= hi for key, (lo, hi) in limits.items()}
    bad = [name for name, passed in s["checks"].items() if not passed]
    s["outcome"] = "FAIL_SPEC" if bad else "PASS"
    s["reason"] = SEPARATOR.join(_worded(key, s[key], *limits[key]) for key in bad)
    s["reliability"] = 0


def majority(channels):
    counts = Counter(c["tag_id"] for c in channels if c["tag_id"])
    return next((tag for tag, count in counts.items() if count >= 2), "")


def decide(channels):
    if [c["channel"] for c in channels] != list(FREQUENCIES):
        raise ValueError("需要同次测试按顺序取得的 37、38、39 频道")
    tag = majority(channels)
    confirmed = [c for c in channels if tag and c["tag_id"] == tag]
    failed = [c for c in confirmed if c["outcome"] == "FAIL_SPEC"]
    other = [c["channel"] for c in channels if c["tag_id"] and c["tag_id"] != tag]
    missing = [c["channel"] for c in channels if not c["tag_id"]]
    if not tag:
        state, status, reason = "RUN_NOT_CONFIRMED", "HOLD", "不足两频道确认同一编号"
    elif failed:
        state, status = "RUN_FAIL", "NG"
        reason = SEPARATOR.join(f"{c['channel']} 频道{part}" for c in failed for part in c["reason"].split(SEPARATOR))
    elif len(confirmed) == 3 and all(c["outcome"] == "PASS" for c in confirmed):
        state, status, reason = "RUN_PASS", "OK", "三频道编号一致，五项射频指标均合格"
    else:
        state, status, reason = "RUN_INCOMPLETE", "HOLD", "三个频道未全部确认合格"
    if other and tag:
        reason += f"，异号频道 {other}"
    if missing:
        reason += f"，缺有效数据的频道 {missing}"
    temperature = [c["channel"] for c in channels if c.get("reliability") == 99]
    if temperature:
        reason += f"，频道 {temperature} 温度告警 99，仅供诊断"
    return dict(state=state, status=status, reason=reason, tag_id=tag,
                confirmed_count=len(confirmed), dissenting=other, missing=missing)
