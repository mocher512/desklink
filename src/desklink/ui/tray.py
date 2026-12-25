"""Cross-platform System Tray icon renderer & pystray controller."""
from __future__ import annotations

import logging
import sys
import threading
import webbrowser
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont

from desklink.ambilight import HyperHDRManager
from desklink.brightness import BrightnessController, is_brightness_calibration_active
from desklink.mqtt_agent import MqttAgent
from desklink.state import AppState

log = logging.getLogger("desklink.ui.tray")


def _load_font(size: int):
    candidates = (
        ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"]
        if sys.platform == "win32"
        else ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def make_tray_image(
    val: int,
    connected: bool,
    auto_on: bool = False,
    lg32_sync: bool = False,
    ambilight_on: bool = False,
) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    bg = (22, 22, 24, 255) if connected else (52, 20, 22, 255)
    if not connected:
        ring = (255, 69, 58, 255)
    elif ambilight_on:
        ring = (191, 90, 242, 255)
    elif auto_on:
        ring = (48, 209, 88, 255)
    elif lg32_sync:
        ring = (10, 132, 255, 255)
    else:
        ring = (255, 159, 10, 255)

    draw.rounded_rectangle([2, 2, size - 3, size - 3], radius=16, fill=bg, outline=ring, width=4)

    text = str(max(0, min(100, int(val))))
    font = _load_font(24 if len(text) == 3 else 32)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (size - tw) // 2 - bbox[0]
    ty = (size - th) // 2 - bbox[1] + (6 if (auto_on or lg32_sync) else 0)
    draw.text((tx, ty), text, fill=(245, 245, 247, 255), font=font)

    # Top-left Ambient lightbulb
    bulb_fill = (255, 214, 10, 255) if lg32_sync else (72, 72, 74, 255)
    draw.ellipse([0, 0, 24, 24], fill=(22, 22, 24, 240))
    draw.ellipse([4, 2, 20, 17], fill=bulb_fill, outline=(22, 22, 24, 255), width=2)
    draw.rectangle([8, 16, 16, 20], fill=bulb_fill)
    draw.rounded_rectangle([8, 19, 16, 24], radius=2, fill=(210, 210, 215, 255) if lg32_sync else (99, 99, 102, 255))

    # Top-right green dot when Auto-Brightness active
    if auto_on:
        dot_c = (48, 209, 88, 255) if connected else (100, 210, 255, 255)
        draw.ellipse([size - 24, 1, size - 2, 23], fill=dot_c, outline=(22, 22, 24, 255), width=3)

    # Bottom-right red dot when Offline
    if not connected:
        draw.ellipse([size - 20, size - 20, size - 2, size - 2], fill=(255, 69, 58, 255), outline=(22, 22, 24, 255), width=3)

    return img


class TrayController:
    def __init__(
        self,
        cfg: dict,
        state: AppState,
        brightness: BrightnessController,
        mqtt_agent: MqttAgent,
        ambilight: HyperHDRManager,
        on_open_popup: Callable[[], None],
        on_open_settings: Callable[[], None],
        on_open_advanced: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.brightness = brightness
        self.mqtt_agent = mqtt_agent
        self.ambilight = ambilight
        self._on_open_popup = on_open_popup
        self._on_open_settings = on_open_settings
        self._on_open_advanced = on_open_advanced
        self._on_quit = on_quit
        self._icon = None

    def update(self) -> None:
        if self._icon is None or not getattr(self._icon, "visible", False):
            return
        try:
            tv_only = bool((self.cfg.get("tv_mqtt_prefix") or "").strip()) and not self.state["has_laptop"] and not self.state["has_ext"]
            cal_active = is_brightness_calibration_active(self.brightness.calibration())
            bri = self.state["tv_contrast"] if tv_only else (
                self.state["bri_all"] if (cal_active or not self.state["has_ext"]) else self.state["bri_ext"]
            )
            self._icon.icon = make_tray_image(
                bri,
                self.state["mqtt_connected"],
                self.state["auto_brightness"],
                self.state["lg32_sync"],
                self.state["ambilight_on"] if self.ambilight.enabled else False,
            )
            ha_str = "Online" if self.state["mqtt_connected"] else "OFFLINE"
            tip = (
                f"DeskLink ({ha_str}) | Jasn:{bri}% Glos:{self.state['volume']}% | "
                f"CPU:{self.state['cpu']:.0f}% RAM:{self.state['ram']:.0f}% GPU:{self.state['gpu']:.0f}%"
            )
            self._icon.title = tip[:124]
        except Exception:
            pass

    def run(self) -> None:
        import pystray

        def _bg(fn, *args):
            threading.Thread(target=fn, args=args, daemon=True).start()

        items = [
            pystray.MenuItem("Otwórz panel DeskLink", lambda i, it: self._on_open_popup(), default=True),
            pystray.MenuItem(
                "Auto jasność",
                lambda i, it: _bg(self.brightness.set_auto_brightness, not self.state["auto_brightness"]),
                checked=lambda item: self.state["auto_brightness"],
            ),
            pystray.MenuItem(
                "Synchro Ambient",
                lambda i, it: _bg(self.brightness.set_lg32_sync, not self.state["lg32_sync"]),
                checked=lambda item: self.state["lg32_sync"],
            ),
            pystray.MenuItem(
                "Blokada usypiania (Nie usypiaj)",
                lambda i, it: _bg(self.mqtt_agent.set_keep_awake, not self.state["keep_awake"]),
                checked=lambda item: self.state["keep_awake"],
            ),
        ]
        if self.ambilight.enabled:
            items.append(
                pystray.MenuItem(
                    "Ambilight (HyperHDR)",
                    lambda i, it: _bg(self.ambilight.set_enabled_state, not self.state["ambilight_on"]),
                    checked=lambda item: self.state["ambilight_on"],
                )
            )
            items.append(
                pystray.MenuItem(
                    "Konfigurator stref HyperHDR (WebUI)...",
                    lambda i, it: webbrowser.open(f"http://127.0.0.1:{self.ambilight.port}"),
                )
            )

        items.extend([
            pystray.MenuItem("Opcje zaawansowane (Monitor DDC/CI)...", lambda i, it: self._on_open_advanced()),
            pystray.MenuItem("Ustawienia (MQTT / Czujniki / Ambilight)...", lambda i, it: self._on_open_settings()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Play / Pauza", lambda i, it: _bg(self.mqtt_agent.backend.send_media_key, "play_pause")),
            pystray.MenuItem("Następny utwór", lambda i, it: _bg(self.mqtt_agent.backend.send_media_key, "next")),
            pystray.MenuItem("Poprzedni utwór", lambda i, it: _bg(self.mqtt_agent.backend.send_media_key, "prev")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Wygaś ekrany", lambda i, it: _bg(self.mqtt_agent._handle_command, "screen_off", "PRESS")),
            pystray.MenuItem("Zablokuj ekran", lambda i, it: _bg(self.mqtt_agent._handle_command, "lock", "PRESS")),
            pystray.MenuItem("Uśpij", lambda i, it: _bg(self.mqtt_agent._handle_command, "sleep", "PRESS")),
            pystray.MenuItem("Hibernuj", lambda i, it: _bg(self.mqtt_agent._handle_command, "hibernate", "PRESS")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Zakończ DeskLink", lambda i, it: self._on_quit()),
        ])

        bri = self.state["bri_ext"] if self.state["has_ext"] else self.state["bri_all"]
        self._icon = pystray.Icon(
            "DeskLink",
            make_tray_image(bri, False, self.state["auto_brightness"], self.state["lg32_sync"]),
            f"DeskLink ({self.mqtt_agent.identity['hostname']})",
            pystray.Menu(*items),
        )

        def _setup(icon):
            icon.visible = True
            self.update()
            log.info("System tray icon is visible")

        self._icon.run(setup=_setup)

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
