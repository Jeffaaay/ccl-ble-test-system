"""Single-action menu for the packaged bench tool."""

import sys

if sys.version_info < (3, 10):
    sys.exit("请使用 Python 3.10 或更高版本。")

if __package__:
    from . import switch_test
else:
    import switch_test


ACTIONS = {
    "1": [],
    "2": ["--select", "1", "0"],
    "3": ["--select", "0", "5"],
    "4": ["--select", "1", "5"],
    "5": ["--four-rounds"],
}


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        print("本菜单不接受命令行参数，已取消。", file=sys.stderr)
        return 2
    print(
        f"{switch_test.BOARD_VERSION} 切换板空载测试    192.168.8.180:5500\n"
        "请断开标签、仪器和其他负载，确认空载且板卡由本工具独占。\n"
        "首次只选 1。看到 STATUS IDLE 0 0 0 后，重新打开菜单才能选路。\n"
        "若显示 FAULT 或通信异常，请停下检查。\n\n"
        "  1   只握手、查状态\n"
        "  2   只选 A 组第 1 位，B 组关闭\n"
        "  3   只选 B 组第 5 位，A 组关闭\n"
        "  4   同时选第 1 和第 5 位\n"
        "  5   连续四轮  1+5、2+6、3+7、4+8，每轮后关断\n\n"
        "选 2–5 即确认已空载并查到 IDLE。工具只检查命令应答，不测电压。"
    )
    try:
        choice = input("输入 1–5 并回车，其他输入或直接回车取消 > ").strip()
    except EOFError:
        choice = ""
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    if choice not in ACTIONS:
        print("已取消，未连接板卡。")
        return 0
    return switch_test.main(ACTIONS[choice])


if __name__ == "__main__":
    sys.exit(main())
