"""DeskLink CLI & application entry point."""
from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from desklink import __version__
from desklink.ambilight import HyperHDRManager
from desklink.arylic import ArylicBridge
from desklink.backends import create_backend
from desklink.brightness import BrightnessController, compute_circadian_brightness
from desklink.config import get_app_dir, load_config
from desklink.ha_voice import HaVoiceManager
from desklink.mqtt_agent import MqttAgent
from desklink.notifications import NotificationManager
from desklink.philips_tv import TvController
from desklink.remote_input import RemoteInputServer
from desklink.sensors import SENSOR_BY_ID, SENSOR_CATALOG, needs_hardware_backend
from desklink.state import AppState


def _setup_logging(log_path: Path) -> None:
    handlers: list[logging.Handler] = [
        RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=2, encoding="utf-8"),
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def _run_probe_cli(cfg: dict) -> int:
    backend = create_backend(cfg)
    print(f"DeskLink v{__version__} — Skan dostępnych parametrów ({backend.platform_name}):\n")
    res = backend.probe_all_sensors(include_hardware=True)
    for sid, item in res.items():
        spec = SENSOR_BY_ID[sid]
        status = f"OK   ({item.value}{' ' + item.unit if item.unit else ''})" if item.available else f"BRAK ({item.reason})"
        tag = "SPRZĘTOWY" if item.requires_hardware_backend else "LEKKI    "
        enabled = "WŁ " if cfg.get("enabled_sensors", {}).get(sid, False) else "WYŁ"
        print(f"  [{enabled}] {spec.id:15s} | {tag} | {spec.name:20s} | {status}")
    backend.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="desklink", description="DeskLink — Unified Windows + Linux HA Agent")
    parser.add_argument("--config", type=Path, default=None, help="Ścieżka do config.json")
    parser.add_argument("--headless", action="store_true", help="Uruchom bez ikony zasobnika i okien Tkinter")
    parser.add_argument("--probe-sensors", action="store_true", help="Jednorazowo sprawdź dostępne czujniki i zakończ")
    parser.add_argument("--version", action="version", version=f"DeskLink {__version__}")
    args = parser.parse_args(argv)

    app_dir = get_app_dir()
    _setup_logging(app_dir / "desklink.log")
    log = logging.getLogger("desklink")

    cfg = load_config(args.config)
    if args.probe_sensors:
        return _run_probe_cli(cfg)

    backend = create_backend(cfg)
    if not backend.ensure_single_instance():
        log.info("DeskLink already running — signaling existing instance to open popup")
        try:
            (app_dir / ".open_popup").write_text("open", encoding="utf-8")
        except Exception:
            pass
        return 0

    state = AppState()
    state["auto_brightness"] = bool(cfg.get("auto_brightness", False))
    state["lg32_sync"] = bool(cfg.get("ambient_ha_sync", False))
    state["ha_enabled"] = bool(cfg.get("ha_enabled", True))
    state["notifications_muted"] = bool(cfg.get("notifications_muted", False))

    # Lazy-configure hardware sensors ONLY if user enabled at least one hardware sensor (in UI or HA)
    enabled_sensors = cfg.get("enabled_sensors", {})
    ui_sensors = cfg.get("ui_sensors", {})
    combined_sensors = {
        spec.id: bool(enabled_sensors.get(spec.id, False) or ui_sensors.get(spec.id, False))
        for spec in SENSOR_CATALOG
    }
    if needs_hardware_backend(combined_sensors):
        backend.configure_hardware_sensors(combined_sensors)
    else:
        log.info("No hardware sensors enabled — hardware telemetry library NOT loaded (0%% overhead)")

    tray_ref = {"tray": None}
    ui_ref = {"ui": None}
    mqtt_ref = {"mqtt": None}

    def _refresh_ui() -> None:
        if tray_ref["tray"] is not None:
            tray_ref["tray"].update()

    def _pub_state(sub: str, val: str, retain: bool = True) -> None:
        if mqtt_ref["mqtt"] is not None:
            mqtt_ref["mqtt"].publish_state(sub, val, retain=retain)

    def _pub_raw(topic: str, val: str, qos: int = 0, retain: bool = False) -> None:
        if mqtt_ref["mqtt"] is not None:
            mqtt_ref["mqtt"].publish_raw(topic, val, qos=qos, retain=retain)

    brightness = BrightnessController(cfg, state, backend, _pub_state, _refresh_ui, config_path=args.config)
    ambilight = HyperHDRManager(cfg, state, _pub_state, _refresh_ui)
    tv_ctrl = TvController(cfg, state, _pub_raw, _refresh_ui)
    arylic = ArylicBridge(cfg, state, _refresh_ui)
    voice = HaVoiceManager(cfg, state, _refresh_ui)

    def _on_bri_changed(pct: int) -> None:
        ambilight.on_screen_brightness_change(pct)
        if tv_ctrl.enabled and cfg.get("tv_sync_with_screens", True):
            tv_ctrl.set_effective_brightness(pct, from_sync=True)

    brightness.on_brightness_changed = _on_bri_changed
    notifier = NotificationManager(
        cfg,
        state,
        backend,
        on_popup_banner=lambda req: ui_ref["ui"].show_banner(req) if ui_ref["ui"] is not None else None,
    )
    mqtt_agent = MqttAgent(
        cfg, state, backend, brightness, ambilight, notifier, _refresh_ui,
        tv_ctrl=tv_ctrl, voice=voice, arylic=arylic,
    )
    mqtt_ref["mqtt"] = mqtt_agent
    remote_input = RemoteInputServer(backend)

    # Initial readings
    brightness.read_brightness()
    aud = backend.get_audio_state()
    if aud.volume is not None:
        state["volume"] = aud.volume
    if aud.muted is not None:
        state["muted"] = aud.muted

    if cfg.get("audio_keepalive", True):
        backend.start_audio_keepalive()
    if cfg.get("remote_input", True):
        remote_input.start(int(cfg.get("remote_port", 8765)))

    # Start HyperHDR sidecar ONLY if explicitly enabled (0% CPU / 0 MB RAM when disabled)
    if ambilight.enabled:
        ambilight.start()
    else:
        log.info("Ambilight (HyperHDR) disabled — sidecar NOT started (0%% overhead)")

    # Start direct LAN TV controller & Arylic volume bridge ONLY if enabled
    if tv_ctrl.enabled:
        tv_ctrl.start()
    if arylic.enabled:
        arylic.start()

    def _on_display_power(is_on: bool) -> None:
        prev = state["display_on"]
        state["display_on"] = is_on
        if is_on != prev:
            log.info("Display power state -> %s", "ON" if is_on else "OFF")
            if is_on:
                state["keep_awake_screen_off"] = False
            ambilight.on_display_power_change(is_on)
        mqtt_agent.publish_raw(f"{mqtt_agent.prefix}/display_on", "ON" if is_on else "OFF", qos=1, retain=True)

    def _on_suspend() -> None:
        backend.stop_audio_keepalive()
        ambilight.on_suspend()

    backend.start_background_monitors(_on_display_power, _on_suspend, brightness.handle_laptop_fn_change)
    mqtt_agent.start()

    if state["auto_brightness"]:
        brightness.set_brightness_target("all", compute_circadian_brightness(), from_auto=True)

    _shutdown_lock = threading.Lock()
    _shutting_down = {"done": False}

    def _shutdown(restart: bool = False) -> None:
        with _shutdown_lock:
            if _shutting_down["done"]:
                return
            _shutting_down["done"] = True
        log.info("Shutting down DeskLink (restart=%s)...", restart)
        if not restart:
            ambilight.on_suspend()
        remote_input.stop()
        tv_ctrl.stop()
        arylic.stop()
        ambilight.stop()
        mqtt_agent.stop()
        backend.stop()
        if ui_ref["ui"] is not None:
            ui_ref["ui"].stop()
        if tray_ref["tray"] is not None:
            tray_ref["tray"].stop()
        if restart:
            if sys.platform != "win32" and os.environ.get("INVOCATION_ID"):
                # Managed by systemd --user (Restart=always): exit cleanly so systemd restarts us
                log.info("Running under systemd — exiting for clean systemd restart")
                os._exit(0)
            try:
                cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "desklink"]
                if args.config:
                    cmd.extend(["--config", str(args.config)])
                if args.headless:
                    cmd.append("--headless")
                subprocess.Popen(cmd, cwd=str(app_dir), close_fds=True)
            except Exception as ex:
                log.error("Restart spawn failed: %s", ex)
        os._exit(0)

    def _signal_handler(_signum, _frame) -> None:
        threading.Thread(target=_shutdown, args=(False,), daemon=True, name="DeskLinkSignalShutdown").start()

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    if args.headless:
        log.info("DeskLink v%s running in headless mode", __version__)
        while True:
            time.sleep(1.0)
    else:
        from desklink.ui.app_ui import UiController
        from desklink.ui.tray import TrayController

        ui = UiController(
            cfg, state, backend, brightness, mqtt_agent, ambilight,
            on_restart=lambda: _shutdown(True), config_path=args.config,
            tv_ctrl=tv_ctrl, arylic=arylic, voice=voice,
            on_quit=lambda: _shutdown(False),
        )
        ui_ref["ui"] = ui
        ui.start()

        def _on_rmb() -> None:
            if voice.assist_enabled:
                voice.trigger_assist_listen()
            else:
                ui.open_popup()

        tray = TrayController(
            cfg, state, brightness, mqtt_agent, ambilight,
            on_open_popup=ui.open_popup,
            on_open_settings=ui.open_settings,
            on_open_advanced=ui.open_advanced,
            on_quit=lambda: _shutdown(False),
            on_right_click=_on_rmb,
            tv_ctrl=tv_ctrl,
            arylic=arylic,
        )
        tray_ref["tray"] = tray
        tray.run()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
