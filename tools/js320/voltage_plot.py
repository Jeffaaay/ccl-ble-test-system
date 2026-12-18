"""Standalone SVG for one JS320 voltage capture at 1 MHz."""

from html import escape
from math import ceil, floor, log10

import numpy as np


def render_svg(serial: str, samples: np.ndarray, simulated: bool) -> str:
    if samples.shape != (200_000,) or not np.isfinite(samples).all():
        raise ValueError("波形必须包含 200,000 个有限电压值")

    left, top, width, height = 144, 132, 1000, 292
    blocks = samples.reshape(width, -1)
    extrema = np.column_stack((blocks.argmin(axis=1), blocks.argmax(axis=1)))
    indices = (np.arange(width)[:, None] * blocks.shape[1] + extrema).ravel()
    indices = np.unique(np.r_[0, indices, samples.size - 1])

    lo, hi = float(samples.min()), float(samples.max())
    pad = (hi - lo) * 0.06 if hi > lo else max(0.005, abs(lo) * 0.005)
    target = (hi - lo + 2 * pad) / 5
    unit = 10 ** floor(log10(target))
    step = next(k * unit for k in (1, 2, 2.5, 5, 10) if k * unit >= target)
    low, high = floor((lo - pad) / step), ceil((hi + pad) / step)

    def y(volts):
        return top + (high - volts / step) * height / (high - low)

    points = " ".join(
        f"{left + i / blocks.shape[1]:.2f},{y(float(samples[i])):.2f}" for i in indices
    )
    label, tint, ink = ("模拟数据", "#FFF0D4", "#8C4803") if simulated else (
        "仪器采集", "#DCF5EC", "#00634D"
    )
    sn = escape(serial)
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1192" height="510" viewBox="0 0 1192 510">',
        f'<title>JS320 电压波形 · {label} · {sn}</title>',
        '<rect width="1192" height="510" fill="#FFFFFF"/>',
        '<g font-family="Segoe UI, Microsoft YaHei, sans-serif" font-size="14" fill="#41566C">',
        '<text x="44" y="46" font-size="26" font-weight="700" fill="#142D44">JS320 电压波形</text>',
        f'<text x="44" y="76">仪器序列号　{sn}　　采样率 1 MHz　　200,000 点</text>',
        f'<rect x="1036" y="26" width="108" height="34" rx="7" fill="{tint}"/>',
        f'<text x="1090" y="49" text-anchor="middle" font-weight="700" fill="{ink}">{label}</text>',
        '<text x="44" y="110" font-weight="600">电压 (V)</text>',
        '<text x="1144" y="110" text-anchor="end">每 0.2 ms 保留最低和最高电压</text>',
        f'<rect x="{left}" y="{top}" width="{width}" height="{height}" fill="#F8FAFC"/>',
    ]
    for ms in range(0, 201, 20):
        x = left + width * ms // 200
        svg.append(f'<path d="M{x} {top}v{height}" stroke="#E1E8EF"/>')
        svg.append(f'<text x="{x}" y="450" text-anchor="middle">{ms}</text>')
    for tick in range(low, high + 1):
        volts = tick * step
        pos = y(volts)
        color = "#9AACBD" if tick == 0 else "#DCE5ED"
        svg.append(f'<path d="M{left} {pos:.2f}h{width}" stroke="{color}"/>')
        svg.append(f'<text x="{left - 12}" y="{pos + 5:.2f}" text-anchor="end">{volts:.9g}</text>')
    svg.extend([
        f'<polyline points="{points}" fill="none" stroke="#007C78" stroke-width="1.7" stroke-linejoin="round"/>',
        '<text x="644" y="486" text-anchor="middle" font-weight="600">时间 (ms)</text>',
        '</g></svg>',
    ])
    return "\n".join(svg)
