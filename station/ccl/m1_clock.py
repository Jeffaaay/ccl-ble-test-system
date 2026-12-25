"""UTC timestamps in Joulescope time64 units for JS320 acquisition."""

import ctypes
from ctypes import wintypes
import sys

import pyjoulescope_driver as js


_FILETIME_AT_2018_UTC = 131_592_384_000_000_000


def _windows_clock():
    if sys.platform != "win32":
        return None
    try:
        read = ctypes.WinDLL("kernel32").GetSystemTimePreciseAsFileTime
    except (AttributeError, OSError):
        return None
    read.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
    read.restype = None
    return read


_read = _windows_clock()
SOURCE = "GetSystemTimePreciseAsFileTime" if _read is not None else "pyjoulescope_driver.time64.now"


def now() -> int:
    if _read is None:
        return int(js.time64.now())
    stamp = wintypes.FILETIME()
    _read(ctypes.byref(stamp))
    ticks = (stamp.dwHighDateTime << 32) | stamp.dwLowDateTime
    return ((ticks - _FILETIME_AT_2018_UTC) << 30) // 10_000_000
