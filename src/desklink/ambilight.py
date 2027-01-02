"""Managed HyperHDR (MIT) sidecar & JSON-RPC client (zero overhead when disabled).

Supports:
- Screen capture (Ambilight)
- Built-in presets: Rainbow, Candle/Flicker, solid colors (Warm/Neutral/Blue/Purple/Red/Green)
- Linked brightness (follows monitor brightness) vs independent LED brightness
- Auto-off on display power off / lock / suspend
"""
from __future__ import annotations

import colorsys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
import random
import re
import shutil
import socket
import struct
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


@dataclass(frozen=True)
class WledDevice:
    ip: str
    name: str
    led_count: int
    version: str = ""

    @property
    def label(self) -> str:
        return f"{self.ip} — {self.name} ({self.led_count} LED)"


def _mdns_query_wled_ips(timeout: float = 1.2) -> set[str]:
    """Send a lightweight pure-Python mDNS PTR query for _wled._tcp.local and collect responder IPs."""
    ips: set[str] = set()
    # Minimal DNS query packet: ID=0, Flags=0, QDCOUNT=1, QNAME=_wled._tcp.local, QTYPE=PTR(12), QCLASS=IN(1)
    qname = b"\x05_wled\x04_tcp\x05local\x00"
    packet = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0) + qname + struct.pack("!HH", 12, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.25)
        sock.sendto(packet, ("224.0.0.251", 5353))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
                if addr and addr[0]:
                    ips.add(addr[0])
                # Also extract any A-records (4 bytes after 0x0001 0x0001 / 0x8001) or simple IPv4s if present
                for m in re.finditer(rb"\x00\x01[\x00\x80]\x01.{4}\x00\x04(.{4})", data, re.DOTALL):
                    ip_str = socket.inet_ntoa(m.group(1))
                    if not ip_str.startswith(("127.", "0.", "224.")):
                        ips.add(ip_str)
            except socket.timeout:
                continue
            except Exception:
                break
    except Exception:
        pass
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return ips


def _arp_table_ips() -> set[str]:
    """Read local ARP cache IPs (fast, zero-dependency) as a fallback when mDNS is blocked."""
    ips: set[str] = set()
    try:
        if sys.platform == "win32":
            res = subprocess.run(
                ["arp", "-a"],
                capture_output=True, text=True, timeout=2.0, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            for m in re.finditer(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", res.stdout):
                ip = m.group(1)
                if ip.startswith(("192.168.", "10.", "172.")) and not ip.endswith((".0", ".255")):
                    ips.add(ip)
        else:
            arp_path = Path("/proc/net/arp")
            if arp_path.exists():
                for line in arp_path.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 4 and parts[2] != "0x0":
                        ip = parts[0]
                        if ip.startswith(("192.168.", "10.", "172.")):
                            ips.add(ip)
    except Exception:
        pass
    return ips


def probe_wled_ip(ip: str, timeout: float = 0.6) -> Optional[WledDevice]:
    """Verify if an IP responds to WLED /json/info and extract device name & LED count."""
    url = f"http://{ip}/json/info"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read(32768).decode("utf-8", errors="ignore"))
        if not isinstance(data, dict) or "leds" not in data or "ver" not in data:
            return None
        leds = data.get("leds") or {}
        count = int(leds.get("count", 60) or 60)
        name = str(data.get("name") or "WLED").strip()
        ver = str(data.get("ver") or "").strip()
        return WledDevice(ip=ip, name=name, led_count=count, version=ver)
    except Exception:
        return None


def discover_wled_devices(timeout: float = 1.2) -> list[WledDevice]:
    """Discover WLED controllers on LAN via mDNS (_wled._tcp.local) + ARP cache /json/info probe."""
    candidates = _mdns_query_wled_ips(timeout=timeout) | _arp_table_ips()
    if not candidates:
        return []
    found: list[WledDevice] = []
    with ThreadPoolExecutor(max_workers=min(24, len(candidates))) as ex:
        futs = {ex.submit(probe_wled_ip, ip, 0.55): ip for ip in sorted(candidates)}
        for fut in as_completed(futs):
            dev = fut.result()
            if dev is not None:
                found.append(dev)
    found.sort(key=lambda d: (d.name.lower(), d.ip))
    return found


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
    color_order: str = "rgb",
) -> Optional[dict[str, Any]]:
    """Build HyperHDR v22 `device` settings block for USB Adalight (WLED-compatible) or Wi-Fi WLED IP.

    Important for WLED over USB:
    - `awa_mode` MUST be False (AWA protocol is HyperSerialESP-only; stock WLED speaks standard Adalight).
    - `espHandshake` MUST be False for stock WLED.
    - Default WLED serial baudrate is 115200 (configurable in WLED -> LED Preferences -> Serial baudrate).
    """
    t = (transport or "webui").strip().lower()
    order = (color_order or "rgb").strip().lower() or "rgb"
    if t == "usb":
        port = (usb_port or "").strip()
        if not port:
            return None
        return {
            "awa_mode": False,
            "colorOrder": order,
            "enable_ice_rgbw": False,
            "espHandshake": False,
            "forceSerialDetection": False,
            "maxRetry": 60,
            "output": port,
            "rate": max(9600, int(baudrate or 115200)),
            "refreshTime": 500,
            "type": "adalight",
            "white_channel_calibration": False,
        }
    if t == "ip":
        host = (wled_ip or "").strip()
        if not host:
            return None
        return {
            "brightnessMax": True,
            "brightnessMaxLevel": 255,
            "colorOrder": order,
            "host": host,
            "maxRetry": 60,
            "refreshTime": 15,
            "restoreOriginalState": False,
            "type": "wled",
        }
    return None


