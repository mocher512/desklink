"""Linux display brightness (KDE PowerDevil D-Bus, /sys/class/backlight, ddcutil DDC/CI)."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

from desklink.backends.base import DdcMonitorCaps, MonitorInfo
from desklink.config import clean_subprocess_env

log = logging.getLogger("desklink.linux.display")


class LinuxDisplay:
    def __init__(self) -> None:
        self._busctl = shutil.which("busctl")
        self._ddcutil = shutil.which("ddcutil")
        self._env = clean_subprocess_env()
        self._ddc_lock = threading.Lock()
        self._kde_max: Optional[int] = None
        self._ddc_bus: dict[int, int] = {}
        self._mon_cache: list[MonitorInfo] = []
        self._mon_cache_ts: float = 0.0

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

    def list_monitors(self, force_refresh: bool = False) -> list[MonitorInfo]:
        import time as _time
        now = _time.monotonic()
        if not force_refresh and self._mon_cache and (now - self._mon_cache_ts) < 120.0:
            return list(self._mon_cache)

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
                with self._ddc_lock:
                    res = subprocess.run(
                        [self._ddcutil, "--syslog=never", "--disable-dynamic-sleep", "detect", "--brief"],
                        capture_output=True, text=True, timeout=4, env=self._env, check=False,
                    )
                cur_disp = None
                cur_bus = None
                for line in res.stdout.splitlines():
                    s = line.strip()
                    m_d = re.match(r"Display\s+(\d+)", s)
                    if m_d:
                        cur_disp = int(m_d.group(1))
                        cur_bus = None
                    elif cur_disp is not None and "I2C bus:" in s:
                        m_b = re.search(r"/dev/i2c-(\d+)", s)
                        if m_b:
                            cur_bus = int(m_b.group(1))
                    elif cur_disp is not None and "Monitor:" in s:
                        name = s.split("Monitor:", 1)[1].strip() or f"Monitor {cur_disp}"
                        if cur_bus is not None:
                            self._ddc_bus[cur_disp] = cur_bus
                        mons.append(MonitorInfo(index=cur_disp, name=name[:24], method="ddcutil", is_internal=False))
                        cur_disp = None
                        cur_bus = None
            except Exception:
                pass
        if mons:
            self._mon_cache = list(mons)
            self._mon_cache_ts = now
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
                bus = self._ddc_bus.get(mon.index)
                target_args = ["--bus", str(bus)] if bus is not None else ["--display", str(mon.index)]
                with self._ddc_lock:
                    res = subprocess.run(
                        [self._ddcutil, "--syslog=never", "--disable-dynamic-sleep", *target_args, "getvcp", "10", "--brief"],
                        capture_output=True, text=True, timeout=4, env=self._env, check=False,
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
                res = subprocess.run(
                    [
                        self._busctl, "--user", "call",
                        "org.kde.Solid.PowerManagement",
                        "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
                        "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
                        "setBrightness", "i", str(raw),
                    ],
                    capture_output=True, timeout=2, env=self._env, check=False,
                )
                return res.returncode == 0
            except Exception:
                return False
        if mon.method.startswith("sysfs:"):
            bl_name = mon.method.split(":", 1)[1]
            bl = Path("/sys/class/backlight") / bl_name
            try:
                mx = int((bl / "max_brightness").read_text().strip())
                raw = round(pct * mx / 100)
                try:
                    (bl / "brightness").write_text(str(raw), encoding="utf-8")
                    return True
                except PermissionError:
                    if self._busctl:
                        res = subprocess.run(
                            [
                                self._busctl, "call",
                                "org.freedesktop.login1",
                                "/org/freedesktop/login1/session/auto",
                                "org.freedesktop.login1.Session",
                                "SetBrightness", "ssu", "backlight", bl_name, str(raw),
                            ],
                            capture_output=True, timeout=2, env=self._env, check=False,
                        )
                        return res.returncode == 0
                    return False
            except Exception:
                return False
        if mon.method == "ddcutil" and self._ddcutil:
            try:
                bus = self._ddc_bus.get(mon.index)
                target_args = ["--bus", str(bus)] if bus is not None else ["--display", str(mon.index)]
                with self._ddc_lock:
                    res = subprocess.run(
                        [self._ddcutil, "--syslog=never", "--disable-dynamic-sleep", *target_args, "--noverify", "--sleep-multiplier", ".1", "setvcp", "10", str(pct)],
                        capture_output=True, timeout=4, env=self._env, check=False,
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
            caps_str = ""

            # 1) Parse full capabilities from `ddcutil --display N capabilities`
            try:
                bus = self._ddc_bus.get(m.index)
                target_args = ["--bus", str(bus)] if bus is not None else ["--display", str(m.index)]
                cres = subprocess.run(
                    [self._ddcutil, "--syslog=never", "--disable-dynamic-sleep", *target_args, "capabilities"],
                    capture_output=True, text=True, timeout=8, check=False,
                )
                caps_str = cres.stdout or ""
                cur_feat: Optional[int] = None
                in_vals = False
                for line in caps_str.splitlines():
                    mf = re.match(r"^\s*Feature:\s*([0-9A-Fa-f]{2})\b", line)
                    if mf:
                        cur_feat = int(mf.group(1), 16)
                        caps.setdefault(cur_feat, [])
                        in_vals = False
                        continue
                    if cur_feat is not None:
                        if re.match(r"^\s*Values", line):
                            in_vals = True
                            continue
                        if in_vals:
                            mv = re.match(r"^\s*([0-9A-Fa-f]{2})\s*:", line)
                            if mv:
                                v = int(mv.group(1), 16)
                                if v not in caps[cur_feat]:
                                    caps[cur_feat].append(v)
                            elif line.strip() and not line.startswith("      "):
                                in_vals = False
            except Exception:
                pass

            # 2) Query live values for all supported UI VCP features
            target_codes = (0x10, 0x12, 0x14, 0x15, 0x16, 0x18, 0x1A, 0x60, 0x62, 0x8D, 0xD6, 0xDC)
            probe_codes = [c for c in target_codes if (not caps or c in caps)]
            for code in probe_codes:
                try:
                    res = subprocess.run(
                        [self._ddcutil, "--syslog=never", "--disable-dynamic-sleep", *target_args, "getvcp", f"{code:02x}", "--brief"],
                        capture_output=True, text=True, timeout=3, check=False,
                    )
                    out = res.stdout or ""
                    # Continuous: VCP 10 C 65 100
                    mc = re.search(r"VCP\s+[0-9A-Fa-f]+\s+C\s+(\d+)\s+(\d+)", out)
                    if mc:
                        caps.setdefault(code, [])
                        vals[code] = (int(mc.group(1)), int(mc.group(2)) or 100)
                        continue
                    # Simple Non-Continuous: VCP 14 SNC x05
                    ms = re.search(r"VCP\s+[0-9A-Fa-f]+\s+SNC\s+x([0-9A-Fa-f]+)", out)
                    if ms:
                        caps.setdefault(code, [])
                        vals[code] = (int(ms.group(1), 16), 255)
                except Exception:
                    pass
            if caps:
                found.append(DdcMonitorCaps(index=m.index, name=m.name, caps_str=caps_str, vcp_caps=caps, values=vals))
        return found

    def ddc_set_vcp(self, mon_index: int, code: int, value: int) -> bool:
        if not self._ddcutil:
            return False
        try:
            bus = self._ddc_bus.get(mon_index)
            target_args = ["--bus", str(bus)] if bus is not None else ["--display", str(mon_index)]
            val_arg = f"0x{int(value):02x}" if code in (0x14, 0x15, 0x60, 0x8D, 0xD6, 0xDC) else str(int(value))
            res = subprocess.run(
                [self._ddcutil, "--syslog=never", "--disable-dynamic-sleep", *target_args, "setvcp", f"{code:02x}", val_arg],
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
