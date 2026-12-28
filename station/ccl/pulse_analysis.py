"""JS320 voltage analysis based on the v0.5.0 reference. See docs/Pulse.md."""

from math import isfinite
from numbers import Integral, Real

import numpy as np


FS = 1_000_000
SMOOTH = int(50 * 1e-6 * FS)
# Waveform validity. A resistance verdict is only given for a trace that looks like a battery:
# a positive, steady baseline with no mains-locked disturbance. See docs/Pulse.md.
BATTERY_MIN_V = 2.0        # a baseline below this is not a battery under test
REVERSED_V = -0.5          # a baseline below this is a reversed connection
COLLAPSE_V = 1.0           # a battery line never dips this low while its tag transmits
SPIKE_V = 0.3              # nor does it rise this far above its own baseline
NOISE_LIMIT_MV = 50.0      # robust noise of a steady battery line is a few millivolts
MAINS_HZ = (50, 60)
MAINS_LIMIT_MV = 20.0      # peak-to-peak mains component outside the pulses
MAINS_GAP_MS = 1.5         # pulse spacing this close to whole mains periods is mains, not a tag
MAINS_SETS = 5
INVALID = ("no_voltage", "reversed", "mains", "abnormal")


def _regions(mask, gap):
    points = np.flatnonzero(mask)
    if not len(points):
        return []
    breaks = np.flatnonzero(np.diff(points) > gap + 1)
    starts = np.r_[points[0], points[breaks + 1]].tolist()
    ends = (np.r_[points[breaks], points[-1]] + 1).tolist()
    return list(zip(starts, ends))


