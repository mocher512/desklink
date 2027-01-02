"""Configuration management, paths, and WinLink v2 -> DeskLink migration."""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from desklink import __version__
from desklink.sensors import SENSOR_CATALOG, default_enabled_sensors

log = logging.getLogger("desklink.config")

_CONFIG_LOCK = threading.RLock()


def clean_subprocess_env(
    extra: dict[str, str] | None = None,
    *,
    c_locale: bool = False,
) -> dict[str, str]:
    """Return an environment safe for spawning system binaries from PyInstaller bundles."""
    env = os.environ.copy()
    if sys.platform != "win32":
        orig_ld = env.get("LD_LIBRARY_PATH_ORIG")
        if orig_ld is not None:
            if orig_ld:
                env["LD_LIBRARY_PATH"] = orig_ld
            else:
                env.pop("LD_LIBRARY_PATH", None)
        elif getattr(sys, "frozen", False):
            meipass = getattr(sys, "_MEIPASS", "") or ""
            cur_ld = env.get("LD_LIBRARY_PATH", "")
            if cur_ld and meipass:
                kept = [p for p in cur_ld.split(":") if p and not p.startswith(meipass)]
                if kept:
                    env["LD_LIBRARY_PATH"] = ":".join(kept)
                else:
                    env.pop("LD_LIBRARY_PATH", None)
            elif cur_ld and "_internal" in cur_ld:
                env.pop("LD_LIBRARY_PATH", None)
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    if c_locale:
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
    if extra:
        env.update(extra)
    return env


def get_app_dir() -> Path:
    """Writable directory next to the executable (frozen) or current working dir / project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def get_bundle_dir() -> Path:
    """Directory containing bundled read-only assets/vendor binaries."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def get_vendor_dir() -> Path:
    """Locate vendor/ directory (next to exe first, then inside bundle)."""
    app_vendor = get_app_dir() / "vendor"
    if app_vendor.exists():
        return app_vendor
    bundle_vendor = get_bundle_dir() / "vendor"
    if bundle_vendor.exists():
        return bundle_vendor
    return app_vendor


def default_config() -> dict[str, Any]:
    default_sens = default_enabled_sensors()
    return {
        "ha_enabled": True,  # False -> 100% standalone mode (no MQTT, no red HA error!)
        "host": "192.168.1.70",
        "port": 1883,
        "user": "",
        "password": "",
        "ha_url": "",  # Optional http://192.168.1.70:8123 for HA Assist WebSocket
        "ha_token": "",  # Optional Long-Lived Access Token for HA Assist
        "device_name": socket.gethostname(),
        "mqtt_namespace": "auto",  # "auto" -> "winlink" on Windows, "desklink" on Linux
        "poll_interval": 1,
        "audio_keepalive": True,
        "auto_brightness": False,
        "remote_input": True,
        "remote_port": 8765,
        "notifications_enabled": True,
        "notifications_muted": False,
        "notification_sounds": True,
        "ambilight_enabled": False,
        "ambilight_port": 8090,
        "ambilight_auto_off_on_display_off": True,
        "ambilight_auto_resume": True,
        "ambilight_sync_brightness": True,
        "ambilight_mode": "Ekran (Ambilight)",
        "ambilight_transport": "webui",  # "usb" (Adalight COM/tty), "ip" (WLED IP), or "webui" (manual)
        "ambilight_usb_port": "",
        "ambilight_usb_baudrate": 115200,
        "ambilight_wled_ip": "",
        "ambilight_fps": 30,
        "wled_bri_multiplier": 1.0,
        "wled_bri_offset": 0,
        "wled_bri_min": 5,
        "wled_bri_max": 100,
        "bri_ext_offset": 0,
        "bri_ext_multiplier": 1.0,
        "bri_ext_min": 0,
        "bri_ext_max": 100,
        "bri_laptop_min": 0,
        "bri_laptop_max": 100,
        "bri_sys_min": 0,
        "bri_sys_max": 100,
        "sync_laptop_keys": True,
        "monitor_sync_map": {},  # {monitor_name: bool} — default True when absent
        "monitor_calibrations": {},  # {monitor_name: {multiplier, offset, min, max}}
        # Direct TV (LAN / JointSpace — works 100% without HA, optional MQTT sync)
        "tv_enabled": False,
        "tv_ip": "",
        "tv_name": "Telewizor",
        "tv_user": "",
        "tv_pass": "",
        "tv_use_contrast_as_brightness": True,
        "tv_sync_with_screens": False,
        "tv_multiplier": 1.0,
        "tv_offset": 0,
        "tv_min": 10,
        "tv_max": 100,
        "tv_mqtt_prefix": "",
        # Direct Arylic Audio Bridge (100% pass-through + 1:1 LAN volume sync)
        "arylic_enabled": False,
        "arylic_ip": "",
        "arylic_virtual_100": True,
        "arylic_physical_device": "",
        # Home Assistant Voice Output (TTS) & Input (Assist mic via RMB on tray)
        "voice_tts_enabled": False,
        "voice_assist_enabled": False,
        "voice_output_device": "",
        "voice_input_device": "",
        "voice_pipeline_id": "",
        "voice_pipeline_name": "",
        # Dual sensor control: ui_sensors (local app preview) vs enabled_sensors (sent to HA)
        "enabled_sensors": dict(default_sens),
        "ui_sensors": dict(default_sens),
        # Per-sensor polling/reporting overrides: {sid: {max_age: int, fast_change: bool, delta: float}}
        "sensor_default_max_age": 30,
        "sensor_overrides": {},
    }


