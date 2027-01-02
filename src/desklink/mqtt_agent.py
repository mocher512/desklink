"""MQTT Home Assistant Auto-Discovery, 1s sampling with smart thresholds, and command router."""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Optional

import paho.mqtt.client as mqtt
import psutil

from desklink.ambilight import AMBILIGHT_MODES, HyperHDRManager
from desklink.backends.base import PlatformBackend
from desklink.brightness import BrightnessController, compute_circadian_brightness
from desklink.config import resolve_identity
from desklink.notifications import NotificationManager
from desklink.sensors import SENSOR_BY_ID, SENSOR_CATALOG, needs_hardware_backend
from desklink.state import AppState

log = logging.getLogger("desklink.mqtt")


class SmartPublisher:
    """Publishes values only when delta/active_min/max_age thresholds are crossed."""

    def __init__(self, publish_fn: Callable[[str, str, bool], None]) -> None:
        self._publish = publish_fn
        self._cache: dict[str, tuple[Any, float]] = {}

    def reset(self) -> None:
        self._cache.clear()

    def publish_if_needed(
        self,
        key: str,
        val: Any,
        *,
        delta: Optional[float] = None,
        active_min: Optional[float] = None,
        max_age: float = 30.0,
        now: Optional[float] = None,
    ) -> bool:
        ts = time.monotonic() if now is None else now
        prev = self._cache.get(key)
        send = False
        if prev is None:
            send = True
        else:
            pv, pt = prev
            if (ts - pt) >= max_age:
                send = True
            elif active_min is not None and isinstance(val, (int, float)) and val >= active_min:
                send = True
            elif delta is None:
                if val != pv:
                    send = True
            elif isinstance(val, (int, float)) and isinstance(pv, (int, float)):
                if abs(val - pv) >= delta and val != pv:
                    send = True
            elif val != pv:
                send = True
        if send:
            self._publish(key, str(val), True)
            self._cache[key] = (val, ts)
        return send


def detect_local_ip(broker_host: str, broker_port: int) -> Optional[str]:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((broker_host or "192.168.1.70", int(broker_port or 1883)))
        ip = s.getsockname()[0]
        s.close()
        return ip or None
    except Exception:
        return None


