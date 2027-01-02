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
from desklink.config import clean_subprocess_env, get_app_dir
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
        raw_fd = None
        try:
            raw_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(raw_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(raw_fd, 0)
            os.write(raw_fd, str(os.getpid()).encode("ascii"))
            self._lock_fd = os.fdopen(raw_fd, "r+", encoding="utf-8")
            raw_fd = None
            return True
        except Exception:
            if raw_fd is not None:
                try:
                    os.close(raw_fd)
                except Exception:
                    pass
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
        # On Wayland, xdotool fails or only sees XWayland windows — avoid spawning it every second
        if os.environ.get("WAYLAND_DISPLAY"):
            return "Pulpit"
        xdotool = shutil.which("xdotool")
        if xdotool and os.environ.get("DISPLAY"):
            try:
                r = subprocess.run(
                    [xdotool, "getactivewindow", "getwindowname"],
                    capture_output=True, text=True, timeout=1, env=clean_subprocess_env(), check=False,
                )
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

    def start_audio_keepalive(self) -> None:
        self._audio.start_keepalive()

    def stop_audio_keepalive(self) -> None:
        self._audio.stop_keepalive()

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
                    self._inhibit_proc.wait(timeout=1.5)
                except Exception:
                    try:
                        self._inhibit_proc.kill()
                        self._inhibit_proc.wait(timeout=1.0)
                    except Exception:
                        pass
            self._inhibit_proc = None

    def _spawn_reaped(self, cmd: list[str]) -> None:
        try:
            p = subprocess.Popen(cmd, env=clean_subprocess_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            threading.Thread(target=p.wait, daemon=True, name="DeskLinkReap").start()
        except Exception as ex:
            log.debug("Command failed (%s): %s", cmd[0], ex)

    def screen_off(self) -> None:
        if shutil.which("kscreen-doctor"):
            self._spawn_reaped(["kscreen-doctor", "--dpms", "off"])
        elif shutil.which("xset") and os.environ.get("DISPLAY"):
            self._spawn_reaped(["xset", "dpms", "force", "off"])

    def lock_screen(self) -> None:
        if shutil.which("loginctl"):
            self._spawn_reaped(["loginctl", "lock-session"])

    def suspend(self, hibernate: bool = False) -> None:
        self._spawn_reaped(["systemctl", "hibernate" if hibernate else "suspend"])

    def can_hibernate(self) -> bool:
        busctl = shutil.which("busctl")
        if busctl:
            try:
                r = subprocess.run(
                    [busctl, "call", "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "CanHibernate"],
                    capture_output=True, text=True, timeout=2, env=clean_subprocess_env(), check=False,
                )
                if '"yes"' in r.stdout.lower():
                    return True
                if r.returncode == 0:
                    return False
            except Exception:
                pass
        return False

    def restart_os(self) -> None:
        self._spawn_reaped(["systemctl", "reboot"])

    def shutdown_os(self) -> None:
        self._spawn_reaped(["systemctl", "poweroff"])

    def _systemd_unit_path(self) -> Path:
        return Path.home() / ".config" / "systemd" / "user" / "desklink.service"

    def get_autostart_enabled(self) -> bool:
        return self._systemd_unit_path().exists()

    def set_autostart_enabled(self, enabled: bool) -> bool:
        unit = self._systemd_unit_path()
        env = clean_subprocess_env()
        try:
            if enabled:
                unit.parent.mkdir(parents=True, exist_ok=True)
                app_dir = get_app_dir()
                exe = app_dir / "desklink"
                exec_start = str(exe) if exe.is_file() else f"{shutil.which('python3') or 'python3'} -m desklink"
                unit.write_text(
                    "[Unit]\nDescription=DeskLink Home Assistant Agent\nPartOf=graphical-session.target\nAfter=graphical-session.target\n\n"
                    f"[Service]\nType=simple\nWorkingDirectory={app_dir}\nExecStart={exec_start}\nRestart=always\nRestartSec=2\n\n"
                    "[Install]\nWantedBy=graphical-session.target\n",
                    encoding="utf-8",
                )
                subprocess.run(["systemctl", "--user", "daemon-reload"], env=env, check=False)
                subprocess.run(["systemctl", "--user", "enable", "desklink.service"], env=env, check=False)
            else:
                subprocess.run(["systemctl", "--user", "disable", "desklink.service"], env=env, check=False)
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

    # --- Background DPMS & Sleep Monitors ---
    def start_background_monitors(
        self,
        on_display_power: Callable[[bool], None],
        on_suspend: Callable[[], None],
        on_fn_brightness: Callable[[int, int], None],
    ) -> None:
        self._bg_stop = threading.Event()

        def _dpms_loop() -> None:
            import glob as _glob
            last_on: Optional[bool] = None
            while not self._bg_stop.is_set():
                try:
                    any_on = False
                    found_any = False
                    for st_path in _glob.glob("/sys/class/drm/card*-*/status"):
                        try:
                            if Path(st_path).read_text(encoding="utf-8").strip() != "connected":
                                continue
                            dpms_path = Path(st_path).parent / "dpms"
                            if dpms_path.exists():
                                found_any = True
                                if dpms_path.read_text(encoding="utf-8").strip() == "On":
                                    any_on = True
                                    break
                        except OSError:
                            pass
                    if found_any and any_on != last_on:
                        if last_on is not None:
                            log.info("Linux DPMS display state changed -> %s", "ON" if any_on else "OFF")
                            try:
                                on_display_power(any_on)
                            except Exception:
                                pass
                        last_on = any_on
                except Exception:
                    pass
                self._bg_stop.wait(2.0)

        def _sleep_loop() -> None:
            gdbus = shutil.which("gdbus")
            if not gdbus:
                return
            env = clean_subprocess_env()
            while not self._bg_stop.is_set():
                proc = None
                try:
                    proc = subprocess.Popen(
                        [
                            gdbus, "monitor", "--system",
                            "--dest", "org.freedesktop.login1",
                            "--object-path", "/org/freedesktop/login1",
                        ],
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env,
                    )
                    if proc.stdout:
                        for line in proc.stdout:
                            if self._bg_stop.is_set():
                                break
                            low = line.lower()
                            if ("prepareforsleep" in low or "prepareforshutdown" in low) and "(true,)" in low:
                                log.info("Linux %s detected", line.strip()[:80])
                                try:
                                    on_suspend()
                                except Exception:
                                    pass
                except Exception:
                    pass
                finally:
                    if proc is not None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=1.5)
                        except Exception:
                            try:
                                proc.kill()
                                proc.wait(timeout=1.0)
                            except Exception:
                                pass
                self._bg_stop.wait(5.0)

        def _fn_backlight_loop() -> None:
            bl_root = Path("/sys/class/backlight")
            if not bl_root.exists():
                return
            devs = sorted(bl_root.iterdir())
            if not devs:
                return
            dev = devs[0]
            cur_f = dev / "actual_brightness"
            if not cur_f.exists():
                cur_f = dev / "brightness"
            max_f = dev / "max_brightness"
            if not cur_f.exists() or not max_f.exists():
                return
            last_pct: Optional[int] = None
            while not self._bg_stop.is_set():
                try:
                    mx = max(1, int(max_f.read_text(encoding="utf-8").strip()))
                    val = int(cur_f.read_text(encoding="utf-8").strip())
                    pct = max(0, min(100, round(val * 100.0 / mx)))
                    if last_pct is None:
                        last_pct = pct
                    elif pct != last_pct:
                        time.sleep(0.12)
                        val2 = int(cur_f.read_text(encoding="utf-8").strip())
                        pct2 = max(0, min(100, round(val2 * 100.0 / mx)))
                        delta = pct2 - last_pct
                        last_pct = pct2
                        if delta != 0:
                            on_fn_brightness(pct2, delta)
                except Exception:
                    pass
                self._bg_stop.wait(0.4)

        threading.Thread(target=_dpms_loop, daemon=True, name="LinuxDpmsMonitor").start()
        threading.Thread(target=_sleep_loop, daemon=True, name="LinuxSleepMonitor").start()
        threading.Thread(target=_fn_backlight_loop, daemon=True, name="LinuxFnBacklightMonitor").start()
