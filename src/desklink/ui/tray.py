"""Cross-platform System Tray icon renderer & pystray controller.

On Windows includes 1:1 WinLink power features:
- Fixed tray icon ID (Windows 11 remembers pinned taskbar icon across restarts)
- Hover-tracked mouse wheel over tray icon -> smooth +/- 5% brightness control
- Single-click -> open Control Center popup; Double-click -> toggle Auto-Brightness + Ambient Sync
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
import webbrowser
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont

from desklink.ambilight import HyperHDRManager
from desklink.brightness import BrightnessController, is_brightness_calibration_active, map_brightness
from desklink.mqtt_agent import MqttAgent
from desklink.state import AppState

log = logging.getLogger("desklink.ui.tray")

_hover_state = {"ts": 0.0, "x": -9999, "y": -9999}


def get_tray_hover_x() -> Optional[int]:
    if _hover_state["x"] > 0 and (time.monotonic() - _hover_state["ts"]) < 5.0:
        return int(_hover_state["x"])
    return None


def _load_font(size: int):
    candidates = (
        ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"]
        if sys.platform == "win32"
        else [
            "/usr/share/fonts/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/Adwaita/AdwaitaSans-Bold.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def make_tray_image(
    val: int,
    connected: bool,
    auto_on: bool = False,
    lg32_sync: bool = False,
    ambilight_on: bool = False,
    *,
    ha_enabled: bool = True,
    wled_configured: bool = False,
    wled_ok: bool = True,
    wled_screen_mode: bool = False,
    notif_configured: bool = False,
    notif_muted: bool = False,
    arylic_configured: bool = False,
    arylic_ok: bool = True,
    tv_configured: bool = False,
    tv_ok: bool = True,
    voice_listening: bool = False,
) -> Image.Image:
    """Render 64x64 RGBA tray icon with status border + large, crisp 4-corner badges."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Special state: active HA Voice Assist listening (RMB)
    if voice_listening:
        draw.rounded_rectangle([2, 2, size - 3, size - 3], radius=15, fill=(14, 38, 61, 255), outline=(50, 173, 230, 255), width=5)
        draw.rounded_rectangle([25, 12, 39, 36], radius=7, fill=(255, 255, 255, 255))
        draw.arc([18, 18, 46, 42], start=0, end=180, fill=(100, 210, 255, 255), width=4)
        draw.line([(32, 42), (32, 51)], fill=(100, 210, 255, 255), width=4)
        draw.line([(23, 51), (41, 51)], fill=(100, 210, 255, 255), width=4)
        return img

    ha_err = ha_enabled and not connected
    local_err = (
        (wled_configured and not wled_ok)
        or (arylic_configured and not arylic_ok)
        or (tv_configured and not tv_ok)
    )

    bg = (52, 20, 22, 255) if ha_err else (22, 22, 24, 255)
    if ha_err:
        ring = (255, 69, 58, 255)  # Red: HA enabled but offline
    elif local_err:
        ring = (255, 159, 10, 255)  # Orange: HA OK, local device (WLED/Arylic/TV) error
    else:
        ring = (48, 209, 88, 255)  # Green: all configured modules OK

    draw.rounded_rectangle([2, 2, size - 3, size - 3], radius=15, fill=bg, outline=ring, width=5)

    text = str(max(0, min(100, int(val))))
    font = _load_font(22 if len(text) == 3 else 27)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (size - tw) // 2 - bbox[0]
    ty = (size - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=(255, 255, 255, 255), font=font)

    # TOP-LEFT: WLED / Ambilight lightbulb (only when configured!)
    if wled_configured:
        draw.ellipse([0, 0, 24, 24], fill=bg)
        if not wled_ok:
            # Gray bulb + red prohibition circle-slash
            draw.ellipse([5, 3, 19, 17], fill=(99, 99, 102, 255))
            draw.rectangle([9, 16, 15, 20], fill=(99, 99, 102, 255))
            draw.ellipse([2, 2, 22, 22], outline=(255, 69, 58, 255), width=3)
            draw.line([(5, 5), (19, 19)], fill=(255, 69, 58, 255), width=3)
        elif ambilight_on and wled_screen_mode:
            # Cyan/sky-blue bulb: tracking screen
            draw.ellipse([4, 2, 20, 17], fill=(50, 173, 230, 255))
            draw.ellipse([9, 6, 15, 12], fill=(224, 247, 255, 255))
            draw.rounded_rectangle([8, 17, 16, 22], radius=2, fill=(210, 210, 215, 255))
        elif ambilight_on:
            # Yellow bulb: preset / solid color on
            draw.ellipse([4, 2, 20, 17], fill=(255, 214, 10, 255))
            draw.ellipse([9, 6, 15, 12], fill=(255, 248, 200, 255))
            draw.rounded_rectangle([8, 17, 16, 22], radius=2, fill=(210, 210, 215, 255))
        else:
            # Gray bulb: off
            draw.ellipse([4, 2, 20, 17], fill=(82, 82, 87, 255))
            draw.rounded_rectangle([8, 17, 16, 22], radius=2, fill=(99, 99, 102, 255))

    # TOP-RIGHT: Auto-brightness green dot
    if auto_on:
        draw.ellipse([size - 22, 1, size - 2, 21], fill=(48, 209, 88, 255), outline=bg, width=3)

    # BOTTOM-LEFT: Notifications bell (only when configured!)
    if notif_configured:
        draw.ellipse([0, size - 24, 24, size], fill=bg)
        bell_col = (99, 99, 102, 255) if notif_muted else (255, 214, 10, 255)
        draw.pieslice([5, size - 20, 19, size - 6], start=180, end=360, fill=bell_col)
        draw.rectangle([5, size - 13, 19, size - 9], fill=bell_col)
        draw.rectangle([3, size - 10, 21, size - 8], fill=bell_col)
        draw.ellipse([10, size - 8, 14, size - 4], fill=bell_col)
        if notif_muted:
            draw.line([(4, size - 20), (20, size - 4)], fill=(255, 69, 58, 255), width=3)

    # BOTTOM-RIGHT: Arylic speaker OR TV icon (only when configured!)
    if arylic_configured:
        draw.ellipse([size - 24, size - 24, size, size], fill=bg)
        spk_col = (48, 209, 88, 255) if arylic_ok else (99, 99, 102, 255)
        draw.polygon([(42, 48), (47, 48), (52, 43), (52, 59), (47, 54), (42, 54)], fill=spk_col)
        if arylic_ok:
            draw.arc([50, 46, 58, 56], start=300, end=60, fill=spk_col, width=2)
            draw.arc([52, 43, 62, 59], start=300, end=60, fill=spk_col, width=2)
        else:
            draw.line([(42, 42), (60, 60)], fill=(255, 69, 58, 255), width=3)
    elif tv_configured:
        draw.ellipse([size - 24, size - 24, size, size], fill=bg)
        tv_col = (48, 209, 88, 255) if tv_ok else (99, 99, 102, 255)
        draw.rounded_rectangle([41, 44, 60, 56], radius=2, fill=tv_col)
        draw.rectangle([43, 46, 58, 54], fill=bg)
        draw.line([(46, 59), (55, 59)], fill=tv_col, width=2)
        if not tv_ok:
            draw.line([(42, 43), (60, 60)], fill=(255, 69, 58, 255), width=3)
    elif ha_err:
        draw.ellipse([size - 20, size - 20, size - 2, size - 2], fill=(255, 69, 58, 255), outline=bg, width=3)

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
        on_right_click: Optional[Callable[[], None]] = None,
        tv_ctrl=None,
        arylic=None,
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
        self._on_right_click = on_right_click
        self.tv_ctrl = tv_ctrl
        self.arylic = arylic
        self._icon = None
        self._sni = None
        self._stop_event = threading.Event()
        self._scroll_lock = threading.Lock()
        self._scroll_pending: dict[str, Optional[int]] = {"val": None}
        self._scroll_event = threading.Event()
        self._hook_proc_ref = None

    def _toggle_auto_and_ambient(self) -> None:
        nxt = not self.state["auto_brightness"]
        self.brightness.set_auto_brightness(nxt, manual_pause=False)
        if nxt:
            self.brightness.set_lg32_sync(True)
            if self.ambilight.enabled:
                self.ambilight.set_sync_brightness(True)

    def _patch_win32_tray(self, icon) -> None:
        """Use fixed tray ID (Win11 pin persistence), hover tracking, single-click popup & double-click Auto."""
        from ctypes import wintypes as wt
        from pystray._util import win32 as _pystray_win32

        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONUP = 0x0202
        WM_LBUTTONDBLCLK = 0x0203
        FIXED_TRAY_ID = 1001

        def _fixed_message(code, flags, **kwargs):
            _pystray_win32.Shell_NotifyIcon(
                code,
                _pystray_win32.NOTIFYICONDATAW(
                    cbSize=ctypes.sizeof(_pystray_win32.NOTIFYICONDATAW),
                    hWnd=icon._hwnd,
                    hID=FIXED_TRAY_ID,
                    uFlags=flags,
                    **kwargs,
                ),
            )

        icon._message = _fixed_message
        orig_on_notify = icon._on_notify
        click_state: dict = {"last_up": 0.0, "timer": None, "ignore_next_up": False}

        def _wrapped_on_notify(wparam, lparam):
            if lparam == WM_MOUSEMOVE:
                pt = wt.POINT()
                if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                    _hover_state["ts"] = time.monotonic()
                    _hover_state["x"] = pt.x
                    _hover_state["y"] = pt.y
                return 0
            if lparam == WM_LBUTTONDBLCLK:
                if click_state["timer"] is not None:
                    click_state["timer"].cancel()
                    click_state["timer"] = None
                click_state["last_up"] = 0.0
                click_state["ignore_next_up"] = True
                threading.Thread(target=self._toggle_auto_and_ambient, daemon=True).start()
                return 0
            if lparam == WM_LBUTTONUP:
                if click_state["ignore_next_up"]:
                    click_state["ignore_next_up"] = False
                    return 0
                now = time.monotonic()
                if (now - click_state["last_up"]) < 0.35:
                    if click_state["timer"] is not None:
                        click_state["timer"].cancel()
                        click_state["timer"] = None
                    click_state["last_up"] = 0.0
                    threading.Thread(target=self._toggle_auto_and_ambient, daemon=True).start()
                else:
                    click_state["last_up"] = now
                    t = threading.Timer(0.32, self._on_open_popup)
                    t.daemon = True
                    click_state["timer"] = t
                    t.start()
                return 0
            if lparam == 0x0205:  # WM_RBUTTONUP -> Assist listen (if enabled) or main Popup
                threading.Thread(target=self._handle_rmb, daemon=True).start()
                return 0
            return orig_on_notify(wparam, lparam)

        icon._on_notify = _wrapped_on_notify
        if hasattr(icon, "_message_handlers"):
            icon._message_handlers[_pystray_win32.WM_NOTIFY] = _wrapped_on_notify

    def _start_win32_scroll_hook(self) -> None:
        from ctypes import wintypes as wt

        class _MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", wt.POINT),
                ("mouseData", wt.DWORD),
                ("flags", wt.DWORD),
                ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        WH_MOUSE_LL = 14
        WM_MOUSEWHEEL = 0x020A
        user32 = ctypes.windll.user32
        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
        user32.SetWindowsHookExW.restype = wt.HHOOK
        user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]

        def _scroll_worker():
            while not self._stop_event.is_set():
                if not self._scroll_event.wait(0.5):
                    continue
                self._scroll_event.clear()
                time.sleep(0.06)
                with self._scroll_lock:
                    val = self._scroll_pending["val"]
                    self._scroll_pending["val"] = None
                if val is not None:
                    tv_only = bool((self.cfg.get("tv_mqtt_prefix") or "").strip()) and not self.state["has_laptop"] and not self.state["has_ext"]
                    if tv_only:
                        self.mqtt_agent.set_tv_contrast(val)
                    else:
                        self.brightness.set_brightness_target("all", val)

        def _on_mouse(nCode, wParam, lParam):
            if nCode >= 0 and wParam == WM_MOUSEWHEEL and self._icon is not None and getattr(self._icon, "visible", False):
                try:
                    now = time.monotonic()
                    if (now - _hover_state["ts"]) < 3.0:
                        pt = wt.POINT()
                        if user32.GetCursorPos(ctypes.byref(pt)):
                            if abs(pt.x - _hover_state["x"]) <= 40 and abs(pt.y - _hover_state["y"]) <= 40:
                                _hover_state["ts"] = now
                                ms = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                                delta = ctypes.c_short((ms.mouseData >> 16) & 0xFFFF).value
                                step = 5 if delta > 0 else -5
                                with self._scroll_lock:
                                    tv_only = bool((self.cfg.get("tv_mqtt_prefix") or "").strip()) and not self.state["has_laptop"] and not self.state["has_ext"]
                                    base_cur = self.state["tv_contrast"] if tv_only else self.state["bri_all"]
                                    cur = self._scroll_pending["val"] if self._scroll_pending["val"] is not None else base_cur
                                    nxt = max(0, min(100, cur + step))
                                    self._scroll_pending["val"] = nxt
                                    if tv_only:
                                        self.state["tv_contrast"] = nxt
                                    else:
                                        self.state["bri_all"] = nxt
                                        lap_v, ext_v = map_brightness(nxt, self.brightness.calibration())
                                        if self.state["has_ext"]:
                                            self.state["bri_ext"] = ext_v
                                        if self.state["has_laptop"]:
                                            self.state["bri_laptop"] = lap_v
                                self._scroll_event.set()
                                threading.Thread(target=self.update, daemon=True).start()
                                return 1
                except Exception:
                    pass
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        def _hook_thread():
            self._hook_proc_ref = HOOKPROC(_on_mouse)
            hhook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._hook_proc_ref, None, 0)
            if not hhook:
                log.warning("Tray scroll hook failed to install")
                return
            log.info("Tray scroll-wheel brightness hook active (hover-tracked, +/-5%%)")
            msg = wt.MSG()
            while not self._stop_event.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            user32.UnhookWindowsHookEx(hhook)

        threading.Thread(target=_scroll_worker, daemon=True, name="DeskLinkScrollBri").start()
        threading.Thread(target=_hook_thread, daemon=True, name="DeskLinkScrollHook").start()

    def update(self) -> None:
        if self._sni is not None and self._sni.visible:
            try:
                img, tip = self._build_icon_and_tip()
                self._sni.update(img, tip)
            except Exception:
                pass
            return
        if self._icon is None or not getattr(self._icon, "visible", False):
            return
        try:
            img, tip = self._build_icon_and_tip()
            self._icon.icon = img
            self._icon.title = tip
        except Exception:
            pass

    def _build_icon_and_tip(self) -> tuple[Image.Image, str]:
        has_tv = bool(self.tv_ctrl and self.tv_ctrl.has_tv) or bool((self.cfg.get("tv_mqtt_prefix") or "").strip())
        tv_only = has_tv and not self.state["has_laptop"] and not self.state["has_ext"]
        cal_active = is_brightness_calibration_active(self.brightness.calibration())
        bri = self.state["tv_contrast"] if tv_only else (
            self.state["bri_all"] if (cal_active or not self.state["has_ext"]) else self.state["bri_ext"]
        )
        ha_en = bool(self.cfg.get("ha_enabled", True))
        wled_cfg = self.ambilight.enabled
        wled_ok = bool(self.state.get("wled_ok", True)) if wled_cfg else True
        wled_screen = self.state.get("ambilight_mode", "Ekran (Ambilight)") == "Ekran (Ambilight)"
        notif_cfg = bool(self.cfg.get("notifications_enabled", True)) or bool(self.cfg.get("voice_tts_enabled", False))
        notif_muted = bool(self.state.get("notifications_muted", False))
        arylic_cfg = bool(self.arylic and self.arylic.enabled)
        arylic_ok = bool(self.state.get("arylic_ok", True)) if arylic_cfg else True
        tv_cfg = bool(self.tv_ctrl and self.tv_ctrl.enabled)
        tv_ok = bool(self.state.get("tv_ok", True)) if tv_cfg else True

        img = make_tray_image(
            bri,
            self.state["mqtt_connected"],
            self.state["auto_brightness"],
            False,
            self.state["ambilight_on"] if wled_cfg else False,
            ha_enabled=ha_en,
            wled_configured=wled_cfg,
            wled_ok=wled_ok,
            wled_screen_mode=wled_screen,
            notif_configured=notif_cfg,
            notif_muted=notif_muted,
            arylic_configured=arylic_cfg,
            arylic_ok=arylic_ok,
            tv_configured=tv_cfg,
            tv_ok=tv_ok,
            voice_listening=bool(self.state.get("voice_listening", False)),
        )
        if sys.platform != "win32":
            # Rich multi-line icon tooltip for Linux KDE StatusNotifierItem
            ops = []
            if ha_en:
                ops.append(f"🏠 HA: {'Online' if self.state['mqtt_connected'] else 'OFFLINE'}")
            if wled_cfg:
                w_st = "BŁĄD" if not wled_ok else ("Ekran" if (self.state["ambilight_on"] and wled_screen) else ("WŁ" if self.state["ambilight_on"] else "WYŁ"))
                sync_ico = " 🔒" if self.state.get("ambilight_sync_brightness", True) else ""
                ops.append(f"💡 WLED: {w_st} ({self.state['ambilight_brightness']}%{sync_ico})")
            if arylic_cfg:
                ops.append(f"🔊 Arylic: {'Online' if arylic_ok else 'OFFLINE'}")
            if tv_cfg:
                ops.append(f"📺 TV: {'Online' if tv_ok else 'OFFLINE'}")
            if notif_cfg:
                ops.append("🔕 Powiad.: Wyciszone" if notif_muted else "🔔 Powiad.: WŁ")
            ops.append(f"☀ Auto: {'WŁ' if self.state['auto_brightness'] else 'WYŁ'}")
            if self.state.get("keep_awake"):
                ops.append("☕ Nie usypiaj: WŁ")
            stats = [
                f"☀ {bri}%",
                f"🔊 {self.state['volume']}%",
                f"⚙ CPU {self.state['cpu']:.0f}%" + (f" ({self.state['cpu_temp']:.0f}°C)" if self.state.get("cpu_temp") is not None else ""),
                f"▦ RAM {self.state['ram']:.0f}%",
                f"▣ GPU {self.state['gpu']:.0f}%",
            ]
            if self.state.get("power_w") is not None:
                stats.append(f"⚡ {self.state['power_w']:.1f}W")
            tip = " · ".join(ops) + "\n" + " · ".join(stats)
            return img, tip
        ha_str = ("HA:OK" if self.state["mqtt_connected"] else "HA:OFF") if ha_en else "Lokalny"
        wled_s = (" LED:OK" if wled_ok else " LED:ERR") if wled_cfg else ""
        tip = (
            f"DeskLink ({ha_str}{wled_s}) ☀{bri}% 🔊{self.state['volume']}% | "
            f"⚙{self.state['cpu']:.0f}% ▦{self.state['ram']:.0f}% ▣{self.state['gpu']:.0f}%"
        )
        return img, tip[:124]

    def _open_touchpad_browser(self) -> None:
        port = int(self.cfg.get("remote_port", 8765))
        host = self.state.get("ip") or "127.0.0.1"
        webbrowser.open(f"http://{host}:{port}")

    def _handle_linux_scroll(self, delta: int) -> None:
        step = 5 if delta > 0 else -5
        has_tv = bool(self.tv_ctrl and self.tv_ctrl.has_tv) or bool((self.cfg.get("tv_mqtt_prefix") or "").strip())
        tv_only = has_tv and not self.state["has_laptop"] and not self.state["has_ext"]
        if tv_only:
            nxt = max(0, min(100, int(self.state["tv_contrast"]) + step))
            if self.tv_ctrl is not None:
                self.tv_ctrl.set_effective_brightness(nxt)
            else:
                self.mqtt_agent.set_tv_contrast(nxt)
        else:
            nxt = max(0, min(100, int(self.state["bri_all"]) + step))
            self.brightness.set_brightness_target("all", nxt)

    def _handle_rmb(self, _x: int = 0, _y: int = 0) -> None:
        if self._on_right_click is not None:
            self._on_right_click()
        else:
            self._on_open_popup()

    def run(self) -> None:
        # On Linux prefer native D-Bus StatusNotifierItem (crisp RGBA icon + native Wayland scroll!)
        if sys.platform != "win32":
            try:
                from desklink.ui.linux_sni import LinuxStatusNotifierTray

                img, tip = self._build_icon_and_tip()
                click_state: dict = {"last_ts": 0.0, "timer": None}

                def _on_linux_activate():
                    now = time.monotonic()
                    if (now - click_state["last_ts"]) < 0.35:
                        if click_state["timer"] is not None:
                            click_state["timer"].cancel()
                            click_state["timer"] = None
                        click_state["last_ts"] = 0.0
                        self._toggle_auto_and_ambient()
                    else:
                        click_state["last_ts"] = now
                        t = threading.Timer(0.32, self._on_open_popup)
                        t.daemon = True
                        click_state["timer"] = t
                        t.start()

                self._sni = LinuxStatusNotifierTray(
                    title=tip,
                    initial_image=img,
                    on_activate=_on_linux_activate,
                    on_secondary_activate=self._toggle_auto_and_ambient,
                    on_scroll=self._handle_linux_scroll,
                    on_context_menu=self._handle_rmb,
                )
                self._sni.run()
                return
            except Exception as ex:
                log.warning("Native D-Bus StatusNotifierItem unavailable (%s) — falling back to pystray", ex)
                self._sni = None

        import pystray

        def _bg(fn, *args):
            threading.Thread(target=fn, args=args, daemon=True).start()

        items = [
            pystray.MenuItem("Otwórz panel DeskLink", lambda i, it: self._on_open_popup(), default=True),
            pystray.MenuItem(
                "Auto jasność (Włącz / Wyłącz)",
                lambda i, it: _bg(self._toggle_auto_and_ambient),
                checked=lambda item: self.state["auto_brightness"],
            ),
            pystray.MenuItem(
                "Synchro Ambient (podświetlenie / lampka HA)",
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
            items.append(
                pystray.MenuItem(
                    "↻ Restartuj HyperHDR",
                    lambda i, it: _bg(self.ambilight.restart),
                )
            )

        items.extend([
            pystray.MenuItem("🌐 Otwórz Touchpad w przeglądarce (:8765)", lambda i, it: self._open_touchpad_browser()),
            pystray.MenuItem("Opcje zaawansowane (Monitor DDC/CI)...", lambda i, it: self._on_open_advanced()),
            pystray.MenuItem("Ustawienia (MQTT / Czujniki / Ambilight)...", lambda i, it: self._on_open_settings()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Jasność 20%", lambda i, it: _bg(self.brightness.set_brightness_target, "all", 20)),
            pystray.MenuItem("Jasność 50%", lambda i, it: _bg(self.brightness.set_brightness_target, "all", 50)),
            pystray.MenuItem("Jasność 80%", lambda i, it: _bg(self.brightness.set_brightness_target, "all", 80)),
            pystray.MenuItem("Jasność 100%", lambda i, it: _bg(self.brightness.set_brightness_target, "all", 100)),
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
            if sys.platform == "win32":
                try:
                    self._patch_win32_tray(icon)
                except Exception as ex:
                    log.warning("Win32 tray patch error: %s", ex)
            icon.visible = True
            self.update()
            if sys.platform == "win32":
                try:
                    self._start_win32_scroll_hook()
                except Exception as ex:
                    log.warning("Win32 scroll hook error: %s", ex)
            log.info("System tray icon is visible")

        self._icon.run(setup=_setup)

    def stop(self) -> None:
        self._stop_event.set()
        if self._sni is not None:
            try:
                self._sni.stop()
            except Exception:
                pass
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
