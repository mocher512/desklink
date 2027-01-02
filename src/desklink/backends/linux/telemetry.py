"""100% native Linux kernel hardware telemetry (hwmon, powercap/intel-rapl, power_supply, drm, nvidia-smi)."""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("desklink.linux.telemetry")

HWMON_ROOT = Path("/sys/class/hwmon")
RAPL_ROOT = Path("/sys/class/powercap")
PSY_ROOT = Path("/sys/class/power_supply")
DRM_ROOT = Path("/sys/class/drm")


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except Exception:
        return None


def _read_int(path: Path) -> Optional[int]:
    txt = _read_text(path)
    if txt is None:
        return None
    try:
        return int(txt)
    except Exception:
        return None


class RaplReader:
    """Computes live power (Watts) from /sys/class/powercap/intel-rapl energy_uj counters."""

    def __init__(self, root: Path = RAPL_ROOT) -> None:
        self._root = root
        self._prev: dict[str, tuple[int, float]] = {}

    def read_watts(self) -> dict[str, Optional[float]]:
        out: dict[str, Optional[float]] = {"cpu_power": None, "psys_power": None}
        if not self._root.exists():
            return out
        now = time.monotonic()
        for zone in sorted(self._root.glob("intel-rapl:*")):
            name = (_read_text(zone / "name") or "").lower()
            energy = _read_int(zone / "energy_uj")
            if energy is None:
                continue
            max_e = _read_int(zone / "max_energy_range_uj") or 0
            key = str(zone)
            prev = self._prev.get(key)
            self._prev[key] = (energy, now)
            if prev is None:
                continue
            pe, pt = prev
            dt = now - pt
            if dt <= 0.05:
                continue
            diff = energy - pe
            if diff < 0 and max_e > 0:
                diff += max_e
            if diff < 0:
                continue
            watts = round((diff / 1_000_000.0) / dt, 1)
            if name in ("package-0", "package") and out["cpu_power"] is None:
                out["cpu_power"] = watts
            elif name == "psys" and out["psys_power"] is None:
                out["psys_power"] = watts
        return out


