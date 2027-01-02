"""Linux remote input (Wayland ydotool / X11 xdotool) and MPRIS media keys."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading

from desklink.config import clean_subprocess_env

log = logging.getLogger("desklink.linux.input")

_YDOTOOL_KEYS = {
    "enter": "28", "backspace": "14", "tab": "15", "esc": "1", "space": "57",
    "left": "105", "up": "103", "right": "106", "down": "108", "del": "111",
    "win": "125", "home": "102", "end": "107", "pgup": "104", "pgdn": "109",
    "back": "158", "ctrl": "29",
}

_XDOTOOL_KEYS = {
    "enter": "Return", "backspace": "BackSpace", "tab": "Tab", "esc": "Escape", "space": "space",
    "left": "Left", "up": "Up", "right": "Right", "down": "Down", "del": "Delete",
    "win": "Super_L", "home": "Home", "end": "End", "pgup": "Prior", "pgdn": "Next",
    "back": "XF86Back", "ctrl": "Control_L", "alttab": "alt+Tab", "ctrltab": "ctrl+Tab",
}


class LinuxInput:
    def __init__(self) -> None:
        self._is_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
        self._ydotool = shutil.which("ydotool")
        self._xdotool = shutil.which("xdotool")
        self._playerctl = shutil.which("playerctl")
        self._env = clean_subprocess_env()
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        sock = f"/run/user/{uid}/.ydotool_socket"
        if "YDOTOOL_SOCKET" not in self._env and os.path.exists(sock):
            self._env["YDOTOOL_SOCKET"] = sock

    def _use_ydotool(self) -> bool:
        return bool(self._ydotool and (self._is_wayland or not self._xdotool))

    def _run(self, cmd: list[str]) -> None:
        try:
            proc = subprocess.Popen(cmd, env=self._env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            threading.Thread(target=proc.wait, daemon=True, name="DeskLinkInputReap").start()
        except Exception as ex:
            log.debug("Input cmd failed (%s): %s", cmd[0], ex)

    def mouse_move(self, dx: int, dy: int) -> None:
        if self._use_ydotool():
            self._run([self._ydotool, "mousemove", "--", str(int(dx)), str(int(dy))])
        elif self._xdotool:
            self._run([self._xdotool, "mousemove_relative", "--", str(int(dx)), str(int(dy))])

    def mouse_click(self, btn: str = "left", double: bool = False) -> None:
        if self._use_ydotool():
            code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}.get(btn, "0xC0")
            args = [self._ydotool, "click", code]
            if double:
                args.extend(["--repeat", "2", "--next-delay", "40"])
            self._run(args)
        elif self._xdotool:
            bnum = {"left": "1", "middle": "2", "right": "3"}.get(btn, "1")
            args = [self._xdotool, "click"]
            if double:
                args.extend(["--repeat", "2", "--delay", "40"])
            args.append(bnum)
            self._run(args)

    def mouse_button(self, btn: str, down: bool) -> None:
        if self._use_ydotool():
            base = {"left": 0x00, "right": 0x01, "middle": 0x02}.get(btn, 0x00)
            code = hex((0x40 if down else 0x80) | base)
            self._run([self._ydotool, "click", code])
        elif self._xdotool:
            bnum = {"left": "1", "middle": "2", "right": "3"}.get(btn, "1")
            self._run([self._xdotool, "mousedown" if down else "mouseup", bnum])

    def mouse_scroll(self, delta: int) -> None:
        steps = max(1, min(10, abs(int(delta)) // 120 or 1))
        up = int(delta) > 0
        if self._use_ydotool():
            val = str(steps if up else -steps)
            self._run([self._ydotool, "mousemove", "-w", "--", "0", val])
        elif self._xdotool:
            bnum = "4" if up else "5"
            self._run([self._xdotool, "click", "--repeat", str(steps), bnum])

    def type_text(self, text: str) -> None:
        if not text:
            return
        if self._use_ydotool():
            self._run([self._ydotool, "type", "--", text])
        elif self._xdotool:
            self._run([self._xdotool, "type", "--clearmodifiers", "--", text])

    def press_special_key(self, name: str) -> None:
        low = name.lower()
        if self._use_ydotool():
            if low == "alttab":
                self._run([self._ydotool, "key", "56:1", "15:1", "15:0", "56:0"])
                return
            if low == "ctrltab":
                self._run([self._ydotool, "key", "29:1", "15:1", "15:0", "29:0"])
                return
            code = _YDOTOOL_KEYS.get(low)
            if code:
                self._run([self._ydotool, "key", f"{code}:1", f"{code}:0"])
        elif self._xdotool:
            k = _XDOTOOL_KEYS.get(low)
            if k:
                self._run([self._xdotool, "key", k])

    def send_media_key(self, action: str) -> None:
        if self._playerctl:
            sub = {"play_pause": "play-pause", "next": "next", "prev": "previous"}.get(action)
            if sub:
                self._run([self._playerctl, sub])
                return
        if self._xdotool:
            k = {"play_pause": "XF86AudioPlay", "next": "XF86AudioNext", "prev": "XF86AudioPrev"}.get(action)
            if k:
                self._run([self._xdotool, "key", k])
