"""Thread-safe shared runtime state for DeskLink."""
from __future__ import annotations

import threading
from typing import Any


class AppState:
    """Centralized mutable state shared across MQTT, UI, Brightness, and Ambilight."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "bri_all": 100,
            "bri_laptop": 100,
            "bri_ext": 100,
            "has_laptop": False,
            "has_ext": False,
            "ext_name": "Monitor zew.",
            "monitors": 1,
            "volume": 25,
            "muted": False,
            "playing": False,
            "cpu_freq": None,
            "cpu": 0.0,
            "ram": 0.0,
            "gpu": 0.0,
            "gpu_vram": None,
            "gpu_freq": None,
            "gpu_power": None,
            "mb_temp": None,
            "cpu_temp": None,
            "gpu_temp": None,
            "disk_temp": None,
            "disk_speed": None,
            "net_down": None,
            "net_up": None,
            "wifi_speed": None,
            "battery": None,
            "fan_rpm": None,
            "cpu_power": None,
            "power_w": None,
            "ip": None,
            "mqtt_connected": False,
            "ha_enabled": True,
            "auto_brightness": True,
            "auto_paused": False,
            "lg32_sync": False,
            "display_on": True,
            "keep_awake_screen_off": False,
            "keep_awake": False,
            "contrast_ext": None,
            "monitor_values": {},  # {monitor_name: int}
            "tv_enabled": False,
            "tv_ok": False,
            "tv_contrast": 50,
            "tv_brightness": 50,
            "tv_color": 50,
            "tv_sharpness": 2,
            # Notifications & Voice
            "notifications_enabled": True,
            "notifications_muted": False,
            "notification_sounds": True,
            "voice_listening": False,
            "voice_ok": False,
            # Arylic LAN Bridge
            "arylic_enabled": False,
            "arylic_ok": False,
            "arylic_volume": 35,
            # Ambilight (HyperHDR sidecar + direct WLED)
            "ambilight_running": False,
            "ambilight_on": False,
            "ambilight_grabber": False,
            "ambilight_brightness": 100,
            "ambilight_sync_brightness": True,
            "ambilight_mode": "Ekran (Ambilight)",
            "ambilight_paused_by_display": False,
            "wled_ok": False,
        }

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value

    def update(self, values: dict[str, Any]) -> None:
        with self._lock:
            self._data.update(values)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)
