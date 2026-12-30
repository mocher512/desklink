"""Linux platform backend implementation (100% native kernel telemetry + Wayland/X11)."""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows test runner
    fcntl = None  # type: ignore
import asyncio
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

import psutil

from desklink.backends.base import (
    AudioState,
    DdcMonitorCaps,
    MonitorInfo,
    NotificationRequest,
    PlatformBackend,
    SensorProbeItem,
)
from desklink.backends.linux.audio import LinuxAudio
from desklink.backends.linux.display import LinuxDisplay
from desklink.backends.linux.input import LinuxInput
from desklink.backends.linux.notify import close_linux_notification, play_linux_sound, show_linux_notification
from desklink.backends.linux.telemetry import (
    RaplReader,
    read_battery_power,
    read_drm_gpu,
    read_hwmon,
    read_nvidia_smi,
)
from desklink.config import get_app_dir
from desklink.sensors import SENSOR_CATALOG, get_required_hw_groups

log = logging.getLogger("desklink.linux")


class LinuxBackend(PlatformBackend):
    platform_name = "linux"

    def __init__(self, cfg: dict) -> None:
        super().__init__(cfg)
        self._lock_fd = None
        self._inhibit_proc: Optional[subprocess.Popen] = None
        self._dbus_inhibit_stop: Optional[threading.Event] = None
        self._dbus_inhibit_thread: Optional[threading.Thread] = None
        self._rapl = RaplReader()
        self._audio = LinuxAudio()
        self._display = LinuxDisplay()
        self._input = LinuxInput()
        self._hw_groups: set[str] = set()

    def ensure_single_instance(self) -> bool:
        lock_path = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "desklink.lock"
        try:
            fd = open(lock_path, "w", encoding="utf-8")
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd.write(str(os.getpid()))
            fd.flush()
            self._lock_fd = fd
            return True
        except Exception:
            return False

    def release_single_instance(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_UN)
                self._lock_fd.close()
            except Exception:
                pass
            self._lock_fd = None

    def stop(self) -> None:
        self.apply_keep_awake(False)
        self.release_single_instance()

    # --- Telemetry ---
    def configure_hardware_sensors(self, enabled_sensors: dict[str, bool]) -> None:
        self._hw_groups = get_required_hw_groups(enabled_sensors)

    def read_basic_telemetry(self) -> dict[str, Any]:
        drm = read_drm_gpu()
        gpu = drm.get("gpu")
        if gpu is None:
            gpu = 0.0
        return {
            "cpu": round(psutil.cpu_percent(interval=None), 1),
            "ram": round(psutil.virtual_memory().percent, 1),
            "gpu": gpu,
        }

    def read_hardware_telemetry(self, enabled_sensors: dict[str, bool]) -> dict[str, Any]:
        groups = get_required_hw_groups(enabled_sensors)
        if not groups:
            return {}
        out: dict[str, Any] = {}
        hw = read_hwmon(groups)
        for k, v in hw.items():
            if v is not None:
                out[k] = v

        if "gpu" in groups:
            drm = read_drm_gpu()
            for k in ("gpu_vram", "gpu_freq"):
                if drm.get(k) is not None:
                    out[k] = drm[k]
            if out.get("gpu_temp") is None and out.get("gpu_vram") is None:
                nv = read_nvidia_smi()
                for k, v in nv.items():
                    if v is not None and out.get(k) is None:
                        out[k] = v

        rapl_cpu = None
        rapl_psys = None
        if "cpu" in groups or enabled_sensors.get("power_w", False):
            rapl = self._rapl.read_watts()
            rapl_cpu = rapl.get("cpu_power")
            rapl_psys = rapl.get("psys_power")
            if rapl_cpu is not None:
                out["cpu_power"] = rapl_cpu

        if enabled_sensors.get("power_w", False):
            bat_w = read_battery_power()
            if bat_w is not None and bat_w > 0:
                out["power_w"] = bat_w
            elif rapl_psys is not None and rapl_psys > 0:
                out["power_w"] = rapl_psys
            elif out.get("cpu_power") is not None or out.get("gpu_power") is not None:
                out["power_w"] = round((out.get("cpu_power") or 0.0) + (out.get("gpu_power") or 0.0), 1)
        return out

    def probe_all_sensors(self, include_hardware: bool = True) -> dict[str, SensorProbeItem]:
        results: dict[str, SensorProbeItem] = {}
        basic = self.read_basic_telemetry()
        bat = psutil.sensors_battery()
        f = psutil.cpu_freq()
        basic_vals: dict[str, Any] = {
            "cpu": basic["cpu"],
            "cpu_freq": round(f.current / 1000.0, 2) if f and f.current else None,
            "ram": basic["ram"],
            "gpu": basic["gpu"],
            "active_window": self.get_active_window(),
            "uptime": round((time.time() - psutil.boot_time()) / 3600.0, 1),
            "monitors": max(1, len(self.list_monitors())),
            "battery": round(bat.percent) if bat is not None else None,
            "disk_c": round(psutil.disk_usage("/").percent, 1),
            "disk_all": f"/:{round(psutil.disk_usage('/').percent)}%",
            "disk_speed": 0.0,
            "net_down": 0.0,
            "net_up": 0.0,
            "wifi_speed": 0,
            "ip": "LAN",
        }
        hw_vals: dict[str, Any] = {}
        if include_hardware:
            # Prime RAPL counter, wait briefly, then read
            self._rapl.read_watts()
            time.sleep(0.15)
            all_on = {s.id: True for s in SENSOR_CATALOG}
            hw_vals = self.read_hardware_telemetry(all_on)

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
                    reason="" if v is not None else "Niedostępny na tym sprzęcie",
                )
            else:
                v = hw_vals.get(spec.id)
                reason = ""
                if v is None:
                    if not include_hardware:
                        reason = "Nie skanowano"
                    elif spec.id in ("cpu_power", "power_w"):
                        reason = "Brak odczytu RAPL/baterii (sprawdź uprawnienia /sys/class/powercap)"
                    else:
                        reason = "Brak czujnika w hwmon/drm"
                results[spec.id] = SensorProbeItem(
                    sensor_id=spec.id,
                    available=(v is not None),
                    value=v,
                    unit=spec.unit,
                    source="sysfs",
                    requires_hardware_backend=True,
                    reason=reason,
                )
        return results

    def get_active_window(self) -> str:
        xdotool = shutil.which("xdotool")
        if xdotool and os.environ.get("DISPLAY"):
            try:
                r = subprocess.run([xdotool, "getactivewindow", "getwindowname"], capture_output=True, text=True, timeout=1, check=False)
                if r.returncode == 0 and r.stdout.strip():
                    return r.stdout.strip()[:250]
            except Exception:
                pass
        return "Pulpit"

    # --- Audio & Media ---
    def get_audio_state(self) -> AudioState:
        return self._audio.get_state()

    def set_volume(self, pct: int) -> None:
        self._audio.set_volume(pct)

    def set_mute(self, mute: bool) -> None:
        self._audio.set_mute(mute)

    def send_media_key(self, action: str) -> None:
        self._input.send_media_key(action)

    # --- Display ---
    def list_monitors(self) -> list[MonitorInfo]:
        return self._display.list_monitors()

    def get_monitor_brightness(self, mon: MonitorInfo) -> Optional[int]:
        return self._display.get_brightness(mon)

    def set_monitor_brightness(self, mon: MonitorInfo, pct: int) -> bool:
        return self._display.set_brightness(mon, pct)

    def ddc_probe_monitors(self) -> list[DdcMonitorCaps]:
        return self._display.ddc_probe_monitors()

    def ddc_set_vcp(self, mon_index: int, code: int, value: int) -> bool:
        return self._display.ddc_set_vcp(mon_index, code, value)

    def set_ext_contrast(self, pct: int) -> bool:
        return self._display.set_ext_contrast(pct)

    # --- Input ---
    def mouse_move(self, dx: int, dy: int) -> None:
        self._input.mouse_move(dx, dy)

    def mouse_click(self, btn: str = "left", double: bool = False) -> None:
        self._input.mouse_click(btn, double)

    def mouse_button(self, btn: str, down: bool) -> None:
        self._input.mouse_button(btn, down)

    def mouse_scroll(self, delta: int) -> None:
        self._input.mouse_scroll(delta)

    def type_text(self, text: str) -> None:
        self._input.type_text(text)

    def press_special_key(self, name: str) -> None:
        self._input.press_special_key(name)

    # --- Power & Autostart ---
    def _start_dbus_inhibit_thread(self) -> None:
        """Hold freedesktop PowerManagement + ScreenSaver D-Bus inhibitions (KDE PowerDevil / GNOME)."""
        if self._dbus_inhibit_thread is not None and self._dbus_inhibit_thread.is_alive():
            return
        stop_ev = threading.Event()
        self._dbus_inhibit_stop = stop_ev

        def _worker() -> None:
            async def _hold() -> None:
                from dbus_fast import BusType, Message, MessageType
                from dbus_fast.aio import MessageBus

                bus = await MessageBus(bus_type=BusType.SESSION).connect()
                cookies: list[tuple[str, str, str, int]] = []
                targets = (
                    (
                        "org.freedesktop.PowerManagement.Inhibit",
                        "/org/freedesktop/PowerManagement/Inhibit",
                        "org.freedesktop.PowerManagement.Inhibit",
                    ),
                    (
                        "org.freedesktop.ScreenSaver",
                        "/org/freedesktop/ScreenSaver",
                        "org.freedesktop.ScreenSaver",
                    ),
                )
                try:
                    for dest, path, iface in targets:
                        try:
                            reply = await bus.call(
                                Message(
                                    destination=dest,
                                    path=path,
                                    interface=iface,
                                    member="Inhibit",
                                    signature="ss",
                                    body=["DeskLink", "Blokada usypiania (Keep-Awake)"],
                                )
                            )
                            if reply.message_type == MessageType.METHOD_RETURN and reply.body:
                                cookie = int(reply.body[0])
                                cookies.append((dest, path, iface, cookie))
                                log.info("D-Bus Keep-Awake inhibit active on %s (cookie=%d)", dest, cookie)
                        except Exception as ex:
                            log.debug("D-Bus inhibit unavailable on %s: %s", dest, ex)

                    while not stop_ev.is_set():
                        await asyncio.sleep(0.4)
                finally:
                    for dest, path, iface, cookie in cookies:
                        try:
                            await bus.call(
                                Message(
                                    destination=dest,
                                    path=path,
                                    interface=iface,
                                    member="UnInhibit",
                                    signature="u",
                                    body=[cookie],
                                )
                            )
                        except Exception:
                            pass
                    try:
                        bus.disconnect()
                    except Exception:
                        pass
                    log.info("D-Bus Keep-Awake inhibit released")

            try:
                asyncio.run(_hold())
            except Exception as ex:
                log.warning("D-Bus Keep-Awake worker error: %s", ex)

        t = threading.Thread(target=_worker, daemon=True, name="DeskLinkDbusInhibit")
        self._dbus_inhibit_thread = t
        t.start()

    def _stop_dbus_inhibit_thread(self) -> None:
        if self._dbus_inhibit_stop is not None:
            self._dbus_inhibit_stop.set()
            self._dbus_inhibit_stop = None
        if self._dbus_inhibit_thread is not None:
            try:
                self._dbus_inhibit_thread.join(timeout=1.5)
            except Exception:
                pass
            self._dbus_inhibit_thread = None

    def apply_keep_awake(self, enabled: bool) -> None:
        if enabled:
            # 1) Session D-Bus inhibitors (KDE PowerDevil + ScreenSaver / GNOME) — blocks screen off, lock & auto-sleep
            self._start_dbus_inhibit_thread()
            # 2) systemd-logind idle inhibitor (does not require root/polkit, unlike --what=sleep block)
            if self._inhibit_proc is None or self._inhibit_proc.poll() is not None:
                if shutil.which("systemd-inhibit"):
                    try:
                        self._inhibit_proc = subprocess.Popen(
                            ["systemd-inhibit", "--what=idle", "--who=DeskLink", "--why=Keep-Awake", "sleep", "infinity"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception as ex:
                        log.warning("systemd-inhibit error: %s", ex)
        else:
            self._stop_dbus_inhibit_thread()
            if self._inhibit_proc is not None and self._inhibit_proc.poll() is None:
                try:
                    self._inhibit_proc.terminate()
                except Exception:
                    pass
            self._inhibit_proc = None

    def screen_off(self) -> None:
        if shutil.which("kscreen-doctor"):
            subprocess.Popen(["kscreen-doctor", "--dpms", "off"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("xset") and os.environ.get("DISPLAY"):
            subprocess.Popen(["xset", "dpms", "force", "off"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def lock_screen(self) -> None:
        if shutil.which("loginctl"):
            subprocess.Popen(["loginctl", "lock-session"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def suspend(self, hibernate: bool = False) -> None:
        cmd = ["systemctl", "hibernate" if hibernate else "suspend"]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def can_hibernate(self) -> bool:
        busctl = shutil.which("busctl")
        if busctl:
            try:
                r = subprocess.run(
                    [busctl, "call", "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "CanHibernate"],
                    capture_output=True, text=True, timeout=2, check=False,
                )
                if '"yes"' in r.stdout.lower():
                    return True
                if r.returncode == 0:
                    return False
            except Exception:
                pass
        return False

    def restart_os(self) -> None:
        subprocess.Popen(["systemctl", "reboot"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def shutdown_os(self) -> None:
        subprocess.Popen(["systemctl", "poweroff"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _systemd_unit_path(self) -> Path:
        return Path.home() / ".config" / "systemd" / "user" / "desklink.service"

    def get_autostart_enabled(self) -> bool:
        return self._systemd_unit_path().exists()

    def set_autostart_enabled(self, enabled: bool) -> bool:
        unit = self._systemd_unit_path()
        try:
            if enabled:
                unit.parent.mkdir(parents=True, exist_ok=True)
                app_dir = get_app_dir()
                exe = app_dir / "desklink"
                exec_start = str(exe) if exe.is_file() else f"{shutil.which('python3') or 'python3'} -m desklink"
                unit.write_text(
                    "[Unit]\nDescription=DeskLink Home Assistant Agent\nAfter=graphical-session.target\n\n"
                    f"[Service]\nType=simple\nWorkingDirectory={app_dir}\nExecStart={exec_start}\nRestart=always\nRestartSec=5\n\n"
                    "[Install]\nWantedBy=default.target\n",
                    encoding="utf-8",
                )
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
                subprocess.run(["systemctl", "--user", "enable", "desklink.service"], check=False)
            else:
                subprocess.run(["systemctl", "--user", "disable", "desklink.service"], check=False)
                if unit.exists():
                    unit.unlink()
            return True
        except Exception as ex:
            log.error("Linux autostart error: %s", ex)
            return False

    # --- Notifications ---
    def show_notification(self, req: NotificationRequest) -> bool:
        return show_linux_notification(req)

    def close_notification(self, tag: str) -> bool:
        return close_linux_notification(tag)

    def play_sound(self, sound: str) -> bool:
        return play_linux_sound(sound)
