"""Windows platform backend implementation."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import psutil

from desklink.backends.base import AudioState, DdcMonitorCaps, MonitorInfo, NotificationRequest, PlatformBackend, SensorProbeItem
from desklink.backends.windows import display as win_display
from desklink.backends.windows import input as win_input
from desklink.backends.windows.audio import WindowsAudio
from desklink.backends.windows.lhm_bridge import LhmBridge, find_lhm_dll, is_windows_admin
from desklink.backends.windows.notify import close_windows_toast, play_windows_sound, show_windows_toast
from desklink.config import get_app_dir
from desklink.sensors import SENSOR_CATALOG, get_required_hw_groups

log = logging.getLogger("desklink.win")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _PDH_FMT_COUNTERVALUE)]


class _PdhGpuMonitor:
    def __init__(self) -> None:
        self._pdh = None
        self._query = ctypes.c_void_p()
        self._counter = ctypes.c_void_p()
        self._ok = False
        try:
            self._pdh = ctypes.windll.pdh
            if self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)) == 0:
                if self._pdh.PdhAddEnglishCounterW(
                    self._query, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(self._counter)
                ) == 0:
                    self._pdh.PdhCollectQueryData(self._query)
                    self._ok = True
        except Exception as ex:
            log.warning("GPU PDH init failed: %s", ex)

    def read(self) -> float:
        if not self._ok:
            return 0.0
        try:
            self._pdh.PdhCollectQueryData(self._query)
            buf_size = wt.DWORD(0)
            item_count = wt.DWORD(0)
            self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, 0x00000200, ctypes.byref(buf_size), ctypes.byref(item_count), None
            )
            if buf_size.value == 0:
                return 0.0
            buf = ctypes.create_string_buffer(buf_size.value)
            if self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, 0x00000200, ctypes.byref(buf_size), ctypes.byref(item_count), buf
            ) != 0:
                return 0.0
            items = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
            eng_sums: dict[str, float] = {}
            for i in range(item_count.value):
                name = items[i].szName or ""
                val = items[i].FmtValue.doubleValue
                if val <= 0:
                    continue
                m = re.search(r"engtype_([^)]+)", name)
                etype = m.group(1) if m else "other"
                eng_sums[etype] = eng_sums.get(etype, 0.0) + val
            return round(min(100.0, max(eng_sums.values(), default=0.0)), 1)
        except Exception:
            return 0.0


class WindowsBackend(PlatformBackend):
    platform_name = "windows"

    def __init__(self, cfg: dict) -> None:
        super().__init__(cfg)
        self._mutex_handle = None
        self._stop_event = threading.Event()
        self._audio = WindowsAudio(cfg)
        self._gpu_mon = _PdhGpuMonitor()
        self._lhm = LhmBridge()

        # Enable Per-Monitor DPI Awareness V2
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    def ensure_single_instance(self) -> bool:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._mutex_handle = kernel32.CreateMutexW(None, False, "Local\\DeskLinkSingleInstanceMutex")
        return ctypes.get_last_error() != 183

    def release_single_instance(self) -> None:
        if self._mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None

    def start_background_monitors(self, on_display_power, on_suspend, on_fn_brightness) -> None:
        win_display.start_display_power_monitor(self._stop_event, on_display_power, on_suspend)
        win_display.start_fn_key_watcher(self._stop_event, on_fn_brightness)

    def stop(self) -> None:
        self._stop_event.set()
        self._audio.stop_keepalive()
        self._lhm.close()
        self.release_single_instance()

    # --- Telemetry ---
    def configure_hardware_sensors(self, enabled_sensors: dict[str, bool]) -> None:
        groups = get_required_hw_groups(enabled_sensors)
        self._lhm.configure(groups)

    def read_basic_telemetry(self) -> dict[str, Any]:
        return {
            "cpu": round(psutil.cpu_percent(interval=None), 1),
            "ram": round(psutil.virtual_memory().percent, 1),
            "gpu": self._gpu_mon.read(),
        }

    def _read_wmi_battery_watts(self) -> Optional[float]:
        if psutil.sensors_battery() is None:
            return None
        com_init = False
        try:
            from comtypes import CoInitialize, CoUninitialize
            import win32com.client

            CoInitialize()
            com_init = True
            wmi_obj = win32com.client.GetObject(r"winmgmts:\\.\root\wmi")
            for b in wmi_obj.ExecQuery("SELECT ChargeRate, DischargeRate FROM BatteryStatus"):
                mw = max(int(b.ChargeRate or 0), int(b.DischargeRate or 0))
                if mw > 0:
                    return round(mw / 1000.0, 1)
        except Exception:
            pass
        finally:
            if com_init:
                try:
                    from comtypes import CoUninitialize
                    CoUninitialize()
                except Exception:
                    pass
        return None

    def read_hardware_telemetry(self, enabled_sensors: dict[str, bool]) -> dict[str, Any]:
        groups = get_required_hw_groups(enabled_sensors)
        if not groups:
            return {}
        if not self._lhm.is_open:
            self._lhm.configure(groups)
        raw = self._lhm.read()
        out: dict[str, Any] = {}
        for k in ("cpu_temp", "gpu_temp", "gpu_vram", "gpu_freq", "gpu_power", "mb_temp", "disk_temp", "fan_rpm", "cpu_power", "cpu_freq"):
            if raw.get(k) is not None:
                out[k] = raw[k]
        if enabled_sensors.get("power_w", False):
            bat_w = raw.get("battery_power") or self._read_wmi_battery_watts()
            if bat_w is not None and bat_w > 0:
                out["power_w"] = bat_w
            elif out.get("cpu_power") is not None or out.get("gpu_power") is not None:
                out["power_w"] = round((out.get("cpu_power") or 0.0) + (out.get("gpu_power") or 0.0), 1)
        return out

    def probe_all_sensors(self, include_hardware: bool = True) -> dict[str, SensorProbeItem]:
        results: dict[str, SensorProbeItem] = {}
        basic = self.read_basic_telemetry()
        bat = psutil.sensors_battery()
        f = psutil.cpu_freq()
        c_pct = round(psutil.disk_usage("C:\\").percent, 1)
        basic_vals: dict[str, Any] = {
            "cpu": basic["cpu"],
            "cpu_freq": round(f.current / 1000.0, 2) if f and f.current else None,
            "ram": basic["ram"],
            "gpu": basic["gpu"],
            "active_window": self.get_active_window(),
            "uptime": round((time.time() - psutil.boot_time()) / 3600.0, 1),
            "monitors": max(1, len(self.list_monitors())),
            "battery": round(bat.percent) if bat is not None else None,
            "disk_c": c_pct,
            "disk_all": f"C:{round(c_pct)}%",
            "disk_speed": 0.0,
            "net_down": 0.0,
            "net_up": 0.0,
            "wifi_speed": 0,
            "ip": "LAN",
        }
        hw_vals: dict[str, Any] = {}
        lhm_dll = find_lhm_dll()
        admin = is_windows_admin()
        if include_hardware and lhm_dll is not None:
            hw_vals = self._lhm.probe_once()
            bat_w = hw_vals.get("battery_power") or self._read_wmi_battery_watts()
            if bat_w:
                hw_vals["power_w"] = bat_w
            elif hw_vals.get("cpu_power") is not None or hw_vals.get("gpu_power") is not None:
                hw_vals["power_w"] = round((hw_vals.get("cpu_power") or 0.0) + (hw_vals.get("gpu_power") or 0.0), 1)

        for spec in SENSOR_CATALOG:
            if not spec.requires_hardware_backend:
                v = basic_vals.get(spec.id)
                results[spec.id] = SensorProbeItem(
                    sensor_id=spec.id,
                    available=(v is not None),
                    value=v,
                    unit=spec.unit,
                    source="os",
                    requires_hardware_backend=False,
                    reason="" if v is not None else "Brak baterii / niedostępny",
                )
            else:
                v = hw_vals.get(spec.id)
                reason = ""
                if v is None:
                    if not include_hardware:
                        reason = "Nie skanowano (LHM)"
                    elif lhm_dll is None:
                        reason = "Brak LibreHardwareMonitorLib.dll"
                    elif not admin:
                        reason = "Wymaga uruchomienia jako Administrator"
                    else:
                        reason = "Brak czujnika na tym sprzęcie"
                results[spec.id] = SensorProbeItem(
                    sensor_id=spec.id,
                    available=(v is not None),
                    value=v,
                    unit=spec.unit,
                    source="lhm",
                    requires_hardware_backend=True,
                    reason=reason,
                )
        return results

    def get_active_window(self) -> str:
        try:
            import win32gui

            hwnd = win32gui.GetForegroundWindow()
            title = win32gui.GetWindowText(hwnd) if hwnd else ""
            return (title.strip()[:250]) or "Pulpit"
        except Exception:
            return "Nieznane"

    # --- Audio & Media ---
    def get_audio_state(self) -> AudioState:
        return self._audio.get_state()

    def set_volume(self, pct: int) -> None:
        self._audio.set_volume(pct)

    def set_mute(self, mute: bool) -> None:
        self._audio.set_mute(mute)

    def send_media_key(self, action: str) -> None:
        win_input.send_media_key(action)

    def start_audio_keepalive(self) -> None:
        self._audio.start_keepalive()

    def stop_audio_keepalive(self) -> None:
        self._audio.stop_keepalive()

    # --- Display & DDC/CI ---
    def list_monitors(self) -> list[MonitorInfo]:
        return win_display.list_monitors()

    def get_monitor_brightness(self, mon: MonitorInfo) -> Optional[int]:
        return win_display.get_monitor_brightness(mon)

    def set_monitor_brightness(self, mon: MonitorInfo, pct: int) -> bool:
        return win_display.set_monitor_brightness(mon, pct)

    def ddc_probe_monitors(self) -> list[DdcMonitorCaps]:
        return win_display.ddc_probe_monitors()

    def ddc_set_vcp(self, mon_index: int, code: int, value: int) -> bool:
        return win_display.ddc_set_vcp(mon_index, code, value)

    def set_ext_contrast(self, pct: int) -> bool:
        return win_display.set_ext_contrast(pct)

    # --- Input ---
    def mouse_move(self, dx: int, dy: int) -> None:
        win_input.mouse_move(dx, dy)

    def mouse_click(self, btn: str = "left", double: bool = False) -> None:
        win_input.mouse_click(btn, double)

    def mouse_button(self, btn: str, down: bool) -> None:
        win_input.mouse_button(btn, down)

    def mouse_scroll(self, delta: int) -> None:
        win_input.mouse_scroll(delta)

    def type_text(self, text: str) -> None:
        win_input.type_text(text)

    def press_special_key(self, name: str) -> None:
        win_input.press_special_key(name)

    # --- Power & Autostart ---
    def apply_keep_awake(self, enabled: bool) -> None:
        try:
            if enabled:
                res = ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
                )
                if not res:
                    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            else:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        except Exception as ex:
            log.warning("SetThreadExecutionState error: %s", ex)

    def screen_off(self) -> None:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED)
        res = ctypes.c_ulong(0)
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF, 0x0112, 0xF170, 2, 0x0002, 500, ctypes.byref(res)
        )

    def lock_screen(self) -> None:
        ctypes.windll.user32.LockWorkStation()

    def can_hibernate(self) -> bool:
        try:
            return bool(ctypes.windll.powrprof.IsPwrHibernateAllowed())
        except Exception:
            return True

    def suspend(self, hibernate: bool = False) -> None:
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if hibernate:
            if not self.can_hibernate():
                log.warning("Hibernate requested but not allowed on this Windows host")
                return
            subprocess.Popen(["shutdown", "/h"], creationflags=no_win)
        else:
            try:
                ctypes.windll.powrprof.SetSuspendState(False, False, False)
            except Exception as ex:
                log.warning("SetSuspendState failed: %s", ex)

    def restart_os(self) -> None:
        subprocess.Popen(["shutdown", "/r", "/t", "2"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))

    def shutdown_os(self) -> None:
        subprocess.Popen(["shutdown", "/s", "/t", "2"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))

    def _startup_lnk(self) -> Path:
        return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "DeskLink.lnk"

    def get_autostart_enabled(self) -> bool:
        return self._startup_lnk().exists()

    def set_autostart_enabled(self, enabled: bool) -> bool:
        lnk = self._startup_lnk()
        try:
            if enabled:
                target = str(Path(sys.executable))
                args = "" if getattr(sys, "frozen", False) else "-m desklink"
                ps = (
                    f"$ws = New-Object -ComObject WScript.Shell; "
                    f"$s = $ws.CreateShortcut('{lnk}'); "
                    f"$s.TargetPath = '{target}'; "
                    f"$s.Arguments = '{args}'; "
                    f"$s.WorkingDirectory = '{get_app_dir()}'; "
                    f"$s.Description = 'DeskLink Tray & Home Assistant Agent'; "
                    f"$s.Save()"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    check=False,
                )
            elif lnk.exists():
                lnk.unlink()
            return True
        except Exception as ex:
            log.error("Autostart error: %s", ex)
            return False

    # --- Notifications ---
    def show_notification(self, req: NotificationRequest) -> bool:
        return show_windows_toast(req)

    def close_notification(self, tag: str) -> bool:
        return close_windows_toast(tag)

    def play_sound(self, sound: str) -> bool:
        return play_windows_sound(sound)
