"""Standalone JS320 voltage check. No switch board, GPIO, PLC or RF control."""

import argparse
from contextlib import ExitStack
from datetime import datetime
from io import TextIOWrapper
from pathlib import Path
import re
import sys
from threading import Event
from time import monotonic
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
import pyjoulescope_driver as js

if __package__:
    from .voltage_plot import render_svg
else:
    from voltage_plot import render_svg


VERSION = "0.1.1"
RATE = 1_000_000
COUNT = 200_000


class Window:
    """One contiguous 1 MS/s output window, owned by one instrument."""

    def __init__(self, path):
        self.path = path
        self.serial = path.split("/")[-1]
        self.topic = path + "/s/v/!data"
        self.data = np.empty(COUNT, dtype=np.float32)
        self.first = None
        self.rate = self.step = None
        self.count = 0
        self.done = Event()
        self.error = ""

    def receive(self, topic, block):
        # The driver owns the callback thread. Copy the slice now and do
        # expensive operations only after the subscriptions have closed.
        if self.done.is_set():
            return
        try:
            if topic != self.topic or block["field_id"] != js.Field.VOLTAGE:
                raise ValueError("来源或信号类型与电压通道不符")
            fields = (block["sample_rate"], block["decimate_factor"], block["sample_id"])
            if any(isinstance(v, bool) or not isinstance(v, (int, np.integer)) for v in fields):
                raise ValueError("采样时基、抽取倍数和编号必须为整数")
            rate, step, start = map(int, fields)
            if step < 1 or rate != RATE * step or start < 0:
                raise ValueError(f"需要有效采样率 1 MHz，收到 {rate} Hz，抽取倍数 {step}，编号 {start}")
            data = block["data"]
            if data.ndim != 1 or data.dtype != np.float32 or not data.size:
                raise ValueError("电压数据格式异常")
            if self.first is None:
                self.first = start
                self.rate, self.step = rate, step
            elif (rate, step) != (self.rate, self.step):
                raise ValueError("采样窗口内时基或抽取倍数变化")
            # Driver IDs count source ticks, not emitted voltage samples.
            ticks = start - (self.first + self.count * self.step)
            if ticks % self.step:
                raise ValueError(f"采样编号未对齐，相差 {ticks} 个时钟计数")
            gap = ticks // self.step
            if gap > 0:
                raise ValueError(f"采样中断，缺少 {gap} 点")
            if gap < 0:
                raise ValueError(f"收到重复或乱序数据，回退 {-gap} 点")
            take = min(COUNT - self.count, data.size)
            self.data[self.count:self.count + take] = data[:take]
            self.count += take
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        if self.error or self.count == COUNT:
            self.done.set()

    def validate(self):
        if self.error:
            raise ValueError(f"{self.serial}  {self.error}")
        if self.count != COUNT:
            raise TimeoutError(f"{self.serial}  采集超时，收到 {self.count} / {COUNT} 点")
        if not np.isfinite(self.data).all():
            raise ValueError(f"{self.serial}  电压数据含无效值，不能计算有效波形")


def select_devices(paths, serials, *, single=False):
    devices = {}
    for path in paths:
        match = re.fullmatch(r"u/js320/([a-zA-Z0-9_-]+)", str(path), re.I)
        if match:
            key = match[1].upper()
            if key in devices:
                raise ValueError("发现重复的 JS320 序列号，请逐台检查")
            devices[key] = str(path)
    if not devices:
        raise RuntimeError("未发现 USB JS320。请检查数据线，关闭占用仪器的程序后重试。")
    if single and len(devices) != 1:
        raise ValueError("检测到多台 JS320，请只连接要单测的一台后重试。")
    keys = [s.upper() for s in serials] if serials else sorted(devices)
    if len(keys) > 2 or len(set(keys)) != len(keys):
        raise ValueError("请用 --serial 指定一台或两台不同的 JS320")
    for key in keys:
        if key not in devices:
            raise RuntimeError(f"未找到指定的 JS320 {key}，已连接 {'、'.join(devices)}")
    return [Window(devices[key]) for key in keys]


