"""Sensor catalog and selective hardware-group resolver for DeskLink."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class SensorSpec:
    id: str
    name: str
    icon: str
    unit: Optional[str] = None
    device_class: Optional[str] = None
    delta: Optional[float] = None
    active_min: Optional[float] = None
    max_age: float = 60.0
    requires_hardware_backend: bool = False
    hw_group: Optional[str] = None  # "cpu", "gpu", "motherboard", "storage", "battery"
    default_enabled: bool = True
    category: str = "system"  # "system", "hardware", "network", "storage", "power"


SENSOR_CATALOG: tuple[SensorSpec, ...] = (
    # Lightweight OS / basic sensors (zero extra libraries, always fast)
    SensorSpec("cpu", "CPU", "mdi:cpu-64-bit", "%", None, delta=5.0, max_age=60.0, default_enabled=True, category="system"),
    SensorSpec("cpu_freq", "Taktowanie CPU", "mdi:speedometer", "GHz", "frequency", delta=0.25, max_age=60.0, default_enabled=True, category="system"),
    SensorSpec("ram", "RAM", "mdi:memory", "%", None, delta=2.0, max_age=60.0, default_enabled=True, category="system"),
    SensorSpec("gpu", "GPU", "mdi:expansion-card", "%", None, delta=5.0, max_age=60.0, default_enabled=True, category="system"),
    SensorSpec("active_window", "Aktywne okno", "mdi:application", None, None, delta=None, max_age=60.0, default_enabled=True, category="system"),
    SensorSpec("uptime", "Czas pracy", "mdi:clock-outline", "h", None, delta=0.1, max_age=120.0, default_enabled=True, category="system"),
    SensorSpec("monitors", "Liczba ekranów", "mdi:monitor-multiple", None, None, delta=1.0, max_age=60.0, default_enabled=True, category="system"),
    SensorSpec("battery", "Bateria", "mdi:battery", "%", "battery", delta=1.0, max_age=120.0, default_enabled=True, category="power"),
    SensorSpec("disk_c", "Dysk główny", "mdi:harddisk", "%", None, delta=0.5, max_age=300.0, default_enabled=True, category="storage"),
    SensorSpec("disk_all", "Zajętość dysków", "mdi:harddisk", None, None, delta=None, max_age=300.0, default_enabled=True, category="storage"),
    SensorSpec("disk_speed", "Prędkość dysków", "mdi:gauge", "MB/s", None, delta=5.0, max_age=30.0, default_enabled=True, category="storage"),
    SensorSpec("net_down", "Pobieranie", "mdi:download-network", "Mbit/s", None, delta=2.0, active_min=3.0, max_age=30.0, default_enabled=True, category="network"),
    SensorSpec("net_up", "Wysyłanie", "mdi:upload-network", "Mbit/s", None, delta=2.0, active_min=3.0, max_age=30.0, default_enabled=True, category="network"),
    SensorSpec("wifi_speed", "Prędkość łącza", "mdi:wifi-arrow-up-down", "Mbps", None, delta=50.0, max_age=120.0, default_enabled=True, category="network"),
    SensorSpec("ip", "Adres IP", "mdi:ip-network", None, None, delta=None, max_age=300.0, default_enabled=True, category="network"),
    # Advanced hardware sensors (lazy-loaded: LibreHardwareMonitorLib.dll on Windows, hwmon/RAPL/drm on Linux)
    SensorSpec("cpu_temp", "Temp. CPU", "mdi:thermometer", "°C", "temperature", delta=2.0, max_age=60.0, requires_hardware_backend=True, hw_group="cpu", default_enabled=False, category="hardware"),
    SensorSpec("cpu_power", "Moc CPU", "mdi:lightning-bolt", "W", "power", delta=3.0, max_age=60.0, requires_hardware_backend=True, hw_group="cpu", default_enabled=False, category="power"),
    SensorSpec("gpu_temp", "Temp. GPU", "mdi:thermometer", "°C", "temperature", delta=2.0, max_age=60.0, requires_hardware_backend=True, hw_group="gpu", default_enabled=False, category="hardware"),
    SensorSpec("gpu_vram", "Użycie VRAM", "mdi:memory", "%", None, delta=2.0, max_age=60.0, requires_hardware_backend=True, hw_group="gpu", default_enabled=False, category="hardware"),
    SensorSpec("gpu_freq", "Taktowanie GPU", "mdi:speedometer", "GHz", "frequency", delta=0.25, max_age=60.0, requires_hardware_backend=True, hw_group="gpu", default_enabled=False, category="hardware"),
    SensorSpec("gpu_power", "Moc GPU", "mdi:lightning-bolt", "W", "power", delta=3.0, max_age=60.0, requires_hardware_backend=True, hw_group="gpu", default_enabled=False, category="power"),
    SensorSpec("disk_temp", "Temp. Dysku", "mdi:harddisk", "°C", "temperature", delta=2.0, max_age=60.0, requires_hardware_backend=True, hw_group="storage", default_enabled=False, category="hardware"),
    SensorSpec("mb_temp", "Temp. Płyty", "mdi:motherboard", "°C", "temperature", delta=2.0, max_age=60.0, requires_hardware_backend=True, hw_group="motherboard", default_enabled=False, category="hardware"),
    SensorSpec("fan_rpm", "Wentylator", "mdi:fan", "RPM", None, delta=150.0, max_age=60.0, requires_hardware_backend=True, hw_group="motherboard", default_enabled=False, category="hardware"),
    SensorSpec("power_w", "Moc całości", "mdi:flash", "W", "power", delta=3.0, max_age=60.0, requires_hardware_backend=True, hw_group="power_total", default_enabled=False, category="power"),
)

SENSOR_BY_ID: dict[str, SensorSpec] = {s.id: s for s in SENSOR_CATALOG}


def default_enabled_sensors() -> dict[str, bool]:
    return {s.id: s.default_enabled for s in SENSOR_CATALOG}


def needs_hardware_backend(enabled_sensors: dict[str, bool]) -> bool:
    """Return True only if at least one enabled sensor requires the hardware telemetry backend."""
    return any(
        bool(enabled_sensors.get(s.id, False))
        for s in SENSOR_CATALOG
        if s.requires_hardware_backend
    )


def get_required_hw_groups(enabled_sensors: dict[str, bool]) -> set[str]:
    """Return minimal set of hardware groups needed (e.g. {'cpu'} if only cpu_temp is enabled)."""
    groups: set[str] = set()
    for s in SENSOR_CATALOG:
        if not s.requires_hardware_backend or not enabled_sensors.get(s.id, False):
            continue
        if s.hw_group == "power_total":
            groups.update({"cpu", "gpu", "battery"})
        elif s.hw_group:
            groups.add(s.hw_group)
    return groups
