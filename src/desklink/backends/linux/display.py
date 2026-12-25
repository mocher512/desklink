"""Linux display brightness (KDE PowerDevil D-Bus, /sys/class/backlight, ddcutil DDC/CI)."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from desklink.backends.base import DdcMonitorCaps, MonitorInfo

log = logging.getLogger("desklink.linux.display")


class LinuxDisplay:
    def __init__(self) -> None:
        self._busctl = shutil.which("busctl")
        self._ddcutil = shutil.which("ddcutil")
        self._env = os.environ.copy()
        uid = os.getuid()
        self._env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        self._env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        self._kde_max: Optional[int] = None

    def _kde_call_int(self, method: str) -> Optional[int]:
        if not self._busctl:
            return None
        try:
            res = subprocess.run(
                [
                    self._busctl, "--user", "call",
                    "org.kde.Solid.PowerManagement",
                    "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
                    "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
                    method,
                ],
                capture_output=True, text=True, timeout=2, env=self._env, check=False,
            )
            m = re.search(r"\bi\s+(\d+)", res.stdout)
            return int(m.group(1)) if m else None
        except Exception:
            return None

    def list_monitors(self) -> list[MonitorInfo]:
        mons: list[MonitorInfo] = []
        # 1) KDE PowerDevil internal brightness (works on Wayland!)
        kde_max = self._kde_call_int("brightnessMax")
        if kde_max and kde_max > 0:
            self._kde_max = kde_max
            mons.append(MonitorInfo(index=0, name="Ekran laptopa", method="kde", is_internal=True))
        else:
            # 2) Fallback: /sys/class/backlight/*
            bl_root = Path("/sys/class/backlight")
            if bl_root.exists():
                for idx, bl in enumerate(sorted(bl_root.iterdir())):
                    if (bl / "brightness").exists() and (bl / "max_brightness").exists():
                        mons.append(MonitorInfo(index=idx, name=bl.name[:24], method=f"sysfs:{bl.name}", is_internal=True))
                        break

        # 3) External DDC/CI monitors via ddcutil
        if self._ddcutil:
            try:
                res = subprocess.run(
                    [self._ddcutil, "detect", "--brief"],
                    capture_output=True, text=True, timeout=4, check=False,
                )
                cur_disp = None
                for line in res.stdout.splitlines():
                    m_d = re.match(r"Display\s+(\d+)", line.strip())
                    if m_d:
                        cur_disp = int(m_d.group(1))
                    elif cur_disp is not None and "Monitor:" in line:
                        name = line.split("Monitor:", 1)[1].strip() or f"Monitor {cur_disp}"
                        mons.append(MonitorInfo(index=cur_disp, name=name[:24], method="ddcutil", is_internal=False))
                        cur_disp = None
            except Exception:
                pass
        return mons

    def get_brightness(self, mon: MonitorInfo) -> Optional[int]:
        if mon.method == "kde":
            cur = self._kde_call_int("brightness")
            mx = self._kde_max or self._kde_call_int("brightnessMax") or 10000
            if cur is not None and mx > 0:
                return max(0, min(100, round(cur * 100 / mx)))
            return None
        if mon.method.startswith("sysfs:"):
            bl = Path("/sys/class/backlight") / mon.method.split(":", 1)[1]
            try:
                cur = int((bl / "brightness").read_text().strip())
                mx = int((bl / "max_brightness").read_text().strip())
                return max(0, min(100, round(cur * 100 / max(1, mx))))
            except Exception:
                return None
        if mon.method == "ddcutil" and self._ddcutil:
            try:
                res = subprocess.run(
                    [self._ddcutil, "--display", str(mon.index), "getvcp", "10", "--brief"],
                    capture_output=True, text=True, timeout=4, check=False,
                )
                # VCP 10 C 65 100
                m = re.search(r"VCP\s+10\s+\w+\s+(\d+)\s+(\d+)", res.stdout)
                if m:
                    cur, mx = int(m.group(1)), max(1, int(m.group(2)))
                    return max(0, min(100, round(cur * 100 / mx)))
            except Exception:
                return None
        return None

    def set_brightness(self, mon: MonitorInfo, pct: int) -> bool:
        pct = max(0, min(100, int(round(float(pct)))))
        if mon.method == "kde" and self._busctl:
            mx = self._kde_max or self._kde_call_int("brightnessMax") or 10000
            raw = round(pct * mx / 100)
            try:
                subprocess.run(
                    [
                        self._busctl, "--user", "call",
                        "org.kde.Solid.PowerManagement",
                        "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
                        "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
                        "setBrightness", "i", str(raw),
                    ],
                    capture_output=True, timeout=2, env=self._env, check=False,
                )
                return True
            except Exception:
                return False
        if mon.method.startswith("sysfs:"):
            bl = Path("/sys/class/backlight") / mon.method.split(":", 1)[1]
            try:
                mx = int((bl / "max_brightness").read_text().strip())
                (bl / "brightness").write_text(str(round(pct * mx / 100)), encoding="utf-8")
                return True
            except Exception:
                return False
        if mon.method == "ddcutil" and self._ddcutil:
            try:
                res = subprocess.run(
                    [self._ddcutil, "--display", str(mon.index), "setvcp", "10", str(pct)],
                    capture_output=True, timeout=4, check=False,
                )
                return res.returncode == 0
            except Exception:
                return False
        return False

    def ddc_probe_monitors(self) -> list[DdcMonitorCaps]:
        if not self._ddcutil:
            return []
        found: list[DdcMonitorCaps] = []
        for m in self.list_monitors():
            if m.method != "ddcutil":
                continue
            vals: dict[int, tuple[int, int]] = {}
            caps: dict[int, list[int]] = {}
            for code in (0x10, 0x12):
                try:
                    res = subprocess.run(
                        [self._ddcutil, "--display", str(m.index), "getvcp", f"{code:02x}", "--brief"],
                        capture_output=True, text=True, timeout=3, check=False,
                    )
                    mt = re.search(r"VCP\s+[0-9A-Fa-f]+\s+\w+\s+(\d+)\s+(\d+)", res.stdout)
                    if mt:
                        caps[code] = []
                        vals[code] = (int(mt.group(1)), int(mt.group(2)) or 100)
                except Exception:
                    pass
            if caps:
                found.append(DdcMonitorCaps(index=m.index, name=m.name, vcp_caps=caps, values=vals))
        return found

    def ddc_set_vcp(self, mon_index: int, code: int, value: int) -> bool:
        if not self._ddcutil:
            return False
        try:
            res = subprocess.run(
                [self._ddcutil, "--display", str(mon_index), "setvcp", f"{code:02x}", str(int(value))],
                capture_output=True, timeout=4, check=False,
            )
            return res.returncode == 0
        except Exception:
            return False

    def set_ext_contrast(self, pct: int) -> bool:
        for m in self.list_monitors():
            if m.method == "ddcutil":
                return self.ddc_set_vcp(m.index, 0x12, max(0, min(100, int(round(float(pct))))))
        return False