def _smooth(v):
    if len(v) <= SMOOTH:
        return v
    acc = np.cumsum(np.insert(v, 0, 0.0))
    means = (acc[SMOOTH:] - acc[:-SMOOTH]) / SMOOTH
    return np.pad(means, SMOOTH // 2, mode="edge")


def _mains(v, regions):
    """Largest 50/60 Hz component of the trace outside the pulse sets, as (Hz, mV peak-to-peak)."""
    if len(v) < FS // 20:
        return None, None
    step = 100
    quiet = np.ones(len(v), dtype=bool)
    for start, end in regions:
        quiet[max(0, start - 1000):end + 2000] = False
    quiet = quiet[::step]
    if quiet.sum() < len(quiet) // 4:
        return None, None
    t = np.arange(len(v), dtype=np.float64)[::step][quiet] / FS
    y = v[::step][quiet]
    best = None, None
    for hz in MAINS_HZ:
        if t[-1] - t[0] < 2 / hz:
            continue
        w = 2 * np.pi * hz * t
        basis = np.column_stack((np.ones_like(t), t - t.mean(), np.sin(w), np.cos(w)))
        fit = np.linalg.lstsq(basis, y, rcond=None)[0]
        pp = 2000 * float(np.hypot(fit[2], fit[3]))
        if best[1] is None or pp > best[1]:
            best = hz, pp
    return best


def _mains_locked(regions):
    """The mains frequency whose period the sets repeat at, if any.

    Interference returns every mains cycle. A tag never keeps that spacing over five sets: its
    advertising interval carries a random delay, and the tags seen so far repeat every 54 to 57 ms.
    """
    if len(regions) < MAINS_SETS:
        return None
    gaps = np.diff([start for start, _ in regions]) / FS * 1000
    for hz in MAINS_HZ:
        if np.mean(np.abs(gaps - 1000 / hz) <= MAINS_GAP_MS) >= 0.8:
            return hz
    return None


def _validity(v, baseline, noise, regions, result):
    """Set a status and a plain reason when the trace is not a battery line. Returns True when it is one."""
    low, high = float(v.min()), float(v.max())
    result.update(trace_min_v=low, trace_max_v=high)
    if baseline < REVERSED_V:
        result.update(status="reversed", detail=f"电压为负（基线 {baseline:.3f} V），请检查极性")
        return False
    if baseline < BATTERY_MIN_V:
        result.update(status="no_voltage",
                      detail=f"未检测到有效电压（基线 {baseline:.3f} V，低于 {BATTERY_MIN_V:g} V），请检查产品、探针和接线")
        return False
    hz, pp = _mains(v, regions)
    result.update(mains_hz=hz, mains_mvpp=pp)
    if pp is not None and pp >= MAINS_LIMIT_MV:
        result.update(status="mains", detail=f"疑似工频干扰：{hz} Hz 分量峰峰值 {pp:.0f} mV，不出电阻结论，请检查接地和接线")
        return False
    locked = _mains_locked(regions)
    if locked:
        result.update(mains_hz=locked, status="mains",
                      detail=f"疑似工频干扰：压降每 {1000 / locked:.1f} ms 重复一次，与 {locked} Hz 同步，不出电阻结论")
        return False
    if low < COLLAPSE_V:
        result.update(status="abnormal", detail=f"波形异常：电压瞬间跌到 {low:.2f} V，不出电阻结论")
        return False
    if high - baseline > SPIKE_V:
        result.update(status="abnormal", detail=f"波形异常：出现高于基线 {high - baseline:.2f} V 的尖峰，不出电阻结论")
        return False
    if noise * 1000 > NOISE_LIMIT_MV:
        result.update(status="abnormal", detail=f"波形异常：电压不稳（噪声 {noise * 1000:.0f} mV），不出电阻结论")
        return False
    return True


def _measure_set(v, start, end, noise, voltage_epsilon):
    sleep_a, sleep_b = start - 6000, start - 1000
    sleep = float(np.median(v[sleep_a:sleep_b]))
    after = float(np.median(v[end:end + 2000]))
    depth = sleep - float(v[start:end].min())
    bursts = []
    if depth > 0:
        cores = _regions(v[start:end] < sleep - 0.5 * depth, 50)
        bursts = [(a, b) for a, b in cores if b - a >= 50] or cores
    if len(bursts) >= 2:
        left, right = start + bursts[-1][0], start + bursts[-1][1]
    else:
        left, right = start, end
    minimum = float(v[left:right].min())
    sag = sleep - minimum
    duration = (end - start) / FS * 1000
    checks = {"duration": 0.3 <= duration <= 30,
              "depth": sag + voltage_epsilon >= max(0.004, 5 * noise),
              "recovery": abs(after - sleep) <= 0.005 + voltage_epsilon}
    return {
        "t0_s": start / FS, "duration_ms": duration,
        "start_ms": start / FS * 1000, "end_ms": end / FS * 1000,
        "sleep_start_ms": sleep_a / FS * 1000, "sleep_end_ms": sleep_b / FS * 1000,
        "n_bursts": len(bursts), "vmin_window": "last_burst" if len(bursts) >= 2 else "full_set",
        "vmin_start_ms": left / FS * 1000, "vmin_end_ms": right / FS * 1000,
        "v_sleep": sleep, "v_min": minimum, "v_after": after,
        "dv_mv": sag * 1000, "recovery_mv": (after - sleep) * 1000,
        "valid": all(checks.values()), "failed_checks": [k for k, ok in checks.items() if not ok],
    }


def _analyze(raw, result):
    v = _smooth(raw.astype(np.float64, copy=False))
    baseline = float(np.median(v))
    noise = float(1.4826 * np.median(np.abs(v - baseline)))
    depth = max(0.003, 4 * noise)
    regions = _regions(v < baseline - depth, 10_000)
    result.update(baseline_v=baseline, noise_mv=noise * 1000,
                  detect_depth_mv=depth * 1000, sets_found=len(regions))
    if not _validity(v, baseline, noise, regions, result):
        return
    pulses = result["pulses"]
    limit = result["fail_threshold_ohm"]
    comparison_limit = limit + min(1e-8, limit * 1e-9)
    voltage_epsilon = 1e-10
    if raw.dtype == np.float32:
        half_step = float(np.spacing(np.float32(abs(baseline)))) / 2
        voltage_epsilon = max(voltage_epsilon, min(half_step, 2**-23))
    current_a = result["assumed_current_ma"] / 1000
    for start, end in regions:
        if start < 6000 or end + 2000 > len(v):
            result["edge_incomplete"] += 1
            continue
        p = _measure_set(v, start, end, noise, voltage_epsilon)
        if not p["valid"]:
            result["rejected"].append(p)
            continue
        result["sets_valid"] += 1
        if len(pulses) < result["capture_max_sets"]:
            r = (p["dv_mv"] / 1000) / current_a
            if not isfinite(r):
                raise ValueError("压降换算超出数值范围")
            p.update(pulse_number=len(pulses) + 1, r_ohm=r, passed=r <= comparison_limit)
            pulses.append(p)
    n = result["n_pulses_used"] = len(pulses)
    needed = result["pulse_sets_required"]
    if not regions:
        result.update(status="no_pulses", detail="未捕获压降脉冲")
    elif n < needed:
        result.update(status="insufficient_pulses", detail=f"有效脉冲 {n} 组，至少需要 {needed} 组")
    else:
        rs = np.array([p["r_ohm"] for p in pulses])
        avg = float(rs.mean())
        result.update(status="ok", overall="PASS" if avg <= comparison_limit else "FAIL",
                      detail=f"有效取样 {n} 组，平均 {avg:.4f} Ω，限值 {limit:g} Ω",
                      r_avg_ohm=avg, r_min_ohm=float(rs.min()), r_max_ohm=float(rs.max()),
                      dv_avg_mv=float(np.mean([p["dv_mv"] for p in pulses])))


def analyze_voltage(samples, fs=FS, *, assumed_current_ma=14.5, fail_threshold_ohm=10.0,
                    pulse_sets_required=3, capture_max_sets=10) -> dict:
    """One contiguous 1 MS/s trace in volts. Only status='ok' has a resistance verdict.

    A trace that is not a battery line ends as no_voltage, reversed, mains or abnormal, with the reason in detail.
    """
    result = dict(status="error", overall=None, detail="", fs=None, samples=0, capture_s=None,
                  assumed_current_ma=None, fail_threshold_ohm=None, pulse_sets_required=None,
                  capture_max_sets=None, baseline_v=None, noise_mv=None, detect_depth_mv=None,
                  sets_found=0, edge_incomplete=0, sets_valid=0, n_pulses_used=0,
                  r_avg_ohm=None, r_min_ohm=None, r_max_ohm=None, dv_avg_mv=None,
                  trace_min_v=None, trace_max_v=None, mains_hz=None, mains_mvpp=None,
                  pulses=[], rejected=[])
    try:
        if any(isinstance(x, bool) or not isinstance(x, Real) or not isfinite(x) or x <= 0
               for x in (assumed_current_ma, fail_threshold_ohm)):
            raise ValueError("参考电流和电阻门限须为有限正数")
        if (not all(isinstance(x, Integral) for x in (pulse_sets_required, capture_max_sets))
                or not 3 <= pulse_sets_required <= capture_max_sets <= 10):
            raise ValueError("有效组数上下限须为 3 至 10 的整数，且下限不大于上限")
        result.update(assumed_current_ma=float(assumed_current_ma),
                      fail_threshold_ohm=float(fail_threshold_ohm),
                      pulse_sets_required=int(pulse_sets_required), capture_max_sets=int(capture_max_sets))
        if not isinstance(fs, Integral) or fs != FS:
            raise ValueError("需有效采样率 1 MHz")
        if np.ma.is_masked(samples):
            raise ValueError("电压数组有缺点")
        raw = np.asarray(samples)
        if raw.ndim != 1 or raw.dtype.kind not in "fiu" or raw.size < 10:
            raise ValueError("需一维实数电压数组，至少 10 点")
        result.update(fs=FS, samples=raw.size, capture_s=raw.size / FS)
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            if not np.isfinite(raw).all():
                raise ValueError("电压含 NaN 或无穷值")
            _analyze(raw, result)
    except (ArithmeticError, TypeError, ValueError) as exc:
        result.update(status="error", overall=None, detail=str(exc))
    return result