def read_hwmon(groups: set[str], root: Path = HWMON_ROOT) -> dict[str, Any]:
    out: dict[str, Any] = {
        "cpu_temp": None,
        "gpu_temp": None,
        "disk_temp": None,
        "mb_temp": None,
        "fan_rpm": None,
        "gpu_power": None,
    }
    if not root.exists():
        return out

    want_cpu = "cpu" in groups
    want_gpu = "gpu" in groups
    want_storage = "storage" in groups
    want_mb = "motherboard" in groups

    cpu_fallback: Optional[float] = None
    gpu_fallback: Optional[float] = None

    for hw in sorted(root.glob("hwmon*")):
        driver = (_read_text(hw / "name") or "").lower()
        is_cpu = any(k in driver for k in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"))
        is_gpu = any(k in driver for k in ("amdgpu", "nouveau", "i915", "xe", "radeon"))
        is_disk = any(k in driver for k in ("nvme", "drivetemp", "sata"))
        is_non_mb = any(k in driver for k in ("iwlwifi", "mt79", "ath", "rtw", "bat", "ucsi", "spd5118", "hid"))
        is_mb = not (is_cpu or is_gpu or is_disk or is_non_mb)

        if (is_cpu and not want_cpu) and not want_mb:
            continue

        # Temperatures
        for tf in sorted(hw.glob("temp*_input")):
            raw = _read_int(tf)
            if raw is None or raw <= 0:
                continue
            temp_c = round(raw / 1000.0, 1)
            if temp_c <= 0 or temp_c >= 125:
                continue
            label = (_read_text(tf.with_name(tf.name.replace("_input", "_label"))) or "").lower()
            if is_cpu and want_cpu:
                if any(k in label for k in ("package", "tctl", "tdie")):
                    if out["cpu_temp"] is None:
                        out["cpu_temp"] = temp_c
                elif cpu_fallback is None and ("core 0" in label or not label):
                    cpu_fallback = temp_c
            elif is_gpu and want_gpu:
                if any(k in label for k in ("edge", "junction", "core")):
                    if out["gpu_temp"] is None:
                        out["gpu_temp"] = temp_c
                elif gpu_fallback is None:
                    gpu_fallback = temp_c
            elif is_disk and want_storage and temp_c < 95.0:
                out["disk_temp"] = round(max(out["disk_temp"] or 0.0, temp_c), 1)
            elif is_mb and want_mb and out["mb_temp"] is None:
                if any(k in label for k in ("systin", "temp1", "mb", "board", "pch", "system")) or not label:
                    out["mb_temp"] = temp_c

        # Fans
        if want_mb and out["fan_rpm"] is None:
            for ff in sorted(hw.glob("fan*_input")):
                rpm = _read_int(ff)
                if rpm is not None and rpm > 0:
                    out["fan_rpm"] = rpm
                    break

        # GPU power from amdgpu/radeon hwmon
        if is_gpu and want_gpu and out["gpu_power"] is None:
            for pf in (hw / "power1_average", hw / "power1_input"):
                uw = _read_int(pf)
                if uw is not None and uw > 0:
                    out["gpu_power"] = round(uw / 1_000_000.0, 1)
                    break

    if out["cpu_temp"] is None and cpu_fallback is not None:
        out["cpu_temp"] = cpu_fallback
    if out["gpu_temp"] is None and gpu_fallback is not None:
        out["gpu_temp"] = gpu_fallback

    return out


def read_battery_power(root: Path = PSY_ROOT) -> Optional[float]:
    if not root.exists():
        return None
    for bat in sorted(root.glob("BAT*")):
        p_uw = _read_int(bat / "power_now")
        if p_uw is not None and p_uw > 0:
            return round(p_uw / 1_000_000.0, 1)
        c_ua = _read_int(bat / "current_now")
        v_uv = _read_int(bat / "voltage_now")
        if c_ua and v_uv:
            return round(abs(c_ua * v_uv) / 1e12, 1)
    return None


def read_drm_gpu(root: Path = DRM_ROOT) -> dict[str, Any]:
    out: dict[str, Any] = {"gpu": None, "gpu_vram": None, "gpu_freq": None}
    if not root.exists():
        return out
    for card in sorted(root.glob("card[0-9]")):
        dev = card / "device"
        busy = _read_int(dev / "gpu_busy_percent")
        if busy is not None and out["gpu"] is None:
            out["gpu"] = round(float(busy), 1)
        v_used = _read_int(dev / "mem_info_vram_used")
        v_tot = _read_int(dev / "mem_info_vram_total")
        if v_used is not None and v_tot and v_tot > 0 and out["gpu_vram"] is None:
            out["gpu_vram"] = round(min(100.0, (v_used / v_tot) * 100.0), 1)
        sclk = _read_text(dev / "pp_dpm_sclk")
        if sclk and out["gpu_freq"] is None:
            for line in sclk.splitlines():
                if "*" in line:
                    m = re.search(r"(\d+)\s*Mhz", line, re.IGNORECASE)
                    if m:
                        out["gpu_freq"] = round(int(m.group(1)) / 1000.0, 2)
                        break
        gt_mhz = _read_int(card / "gt_cur_freq_mhz")
        if gt_mhz and out["gpu_freq"] is None:
            out["gpu_freq"] = round(gt_mhz / 1000.0, 2)
    return out


def read_nvidia_smi() -> dict[str, Any]:
    out: dict[str, Any] = {"gpu": None, "gpu_temp": None, "gpu_vram": None, "gpu_freq": None, "gpu_power": None}
    if not shutil.which("nvidia-smi"):
        return out
    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,temperature.gpu,memory.used,memory.total,clocks.current.graphics,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return out
        parts = [p.strip() for p in res.stdout.splitlines()[0].split(",")]
        if len(parts) >= 6:
            def _f(s: str) -> Optional[float]:
                try:
                    return float(s)
                except Exception:
                    return None

            u, t, mu, mt, clk, pwr = (_f(x) for x in parts[:6])
            if u is not None:
                out["gpu"] = round(u, 1)
            if t is not None:
                out["gpu_temp"] = round(t, 1)
            if mu is not None and mt and mt > 0:
                out["gpu_vram"] = round(min(100.0, (mu / mt) * 100.0), 1)
            if clk is not None and clk > 0:
                out["gpu_freq"] = round(clk / 1000.0, 2)
            if pwr is not None and pwr >= 0:
                out["gpu_power"] = round(pwr, 1)
    except Exception:
        pass
    return out
