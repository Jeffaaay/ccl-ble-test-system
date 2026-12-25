"""SCPI routing for the manual CMP180 identification comparison."""

import re


_OPTIONS = {"release": False, "split": False, "rx_only": False}
# Manual ID-only reading always runs "pure receive" since v0.4.18. The three switches of
# v0.4.17 are no longer offered. Stored values are ignored.
ID_ONLY = {"release": False, "split": False, "rx_only": True}
_MEASUREMENT = re.compile(r":MEAS(?:urement)?(?=:)")
_PATH = re.compile(r"""(["']?)(RF ?[12]\.[1-8])\1""")


def routing_options(value):
    if (not isinstance(value, dict) or value.keys() - _OPTIONS.keys()
            or any(type(flag) is not bool for flag in value.values())):
        raise ValueError("请核对 CMP180 读码选路开关")
    return {**_OPTIONS, **value}


def for_instance(command, number):
    if number is None:
        return command
    return _MEASUREMENT.sub(lambda m: m[0] + str(number), command, count=1)


def port_name(reply):
    match = _PATH.fullmatch(reply.strip().upper())
    if not match:
        raise ValueError("CMP180 射频路径回读格式异常")
    return match[2].replace(" ", "")


def catalog_ports(reply):
    try:
        return {port_name(entry) for entry in reply.split(",")}
    except ValueError as exc:
        raise ValueError("MEAS2 可选路径未确认，请核对仪器支持情况") from exc


def reached(reply, target):
    fields = [value.strip().upper() for value in reply.split(",")]
    if (len(fields) != 3 or fields[0] not in {"OFF", "RUN", "RDY"}
            or fields[1] not in {"PEND", "ADJ"} or fields[2] not in {"ACT", "INV", "QUE"}):
        raise ValueError("CMP180 测量状态回读格式异常")
    main, sync, resource = fields
    if sync == "PEND" or resource == "QUE" or (main == "RUN" and target == "RDY"):
        return False
    # A single shot can finish after its resources have been relinquished.
    # RDY permits fetching only. ABORt still requires OFF with no allocation.
    allowed = ("ACT", "INV") if target == "RDY" else ("INV",)
    if main != target or resource not in allowed:
        raise ValueError(f"CMP180 测量状态与预期 {target} 不符，回读 {reply.strip()}")
    return True
