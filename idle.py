"""主人离开电脑多久了：键盘鼠标最后一次动到现在的秒数。只用 Windows 的两个系统函数
GetLastInputInfo 和 GetTickCount64，不碰别的。读不到（不在主人的桌面会话里、不是 Windows）就是 None。

管家里只有这个文件许用 ctypes，tests\\test_guard.py 守着。"""

from __future__ import annotations

import ctypes
import sys


class _LastInput(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def seconds() -> float | None:
    if sys.platform != "win32":
        return None
    try:
        info = _LastInput()
        info.cbSize = ctypes.sizeof(_LastInput)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount64
        tick.restype = ctypes.c_ulonglong
        now = int(tick()) & 0xFFFFFFFF  # dwTime is the low 32 bits of the same clock
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except (AttributeError, OSError, ValueError):
        return None
