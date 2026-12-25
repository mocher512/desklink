"""Managed HyperHDR (MIT) sidecar & JSON-RPC client (zero overhead when disabled).

Supports:
- Screen capture (Ambilight)
- Built-in presets: Rainbow, Candle/Flicker, solid colors (Warm/Neutral/Blue/Purple/Red/Green)
- Linked brightness (follows monitor brightness) vs independent LED brightness
- Auto-off on display power off / lock / suspend
"""
from __future__ import annotations

import json
import logging
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from desklink.config import get_app_dir, get_vendor_dir
from desklink.state import AppState

log = logging.getLogger("desklink.ambilight")

AMBILIGHT_MODES: tuple[str, ...] = (
    "Ekran (Ambilight)",
    "Tęcza",
    "Świeczka",
    "Ciepły biały",
    "Neutralny biały",
    "Błękit",
    "Fiolet",
    "Czerwony",
    "Zielony",
)

SOLID_COLOR_PRESETS: dict[str, tuple[int, int, int]] = {
    "Ciepły biały": (255, 175, 95),
    "Neutralny biały": (255, 240, 220),
    "Błękit": (30, 140, 255),
    "Fiolet": (185, 55, 255),
    "Czerwony": (255, 35, 20),
    "Zielony": (35, 220, 75),
}


def list_serial_ports() -> list[str]:
    """List available USB serial ports (COM* on Windows, /dev/ttyUSB* & /dev/ttyACM* on Linux) with zero extra deps."""
    ports: list[str] = []
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
                idx = 0
                while True:
                    try:
                        _, val, _ = winreg.EnumValue(key, idx)
                        if val and str(val) not in ports:
                            ports.append(str(val))
                        idx += 1
                    except OSError:
                        break
        except Exception:
            pass
        ports.sort(key=lambda s: int(s[3:]) if s.upper().startswith("COM") and s[3:].isdigit() else 999)
    else:
        for pattern in ("/dev/ttyUSB*", "/dev/ttyACM*"):
            for p in sorted(Path("/").glob(pattern.lstrip("/"))):
                ports.append(str(p))
    return ports


def build_hyperhdr_device_config(
    transport: str,
    *,
    usb_port: str = "",
    baudrate: int = 115200,
    wled_ip: str = "",
    led_count: int = 60,
) -> Optional[dict[str, Any]]:
    """Build HyperHDR JSON-RPC `device` block for either USB Adalight or Wi-Fi WLED IP."""
    t = (transport or "webui").strip().lower()
    count = max(1, min(2000, int(led_count or 60)))
    if t == "usb":
        port = (usb_port or "").strip()
        if not port:
            return None
        return {
            "type": "adalight",
            "output": port,
            "rate": max(9600, int(baudrate or 115200)),
            "hardwareLedCount": count,
            "colorOrder": "rgb",
            "latchTime": 0,
            "rewriteTime": 1000,
            "autoStart": True,
        }
    if t == "ip":
        host = (wled_ip or "").strip()
        if not host:
            return None
        return {
            "type": "wled",
            "output": host,
            "hardwareLedCount": count,
            "colorOrder": "rgb",
            "restoreOriginalState": True,
            "overwriteBrightness": False,
            "rewriteTime": 1000,
            "autoStart": True,
        }
    return None


def find_hyperhdr_binary() -> Optional[Path]:
    """Locate bundled vendor/hyperhdr/hyperhdr(.exe) or fall back to system PATH."""
    exe_name = "hyperhdr.exe" if sys.platform == "win32" else "hyperhdr"
    vendor_dir = get_vendor_dir() / "hyperhdr"
    candidates = [
        vendor_dir / exe_name,
        vendor_dir / "bin" / exe_name,
        get_app_dir() / "vendor" / "hyperhdr" / exe_name,
    ]
    for c in candidates:
        if c.is_file():
            return c
    found = shutil.which("hyperhdr")
    return Path(found) if found else None


