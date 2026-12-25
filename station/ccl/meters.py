"""Offline HP3561H multichannel RV decoding and M2/M3 decisions."""

import math
import re


_MAX_V = 20.0
_MAX_OHM = 31.0
# HP3561H manual pp. 77–78. A space can stand for a positive sign.
_NUMBER = rb"([+ -][0-9]{1,4}\.[0-9]{1,5}E[+-][0-9]{1,2})"
_ROW = re.compile(_NUMBER + b"," + _NUMBER + rb",([0-9]{2})")


class ChannelDiagnostic(ValueError):
    """A mapped, correctly framed RV row with no usable measurement pair."""


class ResistanceOverrange(ChannelDiagnostic):
    """A well-formed RV row with a diagnostic voltage only."""
    def __init__(self, channel, volts):
        super().__init__(f"通道 {channel:02d} 内阻过量程，核对四线接触和量程")
        self.volts = volts


def parse_scan(raw: bytes, expected: set[int]) -> dict[int, tuple[float, float]]:
    """Decode one complete RV scan, returning channel -> (V, Ω) or raising ValueError."""
    if not isinstance(raw, bytes) or not raw:
        raise ValueError("电池仪回包为空或类型错误")
    if not isinstance(expected, set) or not expected or any(
        type(ch) is not int or not 1 <= ch <= 24 for ch in expected
    ):
        raise ValueError("预期通道应为 1 到 24 的非空集合")

    readings = {}
    for row in raw.replace(b"\r\n", b"\n").removesuffix(b"\n").split(b"\n"):
        match = _ROW.fullmatch(row)
        if not match:
            raise ValueError("多路 RV 回包格式错误")
        ohms, volts, channel = float(match[1]), float(match[2]), int(match[3])
        if channel not in expected or channel in readings:
            raise ValueError(f"通道 {channel:02d} 未启用或重复")
        # The status encodings differ by range, but their magnitudes coincide.
        if 1e10 in (abs(ohms), abs(volts)):
            raise ChannelDiagnostic(f"通道 {channel:02d} 测量失败")
        if abs(ohms) == 1e9 and abs(volts) <= _MAX_V:
            raise ResistanceOverrange(channel, volts)
        if 1e9 in (abs(ohms), abs(volts)):
            raise ChannelDiagnostic(f"通道 {channel:02d} 过量程")
        if abs(ohms) > _MAX_OHM or abs(volts) > _MAX_V:
            raise ChannelDiagnostic(f"通道 {channel:02d} 超出仪器读数范围")
        readings[channel] = volts, ohms
    missing = expected - readings.keys()
    if missing:
        raise ValueError(f"缺少通道 {sorted(missing)}")
    return readings


def _finite(*values: float) -> bool:
    try:
        return all(type(v) in (float, int) and math.isfinite(v) for v in values)
    except OverflowError:
        return False


def judge_battery(volts: float, ohms: float, v_min: float, v_max: float, r_max: float) -> str:
    """Use inclusive voltage limits and a strict resistance ceiling, in V and Ω."""
    if not _finite(volts, ohms, v_min, v_max, r_max):
        return "HOLD"
    if not (-_MAX_V <= v_min < v_max <= _MAX_V and 0 < r_max <= _MAX_OHM):
        return "HOLD"
    if abs(volts) > _MAX_V or not 0 <= ohms <= _MAX_OHM:
        return "HOLD"
    return "OK" if v_min <= volts <= v_max and ohms < r_max else "NG"


def judge_power(raw_dbm: float, correction_db: float, lower: float, upper: float) -> tuple[str, float]:
    """Apply one signed correction. On HOLD the numeric placeholder must be discarded."""
    if not _finite(raw_dbm, correction_db, lower, upper) or lower >= upper:
        return "HOLD", 0.0
    corrected = float(raw_dbm) + float(correction_db)
    if not math.isfinite(corrected):
        return "HOLD", 0.0
    return ("OK" if lower <= corrected <= upper else "NG"), corrected
