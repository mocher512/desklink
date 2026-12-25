"""Lazy, zero-overhead in-process LibreHardwareMonitorLib.dll bridge via pythonnet (.NET 4.7.2)."""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from desklink.config import get_app_dir, get_vendor_dir

log = logging.getLogger("desklink.win.lhm")


def is_windows_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_lhm_dll() -> Optional[Path]:
    candidates = [
        get_vendor_dir() / "lhm" / "LibreHardwareMonitorLib.dll",
        get_app_dir() / "vendor" / "lhm" / "LibreHardwareMonitorLib.dll",
        get_app_dir() / "LibreHardwareMonitorLib.dll",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


class LhmBridge:
    """Strictly lazy wrapper around LibreHardwareMonitorLib.dll.

    When no hardware sensors are enabled, pythonnet and .NET are NEVER loaded (0 MB RAM, 0% CPU).
    When enabled, only the exact requested hardware subsystems (CPU/GPU/MB/Storage/Battery) are opened.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._computer: Any = None
        self._active_groups: set[str] = set()
        self._clr_loaded = False
        self._dll_loaded = False
        self._last_error: str = ""

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def is_open(self) -> bool:
        return self._computer is not None

    def _ensure_dll(self) -> bool:
        if self._dll_loaded:
            return True
        dll = find_lhm_dll()
        if dll is None:
            self._last_error = "Brak pliku vendor/lhm/LibreHardwareMonitorLib.dll"
            return False
        try:
            if not self._clr_loaded:
                import pythonnet

                # Use built-in Windows .NET Framework 4.7.2 (no extra .NET Desktop Runtime required)
                try:
                    pythonnet.load("netfx")
                except Exception:
                    pass
                self._clr_loaded = True
            import clr  # type: ignore

            dll_dir = str(dll.parent)
            if dll_dir not in sys.path:
                sys.path.insert(0, dll_dir)
            clr.AddReference(str(dll))
            self._dll_loaded = True
            self._last_error = ""
            log.info("Loaded LibreHardwareMonitorLib.dll from %s (admin=%s)", dll, is_windows_admin())
            return True
        except Exception as ex:
            self._last_error = f"Błąd ładowania LHM DLL: {ex}"
            log.warning("%s", self._last_error)
            return False

    def configure(self, groups: set[str]) -> bool:
        """Open/reconfigure LHM with only the requested groups, or close completely if empty."""
        clean = set(groups)
        with self._lock:
            if not clean:
                self._close_locked()
                return True
            if self._computer is not None and clean == self._active_groups:
                return True
            self._close_locked()
            if not self._ensure_dll():
                return False
            try:
                from LibreHardwareMonitor import Hardware  # type: ignore

                comp = Hardware.Computer()
                comp.IsCpuEnabled = "cpu" in clean
                comp.IsGpuEnabled = "gpu" in clean
                comp.IsMotherboardEnabled = "motherboard" in clean
                comp.IsControllerEnabled = "motherboard" in clean
                comp.IsStorageEnabled = "storage" in clean
                comp.IsBatteryEnabled = "battery" in clean
                comp.IsMemoryEnabled = False
                comp.IsNetworkEnabled = False
                comp.Open()
                self._computer = comp
                self._active_groups = clean
                log.info("LHM Computer opened for groups: %s", sorted(clean))
                return True
            except Exception as ex:
                self._last_error = f"LHM Computer.Open() failed: {ex}"
                log.warning("%s", self._last_error)
                self._computer = None
                self._active_groups = set()
                return False

    def _close_locked(self) -> None:
        if self._computer is not None:
            try:
                self._computer.Close()
            except Exception:
                pass
            self._computer = None
            self._active_groups = set()
            log.info("LHM Computer closed")

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def read(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "cpu_temp": None,
            "gpu_temp": None,
            "gpu_vram": None,
            "gpu_freq": None,
            "gpu_power": None,
            "mb_temp": None,
            "disk_temp": None,
            "fan_rpm": None,
            "cpu_power": None,
            "cpu_freq": None,
            "battery_power": None,
        }
        with self._lock:
            if self._computer is None:
                return out
            vram_used: Optional[float] = None
            vram_total: Optional[float] = None
            try:
                for hw in self._computer.Hardware:
                    hw.Update()
                    hw_type = str(hw.HardwareType).lower()
                    self._collect_hardware(hw, hw_type, out, vram_box := [vram_used, vram_total])
                    vram_used, vram_total = vram_box[0], vram_box[1]
                    for sub in hw.SubHardware:
                        sub.Update()
                        self._collect_hardware(sub, hw_type, out, vram_box)
                        vram_used, vram_total = vram_box[0], vram_box[1]
            except Exception as ex:
                log.debug("LHM read error: %s", ex)

            if out["gpu_vram"] is None and vram_used is not None and vram_total and vram_total > 0:
                out["gpu_vram"] = round(min(100.0, (vram_used / vram_total) * 100.0), 1)
            return out

    def _collect_hardware(self, hw: Any, hw_type: str, out: dict[str, Any], vram_box: list[Optional[float]]) -> None:
        is_cpu = "cpu" in hw_type
        is_gpu = "gpu" in hw_type
        is_mb = "motherboard" in hw_type or "superio" in hw_type or "embeddedcontroller" in hw_type
        is_storage = "storage" in hw_type
        is_battery = "battery" in hw_type

        for sensor in hw.Sensors:
            val_obj = sensor.Value
            if val_obj is None:
                continue
            try:
                val = float(val_obj)
            except Exception:
                continue
            if val != val:  # NaN
                continue
            stype = str(sensor.SensorType).lower()
            name = str(sensor.Name or "").lower()

            if stype == "temperature" and val > 0:
                if is_cpu and out["cpu_temp"] is None and any(k in name for k in ("package", "tctl", "tdie", "average", "core")):
                    out["cpu_temp"] = round(val, 1)
                elif is_gpu and out["gpu_temp"] is None and any(k in name for k in ("core", "hot spot", "gpu", "temperature")):
                    out["gpu_temp"] = round(val, 1)
                elif is_storage and "temp" in name and not any(b in name for b in ("warn", "crit", "limit", "max")) and val < 95.0:
                    out["disk_temp"] = round(max(out["disk_temp"] or 0.0, val), 1)
                elif is_mb and any(k in name for k in ("system", "motherboard", "mainboard", "pch", "vrm")):
                    if out["mb_temp"] is None or name == "system":
                        out["mb_temp"] = round(val, 1)
            elif stype == "fan" and val > 0 and out["fan_rpm"] is None:
                out["fan_rpm"] = round(val)
            elif stype == "power" and val >= 0:
                if is_cpu and out["cpu_power"] is None and any(k in name for k in ("package", "ppt", "total")):
                    out["cpu_power"] = round(val, 1)
                elif is_gpu and out["gpu_power"] is None and any(k in name for k in ("package", "power", "total", "board")):
                    out["gpu_power"] = round(val, 1)
                elif is_battery and val > 0 and any(k in name for k in ("charge", "discharge", "rate")):
                    out["battery_power"] = round(val, 1)
            elif stype == "clock":
                if is_cpu and "core" in name and "effective" not in name and val > 100:
                    out["cpu_freq"] = max(out["cpu_freq"] or 0.0, round(val / 1000.0, 2))
                elif is_gpu and out["gpu_freq"] is None and "core" in name and val > 50:
                    out["gpu_freq"] = round(val / 1000.0, 2)
            elif stype == "load" and is_gpu and out["gpu_vram"] is None:
                if name in ("gpu memory", "vram", "gpu memory load", "d3d dedicated memory"):
                    out["gpu_vram"] = round(val, 1)
            elif stype == "smalldata" and is_gpu:
                if name == "gpu memory used" and vram_box[0] is None:
                    vram_box[0] = val
                elif name == "gpu memory total" and vram_box[1] is None and val > 0:
                    vram_box[1] = val

    def probe_once(self) -> dict[str, Any]:
        """Temporarily open all hardware groups, read once, and restore previous state."""
        prev_groups = set(self._active_groups)
        was_open = self.is_open
        ok = self.configure({"cpu", "gpu", "motherboard", "storage", "battery"})
        data = self.read() if ok else {}
        if was_open:
            self.configure(prev_groups)
        else:
            self.close()
        return data