def map_wled_brightness(screen_pct: int, cfg: dict) -> int:
    """Map screen brightness (0..100) to WLED brightness using WLED multiplier/offset/min/max."""
    mul = float(cfg.get("wled_bri_multiplier", 1.0) or 1.0)
    off = int(cfg.get("wled_bri_offset", 0) or 0)
    mn = max(0, min(100, int(cfg.get("wled_bri_min", 5) or 0)))
    mx = max(mn, min(100, int(cfg.get("wled_bri_max", 100) or 100)))
    return max(mn, min(mx, int(round(screen_pct * mul + off))))


def _post_wled_state(ip: str, body: dict[str, Any], timeout: float = 1.2) -> bool:
    host = (ip or "").strip()
    if not host:
        return False
    req = urllib.request.Request(
        f"http://{host}/json/state",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def set_wled_http_power(ip: str, on: bool, timeout: float = 1.2) -> bool:
    """Directly turn WLED strip ON (lor=0: allow UDP/HyperHDR) or OFF (lor=2: override UDP so LEDs truly turn off)."""
    return _post_wled_state(ip, {"on": True, "lor": 0} if on else {"on": False, "lor": 2}, timeout=timeout)


def set_wled_http_brightness(ip: str, pct: int, timeout: float = 1.2) -> bool:
    """Set WLED hardware brightness directly via http://<ip>/json/state (0..100 -> 0..255)."""
    bri = max(1, min(255, int(round(max(0, min(100, int(pct))) * 255 / 100.0))))
    return _post_wled_state(ip, {"bri": bri, "lor": 0}, timeout=timeout)


def update_hyperhdr_db_device(
    db_path: Path,
    device_cfg: dict[str, Any],
    instance: int = 0,
    grabber_fps: Optional[int] = None,
) -> bool:
    """Update the `device` row directly in HyperHDR's SQLite database (`hyperhdr.db`).

    HyperHDR v22 protects `config/setconfig` behind `localAdminAuth`, so updating `hyperhdr.db`
    while the sidecar is stopped and then restarting it is 100% reliable and preserves all
    LED layout, zones, blackborder, and grabber settings.
    """
    if not db_path.is_file():
        return False
    import sqlite3

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(settings)").fetchall()]
        inst_col = "hyperhdr_instance" if "hyperhdr_instance" in cols else (
            "hyperhdr_inst" if "hyperhdr_inst" in cols else None
        )
        if not inst_col:
            return False

        row = conn.execute(
            f"SELECT config FROM settings WHERE type = 'device' AND {inst_col} = ?",
            (instance,),
        ).fetchone()

        merged = dict(device_cfg)
        if row and row[0]:
            try:
                old = json.loads(row[0])
                if isinstance(old, dict) and old.get("colorOrder"):
                    merged["colorOrder"] = old["colorOrder"]
            except Exception:
                pass

        payload = json.dumps(merged, separators=(",", ":"))
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if row is not None:
            if "updated_at" in cols:
                conn.execute(
                    f"UPDATE settings SET config = ?, updated_at = ? WHERE type = 'device' AND {inst_col} = ?",
                    (payload, now_iso, instance),
                )
            else:
                conn.execute(
                    f"UPDATE settings SET config = ? WHERE type = 'device' AND {inst_col} = ?",
                    (payload, instance),
                )
        else:
            if "updated_at" in cols:
                conn.execute(
                    f"INSERT INTO settings (type, config, {inst_col}, updated_at) VALUES ('device', ?, ?, ?)",
                    (payload, instance, now_iso),
                )
            else:
                conn.execute(
                    f"INSERT INTO settings (type, config, {inst_col}) VALUES ('device', ?, ?)",
                    (payload, instance),
                )
        if grabber_fps is not None:
            fps_val = max(10, min(120, int(grabber_fps)))
            sg_row = conn.execute("SELECT config FROM settings WHERE type = 'systemGrabber'").fetchone()
            if sg_row and sg_row[0]:
                try:
                    sg_cfg = json.loads(sg_row[0])
                    if isinstance(sg_cfg, dict):
                        sg_cfg["fps"] = fps_val
                        conn.execute(
                            "UPDATE settings SET config = ? WHERE type = 'systemGrabber'",
                            (json.dumps(sg_cfg, separators=(",", ":")),),
                        )
                except Exception:
                    pass
        conn.commit()
        return True
    finally:
        conn.close()


def find_hyperhdr_binary() -> Optional[Path]:
    """Locate bundled vendor/hyperhdr/hyperhdr(.exe) or fall back to system PATH."""
    exe_name = "hyperhdr.exe" if sys.platform == "win32" else "hyperhdr"
    vendor_dir = get_vendor_dir() / "hyperhdr"
    candidates = [
        vendor_dir / exe_name,
        vendor_dir / "bin" / exe_name,
        vendor_dir / "usr" / "bin" / exe_name,
        get_app_dir() / "vendor" / "hyperhdr" / exe_name,
        get_app_dir() / "vendor" / "hyperhdr" / "usr" / "bin" / exe_name,
    ]
    for c in candidates:
        if c.is_file():
            return c
    if vendor_dir.exists():
        for p in vendor_dir.rglob(exe_name):
            if p.is_file():
                return p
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
        self._rpc_ok: bool = False
        self._last_error: str = ""
        self._crash_count: int = 0
        self._ps_proc = None
        self.state["ambilight_sync_brightness"] = bool(cfg.get("ambilight_sync_brightness", True))
        self.state["ambilight_mode"] = str(cfg.get("ambilight_mode") or "Ekran (Ambilight)")

    def health_status(self) -> tuple[str, str]:
        """Return ('unconfigured'|'ok'|'error', message) for smart popup tile state."""
        if not self.enabled:
            return ("unconfigured", "Ambilight nie skonfigurowany — kliknij, aby ustawić")
        if not self.is_binary_available():
            return ("error", "Brak binarki HyperHDR (vendor/hyperhdr)")
        if not self.state.get("ambilight_running", False):
            return ("error", self._last_error or "HyperHDR nie uruchomiony")
        if not self._rpc_ok:
            return ("error", self._last_error or f"Brak odpowiedzi HyperHDR na porcie {self.port}")
        return ("ok", "HyperHDR połączony i aktywny")

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("ambilight_enabled", False))

    @property
    def port(self) -> int:
        return int(self.cfg.get("ambilight_port", 8090))

    def is_binary_available(self) -> bool:
        return find_hyperhdr_binary() is not None

    def get_resource_usage(self) -> tuple[float, float]:
        """Return live (cpu_percent, ram_mb) for the HyperHDR sidecar process (0.0, 0.0 when stopped)."""
        if not self.enabled or not self.state.get("ambilight_running", False):
            self._ps_proc = None
            return (0.0, 0.0)
        try:
            import psutil

            pid = self._proc.pid if (self._proc is not None and self._proc.poll() is None) else None
            if pid is None:
                return (0.0, 0.0)
            if self._ps_proc is None or self._ps_proc.pid != pid:
                self._ps_proc = psutil.Process(pid)
                self._ps_proc.cpu_percent(interval=None)
            cpu = round(float(self._ps_proc.cpu_percent(interval=None)), 1)
            ram_mb = round(float(self._ps_proc.memory_info().rss) / (1024.0 * 1024.0), 1)
            return (cpu, ram_mb)
        except Exception:
            self._ps_proc = None
            return (0.0, 0.0)

    def _wled_ip(self) -> str:
        return str(self.cfg.get("ambilight_wled_ip") or "").strip()

    def _wait_for_rpc(self) -> None:
        for _ in range(10):
            if self._client.get_server_info() is not None:
                self.poll_status()
                return
            time.sleep(0.35)

    def db_path(self) -> Path:
        return get_app_dir() / "hyperhdr_data" / "db" / "hyperhdr.db"

    def start(self) -> bool:
        """Start HyperHDR sidecar ONLY if ambilight_enabled is True."""
        if not self.enabled:
            return False
        self._client = HyperHDRClient(port=self.port)
        self._stop_event.clear()
        self._crash_count = 0
        # Apply configured USB/IP transport directly to hyperhdr.db BEFORE spawning
        # so HyperHDR boots directly with the chosen driver (no JSON-RPC auth issues).
        need_first_db_apply = False
        if self.cfg.get("ambilight_transport") in ("usb", "ip"):
            if self.db_path().is_file():
                self._write_transport_to_db()
            else:
                need_first_db_apply = True
        ok = self._spawn_process()
        if ok:
            if need_first_db_apply:
                def _apply_after_db_init() -> None:
                    for _ in range(20):
                        if self._stop_event.is_set():
                            return
                        if self.db_path().is_file():
                            time.sleep(0.5)
                            w_ok, _ = self._write_transport_to_db()
                            if w_ok:
                                log.info("Applied initial transport to newly created hyperhdr.db — restarting HyperHDR")
                                self.restart()
                            return
                        time.sleep(0.4)
                threading.Thread(target=_apply_after_db_init, daemon=True, name="HyperHDRInitDB").start()
            if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
                self._watchdog_thread = threading.Thread(
                    target=self._watchdog_loop, daemon=True, name="DeskLinkHyperHDR"
                )
                self._watchdog_thread.start()
        return ok

    def _write_transport_to_db(self) -> tuple[bool, str]:
        transport = str(self.cfg.get("ambilight_transport") or "webui").strip().lower()
        if transport == "webui":
            return (True, "Tryb ręczny WebUI (bez zmian w bazie HyperHDR)")
        dev_cfg = build_hyperhdr_device_config(
            transport,
            usb_port=str(self.cfg.get("ambilight_usb_port") or ""),
            baudrate=int(self.cfg.get("ambilight_usb_baudrate", 115200) or 115200),
            wled_ip=str(self.cfg.get("ambilight_wled_ip") or ""),
            led_count=int(self.cfg.get("ambilight_led_count", 60) or 60),
        )
        if dev_cfg is None:
            return (False, "Brak portu USB lub adresu IP WLED")
        dbp = self.db_path()
        if not dbp.is_file():
            return (False, f"Brak bazy {dbp.name} (uruchom najpierw HyperHDR)")
        try:
            fps_cfg = int(self.cfg.get("ambilight_fps", 30) or 30)
            ok = update_hyperhdr_db_device(dbp, dev_cfg, grabber_fps=fps_cfg)
            target_desc = (
                f"USB {dev_cfg['output']} @ {dev_cfg['rate']} baud (Adalight)"
                if transport == "usb"
                else f"WLED IP {dev_cfg['host']}"
            )
            log.info("Updated HyperHDR SQLite device config -> %s (ok=%s)", target_desc, ok)
            return (ok, target_desc if ok else "Nie udało się zapisać do hyperhdr.db")
        except Exception as ex:
            log.error("Failed to update hyperhdr.db: %s", ex)
            return (False, f"Błąd zapisu hyperhdr.db: {ex}")

    def apply_transport_config(self) -> tuple[bool, str]:
        """Stop HyperHDR, write USB/IP device config into hyperhdr.db, and restart HyperHDR."""
        if not self.enabled:
            return (False, "Ambilight jest wyłączony")
        transport = str(self.cfg.get("ambilight_transport") or "webui").strip().lower()
        if transport == "webui":
            ok = self.restart()
            return (ok, "Zrestartowano HyperHDR (tryb ręczny WebUI)" if ok else "Nie udało się uruchomić HyperHDR")

        # Stop HyperHDR first so Windows releases the exclusive lock on hyperhdr.db
        self.stop()
        time.sleep(0.4)
        ok_db, msg = self._write_transport_to_db()
        ok_start = self.start()
        if ok_db and ok_start:
            self._wait_for_rpc()
            return (True, f"Zastosowano i zrestartowano HyperHDR ({msg})")
        if not ok_db:
            return (False, msg)
        return (False, "Zapisano w bazie, ale nie udało się uruchomić HyperHDR")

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
            cmd = [str(binary), "--service", "--userdata", str(data_dir)]
            if sys.platform != "win32" and os.environ.get("WAYLAND_DISPLAY"):
                # On Wayland, HyperHDR needs GUI mode (no --service) + --pipewire to invoke Portal.ScreenCast!
                cmd = [str(binary), "--pipewire", "--userdata", str(data_dir)]
            env = os.environ.copy()
            if sys.platform != "win32":
                # Clean PyInstaller's LD_LIBRARY_PATH and point to HyperHDR's bundled shared libs!
                lib_dirs = []
                vendor_root = get_vendor_dir() / "hyperhdr"
                for cand in (
                    vendor_root / "lib",
                    vendor_root / "usr" / "lib",
                    vendor_root / "usr" / "lib" / "hyperhdr",
                    vendor_root / "usr" / "lib64",
                    vendor_root / "share" / "hyperhdr" / "lib",
                    binary.parent.parent / "lib",
                    binary.parent.parent / "lib" / "hyperhdr",
                    binary.parent,
                ):
                    if cand.is_dir() and str(cand) not in lib_dirs:
                        lib_dirs.append(str(cand))
                orig_ld = env.get("LD_LIBRARY_PATH_ORIG", "")
                if orig_ld:
                    lib_dirs.append(orig_ld)
                env["LD_LIBRARY_PATH"] = ":".join(lib_dirs)
            stderr_target: Any = subprocess.DEVNULL
            self._stderr_log_path = data_dir / "hyperhdr.log"
            self._stderr_fh = None
            try:
                if self._stderr_log_path.exists() and self._stderr_log_path.stat().st_size > 2_000_000:
                    self._stderr_log_path.write_text("", encoding="utf-8")
                self._stderr_fh = open(self._stderr_log_path, "ab")
                stderr_target = self._stderr_fh
            except Exception:
                stderr_target = subprocess.DEVNULL
            kwargs: dict[str, Any] = {
                "cwd": str(binary.parent),
                "env": env,
                "stdout": subprocess.DEVNULL,
                "stderr": stderr_target,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            try:
                self._proc = subprocess.Popen(cmd, **kwargs)
                self.state["ambilight_running"] = True
                log.info("Started HyperHDR sidecar (pid=%s, port=%s)", self._proc.pid, self.port)
                return True
            except Exception as ex:
                if self._stderr_fh is not None:
                    try:
                        self._stderr_fh.close()
                    except Exception:
                        pass
                    self._stderr_fh = None
                self._last_error = str(ex)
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
            fh = getattr(self, "_stderr_fh", None)
            self._stderr_fh = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        self.state["ambilight_running"] = False
        self.state["ambilight_on"] = False
        self.state["ambilight_grabber"] = False
        self._on_ui_refresh()

    def restart(self) -> bool:
        self.stop()
        time.sleep(0.4)
        ok = self.start()
        if ok:
            self._wait_for_rpc()
        return ok

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.enabled:
                with self._lock:
                    proc = self._proc
                    dead = proc is None or proc.poll() is not None
                if dead:
                    log_path = getattr(self, "_stderr_log_path", None)
                    if log_path is not None and log_path.is_file():
                        try:
                            tail = log_path.read_bytes()[-4096:].decode("utf-8", errors="ignore").strip()
                            if tail:
                                self._last_error = tail.splitlines()[-1][:160]
                                log.error("HyperHDR exited: %s", self._last_error)
                        except Exception:
                            pass
                    self._crash_count += 1
                    self.state["ambilight_running"] = False
                    self._rpc_ok = False
                    if self._crash_count <= 3:
                        log.warning("HyperHDR sidecar stopped unexpectedly (%d/3) — restarting", self._crash_count)
                        self._spawn_process()
                    else:
                        log.error("HyperHDR crashed 3 times — pausing auto-restart (%s)", self._last_error)
                        self._stop_event.wait(30.0)
                        continue
                else:
                    self._crash_count = 0
                    self.poll_status()
            self._stop_event.wait(5.0)

    def poll_status(self) -> None:
        if not self.enabled:
            return
        info = self._client.get_server_info()
        if not info:
            self._rpc_ok = False
            self.state["wled_ok"] = False
            self._last_error = f"Brak odpowiedzi JSON-RPC :{self.port}"
            return
        self._rpc_ok = True
        self._last_error = ""
        self.state["wled_ok"] = True
        if isinstance(info.get("effects"), list):
            self._available_effects = [
                str(e.get("name")) for e in info["effects"] if isinstance(e, dict) and e.get("name")
            ]
        comps = {c.get("name"): bool(c.get("enabled")) for c in info.get("components", []) if isinstance(c, dict)}
        led_on = comps.get("LEDDEVICE", False) and comps.get("ALL", True)
        grab_on = comps.get("GRABBER", False) or comps.get("SYSTEMGRABBER", False)
        # Keep DeskLink's direct WLED brightness if we are controlling WLED directly over IP
        if self._wled_ip() and self.cfg.get("ambilight_transport") == "ip":
            bri = int(self.state["ambilight_brightness"])
        else:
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

        def _worker() -> None:
            hue = 0.0
            while not self._effect_stop.is_set() and not self._stop_event.is_set():
                if not self.state.get("ambilight_on", False):
                    break
                rf, gf, bf = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
                self._client.set_color(int(rf * 255), int(gf * 255), int(bf * 255), priority=50)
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
            # Disable VIDEOGRABBER (e.g. laptop webcam at priority 240) so SYSTEMGRABBER (245) wins!
            self._client.set_component("VIDEOGRABBER", False)
            self._client.set_component("GRABBER", True)
            self._client.set_component("SYSTEMGRABBER", True)
            self.state["ambilight_grabber"] = True
            wled_ip = self._wled_ip()
            if wled_ip:
                set_wled_http_brightness(wled_ip, int(self.state.get("ambilight_brightness", 100)))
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
        self.state["lg32_sync"] = val
        self.cfg["ambilight_sync_brightness"] = val
        payload = "ON" if val else "OFF"
        self._publish("ambilight_sync_brightness", payload, True)
        self._publish("lg32_sync", payload, True)
        if val and self.enabled:
            self.set_brightness(map_wled_brightness(self.state["bri_all"], self.cfg))
        self._on_ui_refresh()

    def on_screen_brightness_change(self, screen_pct: int) -> None:
        """Automatically mirror monitor brightness to LEDs using WLED multiplier/offset/min/max."""
        if not self.enabled or not self.state.get("ambilight_sync_brightness", True):
            return
        # Never send WLED HTTP brightness (lor:0) while Ambilight is turned off or paused by DPMS/suspend!
        if not self.state.get("ambilight_on", False) or self.state.get("ambilight_paused_by_display", False):
            return
        mapped = map_wled_brightness(screen_pct, self.cfg)
        self.set_brightness(mapped)

    def set_enabled_state(self, on: bool) -> bool:
        if not self.enabled:
            return False
        if not on:
            self._effect_stop.set()
        ok1 = self._client.set_component("ALL", on)
        ok2 = self._client.set_component("LEDDEVICE", on)
        wled_ip = self._wled_ip()
        ok_http = set_wled_http_power(wled_ip, bool(on)) if wled_ip else False
        if ok1 or ok2 or ok_http:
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
        if on:
            self._client.clear(priority=50)
            self._client.set_component("VIDEOGRABBER", False)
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
        ok_rpc = self._client.set_brightness(val)
        wled_ip = self._wled_ip()
        ok_http = set_wled_http_brightness(wled_ip, val) if wled_ip else False
        if ok_rpc or ok_http:
            self.state["ambilight_brightness"] = val
            self._publish("ambilight_brightness", str(val), True)
            self._on_ui_refresh()
            return True
        return False

    def _turn_off_for_power_event(self, reason: str) -> None:
        self._effect_stop.set()
        if self.state.get("ambilight_on"):
            self.state["ambilight_paused_by_display"] = True
        # Send direct WLED HTTP power-off (lor=2) FIRST so physical strip turns off
        # immediately before Windows/Linux freezes the network interface!
        wled_ip = self._wled_ip()
        if wled_ip:
            set_wled_http_power(wled_ip, False)
        self._client.set_component("LEDDEVICE", False)
        self.state["ambilight_on"] = False
        self._publish("ambilight", "OFF", True)
        log.info("Ambilight turned OFF (%s)", reason)

    def on_display_power_change(self, display_on: bool) -> None:
        if not self.enabled or not self.cfg.get("ambilight_auto_off_on_display_off", True):
            return
        if not display_on:
            self._turn_off_for_power_event("display turned OFF")
            return
        if self.state.get("ambilight_paused_by_display") and self.cfg.get("ambilight_auto_resume", True):
            self.state["ambilight_paused_by_display"] = False
            self._client.set_component("ALL", True)
            self._client.set_component("LEDDEVICE", True)
            wled_ip = self._wled_ip()
            if wled_ip:
                set_wled_http_power(wled_ip, True)
            self.state["ambilight_on"] = True
            if self.state.get("ambilight_mode") != "Ekran (Ambilight)":
                self.set_mode(self.state["ambilight_mode"])
            self._publish("ambilight", "ON", True)
            log.info("Ambilight resumed (display turned ON)")

    def on_suspend(self) -> None:
        """Turn off HyperHDR + physical WLED strip when sleeping, hibernating, or shutting down."""
        if not self.enabled or not self.cfg.get("ambilight_auto_off_on_display_off", True):
            return
        self._turn_off_for_power_event("before suspend/hibernate/shutdown")
