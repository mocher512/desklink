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
from desklink.brightness import BrightnessController, is_brightness_calibration_active
from desklink.mqtt_agent import MqttAgent
from desklink.state import AppState

log = logging.getLogger("desklink.ui.tray")

_hover_state: dict[str, Optional[float | int]] = {"ts": 0.0, "x": None, "y": None}


def get_tray_hover_x() -> Optional[int]:
    hx = _hover_state["x"]
    ts = float(_hover_state["ts"] or 0.0)
    if hx is not None and (time.monotonic() - ts) < 5.0:
        return int(hx)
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


_PIXEL_FONT_3x5: dict[str, tuple[str, ...]] = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "001", "001", "001"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
}


def _win_tray_icon_size() -> int:
    try:
        sm = int(ctypes.windll.user32.GetSystemMetrics(49))  # SM_CXSMICON
        if 16 <= sm <= 48:
            return sm
    except Exception:
        pass
    return 16


def _make_win_pixel_tray_image(
    val: int,
    connected: bool,
    auto_on: bool,
    ambilight_on: bool,
    *,
    ha_enabled: bool,
    wled_configured: bool,
    wled_ok: bool,
    wled_screen_mode: bool,
    notif_configured: bool,
    notif_muted: bool,
    arylic_configured: bool,
    arylic_ok: bool,
    tv_configured: bool,
    tv_ok: bool,
    voice_listening: bool,
) -> Image.Image:
    """Windows-only native-resolution (SM_CXSMICON) pixel-sharp tray icon: 1px border + crisp digits + corner dots."""
    size = _win_tray_icon_size()
    img = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    draw = ImageDraw.Draw(img)

    if voice_listening:
        draw.rectangle([0, 0, size - 1, size - 1], fill=(10, 32, 52, 255), outline=(50, 173, 230, 255), width=1)
        cx = size // 2
        draw.rectangle([cx - 2, 3, cx + 2, size - 6], fill=(255, 255, 255, 255))
        draw.line([(cx - 4, size - 5), (cx + 4, size - 5)], fill=(100, 210, 255, 255), width=1)
        draw.line([(cx, size - 5), (cx, size - 3)], fill=(100, 210, 255, 255), width=1)
        return img

    ha_err = ha_enabled and not connected
    local_err = (
        (wled_configured and not wled_ok)
        or (arylic_configured and not arylic_ok)
        or (tv_configured and not tv_ok)
    )
    bg = (40, 10, 12, 255) if ha_err else (0, 0, 0, 255)
    ring = (255, 69, 58, 255) if ha_err else ((255, 159, 10, 255) if local_err else (48, 209, 88, 255))
    draw.rectangle([0, 0, size - 1, size - 1], fill=bg, outline=ring, width=1)

    # Corner status dots (2x2 on 16px, 3x3 on >=24px)
    dot = 3 if size >= 24 else 2
    pad = 2
    if wled_configured:
        if not wled_ok:
            tl = (255, 69, 58, 255)
        elif ambilight_on and wled_screen_mode:
            tl = (50, 210, 255, 255)
        elif ambilight_on:
            tl = (255, 214, 10, 255)
        else:
            tl = (95, 95, 105, 255)
        draw.rectangle([pad, pad, pad + dot - 1, pad + dot - 1], fill=tl)

    if auto_on:
        draw.rectangle([size - pad - dot, pad, size - pad - 1, pad + dot - 1], fill=(48, 209, 88, 255))

    if notif_configured:
        bl = (255, 69, 58, 255) if notif_muted else (48, 209, 88, 255)
        draw.rectangle([pad, size - pad - dot, pad + dot - 1, size - pad - 1], fill=bl)

    if arylic_configured or tv_configured:
        ok_br = (arylic_ok if arylic_configured else True) and (tv_ok if tv_configured else True)
        br = (48, 209, 88, 255) if ok_br else (255, 69, 58, 255)
        draw.rectangle([size - pad - dot, size - pad - dot, size - pad - 1, size - pad - 1], fill=br)

    # Pixel-sharp centered brightness digits
    text = str(max(0, min(100, int(val))))
    if size <= 18 and len(text) <= 2:
        total_w = len(text) * 4 - 1
        ox = (size - total_w) // 2
        oy = (size - 7) // 2
        for ch in text:
            g = _PIXEL_FONT_3x5.get(ch)
            if not g:
                continue
            for r in range(5):
                y_off = (0, 1, 3, 4, 6)[r]
                h_seg = 2 if r in (1, 3) else 1
                for c in range(3):
                    if g[r][c] == "1":
                        draw.rectangle([ox + c, oy + y_off, ox + c, oy + y_off + h_seg - 1], fill=(255, 255, 255, 255))
            ox += 4
    else:
        scale = 2 if (size >= 24 and len(text) <= 2) else 1
        cw, ch_h, gap = 3 * scale, 5 * scale, scale
        total_w = len(text) * (cw + gap) - gap
        ox = (size - total_w) // 2
        oy = (size - ch_h) // 2
        for ch in text:
            g = _PIXEL_FONT_3x5.get(ch)
            if not g:
                continue
            for r in range(5):
                for c in range(3):
                    if g[r][c] == "1":
                        draw.rectangle(
                            [ox + c * scale, oy + r * scale, ox + (c + 1) * scale - 1, oy + (r + 1) * scale - 1],
                            fill=(255, 255, 255, 255),
                        )
            ox += cw + gap
    return img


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
    """Render tray icon (Windows: native 1px pixel-sharp + dots; Linux: crisp 64x64 with corner icons)."""
    if sys.platform == "win32":
        return _make_win_pixel_tray_image(
            val,
            connected,
            auto_on,
            ambilight_on,
            ha_enabled=ha_enabled,
            wled_configured=wled_configured,
            wled_ok=wled_ok,
            wled_screen_mode=wled_screen_mode,
            notif_configured=notif_configured,
            notif_muted=notif_muted,
            arylic_configured=arylic_configured,
            arylic_ok=arylic_ok,
            tv_configured=tv_configured,
            tv_ok=tv_ok,
            voice_listening=voice_listening,
        )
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
        self._win_scroll_delta: int = 0
        self._scroll_event = threading.Event()
        self._update_lock = threading.Lock()
        self._last_icon_sig: Optional[tuple] = None
        self._last_tip: Optional[str] = None
        self._sni_scroll_acc: int = 0
        self._sni_scroll_ts: float = 0.0
        self._hook_proc_ref = None

    def _is_tv_only(self) -> bool:
        has_tv = bool(self.tv_ctrl and self.tv_ctrl.has_tv) or bool((self.cfg.get("tv_mqtt_prefix") or "").strip())
        return has_tv and not self.state["has_laptop"] and not self.state["has_ext"]

    def _make_click_debouncer(self, on_single: Callable[[], None], on_double: Callable[[], None]):
        click_lock = threading.Lock()
        click_state: dict = {"last_ts": 0.0, "timer": None}

        def _cancel() -> None:
            with click_lock:
                if click_state["timer"] is not None:
                    click_state["timer"].cancel()
                    click_state["timer"] = None
                click_state["last_ts"] = 0.0

        def _on_click() -> None:
            fire_double = False
            with click_lock:
                now = time.monotonic()
                if (now - click_state["last_ts"]) < 0.35:
                    if click_state["timer"] is not None:
                        click_state["timer"].cancel()
                        click_state["timer"] = None
                    click_state["last_ts"] = 0.0
                    fire_double = True
                else:
                    click_state["last_ts"] = now
                    t = threading.Timer(0.32, on_single)
                    t.daemon = True
                    click_state["timer"] = t
                    t.start()
            if fire_double:
                on_double()

        return _on_click, _cancel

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
        on_lmb_click, cancel_lmb = self._make_click_debouncer(
            self._on_open_popup,
            lambda: threading.Thread(target=self._toggle_auto_and_ambient, daemon=True).start(),
        )
        ignore_next_up = {"flag": False}

        def _wrapped_on_notify(wparam, lparam):
            if lparam == WM_MOUSEMOVE:
                pt = wt.POINT()
                if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                    _hover_state["ts"] = time.monotonic()
                    _hover_state["x"] = pt.x
                    _hover_state["y"] = pt.y
                return 0
            if lparam == WM_LBUTTONDBLCLK:
                cancel_lmb()
                ignore_next_up["flag"] = True
                threading.Thread(target=self._toggle_auto_and_ambient, daemon=True).start()
                return 0
            if lparam == WM_LBUTTONUP:
                if ignore_next_up["flag"]:
                    ignore_next_up["flag"] = False
                    return 0
                on_lmb_click()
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
                with self._scroll_lock:
                    delta = self._win_scroll_delta
                    self._win_scroll_delta = 0
                if delta == 0:
                    continue
                if self._is_tv_only():
                    nxt = max(0, min(100, int(self.state["tv_contrast"]) + delta))
                    self.state["tv_contrast"] = nxt
                    self.update()
                    if self.tv_ctrl is not None:
                        self.tv_ctrl.set_effective_brightness(nxt)
                    else:
                        self.mqtt_agent.set_tv_contrast(nxt)
                else:
                    self.brightness.adjust_brightness_smooth(delta)

        def _on_mouse(nCode, wParam, lParam):
            if nCode >= 0 and wParam == WM_MOUSEWHEEL and self._icon is not None and getattr(self._icon, "visible", False):
                try:
                    now = time.monotonic()
                    hx, hy = _hover_state["x"], _hover_state["y"]
                    if hx is not None and hy is not None and (now - float(_hover_state["ts"] or 0.0)) < 3.0:
                        pt = wt.POINT()
                        if user32.GetCursorPos(ctypes.byref(pt)):
                            if abs(pt.x - int(hx)) <= 40 and abs(pt.y - int(hy)) <= 40:
                                _hover_state["ts"] = now
                                ms = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                                delta = ctypes.c_short((ms.mouseData >> 16) & 0xFFFF).value
                                if delta != 0:
                                    step = 5 if delta > 0 else -5
                                    with self._scroll_lock:
                                        self._win_scroll_delta += step
                                    self._scroll_event.set()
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
        with self._update_lock:
            sig = self._current_icon_signature()
            if self._sni is not None and self._sni.visible:
                try:
                    img, tip = self._build_icon_and_tip()
                    if sig == self._last_icon_sig and tip == self._last_tip:
                        return
                    self._last_icon_sig = sig
                    self._last_tip = tip
                    self._sni.update(img, tip)
                except Exception:
                    pass
                return
            if self._icon is None or not getattr(self._icon, "visible", False):
                return
            try:
                img, tip = self._build_icon_and_tip()
                if sig != self._last_icon_sig:
                    self._last_icon_sig = sig
                    self._icon.icon = img
                if tip != self._last_tip:
                    self._last_tip = tip
                    self._icon.title = tip
            except Exception:
                pass

    def _current_icon_signature(self) -> tuple:
        tv_only = self._is_tv_only()
        cal_active = is_brightness_calibration_active(self.brightness.calibration())
        bri = self.state["tv_contrast"] if tv_only else (
            self.state["bri_all"] if (cal_active or not self.state["has_ext"]) else self.state["bri_ext"]
        )
        wled_cfg = self.ambilight.enabled
        return (
            bri,
            bool(self.state["mqtt_connected"]),
            bool(self.state["auto_brightness"]),
            bool(self.state["ambilight_on"]) if wled_cfg else False,
            bool(self.cfg.get("ha_enabled", True)),
            wled_cfg,
            bool(self.state.get("wled_ok", True)) if wled_cfg else True,
            self.state.get("ambilight_mode", "Ekran (Ambilight)") == "Ekran (Ambilight)",
            bool(self.cfg.get("notifications_enabled", True)) or bool(self.cfg.get("voice_tts_enabled", False)),
            bool(self.state.get("notifications_muted", False)),
            bool(self.arylic and self.arylic.enabled),
            bool(self.state.get("arylic_ok", True)),
            bool(self.tv_ctrl and self.tv_ctrl.enabled),
            bool(self.state.get("tv_ok", True)),
            bool(self.state.get("voice_listening", False)),
        )

    def _build_icon_and_tip(self) -> tuple[Image.Image, str]:
        tv_only = self._is_tv_only()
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
        if not delta:
            return
        now = time.monotonic()
        if (now - self._sni_scroll_ts) > 0.35:
            self._sni_scroll_acc = 0
        self._sni_scroll_ts = now
        self._sni_scroll_acc += int(delta)
        if abs(self._sni_scroll_acc) < 15:
            return
        step = 5 if self._sni_scroll_acc > 0 else -5
        self._sni_scroll_acc = 0
        if self._is_tv_only():
            nxt = max(0, min(100, int(self.state["tv_contrast"]) + step))
            self.state["tv_contrast"] = nxt
            if self.tv_ctrl is not None:
                threading.Thread(target=self.tv_ctrl.set_effective_brightness, args=(nxt,), daemon=True).start()
            else:
                threading.Thread(target=self.mqtt_agent.set_tv_contrast, args=(nxt,), daemon=True).start()
        else:
            self.brightness.adjust_brightness_smooth(step)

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
                on_linux_activate, _ = self._make_click_debouncer(self._on_open_popup, self._toggle_auto_and_ambient)

                self._sni = LinuxStatusNotifierTray(
                    title=tip,
                    initial_image=img,
                    on_activate=on_linux_activate,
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
