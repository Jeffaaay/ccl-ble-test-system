"""Manual test of the two-enable switch command channel. No JS320 acquisition."""

import argparse
from ipaddress import IPv4Address
import re
import select
import socket
import sys
import time


BOARD_VERSION = "2EN 0.1.1"
BOARD = "HELLO " + BOARD_VERSION
PAIRS = ((1, 5), (2, 6), (3, 7), (4, 8))
REPLY_SECONDS = 0.5
HOLD_SECONDS = 0.25
MAX_LINE = 128


def arguments(argv):
    parser = argparse.ArgumentParser(
        description=f"{BOARD_VERSION} 手动选路测试。默认只握手和查状态。不会采集电压。",
        allow_abbrev=False,
    )
    parser.add_argument("--host", type=IPv4Address, default="192.168.8.180", help="板卡 IPv4 地址")
    parser.add_argument("--port", type=int, default=5500, help="TCP 端口")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--off", action="store_true", help="请求关闭两组输出")
    action.add_argument("--reset-fault", action="store_true",
                        help="故障原因已排除后，手动清故障并保持关断，随即退出")
    action.add_argument("--select", type=int, nargs=2, metavar=("A", "B"),
                        help="选通一轮。A 为 1–4，B 为 5–8，0 表示该组关闭")
    action.add_argument("--four-rounds", action="store_true",
                        help="依次测试 1+5、2+6、3+7、4+8，每轮确认 OFF 后继续")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口应为 1 到 65535")
    if args.select:
        a, b = args.select
        if not (0 <= a <= 4 and b in (0, 5, 6, 7, 8) and (a or b)):
            parser.error("A 只能为 0–4，B 只能为 0 或 5–8。全关请使用 --off")
    return args


class Link:
    def __init__(self, sock):
        self.sock = sock
        self.last_sent = None

    def request(self, command: str, expected: str | None = None) -> str:
        if select.select([self.sock], [], [], 0)[0]:
            raise ValueError("发送前发现待处理数据或连接已关闭")
        end = time.monotonic() + REPLY_SECONDS
        self.sock.settimeout(REPLY_SECONDS)
        self.last_sent = command
        self.sock.sendall((command + "\n").encode("ascii"))
        data = bytearray()
        while b"\n" not in data:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("应答超时")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(MAX_LINE + 1)
            if not chunk:
                raise ConnectionError("对端在应答结束前断开")
            data.extend(chunk)
            if len(data) > MAX_LINE:
                raise ValueError("应答过长")
        if time.monotonic() >= end:
            raise TimeoutError("收到迟到应答")
        if not re.fullmatch(rb"[ -~]+\n", data):
            raise ValueError("应答须为单行 ASCII，以 LF 结束")
        line = data[:-1].decode("ascii")
        if line.startswith("ERR "):
            raise ValueError(f"板卡返回 {line}")
        if expected is not None and line != expected:
            raise ValueError(f"预期 {expected!r}，收到 {line!r}")
        return line

    def abort(self):
        if self.last_sent != "OFF":
            try:
                self.sock.settimeout(0.2)
                self.sock.sendall(b"OFF\n")
            except OSError:
                print("OFF 发送失败。", file=sys.stderr)
        print("本次测试异常，退出前请核实两组均已关断。", file=sys.stderr)


def run(link: Link, args):
    print(link.request("HELLO", BOARD))
    if args.off or args.reset_fault:
        command = "OFF" if args.off else "RESET_FAULT"
        print(link.request(command, command))
        return
    status = link.request("STATUS")
    if not re.fullmatch(r"STATUS (IDLE|BUSY|READY|FAULT) [0-9]+ [0-4] [05-8]", status):
        raise ValueError(f"无效的状态应答 {status!r}")
    print(status)
    if not (args.select or args.four_rounds):
        return
    if status != "STATUS IDLE 0 0 0":
        raise ValueError("新会话未处于初始空闲状态，取消选路")
    print("READY 只表示板卡报告选路就绪，未测量电压。")
    routes = PAIRS if args.four_rounds else [args.select]
    for seq, (a, b) in enumerate(routes, 1):
        target = f"{seq} {a} {b}"
        ready = link.request(f"SELECT {target}", f"READY {target}")
        time.sleep(HOLD_SECONDS)
        off = link.request("OFF", "OFF")
        print(f"{ready}  →  {off}")


def main(argv=None) -> int:
    args = arguments(argv)
    try:
        with socket.create_connection((str(args.host), args.port), timeout=2.0) as sock:
            link = Link(sock)
            try:
                run(link, args)
            except BaseException:
                link.abort()
                raise
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130
    except (OSError, ValueError) as exc:
        print(f"测试停止。{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