class HyperHDRClient:
    """Thin HTTP JSON-RPC client for HyperHDR (default port 8090)."""

    def __init__(self, port: int = 8090, host: str = "127.0.0.1") -> None:
        self.url = f"http://{host}:{int(port)}/json-rpc"

    def call(self, payload: dict[str, Any], timeout: float = 1.5) -> Optional[dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def get_server_info(self) -> Optional[dict[str, Any]]:
        res = self.call({"command": "serverinfo", "tan": 1})
        if res and res.get("success"):
            return res.get("info", {})
        return None

    def set_component(self, component: str, state: bool) -> bool:
        res = self.call(
            {
                "command": "componentstate",
                "componentstate": {"component": component, "state": bool(state)},
                "tan": 1,
            }
        )
        return bool(res and res.get("success"))

    def set_brightness(self, pct: int) -> bool:
        val = max(0, min(100, int(round(pct))))
        res = self.call(
            {
                "command": "adjustment",
                "adjustment": {"brightness": val},
                "tan": 1,
            }
        )
        return bool(res and res.get("success"))

    def set_color(self, r: int, g: int, b: int, priority: int = 50) -> bool:
        res = self.call(
            {
                "command": "color",
                "color": [max(0, min(255, int(r))), max(0, min(255, int(g))), max(0, min(255, int(b)))],
                "priority": priority,
                "origin": "DeskLink",
                "tan": 1,
            }
        )
        return bool(res and res.get("success"))

    def set_effect(self, effect_name: str, priority: int = 50) -> bool:
        res = self.call(
            {
                "command": "effect",
                "effect": {"name": effect_name},
                "priority": priority,
                "origin": "DeskLink",
                "tan": 1,
            }
        )
        return bool(res and res.get("success"))

    def clear(self, priority: int = 50) -> bool:
        res = self.call({"command": "clear", "priority": priority, "tan": 1})
        return bool(res and res.get("success"))

    def set_device_config(self, device_cfg: dict[str, Any]) -> bool:
        """Apply LED output driver (USB Adalight or WLED IP) via HyperHDR JSON-RPC config API."""
        res = self.call(
            {
                "command": "config",
                "subcommand": "setconfig",
                "config": {"device": device_cfg},
                "tan": 1,
            },
            timeout=3.0,
        )
        return bool(res and res.get("success"))


class HyperHDRManager:
    """Manages HyperHDR process lifecycle, presets/effects, brightness sync, and display-power auto-off."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        publish_fn: Callable[[str, str, bool], None],
        on_ui_refresh: Callable[[], None],
    ) -> None:
        self.cfg = cfg
        self.state = state
        self._publish = publish_fn
        self._on_ui_refresh = on_ui_refresh
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._effect_stop = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None
        self._client = HyperHDRClient(port=int(cfg.get("ambilight_port", 8090)))
        self._available_effects: list[str] = []
        self.state["ambilight_sync_brightness"] = bool(cfg.get("ambilight_sync_brightness", True))
        self.state["ambilight_mode"] = str(cfg.get("ambilight_mode") or "Ekran (Ambilight)")

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("ambilight_enabled", False))

    @property
    def port(self) -> int:
        return int(self.cfg.get("ambilight_port", 8090))

    def is_binary_available(self) -> bool:
        return find_hyperhdr_binary() is not None

    def start(self) -> bool:
        """Start HyperHDR sidecar ONLY if ambilight_enabled is True."""
        if not self.enabled:
            return False
        self._client = HyperHDRClient(port=self.port)
        self._stop_event.clear()
        ok = self._spawn_process()
        if ok:
            if self.cfg.get("ambilight_transport") in ("usb", "ip"):
                threading.Thread(target=self._apply_transport_after_boot, daemon=True, name="DeskLinkHyperHDRCfg").start()
            if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
                self._watchdog_thread = threading.Thread(
                    target=self._watchdog_loop, daemon=True, name="DeskLinkHyperHDR"
                )
                self._watchdog_thread.start()
        return ok

    def _apply_transport_after_boot(self) -> None:
        for _ in range(10):
            if self._stop_event.is_set():
                return
            if self._client.get_server_info() is not None:
                self.apply_transport_config()
                return
            time.sleep(0.8)

    def apply_transport_config(self) -> bool:
        """Push selected USB (Adalight) or WLED IP transport configuration to HyperHDR."""
        if not self.enabled:
            return False
        transport = str(self.cfg.get("ambilight_transport") or "webui").strip().lower()
        if transport == "webui":
            return True
        dev_cfg = build_hyperhdr_device_config(
            transport,
            usb_port=str(self.cfg.get("ambilight_usb_port") or ""),
            baudrate=int(self.cfg.get("ambilight_usb_baudrate", 115200) or 115200),
            wled_ip=str(self.cfg.get("ambilight_wled_ip") or ""),
            led_count=int(self.cfg.get("ambilight_led_count", 60) or 60),
        )
        if dev_cfg is None:
            log.warning("Cannot apply Ambilight transport=%s (missing USB port or WLED IP)", transport)
            return False
        ok = self._client.set_device_config(dev_cfg)
        log.info("Applied HyperHDR LED transport=%s (%s) -> ok=%s", transport, dev_cfg.get("output"), ok)
        return ok

    def _spawn_process(self) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            binary = find_hyperhdr_binary()
            if binary is None:
                log.warning("HyperHDR enabled in config, but binary not found in vendor/hyperhdr or PATH")
                self.state["ambilight_running"] = False
                return False
            data_dir = get_app_dir() / "hyperhdr_data"
            data_dir.mkdir(parents=True, exist_ok=True)
            cmd = [str(binary), "--userdata", str(data_dir)]
            kwargs: dict[str, Any] = {
                "cwd": str(binary.parent),
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            try:
                self._proc = subprocess.Popen(cmd, **kwargs)
                self.state["ambilight_running"] = True
                log.info("Started HyperHDR sidecar (pid=%s, port=%s)", self._proc.pid, self.port)
                return True
            except Exception as ex:
                log.error("Failed to start HyperHDR: %s", ex)
                self.state["ambilight_running"] = False
                return False

    def stop(self) -> None:
        """Turn off LEDs cleanly and terminate HyperHDR sidecar."""
        self._effect_stop.set()
        self._stop_event.set()
        if self.state.get("ambilight_running"):
            try:
                self._client.set_component("LEDDEVICE", False)
            except Exception:
                pass
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.state["ambilight_running"] = False
        self.state["ambilight_on"] = False
        self.state["ambilight_grabber"] = False
        self._on_ui_refresh()

    def restart(self) -> bool:
        self.stop()
        time.sleep(0.3)
        return self.start()

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.enabled:
                with self._lock:
                    dead = self._proc is None or self._proc.poll() is not None
                if dead:
                    log.warning("HyperHDR sidecar stopped unexpectedly — restarting")
                    self._spawn_process()
                else:
                    self.poll_status()
            self._stop_event.wait(5.0)

    def poll_status(self) -> None:
        if not self.enabled:
            return
        info = self._client.get_server_info()
        if not info:
            return
        if isinstance(info.get("effects"), list):
            self._available_effects = [
                str(e.get("name")) for e in info["effects"] if isinstance(e, dict) and e.get("name")
            ]
        comps = {c.get("name"): bool(c.get("enabled")) for c in info.get("components", []) if isinstance(c, dict)}
        led_on = comps.get("LEDDEVICE", False) and comps.get("ALL", True)
        grab_on = comps.get("GRABBER", False) or comps.get("SYSTEMGRABBER", False)
        adj = info.get("adjustment", [])
        bri = (
            int(adj[0].get("brightness", self.state["ambilight_brightness"]))
            if adj and isinstance(adj[0], dict)
            else self.state["ambilight_brightness"]
        )

        changed = (
            self.state["ambilight_on"] != led_on
            or self.state["ambilight_grabber"] != grab_on
            or self.state["ambilight_brightness"] != bri
        )
        self.state["ambilight_running"] = True
        self.state["ambilight_on"] = led_on
        self.state["ambilight_grabber"] = grab_on
        self.state["ambilight_brightness"] = bri
        if changed:
            self._publish("ambilight", "ON" if led_on else "OFF", True)
            self._publish("ambilight_grabber", "ON" if grab_on else "OFF", True)
            self._publish("ambilight_brightness", str(bri), True)
            self._on_ui_refresh()

    def _find_native_effect(self, keywords: tuple[str, ...]) -> Optional[str]:
        for kw in keywords:
            for name in self._available_effects:
                if kw in name.lower():
                    return name
        return None

    def _start_candle_flicker_fallback(self) -> None:
        """Warm organic candle flicker via JSON-RPC color updates if HyperHDR has no built-in candle effect."""
        self._effect_stop.clear()

        def _worker() -> None:
            while not self._effect_stop.is_set() and not self._stop_event.is_set():
                if not self.state.get("ambilight_on", False):
                    break
                intensity = random.uniform(0.62, 1.0)
                r = int(255 * intensity)
                g = int(random.uniform(95, 138) * intensity)
                b = int(random.uniform(12, 28) * intensity)
                self._client.set_color(r, g, b, priority=50)
                self._effect_stop.wait(random.uniform(0.08, 0.22))

        threading.Thread(target=_worker, daemon=True, name="DeskLinkCandle").start()

    def _start_rainbow_fallback(self) -> None:
        """Smooth rainbow hue cycle fallback if HyperHDR has no built-in rainbow effect."""
        self._effect_stop.clear()

        def _hsv_to_rgb(h: float) -> tuple[int, int, int]:
            i = int(h * 6.0)
            f = (h * 6.0) - i
            q = 1.0 - f
            i %= 6
            if i == 0:
                r, g, b = 1.0, f, 0.0
            elif i == 1:
                r, g, b = q, 1.0, 0.0
            elif i == 2:
                r, g, b = 0.0, 1.0, f
            elif i == 3:
                r, g, b = 0.0, q, 1.0
            elif i == 4:
                r, g, b = f, 0.0, 1.0
            else:
                r, g, b = 1.0, 0.0, q
            return int(r * 255), int(g * 255), int(b * 255)

        def _worker() -> None:
            hue = 0.0
            while not self._effect_stop.is_set() and not self._stop_event.is_set():
                if not self.state.get("ambilight_on", False):
                    break
                r, g, b = _hsv_to_rgb(hue)
                self._client.set_color(r, g, b, priority=50)
                hue = (hue + 0.015) % 1.0
                self._effect_stop.wait(0.12)

        threading.Thread(target=_worker, daemon=True, name="DeskLinkRainbow").start()

    def set_mode(self, mode: str) -> bool:
        """Switch LED preset: screen capture, Rainbow, Candle flicker, or solid color."""
        if not self.enabled:
            return False
        self._effect_stop.set()
        mode_clean = (mode or "Ekran (Ambilight)").strip()
        self.state["ambilight_mode"] = mode_clean
        self.cfg["ambilight_mode"] = mode_clean

        # Ensure LED output is on when user selects a mode
        self._client.set_component("ALL", True)
        self._client.set_component("LEDDEVICE", True)
        self.state["ambilight_on"] = True

        ok = False
        if mode_clean == "Ekran (Ambilight)":
            ok = self._client.clear(priority=50)
            self._client.set_component("GRABBER", True)
            self._client.set_component("SYSTEMGRABBER", True)
            self.state["ambilight_grabber"] = True
        elif mode_clean == "Tęcza":
            native = self._find_native_effect(("rainbow swirl", "rainbow mood", "rainbow"))
            if native and self._client.set_effect(native, priority=50):
                ok = True
            else:
                self._start_rainbow_fallback()
                ok = True
        elif mode_clean == "Świeczka":
            native = self._find_native_effect(("candle", "fire", "flicker", "warm"))
            if native and self._client.set_effect(native, priority=50):
                ok = True
            else:
                self._start_candle_flicker_fallback()
                ok = True
        elif mode_clean in SOLID_COLOR_PRESETS:
            r, g, b = SOLID_COLOR_PRESETS[mode_clean]
            ok = self._client.set_color(r, g, b, priority=50)
        elif mode_clean.startswith("#") and len(mode_clean) == 7:
            try:
                r = int(mode_clean[1:3], 16)
                g = int(mode_clean[3:5], 16)
                b = int(mode_clean[5:7], 16)
                ok = self._client.set_color(r, g, b, priority=50)
            except Exception:
                ok = False

        self._publish("ambilight", "ON", True)
        self._publish("ambilight_mode", mode_clean, True)
        self._on_ui_refresh()
        log.info("Ambilight mode -> %s (ok=%s)", mode_clean, ok)
        return ok

    def set_sync_brightness(self, linked: bool) -> None:
        val = bool(linked)
        self.state["ambilight_sync_brightness"] = val
        self.cfg["ambilight_sync_brightness"] = val
        self._publish("ambilight_sync_brightness", "ON" if val else "OFF", True)
        if val and self.enabled:
            self.set_brightness(self.state["bri_all"])
        self._on_ui_refresh()

    def on_screen_brightness_change(self, screen_pct: int) -> None:
        """Automatically mirror monitor brightness to LEDs when linked mode is active."""
        if self.enabled and self.state.get("ambilight_sync_brightness", True):
            self.set_brightness(screen_pct)

    def set_enabled_state(self, on: bool) -> bool:
        if not self.enabled:
            return False
        if not on:
            self._effect_stop.set()
        ok1 = self._client.set_component("ALL", on)
        ok2 = self._client.set_component("LEDDEVICE", on)
        if ok1 or ok2:
            self.state["ambilight_on"] = bool(on)
            self.state["ambilight_paused_by_display"] = False
            self._publish("ambilight", "ON" if on else "OFF", True)
            if on and self.state.get("ambilight_mode") != "Ekran (Ambilight)":
                self.set_mode(self.state["ambilight_mode"])
            self._on_ui_refresh()
            return True
        return False

    def set_grabber(self, on: bool) -> bool:
        if not self.enabled:
            return False
        ok = self._client.set_component("GRABBER", on) or self._client.set_component("SYSTEMGRABBER", on)
        if ok:
            self.state["ambilight_grabber"] = bool(on)
            self._publish("ambilight_grabber", "ON" if on else "OFF", True)
            self._on_ui_refresh()
        return ok

    def set_brightness(self, pct: int | float | str) -> bool:
        if not self.enabled:
            return False
        val = max(0, min(100, int(round(float(pct)))))
        if self._client.set_brightness(val):
            self.state["ambilight_brightness"] = val
            self._publish("ambilight_brightness", str(val), True)
            self._on_ui_refresh()
            return True
        return False

    def on_display_power_change(self, display_on: bool) -> None:
        if not self.enabled or not self.cfg.get("ambilight_auto_off_on_display_off", True):
            return
        if not display_on:
            if self.state.get("ambilight_on"):
                self._effect_stop.set()
                self.state["ambilight_paused_by_display"] = True
                self._client.set_component("LEDDEVICE", False)
                self.state["ambilight_on"] = False
                self._publish("ambilight", "OFF", True)
                log.info("Ambilight paused (display turned OFF)")
        else:
            if self.state.get("ambilight_paused_by_display") and self.cfg.get("ambilight_auto_resume", True):
                self.state["ambilight_paused_by_display"] = False
                self._client.set_component("ALL", True)
                self._client.set_component("LEDDEVICE", True)
                self.state["ambilight_on"] = True
                if self.state.get("ambilight_mode") != "Ekran (Ambilight)":
                    self.set_mode(self.state["ambilight_mode"])
                self._publish("ambilight", "ON", True)
                log.info("Ambilight resumed (display turned ON)")

    def on_suspend(self) -> None:
        if not self.enabled:
            return
        if self.state.get("ambilight_on"):
            self._effect_stop.set()
            self.state["ambilight_paused_by_display"] = True
            self._client.set_component("LEDDEVICE", False)
            self.state["ambilight_on"] = False
            self._publish("ambilight", "OFF", True)
            log.info("Ambilight turned OFF before suspend")
