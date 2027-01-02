"""Single-thread Tkinter UI controller: Popup, 4-Tab Settings, DDC/CI + TV Panel, Notification Banner."""
from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from pathlib import Path
from typing import Callable, Optional

from desklink.ambilight import HyperHDRManager
from desklink.backends.base import NotificationRequest, PlatformBackend
from desklink.brightness import BrightnessController
from desklink.config import get_app_dir
from desklink.mqtt_agent import MqttAgent
from desklink.state import AppState
from desklink.ui.advanced_ui import show_advanced
from desklink.ui.popup_ui import _make_vertical_power_btn, show_popup
from desklink.ui.settings_ui import show_settings
from desklink.ui.theme import (
    APPLE_BG,
    APPLE_BLUE,
    APPLE_CARD,
    APPLE_RED,
    APPLE_SUB,
    APPLE_TEXT,
    UI_FONT,
    UI_FONT_SEMI,
)

log = logging.getLogger("desklink.ui")

__all__ = ["UiController", "_make_vertical_power_btn"]


class UiController:
    """Dedicated single-thread Tkinter loop for all windows and floating notification banners."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        backend: PlatformBackend,
        brightness: BrightnessController,
        mqtt_agent: MqttAgent,
        ambilight: HyperHDRManager,
        on_restart: Callable[[], None],
        config_path: Optional[Path] = None,
        tv_ctrl=None,
        arylic=None,
        voice=None,
        on_quit: Optional[Callable[[], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.backend = backend
        self.brightness = brightness
        self.mqtt_agent = mqtt_agent
        self.ambilight = ambilight
        self._on_restart = on_restart
        self._config_path = config_path
        self.tv_ctrl = tv_ctrl
        self.arylic = arylic
        self.voice = voice
        self._on_quit = on_quit

        self._queue: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self._tk_root: Optional[tk.Tk] = None
        self._popup_root: Optional[tk.Toplevel] = None
        self._settings_root: Optional[tk.Toplevel] = None
        self._advanced_root: Optional[tk.Toplevel] = None
        self._active_banners: list[tk.Toplevel] = []
        self._trigger_path = get_app_dir() / ".open_popup"

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="DeskLinkUI").start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(("quit", None))

    def post(self, fn: Callable[[], None]) -> None:
        """Thread-safe dispatch of a callable onto the Tkinter mainloop thread."""
        self._queue.put(("call", fn))

    def open_popup(self) -> None:
        self._queue.put(("popup", None))

    def open_settings(self, tab_index: int = 0) -> None:
        self._queue.put(("settings", int(tab_index)))

    def open_advanced(self, target_name: Optional[str] = None) -> None:
        self._queue.put(("advanced", target_name))

    def show_banner(self, req: NotificationRequest) -> None:
        self._queue.put(("banner", req))

    def _loop(self) -> None:
        try:
            self._tk_root = tk.Tk()
            self._tk_root.withdraw()
        except Exception as ex:
            log.warning("Tkinter UI unavailable (headless?): %s", ex)
            return

        def _drain():
            try:
                if self._trigger_path.exists():
                    try:
                        self._trigger_path.unlink()
                    except Exception:
                        pass
                    self._show_popup()
                while True:
                    action, payload = self._queue.get_nowait()
                    if action == "popup":
                        self._show_popup()
                    elif action == "settings":
                        self._show_settings(initial_tab=int(payload or 0))
                    elif action == "advanced":
                        self._show_advanced(initial_target=payload)
                    elif action == "banner" and isinstance(payload, NotificationRequest):
                        self._show_banner(payload)
                    elif action == "call" and callable(payload):
                        payload()
                    elif action == "quit":
                        self._tk_root.destroy()
                        return
            except queue.Empty:
                pass
            except Exception as ex:
                log.error("UI action error: %s", ex)
            if not self._stop_event.is_set():
                self._tk_root.after(80, _drain)
            else:
                try:
                    self._tk_root.destroy()
                except Exception:
                    pass

        self._tk_root.after(60, _drain)
        self._tk_root.mainloop()

    def _show_banner(self, req: NotificationRequest) -> None:
        if self._tk_root is None or self.state.get("notifications_muted", False):
            return
        win = tk.Toplevel(self._tk_root)
        win.overrideredirect(True)
        win.configure(bg=APPLE_BG)
        win.attributes("-topmost", True)
        accent = APPLE_RED if req.urgency == "critical" else APPLE_BLUE

        box = tk.Frame(win, bg=APPLE_CARD, highlightthickness=2, highlightbackground=accent)
        box.pack(fill="both", expand=True)
        hdr = tk.Frame(box, bg=APPLE_CARD)
        hdr.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(hdr, text=f"🔔  {req.title}", fg=accent, bg=APPLE_CARD, font=(UI_FONT_SEMI, 10)).pack(side="left")
        tk.Label(hdr, text="✕", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 10), cursor="hand2").pack(side="right")
        tk.Label(
            box, text=req.message, fg=APPLE_TEXT, bg=APPLE_CARD,
            font=(UI_FONT, 10), wraplength=340, justify="left",
        ).pack(anchor="w", padx=14, pady=(2, 12))

        def _close(_e=None):
            if win in self._active_banners:
                self._active_banners.remove(win)
            try:
                win.destroy()
            except Exception:
                pass

        win.bind("<Button-1>", _close)
        win.update_idletasks()
        w = max(320, win.winfo_reqwidth())
        h = win.winfo_reqheight()
        sw = win.winfo_screenwidth()
        self._active_banners = [b for b in self._active_banners if b.winfo_exists()]
        offset_y = 24 + sum((b.winfo_height() or 86) + 10 for b in self._active_banners)
        self._active_banners.append(win)
        win.geometry(f"{w}x{h}+{sw - w - 20}+{offset_y}")
        win.after(int(max(2, req.duration) * 1000), _close)

    def _close_popup(self) -> None:
        if self._popup_root is not None:
            w = self._popup_root
            self._popup_root = None
            try:
                w.destroy()
            except Exception:
                pass

    def _show_popup(self) -> None:
        show_popup(self)

    def _show_settings(self, initial_tab: int = 0) -> None:
        show_settings(self, initial_tab=initial_tab)

    def _show_advanced(self, initial_target: Optional[str] = None) -> None:
        show_advanced(self, initial_target=initial_target)
