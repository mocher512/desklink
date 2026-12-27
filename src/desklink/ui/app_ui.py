"""Single-thread Tkinter UI: Control Center Popup, Settings + Sensor Picker, DDC/CI, Notification Banner."""
from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
import webbrowser
from pathlib import Path
from typing import Callable, Optional

from desklink.ambilight import AMBILIGHT_MODES, HyperHDRManager, discover_wled_devices, find_hyperhdr_binary, list_serial_ports
from desklink.backends.base import NotificationRequest, PlatformBackend, SensorProbeItem
from desklink.brightness import BrightnessController, map_brightness
from desklink.config import get_app_dir, load_config, save_config
from desklink.mqtt_agent import MqttAgent
from desklink.sensors import SENSOR_CATALOG, needs_hardware_backend
from desklink.state import AppState
from desklink.ui.theme import (
    APPLE_AMBER,
    APPLE_BG,
    APPLE_BLUE,
    APPLE_BORDER,
    APPLE_CARD,
    APPLE_CYAN,
    APPLE_ELEV,
    APPLE_GREEN,
    APPLE_HOVER,
    APPLE_PRESS,
    APPLE_PURPLE,
    APPLE_RED,
    APPLE_SUB,
    APPLE_TEXT,
    ApplePillSlider,
    MONO_FONT,
    UI_FONT,
    UI_FONT_SEMI,
    make_apple_btn,
)

