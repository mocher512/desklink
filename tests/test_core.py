"""Unit tests for DeskLink core, selective hardware loading, notifications, Ambilight & sysfs telemetry."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from desklink.ambilight import (
    HyperHDRManager,
    WledDevice,
    build_hyperhdr_device_config,
    discover_wled_devices,
    map_wled_brightness,
    update_hyperhdr_db_device,
)
from desklink.arylic import ArylicBridge, ArylicClient
from desklink.backends.base import NotificationRequest, PlatformBackend
from desklink.backends.linux.telemetry import RaplReader, read_battery_power, read_drm_gpu, read_hwmon
from desklink.backends.windows.display import parse_ddc_vcp_caps
from desklink.brightness import BrightnessController, compute_circadian_brightness, get_brightness_calibration, map_brightness
from desklink.config import default_config, load_config, resolve_identity, save_config, update_config
from desklink.ha_voice import HaVoiceManager, measure_mic_level_rms
from desklink.mqtt_agent import SmartPublisher
from desklink.notifications import NotificationManager, parse_notification_payload
from desklink.philips_tv import JointSpaceClient, TvController
from desklink.sensors import default_enabled_sensors, get_required_hw_groups, needs_hardware_backend
from desklink.sound_gen import get_preset_wav
from desklink.state import AppState
from desklink.ui.tray import make_tray_image


class TestZeroOverheadAndSensors(unittest.TestCase):
    def test_defaults_have_zero_hardware_overhead(self):
        cfg = default_config()
        self.assertFalse(cfg["ambilight_enabled"])
        self.assertFalse(needs_hardware_backend(cfg["enabled_sensors"]))
        self.assertEqual(get_required_hw_groups(cfg["enabled_sensors"]), set())

    def test_selective_hw_groups_only_open_needed_subsystem(self):
        enabled = default_enabled_sensors()
        enabled["cpu_temp"] = True
        self.assertTrue(needs_hardware_backend(enabled))
        self.assertEqual(get_required_hw_groups(enabled), {"cpu"})

        enabled["fan_rpm"] = True
        self.assertEqual(get_required_hw_groups(enabled), {"cpu", "motherboard"})

    def test_legacy_winlink_v2_migration(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text(
                json.dumps(
                    {
                        "host": "192.168.1.70",
                        "device_name": "VivoBook",
                        "lhm_enabled": False,
                        "send_temps": True,
                        "send_power": True,
                        "send_disk": False,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertFalse(needs_hardware_backend(cfg["enabled_sensors"]))
            self.assertFalse(cfg["enabled_sensors"]["disk_c"])
            self.assertFalse(cfg["enabled_sensors"]["cpu_temp"])

    def test_identity_namespace(self):
        cfg = default_config()
        cfg["device_name"] = "MultiPC"
        cfg["mqtt_namespace"] = "winlink"
        ident = resolve_identity(cfg)
        self.assertEqual(ident["dev_id"], "winlink_multipc")
        self.assertEqual(ident["prefix"], "winlink/multipc")


class TestBrightnessAndDdc(unittest.TestCase):
    def test_calibration_mapping(self):
        cal = get_brightness_calibration(
            {"bri_ext_offset": -10, "bri_ext_multiplier": 1.2, "bri_ext_min": 5, "bri_ext_max": 95, "bri_laptop_min": 10, "bri_laptop_max": 90}
        )
        self.assertEqual(map_brightness(50, cal), (50, 50))
        self.assertEqual(map_brightness(0, cal), (10, 5))
        self.assertEqual(map_brightness(100, cal), (90, 95))

    def test_circadian_curve(self):
        night = time.struct_time((2026, 1, 1, 2, 0, 0, 0, 1, 0))
        noon = time.struct_time((2026, 1, 1, 12, 0, 0, 0, 1, 0))
        self.assertEqual(compute_circadian_brightness(night), 4)
        self.assertEqual(compute_circadian_brightness(noon), 90)

    def test_vcp_caps_parser(self):
        caps = "(prot(monitor)type(LCD)model(LG32)vcp(10 12 14(05 08 0B) 60(0F 11 12)))"
        parsed = parse_ddc_vcp_caps(caps)
        self.assertIn(0x10, parsed)
        self.assertEqual(parsed[0x14], [0x05, 0x08, 0x0B])
        self.assertEqual(parsed[0x60], [0x0F, 0x11, 0x12])


class TestSmartPublisher(unittest.TestCase):
    def test_delta_active_min_and_max_age(self):
        sent = []
        pub = SmartPublisher(lambda k, v, r: sent.append((k, v)))
        self.assertTrue(pub.publish_if_needed("cpu", 10.0, delta=5.0, max_age=30.0, now=100.0))
        self.assertFalse(pub.publish_if_needed("cpu", 12.0, delta=5.0, max_age=30.0, now=105.0))
        self.assertTrue(pub.publish_if_needed("cpu", 16.0, delta=5.0, max_age=30.0, now=106.0))
        self.assertTrue(pub.publish_if_needed("cpu", 16.0, delta=5.0, max_age=30.0, now=140.0))
        self.assertEqual(len(sent), 3)


class TestNotificationsAndSound(unittest.TestCase):
    def test_parse_plain_and_json_payloads(self):
        r1 = parse_notification_payload("Pranie skonczone!")
        self.assertEqual(r1.title, "Home Assistant")
        self.assertEqual(r1.message, "Pranie skonczone!")
        self.assertEqual(r1.sound, "default")

        r2 = parse_notification_payload('{"title":"Alarm","message":"Drzwi otwarte","sound":"alarm","popup":true,"duration":12}')
        self.assertEqual(r2.title, "Alarm")
        self.assertEqual(r2.sound, "alarm")
        self.assertTrue(r2.popup)
        self.assertEqual(r2.duration, 12)

    def test_sound_presets_generate_valid_wav(self):
        for preset in ("default", "chime", "ding", "beep", "alarm"):
            data = get_preset_wav(preset)
            self.assertIsNotNone(data)
            self.assertTrue(data.startswith(b"RIFF"))
            self.assertIn(b"WAVE", data[:16])
        self.assertIsNone(get_preset_wav("none"))

    def test_notification_manager_respects_toggles(self):
        backend = MagicMock(spec=PlatformBackend)
        backend.show_notification.return_value = True
        state = AppState()
        banners = []
        mgr = NotificationManager(
            {"notifications_enabled": True, "notification_sounds": False},
            state,
            backend,
            on_popup_banner=banners.append,
        )
        mgr.handle_notify('{"title":"Test","message":"Hej","sound":"chime","popup":true}')
        backend.show_notification.assert_called_once()
        backend.play_sound.assert_not_called()
        self.assertEqual(len(banners), 1)

        state["notifications_enabled"] = False
        self.assertFalse(mgr.handle_notify("Ignored"))


class TestAmbilightLazy(unittest.TestCase):
    def test_hyperhdr_never_starts_when_disabled(self):
        cfg = default_config()
        cfg["ambilight_enabled"] = False
        state = AppState()
        mgr = HyperHDRManager(cfg, state, lambda *_: None, lambda: None)
        self.assertFalse(mgr.start())
        self.assertFalse(state["ambilight_running"])

    def test_ambilight_presets_and_linked_brightness(self):
        cfg = default_config()
        cfg["ambilight_enabled"] = True
        cfg["ambilight_sync_brightness"] = True
        state = AppState()
        published = []
        mgr = HyperHDRManager(cfg, state, lambda k, v, r: published.append((k, v)), lambda: None)
        mgr._client = MagicMock()
        mgr._client.set_component.return_value = True
        mgr._client.set_color.return_value = True
        mgr._client.set_brightness.return_value = True
        mgr._client.clear.return_value = True

        # Solid color preset
        self.assertTrue(mgr.set_mode("Ciepły biały"))
        mgr._client.set_color.assert_called_with(255, 175, 95, priority=50)
        self.assertEqual(state["ambilight_mode"], "Ciepły biały")

        # Screen capture mode
        self.assertTrue(mgr.set_mode("Ekran (Ambilight)"))
        mgr._client.clear.assert_called_with(priority=50)

        # Linked brightness follows monitor brightness
        mgr.on_screen_brightness_change(42)
        mgr._client.set_brightness.assert_called_with(42)

        # Separate brightness ignores monitor brightness
        mgr._client.set_brightness.reset_mock()
        mgr.set_sync_brightness(False)
        mgr.on_screen_brightness_change(80)
        mgr._client.set_brightness.assert_not_called()

    def test_usb_vs_ip_device_config_builder(self):
        usb_cfg = build_hyperhdr_device_config("usb", usb_port="COM4", baudrate=115200, led_count=72)
        self.assertEqual(usb_cfg["type"], "adalight")
        self.assertEqual(usb_cfg["output"], "COM4")
        self.assertEqual(usb_cfg["rate"], 115200)
        self.assertFalse(usb_cfg["awa_mode"])
        self.assertFalse(usb_cfg["espHandshake"])

        ip_cfg = build_hyperhdr_device_config("ip", wled_ip="192.168.1.155", led_count=60)
        self.assertEqual(ip_cfg["type"], "wled")
        self.assertEqual(ip_cfg["host"], "192.168.1.155")
        self.assertFalse(ip_cfg["restoreOriginalState"])

        self.assertIsNone(build_hyperhdr_device_config("webui"))

    def test_update_hyperhdr_db_device_preserves_color_order(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "hyperhdr.db"
            conn = sqlite3.connect(str(dbp))
            conn.execute("CREATE TABLE settings (type TEXT, config TEXT, hyperhdr_instance INTEGER, updated_at TEXT)")
            conn.execute(
                "INSERT INTO settings VALUES ('device', ?, 0, '2026-01-01T00:00:00Z')",
                (json.dumps({"type": "wled", "host": "192.168.1.53", "colorOrder": "grb"}),),
            )
            conn.commit()
            conn.close()

            usb_cfg = build_hyperhdr_device_config("usb", usb_port="COM5", baudrate=115200)
            self.assertTrue(update_hyperhdr_db_device(dbp, usb_cfg))

            conn = sqlite3.connect(str(dbp))
            saved = json.loads(conn.execute("SELECT config FROM settings WHERE type='device'").fetchone()[0])
            conn.close()
            self.assertEqual(saved["type"], "adalight")
            self.assertEqual(saved["output"], "COM5")
            self.assertEqual(saved["rate"], 115200)
            self.assertFalse(saved["awa_mode"])
            self.assertFalse(saved["espHandshake"])
            self.assertEqual(saved["colorOrder"], "grb")

    def test_wled_discovery_filters_valid_devices(self):
        with (
            patch("desklink.ambilight._mdns_query_wled_ips", return_value={"192.168.1.50"}),
            patch("desklink.ambilight._arp_table_ips", return_value={"192.168.1.51"}),
            patch(
                "desklink.ambilight.probe_wled_ip",
                side_effect=lambda ip, timeout=0.55: WledDevice(ip=ip, name="LG32", led_count=64, version="0.14.4")
                if ip == "192.168.1.50"
                else None,
            ),
        ):
            devs = discover_wled_devices(timeout=0.1)
            self.assertEqual(len(devs), 1)
            self.assertEqual(devs[0].ip, "192.168.1.50")
            self.assertEqual(devs[0].led_count, 64)
            self.assertIn("LG32", devs[0].label)


@unittest.skipIf(sys.platform == "win32", "Linux sysfs paths (intel-rapl:0) are POSIX-only")
class TestLinuxSysfsTelemetry(unittest.TestCase):
    def test_mock_hwmon_rapl_battery_drm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # hwmon CPU + NVMe + Fan
            hw0 = root / "hwmon" / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("coretemp\n")
            (hw0 / "temp1_label").write_text("Package id 0\n")
            (hw0 / "temp1_input").write_text("54500\n")

            hw1 = root / "hwmon" / "hwmon1"
            hw1.mkdir(parents=True)
            (hw1 / "name").write_text("nvme\n")
            (hw1 / "temp1_input").write_text("41000\n")

            hw2 = root / "hwmon" / "hwmon2"
            hw2.mkdir(parents=True)
            (hw2 / "name").write_text("nct6775\n")
            (hw2 / "temp1_label").write_text("SYSTIN\n")
            (hw2 / "temp1_input").write_text("36000\n")
            (hw2 / "fan1_input").write_text("1250\n")

            res = read_hwmon({"cpu", "storage", "motherboard"}, root=root / "hwmon")
            self.assertEqual(res["cpu_temp"], 54.5)
            self.assertEqual(res["disk_temp"], 41.0)
            self.assertEqual(res["mb_temp"], 36.0)
            self.assertEqual(res["fan_rpm"], 1250)

            # Battery power
            bat = root / "psy" / "BAT0"
            bat.mkdir(parents=True)
            (bat / "power_now").write_text("14500000\n")
            self.assertEqual(read_battery_power(root=root / "psy"), 14.5)

            # DRM GPU
            dev = root / "drm" / "card0" / "device"
            dev.mkdir(parents=True)
            (dev / "gpu_busy_percent").write_text("33\n")
            (dev / "mem_info_vram_used").write_text("2000\n")
            (dev / "mem_info_vram_total").write_text("8000\n")
            drm = read_drm_gpu(root=root / "drm")
            self.assertEqual(drm["gpu"], 33.0)
            self.assertEqual(drm["gpu_vram"], 25.0)

            # RAPL
            rapl_zone = root / "rapl" / "intel-rapl:0"
            rapl_zone.mkdir(parents=True)
            (rapl_zone / "name").write_text("package-0\n")
            (rapl_zone / "energy_uj").write_text("1000000\n")
            reader = RaplReader(root=root / "rapl")
            reader.read_watts()
            time.sleep(0.08)
            (rapl_zone / "energy_uj").write_text("2000000\n")
            w = reader.read_watts()
            self.assertIsNotNone(w["cpu_power"])
            self.assertGreater(w["cpu_power"], 0.0)


class TestV12StandaloneAndModules(unittest.TestCase):
    def test_v12_defaults_and_ui_sensors_separation(self):
        cfg = default_config()
        self.assertTrue(cfg["ha_enabled"])
        self.assertFalse(cfg["notifications_muted"])
        self.assertIn("ui_sensors", cfg)
        self.assertIn("monitor_sync_map", cfg)
        self.assertEqual(cfg["ambilight_fps"], 30)
        self.assertFalse(cfg["tv_enabled"])
        self.assertFalse(cfg["arylic_enabled"])
        self.assertFalse(cfg["voice_tts_enabled"])
        self.assertFalse(cfg["voice_assist_enabled"])

    def test_wled_brightness_multiplier(self):
        cfg = {"wled_bri_multiplier": 1.2, "wled_bri_offset": -10, "wled_bri_min": 5, "wled_bri_max": 90}
        self.assertEqual(map_wled_brightness(50, cfg), 50)
        self.assertEqual(map_wled_brightness(0, cfg), 5)
        self.assertEqual(map_wled_brightness(100, cfg), 90)

    def test_notification_mute_suppresses_toast_and_sound(self):
        backend = MagicMock(spec=PlatformBackend)
        backend.show_notification.return_value = True
        state = AppState()
        mgr = NotificationManager({"notifications_enabled": True, "notifications_muted": True}, state, backend)
        self.assertFalse(mgr.handle_notify("Test muted"))
        self.assertFalse(mgr.handle_play_sound("chime"))
        backend.show_notification.assert_not_called()
        backend.play_sound.assert_not_called()

    def test_tray_icon_4_corners_and_listening_mode(self):
        import sys as _sys

        def _assert_tray_size(img):
            if _sys.platform == "win32":
                self.assertEqual(img.size[0], img.size[1])
                self.assertGreaterEqual(img.size[0], 16)
                self.assertLessEqual(img.size[0], 48)
            else:
                self.assertEqual(img.size, (64, 64))

        # All OK green border + WLED screen cyan + bell + Arylic speaker
        img1 = make_tray_image(
            75, connected=True, auto_on=True, ambilight_on=True,
            ha_enabled=True, wled_configured=True, wled_screen_mode=True, wled_ok=True,
            notif_configured=True, notif_muted=False,
            arylic_configured=True, arylic_ok=True,
        )
        _assert_tray_size(img1)

        # Standalone mode (ha_enabled=False, connected=False) -> NO red error border!
        img_standalone = make_tray_image(50, connected=False, ha_enabled=False)
        _assert_tray_size(img_standalone)

        # WLED offline + muted bell + TV offline
        img_err = make_tray_image(
            40, connected=True, ha_enabled=True,
            wled_configured=True, wled_ok=False,
            notif_configured=True, notif_muted=True,
            tv_configured=True, tv_ok=False,
        )
        _assert_tray_size(img_err)

        # Voice listening mode
        img_mic = make_tray_image(40, connected=True, voice_listening=True)
        _assert_tray_size(img_mic)

    def test_tv_controller_mapping_and_zero_overhead_when_disabled(self):
        cfg = default_config()
        cfg["tv_multiplier"] = 1.1
        cfg["tv_offset"] = -5
        cfg["tv_min"] = 15
        cfg["tv_max"] = 95
        state = AppState()
        ctrl = TvController(cfg, state, lambda *_: None, lambda: None)
        self.assertFalse(ctrl.enabled)
        self.assertEqual(ctrl.map_brightness(50), 50)
        self.assertEqual(ctrl.map_brightness(0), 15)
        self.assertEqual(ctrl.map_brightness(100), 95)

    def test_arylic_and_voice_rms_helpers(self):
        import struct

        cfg = default_config()
        state = AppState()
        bridge = ArylicBridge(cfg, state, lambda: None)
        self.assertFalse(bridge.enabled)

        voice = HaVoiceManager(cfg, state, lambda: None)
        self.assertFalse(voice.assist_enabled)
        self.assertFalse(voice.tts_enabled)

        silence = struct.pack("<8h", *([0] * 8))
        loud = struct.pack("<8h", *([12000, -12000] * 4))
        self.assertEqual(measure_mic_level_rms(silence), 0.0)
        self.assertGreater(measure_mic_level_rms(loud), 0.5)


class TestRefactorRegressions(unittest.TestCase):
    def test_update_config_merges_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "sub" / "config.json"
            base = default_config()
            base["device_name"] = "TestPC"
            base["auto_brightness"] = True
            save_config(base, cfg_path)

            updated = update_config({"auto_brightness": False, "notifications_muted": True}, cfg_path)
            self.assertEqual(updated["device_name"], "TestPC")
            self.assertFalse(updated["auto_brightness"])
            self.assertTrue(updated["notifications_muted"])

            reloaded = load_config(cfg_path)
            self.assertEqual(reloaded["device_name"], "TestPC")
            self.assertFalse(reloaded["auto_brightness"])
            self.assertTrue(reloaded["notifications_muted"])

    def test_adjust_brightness_smooth_coalesces_clamps_and_pauses_auto(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = default_config()
            cfg["auto_brightness"] = True
            save_config(cfg, cfg_path)

            state = AppState()
            state["bri_all"] = 50
            state["auto_brightness"] = True
            backend = MagicMock(spec=PlatformBackend)
            backend.list_monitors.return_value = []
            published: list[tuple[str, str, bool]] = []
            refreshed = []

            ctrl = BrightnessController(
                cfg,
                state,
                backend,
                lambda k, v, r: published.append((k, v, r)),
                lambda: refreshed.append(True),
                config_path=cfg_path,
            )

            self.assertEqual(ctrl.adjust_brightness_smooth(5), 55)
            self.assertEqual(ctrl.adjust_brightness_smooth(5), 60)
            self.assertEqual(ctrl.adjust_brightness_smooth(100), 100)
            self.assertEqual(ctrl.adjust_brightness_smooth(-200), 0)
            self.assertFalse(state["auto_brightness"])
            self.assertTrue(state["auto_paused"])
            self.assertGreaterEqual(len(refreshed), 4)

            # Wait briefly for fast worker to persist auto_brightness=False
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if load_config(cfg_path).get("auto_brightness") is False:
                    break
                time.sleep(0.02)
            self.assertFalse(load_config(cfg_path)["auto_brightness"])
            self.assertIn(("auto_brightness", "OFF", True), published)

    def test_apple_toggle_does_not_clobber_tk_widget_w(self):
        import ast

        theme_path = Path(__file__).resolve().parent.parent / "src" / "desklink" / "ui" / "theme.py"
        tree = ast.parse(theme_path.read_text(encoding="utf-8"), filename=str(theme_path))
        toggle_cls = next(
            (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AppleToggle"),
            None,
        )
        self.assertIsNotNone(toggle_cls)
        assigned_attrs = set()
        for node in ast.walk(toggle_cls):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                        assigned_attrs.add(t.attr)
        self.assertIn("_tw", assigned_attrs)
        self.assertIn("_th", assigned_attrs)
        self.assertNotIn("_w", assigned_attrs)

        # Also test live Tk instantiation when tkinter & a display are available
        try:
            import tkinter as tk
            from desklink.ui.theme import AppleToggle

            root = tk.Tk()
            root.withdraw()
        except Exception:
            return
        try:
            tog = AppleToggle(root, value=True, width=38, height=20)
            self.assertIsInstance(tog._w, str)
            self.assertEqual(tog._tw, 38)
            self.assertEqual(tog._th, 20)
            self.assertTrue(tog.get())
            tog.set(False)
            self.assertFalse(tog.get())
        finally:
            root.destroy()

    def test_wled_http_power_always_clears_live_override(self):
        from unittest import mock
        from desklink import ambilight as ambi_mod

        calls = []
        with mock.patch.object(ambi_mod, "_post_wled_state", side_effect=lambda ip, body, timeout=1.2: calls.append((ip, body)) or True):
            self.assertTrue(ambi_mod.set_wled_http_power("192.168.1.53", False))
            self.assertTrue(ambi_mod.set_wled_http_power("192.168.1.53", True))
        self.assertEqual(
            calls,
            [
                ("192.168.1.53", {"on": False, "lor": 2}),
                ("192.168.1.53", {"on": True, "lor": 0}),
            ],
        )

    def test_sync_brightness_and_lg32_sync_stay_consistent(self):
        from unittest import mock
        from desklink.ambilight import HyperHDRManager

        cfg = default_config()
        cfg["ambilight_enabled"] = False
        state = AppState()
        published = []
        pub = lambda t, p, r=True: published.append((t, p, r))

        backend = mock.MagicMock()
        bri = BrightnessController(cfg, state, backend, pub, lambda: None)
        ambi = HyperHDRManager(cfg, state, pub, lambda: None)

        ambi.set_sync_brightness(False)
        self.assertFalse(state["ambilight_sync_brightness"])
        self.assertFalse(state["lg32_sync"])
        self.assertIn(("ambilight_sync_brightness", "OFF", True), published)
        self.assertIn(("lg32_sync", "OFF", True), published)

        published.clear()
        bri.set_lg32_sync(True)
        self.assertTrue(state["lg32_sync"])
        self.assertTrue(state["ambilight_sync_brightness"])
        self.assertIn(("lg32_sync", "ON", True), published)
        self.assertIn(("ambilight_sync_brightness", "ON", True), published)

    def test_live_notification_parse_and_lifecycle(self):
        import json as _json
        import time as _time
        from desklink.notifications import format_remaining_time

        self.assertEqual(format_remaining_time(65), "01:05")
        self.assertEqual(format_remaining_time(3661), "1:01:01")

        target_when = _time.time() + 120
        raw_start = _json.dumps({
            "title": "Opiekacz się nagrzewa",
            "message": "Szacowany koniec ok. 13:55",
            "sound": "none",
            "urgency": "low",
            "popup": False,
            "tag": "agd_postep_opiekacz",
            "chronometer": True,
            "when": int(target_when),
        })
        parsed = parse_notification_payload(raw_start)
        self.assertEqual(parsed.tag, "agd_postep_opiekacz")
        self.assertTrue(parsed.chronometer)
        self.assertFalse(parsed.clear)
        self.assertEqual(parsed.when, float(int(target_when)))

        raw_clear = _json.dumps({
            "title": "",
            "message": "",
            "tag": "agd_postep_opiekacz",
            "clear": True,
        })
        parsed_clear = parse_notification_payload(raw_clear)
        self.assertTrue(parsed_clear.clear)
        self.assertEqual(parsed_clear.tag, "agd_postep_opiekacz")

        backend = MagicMock(spec=PlatformBackend)
        backend.show_notification.return_value = True
        backend.close_notification.return_value = True
        state = AppState()
        mgr = NotificationManager(
            {"notifications_enabled": True, "notification_sounds": True},
            state,
            backend,
            tick_interval=0.04,
        )
        try:
            self.assertTrue(mgr.handle_notify(raw_start))
            _time.sleep(0.14)
            # Initial call + at least 1 live update tick
            self.assertGreaterEqual(backend.show_notification.call_count, 2)
            first_req = backend.show_notification.call_args_list[0].args[0]
            upd_req = backend.show_notification.call_args_list[1].args[0]
            self.assertFalse(first_req.is_update)
            self.assertTrue(upd_req.is_update)
            self.assertEqual(first_req.tag, "agd_postep_opiekacz")
            self.assertIn("Pozostało", first_req.progress_text)
            self.assertIsNotNone(first_req.progress)
            backend.play_sound.assert_not_called()

            # Clear must work even when notifications are muted
            state["notifications_muted"] = True
            self.assertTrue(mgr.handle_notify(raw_clear))
            backend.close_notification.assert_called_once_with("agd_postep_opiekacz")
            count_after_clear = backend.show_notification.call_count
            _time.sleep(0.10)
            self.assertEqual(backend.show_notification.call_count, count_after_clear)
        finally:
            mgr.stop()

    def test_linux_and_windows_live_notification_backends(self):
        from unittest import mock
        from desklink.backends.base import NotificationRequest
        from desklink.backends.linux import notify as linux_notify
        from desklink.backends.windows import notify as win_notify

        # Linux: notify-send -p -r + int32:value + busctl CloseNotification
        linux_notify._TAG_TO_ID.clear()
        run_calls = []

        def _fake_run(cmd, **kwargs):
            run_calls.append(cmd)
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = "42\n"
            return m

        with mock.patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}" if x in ("notify-send", "busctl") else None), \
             mock.patch("subprocess.run", side_effect=_fake_run):
            req1 = NotificationRequest(
                title="Opiekacz", message="⏱ Pozostało 02:00", urgency="low",
                tag="agd_test", chronometer=True, progress=0.25, is_update=False,
            )
            self.assertTrue(linux_notify.show_linux_notification(req1))
            self.assertEqual(linux_notify._TAG_TO_ID.get("agd_test"), 42)
            self.assertIn("-p", run_calls[-1])
            self.assertIn("int32:value:25", run_calls[-1])

            req2 = NotificationRequest(
                title="Opiekacz", message="⏱ Pozostało 01:00", urgency="low",
                tag="agd_test", chronometer=True, progress=0.5, is_update=True,
            )
            self.assertTrue(linux_notify.show_linux_notification(req2))
            self.assertIn("-r", run_calls[-1])
            self.assertIn("42", run_calls[-1])
            self.assertIn("int32:value:50", run_calls[-1])

            self.assertTrue(linux_notify.close_linux_notification("agd_test"))
            self.assertIn("CloseNotification", run_calls[-1])
            self.assertIn("42", run_calls[-1])
            self.assertNotIn("agd_test", linux_notify._TAG_TO_ID)

        # Windows: Toast XML with Tag/Group/NotificationData, silent Update, History.Remove
        win_notify._WIN_SEQ.clear()
        ps_init = win_notify._build_windows_toast_ps(NotificationRequest(
            title="Opiekacz", message="Szacowany koniec ok. 13:55",
            tag="agd_postep_opiekacz", chronometer=True, progress=0.35,
            progress_text="Pozostało 03:10", is_update=False,
        ))
        self.assertIn("$toast.Tag = 'agd_postep_opiekacz'", ps_init)
        self.assertIn("<progress value=\"{progressValue}\"", ps_init)
        self.assertIn("$data.Values['progressValue'] = '0.35'", ps_init)
        self.assertIn("$notifier.Show($toast)", ps_init)

        ps_upd = win_notify._build_windows_toast_ps(NotificationRequest(
            title="Opiekacz", message="Szacowany koniec ok. 13:55",
            tag="agd_postep_opiekacz", chronometer=True, progress=0.70,
            progress_text="Pozostało 01:20", is_update=True,
        ))
        self.assertIn("$notifier.Update($data, 'agd_postep_opiekacz', 'desklink')", ps_upd)
        self.assertNotIn("$notifier.Show", ps_upd)

        with mock.patch("subprocess.Popen") as popen_mock:
            self.assertTrue(win_notify.close_windows_toast("agd_postep_opiekacz"))
            popen_mock.assert_called_once()
            cmd_str = " ".join(popen_mock.call_args.args[0])
            self.assertIn("History.Remove('agd_postep_opiekacz', 'desklink', 'DeskLink')", cmd_str)

    def test_clean_subprocess_env_and_hwmon_priority(self):
        from desklink.config import clean_subprocess_env
        from desklink.backends.linux.telemetry import read_hwmon

        env = clean_subprocess_env(c_locale=True)
        self.assertEqual(env.get("LC_ALL"), "C")
        self.assertEqual(env.get("LANG"), "C")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # CPU hwmon where temp1 is Core 0 (45C) and temp2 is Package id 0 (62C)
            hw0 = root / "hwmon0"
            hw0.mkdir()
            (hw0 / "name").write_text("coretemp\n", encoding="utf-8")
            (hw0 / "temp1_label").write_text("Core 0\n", encoding="utf-8")
            (hw0 / "temp1_input").write_text("45000\n", encoding="utf-8")
            (hw0 / "temp2_label").write_text("Package id 0\n", encoding="utf-8")
            (hw0 / "temp2_input").write_text("62000\n", encoding="utf-8")

            # Wi-Fi card must NOT be picked up as motherboard temp
            hw1 = root / "hwmon1"
            hw1.mkdir()
            (hw1 / "name").write_text("iwlwifi_1\n", encoding="utf-8")
            (hw1 / "temp1_input").write_text("51000\n", encoding="utf-8")

            res = read_hwmon({"cpu", "motherboard"}, root=root)
            self.assertEqual(res["cpu_temp"], 62.0)
            self.assertIsNone(res["mb_temp"])

    def test_ambilight_screen_brightness_ignored_when_off(self):
        from unittest import mock
        from desklink.ambilight import HyperHDRManager

        cfg = default_config()
        cfg["ambilight_enabled"] = True
        cfg["ambilight_wled_ip"] = "192.168.1.53"
        state = AppState()
        state["ambilight_on"] = False
        state["ambilight_sync_brightness"] = True
        mgr = HyperHDRManager(cfg, state, lambda *a: None, lambda: None)

        with mock.patch("desklink.ambilight.set_wled_http_brightness") as http_bri:
            mgr.on_screen_brightness_change(75)
            http_bri.assert_not_called()

    def test_tray_hover_x_supports_negative_coordinates(self):
        from desklink.ui import tray as tray_mod

        tray_mod._hover_state["x"] = -450
        tray_mod._hover_state["y"] = 1050
        tray_mod._hover_state["ts"] = time.monotonic()
        self.assertEqual(tray_mod.get_tray_hover_x(), -450)

    def test_arylic_auto_usb_recovery_respects_active_streaming(self):
        from unittest import mock
        from desklink.arylic import ArylicBridge

        cfg = default_config()
        cfg["arylic_enabled"] = True
        cfg["arylic_ip"] = "192.168.1.205"
        state = AppState()
        bridge = ArylicBridge(cfg, state, lambda: None)

        # 1) Idle Wi-Fi (mode=0, status=stop) -> must switch to PCUSB
        with mock.patch("desklink.arylic.ArylicClient.get_status", return_value={"mode": "0", "status": "stop"}), \
             mock.patch("desklink.arylic.ArylicClient.switch_to_usb", return_value=True) as sw:
            self.assertTrue(bridge.ensure_usb_dac_mode(force=True))
            sw.assert_called_once()

        # 2) Active Spotify Connect (mode=31, status=play) -> must NOT interrupt
        bridge._last_usb_switch_ts = 0.0
        with mock.patch("desklink.arylic.ArylicClient.get_status", return_value={"mode": "31", "status": "play"}), \
             mock.patch("desklink.arylic.ArylicClient.switch_to_usb", return_value=True) as sw:
            self.assertFalse(bridge.ensure_usb_dac_mode(force=True))
            sw.assert_not_called()

        # 3) Stuck in HCI while reporting mode=51 with force=True -> must re-trigger PCUSB
        bridge._last_usb_switch_ts = 0.0
        with mock.patch("desklink.arylic.ArylicClient.get_status", return_value={"mode": "51", "status": "play"}), \
             mock.patch("desklink.arylic.ArylicClient.switch_to_usb", return_value=True) as sw:
            self.assertTrue(bridge.ensure_usb_dac_mode(force=True))
            sw.assert_called_once()


if __name__ == "__main__":
    unittest.main()