def acquire(driver, windows, timeout=3.0):
    with ExitStack() as stack:
        for w in windows:
            stack.enter_context(driver.open(w.path, mode="restore"))
        for w in windows:
            ctrl = w.path + "/s/v/ctrl"
            active = driver.query(ctrl)
            if active not in (0, 1):
                raise RuntimeError(f"{w.serial}  无法确认电压流当前状态")
            stack.enter_context(driver.subscribe(w.topic, "pub", w.receive))
            if not active:
                # A timed-out write may still have reached the device.
                stack.callback(driver.publish, ctrl, 0)
                driver.publish(ctrl, 1)
        deadline = monotonic() + timeout
        for w in windows:
            if not w.done.wait(max(0, deadline - monotonic())):
                raise TimeoutError(f"{w.serial}  采集超时，收到 {w.count} / {COUNT} 点")
            w.validate()


def self_test():
    # Explicit opt-in only. No Driver is constructed on this path.
    w = Window("u/js320/DEMO")
    values = np.full(COUNT, 3.0, dtype=np.float32)
    values[32_000::50_000] = 2.95
    for i in range(0, COUNT, 8192):
        w.receive(w.topic, dict(field_id=2, sample_rate=16 * RATE, decimate_factor=16,
                                sample_id=123 + 16 * i, data=values[i:i+8192]))
    w.validate()
    return [w]


def save_result(folder, started, windows, simulated, error):
    folder.mkdir(parents=True, exist_ok=True)
    kind = "SIMULATED" if simulated else "USB"
    status = "ERROR" if error else "COMPLETE"
    dest = folder / f"JS320-{kind}-{started:%Y%m%d-%H%M%S-%f}-{status}.zip"
    lines = ["模拟自检 · 无真实测量" if simulated else "JS320 · USB 电压采集",
             f"启动时间  {started.isoformat(timespec='seconds')}",
             f"程序  {VERSION}    驱动  {js.__version__}",
             "目标  1 MHz，每台连续 200 ms，共 200,000 点",
             "只检查采集完整性。每台独立计时，不判断产品合格或切换板状态。"]
    if error:
        lines.extend(["", "本次采集失败", error])
    for w in windows:
        lines.extend(["", f"序列号  {w.serial}    已收到  {w.count:,} 点"])
        if w.step is not None:
            lines.append(f"采样时基  {w.rate} Hz    编号步长  {w.step}    有效采样率  {w.rate // w.step} Hz")
        if not error:
            lines.extend([f"首点编号  {w.first}    窗口内缺样  0    采集完整",
                          f"平均  {w.data.mean(dtype=np.float64):.6f} V    "
                          f"最低  {w.data.min():.6f} V    最高  {w.data.max():.6f} V"])
    summary = "\n".join(lines) + "\n"
    print(summary)
    pending = dest.with_suffix(".partial")
    with ZipFile(pending, "x", compression=ZIP_DEFLATED, compresslevel=3) as result:
        result.writestr("summary.txt", summary.encode("utf-8-sig"))
        if not error:
            for w in windows:
                name = f"{kind}-{w.serial}"
                result.writestr(name + ".svg", render_svg(w.serial, w.data, simulated))
                with result.open(name + ".csv", "w") as raw:
                    with TextIOWrapper(raw, encoding="ascii", newline="") as csv:
                        csv.write("time_us,voltage_V\r\n")
                        csv.writelines(f"{i},{float(v):.9g}\r\n" for i, v in enumerate(w.data))
    pending.rename(dest)
    print(f"结果包已保存\n{dest}")
    return dest


def main(argv=None):
    parser = argparse.ArgumentParser(description="一号机 JS320 独立电压测试", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serial", action="append", help="指定序列号，可用两次")
    mode.add_argument("--self-test", action="store_true", help="纯模拟自检，不连接硬件")
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    parser.add_argument("--output", type=Path, default=base / "Results")
    args = parser.parse_args(argv)
    started = datetime.now().astimezone()
    windows, error = [], ""
    try:
        if args.self_test:
            windows = self_test()
        else:
            print("查找 JS320 并采集电压，请稍候……", flush=True)
            with js.Driver() as driver:
                windows = select_devices(driver.device_paths(), args.serial)
                print("本次采集  " + "、".join(w.serial for w in windows), flush=True)
                acquire(driver, windows)
    except Exception as exc:
        error = f"{type(exc).__name__}  {exc}"
    try:
        save_result(args.output, started, windows, args.self_test, error)
    except Exception as exc:
        print(f"保存失败，请截图并检查文件夹写入权限和空间。\n{exc}")
        return 2
    return 1 if error else 0


if __name__ == "__main__":
    # Redirected Windows consoles can default to a code page without Chinese.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    code = main()
    if getattr(sys, "frozen", False) and len(sys.argv) == 1 and sys.stdin.isatty():
        input("\n按回车键关闭窗口……")
    sys.exit(code)