log = logging.getLogger("desklink.ui")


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
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.backend = backend
        self.brightness = brightness
        self.mqtt_agent = mqtt_agent
        self.ambilight = ambilight
        self._on_restart = on_restart
        self._config_path = config_path

        self._queue: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self._tk_root: Optional[tk.Tk] = None
        self._popup_root: Optional[tk.Toplevel] = None
        self._settings_root: Optional[tk.Toplevel] = None
        self._advanced_root: Optional[tk.Toplevel] = None
        self._trigger_path = get_app_dir() / ".open_popup"

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="DeskLinkUI").start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(("quit", None))

    def open_popup(self) -> None:
        self._queue.put(("popup", None))

    def open_settings(self, tab_index: int = 0) -> None:
        self._queue.put(("settings", int(tab_index)))

    def open_advanced(self) -> None:
        self._queue.put(("advanced", None))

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
                        self._show_advanced()
                    elif action == "banner" and isinstance(payload, NotificationRequest):
                        self._show_banner(payload)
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

    # ------------------------------------------------------------------
    # Floating On-Screen Notification Banner (from HA notify with popup=true)
    # ------------------------------------------------------------------
    def _show_banner(self, req: NotificationRequest) -> None:
        if self._tk_root is None:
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
            box,
            text=req.message,
            fg=APPLE_TEXT,
            bg=APPLE_CARD,
            font=(UI_FONT, 10),
            wraplength=340,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(2, 12))

        def _close(_e=None):
            try:
                win.destroy()
            except Exception:
                pass

        win.bind("<Button-1>", _close)
        win.update_idletasks()
        w = max(320, win.winfo_reqwidth())
        h = win.winfo_reqheight()
        sw = win.winfo_screenwidth()
        win.geometry(f"{w}x{h}+{sw - w - 20}+24")
        win.after(int(max(2, req.duration) * 1000), _close)

    # ------------------------------------------------------------------
    # Control Center Popup (toggles closed on second tray click or outside click)
    # ------------------------------------------------------------------
    def _close_popup(self) -> None:
        if self._popup_root is not None:
            w = self._popup_root
            self._popup_root = None
            try:
                w.destroy()
            except Exception:
                pass

    def _show_popup(self) -> None:
        if self._tk_root is None:
            return
        if self._popup_root is not None:
            # Clicking the tray icon while popup is open closes (toggles) it!
            self._close_popup()
            return

        root = tk.Toplevel(self._tk_root)
        self._popup_root = root
        hostname = self.mqtt_agent.identity["hostname"]
        root.title(f"DeskLink — {hostname}")
        # Always use overrideredirect(True) so popup reliably anchors in bottom-right corner on both Windows and Linux Wayland
        root.overrideredirect(True)
        root.configure(bg=APPLE_BG)
        root.attributes("-topmost", True)
        root.resizable(False, False)

        outer = tk.Frame(root, bg=APPLE_BG, highlightthickness=1, highlightbackground=APPLE_BORDER)
        outer.pack(fill="both", expand=True)

        # Header
        hdr = tk.Frame(outer, bg=APPLE_BG)
        hdr.pack(fill="x", padx=14, pady=(12, 8))
        title_col = tk.Frame(hdr, bg=APPLE_BG)
        title_col.pack(side="left")
        tk.Label(title_col, text=hostname, fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 12)).pack(anchor="w")
        status_var = tk.StringVar(master=root, value="● Home Assistant" if self.state["mqtt_connected"] else "● Offline")
        status_lbl = tk.Label(
            title_col,
            textvariable=status_var,
            fg=APPLE_GREEN if self.state["mqtt_connected"] else APPLE_RED,
            bg=APPLE_BG,
            font=(UI_FONT_SEMI, 9),
        )
        status_lbl.pack(anchor="w")
        make_apple_btn(hdr, "✕", self._close_popup, bg=APPLE_CARD, fg=APPLE_SUB, hover_bg=APPLE_RED, font=(UI_FONT_SEMI, 10), padx=8, pady=4).pack(side="right", padx=(6, 0))
        make_apple_btn(hdr, "⚙", self.open_settings, bg=APPLE_CARD, font=(UI_FONT, 11), padx=9, pady=4).pack(side="right")
        if self.state["has_ext"]:
            make_apple_btn(
                hdr, "DDC/CI", self.open_advanced, bg=APPLE_CARD, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 9), padx=8, pady=6
            ).pack(side="right", padx=(0, 6))

        # Quick Toggle Tiles
        trow = tk.Frame(outer, bg=APPLE_BG)
        trow.pack(fill="x", padx=14, pady=(0, 8))

        def _tile_style(active: bool, accent: str):
            return (accent, accent, APPLE_PRESS, "#FFFFFF") if active else (APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_SUB)

        def _on_toggle_auto():
            nxt = not self.state["auto_brightness"]
            def _do():
                self.brightness.set_auto_brightness(nxt, manual_pause=False)
                if nxt:
                    self.brightness.set_lg32_sync(True)
                    if self.ambilight.enabled:
                        self.ambilight.set_sync_brightness(True)
            threading.Thread(target=_do, daemon=True).start()

        auto_tile = make_apple_btn(
            trow, "Auto",
            _on_toggle_auto,
            padx=6, pady=7, font=(UI_FONT_SEMI, 8),
        )
        auto_tile.pack(side="left", expand=True, fill="x", padx=(0, 3))

        sync_tile = make_apple_btn(
            trow, "Ambient",
            lambda: threading.Thread(target=self.brightness.set_lg32_sync, args=(not self.state["lg32_sync"],), daemon=True).start(),
            padx=6, pady=7, font=(UI_FONT_SEMI, 8),
        )
        sync_tile.pack(side="left", expand=True, fill="x", padx=(3, 3))

        awake_tile = make_apple_btn(
            trow, "Nie usypiaj",
            lambda: threading.Thread(target=self.mqtt_agent.set_keep_awake, args=(not self.state["keep_awake"],), daemon=True).start(),
            padx=6, pady=7, font=(UI_FONT_SEMI, 8),
        )
        awake_tile.pack(side="left", expand=True, fill="x", padx=(3, 0))

        # Smart Ambilight status tile (unconfigured -> dimmed clickable to Settings, error -> warning !, ok -> toggle)
        ambi_status_row = tk.Frame(outer, bg=APPLE_BG)
        ambi_status_row.pack(fill="x", padx=14, pady=(0, 8))

        def _on_ambi_status_click():
            st, _msg = self.ambilight.health_status()
            if st == "ok":
                threading.Thread(
                    target=self.ambilight.set_enabled_state,
                    args=(not self.state["ambilight_on"],),
                    daemon=True,
                ).start()
            else:
                self._close_popup()
                self.open_settings(tab_index=3)

        ambi_top_tile = make_apple_btn(
            ambi_status_row, "🌈 Ambilight", _on_ambi_status_click,
            padx=8, pady=6, font=(UI_FONT_SEMI, 8),
        )
        ambi_top_tile.pack(fill="x")

        ambi_tile = None
        ambi_sync_tile = None
        s_ambi_bri = None
        l_ambi_bri = None
        ambi_mode_btns: dict[str, tk.Label] = {}

        def _sync_tiles():
            auto_tile._set_colors(*_tile_style(self.state["auto_brightness"], APPLE_GREEN))
            auto_tile.config(text="☀ Auto · WŁ" if self.state["auto_brightness"] else "☀ Auto · WYŁ")
            sync_tile._set_colors(*_tile_style(self.state["lg32_sync"], APPLE_AMBER))
            sync_tile.config(text="💡 Ambient · WŁ" if self.state["lg32_sync"] else "💡 Ambient")
            awake_tile._set_colors(*_tile_style(self.state["keep_awake"], APPLE_BLUE))
            awake_tile.config(text="☕ Nie usypiaj · WŁ" if self.state["keep_awake"] else "☕ Nie usypiaj")

            a_st, _a_msg = self.ambilight.health_status()
            if a_st == "unconfigured":
                ambi_top_tile._set_colors("#1B1B1E", APPLE_ELEV, APPLE_PRESS, "#6E6E73")
                ambi_top_tile.config(text="🌈 Ambilight · Nie skonfigurowany (kliknij aby ustawić)")
            elif a_st == "error":
                ambi_top_tile._set_colors("#3A1F1E", "#4A2726", APPLE_PRESS, APPLE_AMBER)
                ambi_top_tile.config(text="⚠ Ambilight · Błąd połączenia HyperHDR (kliknij aby sprawdzić)")
            else:
                if self.state["ambilight_on"]:
                    ambi_top_tile._set_colors(APPLE_PURPLE, APPLE_PURPLE, APPLE_PRESS, "#FFFFFF")
                    ambi_top_tile.config(text="🌈 Ambilight · WŁ")
                else:
                    ambi_top_tile._set_colors(APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_SUB)
                    ambi_top_tile.config(text="🌈 Ambilight · WYŁ")

            if ambi_tile is not None:
                ambi_tile._set_colors(*_tile_style(self.state["ambilight_on"], APPLE_PURPLE))
                ambi_tile.config(text="🌈 LED · WŁ" if self.state["ambilight_on"] else "🌈 LED · WYŁ")
            if ambi_sync_tile is not None:
                linked = bool(self.state["ambilight_sync_brightness"])
                ambi_sync_tile._set_colors(*_tile_style(linked, APPLE_CYAN))
                ambi_sync_tile.config(text="🔗 Z ekranem" if linked else "🎛 Oddzielnie")
            cur_mode = self.state.get("ambilight_mode", "Ekran (Ambilight)")
            for m_name, btn in ambi_mode_btns.items():
                if m_name == cur_mode and self.state["ambilight_on"]:
                    btn._set_colors(APPLE_PURPLE, APPLE_PURPLE, APPLE_PRESS, "#FFFFFF")
                else:
                    btn._set_colors(APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_TEXT)

        timers: dict[str, str] = {}
        last_edit = {"all": 0.0, "ext": 0.0, "laptop": 0.0, "vol": 0.0, "tv_con": 0.0, "tv_bri": 0.0, "ambi_bri": 0.0}

        def make_card(title: str):
            c = tk.Frame(outer, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            c.pack(fill="x", padx=14, pady=(0, 8))
            tk.Label(c, text=title, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=12, pady=(8, 2))
            return c

        def add_slider(card, key, label, init_val, accent, on_commit):
            row = tk.Frame(card, bg=APPLE_CARD)
            row.pack(fill="x", padx=12, pady=(4, 6))
            top = tk.Frame(row, bg=APPLE_CARD)
            top.pack(fill="x", pady=(0, 3))
            tk.Label(top, text=label, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
            val_var = tk.StringVar(master=root, value=f"{init_val}%")
            tk.Label(top, textvariable=val_var, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="right")

            def _chg(iv):
                val_var.set(f"{iv}%")
                last_edit[key] = time.monotonic()
                if key in timers:
                    root.after_cancel(timers[key])
                timers[key] = root.after(80, lambda v=iv: threading.Thread(target=on_commit, args=(v,), daemon=True).start())

            sld = ApplePillSlider(row, value=init_val, accent=accent, bg=APPLE_CARD, height=22, on_change=_chg)
            sld.pack(fill="x")
            return sld, val_var

        # TV OLED Card (when tv_mqtt_prefix is configured)
        tv_pfx = (self.cfg.get("tv_mqtt_prefix") or "").strip()
        s_tv_con = l_tv_con = None
        if tv_pfx:
            tv_title = (self.cfg.get("tv_name") or "TV OLED").upper()
            tv_card = make_card(f"{tv_title} (HA / MQTT)")
            s_tv_con, l_tv_con = add_slider(
                tv_card, "tv_con", "Kontrast OLED (Jasność)", self.state["tv_contrast"], APPLE_CYAN,
                lambda v: self.mqtt_agent.set_tv_contrast(v),
            )
            tv_prow = tk.Frame(tv_card, bg=APPLE_CARD)
            tv_prow.pack(fill="x", padx=12, pady=(0, 8))
            for idx_tp, tp in enumerate((25, 50, 75, 100)):
                make_apple_btn(
                    tv_prow, f"{tp}%",
                    lambda val=tp: threading.Thread(target=self.mqtt_agent.set_tv_contrast, args=(val,), daemon=True).start(),
                    bg=APPLE_ELEV, press_bg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=6, pady=4,
                ).pack(side="left", expand=True, fill="x", padx=(0 if idx_tp == 0 else 4, 0))

        # Display Card (hidden in tv_only mode when TV OLED is the only screen, e.g. MultiPC / Klocek)
        tv_only = bool(tv_pfx) and not self.state["has_laptop"] and not self.state["has_ext"]
        s_all = l_all = None
        if not tv_only:
            disp_card = make_card("EKRANY")
            s_all, l_all = add_slider(disp_card, "all", "Wszystkie", self.state["bri_all"], APPLE_AMBER, lambda v: self.brightness.set_brightness_target("all", v))
            if self.state["has_ext"]:
                add_slider(disp_card, "ext", self.state["ext_name"], self.state["bri_ext"], "#FFB340", lambda v: self.brightness.set_brightness_target("ext", v))
            if self.state["has_laptop"]:
                add_slider(disp_card, "laptop", "Ekran laptopa", self.state["bri_laptop"], "#FFD60A", lambda v: self.brightness.set_brightness_target("laptop", v))

            prow = tk.Frame(disp_card, bg=APPLE_CARD)
            prow.pack(fill="x", padx=12, pady=(2, 10))
            for idx_p, p in enumerate((20, 50, 80, 100)):
                def _do_preset(val=p):
                    last_edit["all"] = time.monotonic()
                    s_all.set(val)
                    l_all.set(f"{val}%")
                    threading.Thread(target=self.brightness.set_brightness_target, args=("all", val), daemon=True).start()

                make_apple_btn(
                    prow, f"{p}%", _do_preset,
                    bg=APPLE_ELEV, press_bg=APPLE_AMBER, font=(UI_FONT_SEMI, 8), padx=6, pady=4,
                ).pack(side="left", expand=True, fill="x", padx=(0 if idx_p == 0 else 4, 0))

        # Ambilight (HyperHDR) Card — presets, linked/separate brightness & WebUI shortcut
        if self.ambilight.enabled:
            ambi_card = make_card("AMBILIGHT / LED (HYPERHDR)")
            ahdr = tk.Frame(ambi_card, bg=APPLE_CARD)
            ahdr.pack(fill="x", padx=12, pady=(2, 6))
            ambi_tile = make_apple_btn(
                ahdr, "🌈 LED",
                lambda: threading.Thread(target=self.ambilight.set_enabled_state, args=(not self.state["ambilight_on"],), daemon=True).start(),
                padx=8, pady=5, font=(UI_FONT_SEMI, 8),
            )
            ambi_tile.pack(side="left", expand=True, fill="x", padx=(0, 4))
            ambi_sync_tile = make_apple_btn(
                ahdr, "🔗 Z ekranem",
                lambda: threading.Thread(target=self.ambilight.set_sync_brightness, args=(not self.state["ambilight_sync_brightness"],), daemon=True).start(),
                padx=8, pady=5, font=(UI_FONT_SEMI, 8),
            )
            ambi_sync_tile.pack(side="left", expand=True, fill="x", padx=(0, 4))
            make_apple_btn(
                ahdr, "↻",
                lambda: threading.Thread(target=self.ambilight.restart, daemon=True).start(),
                bg=APPLE_ELEV, fg=APPLE_AMBER, padx=7, pady=5, font=(UI_FONT_SEMI, 8),
            ).pack(side="right", padx=(4, 0))
            make_apple_btn(
                ahdr, "⚙ WebUI",
                lambda: webbrowser.open(f"http://127.0.0.1:{self.ambilight.port}"),
                bg=APPLE_ELEV, fg=APPLE_CYAN, padx=8, pady=5, font=(UI_FONT_SEMI, 8),
            ).pack(side="right")

            def _on_ambi_bri_commit(val):
                # Manual LED brightness drag automatically switches to separate brightness control
                if self.state.get("ambilight_sync_brightness", True):
                    self.ambilight.set_sync_brightness(False)
                self.ambilight.set_brightness(val)

            s_ambi_bri, l_ambi_bri = add_slider(
                ambi_card, "ambi_bri", "Jasność LED", self.state["ambilight_brightness"], APPLE_PURPLE, _on_ambi_bri_commit
            )

            short_labels = {
                "Ekran (Ambilight)": "🖥 Ekran",
                "Tęcza": "🌈 Tęcza",
                "Świeczka": "🕯 Świeczka",
                "Ciepły biały": "☀ Ciepły",
                "Neutralny biały": "💡 Biały",
                "Błękit": "🔵 Błękit",
                "Fiolet": "🟣 Fiolet",
                "Czerwony": "🔴 Czerw.",
                "Zielony": "🟢 Zielony",
            }
            pgrid = tk.Frame(ambi_card, bg=APPLE_CARD)
            pgrid.pack(fill="x", padx=12, pady=(0, 10))
            for idx_m, m_name in enumerate(AMBILIGHT_MODES):
                r, c = divmod(idx_m, 3)
                b = make_apple_btn(
                    pgrid, short_labels.get(m_name, m_name),
                    lambda mn=m_name: threading.Thread(target=self.ambilight.set_mode, args=(mn,), daemon=True).start(),
                    bg=APPLE_ELEV, press_bg=APPLE_PURPLE, font=(UI_FONT_SEMI, 8), padx=4, pady=4,
                )
                b.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 4, 0))
                pgrid.columnconfigure(c, weight=1)
                ambi_mode_btns[m_name] = b

        _sync_tiles()

        # Audio Card
        aud_card = make_card("DŹWIĘK I MEDIA")
        s_vol, l_vol = add_slider(
            aud_card, "vol", "Głośność", self.state["volume"], APPLE_BLUE,
            lambda v: self.mqtt_agent._handle_command("volume", str(v)),
        )
        medrow = tk.Frame(aud_card, bg=APPLE_CARD)
        medrow.pack(fill="x", padx=12, pady=(2, 10))
        for idx_m, (txt, cmd) in enumerate([("⏮", "prev"), ("⏯  Play / Pauza", "play_pause"), ("⏭", "next"), ("🔇", "mute_toggle")]):
            def _do_med(c=cmd):
                if c == "mute_toggle":
                    self.mqtt_agent._handle_command("mute", "OFF" if self.state["muted"] else "ON")
                else:
                    self.backend.send_media_key(c)

            make_apple_btn(medrow, txt, lambda f=_do_med: threading.Thread(target=f, daemon=True).start(), padx=8, pady=5).pack(
                side="left", expand=(idx_m == 1), fill="x", padx=(0 if idx_m == 0 else 4, 0)
            )

        # Telemetry Icon Chips + Power Footer
        foot = make_card("SYSTEM I ZASILANIE")
        chip_grid = tk.Frame(foot, bg=APPLE_CARD)
        chip_grid.pack(fill="x", padx=10, pady=(2, 6))

        def _make_chip(parent, col_fg):
            var = tk.StringVar(master=root, value="")
            lbl = tk.Label(
                parent, textvariable=var, fg=col_fg, bg=APPLE_ELEV,
                font=(UI_FONT_SEMI, 8), padx=7, pady=4,
            )
            return var, lbl

        c_cpu_v, c_cpu_l = _make_chip(chip_grid, APPLE_BLUE)
        c_ram_v, c_ram_l = _make_chip(chip_grid, APPLE_CYAN)
        c_gpu_v, c_gpu_l = _make_chip(chip_grid, APPLE_GREEN)
        c_ssd_v, c_ssd_l = _make_chip(chip_grid, APPLE_AMBER)
        c_pwr_v, c_pwr_l = _make_chip(chip_grid, "#FFD60A")
        c_fan_v, c_fan_l = _make_chip(chip_grid, APPLE_PURPLE)

        def _update_chips():
            cpu_t = self.state.get("cpu_temp")
            gpu_t = self.state.get("gpu_temp")
            ssd_t = self.state.get("disk_temp")
            pwr_w = self.state.get("power_w") if self.state.get("power_w") is not None else self.state.get("cpu_power")
            fan = self.state.get("fan_rpm")
            vram = self.state.get("gpu_vram")

            c_cpu_v.set(f"⚙ {self.state['cpu']:.0f}% · {cpu_t:.0f}°C" if cpu_t is not None else f"⚙ CPU {self.state['cpu']:.0f}%")
            c_ram_v.set(f"▦ RAM {self.state['ram']:.0f}%")
            if gpu_t is not None:
                c_gpu_v.set(f"▣ {self.state['gpu']:.0f}% · {gpu_t:.0f}°C")
            elif vram is not None:
                c_gpu_v.set(f"▣ {self.state['gpu']:.0f}% · V{vram:.0f}%")
            else:
                c_gpu_v.set(f"▣ GPU {self.state['gpu']:.0f}%")

            active_chips = [(c_cpu_l, True), (c_ram_l, True), (c_gpu_l, True)]
            if ssd_t is not None:
                c_ssd_v.set(f"⛁ SSD {ssd_t:.0f}°C")
                active_chips.append((c_ssd_l, True))
            else:
                c_ssd_l.grid_forget()
            if pwr_w is not None:
                c_pwr_v.set(f"⚡ {pwr_w:.1f} W")
                active_chips.append((c_pwr_l, True))
            else:
                c_pwr_l.grid_forget()
            if fan is not None:
                c_fan_v.set(f"✦ {int(fan)} RPM")
                active_chips.append((c_fan_l, True))
            else:
                c_fan_l.grid_forget()

            for idx_c, (lbl, _) in enumerate(active_chips):
                r, c = divmod(idx_c, 3)
                lbl.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 4, 0))
                chip_grid.columnconfigure(c, weight=1)

        _update_chips()

        arow = tk.Frame(foot, bg=APPLE_CARD)
        arow.pack(fill="x", padx=10, pady=(2, 10))
        can_hib = self.backend.can_hibernate()
        for idx_a, (txt, cmd, col, enabled_btn) in enumerate([
            ("Wygaś", "screen_off", APPLE_HOVER, True),
            ("Blokuj", "lock", APPLE_HOVER, True),
            ("Uśpij", "sleep", APPLE_AMBER, True),
            ("Hibernuj", "hibernate", APPLE_RED, can_hib),
        ]):
            if enabled_btn:
                make_apple_btn(
                    arow, txt,
                    lambda c=cmd: threading.Thread(target=self.mqtt_agent._handle_command, args=(c, "PRESS"), daemon=True).start(),
                    press_bg=col, font=(UI_FONT_SEMI, 8), padx=6, pady=5,
                ).pack(side="left", expand=True, fill="x", padx=(0 if idx_a == 0 else 4, 0))
            else:
                # Grayed-out (disabled) Hibernate button when OS does not support hibernation
                tk.Label(
                    arow, text=txt, bg="#1A1A1D", fg="#55555A",
                    font=(UI_FONT_SEMI, 8), padx=6, pady=5,
                ).pack(side="left", expand=True, fill="x", padx=(0 if idx_a == 0 else 4, 0))

        def _refresh():
            if self._popup_root is None:
                return
            try:
                _update_chips()
                status_var.set("● Home Assistant" if self.state["mqtt_connected"] else "● Offline")
                status_lbl.config(fg=APPLE_GREEN if self.state["mqtt_connected"] else APPLE_RED)
                _sync_tiles()
                now = time.monotonic()
                if (now - last_edit["vol"]) > 1.2:
                    s_vol.set(self.state["volume"])
                    l_vol.set(f"{self.state['volume']}%")
                if s_all is not None and (now - last_edit["all"]) > 1.5:
                    s_all.set(self.state["bri_all"])
                    l_all.set(f"{self.state['bri_all']}%")
                if s_tv_con is not None and (now - last_edit["tv_con"]) > 1.5:
                    s_tv_con.set(self.state["tv_contrast"])
                    l_tv_con.set(f"{self.state['tv_contrast']}%")
                if s_ambi_bri is not None and (now - last_edit["ambi_bri"]) > 1.5:
                    s_ambi_bri.set(self.state["ambilight_brightness"])
                    l_ambi_bri.set(f"{self.state['ambilight_brightness']}%")
                root.after(700, _refresh)
            except Exception:
                pass

        root.after(700, _refresh)

        def on_close():
            self._close_popup()

        def _on_focus_out(_e=None):
            def _check():
                if self._popup_root is root and self._settings_root is None and self._advanced_root is None:
                    try:
                        if root.focus_displayof() is None:
                            on_close()
                    except Exception:
                        on_close()
            root.after(150, _check)

        leave_timer = {"id": None}

        def _cancel_leave(_e=None):
            if leave_timer["id"] is not None:
                try:
                    root.after_cancel(leave_timer["id"])
                except Exception:
                    pass
                leave_timer["id"] = None

        def _schedule_leave(_e=None):
            # On Linux/Wayland overrideredirect windows don't receive FocusOut on outside clicks,
            # so auto-hide politely after cursor leaves the popup for 1.1s (cancelled if cursor returns).
            if sys.platform == "win32":
                return
            if self._settings_root is not None or self._advanced_root is not None:
                return
            _cancel_leave()
            leave_timer["id"] = root.after(1100, on_close)

        root.protocol("WM_DELETE_WINDOW", on_close)
        root.bind("<Escape>", lambda _e: on_close())
        root.bind("<FocusOut>", _on_focus_out)
        root.bind("<Deactivate>", lambda _e: _on_focus_out())
        root.bind("<Enter>", _cancel_leave)
        root.bind("<Leave>", _schedule_leave)
        root.update_idletasks()
        pw = max(356, root.winfo_reqwidth())
        ph = root.winfo_reqheight()
        if sys.platform == "win32":
            from ctypes import wintypes as wt
            from desklink.ui.tray import get_tray_hover_x

            wa = wt.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0):
                w_left, w_top, w_right, w_bottom = wa.left, wa.top, wa.right, wa.bottom
            else:
                w_left, w_top = 0, 0
                w_right, w_bottom = root.winfo_screenwidth(), root.winfo_screenheight() - 48
            hx = get_tray_hover_x()
            if hx is not None:
                cx = hx
            else:
                pt = wt.POINT()
                cx = pt.x if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)) else (w_right - pw // 2)
            px = max(w_left + 10, min(w_right - pw - 10, cx - pw // 2))
            py = max(w_top + 10, w_bottom - ph - 10)
            root.geometry(f"{pw}x{ph}+{px}+{py}")
        else:
            # Always anchor popup to bottom-right corner of the monitor that holds the taskbar
            mx, my, mw, mh = 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()
            try:
                import re
                import subprocess

                out = subprocess.check_output(["xrandr", "--listactivemonitors"], text=True, timeout=1.5)
                primary = None
                monitors = []
                for line in out.splitlines():
                    m = re.search(r"(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)", line)
                    if m:
                        rect = (int(m.group(3)), int(m.group(4)), int(m.group(1)), int(m.group(2)))
                        monitors.append(rect)
                        if "+*" in line:
                            primary = rect

                # Check KDE Plasma panel's screen index if available
                panel_idx = None
                applets_rc = Path.home() / ".config" / "plasma-org.kde.plasma.desktop-appletsrc"
                if applets_rc.exists():
                    txt = applets_rc.read_text(encoding="utf-8", errors="ignore")
                    pm = re.search(r"\[Containments\]\[\d+\][^\[]*lastScreen=(\d+)[^\[]*plugin=org\.kde\.panel", txt)
                    if pm:
                        panel_idx = int(pm.group(1))

                if panel_idx is not None and 0 <= panel_idx < len(monitors):
                    chosen = monitors[panel_idx]
                else:
                    chosen = primary or (monitors[0] if monitors else None)
                if chosen is not None:
                    mx, my, mw, mh = chosen
            except Exception:
                pass
            px = max(mx + 12, mx + mw - pw - 16)
            py = max(my + 12, my + mh - ph - 56)
            root.geometry(f"{pw}x{ph}+{px}+{py}")
        root.after(30, root.focus_force)

    # ------------------------------------------------------------------
    # Settings Window (General/MQTT, Interactive Sensor Picker, Monitors, Ambilight)
    # ------------------------------------------------------------------
    def _show_settings(self, initial_tab: int = 0) -> None:
        if self._tk_root is None:
            return
        if self._settings_root is not None:
            try:
                self._settings_root.lift()
                self._settings_root.focus_force()
                if initial_tab:
                    for w in self._settings_root.winfo_children():
                        if w.winfo_class() == "TNotebook":
                            w.select(initial_tab)
                            break
                return
            except Exception:
                self._settings_root = None

        cfg = load_config(self._config_path)
        cal = self.brightness.calibration()
        win = tk.Toplevel(self._tk_root)
        self._settings_root = win
        win.title("DeskLink — Ustawienia")
        win.configure(bg=APPLE_BG)
        win.attributes("-topmost", True)
        win.resizable(True, True)

        f_body = 10 if sys.platform != "win32" else 9
        f_tab = 10
        style = ttk.Style(win)
        style.theme_use("clam")
        style.configure("DL.TNotebook", background=APPLE_BG, borderwidth=0)
        style.configure(
            "DL.TNotebook.Tab",
            background=APPLE_CARD,
            foreground="#C8C8CE",
            padding=[16, 9],
            font=(UI_FONT_SEMI, f_tab, "bold"),
            borderwidth=0,
        )
        style.map(
            "DL.TNotebook.Tab",
            background=[("selected", APPLE_BLUE), ("active", APPLE_ELEV)],
            foreground=[("selected", "#FFFFFF"), ("active", "#FFFFFF")],
        )
        style.configure("DL.TCheckbutton", background=APPLE_BG, foreground=APPLE_TEXT, font=(UI_FONT, f_body))
        style.map("DL.TCheckbutton", background=[("active", APPLE_BG)], indicatorcolor=[("selected", APPLE_GREEN), ("!selected", APPLE_ELEV)])

        tk.Label(win, text="Ustawienia DeskLink", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 14, "bold")).pack(anchor="w", padx=16, pady=(12, 6))
        brow = tk.Frame(win, bg=APPLE_BG)
        brow.pack(side="bottom", fill="x", padx=14, pady=(6, 12))
        status_lbl = tk.Label(win, text="", fg=APPLE_GREEN, bg=APPLE_BG, font=(UI_FONT_SEMI, f_body))
        status_lbl.pack(side="bottom", anchor="w", padx=16)

        nb = ttk.Notebook(win, style="DL.TNotebook")
        nb.pack(fill="both", expand=True, padx=14, pady=(2, 4))

        tab_gen = tk.Frame(nb, bg=APPLE_BG)
        tab_sens = tk.Frame(nb, bg=APPLE_BG)
        tab_bri = tk.Frame(nb, bg=APPLE_BG)
        tab_ambi = tk.Frame(nb, bg=APPLE_BG)
        nb.add(tab_gen, text="Ogólne i MQTT")
        nb.add(tab_sens, text="Parametry PC (Czujniki)")
        nb.add(tab_bri, text="Jasność monitorów")
        nb.add(tab_ambi, text="Ambilight (HyperHDR)")

        # === TAB 1: Ogólne i MQTT ===
        form = tk.Frame(tab_gen, bg=APPLE_BG)
        form.pack(fill="x", padx=10, pady=(8, 4))
        form.columnconfigure(0, weight=3)
        form.columnconfigure(1, weight=2)

        def add_field(row, col, label, value, show=None):
            f = tk.Frame(form, bg=APPLE_BG)
            f.grid(row=row, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0), pady=2)
            tk.Label(f, text=label, fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 8)).pack(anchor="w")
            var = tk.StringVar(master=win, value=str(value))
            ent = tk.Entry(
                f, textvariable=var, bg=APPLE_CARD, fg=APPLE_TEXT, insertbackground=APPLE_TEXT,
                relief="flat", highlightthickness=1, highlightbackground=APPLE_BORDER, font=(UI_FONT, 9), show=show or "",
            )
            ent.pack(fill="x", ipady=4, pady=(2, 0))
            return var, ent

        v_host, _ = add_field(0, 0, "Broker MQTT (IP / host)", cfg.get("host", "192.168.1.70"))
        v_port, _ = add_field(0, 1, "Port MQTT", cfg.get("port", 1883))
        v_user, _ = add_field(1, 0, "Użytkownik MQTT", cfg.get("user", ""))
        v_pass, _ = add_field(1, 1, "Hasło MQTT", cfg.get("password", ""), show="•")
        v_name, _ = add_field(2, 0, "Nazwa urządzenia w HA", cfg.get("device_name", ""))
        v_ns, _ = add_field(2, 1, "Prefix MQTT (auto / winlink / desklink)", cfg.get("mqtt_namespace", "auto"))

        v_auto = tk.BooleanVar(master=win, value=self.backend.get_autostart_enabled())
        v_ka = tk.BooleanVar(master=win, value=bool(cfg.get("audio_keepalive", True)))
        v_rem = tk.BooleanVar(master=win, value=bool(cfg.get("remote_input", True)))
        v_notif = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_enabled", True)))
        v_notif_snd = tk.BooleanVar(master=win, value=bool(cfg.get("notification_sounds", True)))

        for txt, var in [
            ("Uruchamiaj automatycznie przy starcie systemu", v_auto),
            ("Audio Keep-Alive (brak opóźnienia DAC po pauzie)", v_ka),
            ("Zdalny Touchpad i Klawiatura (serwer WWW :8765)", v_rem),
            ("Powiadomienia z Home Assistant (toasty / komunikaty)", v_notif),
            ("Dźwięki powiadomień z Home Assistant", v_notif_snd),
        ]:
            ttk.Checkbutton(tab_gen, text=txt, variable=var, style="DL.TCheckbutton").pack(anchor="w", padx=10, pady=2)

        def _test_notify():
            threading.Thread(
                target=self.mqtt_agent.notifier.handle_notify,
                args=('{"title":"DeskLink","message":"Test powiadomienia i dźwięku z Home Assistant!","sound":"chime","popup":true,"duration":5}',),
                daemon=True,
            ).start()

        def _open_touchpad():
            port = int(cfg.get("remote_port", 8765))
            host = self.state.get("ip") or "127.0.0.1"
            webbrowser.open(f"http://{host}:{port}")

        gen_btns = tk.Frame(tab_gen, bg=APPLE_BG)
        gen_btns.pack(fill="x", padx=10, pady=(8, 6))
        make_apple_btn(
            gen_btns, f"🌐 Otwórz Touchpad (:{cfg.get('remote_port', 8765)})", _open_touchpad,
            bg=APPLE_CARD, fg=APPLE_BLUE, font=(UI_FONT_SEMI, 9), padx=10, pady=6,
        ).pack(side="left", padx=(0, 6))
        make_apple_btn(
            gen_btns, "🔔 Testuj powiadomienie + dźwięk", _test_notify,
            bg=APPLE_CARD, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 9), padx=10, pady=6,
        ).pack(side="left")

        # === TAB 2: Interactive Sensor Picker ("Sprawdź dostępne parametry") ===
        top_s = tk.Frame(tab_sens, bg=APPLE_BG)
        top_s.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(
            top_s,
            text="Wybierz parametry wysyłane do HA. Biblioteka sprzętowa (LHM / sysfs) ładuje się TYLKO gdy włączysz czujnik sprzętowy.",
            fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 8), wraplength=520, justify="left",
        ).pack(anchor="w")

        s_btns = tk.Frame(tab_sens, bg=APPLE_BG)
        s_btns.pack(fill="x", padx=10, pady=(4, 6))

        sensor_vars: dict[str, tk.BooleanVar] = {}
        sensor_val_labels: dict[str, tk.Label] = {}
        probe_cache: dict[str, SensorProbeItem] = {}

        # Scrollable sensor list
        sc_frame = tk.Frame(tab_sens, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        sc_frame.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        canvas = tk.Canvas(sc_frame, bg=APPLE_CARD, highlightthickness=0, height=260)
        sb = ttk.Scrollbar(sc_frame, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=APPLE_CARD)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        enabled_cfg = cfg.get("enabled_sensors", {})
        for idx_s, spec in enumerate(SENSOR_CATALOG):
            var = tk.BooleanVar(master=win, value=bool(enabled_cfg.get(spec.id, spec.default_enabled)))
            sensor_vars[spec.id] = var
            row = tk.Frame(inner, bg=APPLE_CARD)
            row.pack(fill="x", padx=8, pady=2)
            cb = tk.Checkbutton(
                row,
                text=spec.name,
                variable=var,
                bg=APPLE_CARD,
                fg=APPLE_TEXT,
                selectcolor=APPLE_ELEV,
                activebackground=APPLE_CARD,
                activeforeground=APPLE_TEXT,
                font=(UI_FONT, f_body),
                width=22,
                anchor="w",
            )
            cb.pack(side="left")
            src_txt = "Sprzętowy (LHM/sysfs)" if spec.requires_hardware_backend else "Lekki (OS)"
            src_col = APPLE_AMBER if spec.requires_hardware_backend else APPLE_GREEN
            tk.Label(row, text=src_txt, fg=src_col, bg=APPLE_CARD, font=(UI_FONT, f_body - 1), width=20, anchor="w").pack(side="left")
            vlbl = tk.Label(row, text="— (kliknij Sprawdź)", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, f_body - 1), anchor="w")
            vlbl.pack(side="left", fill="x", expand=True)
            sensor_val_labels[spec.id] = vlbl

        def _run_probe():
            status_lbl.config(text="Skanowanie dostępnych parametrów sprzętowych...", fg=APPLE_CYAN)

            def _bg():
                res = self.backend.probe_all_sensors(include_hardware=True)
                probe_cache.clear()
                probe_cache.update(res)

                def _apply_ui():
                    avail_cnt = 0
                    for sid, item in res.items():
                        lbl = sensor_val_labels.get(sid)
                        if not lbl:
                            continue
                        if item.available:
                            avail_cnt += 1
                            u = f" {item.unit}" if item.unit else ""
                            lbl.config(text=f"✓ {item.value}{u}", fg=APPLE_GREEN)
                        else:
                            lbl.config(text=f"✕ {item.reason or 'Niedostępny'}", fg=APPLE_RED)
                    status_lbl.config(text=f"Skan zakończony: wykryto {avail_cnt}/{len(res)} dostępnych parametrów.", fg=APPLE_GREEN)

                if self._settings_root is not None:
                    win.after(0, _apply_ui)

            threading.Thread(target=_bg, daemon=True).start()

        def _preset_light():
            for spec in SENSOR_CATALOG:
                sensor_vars[spec.id].set(not spec.requires_hardware_backend)

        def _preset_all_avail():
            if not probe_cache:
                status_lbl.config(text="Najpierw kliknij 'Sprawdź dostępne parametry'!", fg=APPLE_AMBER)
                return
            for sid, item in probe_cache.items():
                if sid in sensor_vars:
                    sensor_vars[sid].set(item.available)

        def _apply_sensors_live():
            new_map = {sid: bool(v.get()) for sid, v in sensor_vars.items()}
            self.cfg["enabled_sensors"] = new_map
            disk = load_config(self._config_path)
            disk["enabled_sensors"] = new_map
            save_config(disk, self._config_path)
            self.backend.configure_hardware_sensors(new_map)
            self.mqtt_agent.publish_discovery()
            hw_str = "AKTYWNA" if needs_hardware_backend(new_map) else "WYŁĄCZONA (0% narzutu)"
            status_lbl.config(text=f"Zastosowano czujniki! Biblioteka sprzętowa: {hw_str}", fg=APPLE_GREEN)

        make_apple_btn(s_btns, "🔍 Sprawdź dostępne parametry", _run_probe, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=8, pady=5).pack(side="left", padx=(0, 4))
        make_apple_btn(s_btns, "Tylko lekkie", _preset_light, font=(UI_FONT_SEMI, 8), padx=8, pady=5).pack(side="left", padx=2)
        make_apple_btn(s_btns, "Wszystkie dostępne", _preset_all_avail, font=(UI_FONT_SEMI, 8), padx=8, pady=5).pack(side="left", padx=2)
        make_apple_btn(s_btns, "Zastosuj teraz", _apply_sensors_live, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=8, pady=5).pack(side="right")

        # === TAB 3: Jasność monitorów ===
        bform = tk.Frame(tab_bri, bg=APPLE_BG)
        bform.pack(fill="x", padx=10, pady=(10, 6))
        v_ext_off = tk.StringVar(master=win, value=str(cal["ext_offset"]))
        v_ext_mul = tk.StringVar(master=win, value=f"{cal['ext_multiplier']:.2f}")
        v_ext_min = tk.StringVar(master=win, value=str(cal["ext_min"]))
        v_ext_max = tk.StringVar(master=win, value=str(cal["ext_max"]))
        v_lap_min = tk.StringVar(master=win, value=str(cal["laptop_min"]))
        v_lap_max = tk.StringVar(master=win, value=str(cal["laptop_max"]))
        v_sys_min = tk.StringVar(master=win, value=str(cal["sys_min"]))
        v_sys_max = tk.StringVar(master=win, value=str(cal["sys_max"]))
        v_fn_sync = tk.BooleanVar(master=win, value=bool(cfg.get("sync_laptop_keys", True)))

        for r, (lbl, var) in enumerate([
            ("Monitor zew. Offset (%):", v_ext_off),
            ("Monitor zew. Mnożnik:", v_ext_mul),
            ("Monitor zew. Min (%):", v_ext_min),
            ("Monitor zew. Max (%):", v_ext_max),
            ("Laptop Min (%):", v_lap_min),
            ("Laptop Max (%):", v_lap_max),
            ("Auto Min (%):", v_sys_min),
            ("Auto Max (%):", v_sys_max),
        ]):
            tk.Label(bform, text=lbl, fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT, 9)).grid(row=r, column=0, sticky="w", pady=3, padx=(0, 10))
            tk.Entry(bform, textvariable=var, bg=APPLE_CARD, fg=APPLE_TEXT, relief="flat", width=10, font=(UI_FONT, 9)).grid(row=r, column=1, sticky="w", pady=3)

        ttk.Checkbutton(tab_bri, text="Synchronizuj 2. ekran z przyciskami jasności laptopa (Fn)", variable=v_fn_sync, style="DL.TCheckbutton").pack(anchor="w", padx=10, pady=6)

        # === TAB 4: Ambilight (HyperHDR) ===
        # Read actual active device config straight from hyperhdr.db so UI always reflects reality!
        live_tr = str(cfg.get("ambilight_transport", "webui") or "webui")
        live_usb = str(cfg.get("ambilight_usb_port", "") or "")
        live_baud = str(cfg.get("ambilight_usb_baudrate", 115200))
        live_ip = str(cfg.get("ambilight_wled_ip", "") or "")
        live_leds = str(cfg.get("ambilight_led_count", 60))
        live_summary = "Brak zapisanej konfiguracji w HyperHDR"
        try:
            import sqlite3
            from desklink.config import get_app_dir

            hhdr_db = get_app_dir() / "hyperhdr_data" / "db" / "hyperhdr.db"
            if hhdr_db.exists():
                _conn = sqlite3.connect(str(hhdr_db))
                _row = _conn.execute("SELECT config FROM settings WHERE type='device' LIMIT 1").fetchone()
                _conn.close()
                if _row and _row[0]:
                    _dcfg = json.loads(_row[0])
                    _dtype = str(_dcfg.get("type", "")).lower()
                    if _dtype == "wled":
                        live_tr = "ip"
                        if _dcfg.get("host"):
                            live_ip = str(_dcfg["host"])
                        if _dcfg.get("currentLedCount"):
                            live_leds = str(_dcfg["currentLedCount"])
                        live_summary = f"● Aktywny w HyperHDR: Wi-Fi WLED ({live_ip} · {live_leds} LED)"
                    elif _dtype in ("adalight", "serial"):
                        live_tr = "usb"
                        if _dcfg.get("output"):
                            live_usb = str(_dcfg["output"])
                        if _dcfg.get("rate"):
                            live_baud = str(_dcfg["rate"])
                        if _dcfg.get("currentLedCount"):
                            live_leds = str(_dcfg["currentLedCount"])
                        live_summary = f"● Aktywny w HyperHDR: USB Adalight ({live_usb} @ {live_baud} · {live_leds} LED)"
                    elif _dtype:
                        live_summary = f"● Aktywny w HyperHDR: {_dtype} (konfiguracja z WebUI)"
        except Exception:
            pass

        v_ambi_en = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_enabled", False)))
        v_ambi_port = tk.StringVar(master=win, value=str(cfg.get("ambilight_port", 8090)))
        v_ambi_off = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_auto_off_on_display_off", True)))
        v_ambi_res = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_auto_resume", True)))
        v_ambi_sync = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_sync_brightness", True)))
        v_ambi_tr = tk.StringVar(master=win, value=live_tr)
        v_ambi_usb = tk.StringVar(master=win, value=live_usb)
        v_ambi_baud = tk.StringVar(master=win, value=live_baud)
        v_ambi_ip = tk.StringVar(master=win, value=live_ip)
        v_ambi_leds = tk.StringVar(master=win, value=live_leds)

        bin_path = find_hyperhdr_binary()
        bin_txt = f"Znaleziono binarkę HyperHDR: {bin_path}" if bin_path else "Brak binarki vendor/hyperhdr (pobierz przez fetch_vendors.py lub paczkę Release)"
        tk.Label(tab_ambi, text=bin_txt, fg=APPLE_GREEN if bin_path else APPLE_AMBER, bg=APPLE_BG, font=(UI_FONT, 8), wraplength=660, justify="left").pack(anchor="w", padx=10, pady=(6, 2))
        live_lbl = tk.Label(tab_ambi, text=live_summary, fg=APPLE_GREEN, bg=APPLE_BG, font=(UI_FONT_SEMI, 9))
        live_lbl.pack(anchor="w", padx=10, pady=(0, 4))

        ttk.Checkbutton(tab_ambi, text="Włącz wbudowany Ambilight (HyperHDR) — gdy wyłączone: 0% CPU / 0 MB RAM", variable=v_ambi_en, style="DL.TCheckbutton").pack(anchor="w", padx=10, pady=2)
        ttk.Checkbutton(tab_ambi, text="Łącz jasność podświetlenia LED z jasnością ekranu (Synchro)", variable=v_ambi_sync, style="DL.TCheckbutton").pack(anchor="w", padx=10, pady=2)
        ttk.Checkbutton(tab_ambi, text="Automatycznie gaś LED-y przy wygaszeniu ekranu / uśpieniu", variable=v_ambi_off, style="DL.TCheckbutton").pack(anchor="w", padx=10, pady=2)
        ttk.Checkbutton(tab_ambi, text="Automatycznie wznawiaj LED-y po wybudzeniu ekranu", variable=v_ambi_res, style="DL.TCheckbutton").pack(anchor="w", padx=10, pady=2)

        # LED Transport Card (USB COM Adalight vs Wi-Fi WLED IP vs WebUI) with clear green highlight!
        tr_card = tk.Frame(tab_ambi, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        tr_card.pack(fill="x", padx=10, pady=(8, 6))
        tk.Label(tr_card, text="POŁĄCZENIE Z KONTROLEREM LED (WLED)", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 4))

        rrow = tk.Frame(tr_card, bg=APPLE_CARD)
        rrow.pack(fill="x", padx=10, pady=(0, 8))
        tr_mode_btns: dict[str, tk.Label] = {}

        usb_row = tk.Frame(tr_card, bg=APPLE_CARD)
        usb_row.pack(fill="x", padx=10, pady=3)
        usb_lbl = tk.Label(usb_row, text="Port USB:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8), width=13, anchor="w")
        usb_lbl.pack(side="left")
        usb_combo = ttk.Combobox(usb_row, textvariable=v_ambi_usb, values=list_serial_ports(), width=15)
        usb_combo.pack(side="left", padx=(0, 6))

        def _scan_ports():
            pts = list_serial_ports()
            usb_combo["values"] = pts
            if pts and not v_ambi_usb.get().strip():
                v_ambi_usb.set(pts[0])
            status_lbl.config(
                text=f"Wykryto porty USB: {', '.join(pts)}" if pts else "Nie wykryto żadnych portów COM / ttyUSB.",
                fg=APPLE_GREEN if pts else APPLE_AMBER,
            )

        usb_scan_btn = make_apple_btn(usb_row, "🔍 Wykryj", _scan_ports, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 8), padx=6, pady=2)
        usb_scan_btn.pack(side="left", padx=(0, 8))
        baud_lbl = tk.Label(usb_row, text="Baud:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8))
        baud_lbl.pack(side="left", padx=(0, 4))
        baud_combo = ttk.Combobox(usb_row, textvariable=v_ambi_baud, values=["115200", "230400", "500000", "921600", "1000000"], width=9)
        baud_combo.pack(side="left")

        ip_row = tk.Frame(tr_card, bg=APPLE_CARD)
        ip_row.pack(fill="x", padx=10, pady=(3, 8))
        ip_lbl = tk.Label(ip_row, text="IP WLED:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8), width=13, anchor="w")
        ip_lbl.pack(side="left")
        wled_found_map: dict[str, tuple[str, int]] = {}
        ip_combo = ttk.Combobox(ip_row, textvariable=v_ambi_ip, width=22)
        ip_combo.pack(side="left", padx=(0, 6))

        def _on_wled_selected(_e=None):
            sel = v_ambi_ip.get().strip()
            if sel in wled_found_map:
                ip_val, led_cnt = wled_found_map[sel]
                v_ambi_ip.set(ip_val)
                v_ambi_leds.set(str(led_cnt))
                _select_transport("ip")

        ip_combo.bind("<<ComboboxSelected>>", _on_wled_selected)

        def _scan_wled():
            status_lbl.config(text="Skanowanie sieci LAN w poszukiwaniu WLED (mDNS + HTTP)...", fg=APPLE_CYAN)

            def _bg():
                devs = discover_wled_devices(timeout=1.2)

                def _apply():
                    wled_found_map.clear()
                    labels = []
                    for d in devs:
                        wled_found_map[d.label] = (d.ip, d.led_count)
                        labels.append(d.label)
                    ip_combo["values"] = labels
                    if devs:
                        if not v_ambi_ip.get().strip():
                            v_ambi_ip.set(devs[0].ip)
                            v_ambi_leds.set(str(devs[0].led_count))
                        status_lbl.config(
                            text=f"Wykryto {len(devs)} WLED: {', '.join(d.name + ' (' + d.ip + ')' for d in devs)}",
                            fg=APPLE_GREEN,
                        )
                    else:
                        status_lbl.config(text="Nie wykryto urządzeń WLED w sieci lokalnej.", fg=APPLE_AMBER)

                if self._settings_root is not None:
                    win.after(0, _apply)

            threading.Thread(target=_bg, daemon=True).start()

        ip_scan_btn = make_apple_btn(ip_row, "🔍 Wykryj WLED", _scan_wled, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 8), padx=6, pady=2)
        ip_scan_btn.pack(side="left", padx=(0, 8))
        tk.Label(ip_row, text="LED:", fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(side="left", padx=(0, 4))
        tk.Entry(ip_row, textvariable=v_ambi_leds, bg=APPLE_ELEV, fg=APPLE_TEXT, insertbackground=APPLE_TEXT, relief="flat", width=5, font=(UI_FONT, 9)).pack(side="left")

        def _refresh_transport_highlight():
            cur = v_ambi_tr.get().strip()
            labels_map = {
                "usb": "🔌 USB (Adalight)",
                "ip": "📶 Wi-Fi / LAN (WLED IP)",
                "webui": "⚙ Ręcznie w WebUI",
            }
            for k, btn in tr_mode_btns.items():
                if k == cur:
                    btn._set_colors(APPLE_GREEN, APPLE_GREEN, APPLE_PRESS, "#000000")
                    btn.config(text=f"✓ {labels_map[k]}")
                else:
                    btn._set_colors(APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_SUB)
                    btn.config(text=labels_map[k])
            # Visually highlight active row and dim inactive row
            if cur == "usb":
                usb_lbl.config(text="● Port USB:", fg=APPLE_GREEN, font=(UI_FONT_SEMI, 8))
                baud_lbl.config(fg=APPLE_TEXT)
                usb_combo.config(state="normal")
                baud_combo.config(state="normal")
                ip_lbl.config(text="  IP WLED:", fg="#6E6E73", font=(UI_FONT, 8))
                ip_combo.config(state="disabled")
            elif cur == "ip":
                ip_lbl.config(text="● IP WLED:", fg=APPLE_GREEN, font=(UI_FONT_SEMI, 8))
                ip_combo.config(state="normal")
                usb_lbl.config(text="  Port USB:", fg="#6E6E73", font=(UI_FONT, 8))
                baud_lbl.config(fg="#6E6E73")
                usb_combo.config(state="disabled")
                baud_combo.config(state="disabled")
            else:
                usb_lbl.config(text="  Port USB:", fg="#6E6E73", font=(UI_FONT, 8))
                baud_lbl.config(fg="#6E6E73")
                usb_combo.config(state="disabled")
                baud_combo.config(state="disabled")
                ip_lbl.config(text="  IP WLED:", fg="#6E6E73", font=(UI_FONT, 8))
                ip_combo.config(state="disabled")

        def _select_transport(val: str):
            v_ambi_tr.set(val)
            _refresh_transport_highlight()

        for idx_t, (val_tr, lbl_tr) in enumerate((
            ("ip", "📶 Wi-Fi / LAN (WLED IP)"),
            ("usb", "🔌 USB (Adalight)"),
            ("webui", "⚙ Ręcznie w WebUI"),
        )):
            btn = make_apple_btn(
                rrow, lbl_tr, lambda v=val_tr: _select_transport(v),
                bg=APPLE_ELEV, fg=APPLE_SUB, font=(UI_FONT_SEMI, 8), padx=10, pady=6,
            )
            btn.pack(side="left", expand=True, fill="x", padx=(0 if idx_t == 0 else 6, 0))
            tr_mode_btns[val_tr] = btn

        _refresh_transport_highlight()

        def _apply_led_transport_live():
            self.cfg["ambilight_transport"] = v_ambi_tr.get().strip()
            self.cfg["ambilight_usb_port"] = v_ambi_usb.get().strip()
            self.cfg["ambilight_usb_baudrate"] = int(v_ambi_baud.get().strip() or "115200")
            self.cfg["ambilight_wled_ip"] = v_ambi_ip.get().strip()
            self.cfg["ambilight_led_count"] = int(v_ambi_leds.get().strip() or "60")
            disk = load_config(self._config_path)
            for k in ("ambilight_transport", "ambilight_usb_port", "ambilight_usb_baudrate", "ambilight_wled_ip", "ambilight_led_count"):
                disk[k] = self.cfg[k]
            save_config(disk, self._config_path)
            if not self.ambilight.enabled:
                status_lbl.config(text="Zapisano w config.json (włącz Ambilight i zapisz, aby uruchomić HyperHDR).", fg=APPLE_AMBER)
                return
            status_lbl.config(text="Zapisywanie do hyperhdr.db i restartowanie HyperHDR...", fg=APPLE_CYAN)

            def _bg():
                ok, msg = self.ambilight.apply_transport_config()

                def _done():
                    status_lbl.config(text=("✓ " if ok else "✕ ") + msg, fg=APPLE_GREEN if ok else APPLE_RED)

                if self._settings_root is not None:
                    win.after(0, _done)

            threading.Thread(target=_bg, daemon=True).start()

        def _restart_hyperhdr():
            if not self.ambilight.enabled:
                status_lbl.config(text="Ambilight jest wyłączony — włącz go najpierw i zapisz.", fg=APPLE_AMBER)
                return
            status_lbl.config(text="Restartowanie HyperHDR...", fg=APPLE_CYAN)

            def _bg():
                ok = self.ambilight.restart()

                def _done():
                    status_lbl.config(
                        text="✓ HyperHDR zrestartowany i aktywny." if ok else "✕ Nie udało się zrestartować HyperHDR.",
                        fg=APPLE_GREEN if ok else APPLE_RED,
                    )

                if self._settings_root is not None:
                    win.after(0, _done)

            threading.Thread(target=_bg, daemon=True).start()

        p_row = tk.Frame(tab_ambi, bg=APPLE_BG)
        p_row.pack(fill="x", padx=10, pady=(2, 4))
        tk.Label(p_row, text="Port WebUI:", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT, 8)).pack(side="left", padx=(0, 6))
        tk.Entry(p_row, textvariable=v_ambi_port, bg=APPLE_CARD, fg=APPLE_TEXT, relief="flat", width=6, font=(UI_FONT, 9)).pack(side="left", padx=(0, 8))
        make_apple_btn(p_row, "Zastosuj USB/IP i przeładuj", _apply_led_transport_live, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="left", padx=(0, 6))
        make_apple_btn(p_row, "↻ Restartuj HyperHDR", _restart_hyperhdr, bg=APPLE_CARD, fg=APPLE_AMBER, font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="left", padx=(0, 6))
        make_apple_btn(
            p_row, "🌐 WebUI :8090",
            lambda: webbrowser.open(f"http://127.0.0.1:{v_ambi_port.get().strip() or '8090'}"),
            bg=APPLE_CARD, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=8, pady=4,
        ).pack(side="right")

        def on_close():
            if self._settings_root is not None:
                self._settings_root = None
                try:
                    win.destroy()
                except Exception:
                    pass

        def on_save():
            try:
                port = int(v_port.get().strip() or "1883")
                ambi_port = int(v_ambi_port.get().strip() or "8090")
            except ValueError:
                status_lbl.config(text="Port musi być liczbą!", fg=APPLE_RED)
                return
            new_cfg = load_config(self._config_path)
            new_cfg.update(
                {
                    "host": v_host.get().strip() or "192.168.1.70",
                    "port": port,
                    "user": v_user.get().strip(),
                    "password": v_pass.get(),
                    "device_name": v_name.get().strip(),
                    "mqtt_namespace": v_ns.get().strip() or "auto",
                    "audio_keepalive": bool(v_ka.get()),
                    "remote_input": bool(v_rem.get()),
                    "notifications_enabled": bool(v_notif.get()),
                    "notification_sounds": bool(v_notif_snd.get()),
                    "ambilight_enabled": bool(v_ambi_en.get()),
                    "ambilight_port": ambi_port,
                    "ambilight_sync_brightness": bool(v_ambi_sync.get()),
                    "ambilight_transport": v_ambi_tr.get().strip() or "webui",
                    "ambilight_usb_port": v_ambi_usb.get().strip(),
                    "ambilight_usb_baudrate": int(v_ambi_baud.get().strip() or "115200"),
                    "ambilight_wled_ip": v_ambi_ip.get().strip(),
                    "ambilight_led_count": int(v_ambi_leds.get().strip() or "60"),
                    "ambilight_auto_off_on_display_off": bool(v_ambi_off.get()),
                    "ambilight_auto_resume": bool(v_ambi_res.get()),
                    "sync_laptop_keys": bool(v_fn_sync.get()),
                    "bri_ext_offset": int(round(float(v_ext_off.get() or 0))),
                    "bri_ext_multiplier": float(v_ext_mul.get() or 1.0),
                    "bri_ext_min": int(round(float(v_ext_min.get() or 0))),
                    "bri_ext_max": int(round(float(v_ext_max.get() or 100))),
                    "bri_laptop_min": int(round(float(v_lap_min.get() or 0))),
                    "bri_laptop_max": int(round(float(v_lap_max.get() or 100))),
                    "bri_sys_min": int(round(float(v_sys_min.get() or 0))),
                    "bri_sys_max": int(round(float(v_sys_max.get() or 100))),
                    "enabled_sensors": {sid: bool(v.get()) for sid, v in sensor_vars.items()},
                }
            )
            save_config(new_cfg, self._config_path)
            self.backend.set_autostart_enabled(bool(v_auto.get()))
            on_close()
            threading.Thread(target=self._on_restart, daemon=True).start()

        make_apple_btn(brow, "Zapisz i uruchom ponownie", on_save, bg=APPLE_GREEN, fg="#FFFFFF", padx=12, pady=6).pack(side="left", expand=True, fill="x", padx=(0, 6))
        make_apple_btn(brow, "Anuluj", on_close, bg=APPLE_CARD, padx=14, pady=6).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda _e: on_close())
        if initial_tab:
            try:
                nb.select(initial_tab)
            except Exception:
                pass
        win.update_idletasks()
        req_w = max(760, win.winfo_reqwidth() + 20)
        req_h = max(690, win.winfo_reqheight() + 20)
        win.geometry(f"{req_w}x{req_h}")
        win.minsize(720, 640)
        win.after(40, win.focus_force)

    # ------------------------------------------------------------------
    # Full 2-Column Advanced DDC/CI Monitor Panel (1:1 WinLink parity)
    # ------------------------------------------------------------------
    def _show_advanced(self) -> None:
        if self._tk_root is None:
            return
        if self._advanced_root is not None:
            try:
                self._advanced_root.lift()
                self._advanced_root.focus_force()
                return
            except Exception:
                self._advanced_root = None

        VCP_INPUT_NAMES = {
            0x01: "VGA 1", 0x02: "VGA 2", 0x03: "DVI 1", 0x04: "DVI 2",
            0x0F: "DisplayPort 1", 0x10: "DisplayPort 2",
            0x11: "HDMI 1", 0x12: "HDMI 2", 0x13: "HDMI 3", 0x1B: "USB-C / DP-Alt",
        }
        VCP_COLOR_NAMES = {
            0x01: "sRGB", 0x02: "Native", 0x04: "5000K (Ciepły)", 0x05: "6500K (Std)",
            0x06: "7500K", 0x07: "8200K", 0x08: "9300K (Zimny)", 0x0B: "User",
        }
        VCP_LG_MODES = {
            0x01: "Custom", 0x06: "Reader", 0x09: "Photo", 0x10: "Cinema",
            0x11: "Dark Room 1", 0x13: "Game", 0x14: "Dark Room 2",
            0x28: "FPS 1", 0x29: "FPS 2", 0x32: "RTS", 0x44: "Custom Game", 0x48: "HDR Effect",
        }
        VCP_DISP_MODES = {
            0x00: "Standard", 0x01: "Productivity", 0x02: "Mixed", 0x03: "Movie",
            0x04: "User", 0x05: "Games", 0x06: "Sports", 0x07: "Professional",
        }
        VCP_MUTE_NAMES = {0x01: "Wyciszony", 0x02: "Dźwięk WŁ"}

        win = tk.Toplevel(self._tk_root)
        self._advanced_root = win
        win.title(f"DeskLink — Opcje zaawansowane monitora ({self.mqtt_agent.identity['hostname']})")
        win.configure(bg=APPLE_BG)
        win.attributes("-topmost", True)
        win.resizable(False, False)

        hdr = tk.Frame(win, bg=APPLE_BG)
        hdr.pack(fill="x", padx=16, pady=(12, 2))
        tk.Label(hdr, text="🎛 Opcje zaawansowane monitora (DDC/CI)", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 12)).pack(side="left")
        status_var = tk.StringVar(master=win, value="Odczytywanie monitora DDC/CI...")
        tk.Label(win, textvariable=status_var, fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 8)).pack(anchor="w", padx=16, pady=(0, 8))
        body = tk.Frame(win, bg=APPLE_BG)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 14))

        vcp_timers: dict[tuple[int, int], str] = {}

        def _sched_vcp(m_idx: int, code: int, val: int) -> None:
            key = (m_idx, code)
            if key in vcp_timers:
                try:
                    win.after_cancel(vcp_timers[key])
                except Exception:
                    pass
            vcp_timers[key] = win.after(
                70, lambda m=m_idx, c=code, v=val: threading.Thread(target=self.backend.ddc_set_vcp, args=(m, c, v), daemon=True).start()
            )

        def _card(parent_col, title: str):
            c = tk.Frame(parent_col, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            c.pack(fill="x", pady=(0, 10))
            tk.Label(c, text=title, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=12, pady=(8, 4))
            return c

        def _add_vcp_slider(parent, m_idx: int, code: int, label: str, cur_v: int, max_v: int, accent: str):
            row = tk.Frame(parent, bg=APPLE_CARD)
            row.pack(fill="x", padx=12, pady=(3, 7))
            top = tk.Frame(row, bg=APPLE_CARD)
            top.pack(fill="x", pady=(0, 3))
            tk.Label(top, text=label, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
            pct = max(0, min(100, int(round(cur_v * 100 / max(1, max_v)))))
            vv = tk.StringVar(master=win, value=f"{pct}%")
            tk.Label(top, textvariable=vv, fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="right")

            def _chg(iv):
                vv.set(f"{iv}%")
                _sched_vcp(m_idx, code, int(round(iv * max(1, max_v) / 100.0)))

            sld = ApplePillSlider(row, value=pct, accent=accent, bg=APPLE_CARD, height=22, on_change=_chg)
            sld.pack(fill="x")
            return sld, vv

        def _add_choices(parent, m_idx: int, code: int, opts: list[int], cur_v, names: dict[int, str], accent: str, cols: int = 2):
            grid = tk.Frame(parent, bg=APPLE_CARD)
            grid.pack(fill="x", padx=12, pady=(2, 10))
            btns: dict[int, tk.Label] = {}
            cur_box = {"v": cur_v}

            def _refresh():
                for v, b in btns.items():
                    if v == cur_box["v"]:
                        b._set_colors(accent, accent, APPLE_PRESS, "#FFFFFF")
                    else:
                        b._set_colors(APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_TEXT)

            def _pick(v):
                cur_box["v"] = v
                _refresh()
                threading.Thread(target=self.backend.ddc_set_vcp, args=(m_idx, code, v), daemon=True).start()

            vals = list(opts)
            if cur_v is not None and cur_v not in vals:
                vals.insert(0, cur_v)
            for i, v in enumerate(vals):
                r, c = divmod(i, cols)
                b = make_apple_btn(grid, names.get(v, f"0x{v:02X}"), lambda val=v: _pick(val), padx=8, pady=5, font=(UI_FONT_SEMI, 8))
                b.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 4, 0))
                grid.columnconfigure(c, weight=1)
                btns[v] = b
            _refresh()

        def _render(mons):
            if self._advanced_root is None:
                return
            for w in body.winfo_children():
                w.destroy()
            if not mons:
                status_var.set("Nie wykryto monitora z obsługą DDC/CI.")
                return
            mon = mons[0]
            m_idx = mon.index
            caps = mon.vcp_caps
            vals = mon.values
            status_var.set(f"Monitor: {mon.name}  ·  wykryto {len(caps)} kodów VCP")

            col_l = tk.Frame(body, bg=APPLE_BG, width=370)
            col_r = tk.Frame(body, bg=APPLE_BG, width=390)
            col_l.pack(side="left", fill="both", expand=True, padx=(0, 6))
            col_r.pack(side="left", fill="both", expand=True, padx=(6, 0))

            if 0x10 in vals or 0x12 in vals:
                c_img = _card(col_l, "OBRAZ (JASNOŚĆ I KONTRAST)")
                if 0x10 in vals:
                    _add_vcp_slider(c_img, m_idx, 0x10, "Jasność (0x10)", vals[0x10][0], vals[0x10][1], APPLE_AMBER)
                if 0x12 in vals:
                    _add_vcp_slider(c_img, m_idx, 0x12, "Kontrast (0x12)", vals[0x12][0], vals[0x12][1], APPLE_CYAN)
            if 0x60 in caps:
                c_in = _card(col_l, "ŹRÓDŁO WEJŚCIA WIDEO (0x60)")
                _add_choices(c_in, m_idx, 0x60, caps[0x60] or [0x0F, 0x11, 0x12], vals[0x60][0] if 0x60 in vals else None, VCP_INPUT_NAMES, APPLE_BLUE, cols=2)
            if 0x62 in vals or 0x8D in caps:
                c_aud = _card(col_l, "DŹWIĘK MONITORA (0x62 / 0x8D)")
                if 0x62 in vals:
                    _add_vcp_slider(c_aud, m_idx, 0x62, "Głośność monitora", vals[0x62][0], vals[0x62][1], APPLE_BLUE)
                if 0x8D in caps:
                    _add_choices(c_aud, m_idx, 0x8D, [0x02, 0x01], vals[0x8D][0] if 0x8D in vals else None, VCP_MUTE_NAMES, APPLE_RED, cols=2)
            if 0xD6 in caps:
                c_pwr = _card(col_l, "ZASILANIE MONITORA (0xD6)")
                make_apple_btn(
                    c_pwr, "🌙 Uśpij monitor (Standby)",
                    lambda: threading.Thread(target=self.backend.ddc_set_vcp, args=(m_idx, 0xD6, 0x04), daemon=True).start(),
                    press_bg=APPLE_AMBER, font=(UI_FONT_SEMI, 9), padx=10, pady=6,
                ).pack(fill="x", padx=12, pady=(2, 10))

            if 0x14 in caps or any(k in vals for k in (0x16, 0x18, 0x1A)):
                c_col = _card(col_r, "KOLORY I TEMPERATURA BARWOWA")
                if 0x14 in caps:
                    _add_choices(c_col, m_idx, 0x14, caps[0x14] or [0x05, 0x08, 0x0B], vals[0x14][0] if 0x14 in vals else None, VCP_COLOR_NAMES, APPLE_AMBER, cols=3)
                rgb_s = {}
                for code, lbl, col in ((0x16, "Red Gain (0x16)", APPLE_RED), (0x18, "Green Gain (0x18)", APPLE_GREEN), (0x1A, "Blue Gain (0x1A)", APPLE_BLUE)):
                    if code in vals:
                        rgb_s[code] = _add_vcp_slider(c_col, m_idx, code, lbl, vals[code][0], vals[code][1], col)
                if len(rgb_s) == 3:
                    prow = tk.Frame(c_col, bg=APPLE_CARD)
                    prow.pack(fill="x", padx=12, pady=(0, 10))

                    def _rgb(rv, gv, bv):
                        for c_k, v_k in ((0x16, rv), (0x18, gv), (0x1A, bv)):
                            s_w, v_w = rgb_s[c_k]
                            s_w.set(v_k)
                            v_w.set(f"{v_k}%")
                            threading.Thread(target=self.backend.ddc_set_vcp, args=(m_idx, c_k, v_k), daemon=True).start()

                    make_apple_btn(prow, "Normal (50/50/50)", lambda: _rgb(50, 50, 50), padx=8, pady=5, font=(UI_FONT_SEMI, 8)).pack(side="left", expand=True, fill="x", padx=(0, 4))
                    make_apple_btn(prow, "🌙 Nocny ciepły (50/42/28)", lambda: _rgb(50, 42, 28), padx=8, pady=5, font=(UI_FONT_SEMI, 8)).pack(side="left", expand=True, fill="x", padx=(4, 0))

            if 0x15 in caps and caps[0x15]:
                c_m = _card(col_r, "TRYB OBRAZU MONITORA (0x15)")
                _add_choices(c_m, m_idx, 0x15, caps[0x15], vals[0x15][0] if 0x15 in vals else None, VCP_LG_MODES, APPLE_GREEN, cols=3)
            elif 0xDC in caps and caps[0xDC]:
                c_m = _card(col_r, "TRYB OBRAZU (0xDC)")
                _add_choices(c_m, m_idx, 0xDC, caps[0xDC], vals[0xDC][0] if 0xDC in vals else None, VCP_DISP_MODES, APPLE_GREEN, cols=3)

            win.update_idletasks()
            rw, rh = max(780, win.winfo_reqwidth()), win.winfo_reqheight()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            win.geometry(f"{rw}x{rh}+{max(20, (sw - rw) // 2)}+{max(20, (sh - rh) // 2 - 20)}")

        def _load():
            status_var.set("Odczytywanie monitora DDC/CI...")
            threading.Thread(
                target=lambda: win.after(0, lambda m=self.backend.ddc_probe_monitors(): _render(m)) if self._advanced_root else None,
                daemon=True,
            ).start()

        make_apple_btn(hdr, "↻ Odśwież", _load, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8), padx=10, pady=4).pack(side="right")

        def on_close():
            self._advanced_root = None
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda _e: on_close())
        _load()
        win.focus_force()
