"""Cross-platform brightness controller with 2-monitor calibration, circadian mode & TV OLED bridge."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from desklink.backends.base import MonitorInfo, PlatformBackend
from desklink.config import update_config
from desklink.state import AppState

log = logging.getLogger("desklink.brightness")


def get_brightness_calibration(cfg: dict) -> dict:
    """Return sanitized 2-monitor brightness calibration parameters."""
    def _clamp_int(key: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(round(float(cfg.get(key, default))))))
        except Exception:
            return default

    try:
        ext_mult = max(0.1, min(3.0, float(cfg.get("bri_ext_multiplier", 1.0))))
    except Exception:
        ext_mult = 1.0

    def _clamp_pair(lo_key: str, hi_key: str) -> tuple[int, int]:
        lo = _clamp_int(lo_key, 0, 0, 100)
        hi = _clamp_int(hi_key, 100, 0, 100)
        return (hi, lo) if lo > hi else (lo, hi)

    ext_off = _clamp_int("bri_ext_offset", 0, -100, 100)
    ext_min, ext_max = _clamp_pair("bri_ext_min", "bri_ext_max")
    lap_min, lap_max = _clamp_pair("bri_laptop_min", "bri_laptop_max")
    sys_min, sys_max = _clamp_pair("bri_sys_min", "bri_sys_max")

    return {
        "ext_offset": ext_off,
        "ext_multiplier": round(ext_mult, 3),
        "ext_min": ext_min,
        "ext_max": ext_max,
        "laptop_min": lap_min,
        "laptop_max": lap_max,
        "sys_min": sys_min,
        "sys_max": sys_max,
    }


def is_brightness_calibration_active(cal: dict) -> bool:
    return not (
        cal["ext_offset"] == 0
        and abs(cal["ext_multiplier"] - 1.0) < 1e-6
        and cal["ext_min"] == 0
        and cal["ext_max"] == 100
        and cal["laptop_min"] == 0
        and cal["laptop_max"] == 100
        and cal["sys_min"] == 0
        and cal["sys_max"] == 100
    )


def map_brightness(master_pct: int, cal: dict) -> tuple[int, int]:
    """Map master brightness (0-100) to (laptop_pct, ext_pct)."""
    m = max(0, min(100, int(round(float(master_pct)))))
    lap = max(cal["laptop_min"], min(cal["laptop_max"], m))
    raw_ext = round(m * cal["ext_multiplier"] + cal["ext_offset"])
    ext = max(cal["ext_min"], min(cal["ext_max"], int(raw_ext)))
    return lap, ext


def compute_circadian_brightness(lt: time.struct_time | None = None) -> int:
    t = lt or time.localtime()
    h = t.tm_hour + t.tm_min / 60.0
    if h < 6.5 or h >= 23.0:
        return 4
    if h < 9.5:
        return round(4 + (h - 6.5) / 3.0 * 86)
    if h < 17.0:
        return 90
    return round(90 - (h - 17.0) / 6.0 * 86)


class BrightnessController:
    """Manages internal + external monitor brightness, calibration, auto-brightness & TV OLED MQTT."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        backend: PlatformBackend,
        publish_fn: Callable[[str, str, bool], None],
        on_ui_refresh: Callable[[], None],
        config_path=None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.backend = backend
        self._publish = publish_fn
        self._on_ui_refresh = on_ui_refresh
        self._config_path = config_path
        self._lock = threading.Lock()
        self._vcp_backoff_until: dict[str, float] = {}
        self.last_write_ts: float = 0.0
        self.on_brightness_changed: Optional[Callable[[int], None]] = None
        self._smooth_lock = threading.Lock()
        self._smooth_target: Optional[int] = None
        self._smooth_seq: int = 0
        self._smooth_need_persist_auto = False
        self._fast_event = threading.Event()
        self._ext_event = threading.Event()
        self._smooth_started = False

    def calibration(self) -> dict:
        return get_brightness_calibration(self.cfg)

    def save_calibration(self, cal: dict) -> dict:
        cur = self.calibration()
        clean = get_brightness_calibration(
            {
                "bri_ext_offset": cal.get("ext_offset", cur["ext_offset"]),
                "bri_ext_multiplier": cal.get("ext_multiplier", cur["ext_multiplier"]),
                "bri_ext_min": cal.get("ext_min", cur["ext_min"]),
                "bri_ext_max": cal.get("ext_max", cur["ext_max"]),
                "bri_laptop_min": cal.get("laptop_min", cur["laptop_min"]),
                "bri_laptop_max": cal.get("laptop_max", cur["laptop_max"]),
                "bri_sys_min": cal.get("sys_min", cur["sys_min"]),
                "bri_sys_max": cal.get("sys_max", cur["sys_max"]),
            }
        )
        updates = {
            "bri_ext_offset": clean["ext_offset"],
            "bri_ext_multiplier": clean["ext_multiplier"],
            "bri_ext_min": clean["ext_min"],
            "bri_ext_max": clean["ext_max"],
            "bri_laptop_min": clean["laptop_min"],
            "bri_laptop_max": clean["laptop_max"],
            "bri_sys_min": clean["sys_min"],
            "bri_sys_max": clean["sys_max"],
        }
        self.cfg.update(updates)
        try:
            update_config(updates, self._config_path)
        except Exception as ex:
            log.error("Save brightness calibration error: %s", ex)
        self._publish("bri_sys_min", str(clean["sys_min"]), True)
        self._publish("bri_sys_max", str(clean["sys_max"]), True)
        return clean

    def _split_monitors(self) -> tuple[Optional[MonitorInfo], list[MonitorInfo], str, list[MonitorInfo]]:
        mons = self.backend.list_monitors()
        laptop_mon = None
        ext_mons: list[MonitorInfo] = []
        for m in mons:
            if m.is_internal:
                if laptop_mon is None:
                    laptop_mon = m
            else:
                ext_mons.append(m)
        ext_name = ext_mons[0].name if ext_mons else "Monitor zew."
        return laptop_mon, ext_mons, ext_name, mons

    def _mon_key(self, m: MonitorInfo) -> str:
        return f"{m.method}:{m.index}:{m.name}"

    def _read_mon(self, m: MonitorInfo) -> Optional[int]:
        is_ext = not m.is_internal
        key = self._mon_key(m)
        if is_ext and time.monotonic() < self._vcp_backoff_until.get(key, 0.0):
            return None
        val = self.backend.get_monitor_brightness(m)
        if val is None and is_ext:
            self._vcp_backoff_until[key] = time.monotonic() + 60.0
        elif val is not None and is_ext:
            self._vcp_backoff_until.pop(key, None)
        return val

    def _write_mon(self, m: MonitorInfo, pct: int) -> bool:
        is_ext = not m.is_internal
        key = self._mon_key(m)
        ok = self.backend.set_monitor_brightness(m, pct)
        if ok and is_ext:
            self._vcp_backoff_until.pop(key, None)
        elif not ok and is_ext:
            self._vcp_backoff_until[key] = time.monotonic() + 30.0
        return ok

    def read_brightness(self) -> tuple[Optional[int], Optional[int], Optional[int], int]:
        if (time.monotonic() - self.last_write_ts) < 4.0:
            return (
                self.state["bri_all"],
                self.state["bri_laptop"] if self.state["has_laptop"] else None,
                self.state["bri_ext"] if self.state["has_ext"] else None,
                self.state["monitors"],
            )
        with self._lock:
            laptop_mon, ext_mons, ext_name, infos = self._split_monitors()
            self.state["has_laptop"] = laptop_mon is not None
            self.state["has_ext"] = len(ext_mons) > 0
            self.state["ext_name"] = ext_name
            laptop_v = self._read_mon(laptop_mon) if laptop_mon is not None else None
            ext_vals = [v for v in (self._read_mon(m) for m in ext_mons) if v is not None]
            ext_v = round(sum(ext_vals) / len(ext_vals)) if ext_vals else None
            vals = [x for x in (laptop_v, ext_v) if x is not None]
            cal = self.calibration()
            if is_brightness_calibration_active(cal) and vals:
                exp_lap, exp_ext = map_brightness(self.state["bri_all"], cal)
                lap_ok = laptop_v is None or abs(laptop_v - exp_lap) <= 1
                ext_ok = ext_v is None or abs(ext_v - exp_ext) <= 1
                if lap_ok and ext_ok:
                    all_v = self.state["bri_all"]
                elif laptop_v is not None and cal["laptop_min"] < laptop_v < cal["laptop_max"]:
                    all_v = laptop_v
                elif ext_v is not None and cal["ext_min"] < ext_v < cal["ext_max"] and cal["ext_multiplier"] > 0:
                    all_v = max(0, min(100, round((ext_v - cal["ext_offset"]) / cal["ext_multiplier"])))
                else:
                    all_v = round(sum(vals) / len(vals))
            else:
                all_v = round(sum(vals) / len(vals)) if vals else self.state["bri_all"]
            if laptop_v is not None:
                self.state["bri_laptop"] = laptop_v
            if ext_v is not None:
                self.state["bri_ext"] = ext_v
            if all_v is not None:
                self.state["bri_all"] = all_v
            self.state["monitors"] = max(1, len(infos))
            self._on_ui_refresh()
            return all_v, laptop_v, ext_v, self.state["monitors"]

    def _is_mon_synced(self, mon_name: str) -> bool:
        smap = self.cfg.get("monitor_sync_map")
        if isinstance(smap, dict) and mon_name in smap:
            return bool(smap[mon_name])
        return True

    def _map_for_mon(self, mon: MonitorInfo, pct: int, cal: dict) -> int:
        cals = self.cfg.get("monitor_calibrations")
        if isinstance(cals, dict) and isinstance(cals.get(mon.name), dict):
            mc = cals[mon.name]
            mul = float(mc.get("multiplier", 1.0) or 1.0)
            off = int(mc.get("offset", 0) or 0)
            mn = max(0, min(100, int(mc.get("min", 0) or 0)))
            mx = max(mn, min(100, int(mc.get("max", 100) or 100)))
            return max(mn, min(mx, int(round(pct * mul + off))))
        lap_pct, ext_pct = map_brightness(pct, cal)
        return lap_pct if mon.is_internal else ext_pct

    def _ensure_smooth_workers(self) -> None:
        if self._smooth_started:
            return
        self._smooth_started = True
        self._notify_event = threading.Event()
        self._notify_val: Optional[int] = None
        threading.Thread(target=self._smooth_fast_worker, name="bri-fast", daemon=True).start()
        threading.Thread(target=self._smooth_ext_worker, name="bri-ext", daemon=True).start()
        threading.Thread(target=self._smooth_notify_worker, name="bri-notify", daemon=True).start()

    def _notify_changed(self, val: int) -> None:
        if self.on_brightness_changed is not None:
            try:
                self.on_brightness_changed(val)
            except Exception:
                pass

    def _smooth_notify_worker(self) -> None:
        while True:
            self._notify_event.wait(timeout=30.0)
            self._notify_event.clear()
            time.sleep(0.08)
            with self._smooth_lock:
                val = self._notify_val
                self._notify_val = None
            if val is not None:
                self._notify_changed(val)

    def _publish_brightness_state(self, force_laptop: bool = False) -> None:
        self._publish("brightness", str(self.state["bri_all"]), True)
        if force_laptop or self.state["has_laptop"]:
            self._publish("brightness_laptop", str(self.state["bri_laptop"]), True)
        if self.state["has_ext"]:
            self._publish("brightness_lg", str(self.state["bri_ext"]), True)

    def _smooth_fast_worker(self) -> None:
        seen_seq = -1
        pending_mqtt = False
        while True:
            triggered = self._fast_event.wait(timeout=0.18 if pending_mqtt else 30.0)
            if triggered:
                self._fast_event.clear()
                with self._smooth_lock:
                    val = self._smooth_target
                    seq = self._smooth_seq
                    need_persist = self._smooth_need_persist_auto
                    self._smooth_need_persist_auto = False
                if need_persist:
                    self._persist_auto_brightness(False)
                    self._publish("auto_brightness", "OFF", True)
                if val is None or seq == seen_seq:
                    continue
                seen_seq = seq
                cal = self.calibration()
                laptop_mon, _, _, _ = self._split_monitors()
                if laptop_mon is not None and self._is_mon_synced(laptop_mon.name):
                    lap_pct = self._map_for_mon(laptop_mon, val, cal)
                    self.last_write_ts = time.monotonic()
                    self._write_mon(laptop_mon, lap_pct)
                with self._smooth_lock:
                    self._notify_val = val
                self._notify_event.set()
                pending_mqtt = True
            elif pending_mqtt:
                # 180ms of quiet -> publish final settled values to MQTT once
                pending_mqtt = False
                self._publish_brightness_state()

    def _smooth_ext_worker(self) -> None:
        seen_seq = -1
        while True:
            self._ext_event.wait(timeout=30.0)
            self._ext_event.clear()
            while True:
                with self._smooth_lock:
                    val = self._smooth_target
                    seq = self._smooth_seq
                if val is None or seq == seen_seq:
                    break
                seen_seq = seq
                cal = self.calibration()
                _, ext_mons, _, _ = self._split_monitors()
                for m in ext_mons:
                    if not self._is_mon_synced(m.name):
                        continue
                    ext_pct = self._map_for_mon(m, val, cal)
                    self.last_write_ts = time.monotonic()
                    self._write_mon(m, ext_pct)
                # Loop immediately if a newer scroll target arrived while DDC/CI was running
                with self._smooth_lock:
                    if self._smooth_seq == seen_seq:
                        break

    def set_brightness_smooth(self, pct: int | float | str) -> int:
        """Non-blocking, coalesced brightness change for smooth scroll & slider dragging."""
        val = max(0, min(100, int(round(float(pct)))))
        cal = self.calibration()
        with self._smooth_lock:
            self._ensure_smooth_workers()
            self._smooth_target = val
            self._smooth_seq += 1
            self.last_write_ts = time.monotonic()
            if self.state["auto_brightness"]:
                self.state["auto_brightness"] = False
                self.state["auto_paused"] = True
                self._smooth_need_persist_auto = True
            lap_v, ext_v = map_brightness(val, cal)
            self.state["bri_all"] = val
            if self.state["has_laptop"]:
                self.state["bri_laptop"] = lap_v
            if self.state["has_ext"]:
                self.state["bri_ext"] = ext_v
            mvals = dict(self.state.get("monitor_values") or {})
            lap_m, ext_ms, _, _ = self._split_monitors()
            all_ms = ([lap_m] if lap_m is not None else []) + list(ext_ms)
            if all_ms:
                for m in all_ms:
                    if self._is_mon_synced(m.name):
                        mvals[m.name] = self._map_for_mon(m, val, cal)
            else:
                for mname in list(mvals.keys()):
                    if self._is_mon_synced(mname):
                        mvals[mname] = lap_v if "laptop" in mname.lower() else ext_v
            self.state["monitor_values"] = mvals
        self._fast_event.set()
        self._ext_event.set()
        self._on_ui_refresh()
        return val

    def adjust_brightness_smooth(self, delta_pct: int) -> int:
        """Non-blocking relative brightness step (ideal for tray mouse-wheel scroll)."""
        with self._smooth_lock:
            base = self._smooth_target if (self._smooth_target is not None and (time.monotonic() - self.last_write_ts) < 2.0) else int(self.state["bri_all"])
            nxt = max(0, min(100, base + int(delta_pct)))
        return self.set_brightness_smooth(nxt)

    def set_brightness_target(self, target: str, pct: int | float | str, from_auto: bool = False) -> None:
        val = max(0, min(100, int(round(float(pct)))))
        cal = self.calibration()
        if from_auto and target == "all":
            val = max(cal["sys_min"], min(cal["sys_max"], val))
        if target == "all":
            with self._smooth_lock:
                self._smooth_target = val
        if not from_auto and self.state["auto_brightness"]:
            self.state["auto_brightness"] = False
            self.state["auto_paused"] = True
            self._persist_auto_brightness(False)
            self._publish("auto_brightness", "OFF", True)
            log.info("Manual brightness change (%s%%) paused auto-brightness", val)

        with self._lock:
            self.last_write_ts = time.monotonic()
            laptop_mon, ext_mons, ext_name, infos = self._split_monitors()
            self.state["has_laptop"] = laptop_mon is not None
            self.state["has_ext"] = len(ext_mons) > 0
            self.state["ext_name"] = ext_name
            self.state["monitors"] = max(1, len(infos))
            mvals = dict(self.state.get("monitor_values") or {})
            if target == "all":
                if laptop_mon is not None and self._is_mon_synced(laptop_mon.name):
                    lap_pct = self._map_for_mon(laptop_mon, val, cal)
                    if self._write_mon(laptop_mon, lap_pct):
                        self.state["bri_laptop"] = lap_pct
                        mvals[laptop_mon.name] = lap_pct
                ext_written = []
                for m in ext_mons:
                    if not self._is_mon_synced(m.name):
                        continue
                    ext_pct = self._map_for_mon(m, val, cal)
                    if self._write_mon(m, ext_pct):
                        mvals[m.name] = ext_pct
                        ext_written.append(ext_pct)
                if ext_written:
                    self.state["bri_ext"] = round(sum(ext_written) / len(ext_written))
                self.state["bri_all"] = val
            elif target == "laptop" and laptop_mon is not None:
                if self._write_mon(laptop_mon, val):
                    self.state["bri_laptop"] = val
                    mvals[laptop_mon.name] = val
                    self.state["bri_all"] = (
                        round((self.state["bri_laptop"] + self.state["bri_ext"]) / 2)
                        if self.state["has_ext"]
                        else val
                    )
            elif target in ("lg", "ext") and ext_mons:
                ext_written = []
                for m in ext_mons:
                    if self._write_mon(m, val):
                        mvals[m.name] = val
                        ext_written.append(val)
                if ext_written:
                    self.state["bri_ext"] = val
                    self.state["bri_all"] = (
                        round((self.state["bri_laptop"] + self.state["bri_ext"]) / 2)
                        if self.state["has_laptop"]
                        else val
                    )
            else:
                for m in infos:
                    if m.name == target:
                        if self._write_mon(m, val):
                            mvals[m.name] = val
                            if m.is_internal:
                                self.state["bri_laptop"] = val
                            else:
                                self.state["bri_ext"] = val
                        break
            self.state["monitor_values"] = mvals

        self._on_ui_refresh()
        self._notify_changed(self.state["bri_all"])
        self._publish_brightness_state()

    def handle_laptop_fn_change(self, cur_laptop: int, delta: int) -> None:
        """Proportionally sync external monitor when user presses laptop Fn brightness keys."""
        if not bool(self.cfg.get("sync_laptop_keys", True)):
            return
        if (time.monotonic() - self.last_write_ts) < 1.5:
            return
        if self.state["auto_brightness"]:
            self.state["auto_brightness"] = False
            self.state["auto_paused"] = True
            self._persist_auto_brightness(False)
            self._publish("auto_brightness", "OFF", True)
        cal = self.calibration()
        new_ext = max(
            cal["ext_min"],
            min(cal["ext_max"], int(round(self.state["bri_ext"] + delta * cal["ext_multiplier"]))),
        )
        with self._lock:
            self.last_write_ts = time.monotonic()
            _, ext_mons, ext_name, infos = self._split_monitors()
            self.state["has_ext"] = len(ext_mons) > 0
            self.state["ext_name"] = ext_name
            self.state["monitors"] = max(1, len(infos))
            self.state["bri_laptop"] = cur_laptop
            self.state["bri_all"] = cur_laptop
            for m in ext_mons:
                if self._write_mon(m, new_ext):
                    self.state["bri_ext"] = new_ext
        self._on_ui_refresh()
        self._notify_changed(self.state["bri_all"])
        self._publish_brightness_state(force_laptop=True)

    def _persist_auto_brightness(self, enabled: bool) -> None:
        try:
            update_config({"auto_brightness": bool(enabled)}, self._config_path)
        except Exception:
            pass

    def set_auto_brightness(self, enabled: bool, manual_pause: bool = False) -> None:
        self.state["auto_brightness"] = bool(enabled)
        if enabled:
            self.state["auto_paused"] = False
            if not self.state["mqtt_connected"]:
                self.set_brightness_target("all", compute_circadian_brightness(), from_auto=True)
        else:
            self.state["auto_paused"] = bool(manual_pause)
        self._persist_auto_brightness(bool(enabled))
        self._publish("auto_brightness", "ON" if enabled else "OFF", True)
        self._on_ui_refresh()

    def set_lg32_sync(self, enabled: bool) -> None:
        val = bool(enabled)
        self.state["lg32_sync"] = val
        self.state["ambilight_sync_brightness"] = val
        self.cfg["ambilight_sync_brightness"] = val
        payload = "ON" if val else "OFF"
        self._publish("lg32_sync", payload, True)
        self._publish("ambilight_sync_brightness", payload, True)
        if val:
            self._notify_changed(self.state["bri_all"])
        self._on_ui_refresh()
