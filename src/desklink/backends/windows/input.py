"""Native 64-bit Windows SendInput for touchpad, keyboard, and media keys."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import logging
import time

log = logging.getLogger("desklink.win.input")

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MEDIA_VKS = {
    "next": 0xB0,
    "prev": 0xB1,
    "play_pause": 0xB3,
}

SPECIAL_VKS = {
    "enter": 0x0D, "backspace": 0x08, "tab": 0x09, "esc": 0x1B, "space": 0x20,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "del": 0x2E,
    "win": 0x5B, "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22,
    "back": 0xA6, "ctrl": 0x11,
}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("ii", _INPUT_UNION)]


def send_media_key(action: str) -> None:
    vk = MEDIA_VKS.get(action)
    if not vk:
        return
    try:
        user32 = ctypes.windll.user32
        scan = user32.MapVirtualKeyW(vk, 0)
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=0))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=KEYEVENTF_KEYUP))),
        )
        sent = user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        if sent != 2:
            user32.keybd_event(vk, scan, 0, 0)
            time.sleep(0.03)
            user32.keybd_event(vk, scan, KEYEVENTF_KEYUP, 0)
    except Exception as ex:
        log.error("Media key error (%s): %s", action, ex)


def mouse_move(dx: int, dy: int) -> None:
    inp = _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dx=int(dx), dy=int(dy), dwFlags=MOUSEEVENTF_MOVE)))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def mouse_click(btn: str = "left", double: bool = False) -> None:
    flags_map = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
    dn, up = flags_map.get(btn, flags_map["left"])
    for _ in range(2 if double else 1):
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=dn))),
            _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=up))),
        )
        ctypes.windll.user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        if double:
            time.sleep(0.04)


def mouse_button(btn: str, down: bool) -> None:
    flags_map = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
    dn, up = flags_map.get(btn, flags_map["left"])
    inp = _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=dn if down else up)))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def mouse_scroll(delta: int) -> None:
    d = max(-1200, min(1200, int(delta)))
    inp = _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(mouseData=ctypes.c_uint32(d).value, dwFlags=MOUSEEVENTF_WHEEL)))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def type_text(text: str) -> None:
    user32 = ctypes.windll.user32
    for ch in text:
        if ch == "\n":
            press_special_key("enter")
            continue
        code = ord(ch)
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_UNICODE * 0 | KEYEVENTF_KEYUP))),
        )
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))


def press_special_key(name: str) -> None:
    user32 = ctypes.windll.user32
    low = name.lower()
    if low in ("alttab", "ctrltab"):
        mod = 0x12 if low == "alttab" else 0x11
        arr = (_INPUT * 4)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=mod))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x09))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x09, dwFlags=KEYEVENTF_KEYUP))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=mod, dwFlags=KEYEVENTF_KEYUP))),
        )
        user32.SendInput(4, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return
    vk = SPECIAL_VKS.get(low)
    if vk:
        scan = user32.MapVirtualKeyW(vk, 0)
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=KEYEVENTF_KEYUP))),
        )
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
