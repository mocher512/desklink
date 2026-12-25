"""Managed HyperHDR (MIT) sidecar & JSON-RPC client (zero overhead when disabled)."""
from __future__ import annotations

import json
import logging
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
                "color": [max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))],
                "priority": priority,
                "origin": "DeskLink",
                "tan": 1,
            }
        )
        return bool(res and res.get("success"))

    def clear(self, priority: int = -1) -> bool:
        res = self.call({"command": "clear", "priority": priority, "tan": 1})
        return bool(res and res.get("success"))


class HyperHDRManager:
    """Manages HyperHDR process lifecycle, watchdog, HA state sync, and display-power auto-off."""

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
        self._watchdog_thread: Optional[threading.Thread] = None
        self._client = HyperHDRClient(port=int(cfg.get("ambilight_port", 8090)))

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
        if ok and (self._watchdog_thread is None or not self._watchdog_thread.is_alive()):
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop, daemon=True, name="DeskLinkHyperHDR"
            )
            self._watchdog_thread.start()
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
            cmd = [str(binary), "--userdata", str(data_dir), "--desktop"]
            if sys.platform != "win32":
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
        comps = {c.get("name"): bool(c.get("enabled")) for c in info.get("components", []) if isinstance(c, dict)}
        led_on = comps.get("LEDDEVICE", False) and comps.get("ALL", True)
        grab_on = comps.get("GRABBER", False) or comps.get("SYSTEMGRABBER", False)
        adj = info.get("adjustment", [])
        bri = int(adj[0].get("brightness", self.state["ambilight_brightness"])) if adj and isinstance(adj[0], dict) else self.state["ambilight_brightness"]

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

    def set_enabled_state(self, on: bool) -> bool:
        if not self.enabled:
            return False
        ok1 = self._client.set_component("ALL", on)
        ok2 = self._client.set_component("LEDDEVICE", on)
        if ok1 or ok2:
            self.state["ambilight_on"] = bool(on)
            self.state["ambilight_paused_by_display"] = False
            self._publish("ambilight", "ON" if on else "OFF", True)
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
                self._publish("ambilight", "ON", True)
                log.info("Ambilight resumed (display turned ON)")

    def on_suspend(self) -> None:
        if not self.enabled:
            return
        if self.state.get("ambilight_on"):
            self.state["ambilight_paused_by_display"] = True
            self._client.set_component("LEDDEVICE", False)
            self.state["ambilight_on"] = False
            self._publish("ambilight", "OFF", True)
            log.info("Ambilight turned OFF before suspend")
