"""Abstract platform backend interfaces for DeskLink."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class MonitorInfo:
    index: int
    name: str
    method: str  # "wmi", "vcp", "kde", "sysfs", "ddcutil"
    is_internal: bool = False


@dataclass
class SensorProbeItem:
    sensor_id: str
    available: bool
    value: Any = None
    unit: Optional[str] = None
    source: str = "os"  # "os", "lhm", "sysfs", "rapl", "drm", "nvidia"
    requires_hardware_backend: bool = False
    reason: str = ""


@dataclass
class AudioState:
    volume: Optional[int] = None
    muted: Optional[bool] = None
    playing: bool = False


@dataclass
class NotificationRequest:
    title: str = "Home Assistant"
    message: str = ""
    sound: str = "default"  # "default", "chime", "alarm", "beep", "ding", "none", path, or URL
    urgency: str = "normal"  # "low", "normal", "critical"
    duration: int = 7
    popup: bool = False
    tag: str = ""
    chronometer: bool = False
    when: Optional[float] = None  # Unix timestamp (seconds) of target end time
    clear: bool = False
    progress: Optional[float] = None  # 0.0..1.0
    progress_text: str = ""  # e.g. "Pozostało 03:45"
    is_update: bool = False  # True on periodic live-countdown refresh ticks


@dataclass
class DdcMonitorCaps:
    index: int
    name: str
    caps_str: str = ""
    vcp_caps: dict[int, list[int]] = field(default_factory=dict)
    values: dict[int, tuple[int, int]] = field(default_factory=dict)


class PlatformBackend:
    """Base interface implemented by WindowsBackend and LinuxBackend."""

    platform_name: str = "generic"

    def __init__(self, cfg: dict):
        self.cfg = cfg

    # --- Lifecycle & single instance ---
    def ensure_single_instance(self) -> bool:
        return True

    def release_single_instance(self) -> None:
        pass

    def start_background_monitors(
        self,
        on_display_power: Callable[[bool], None],
        on_suspend: Callable[[], None],
        on_fn_brightness: Callable[[int, int], None],
    ) -> None:
        pass

    def stop(self) -> None:
        pass

    # --- Telemetry & Sensor Probing ---
    def configure_hardware_sensors(self, enabled_sensors: dict[str, bool]) -> None:
        """Lazily enable or unload hardware telemetry backends based on enabled sensors."""

    def read_basic_telemetry(self) -> dict[str, Any]:
        """Read lightweight OS telemetry (CPU, RAM, GPU basic, disks, net, uptime, battery, window)."""
        return {}

    def read_hardware_telemetry(self, enabled_sensors: dict[str, bool]) -> dict[str, Any]:
        """Read advanced hardware sensors ONLY for enabled sensors (zero overhead if none enabled)."""
        return {}

    def probe_all_sensors(self, include_hardware: bool = True) -> dict[str, SensorProbeItem]:
        """One-shot probe of all supported sensors on this machine (releases temporary hw handles after)."""
        return {}

    def get_active_window(self) -> str:
        return ""

    # --- Audio & Media ---
    def get_audio_state(self) -> AudioState:
        return AudioState()

    def set_volume(self, pct: int) -> None:
        pass

    def set_mute(self, mute: bool) -> None:
        pass

    def send_media_key(self, action: str) -> None:
        """action in {'play_pause', 'next', 'prev'}."""

    def start_audio_keepalive(self) -> None:
        pass

    def stop_audio_keepalive(self) -> None:
        pass

    # --- Display & DDC/CI ---
    def list_monitors(self) -> list[MonitorInfo]:
        return []

    def get_monitor_brightness(self, mon: MonitorInfo) -> Optional[int]:
        return None

    def set_monitor_brightness(self, mon: MonitorInfo, pct: int) -> bool:
        return False

    def ddc_probe_monitors(self) -> list[DdcMonitorCaps]:
        return []

    def ddc_set_vcp(self, mon_index: int, code: int, value: int) -> bool:
        return False

    def set_ext_contrast(self, pct: int) -> bool:
        return False

    # --- Input (Touchpad / Keyboard) ---
    def mouse_move(self, dx: int, dy: int) -> None:
        pass

    def mouse_click(self, btn: str = "left", double: bool = False) -> None:
        pass

    def mouse_button(self, btn: str, down: bool) -> None:
        pass

    def mouse_scroll(self, delta: int) -> None:
        pass

    def type_text(self, text: str) -> None:
        pass

    def press_special_key(self, name: str) -> None:
        pass

    # --- Power & Autostart ---
    def apply_keep_awake(self, enabled: bool) -> None:
        pass

    def screen_off(self) -> None:
        pass

    def lock_screen(self) -> None:
        pass

    def suspend(self, hibernate: bool = False) -> None:
        pass

    def can_hibernate(self) -> bool:
        return True

    def restart_os(self) -> None:
        pass

    def shutdown_os(self) -> None:
        pass

    def get_autostart_enabled(self) -> bool:
        return False

    def set_autostart_enabled(self, enabled: bool) -> bool:
        return False

    # --- Notifications & Sounds ---
    def show_notification(self, req: NotificationRequest) -> bool:
        return False

    def close_notification(self, tag: str) -> bool:
        return False

    def play_sound(self, sound: str) -> bool:
        return False