def _migrate_legacy_sensor_flags(raw: dict[str, Any]) -> dict[str, bool]:
    """Migrate WinLink v2 boolean flags (lhm_enabled, send_temps, etc.) into per-sensor enabled_sensors."""
    sensors = default_enabled_sensors()
    if isinstance(raw.get("enabled_sensors"), dict):
        for spec in SENSOR_CATALOG:
            if spec.id in raw["enabled_sensors"]:
                sensors[spec.id] = bool(raw["enabled_sensors"][spec.id])
        return sensors

    # Legacy WinLink v2 config without enabled_sensors map
    lhm_on = bool(raw.get("lhm_enabled", False))
    send_temps = bool(raw.get("send_temps", True))
    send_power = bool(raw.get("send_power", True))
    send_net = bool(raw.get("send_network", True))
    send_disk = bool(raw.get("send_disk", True))
    send_win = bool(raw.get("send_window", True))

    sensors["active_window"] = send_win
    for sid in ("disk_c", "disk_all", "disk_speed"):
        sensors[sid] = send_disk
    for sid in ("net_down", "net_up", "wifi_speed"):
        sensors[sid] = send_net
    for sid in ("cpu_temp", "gpu_temp", "gpu_vram", "gpu_freq", "disk_temp", "mb_temp", "fan_rpm"):
        sensors[sid] = lhm_on and send_temps
    for sid in ("cpu_power", "gpu_power"):
        sensors[sid] = lhm_on and send_power
    sensors["power_w"] = lhm_on and send_power
    return sensors


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (get_app_dir() / "config.json")
    cfg = default_config()
    with _CONFIG_LOCK:
        try:
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    cfg.update(raw)
                    cfg["enabled_sensors"] = _migrate_legacy_sensor_flags(raw)
                    if isinstance(raw.get("ui_sensors"), dict):
                        ui_s = dict(cfg["enabled_sensors"])
                        for spec in SENSOR_CATALOG:
                            if spec.id in raw["ui_sensors"]:
                                ui_s[spec.id] = bool(raw["ui_sensors"][spec.id])
                        cfg["ui_sensors"] = ui_s
                    else:
                        cfg["ui_sensors"] = dict(cfg["enabled_sensors"])
        except Exception as ex:
            log.error("Config load error (%s): %s", path, ex)
    if not str(cfg.get("device_name") or "").strip():
        cfg["device_name"] = socket.gethostname()
    return cfg


def save_config(cfg: dict[str, Any], config_path: Path | None = None) -> Path:
    path = config_path or (get_app_dir() / "config.json")
    data = json.dumps(cfg, indent=2, ensure_ascii=False)
    with _CONFIG_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tf.write(data)
                tf.flush()
                tmp_path = Path(tf.name)
            os.replace(tmp_path, path)
            tmp_path = None
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            path.write_text(data, encoding="utf-8")
    return path


def update_config(updates: dict[str, Any], config_path: Path | None = None) -> dict[str, Any]:
    """Load config from disk, merge `updates`, save back, and return the updated dict."""
    with _CONFIG_LOCK:
        disk = load_config(config_path)
        disk.update(updates)
        save_config(disk, config_path)
        return disk


def resolve_identity(cfg: dict[str, Any]) -> dict[str, Any]:
    """Compute Home Assistant MQTT device identity with 100% WinLink backward compatibility on Windows."""
    hostname = str(cfg.get("device_name") or socket.gethostname()).strip() or socket.gethostname()
    slug = re.sub(r"[^a-z0-9]+", "_", hostname.lower()).strip("_") or "pc"
    ns_cfg = str(cfg.get("mqtt_namespace") or "auto").strip().lower()
    if ns_cfg in ("", "auto"):
        namespace = "winlink" if sys.platform == "win32" else "desklink"
    else:
        namespace = re.sub(r"[^a-z0-9_]+", "", ns_cfg) or "desklink"

    dev_id = f"{namespace}_{slug}"
    brand = "WinLink" if namespace == "winlink" else "DeskLink"
    dev_name = f"{hostname} {brand}"
    prefix = f"{namespace}/{slug}"
    avail_topic = f"{prefix}/status"
    os_label = "Windows" if sys.platform == "win32" else "Linux"

    device_info = {
        "identifiers": [dev_id],
        "name": dev_name,
        "manufacturer": "DeskLink" if namespace != "winlink" else "WinLink",
        "model": f"{os_label} MQTT + Tray Agent ({hostname})",
        "sw_version": __version__,
    }
    return {
        "hostname": hostname,
        "slug": slug,
        "namespace": namespace,
        "dev_id": dev_id,
        "dev_name": dev_name,
        "prefix": prefix,
        "disc_prefix": "homeassistant",
        "avail_topic": avail_topic,
        "device_info": device_info,
    }