class MqttAgent:
    """Core MQTT agent managing HA discovery, telemetry loop, and remote commands."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        backend: PlatformBackend,
        brightness: BrightnessController,
        ambilight: HyperHDRManager,
        notifier: NotificationManager,
        on_ui_refresh: Callable[[], None],
        tv_ctrl=None,
        voice=None,
        arylic=None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.backend = backend
        self.brightness = brightness
        self.ambilight = ambilight
        self.notifier = notifier
        self._on_ui_refresh = on_ui_refresh
        self.tv_ctrl = tv_ctrl
        self.voice = voice
        self.arylic = arylic
        self.identity = resolve_identity(cfg)
        self.client: Optional[mqtt.Client] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._awake_held = False
        self.smart = SmartPublisher(self.publish_state)
        self.state["ha_enabled"] = bool(cfg.get("ha_enabled", True))
        self.state["notifications_muted"] = bool(cfg.get("notifications_muted", False))

    @property
    def prefix(self) -> str:
        return self.identity["prefix"]

    @property
    def avail_topic(self) -> str:
        return self.identity["avail_topic"]

    def _tv_mqtt_prefix(self) -> str:
        return (self.cfg.get("tv_mqtt_prefix") or "").strip().rstrip("/")

    def publish_state(self, subtopic: str, payload: str, retain: bool = True) -> None:
        if self.client and self.state["mqtt_connected"]:
            self.client.publish(f"{self.prefix}/{subtopic}", str(payload), retain=retain)

    def publish_raw(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
        if self.client and self.state["mqtt_connected"]:
            self.client.publish(topic, str(payload), qos=qos, retain=retain)

    def set_keep_awake(self, enabled: bool) -> None:
        val = bool(enabled)
        self.state["keep_awake"] = val
        log.info("Keep-awake %s", "ON" if val else "OFF")
        self.publish_state("keep_awake", "ON" if val else "OFF", True)
        self._on_ui_refresh()

    def set_notifications_enabled(self, enabled: bool) -> None:
        val = bool(enabled)
        self.state["notifications_enabled"] = val
        self.cfg["notifications_enabled"] = val
        self.publish_state("notifications_enabled", "ON" if val else "OFF", True)
        self._on_ui_refresh()

    def set_notifications_muted(self, muted: bool) -> None:
        val = bool(muted)
        self.state["notifications_muted"] = val
        self.cfg["notifications_muted"] = val
        self.publish_state("notifications_muted", "ON" if val else "OFF", True)
        self._on_ui_refresh()

    def set_notification_sounds(self, enabled: bool) -> None:
        val = bool(enabled)
        self.state["notification_sounds"] = val
        self.cfg["notification_sounds"] = val
        self.publish_state("notification_sounds", "ON" if val else "OFF", True)

    def set_tv_contrast(self, val: int | float | str) -> None:
        iv = max(0, min(100, int(round(float(val)))))
        self.state["tv_contrast"] = iv
        self._on_ui_refresh()
        pfx = self._tv_mqtt_prefix()
        if pfx:
            self.publish_raw(f"{pfx}/cmd/contrast", str(iv), qos=1)

    def set_tv_brightness(self, val: int | float | str) -> None:
        iv = max(0, min(100, int(round(float(val)))))
        self.state["tv_brightness"] = iv
        pfx = self._tv_mqtt_prefix()
        if pfx:
            self.publish_raw(f"{pfx}/cmd/brightness", str(iv), qos=1)

    def publish_discovery(self) -> None:
        if not self.client:
            return
        ident = self.identity
        dev_id = ident["dev_id"]
        slug = ident["slug"]
        ns = ident["namespace"]
        disc_pfx = ident["disc_prefix"]
        pfx = self.prefix

        def disc(comp: str, obj_id: str, payload: dict) -> None:
            base = {
                "unique_id": f"{dev_id}_{obj_id}",
                "default_entity_id": f"{comp}.{slug}_{ns}_{obj_id}",
                "device": ident["device_info"],
                "availability": [
                    {
                        "topic": self.avail_topic,
                        "payload_available": "online",
                        "payload_not_available": "offline",
                    }
                ],
            }
            base.update(payload)
            self.client.publish(f"{disc_pfx}/{comp}/{dev_id}/{obj_id}/config", json.dumps(base), retain=True)

        def remove_disc(comp: str, obj_id: str) -> None:
            self.client.publish(f"{disc_pfx}/{comp}/{dev_id}/{obj_id}/config", "", retain=True)

        # Core controls
        disc("number", "volume", {
            "name": "Głośność", "icon": "mdi:volume-high",
            "state_topic": f"{pfx}/volume", "command_topic": f"{pfx}/cmd/volume",
            "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
        })
        disc("number", "brightness", {
            "name": "Jasność (Wszystkie)", "icon": "mdi:brightness-6",
            "state_topic": f"{pfx}/brightness", "command_topic": f"{pfx}/cmd/brightness",
            "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
        })
        if self.state["has_laptop"]:
            disc("number", "brightness_laptop", {
                "name": "Jasność Laptop", "icon": "mdi:laptop",
                "state_topic": f"{pfx}/brightness_laptop", "command_topic": f"{pfx}/cmd/brightness_laptop",
                "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
            })
        if self.state["has_ext"]:
            disc("number", "brightness_lg", {
                "name": f"Jasność {self.state['ext_name']}", "icon": "mdi:monitor",
                "state_topic": f"{pfx}/brightness_lg", "command_topic": f"{pfx}/cmd/brightness_lg",
                "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
            })
            disc("number", "contrast_ext", {
                "name": f"Kontrast {self.state['ext_name']}", "icon": "mdi:contrast-circle",
                "state_topic": f"{pfx}/contrast_ext", "command_topic": f"{pfx}/cmd/contrast_ext",
                "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
            })

        for sw_id, sw_name, sw_icon in [
            ("mute", "Wyciszenie", "mdi:volume-mute"),
            ("auto_brightness", "Auto jasność", "mdi:brightness-auto"),
            ("lg32_sync", "Synchro Ambient", "mdi:television-ambient-light"),
            ("keep_awake", "Blokada usypiania", "mdi:coffee"),
            ("notifications_enabled", "Powiadomienia", "mdi:bell"),
            ("notifications_muted", "Wycisz powiadomienia", "mdi:bell-off"),
            ("notification_sounds", "Dźwięki powiadomień", "mdi:bell-ring"),
        ]:
            disc("switch", sw_id, {
                "name": sw_name, "icon": sw_icon,
                "state_topic": f"{pfx}/{sw_id}", "command_topic": f"{pfx}/cmd/{sw_id}",
                "payload_on": "ON", "payload_off": "OFF",
            })

        disc("number", "bri_sys_min", {
            "name": "Auto: Min jasność", "icon": "mdi:brightness-4", "entity_category": "config",
            "state_topic": f"{pfx}/bri_sys_min", "command_topic": f"{pfx}/cmd/bri_sys_min",
            "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "box",
        })
        disc("number", "bri_sys_max", {
            "name": "Auto: Max jasność", "icon": "mdi:brightness-7", "entity_category": "config",
            "state_topic": f"{pfx}/bri_sys_max", "command_topic": f"{pfx}/cmd/bri_sys_max",
            "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "box",
        })

        # Ambilight (HyperHDR) entities — published ONLY when enabled, cleaned up when disabled
        if self.ambilight.enabled:
            disc("switch", "ambilight", {
                "name": "Ambilight", "icon": "mdi:led-strip-variant",
                "state_topic": f"{pfx}/ambilight", "command_topic": f"{pfx}/cmd/ambilight",
                "payload_on": "ON", "payload_off": "OFF",
            })
            disc("switch", "ambilight_grabber", {
                "name": "Ambilight Przechwytywanie", "icon": "mdi:monitor-eye",
                "state_topic": f"{pfx}/ambilight_grabber", "command_topic": f"{pfx}/cmd/ambilight_grabber",
                "payload_on": "ON", "payload_off": "OFF",
            })
            disc("number", "ambilight_brightness", {
                "name": "Ambilight Jasność", "icon": "mdi:brightness-percent",
                "state_topic": f"{pfx}/ambilight_brightness", "command_topic": f"{pfx}/cmd/ambilight_brightness",
                "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
            })
            disc("select", "ambilight_mode", {
                "name": "Ambilight Tryb / Preset", "icon": "mdi:palette",
                "state_topic": f"{pfx}/ambilight_mode", "command_topic": f"{pfx}/cmd/ambilight_mode",
                "options": list(AMBILIGHT_MODES),
            })
            disc("switch", "ambilight_sync_brightness", {
                "name": "Ambilight: Jasność z ekranem", "icon": "mdi:link-variant",
                "state_topic": f"{pfx}/ambilight_sync_brightness", "command_topic": f"{pfx}/cmd/ambilight_sync_brightness",
                "payload_on": "ON", "payload_off": "OFF",
            })
            disc("button", "ambilight_restart", {
                "name": "Ambilight Restart", "icon": "mdi:restart",
                "command_topic": f"{pfx}/cmd/ambilight_restart", "payload_press": "PRESS",
            })
        else:
            for comp, obj_id in (
                ("switch", "ambilight"),
                ("switch", "ambilight_grabber"),
                ("number", "ambilight_brightness"),
                ("select", "ambilight_mode"),
                ("switch", "ambilight_sync_brightness"),
                ("button", "ambilight_restart"),
            ):
                remove_disc(comp, obj_id)

        for bid, bname, bicon in [
            ("play_pause", "Play / Pause", "mdi:play-pause"),
            ("next", "Następny utwór", "mdi:skip-next"),
            ("prev", "Poprzedni utwór", "mdi:skip-previous"),
            ("screen_off", "Wygaś ekrany", "mdi:monitor-off"),
            ("lock", "Zablokuj ekran", "mdi:lock"),
            ("sleep", "Uśpij", "mdi:power-sleep"),
            ("restart", "Restart", "mdi:restart"),
            ("shutdown", "Wyłącz", "mdi:power"),
        ]:
            disc("button", bid, {"name": bname, "icon": bicon, "command_topic": f"{pfx}/cmd/{bid}", "payload_press": "PRESS"})
        if self.backend.can_hibernate():
            disc("button", "hibernate", {"name": "Hibernuj", "icon": "mdi:snowflake", "command_topic": f"{pfx}/cmd/hibernate", "payload_press": "PRESS"})
        else:
            remove_disc("button", "hibernate")

        disc("binary_sensor", "status", {
            "name": "Online", "device_class": "connectivity",
            "state_topic": self.avail_topic, "payload_on": "online", "payload_off": "offline",
        })
        disc("binary_sensor", "display_on", {
            "name": "Ekran włączony", "icon": "mdi:monitor",
            "state_topic": f"{pfx}/display_on", "payload_on": "ON", "payload_off": "OFF",
        })
        disc("binary_sensor", "audio_playing", {
            "name": "Odtwarza dźwięk", "icon": "mdi:music-note",
            "state_topic": f"{pfx}/audio_playing", "payload_on": "ON", "payload_off": "OFF",
        })

        has_bat = psutil.sensors_battery() is not None
        if has_bat:
            disc("binary_sensor", "charging", {
                "name": "Ładowanie", "device_class": "battery_charging",
                "state_topic": f"{pfx}/charging", "payload_on": "ON", "payload_off": "OFF",
            })
        else:
            remove_disc("binary_sensor", "charging")

        # Per-sensor discovery based on user's enabled_sensors map
        enabled_map = self.cfg.get("enabled_sensors", {})
        for spec in SENSOR_CATALOG:
            is_on = bool(enabled_map.get(spec.id, spec.default_enabled))
            if spec.id == "battery" and not has_bat:
                is_on = False
            if not is_on:
                remove_disc("sensor", spec.id)
                continue
            p: dict[str, Any] = {
                "name": spec.name,
                "icon": spec.icon,
                "state_topic": f"{pfx}/{spec.id}",
            }
            if spec.unit:
                p["unit_of_measurement"] = spec.unit
                p["state_class"] = "measurement"
            if spec.device_class:
                p["device_class"] = spec.device_class
            disc("sensor", spec.id, p)

        log.info("Published MQTT discovery configs for %s", ident["dev_name"])

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="DeskLinkMQTT")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self.notifier.stop()
        except Exception:
            pass
        if self.client:
            try:
                if self.state["mqtt_connected"]:
                    self.client.publish(self.avail_topic, "offline", qos=1, retain=True)
                    time.sleep(0.15)
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass

    def _handle_command(self, cmd: str, payload: str) -> None:
        if cmd == "volume":
            pct = max(0, min(100, int(round(float(payload)))))
            if self.arylic is not None and self.arylic.enabled:
                self.arylic.set_volume(pct)
            else:
                self.backend.set_volume(pct)
                self.state["volume"] = pct
            self.publish_state("volume", str(pct), True)
        elif cmd == "mute":
            val = payload.upper() == "ON"
            if self.arylic is not None and self.arylic.enabled:
                self.arylic.set_mute(val)
            else:
                self.backend.set_mute(val)
                self.state["muted"] = val
            self.publish_state("mute", "ON" if val else "OFF", True)
        elif cmd == "auto_brightness":
            self.brightness.set_auto_brightness(payload.upper() == "ON")
        elif cmd == "lg32_sync":
            self.brightness.set_lg32_sync(payload.upper() == "ON")
        elif cmd == "keep_awake":
            self.set_keep_awake(payload.upper() == "ON")
        elif cmd == "notifications_enabled":
            self.set_notifications_enabled(payload.upper() == "ON")
        elif cmd == "notifications_muted":
            self.set_notifications_muted(payload.upper() == "ON")
        elif cmd == "notification_sounds":
            self.set_notification_sounds(payload.upper() == "ON")
        elif cmd == "notify":
            self.notifier.handle_notify(payload)
        elif cmd == "play_sound":
            self.notifier.handle_play_sound(payload)
        elif cmd in ("announce", "play_url"):
            if self.voice is not None:
                self.voice.handle_announce_url(payload)
        elif cmd == "ambilight":
            self.ambilight.set_enabled_state(payload.upper() == "ON")
        elif cmd == "ambilight_grabber":
            self.ambilight.set_grabber(payload.upper() == "ON")
        elif cmd == "ambilight_brightness":
            self.ambilight.set_brightness(payload)
        elif cmd == "ambilight_mode":
            self.ambilight.set_mode(payload)
        elif cmd == "ambilight_sync_brightness":
            self.ambilight.set_sync_brightness(payload.upper() == "ON")
        elif cmd == "ambilight_restart":
            self.ambilight.restart()
        elif cmd == "bri_sys_min":
            try:
                self.brightness.save_calibration({"sys_min": int(round(float(payload)))})
                if self.state["auto_brightness"]:
                    self.brightness.set_brightness_target("all", self.state["bri_all"], from_auto=True)
            except Exception:
                pass
        elif cmd == "bri_sys_max":
            try:
                self.brightness.save_calibration({"sys_max": int(round(float(payload)))})
                if self.state["auto_brightness"]:
                    self.brightness.set_brightness_target("all", self.state["bri_all"], from_auto=True)
            except Exception:
                pass
        elif cmd == "brightness":
            if self.tv_ctrl is not None and self.tv_ctrl.enabled and not self.state["has_laptop"] and not self.state["has_ext"]:
                self.tv_ctrl.set_effective_brightness(int(round(float(payload))), from_sync=True)
            elif self._tv_mqtt_prefix() and not self.state["has_laptop"] and not self.state["has_ext"]:
                self.set_tv_contrast(payload)
            else:
                self.brightness.set_brightness_target("all", payload, from_auto=True)
        elif cmd == "brightness_laptop":
            self.brightness.set_brightness_target("laptop", payload, from_auto=True)
        elif cmd in ("brightness_lg", "brightness_ext"):
            self.brightness.set_brightness_target("ext", payload, from_auto=True)
        elif cmd == "contrast_ext":
            if self.backend.set_ext_contrast(int(round(float(payload)))):
                iv = max(0, min(100, int(round(float(payload)))))
                self.state["contrast_ext"] = iv
                self.publish_state("contrast_ext", str(iv), True)
        elif cmd in ("play_pause", "next", "prev"):
            self.backend.send_media_key(cmd)
        elif cmd == "screen_off":
            self.state["keep_awake_screen_off"] = True
            self.ambilight.on_display_power_change(False)
            self.backend.screen_off()
        elif cmd == "lock":
            self.ambilight.on_display_power_change(False)
            self.backend.lock_screen()
        elif cmd in ("sleep", "hibernate"):
            self.state["keep_awake_screen_off"] = False
            self.state["keep_awake"] = False
            self.backend.apply_keep_awake(False)
            self.backend.stop_audio_keepalive()
            self.ambilight.on_suspend()
            self.publish_state("keep_awake", "OFF", True)
            self.publish_raw(self.avail_topic, "offline", qos=1, retain=True)
            time.sleep(0.2)
            self.backend.suspend(hibernate=(cmd == "hibernate"))
        elif cmd == "restart":
            self.ambilight.on_suspend()
            self.ambilight.stop()
            self.publish_raw(self.avail_topic, "offline", qos=1, retain=True)
            self.backend.restart_os()
        elif cmd == "shutdown":
            self.ambilight.on_suspend()
            self.ambilight.stop()
            self.publish_raw(self.avail_topic, "offline", qos=1, retain=True)
            self.backend.shutdown_os()

    def _run(self) -> None:
        ident = self.identity
        ha_enabled = bool(self.cfg.get("ha_enabled", True))
        self.state["ha_enabled"] = ha_enabled

        if ha_enabled:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{ident['dev_id']}_{os.getpid()}")
            self.client = client
            if self.cfg.get("user"):
                client.username_pw_set(self.cfg["user"], self.cfg.get("password", ""))
            client.will_set(self.avail_topic, "offline", qos=1, retain=True)

            def on_connect(c, userdata, flags, reason_code, properties):
                if reason_code == 0:
                    self.state["mqtt_connected"] = True
                    log.info("Connected to MQTT broker %s:%s", self.cfg["host"], self.cfg["port"])
                    c.publish(self.avail_topic, "online", qos=1, retain=True)
                    c.subscribe(f"{self.prefix}/cmd/#")
                    tv_pfx = self._tv_mqtt_prefix()
                    if tv_pfx:
                        c.subscribe(f"{tv_pfx}/contrast")
                        c.subscribe(f"{tv_pfx}/brightness")
                    self.publish_discovery()
                    self.smart.reset()
                    for sw_key in (
                        "auto_brightness",
                        "lg32_sync",
                        "keep_awake",
                        "notifications_enabled",
                        "notifications_muted",
                        "notification_sounds",
                    ):
                        c.publish(f"{self.prefix}/{sw_key}", "ON" if self.state[sw_key] else "OFF", retain=True)
                    c.publish(f"{self.prefix}/display_on", "ON" if self.state["display_on"] else "OFF", qos=1, retain=True)
                    cal = self.brightness.calibration()
                    c.publish(f"{self.prefix}/bri_sys_min", str(cal["sys_min"]), retain=True)
                    c.publish(f"{self.prefix}/bri_sys_max", str(cal["sys_max"]), retain=True)
                    if self.ambilight.enabled:
                        for sub, val in (
                            ("ambilight", "ON" if self.state["ambilight_on"] else "OFF"),
                            ("ambilight_grabber", "ON" if self.state["ambilight_grabber"] else "OFF"),
                            ("ambilight_brightness", str(self.state["ambilight_brightness"])),
                            ("ambilight_mode", str(self.state["ambilight_mode"])),
                            ("ambilight_sync_brightness", "ON" if self.state["ambilight_sync_brightness"] else "OFF"),
                        ):
                            c.publish(f"{self.prefix}/{sub}", val, retain=True)
                    self._on_ui_refresh()
                else:
                    log.error("MQTT connect failed: %s", reason_code)

            def on_disconnect(c, userdata, flags, reason_code, properties):
                self.state["mqtt_connected"] = False
                self._on_ui_refresh()

            def on_message(c, userdata, msg):
                payload = msg.payload.decode("utf-8", errors="ignore").strip()
                tv_pfx = self._tv_mqtt_prefix()
                if tv_pfx and msg.topic == f"{tv_pfx}/contrast":
                    try:
                        self.state["tv_contrast"] = max(0, min(100, int(round(float(payload)))))
                        self._on_ui_refresh()
                    except Exception:
                        pass
                    return
                if tv_pfx and msg.topic == f"{tv_pfx}/brightness":
                    try:
                        self.state["tv_brightness"] = max(0, min(100, int(round(float(payload)))))
                    except Exception:
                        pass
                    return
                cmd = msg.topic.split("/")[-1]
                log.info("MQTT cmd %s = %s", cmd, payload[:120])
                threading.Thread(target=self._handle_command, args=(cmd, payload), daemon=True).start()

            client.on_connect = on_connect
            client.on_disconnect = on_disconnect
            client.on_message = on_message
            client.reconnect_delay_set(min_delay=2, max_delay=30)
            client.connect_async(self.cfg["host"], int(self.cfg.get("port", 1883)), keepalive=30)
            client.loop_start()
        else:
            log.info("Home Assistant integration disabled (ha_enabled=False) — running 100%% standalone")
            self.state["mqtt_connected"] = False
            self._on_ui_refresh()

        prev_net = psutil.net_io_counters()
        prev_dio = psutil.disk_io_counters()
        prev_ts = time.monotonic()
        last_bri_poll = 0.0
        loop_count = 0

        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                dt = max(0.5, now - prev_ts)

                # Keep-awake execution state
                want_awake = bool(self.state.get("keep_awake_screen_off") or self.state.get("keep_awake"))
                if want_awake != self._awake_held:
                    self.backend.apply_keep_awake(want_awake)
                    self._awake_held = want_awake

                # Detect system resume from sleep
                if dt > 30:
                    log.info("System resume from sleep detected (dt=%.0fs)", dt)
                    if self.cfg.get("audio_keepalive", True):
                        self.backend.stop_audio_keepalive()
                        self.backend.start_audio_keepalive()
                    if self.arylic is not None and self.arylic.enabled:
                        self.arylic.on_wake()
                    self.ambilight.on_display_power_change(True)
                    self.publish_raw(self.avail_topic, "online", qos=1, retain=True)

                enabled_map = self.cfg.get("enabled_sensors", {})
                ui_map = self.cfg.get("ui_sensors", {})
                # Read any sensor enabled either for local UI preview OR for HA publishing
                active_map = {
                    spec.id: bool(enabled_map.get(spec.id, False) or ui_map.get(spec.id, False))
                    for spec in SENSOR_CATALOG
                }

                overrides = self.cfg.get("sensor_overrides", {}) or {}
                default_max_age = self.cfg.get("sensor_default_max_age")

                def pub_sensor(sid: str, val: Any) -> None:
                    if val is None or not ha_enabled or not enabled_map.get(sid, False):
                        return
                    spec = SENSOR_BY_ID[sid]
                    ov = overrides.get(sid) if isinstance(overrides, dict) else None
                    ov = ov if isinstance(ov, dict) else {}
                    per_age = float(ov.get("max_age", spec.max_age))
                    max_age = min(per_age, float(default_max_age)) if default_max_age is not None else per_age
                    fast_change = bool(ov.get("fast_change", True))
                    if fast_change:
                        raw_delta = ov.get("delta", spec.delta)
                        delta = float(raw_delta) if raw_delta is not None else None
                        active_min = spec.active_min
                    else:
                        # Suppress fast-change triggers: send only on max_age heartbeat
                        delta = 1e12
                        active_min = None
                    self.smart.publish_if_needed(
                        sid, val, delta=delta, active_min=active_min, max_age=max_age, now=now
                    )

                # Audio
                aud = self.backend.get_audio_state()
                if self.arylic is not None and self.arylic.enabled:
                    # ArylicBridge owns state["volume"] & state["muted"] — avoid fighting OS mixer
                    self.smart.publish_if_needed("volume", self.state["volume"], delta=1, max_age=60.0, now=now)
                    self.smart.publish_if_needed("mute", "ON" if self.state["muted"] else "OFF", max_age=60.0, now=now)
                else:
                    if aud.volume is not None:
                        self.state["volume"] = aud.volume
                        self.smart.publish_if_needed("volume", aud.volume, delta=1, max_age=60.0, now=now)
                    if aud.muted is not None:
                        self.state["muted"] = aud.muted
                        self.smart.publish_if_needed("mute", "ON" if aud.muted else "OFF", max_age=60.0, now=now)
                self.state["playing"] = aud.playing
                self.smart.publish_if_needed("audio_playing", "ON" if aud.playing else "OFF", max_age=60.0, now=now)

                # Lightweight OS telemetry
                basic = self.backend.read_basic_telemetry()
                cpu = round(float(basic.get("cpu", psutil.cpu_percent(interval=None))), 1)
                ram = round(float(basic.get("ram", psutil.virtual_memory().percent)), 1)
                gpu = round(float(basic.get("gpu", 0.0)), 1)
                self.state["cpu"] = cpu
                self.state["ram"] = ram
                self.state["gpu"] = gpu
                pub_sensor("cpu", cpu)
                pub_sensor("ram", ram)
                pub_sensor("gpu", gpu)

                # Brightness poll every 45s (avoids hammering DDC/CI I2C bus)
                if (now - last_bri_poll) >= 45.0:
                    last_bri_poll = now
                    a, l, e, mcnt = self.brightness.read_brightness()
                    if a is not None:
                        self.smart.publish_if_needed("brightness", a, delta=1, max_age=60.0, now=now)
                    if l is not None:
                        self.smart.publish_if_needed("brightness_laptop", l, delta=1, max_age=60.0, now=now)
                    if e is not None:
                        self.smart.publish_if_needed("brightness_lg", e, delta=1, max_age=60.0, now=now)
                    pub_sensor("monitors", mcnt)
                elif loop_count % 4 == 0:
                    self._on_ui_refresh()

                if active_map.get("active_window", False):
                    pub_sensor("active_window", self.backend.get_active_window())

                # Disk I/O & usage
                if active_map.get("disk_speed", False):
                    try:
                        dio = psutil.disk_io_counters()
                        if dio and prev_dio:
                            d_mbs = round(
                                ((dio.read_bytes - prev_dio.read_bytes) + (dio.write_bytes - prev_dio.write_bytes))
                                / dt
                                / (1024.0 * 1024.0),
                                1,
                            )
                            d_val = max(0.0, d_mbs)
                            self.state["disk_speed"] = d_val
                            pub_sensor("disk_speed", d_val)
                        prev_dio = dio
                    except Exception:
                        pass

                if loop_count % 30 == 0 and (active_map.get("disk_c", False) or active_map.get("disk_all", False)):
                    try:
                        root_mp = "C:\\" if os.name == "nt" else "/"
                        if active_map.get("disk_c", False):
                            pub_sensor("disk_c", round(psutil.disk_usage(root_mp).percent, 1))
                        if active_map.get("disk_all", False):
                            parts_txt = []
                            for p in psutil.disk_partitions(all=False):
                                if os.name == "nt" and "fixed" not in (p.opts or "").lower():
                                    continue
                                if os.name != "nt" and p.mountpoint.startswith(("/snap", "/boot", "/run")):
                                    continue
                                try:
                                    u = psutil.disk_usage(p.mountpoint)
                                    lbl = p.mountpoint[0] if os.name == "nt" else p.mountpoint
                                    parts_txt.append(f"{lbl}:{round(u.percent)}%")
                                except Exception:
                                    pass
                            if parts_txt:
                                pub_sensor("disk_all", " ".join(parts_txt[:6]))
                    except Exception:
                        pass

                # Network & dynamic IP
                net = psutil.net_io_counters()
                if net and prev_net:
                    down_mbps = max(0.0, round((net.bytes_recv - prev_net.bytes_recv) * 8.0 / dt / 1_000_000.0, 1))
                    up_mbps = max(0.0, round((net.bytes_sent - prev_net.bytes_sent) * 8.0 / dt / 1_000_000.0, 1))
                    if active_map.get("net_down", False):
                        self.state["net_down"] = down_mbps
                        pub_sensor("net_down", down_mbps)
                    if active_map.get("net_up", False):
                        self.state["net_up"] = up_mbps
                        pub_sensor("net_up", up_mbps)
                prev_net, prev_ts = net, now

                if loop_count % 10 == 0:
                    if active_map.get("wifi_speed", False):
                        try:
                            stats = psutil.net_if_stats()
                            spd = max(
                                (s.speed for n, s in stats.items() if s.isup and s.speed > 0 and "loopback" not in n.lower()),
                                default=0,
                            )
                            self.state["wifi_speed"] = spd
                            pub_sensor("wifi_speed", spd)
                        except Exception:
                            pass
                    if active_map.get("ip", True):
                        lip = detect_local_ip(self.cfg.get("host", "192.168.1.70"), int(self.cfg.get("port", 1883)))
                        if lip:
                            self.state["ip"] = lip
                            pub_sensor("ip", lip)

                # Selective Hardware Telemetry (ONLY runs when at least one hw sensor is enabled in UI or HA!)
                hw_cpu_freq = None
                if needs_hardware_backend(active_map):
                    hw = self.backend.read_hardware_telemetry(active_map)
                    hw_cpu_freq = hw.get("cpu_freq")
                    for k, v in hw.items():
                        if v is not None and k in SENSOR_BY_ID:
                            self.state[k] = v
                            pub_sensor(k, v)

                if active_map.get("cpu_freq", False):
                    if hw_cpu_freq is not None:
                        self.state["cpu_freq"] = hw_cpu_freq
                        pub_sensor("cpu_freq", hw_cpu_freq)
                    else:
                        try:
                            f = psutil.cpu_freq()
                            if f and f.current:
                                ghz = round(f.current / 1000.0, 2)
                                self.state["cpu_freq"] = ghz
                                pub_sensor("cpu_freq", ghz)
                        except Exception:
                            pass

                if loop_count % 15 == 0 and active_map.get("uptime", False):
                    pub_sensor("uptime", round((time.time() - psutil.boot_time()) / 3600.0, 1))

                if loop_count % 5 == 0:
                    bat = psutil.sensors_battery()
                    if bat is not None:
                        bpct = round(bat.percent)
                        self.state["battery"] = bpct
                        pub_sensor("battery", bpct)
                        if ha_enabled:
                            self.smart.publish_if_needed("charging", "ON" if bat.power_plugged else "OFF", max_age=120.0, now=now)

                if loop_count % 45 == 0:
                    if self.state["auto_brightness"] and not self.state["mqtt_connected"]:
                        tgt = compute_circadian_brightness()
                        if abs(self.state["bri_all"] - tgt) >= 2:
                            self.brightness.set_brightness_target("all", tgt, from_auto=True)
                    if self.state["mqtt_connected"]:
                        self.publish_raw(self.avail_topic, "online", qos=1, retain=True)

                loop_count += 1
            except Exception as ex:
                log.error("Telemetry loop error: %s", ex)
            self._stop_event.wait(1.0)
