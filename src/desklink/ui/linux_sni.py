"""Native Linux StatusNotifierItem (org.kde.StatusNotifierItem) tray icon via dbus-fast.

Provides crisp native RGBA icons on KDE Plasma 6 Wayland / GNOME / XFCE without GTK/AppIndicator/XEmbed:
- Native ARGB32 IconPixmap directly from Pillow image (never blurry or blank!)
- Native left-click (Activate) -> opens DeskLink Control Center popup
- Native middle-click (SecondaryActivate) -> toggles Auto-Brightness + Ambient
- Native scroll-wheel (Scroll) -> smooth +/- 5% brightness control right over the tray icon!
- Native right-click (ContextMenu) -> opens DeskLink context menu
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Callable, Optional

from PIL import Image

log = logging.getLogger("desklink.ui.linux_sni")


def pil_to_sni_pixmap(img: Image.Image) -> list[list]:
    """Convert Pillow RGBA image to org.kde.StatusNotifierItem IconPixmap [(w, h, ARGB_bytes)]."""
    rgba = img.convert("RGBA")
    w, h = rgba.size
    raw = rgba.tobytes("raw", "RGBA")
    # Convert RGBA -> network-byte-order ARGB (A, R, G, B)
    argb = bytearray(len(raw))
    argb[0::4] = raw[3::4]
    argb[1::4] = raw[0::4]
    argb[2::4] = raw[1::4]
    argb[3::4] = raw[2::4]
    return [[w, h, bytes(argb)]]


_last_sni_click: tuple[int, int, float] = (0, 0, 0.0)


def get_last_sni_click(max_age: float = 5.0) -> Optional[tuple[int, int]]:
    x, y, ts = _last_sni_click
    if (x > 0 or y > 0) and (time.monotonic() - ts) <= max_age:
        return (x, y)
    return None


class LinuxStatusNotifierTray:
    """Pure-Python D-Bus StatusNotifierItem implementation using dbus-fast."""

    def __init__(
        self,
        title: str,
        initial_image: Image.Image,
        on_activate: Callable[[], None],
        on_secondary_activate: Callable[[], None],
        on_scroll: Callable[[int], None],
        on_context_menu: Callable[[int, int], None],
    ) -> None:
        self._title = title
        self._pixmap = pil_to_sni_pixmap(initial_image)
        self._on_activate = on_activate
        self._on_secondary_activate = on_secondary_activate
        self._on_scroll = on_scroll
        self._on_context_menu = on_context_menu

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._iface = None
        self._stop_future: Optional[asyncio.Future] = None
        self.visible = False

    def update(self, img: Image.Image, title: str) -> None:
        self._pixmap = pil_to_sni_pixmap(img)
        self._title = title
        if self._loop and self._iface and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._emit_updates)
            except Exception:
                pass

    def _emit_updates(self) -> None:
        if self._iface is not None:
            try:
                self._iface.NewIcon()
                self._iface.NewToolTip()
            except Exception:
                pass

    def stop(self) -> None:
        self.visible = False
        if self._loop and self._stop_future and not self._stop_future.done():
            try:
                self._loop.call_soon_threadsafe(self._stop_future.set_result, True)
            except Exception:
                pass

    def run(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        from dbus_fast import Variant
        from dbus_fast.aio import MessageBus
        from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method, signal

        parent = self

        class StatusNotifierItem(ServiceInterface):
            def __init__(self) -> None:
                super().__init__("org.kde.StatusNotifierItem")

            @dbus_property(access=PropertyAccess.READ)
            def Category(self) -> "s":
                return "Hardware"

            @dbus_property(access=PropertyAccess.READ)
            def Id(self) -> "s":
                return "desklink"

            @dbus_property(access=PropertyAccess.READ)
            def Title(self) -> "s":
                return "DeskLink"

            @dbus_property(access=PropertyAccess.READ)
            def Status(self) -> "s":
                return "Active"

            @dbus_property(access=PropertyAccess.READ)
            def WindowId(self) -> "u":
                return 0

            @dbus_property(access=PropertyAccess.READ)
            def IconName(self) -> "s":
                return ""

            @dbus_property(access=PropertyAccess.READ)
            def IconPixmap(self) -> "a(iiay)":
                return parent._pixmap

            @dbus_property(access=PropertyAccess.READ)
            def OverlayIconName(self) -> "s":
                return ""

            @dbus_property(access=PropertyAccess.READ)
            def OverlayIconPixmap(self) -> "a(iiay)":
                return []

            @dbus_property(access=PropertyAccess.READ)
            def AttentionIconName(self) -> "s":
                return ""

            @dbus_property(access=PropertyAccess.READ)
            def AttentionIconPixmap(self) -> "a(iiay)":
                return []

            @dbus_property(access=PropertyAccess.READ)
            def ToolTip(self) -> "(sa(iiay)ss)":
                return ["", [], "DeskLink", parent._title]

            @dbus_property(access=PropertyAccess.READ)
            def ItemIsMenu(self) -> "b":
                return False

            @dbus_property(access=PropertyAccess.READ)
            def Menu(self) -> "o":
                return "/NO_DBUSMENU"

            @method()
            def ContextMenu(self, x: "i", y: "i"):
                global _last_sni_click
                if int(x) > 0 or int(y) > 0:
                    _last_sni_click = (int(x), int(y), time.monotonic())
                threading.Thread(target=parent._on_context_menu, args=(int(x), int(y)), daemon=True).start()

            @method()
            def Activate(self, x: "i", y: "i"):
                global _last_sni_click
                if int(x) > 0 or int(y) > 0:
                    _last_sni_click = (int(x), int(y), time.monotonic())
                threading.Thread(target=parent._on_activate, daemon=True).start()

            @method()
            def SecondaryActivate(self, x: "i", y: "i"):
                threading.Thread(target=parent._on_secondary_activate, daemon=True).start()

            @method()
            def Scroll(self, delta: "i", orientation: "s"):
                if str(orientation).lower() in ("vertical", ""):
                    try:
                        parent._on_scroll(int(delta))
                    except Exception:
                        pass

            @signal()
            def NewTitle(self):
                pass

            @signal()
            def NewIcon(self):
                pass

            @signal()
            def NewToolTip(self):
                pass

            @signal()
            def NewStatus(self) -> "s":
                return "Active"

        self._loop = asyncio.get_running_loop()
        self._stop_future = self._loop.create_future()

        bus = await MessageBus().connect()
        iface = StatusNotifierItem()
        self._iface = iface
        bus.export("/StatusNotifierItem", iface)

        bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        await bus.request_name(bus_name)

        # Register with KDE/Freedesktop StatusNotifierWatcher
        intro = await bus.introspect("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
        proxy = bus.get_proxy_object("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher", intro)
        watcher = proxy.get_interface("org.kde.StatusNotifierWatcher")
        await watcher.call_register_status_notifier_item(bus_name)

        self.visible = True
        log.info("Native D-Bus StatusNotifierItem tray icon registered (%s)", bus_name)
        try:
            await self._stop_future
        finally:
            self.visible = False
            bus.disconnect()
