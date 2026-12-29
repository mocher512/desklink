"""Single-thread Tkinter UI: Control Center Popup, 4-Tab Settings, Multi-Tab DDC/CI + TV Panel, Notification Banner."""
from __future__ import annotations

import ctypes
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import simpledialog, ttk
import webbrowser
from pathlib import Path
from typing import Callable, Optional

from desklink.ambilight import (
    AMBILIGHT_MODES,
    HyperHDRManager,
    discover_wled_devices,
    find_hyperhdr_binary,
    list_serial_ports,
)
from desklink.backends.base import NotificationRequest, PlatformBackend, SensorProbeItem
from desklink.brightness import BrightnessController
from desklink.config import get_app_dir, load_config, save_config
from desklink.ha_voice import (
    REFRESH_OPTION_LABEL,
    fetch_ha_assist_pipelines,
    list_audio_devices,
)
from desklink.mqtt_agent import MqttAgent
from desklink.philips_tv import JointSpaceClient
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
    AppleSegmented,
    AppleToggle,
    MONO_FONT,
    UI_FONT,
    UI_FONT_SEMI,
    apply_dark_titlebar,
    make_apple_btn,
    make_toggle_row,
)

log = logging.getLogger("desklink.ui")


def _make_vertical_power_btn(
    parent,
    icon_txt: str,
    label_txt: str,
    command: Callable[[], None],
    bg: str,
    fg: str,
    border: str,
    enabled: bool = True,
) -> tk.Frame:
    """Large icon stacked above clear label button for Zasilanie row."""
    box = tk.Frame(parent, bg=bg, highlightthickness=1, highlightbackground=border, cursor="hand2" if enabled else "")
    ico = tk.Label(box, text=icon_txt, fg=fg, bg=bg, font=(UI_FONT, 15))
    ico.pack(pady=(6, 1))
    lbl = tk.Label(box, text=label_txt, fg=fg, bg=bg, font=(UI_FONT_SEMI, 8))
    lbl.pack(pady=(0, 6), padx=3)

    def _set_style(nbg: str, nfg: str, nborder: str, thick: int = 1):
        box.config(bg=nbg, highlightbackground=nborder, highlightthickness=thick)
        ico.config(bg=nbg, fg=nfg)
        lbl.config(bg=nbg, fg=nfg)

    box._set_style = _set_style  # type: ignore[attr-defined]
    if enabled:
        def _click(_e=None):
            command()

        for w in (box, ico, lbl):
            w.bind("<Button-1>", _click)
    return box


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
    # Floating On-Screen Notification Banner
    # ------------------------------------------------------------------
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
    # Control Center Popup (opened by both LPM and RMB when Assist disabled)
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
            self._close_popup()
            return

        root = tk.Toplevel(self._tk_root)
        self._popup_root = root
        hostname = self.mqtt_agent.identity["hostname"]
        root.title(f"DeskLink — {hostname}")
        root.overrideredirect(True)
        root.configure(bg=APPLE_BG)
        root.attributes("-topmost", True)
        root.resizable(False, False)

        outer = tk.Frame(root, bg=APPLE_BG, highlightthickness=1, highlightbackground=APPLE_BORDER)
        outer.pack(fill="both", expand=True)

        def _open_tab(tab_idx: int):
            self._close_popup()
            self.open_settings(tab_index=tab_idx)

        # === 1. HEADER + CLICKABLE MODULE STATUS BAR ===
        hdr = tk.Frame(outer, bg=APPLE_BG)
        hdr.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(hdr, text=hostname, fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 12)).pack(side="left")
        make_apple_btn(hdr, "✕", self._close_popup, bg=APPLE_CARD, fg=APPLE_SUB, hover_bg=APPLE_RED, font=(UI_FONT_SEMI, 9), padx=7, pady=3).pack(side="right", padx=(4, 0))
        make_apple_btn(hdr, "⚙ Ustawienia", lambda: _open_tab(0), bg=APPLE_CARD, font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="right")

        mod_bar = tk.Frame(outer, bg=APPLE_BG)
        mod_bar.pack(fill="x", padx=14, pady=(0, 8))

        def _make_mpill(text: str, tab_idx: int) -> tk.Label:
            lbl = tk.Label(mod_bar, text=text, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8), padx=6, pady=2, cursor="hand2")
            lbl.pack(side="left", padx=(0, 4))
            lbl.bind("<Button-1>", lambda _e, ti=tab_idx: _open_tab(ti))
            return lbl

        mp_ha = _make_mpill("● HA", 0)
        mp_wled = _make_mpill("● WLED", 2)
        mp_arylic = _make_mpill("● Arylic", 3)
        mp_tv = _make_mpill("● TV", 2)
        mp_tp = _make_mpill("● Touchpad", 0)

        def _style_pill(lbl: tk.Label, enabled: bool, ok: bool, txt: str, err_col: str = APPLE_AMBER):
            if not enabled:
                lbl.config(text=f"○ {txt}", fg="#6E6E73", bg="#1A1A1E")
            elif ok:
                lbl.config(text=f"● {txt}", fg=APPLE_GREEN, bg="#192B1E")
            else:
                lbl.config(text=f"● {txt}", fg=err_col, bg="#332318")

        def make_card(title: str, right_btn_text: Optional[str] = None, right_cmd: Optional[Callable[[], None]] = None):
            c = tk.Frame(outer, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            c.pack(fill="x", padx=14, pady=(0, 7))
            ch = tk.Frame(c, bg=APPLE_CARD)
            ch.pack(fill="x", padx=10, pady=(7, 3))
            tk.Label(ch, text=title, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(side="left")
            if right_btn_text and right_cmd:
                make_apple_btn(ch, right_btn_text, right_cmd, bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=6, pady=1).pack(side="right")
            return c

        timers: dict[str, str] = {}
        last_edit: dict[str, float] = {"all": 0.0, "vol": 0.0, "tv": 0.0, "ambi_bri": 0.0}

        def add_slider(card, key: str, label_widget_parent, init_val: int, accent: str, on_commit):
            row = tk.Frame(card, bg=APPLE_CARD)
            row.pack(fill="x", padx=10, pady=(2, 5))
            top = tk.Frame(row, bg=APPLE_CARD)
            top.pack(fill="x", pady=(0, 2))
            left_box = tk.Frame(top, bg=APPLE_CARD)
            left_box.pack(side="left")
            if isinstance(label_widget_parent, str):
                tk.Label(left_box, text=label_widget_parent, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
            val_var = tk.StringVar(master=root, value=f"{init_val}%")
            tk.Label(top, textvariable=val_var, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="right")

            def _chg(iv):
                val_var.set(f"{iv}%")
                last_edit[key] = time.monotonic()
                if key in timers:
                    root.after_cancel(timers[key])
                timers[key] = root.after(70, lambda v=iv: threading.Thread(target=on_commit, args=(v,), daemon=True).start())

            sld = ApplePillSlider(row, value=init_val, accent=accent, bg=APPLE_CARD, height=19, on_change=_chg)
            sld.pack(fill="x")
            return sld, val_var, left_box

        # === 2. SYSTEM I TELEMETRIA (clickable -> Tab 1 Czujniki) ===
        tel_card = make_card("SYSTEM I TELEMETRIA", "⚙ Czujniki ›", lambda: _open_tab(1))
        chip_grid = tk.Frame(tel_card, bg=APPLE_CARD)
        chip_grid.pack(fill="x", padx=10, pady=(0, 8))

        chip_defs = [
            ("cpu", APPLE_BLUE), ("ram", APPLE_CYAN), ("gpu", APPLE_GREEN),
            ("ssd", APPLE_AMBER), ("net", APPLE_CYAN), ("wifi", APPLE_TEXT),
            ("pwr", "#FFD60A"), ("fan", APPLE_PURPLE), ("bat", APPLE_GREEN),
        ]
        chip_vars: dict[str, tk.StringVar] = {}
        chip_lbls: dict[str, tk.Label] = {}
        for cid, col_fg in chip_defs:
            v = tk.StringVar(master=root, value="")
            l = tk.Label(chip_grid, textvariable=v, fg=col_fg, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 8), padx=6, pady=3)
            chip_vars[cid] = v
            chip_lbls[cid] = l

        def _update_chips():
            ui_s = self.cfg.get("ui_sensors") or self.cfg.get("enabled_sensors") or {}
            active: list[str] = []
            if ui_s.get("cpu", True):
                ct = self.state.get("cpu_temp")
                cf = self.state.get("cpu_freq")
                parts = [f"⚙ {self.state['cpu']:.0f}%"]
                if ct is not None and ui_s.get("cpu_temp", False):
                    parts.append(f"{ct:.0f}°C")
                elif cf is not None and ui_s.get("cpu_freq", False):
                    parts.append(f"{cf:.1f}G")
                chip_vars["cpu"].set(" · ".join(parts))
                active.append("cpu")
            if ui_s.get("ram", True):
                chip_vars["ram"].set(f"▦ RAM {self.state['ram']:.0f}%")
                active.append("ram")
            if ui_s.get("gpu", True):
                gt = self.state.get("gpu_temp")
                gv = self.state.get("gpu_vram")
                if gt is not None and ui_s.get("gpu_temp", False):
                    chip_vars["gpu"].set(f"▣ {self.state['gpu']:.0f}% · {gt:.0f}°C")
                elif gv is not None and ui_s.get("gpu_vram", False):
                    chip_vars["gpu"].set(f"▣ {self.state['gpu']:.0f}% · V{gv:.0f}%")
                else:
                    chip_vars["gpu"].set(f"▣ GPU {self.state['gpu']:.0f}%")
                active.append("gpu")
            st = self.state.get("disk_temp")
            ds = self.state.get("disk_speed")
            if (st is not None and ui_s.get("disk_temp", False)) or (ds is not None and ui_s.get("disk_speed", False)):
                p = []
                if st is not None and ui_s.get("disk_temp", False):
                    p.append(f"{st:.0f}°C")
                if ds is not None and ui_s.get("disk_speed", False):
                    p.append(f"{ds:.0f}MB/s")
                chip_vars["ssd"].set("⛁ " + " · ".join(p))
                active.append("ssd")
            nd = self.state.get("net_down")
            nu = self.state.get("net_up")
            if (nd is not None or nu is not None) and (ui_s.get("net_down", False) or ui_s.get("net_up", False)):
                chip_vars["net"].set(f"⬇{nd or 0:.1f} ⬆{nu or 0:.1f} MB/s")
                active.append("net")
            ws = self.state.get("wifi_speed")
            if ws is not None and ws > 0 and ui_s.get("wifi_speed", False):
                chip_vars["wifi"].set(f"📶 {int(ws)} Mbps")
                active.append("wifi")
            pw = self.state.get("power_w") if self.state.get("power_w") is not None else self.state.get("cpu_power")
            if pw is not None and (ui_s.get("power_w", False) or ui_s.get("cpu_power", False)):
                chip_vars["pwr"].set(f"⚡ {pw:.1f} W")
                active.append("pwr")
            fn = self.state.get("fan_rpm")
            if fn is not None and ui_s.get("fan_rpm", False):
                chip_vars["fan"].set(f"✦ {int(fn)} RPM")
                active.append("fan")
            bt = self.state.get("battery")
            if bt is not None and ui_s.get("battery", False):
                chip_vars["bat"].set(f"🔋 {int(bt)}%")
                active.append("bat")

            for cid, lbl in chip_lbls.items():
                if cid not in active:
                    lbl.grid_forget()
            for idx_c, cid in enumerate(active):
                r, c = divmod(idx_c, 3)
                chip_lbls[cid].grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 4, 0))
                chip_grid.columnconfigure(c, weight=1)

        _update_chips()

        # === 3. PODŚWIETLENIE WLED / AMBILIGHT (nad ramką jasności!) ===
        ambi_mode_btns: dict[str, tk.Label] = {}
        wled_power_var = tk.BooleanVar(master=root, value=bool(self.state["ambilight_on"]))
        wled_presets_box = None
        if self.ambilight.enabled:
            ambi_card = tk.Frame(outer, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            ambi_card.pack(fill="x", padx=12, pady=(0, 6))
            ahdr = tk.Frame(ambi_card, bg=APPLE_CARD)
            ahdr.pack(fill="x", padx=10, pady=(6, 4))
            tk.Label(ahdr, text="💡 WLED / AMBILIGHT", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9, "bold")).pack(side="left")
            AppleToggle(
                ahdr,
                variable=wled_power_var,
                command=lambda on: threading.Thread(target=self.ambilight.set_enabled_state, args=(bool(on),), daemon=True).start(),
                bg=APPLE_CARD,
                width=36,
                height=18,
            ).pack(side="right", padx=(6, 0))
            make_apple_btn(
                ahdr, "↻",
                lambda: threading.Thread(target=self.ambilight.restart, daemon=True).start(),
                bg=APPLE_ELEV, fg=APPLE_AMBER, padx=6, pady=1, font=(UI_FONT_SEMI, 8),
            ).pack(side="right", padx=(4, 0))
            make_apple_btn(
                ahdr, f"WebUI :{self.ambilight.port}",
                lambda: webbrowser.open(f"http://127.0.0.1:{self.ambilight.port}"),
                bg=APPLE_ELEV, fg=APPLE_CYAN, padx=6, pady=1, font=(UI_FONT_SEMI, 8),
            ).pack(side="right")

            short_labels = {
                "Ekran (Ambilight)": "🖥 Ambilight", "Tęcza": "🌈 Tęcza", "Świeczka": "🕯 Świeczka",
                "Ciepły biały": "☀ Ciepły", "Neutralny biały": "💡 Biały", "Błękit": "🔵 Błękit",
                "Fiolet": "🟣 Fiolet", "Czerwony": "🔴 Czerw.", "Zielony": "🟢 Zielony",
            }
            pgrid = tk.Frame(ambi_card, bg=APPLE_CARD)
            pgrid.pack(fill="x", padx=10, pady=(0, 7))
            wled_presets_box = pgrid
            for idx_m, m_name in enumerate(AMBILIGHT_MODES):
                r, c = divmod(idx_m, 3)
                b = make_apple_btn(
                    pgrid, short_labels.get(m_name, m_name),
                    lambda mn=m_name: threading.Thread(target=self.ambilight.set_mode, args=(mn,), daemon=True).start(),
                    bg=APPLE_ELEV, press_bg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=4, pady=3,
                )
                b.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 3, 0))
                pgrid.columnconfigure(c, weight=1)
                ambi_mode_btns[m_name] = b

        # === 4. JASNOŚĆ — WSPÓLNA RAMKA SYNCHRONIZACJI (zielona=Auto HA, niebieska=Ręczny) + ODPIĘTE POZA RAMKĄ ===
        has_tv = bool(self.tv_ctrl and self.tv_ctrl.has_tv) or bool((self.cfg.get("tv_mqtt_prefix") or "").strip())
        tv_label = str(self.cfg.get("tv_name") or "Telewizor").strip()
        tv_only = has_tv and not self.state["has_laptop"] and not self.state["has_ext"]
        mons = self.backend.list_monitors()
        smap = self.cfg.setdefault("monitor_sync_map", {})

        bri_outer = tk.Frame(outer, bg=APPLE_BG)
        bri_outer.pack(fill="x", padx=12, pady=(0, 6))

        # Top pills row sitting directly on the frame's top border: [● Auto-jasność HA] ... [⚙ Mnożniki ›]
        pill_bar = tk.Frame(bri_outer, bg=APPLE_BG)
        pill_bar.pack(fill="x", pady=(0, 0))
        auto_pill = make_apple_btn(
            pill_bar, "● Auto-jasność HA · WŁ",
            lambda: threading.Thread(target=self.brightness.set_auto_brightness, args=(not self.state["auto_brightness"], False), daemon=True).start(),
            bg="#0D331B", hover_bg="#144927", fg="#86EFAC", font=(UI_FONT_SEMI, 8, "bold"), padx=10, pady=3,
        )
        auto_pill.pack(side="left", padx=(6, 0))
        mul_pill = make_apple_btn(
            pill_bar, "⚙ Mnożniki ›", lambda: _open_tab(2),
            bg="#1B2838", hover_bg="#24364C", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8, "bold"), padx=10, pady=3,
        )
        mul_pill.pack(side="right", padx=(0, 6))

        # Colored sync frame (green when Auto=ON, blue when Manual=OFF)
        sync_frame = tk.Frame(bri_outer, bg=APPLE_CARD, highlightthickness=2, highlightbackground=APPLE_GREEN)
        sync_frame.pack(fill="x")

        s_all = l_all = None
        shared_title_var = tk.StringVar(master=root, value="☀ Wspólna jasność")
        _reposition_cb = {"fn": None}

        def _commit_shared_bri(v):
            if tv_only:
                if self.tv_ctrl:
                    self.tv_ctrl.set_effective_brightness(v)
                else:
                    self.mqtt_agent.set_tv_contrast(v)
            else:
                self.brightness.set_brightness_smooth(v)

        init_shared = (
            (self.state["tv_contrast"] if bool(self.cfg.get("tv_use_contrast_as_brightness", True)) else self.state["tv_brightness"])
            if tv_only else self.state["bri_all"]
        )
        s_all, l_all, all_lbox = add_slider(sync_frame, "all", None, init_shared, APPLE_GREEN, _commit_shared_bri)
        tk.Label(all_lbox, textvariable=shared_title_var, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="left")

        prow = tk.Frame(sync_frame, bg=APPLE_CARD)
        prow.pack(fill="x", padx=10, pady=(0, 6))
        for idx_p, p in enumerate((20, 50, 80, 100)):
            def _do_preset(val=p):
                last_edit["all"] = time.monotonic()
                s_all.set(val)
                l_all.set(f"{val}%")
                threading.Thread(target=_commit_shared_bri, args=(val,), daemon=True).start()

            make_apple_btn(prow, f"{p}%", _do_preset, bg=APPLE_ELEV, press_bg=APPLE_BLUE, font=(UI_FONT_SEMI, 8), padx=4, pady=2).pack(
                side="left", expand=True, fill="x", padx=(0 if idx_p == 0 else 4, 0)
            )

        # Linked device chips inside the sync frame (no individual sliders!)
        linked_box = tk.Frame(sync_frame, bg=APPLE_CARD)
        linked_box.pack(fill="x", padx=10, pady=(0, 7))

        # Unlinked devices container OUTSIDE the sync frame (always expanded with own sliders!)
        unlinked_box = tk.Frame(bri_outer, bg=APPLE_BG)
        unlinked_box.pack(fill="x", pady=(5, 0))

        unlinked_sliders: dict[str, tuple[ApplePillSlider, tk.StringVar]] = {}

        def _set_dev_sync(dev_kind: str, dev_key: str, synced: bool):
            disk = load_config(self._config_path)
            if dev_kind == "wled":
                self.ambilight.set_sync_brightness(synced)
                disk["ambilight_sync_brightness"] = synced
            elif dev_kind == "mon":
                smap[dev_key] = synced
                self.cfg["monitor_sync_map"] = dict(smap)
                disk["monitor_sync_map"] = dict(smap)
            elif dev_kind == "tv":
                self.cfg["tv_sync_with_screens"] = synced
                disk["tv_sync_with_screens"] = synced
            save_config(disk, self._config_path)
            _rebuild_sync_groups()
            if _reposition_cb["fn"] is not None:
                root.after(20, _reposition_cb["fn"])

        def _rebuild_sync_groups():
            for w in linked_box.winfo_children():
                w.destroy()
            for w in unlinked_box.winfo_children():
                w.destroy()
            unlinked_sliders.clear()

            # Build unified device list: WLED first (default), then monitors, then TV
            devs: list[dict] = []
            if self.ambilight.enabled:
                mul = float(self.cfg.get("wled_bri_multiplier", 1.0) or 1.0)
                devs.append({
                    "kind": "wled", "key": "wled", "label": f"💡 WLED (×{mul:.1f})",
                    "short": "WLED", "synced": bool(self.state.get("ambilight_sync_brightness", True)),
                    "val": int(self.state["ambilight_brightness"]), "accent": APPLE_CYAN, "extra": None,
                })
            for m in mons:
                mvals = self.state.get("monitor_values") or {}
                mv = int(mvals.get(m.name, self.state["bri_laptop"] if m.is_internal else self.state["bri_ext"]))
                devs.append({
                    "kind": "mon", "key": m.name,
                    "label": ("💻 Ekran laptopa" if m.is_internal else f"🖥 {m.name}"),
                    "short": ("Laptop" if m.is_internal else m.name[:14]),
                    "synced": bool(smap.get(m.name, True)),
                    "val": mv, "accent": APPLE_AMBER,
                    "extra": (None if m.is_internal else ("DDC/CI", lambda mn=m.name: (self._close_popup(), self.open_advanced(mn)))),
                })
            if has_tv:
                use_con = bool(self.cfg.get("tv_use_contrast_as_brightness", True))
                tvv = int(self.state["tv_contrast"] if use_con else self.state["tv_brightness"])
                devs.append({
                    "kind": "tv", "key": "tv", "label": f"📺 {tv_label}", "short": tv_label[:12],
                    "synced": bool(self.cfg.get("tv_sync_with_screens", tv_only)),
                    "val": tvv, "accent": APPLE_CYAN,
                    "extra": (("TV", lambda tn=tv_label: (self._close_popup(), self.open_advanced(tn))) if (self.tv_ctrl and self.tv_ctrl.enabled) else None),
                })

            synced_devs = [d for d in devs if d["synced"]]
            unlinked_devs = [d for d in devs if not d["synced"]]

            if synced_devs:
                shared_title_var.set("☀ Wspólna jasność (" + " + ".join(d["short"] for d in synced_devs) + ")")
            else:
                shared_title_var.set("☀ Brak spiętych urządzeń")

            # Render linked chips inside sync_frame
            for d in synced_devs:
                chip = tk.Frame(linked_box, bg="#161C26", highlightthickness=1, highlightbackground="#293548")
                chip.pack(fill="x", pady=2)
                tk.Label(chip, text=f"🔗 {d['label']}", fg=APPLE_TEXT, bg="#161C26", font=(UI_FONT_SEMI, 8)).pack(side="left", padx=(7, 4), pady=3)
                make_apple_btn(
                    chip, "Odepnij",
                    lambda dk=d["kind"], key=d["key"]: _set_dev_sync(dk, key, False),
                    bg="#252A34", hover_bg="#5E2326", fg=APPLE_SUB, font=(UI_FONT_SEMI, 7), padx=6, pady=1,
                ).pack(side="right", padx=(4, 5), pady=2)
                if d["extra"]:
                    ext_lbl, ext_cb = d["extra"]
                    make_apple_btn(
                        chip, ext_lbl, ext_cb,
                        bg="#223244", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1,
                    ).pack(side="right", padx=2, pady=2)

            # Render unlinked devices OUTSIDE sync_frame, expanded with own dedicated slider!
            for d in unlinked_devs:
                ucard = tk.Frame(unlinked_box, bg=APPLE_CARD, highlightthickness=1, highlightbackground="#3A4254")
                ucard.pack(fill="x", pady=(0, 4))
                ukey = f"un:{d['kind']}:{d['key']}"
                last_edit[ukey] = 0.0

                def _commit_unlinked(v, dk=d["kind"], key=d["key"]):
                    if dk == "wled":
                        self.ambilight.set_brightness(v)
                    elif dk == "mon":
                        self.brightness.set_brightness_target(key, v)
                    elif dk == "tv":
                        if self.tv_ctrl:
                            self.tv_ctrl.set_effective_brightness(v)
                        else:
                            self.mqtt_agent.set_tv_contrast(v)

                usld, uvar, ulbox = add_slider(ucard, ukey, None, d["val"], d["accent"], _commit_unlinked)
                unlinked_sliders[ukey] = (usld, uvar)
                tk.Label(ulbox, text=d["label"], fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(side="left")
                make_apple_btn(
                    ulbox, "🔗 Podepnij",
                    lambda dk=d["kind"], key=d["key"]: _set_dev_sync(dk, key, True),
                    bg="#132B45", hover_bg=APPLE_BLUE, fg="#93C5FD", font=(UI_FONT_SEMI, 7), padx=6, pady=1,
                ).pack(side="left", padx=(6, 0))
                if d["extra"]:
                    ext_lbl, ext_cb = d["extra"]
                    make_apple_btn(
                        ulbox, ext_lbl, ext_cb,
                        bg="#223244", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1,
                    ).pack(side="left", padx=(4, 0))

        _rebuild_sync_groups()

        # === 5. DŹWIĘK I MEDIA (przeniesione na dół, blisko kursora!) ===
        arylic_on = bool(self.arylic and self.arylic.enabled)
        aud_card = make_card(
            "DŹWIĘK I MEDIA",
            "🔊 Arylic 1:1 ›" if arylic_on else None,
            (lambda: _open_tab(3)) if arylic_on else None,
        )

        def _commit_vol(v):
            if arylic_on and self.arylic is not None:
                self.arylic.set_volume(v)
            else:
                self.mqtt_agent._handle_command("volume", str(v))

        s_vol, l_vol, _ = add_slider(aud_card, "vol", "🔊 Głośność", self.state["volume"], APPLE_BLUE, _commit_vol)
        medrow = tk.Frame(aud_card, bg=APPLE_CARD)
        medrow.pack(fill="x", padx=10, pady=(2, 8))
        for idx_m, (txt, cmd) in enumerate([("⏮", "prev"), ("⏯  Play / Pauza", "play_pause"), ("⏭", "next"), ("🔇", "mute_toggle")]):
            def _do_med(c=cmd):
                if c == "mute_toggle":
                    if arylic_on and self.arylic is not None:
                        self.arylic.set_mute(not self.state["muted"])
                    else:
                        self.mqtt_agent._handle_command("mute", "OFF" if self.state["muted"] else "ON")
                else:
                    self.backend.send_media_key(c)

            make_apple_btn(medrow, txt, lambda f=_do_med: threading.Thread(target=f, daemon=True).start(), padx=8, pady=4).pack(
                side="left", expand=(idx_m == 1), fill="x", padx=(0 if idx_m == 0 else 4, 0)
            )

        # === 6. SZYBKIE AKCJE HA: ASYSTENT GŁOSOWY + WYCISZENIE POWIADOMIEŃ ===
        def _toggle_notif_mute():
            nxt = not bool(self.state.get("notifications_muted", False))
            self.state["notifications_muted"] = nxt
            self.cfg["notifications_muted"] = nxt
            disk = load_config(self._config_path)
            disk["notifications_muted"] = nxt
            save_config(disk, self._config_path)
            self.mqtt_agent.publish_state("notifications_muted", "ON" if nxt else "OFF", True)
            self.mqtt_agent._on_ui_refresh()

        quick_row = tk.Frame(outer, bg=APPLE_BG)
        quick_row.pack(fill="x", padx=12, pady=(0, 6))

        def _trigger_voice_btn():
            if self.voice and self.voice.assist_enabled:
                threading.Thread(target=self.voice.trigger_assist_listen, daemon=True).start()
            else:
                self._close_popup()
                self.open_settings(0)

        assist_quick_btn = make_apple_btn(
            quick_row, "🎙 Wywołaj Asystenta HA", _trigger_voice_btn,
            bg="#1E2F3B", hover_bg="#263D4E", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=8, pady=6,
        )
        assist_quick_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))

        mute_quick_btn = make_apple_btn(
            quick_row, "🔔 Powiadomienia: WŁ", _toggle_notif_mute,
            bg=APPLE_CARD, hover_bg=APPLE_ELEV, fg=APPLE_GREEN, font=(UI_FONT_SEMI, 8), padx=8, pady=6,
        )
        mute_quick_btn.pack(side="left", expand=True, fill="x", padx=(4, 0))

        # === 7. ZASILANIE (LARGE ICONS STACKED ABOVE CLEAR LABELS!) ===
        pwr_card = make_card("ZASILANIE")
        prow_p = tk.Frame(pwr_card, bg=APPLE_CARD)
        prow_p.pack(fill="x", padx=10, pady=(0, 9))
        can_hib = self.backend.can_hibernate()

        awake_btn = _make_vertical_power_btn(
            prow_p, "☕", "Nie usypiaj",
            lambda: threading.Thread(target=self.mqtt_agent.set_keep_awake, args=(not self.state["keep_awake"],), daemon=True).start(),
            bg=APPLE_ELEV, fg=APPLE_SUB, border=APPLE_BORDER, enabled=True,
        )
        awake_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))

        for ico_t, lbl_t, cmd, bg_c, fg_c, brd_c, en in [
            ("🌙", "Wygaś", "screen_off", "#232734", "#9EC5FF", "#36415C", True),
            ("🔒", "Blokuj", "lock", "#2B2536", "#D4B8FF", "#463A5C", True),
            ("💤", "Uśpij", "sleep", "#33291B", "#FFD080", "#5C4624", True),
            ("❄", "Hibernuj", "hibernate", "#362124" if can_hib else "#19191C", "#FF8E88" if can_hib else "#55555A", "#5E3136" if can_hib else "#26262A", can_hib),
        ]:
            b = _make_vertical_power_btn(
                prow_p, ico_t, lbl_t,
                lambda c=cmd: threading.Thread(target=self.mqtt_agent._handle_command, args=(c, "PRESS"), daemon=True).start(),
                bg=bg_c, fg=fg_c, border=brd_c, enabled=en,
            )
            b.pack(side="left", expand=True, fill="x", padx=(0, 4 if cmd != "hibernate" else 0))

        def _sync_tiles():
            ha_en = bool(self.cfg.get("ha_enabled", True))
            _style_pill(mp_ha, ha_en, self.state["mqtt_connected"], "HA", err_col=APPLE_RED)
            _style_pill(mp_wled, self.ambilight.enabled, bool(self.state.get("wled_ok", False)), "WLED")
            _style_pill(mp_arylic, arylic_on, bool(self.state.get("arylic_ok", False)), "Arylic")
            _style_pill(mp_tv, bool(self.tv_ctrl and self.tv_ctrl.enabled), bool(self.state.get("tv_ok", False)), "TV")
            _style_pill(mp_tp, bool(self.cfg.get("remote_input", True)), True, f"Touchpad :{self.cfg.get('remote_port', 8765)}")

            # Sync frame color: GREEN when Auto HA = ON, BLUE when Manual
            auto_on = bool(self.state["auto_brightness"])
            sync_frame.config(highlightbackground=APPLE_GREEN if auto_on else APPLE_BLUE)
            if s_all is not None:
                s_all.set_accent(APPLE_GREEN if auto_on else APPLE_BLUE)
            if auto_on:
                auto_pill.config(text="● Auto-jasność HA · WŁ")
                auto_pill._set_colors("#0D331B", "#144927", APPLE_PRESS, "#86EFAC")
            else:
                auto_pill.config(text="● Tryb ręczny (Auto WYŁ)")
                auto_pill._set_colors("#0F2744", "#183960", APPLE_PRESS, "#93C5FD")

            if self.ambilight.enabled:
                if bool(wled_power_var.get()) != bool(self.state["ambilight_on"]):
                    wled_power_var.set(bool(self.state["ambilight_on"]))
                cur_mode = self.state.get("ambilight_mode", "Ekran (Ambilight)")
                for m_name, btn in ambi_mode_btns.items():
                    if m_name == cur_mode and self.state["ambilight_on"]:
                        acc = APPLE_CYAN if m_name == "Ekran (Ambilight)" else APPLE_AMBER
                        btn._set_colors(acc, acc, APPLE_PRESS, "#FFFFFF")
                    else:
                        btn._set_colors(APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_TEXT)

            if self.state["keep_awake"]:
                awake_btn._set_style("#142D4C", "#70D6FF", APPLE_BLUE, thick=2)
            else:
                awake_btn._set_style(APPLE_ELEV, APPLE_SUB, APPLE_BORDER, thick=1)

            if self.state.get("voice_listening", False):
                assist_quick_btn.config(text="🎙 Słucham (HA Assist)...")
                assist_quick_btn._set_colors(APPLE_CYAN, APPLE_CYAN, APPLE_PRESS, "#000000")
            elif self.voice and self.voice.assist_enabled:
                assist_quick_btn.config(text="🎙 Wywołaj Asystenta HA")
                assist_quick_btn._set_colors("#16324A", "#1E4260", APPLE_PRESS, APPLE_CYAN)
            else:
                assist_quick_btn.config(text="🎙 Skonfiguruj Asystenta HA")
                assist_quick_btn._set_colors(APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_SUB)

            if self.state.get("notifications_muted", False):
                mute_quick_btn.config(text="🔕 Powiadomienia: WYCISZONE")
                mute_quick_btn._set_colors("#3A1D1D", "#4D2525", APPLE_PRESS, APPLE_RED)
            else:
                mute_quick_btn.config(text="🔔 Powiadomienia: WŁ")
                mute_quick_btn._set_colors(APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_GREEN)

        _sync_tiles()

        def _refresh():
            if self._popup_root is None:
                return
            try:
                _update_chips()
                _sync_tiles()
                now = time.monotonic()
                if (now - last_edit["vol"]) > 1.2:
                    s_vol.set(self.state["volume"])
                    l_vol.set(f"{self.state['volume']}%")
                if s_all is not None and (now - last_edit["all"]) > 1.2:
                    cur_v = (
                        (self.state["tv_contrast"] if bool(self.cfg.get("tv_use_contrast_as_brightness", True)) else self.state["tv_brightness"])
                        if tv_only else self.state["bri_all"]
                    )
                    s_all.set(cur_v)
                    l_all.set(f"{cur_v}%")
                mvals = self.state.get("monitor_values") or {}
                for ukey, (usld, uvar) in unlinked_sliders.items():
                    if (now - last_edit.get(ukey, 0.0)) > 1.2:
                        _, dk, key = ukey.split(":", 2)
                        if dk == "wled":
                            v = int(self.state["ambilight_brightness"])
                        elif dk == "tv":
                            v = int(self.state["tv_contrast"] if bool(self.cfg.get("tv_use_contrast_as_brightness", True)) else self.state["tv_brightness"])
                        else:
                            v = mvals.get(key)
                        if v is not None:
                            usld.set(v)
                            uvar.set(f"{v}%")
                root.after(650, _refresh)
            except Exception:
                pass

        root.after(650, _refresh)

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
            if sys.platform == "win32":
                return
            if self._settings_root is not None or self._advanced_root is not None:
                return
            _cancel_leave()
            leave_timer["id"] = root.after(1200, on_close)

        root.protocol("WM_DELETE_WINDOW", on_close)
        root.bind("<Escape>", lambda _e: on_close())
        root.bind("<FocusOut>", _on_focus_out)
        root.bind("<Deactivate>", lambda _e: _on_focus_out())
        root.bind("<Enter>", _cancel_leave)
        root.bind("<Leave>", _schedule_leave)
        root.update_idletasks()
        pw = max(388, root.winfo_reqwidth())
        ph = root.winfo_reqheight()
        if sys.platform == "win32":
            from ctypes import wintypes as wt
            from desklink.ui.tray import get_tray_hover_x

            class MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wt.DWORD),
                    ("rcMonitor", wt.RECT),
                    ("rcWork", wt.RECT),
                    ("dwFlags", wt.DWORD),
                ]

            pt = wt.POINT()
            has_pt = bool(ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)))
            hx = get_tray_hover_x()
            if has_pt:
                hmon = ctypes.windll.user32.MonitorFromPoint(pt, 2)
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                if hmon and ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    w_left, w_top, w_right, w_bottom = mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom
                else:
                    w_left, w_top = 0, 0
                    w_right, w_bottom = root.winfo_screenwidth(), root.winfo_screenheight() - 48
            else:
                w_left, w_top = 0, 0
                w_right, w_bottom = root.winfo_screenwidth(), root.winfo_screenheight() - 48
            cx = hx if hx is not None else (pt.x if has_pt else (w_right - pw // 2))
            px = max(w_left + 10, min(w_right - pw - 10, cx - pw // 2))
            py = max(w_top + 10, min(w_bottom - ph - 10, w_bottom - ph - 10))
            root.geometry(f"{pw}x{ph}+{px}+{py}")
        else:
            # Linux multi-monitor aware positioning: anchor to the EXACT monitor where the tray icon was clicked!
            mon_x, mon_y = 0, 0
            mon_w, mon_h = root.winfo_screenwidth(), root.winfo_screenheight()
            click_pt = None
            try:
                from desklink.ui.linux_sni import get_last_sni_click
                click_pt = get_last_sni_click()
            except Exception:
                pass
            if click_pt is None and not os.environ.get("WAYLAND_DISPLAY"):
                try:
                    cx0, cy0 = root.winfo_pointerxy()
                    if cx0 > 0 or cy0 > 0:
                        click_pt = (cx0, cy0)
                except Exception:
                    pass
            try:
                xr = shutil.which("xrandr")
                mons_by_name: dict[str, tuple[int, int, int, int]] = {}
                mons_geo: list[tuple[str, int, int, int, int, bool]] = []
                if xr:
                    out = subprocess.run([xr, "--listmonitors"], capture_output=True, text=True, timeout=1.5, check=False).stdout
                    for line in out.splitlines():
                        m = re.search(r"(\d+)/\d+x(\d+)/\d+\+(-?\d+)\+(-?\d+)\s+(\S+)", line)
                        if m:
                            mw, mh, mx, my, mname = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(5)
                            is_prim = "*" in line.split()[1] if len(line.split()) > 1 else False
                            mons_by_name[mname] = (mx, my, mw, mh)
                            mons_geo.append((mname, mx, my, mw, mh, is_prim))

                chosen = None
                # 1. On KDE Wayland, D-Bus Activate(x,y) is in kscreen logical coords -> map output name to xrandr coords!
                if click_pt is not None and mons_by_name and shutil.which("kscreen-doctor"):
                    cx, cy = click_pt
                    ks_out = subprocess.run(
                        ["kscreen-doctor", "-o"], capture_output=True, text=True, timeout=1.5, check=False
                    ).stdout
                    ks_clean = re.sub(r"\x1b\[[0-9;]*[mK]", "", ks_out)
                    cur_out = None
                    for line in ks_clean.splitlines():
                        mo = re.match(r"Output:\s+\d+\s+(\S+)", line.strip())
                        if mo:
                            cur_out = mo.group(1)
                        elif cur_out:
                            mg = re.search(r"Geometry:\s*(-?\d+),(-?\d+)\s+(\d+)x(\d+)", line)
                            if mg:
                                gx, gy, gw, gh = int(mg.group(1)), int(mg.group(2)), int(mg.group(3)), int(mg.group(4))
                                if gx <= cx < gx + gw and gy <= cy < gy + gh and cur_out in mons_by_name:
                                    chosen = mons_by_name[cur_out]
                                    break
                # 2. Direct coordinate match in xrandr (X11 or unscaled Wayland)
                if chosen is None and click_pt is not None:
                    cx, cy = click_pt
                    for _mname, mx, my, mw, mh, _is_prim in mons_geo:
                        if mx <= cx < mx + mw and my <= cy < my + mh:
                            chosen = (mx, my, mw, mh)
                            break
                # 3. Fallback to primary (*) monitor
                if chosen is None:
                    for _mname, mx, my, mw, mh, is_prim in mons_geo:
                        if is_prim:
                            chosen = (mx, my, mw, mh)
                            break
                if chosen is None and mons_geo:
                    chosen = mons_geo[0][1:5]
                if chosen is not None:
                    mon_x, mon_y, mon_w, mon_h = chosen
            except Exception:
                pass
            px = max(mon_x + 12, min(mon_x + mon_w - pw - 14, mon_x + mon_w - pw - 16))
            py = max(mon_y + 12, min(mon_y + mon_h - ph - 54, mon_y + mon_h - ph - 54))
            root.geometry(f"{pw}x{ph}+{px}+{py}")

        def _reposition_popup():
            if self._popup_root is not root:
                return
            root.update_idletasks()
            npw = max(388, root.winfo_reqwidth())
            nph = root.winfo_reqheight()
            if sys.platform != "win32":
                npx = max(mon_x + 12, min(mon_x + mon_w - npw - 14, mon_x + mon_w - npw - 16))
                npy = max(mon_y + 12, min(mon_y + mon_h - nph - 54, mon_y + mon_h - nph - 54))
                root.geometry(f"{npw}x{nph}+{npx}+{npy}")
            else:
                root.geometry(f"{npw}x{nph}")

        _reposition_cb["fn"] = _reposition_popup
        root.after(30, root.focus_force)

    # ------------------------------------------------------------------
    # 4-Tab Settings Window: Ogólne i HA | Czujniki | Oświetlenie i ekrany | Dźwięki i powiadomienia
    # ------------------------------------------------------------------
    def _show_settings(self, initial_tab: int = 0) -> None:
        if self._tk_root is None:
            return
        if self._settings_root is not None:
            try:
                self._settings_root.lift()
                self._settings_root.focus_force()
                sel_fn = getattr(self._settings_root, "_select_tab_fn", None)
                if callable(sel_fn):
                    sel_fn(initial_tab)
                return
            except Exception:
                self._settings_root = None

        cfg = load_config(self._config_path)
        win = tk.Toplevel(self._tk_root)
        self._settings_root = win
        win.title("DeskLink — Ustawienia")
        win.configure(bg=APPLE_BG)
        win.attributes("-topmost", True)
        win.resizable(True, True)
        apply_dark_titlebar(win)

        f_body = 11 if sys.platform != "win32" else 10
        f_small = f_body - 1
        style = ttk.Style(win)
        style.theme_use("clam")
        style.configure(
            "TCombobox",
            fieldbackground=APPLE_ELEV,
            background=APPLE_ELEV,
            foreground=APPLE_TEXT,
            arrowcolor=APPLE_TEXT,
            bordercolor=APPLE_BORDER,
            lightcolor=APPLE_ELEV,
            darkcolor=APPLE_ELEV,
            selectbackground=APPLE_BLUE,
            selectforeground="#FFFFFF",
            padding=6,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", APPLE_ELEV), ("active", APPLE_ELEV)],
            foreground=[("readonly", APPLE_TEXT)],
        )
        style.configure(
            "DL.Vertical.TScrollbar",
            troughcolor=APPLE_BG,
            background=APPLE_ELEV,
            bordercolor=APPLE_BG,
            lightcolor=APPLE_ELEV,
            darkcolor=APPLE_ELEV,
            arrowsize=0,
            width=8,
        )
        style.map("DL.Vertical.TScrollbar", background=[("active", APPLE_HOVER)])

        # Top header
        hdr_bar = tk.Frame(win, bg=APPLE_BG)
        hdr_bar.pack(fill="x", padx=18, pady=(14, 8))
        tk.Label(hdr_bar, text="⚙ Ustawienia DeskLink", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 15, "bold")).pack(side="left")

        # Footer (compact modern buttons + status)
        footer_wrap = tk.Frame(win, bg="#0D0F14", highlightthickness=1, highlightbackground=APPLE_BORDER)
        footer_wrap.pack(side="bottom", fill="x")
        status_lbl = tk.Label(footer_wrap, text="", fg=APPLE_GREEN, bg="#0D0F14", font=(UI_FONT_SEMI, 9), anchor="w")
        status_lbl.pack(fill="x", padx=18, pady=(6, 0))
        brow = tk.Frame(footer_wrap, bg="#0D0F14")
        brow.pack(fill="x", padx=18, pady=(4, 12))

        # Custom modern flat tab bar (NO ugly white clam ttk.Notebook borders!)
        tab_bar = tk.Frame(win, bg="#10131A", highlightthickness=1, highlightbackground=APPLE_BORDER, padx=4, pady=4)
        tab_bar.pack(fill="x", padx=18, pady=(0, 10))
        tab_container = tk.Frame(win, bg=APPLE_BG)
        tab_container.pack(fill="both", expand=True, padx=18, pady=(0, 8))

        tab_defs = [
            ("⚙ Ogólne i HA", 0),
            ("📊 Czujniki (Apka / HA)", 1),
            ("💡 Oświetlenie i ekrany", 2),
            ("🔊 Dźwięki i powiadomienia", 3),
        ]
        tab_frames: list[tk.Frame] = [tk.Frame(tab_container, bg=APPLE_BG) for _ in tab_defs]
        tab_btns: list[tk.Label] = []
        active_tab = {"idx": 0}

        def _select_tab(idx: int):
            idx = max(0, min(len(tab_frames) - 1, int(idx)))
            active_tab["idx"] = idx
            for i, fr in enumerate(tab_frames):
                if i == idx:
                    fr.pack(fill="both", expand=True)
                else:
                    fr.pack_forget()
            for i, b in enumerate(tab_btns):
                if i == idx:
                    b.config(bg=APPLE_BLUE, fg="#FFFFFF")
                else:
                    b.config(bg="#10131A", fg="#A8B0BE")

        for lbl_t, idx_t in tab_defs:
            b = tk.Label(
                tab_bar, text=lbl_t, bg="#10131A", fg="#A8B0BE",
                font=(UI_FONT_SEMI, f_body, "bold"), padx=14, pady=8, cursor="hand2",
            )
            b.pack(side="left", expand=True, fill="x", padx=2)
            b.bind("<Button-1>", lambda _e, i=idx_t: _select_tab(i))
            tab_btns.append(b)
        win._select_tab_fn = _select_tab  # type: ignore[attr-defined]

        tab_gen, tab_sens, tab_light, tab_audio = tab_frames

        # Unified full-width scrollable tab helper (fixes 40% black void & wheel scroll over child widgets!)
        active_scroll_cv = {"cv": None}

        def _global_wheel(ev):
            cv = active_scroll_cv["cv"]
            if cv is None:
                return
            try:
                if not cv.winfo_exists():
                    return
                delta = -1 if (getattr(ev, "delta", 0) > 0 or getattr(ev, "num", 0) == 4) else 1
                cv.yview_scroll(delta * 3, "units")
            except Exception:
                pass

        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            win.bind(seq, _global_wheel)

        def _make_scroll_tab(tab_frame):
            cv = tk.Canvas(tab_frame, bg=APPLE_BG, highlightthickness=0, bd=0)
            sbar = ttk.Scrollbar(tab_frame, orient="vertical", command=cv.yview, style="DL.Vertical.TScrollbar")
            body = tk.Frame(cv, bg=APPLE_BG)
            body.bind("<Configure>", lambda _e: cv.configure(scrollregion=cv.bbox("all")))
            win_id = cv.create_window((0, 0), window=body, anchor="nw")
            cv.bind("<Configure>", lambda e: cv.itemconfig(win_id, width=e.width))
            cv.configure(yscrollcommand=sbar.set)
            cv.pack(side="left", fill="both", expand=True)
            sbar.pack(side="right", fill="y", padx=(4, 0))
            cv.bind("<Enter>", lambda _e, c=cv: active_scroll_cv.__setitem__("cv", c))
            body.bind("<Enter>", lambda _e, c=cv: active_scroll_cv.__setitem__("cv", c))
            return body

        def _make_scard(parent, title: str, title_color: str = APPLE_CYAN, toggle_var: tk.BooleanVar | None = None):
            card = tk.Frame(parent, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            card.pack(fill="x", pady=(0, 12))
            hdr = tk.Frame(card, bg=APPLE_CARD)
            hdr.pack(fill="x", padx=14, pady=(11, 6))
            tk.Label(hdr, text=title, fg=title_color, bg=APPLE_CARD, font=(UI_FONT_SEMI, f_body, "bold")).pack(side="left")
            content = tk.Frame(card, bg=APPLE_CARD)
            content.pack(fill="x", padx=14, pady=(0, 12))
            if toggle_var is not None:
                def _sync_vis(on=None):
                    if bool(toggle_var.get()):
                        content.pack(fill="x", padx=14, pady=(0, 12))
                    else:
                        content.pack_forget()

                AppleToggle(hdr, variable=toggle_var, command=_sync_vis, bg=APPLE_CARD).pack(side="right")
                _sync_vis()
            return card, hdr, content

        def _add_field(parent, row, col, label, value, show=None):
            f = tk.Frame(parent, bg=APPLE_CARD)
            f.grid(row=row, column=col, sticky="ew", padx=(0 if col == 0 else 12, 0), pady=4)
            tk.Label(f, text=label, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w")
            var = tk.StringVar(master=win, value=str(value))
            ent = tk.Entry(
                f, textvariable=var, bg=APPLE_ELEV, fg=APPLE_TEXT, insertbackground=APPLE_TEXT,
                relief="flat", highlightthickness=1, highlightbackground="#383C46", font=(UI_FONT, f_body), show=show or "",
            )
            ent.pack(fill="x", ipady=5, pady=(3, 0))
            return var, ent

        # ================================================================
        # TAB 1: OGÓLNE I HA (Home Assistant + Asystent głosowy HA + System)
        # ================================================================
        gen_body = _make_scroll_tab(tab_gen)
        v_ha_en = tk.BooleanVar(master=win, value=bool(cfg.get("ha_enabled", True)))
        _, _, ha_c = _make_scard(gen_body, "HOME ASSISTANT (MQTT I API)", APPLE_CYAN, toggle_var=v_ha_en)
        tk.Label(
            ha_c,
            text="Gdy wyłączone, DeskLink działa w 100% lokalnie bez błędów sieciowych.",
            fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small),
        ).pack(anchor="w", pady=(0, 6))

        form = tk.Frame(ha_c, bg=APPLE_CARD)
        form.pack(fill="x")
        form.columnconfigure(0, weight=3)
        form.columnconfigure(1, weight=2)
        v_host, _ = _add_field(form, 0, 0, "Broker MQTT (IP / host)", cfg.get("host", "192.168.1.70"))
        v_port, _ = _add_field(form, 0, 1, "Port MQTT", cfg.get("port", 1883))
        v_user, _ = _add_field(form, 1, 0, "Użytkownik MQTT", cfg.get("user", ""))
        v_pass, _ = _add_field(form, 1, 1, "Hasło MQTT", cfg.get("password", ""), show="•")
        v_ha_url, _ = _add_field(form, 2, 0, "URL Home Assistanta (API / Asystent)", cfg.get("ha_url", ""))
        v_ha_tok, _ = _add_field(form, 2, 1, "Token HA (Long-Lived Access Token)", cfg.get("ha_token", ""), show="•")
        v_name, _ = _add_field(form, 3, 0, "Nazwa komputera", cfg.get("device_name", ""))
        v_ns, _ = _add_field(form, 3, 1, "Prefix MQTT (auto / winlink / desklink)", cfg.get("mqtt_namespace", "auto"))

        # --- Card: Asystent głosowy w Home Assistant (przeniesiony z Dźwięku!) ---
        v_ast_en = tk.BooleanVar(master=win, value=bool(cfg.get("voice_assist_enabled", False)))
        v_pipe_name = tk.StringVar(master=win, value=str(cfg.get("voice_pipeline_name", "") or ""))
        v_pipe_id = {"id": str(cfg.get("voice_pipeline_id", "") or "")}
        pipe_map: dict[str, str] = {}

        _, _, ast_c = _make_scard(gen_body, "🎙 ASYSTENT GŁOSOWY W HOME ASSISTANT", APPLE_GREEN, toggle_var=v_ast_en)
        tk.Label(
            ast_c,
            text="Domyślny pipeline Asystenta (wywoływany PPM na ikonie w zasobniku lub z panelu):",
            fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small),
        ).pack(anchor="w", pady=(0, 6))
        r_pipe = tk.Frame(ast_c, bg=APPLE_CARD)
        r_pipe.pack(fill="x")
        pipe_cb = ttk.Combobox(r_pipe, textvariable=v_pipe_name, values=[REFRESH_OPTION_LABEL], font=(UI_FONT, f_body))
        pipe_cb.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def _refresh_pipelines():
            status_lbl.config(text="Pobieranie listy Asystentów z Home Assistanta...", fg=APPLE_CYAN)

            def _bg():
                ok, pipes, msg = fetch_ha_assist_pipelines(v_ha_url.get().strip(), v_ha_tok.get().strip())

                def _done():
                    pipe_map.clear()
                    vals = []
                    for p in pipes:
                        pipe_map[p["name"]] = p["id"]
                        vals.append(p["name"])
                    vals.append(REFRESH_OPTION_LABEL)
                    pipe_cb["values"] = vals
                    if pipes and (not v_pipe_name.get().strip() or v_pipe_name.get() == REFRESH_OPTION_LABEL):
                        v_pipe_name.set(pipes[0]["name"])
                        v_pipe_id["id"] = pipes[0]["id"]
                    status_lbl.config(text=("✓ " if ok else "✕ ") + msg, fg=APPLE_GREEN if ok else APPLE_AMBER)

                if self._settings_root is not None:
                    win.after(0, _done)

            threading.Thread(target=_bg, daemon=True).start()

        def _on_pipe_sel(_e=None):
            sel = v_pipe_name.get()
            if sel == REFRESH_OPTION_LABEL:
                v_pipe_name.set("")
                _refresh_pipelines()
            elif sel in pipe_map:
                v_pipe_id["id"] = pipe_map[sel]

        pipe_cb.bind("<<ComboboxSelected>>", _on_pipe_sel)
        make_apple_btn(r_pipe, "🔄 Pobierz z HA", _refresh_pipelines, bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, f_small), padx=12, pady=6).pack(side="left")

        # --- Card: System i zdalne sterowanie ---
        _, _, sys_c = _make_scard(gen_body, "⚙ SYSTEM I ZDALNE STEROWANIE", APPLE_AMBER)
        v_auto = tk.BooleanVar(master=win, value=self.backend.get_autostart_enabled())
        v_rem = tk.BooleanVar(master=win, value=bool(cfg.get("remote_input", True)))
        make_toggle_row(sys_c, "Uruchamiaj automatycznie przy starcie systemu", v_auto, font_size=f_body)[0].pack(fill="x", pady=4)
        make_toggle_row(
            sys_c,
            f"Zdalny Touchpad i Klawiatura (serwer WWW :{cfg.get('remote_port', 8765)})",
            v_rem,
            subtitle="Sterowanie myszką i klawiaturą z telefonu lub panelu Home Assistant",
            font_size=f_body,
        )[0].pack(fill="x", pady=4)
        make_apple_btn(
            sys_c, f"🌐 Otwórz Touchpad (:{cfg.get('remote_port', 8765)})",
            lambda: webbrowser.open(f"http://{self.state.get('ip') or '127.0.0.1'}:{cfg.get('remote_port', 8765)}"),
            bg=APPLE_ELEV, fg=APPLE_BLUE, font=(UI_FONT_SEMI, f_small), padx=12, pady=6,
        ).pack(anchor="w", pady=(6, 0))

        # ================================================================
        # TAB 2: CZUJNIKI (Apka / HA) — live values, toggle switches, conditional delta, global ceiling!
        # ================================================================
        sens_body = _make_scroll_tab(tab_sens)
        _, sens_hdr, sens_c = _make_scard(sens_body, "📊 CZUJNIKI — PODGLĄD W APLIKACJI I WYSYŁKA DO HA", APPLE_CYAN)

        v_def_age = tk.StringVar(master=win, value=str(cfg.get("sensor_default_max_age", 30)))
        ctrl_s = tk.Frame(sens_c, bg=APPLE_CARD)
        ctrl_s.pack(fill="x", pady=(0, 8))

        ui_sensor_vars: dict[str, tk.BooleanVar] = {}
        ha_sensor_vars: dict[str, tk.BooleanVar] = {}
        age_sensor_vars: dict[str, tk.StringVar] = {}
        fast_sensor_vars: dict[str, tk.BooleanVar] = {}
        delta_sensor_vars: dict[str, tk.StringVar] = {}
        delta_entries: dict[str, tk.Entry] = {}
        sensor_val_labels: dict[str, tk.Label] = {}
        probe_cache: dict[str, SensorProbeItem] = {}

        def _format_live_state(sid: str, unit: str) -> str:
            v = self.state.get(sid)
            if v is None:
                return "—"
            u = f" {unit}" if unit else ""
            if isinstance(v, float):
                return f"{v:.1f}{u}"
            return f"{v}{u}"

        def _run_probe():
            status_lbl.config(text="Skanowanie dostępnych parametrów sprzętowych...", fg=APPLE_CYAN)

            def _bg():
                res = self.backend.probe_all_sensors(include_hardware=True)
                probe_cache.clear()
                probe_cache.update(res)

                def _apply_ui():
                    avail = 0
                    for sid, item in res.items():
                        lbl = sensor_val_labels.get(sid)
                        if not lbl:
                            continue
                        if item.available:
                            avail += 1
                            u = f" {item.unit}" if item.unit else ""
                            lbl.config(text=f"{item.value}{u}", fg=APPLE_GREEN)
                        else:
                            lbl.config(text="Niedostępny", fg=APPLE_RED)
                    status_lbl.config(text=f"Wykryto {avail}/{len(res)} dostępnych parametrów.", fg=APPLE_GREEN)

                if self._settings_root is not None:
                    win.after(0, _apply_ui)

            threading.Thread(target=_bg, daemon=True).start()

        def _collect_sensor_overrides() -> dict:
            out: dict = {}
            for spec in SENSOR_CATALOG:
                try:
                    ma = max(1, int(float(age_sensor_vars[spec.id].get().strip() or spec.max_age)))
                except Exception:
                    ma = int(spec.max_age)
                fc = bool(fast_sensor_vars[spec.id].get())
                ds = delta_sensor_vars[spec.id].get().strip()
                dv = spec.delta
                if ds:
                    try:
                        dv = float(ds.replace(",", "."))
                    except Exception:
                        dv = spec.delta
                out[spec.id] = {"max_age": ma, "fast_change": fc, "delta": dv}
            return out

        def _apply_sensors_live():
            new_ha = {sid: bool(v.get()) for sid, v in ha_sensor_vars.items()}
            new_ui = {sid: bool(v.get()) for sid, v in ui_sensor_vars.items()}
            new_ov = _collect_sensor_overrides()
            try:
                def_age = max(1, int(float(v_def_age.get().strip() or "30")))
            except Exception:
                def_age = 30
            self.cfg["enabled_sensors"] = new_ha
            self.cfg["ui_sensors"] = new_ui
            self.cfg["sensor_default_max_age"] = def_age
            self.cfg["sensor_overrides"] = new_ov
            disk = load_config(self._config_path)
            disk["enabled_sensors"] = new_ha
            disk["ui_sensors"] = new_ui
            disk["sensor_default_max_age"] = def_age
            disk["sensor_overrides"] = new_ov
            save_config(disk, self._config_path)
            combined = {sid: (new_ha.get(sid, False) or new_ui.get(sid, False)) for sid in new_ha}
            self.backend.configure_hardware_sensors(combined)
            self.mqtt_agent.publish_discovery()
            hw_str = "AKTYWNA" if needs_hardware_backend(combined) else "WYŁĄCZONA (0% narzutu)"
            status_lbl.config(text=f"✓ Zastosowano czujniki! Biblioteka sprzętowa: {hw_str}", fg=APPLE_GREEN)

        make_apple_btn(ctrl_s, "🔍 Wykryj dostępne czujniki", _run_probe, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6).pack(side="left", padx=(0, 8))
        make_apple_btn(ctrl_s, "✓ Zastosuj teraz", _apply_sensors_live, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=10, pady=6).pack(side="right")

        tk.Entry(
            ctrl_s, textvariable=v_def_age, bg=APPLE_ELEV, fg="#FFFFFF", insertbackground="#FFFFFF",
            relief="flat", highlightthickness=1, highlightbackground=APPLE_BLUE, width=5, font=(MONO_FONT, f_body, "bold"), justify="center",
        ).pack(side="right", padx=(4, 10), ipady=3)
        tk.Label(ctrl_s, text="Wszystkie nie rzadziej niż (s):", fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT_SEMI, f_small)).pack(side="right")

        hint_f = tk.Frame(sens_c, bg="#0F1B2B", highlightthickness=1, highlightbackground="#1E3A5F")
        hint_f.pack(fill="x", pady=(0, 10))
        tk.Label(
            hint_f,
            text="💡 „Wszystkie nie rzadziej niż” to górny limit: nawet jeśli czujnik ma ustawiony dłuższy czas (np. 60 s), wyśle się co najmniej raz na tyle sekund razem ze wszystkimi. Pole Próg (Δ) uaktywnia się dopiero po włączeniu Szybkiej zmiany.",
            fg="#93C5FD", bg="#0F1B2B", font=(UI_FONT, f_small), justify="left", wraplength=820, anchor="w",
        ).pack(fill="x", padx=10, pady=7)

        # Table header
        tbl = tk.Frame(sens_c, bg=APPLE_CARD)
        tbl.pack(fill="x")
        for ci, (htxt, w_c) in enumerate([
            ("Czujnik", 0), ("Bieżąca", 0), ("W apce", 0), ("Do HA", 0), ("Szybka zmiana", 0), ("Próg (Δ)", 0), ("Co (s)", 0),
        ]):
            tk.Label(tbl, text=htxt, fg=APPLE_SUB, bg=APPLE_ELEV, font=(UI_FONT_SEMI, f_small), anchor="w" if ci < 2 else "center", padx=8, pady=6).grid(row=0, column=ci, sticky="ew")
        tbl.columnconfigure(0, weight=3)
        tbl.columnconfigure(1, weight=2)
        for ci in range(2, 7):
            tbl.columnconfigure(ci, weight=1)

        enabled_cfg = cfg.get("enabled_sensors", {})
        ui_cfg = cfg.get("ui_sensors", enabled_cfg)
        ov_cfg = cfg.get("sensor_overrides", {}) or {}
        for r_i, spec in enumerate(SENSOR_CATALOG, start=1):
            ov = ov_cfg.get(spec.id, {}) if isinstance(ov_cfg, dict) else {}
            v_ui = tk.BooleanVar(master=win, value=bool(ui_cfg.get(spec.id, spec.default_enabled)))
            v_ha = tk.BooleanVar(master=win, value=bool(enabled_cfg.get(spec.id, spec.default_enabled)))
            v_age = tk.StringVar(master=win, value=str(int(ov.get("max_age", spec.max_age))))
            v_fast = tk.BooleanVar(master=win, value=bool(ov.get("fast_change", spec.delta is not None)))
            raw_d = ov.get("delta", spec.delta if spec.delta is not None else 1)
            v_delta = tk.StringVar(master=win, value="" if raw_d is None else str(raw_d))
            ui_sensor_vars[spec.id] = v_ui
            ha_sensor_vars[spec.id] = v_ha
            age_sensor_vars[spec.id] = v_age
            fast_sensor_vars[spec.id] = v_fast
            delta_sensor_vars[spec.id] = v_delta

            row_bg = APPLE_CARD if r_i % 2 == 1 else "#18191D"
            tk.Label(tbl, text=spec.name, fg=APPLE_TEXT, bg=row_bg, font=(UI_FONT_SEMI, f_small), anchor="w", padx=8, pady=5).grid(row=r_i, column=0, sticky="ew")
            vlbl = tk.Label(tbl, text=_format_live_state(spec.id, spec.unit), fg=APPLE_CYAN, bg=row_bg, font=(MONO_FONT, f_small, "bold"), anchor="w", padx=8, pady=5)
            vlbl.grid(row=r_i, column=1, sticky="ew")
            sensor_val_labels[spec.id] = vlbl

            c_ui = tk.Frame(tbl, bg=row_bg); c_ui.grid(row=r_i, column=2, sticky="nsew")
            AppleToggle(c_ui, variable=v_ui, bg=row_bg, width=34, height=18).pack(pady=4)

            c_ha = tk.Frame(tbl, bg=row_bg); c_ha.grid(row=r_i, column=3, sticky="nsew")
            AppleToggle(c_ha, variable=v_ha, bg=row_bg, width=34, height=18).pack(pady=4)

            c_dl = tk.Frame(tbl, bg=row_bg); c_dl.grid(row=r_i, column=5, sticky="nsew")
            d_ent = tk.Entry(
                c_dl, textvariable=v_delta, bg=APPLE_ELEV, fg=APPLE_TEXT, disabledbackground="#141518",
                disabledforeground="#444752", insertbackground=APPLE_TEXT, relief="flat", width=6,
                font=(MONO_FONT, f_small), justify="center",
            )
            d_ent.pack(pady=4, ipady=2)
            delta_entries[spec.id] = d_ent

            def _sync_delta_entry(on=None, ent=d_ent, fv=v_fast):
                ent.config(state="normal" if bool(fv.get()) else "disabled")

            c_fc = tk.Frame(tbl, bg=row_bg); c_fc.grid(row=r_i, column=4, sticky="nsew")
            AppleToggle(c_fc, variable=v_fast, command=_sync_delta_entry, on_color=APPLE_CYAN, bg=row_bg, width=34, height=18).pack(pady=4)
            _sync_delta_entry()

            c_ag = tk.Frame(tbl, bg=row_bg); c_ag.grid(row=r_i, column=6, sticky="nsew")
            tk.Entry(
                c_ag, textvariable=v_age, bg=APPLE_ELEV, fg=APPLE_TEXT, insertbackground=APPLE_TEXT,
                relief="flat", width=6, font=(MONO_FONT, f_small), justify="center",
            ).pack(pady=4, ipady=2)

        # ================================================================
        # TAB 3: OŚWIETLENIE I EKRANY (100% full width, toggles + segmented control!)
        # ================================================================
        l_body = _make_scroll_tab(tab_light)
        v_ambi_en = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_enabled", False)))
        v_ambi_off = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_auto_off_on_display_off", True)))
        v_ambi_res = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_auto_resume", True)))
        v_ambi_sync = tk.BooleanVar(master=win, value=bool(cfg.get("ambilight_sync_brightness", True)))
        v_ambi_port = tk.StringVar(master=win, value=str(cfg.get("ambilight_port", 8090)))
        v_ambi_fps = tk.StringVar(master=win, value=str(cfg.get("ambilight_fps", 30)))
        v_ambi_tr = tk.StringVar(master=win, value=str(cfg.get("ambilight_transport", "webui") or "webui"))
        v_ambi_usb = tk.StringVar(master=win, value=str(cfg.get("ambilight_usb_port", "") or ""))
        v_ambi_baud = tk.StringVar(master=win, value=str(cfg.get("ambilight_usb_baudrate", 230400)))
        v_ambi_ip = tk.StringVar(master=win, value=str(cfg.get("ambilight_wled_ip", "") or ""))

        _, whdr, w_c = _make_scard(l_body, "💡 WLED / AMBILIGHT (HYPERHDR)", APPLE_CYAN, toggle_var=v_ambi_en)
        hyper_res_lbl = tk.Label(whdr, text="⚡ HyperHDR: ...", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, f_small))
        hyper_res_lbl.pack(side="right", padx=(0, 12))

        def _poll_hyper_res():
            if self._settings_root is not win:
                return
            try:
                if self.ambilight.enabled and self.state.get("ambilight_running", False):
                    hcpu, hram = self.ambilight.get_resource_usage()
                    hyper_res_lbl.config(text=f"⚡ HyperHDR: {hcpu:.1f}% CPU · {hram:.1f} MB RAM", fg=APPLE_GREEN)
                else:
                    hyper_res_lbl.config(text="⚡ HyperHDR: wyłączony (0% CPU · 0 MB RAM)", fg=APPLE_SUB)
                win.after(1500, _poll_hyper_res)
            except Exception:
                pass

        win.after(300, _poll_hyper_res)

        make_toggle_row(w_c, "Synchronizuj jasność WLED z ekranami (wg mnożnika poniżej)", v_ambi_sync, font_size=f_body)[0].pack(fill="x", pady=3)
        make_toggle_row(w_c, "Gaś LED-y przy wygaszeniu ekranu / uśpieniu / hibernacji i wznawiaj po wybudzeniu", v_ambi_off, font_size=f_body)[0].pack(fill="x", pady=3)

        tk.Label(w_c, text="Sposób połączenia z kontrolerem WLED:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w", pady=(8, 4))
        dyn_holder = tk.Frame(w_c, bg=APPLE_CARD)
        wled_found_map: dict[str, str] = {}

        def _render_transport_row(_v=None):
            for w in dyn_holder.winfo_children():
                w.destroy()
            mode = v_ambi_tr.get()
            if mode == "ip":
                tk.Label(dyn_holder, text="IP WLED:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_body)).pack(side="left", padx=(0, 8))
                ip_cb = ttk.Combobox(dyn_holder, textvariable=v_ambi_ip, values=[REFRESH_OPTION_LABEL], width=30, font=(UI_FONT, f_body))
                ip_cb.pack(side="left", padx=(0, 8))

                def _scan_wled():
                    status_lbl.config(text="Skanowanie WLED w sieci LAN...", fg=APPLE_CYAN)

                    def _bg():
                        devs = discover_wled_devices(timeout=1.2)

                        def _done():
                            wled_found_map.clear()
                            vals = []
                            for d in devs:
                                wled_found_map[d.label] = d.ip
                                vals.append(d.label)
                            vals.append(REFRESH_OPTION_LABEL)
                            ip_cb["values"] = vals
                            if devs and (not v_ambi_ip.get().strip() or v_ambi_ip.get() == REFRESH_OPTION_LABEL):
                                v_ambi_ip.set(devs[0].ip)
                            status_lbl.config(
                                text=f"Wykryto {len(devs)} WLED." if devs else "Nie znaleziono WLED w LAN.",
                                fg=APPLE_GREEN if devs else APPLE_AMBER,
                            )

                        if self._settings_root is not None:
                            win.after(0, _done)

                    threading.Thread(target=_bg, daemon=True).start()

                def _on_ip_sel(_e=None):
                    sel = v_ambi_ip.get()
                    if sel == REFRESH_OPTION_LABEL:
                        v_ambi_ip.set(str(cfg.get("ambilight_wled_ip", "") or ""))
                        _scan_wled()
                    elif sel in wled_found_map:
                        v_ambi_ip.set(wled_found_map[sel])

                ip_cb.bind("<<ComboboxSelected>>", _on_ip_sel)
                make_apple_btn(dyn_holder, "🔍 Skanuj LAN", _scan_wled, bg=APPLE_ELEV, font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="left")
            elif mode == "usb":
                tk.Label(dyn_holder, text="Port COM/USB:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_body)).pack(side="left", padx=(0, 8))
                pts = list_serial_ports() + [REFRESH_OPTION_LABEL]
                usb_cb = ttk.Combobox(dyn_holder, textvariable=v_ambi_usb, values=pts, width=18, font=(UI_FONT, f_body))
                usb_cb.pack(side="left", padx=(0, 10))

                def _on_usb_sel(_e=None):
                    if v_ambi_usb.get() == REFRESH_OPTION_LABEL:
                        npts = list_serial_ports()
                        usb_cb["values"] = npts + [REFRESH_OPTION_LABEL]
                        v_ambi_usb.set(npts[0] if npts else "")
                        status_lbl.config(text=f"Porty USB: {', '.join(npts) or 'brak'}", fg=APPLE_GREEN if npts else APPLE_AMBER)

                usb_cb.bind("<<ComboboxSelected>>", _on_usb_sel)
                tk.Label(dyn_holder, text="Baud:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_body)).pack(side="left", padx=(0, 6))
                ttk.Combobox(dyn_holder, textvariable=v_ambi_baud, values=["115200", "230400", "460800", "500000"], width=10, font=(UI_FONT, f_body)).pack(side="left")
            else:
                tk.Label(dyn_holder, text="Tryb ręczny — sterownik ustawiasz bezpośrednio w WebUI HyperHDR (:8090).", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(side="left")

        AppleSegmented(
            w_c,
            [("ip", "📶 Wi-Fi (WLED IP)"), ("usb", "🔌 USB (COM)"), ("webui", "🌐 Ręcznie WebUI")],
            variable=v_ambi_tr,
            command=_render_transport_row,
        ).pack(anchor="w", pady=(0, 8))
        dyn_holder.pack(fill="x", pady=(0, 8))
        _render_transport_row()

        wact = tk.Frame(w_c, bg=APPLE_CARD)
        wact.pack(fill="x", pady=(2, 0))
        tk.Label(wact, text="Odświeżanie (Hz):", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(side="left", padx=(0, 6))
        ttk.Combobox(wact, textvariable=v_ambi_fps, values=["25", "30", "45", "60"], width=5, font=(UI_FONT, f_small)).pack(side="left", padx=(0, 12))
        tk.Label(wact, text="Port:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(side="left", padx=(0, 6))
        tk.Entry(wact, textvariable=v_ambi_port, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=6, font=(UI_FONT, f_small)).pack(side="left", padx=(0, 12), ipady=3)

        def _apply_led_live():
            self.cfg["ambilight_transport"] = v_ambi_tr.get().strip()
            self.cfg["ambilight_usb_port"] = v_ambi_usb.get().strip()
            self.cfg["ambilight_usb_baudrate"] = int(v_ambi_baud.get().strip() or "230400")
            self.cfg["ambilight_wled_ip"] = v_ambi_ip.get().strip()
            self.cfg["ambilight_fps"] = int(v_ambi_fps.get().strip() or "30")
            disk = load_config(self._config_path)
            for k in ("ambilight_transport", "ambilight_usb_port", "ambilight_usb_baudrate", "ambilight_wled_ip", "ambilight_fps"):
                disk[k] = self.cfg[k]
            save_config(disk, self._config_path)
            if not self.ambilight.enabled:
                status_lbl.config(text="Zapisano w config.json (włącz Ambilight i zapisz).", fg=APPLE_AMBER)
                return
            status_lbl.config(text="Zapisywanie do hyperhdr.db i restartowanie HyperHDR...", fg=APPLE_CYAN)
            threading.Thread(
                target=lambda: win.after(0, lambda res=self.ambilight.apply_transport_config(): status_lbl.config(text=("✓ " if res[0] else "✕ ") + res[1], fg=APPLE_GREEN if res[0] else APPLE_RED)) if self._settings_root else None,
                daemon=True,
            ).start()

        make_apple_btn(wact, "Zastosuj i przeładuj", _apply_led_live, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="left", padx=(0, 6))
        make_apple_btn(wact, "↻ Restartuj", lambda: threading.Thread(target=self.ambilight.restart, daemon=True).start(), bg=APPLE_ELEV, fg=APPLE_AMBER, font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="left", padx=(0, 6))
        make_apple_btn(wact, "🌐 WebUI", lambda: webbrowser.open(f"http://127.0.0.1:{v_ambi_port.get().strip() or '8090'}"), bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="right")

        # --- Card B: Telewizor LAN (Android TV / Philips JointSpace) ---
        v_tv_en = tk.BooleanVar(master=win, value=bool(cfg.get("tv_enabled", False)))
        v_tv_name = tk.StringVar(master=win, value=str(cfg.get("tv_name", "Telewizor") or "Telewizor"))
        v_tv_ip = tk.StringVar(master=win, value=str(cfg.get("tv_ip", "") or ""))
        v_tv_user = tk.StringVar(master=win, value=str(cfg.get("tv_user", "") or ""))
        v_tv_pass = tk.StringVar(master=win, value=str(cfg.get("tv_pass", "") or ""))
        v_tv_con_as_bri = tk.BooleanVar(master=win, value=bool(cfg.get("tv_use_contrast_as_brightness", True)))
        v_tv_sync = tk.BooleanVar(master=win, value=bool(cfg.get("tv_sync_with_screens", False)))

        _, _, tv_c = _make_scard(l_body, "📺 TELEWIZOR LAN (ANDROID TV / PHILIPS JOINTSPACE)", APPLE_CYAN, toggle_var=v_tv_en)
        tvf = tk.Frame(tv_c, bg=APPLE_CARD)
        tvf.pack(fill="x", pady=(0, 6))
        tvf.columnconfigure(0, weight=1)
        tvf.columnconfigure(1, weight=1)
        _tvn, _ = _add_field(tvf, 0, 0, "Nazwa telewizora", v_tv_name.get())
        _tvi, _ = _add_field(tvf, 0, 1, "Adres IP telewizora", v_tv_ip.get())
        v_tv_name = _tvn
        v_tv_ip = _tvi

        make_toggle_row(tv_c, "Używaj kontrastu jako jasności (zalecane dla OLED)", v_tv_con_as_bri, font_size=f_body)[0].pack(fill="x", pady=3)
        make_toggle_row(tv_c, "Synchronizuj jasność telewizora z ekranami", v_tv_sync, font_size=f_body)[0].pack(fill="x", pady=3)

        def _pair_tv():
            ip = v_tv_ip.get().strip()
            if not ip:
                status_lbl.config(text="Wpisz najpierw adres IP telewizora!", fg=APPLE_AMBER)
                return
            status_lbl.config(text="Wysyłanie prośby parowania do TV (spójrz na ekran TV)...", fg=APPLE_CYAN)

            def _bg():
                cl = JointSpaceClient(ip)
                pst = cl.pair_request(device_name=v_name.get().strip() or "DeskLink")
                if not pst:
                    win.after(0, lambda: status_lbl.config(text="✕ TV nie odpowiedział na parowanie (port 1926).", fg=APPLE_RED))
                    return

                def _ask_pin():
                    pin = simpledialog.askstring("Parowanie TV", "Wpisz 4-cyfrowy kod PIN wyświetlony na ekranie telewizora:", parent=win)
                    if not pin:
                        return

                    def _grant():
                        creds = cl.pair_grant(pst, pin)
                        if creds:
                            u, p = creds
                            info = JointSpaceClient(ip, u, p).get_system_info()
                            def _ok():
                                v_tv_user.set(u)
                                v_tv_pass.set(p)
                                v_tv_en.set(True)
                                if info and info.get("name"):
                                    v_tv_name.set(str(info["name"]))
                                status_lbl.config(text="✓ Sparowano telewizor! Kliknij Zapisz.", fg=APPLE_GREEN)
                            win.after(0, _ok)
                        else:
                            win.after(0, lambda: status_lbl.config(text="✕ Błędny PIN lub odrzucone parowanie.", fg=APPLE_RED))

                    threading.Thread(target=_grant, daemon=True).start()

                win.after(0, _ask_pin)

            threading.Thread(target=_bg, daemon=True).start()

        def _test_tv():
            ip = v_tv_ip.get().strip()
            if not ip:
                status_lbl.config(text="Wpisz IP TV!", fg=APPLE_AMBER)
                return
            def _bg():
                cl = JointSpaceClient(ip, v_tv_user.get().strip(), v_tv_pass.get())
                pic = cl.get_picture()
                msg = f"✓ TV OK: Kontrast {pic.get('contrast')}%, Jasność {pic.get('brightness')}%" if pic else "✕ Brak odpowiedzi / wymaga parowania PIN"
                win.after(0, lambda: status_lbl.config(text=msg, fg=APPLE_GREEN if pic else APPLE_RED))
            threading.Thread(target=_bg, daemon=True).start()

        tv_btns = tk.Frame(tv_c, bg=APPLE_CARD)
        tv_btns.pack(fill="x", pady=(6, 0))
        make_apple_btn(tv_btns, "🔑 Sparuj PIN", _pair_tv, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=5).pack(side="left", padx=(0, 8))
        make_apple_btn(tv_btns, "Test połączenia", _test_tv, bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, f_small), padx=12, pady=5).pack(side="left")

        # --- Card C: Multipliers & Calibration Table ---
        _, _, m_c = _make_scard(l_body, "⚙ MNOŻNIKI I KALIBRACJA JASNOŚCI (EKRANY / WLED / TV)", APPLE_AMBER)
        v_fn_sync = tk.BooleanVar(master=win, value=bool(cfg.get("sync_laptop_keys", True)))
        make_toggle_row(m_c, "Synchronizuj pozostałe ekrany z klawiszami jasności laptopa (Fn)", v_fn_sync, font_size=f_body)[0].pack(fill="x", pady=(0, 8))

        mtbl = tk.Frame(m_c, bg=APPLE_CARD)
        mtbl.pack(fill="x")
        for col_i, htxt in enumerate(("Synch.", "Urządzenie", "Mnożnik", "Offset", "Min %", "Max %")):
            tk.Label(mtbl, text=htxt, fg=APPLE_SUB, bg=APPLE_ELEV, font=(UI_FONT_SEMI, f_small), anchor="w" if col_i == 1 else "center", padx=8, pady=5).grid(row=0, column=col_i, sticky="ew")
        mtbl.columnconfigure(1, weight=3)
        for ci in (0, 2, 3, 4, 5):
            mtbl.columnconfigure(ci, weight=1)

        mon_cal_vars: dict[str, dict] = {}
        cals_cfg = cfg.get("monitor_calibrations") or {}
        smap_cfg = cfg.get("monitor_sync_map") or {}
        row_idx = 1

        def _add_cal_row(key: str, label: str, sync_init: bool, mul_i: float, off_i: int, min_i: int, max_i: int, color: str = APPLE_GREEN):
            nonlocal row_idx
            vs = tk.BooleanVar(master=win, value=sync_init)
            vmul = tk.StringVar(master=win, value=f"{mul_i:.2f}")
            voff = tk.StringVar(master=win, value=str(off_i))
            vmin = tk.StringVar(master=win, value=str(min_i))
            vmax = tk.StringVar(master=win, value=str(max_i))
            rbg = APPLE_CARD if row_idx % 2 == 1 else "#18191D"
            c0 = tk.Frame(mtbl, bg=rbg); c0.grid(row=row_idx, column=0, sticky="nsew")
            AppleToggle(c0, variable=vs, on_color=color, bg=rbg, width=34, height=18).pack(pady=4)
            tk.Label(mtbl, text=label, fg=APPLE_TEXT, bg=rbg, font=(UI_FONT_SEMI, f_small), anchor="w", padx=8, pady=5).grid(row=row_idx, column=1, sticky="ew")
            for ci, vv in enumerate((vmul, voff, vmin, vmax), start=2):
                cf = tk.Frame(mtbl, bg=rbg); cf.grid(row=row_idx, column=ci, sticky="nsew")
                tk.Entry(cf, textvariable=vv, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=7, font=(MONO_FONT, f_small), justify="center").pack(pady=4, ipady=2)
            mon_cal_vars[key] = {"sync": vs, "mul": vmul, "off": voff, "min": vmin, "max": vmax}
            row_idx += 1

        for m in self.backend.list_monitors():
            mc = cals_cfg.get(m.name) or {}
            _add_cal_row(
                f"mon:{m.name}",
                "💻 Ekran laptopa" if m.is_internal else f"🖥 {m.name}",
                bool(smap_cfg.get(m.name, True)),
                float(mc.get("multiplier", 1.0 if m.is_internal else cfg.get("bri_ext_multiplier", 1.0))),
                int(mc.get("offset", 0 if m.is_internal else cfg.get("bri_ext_offset", 0))),
                int(mc.get("min", cfg.get("bri_laptop_min", 0) if m.is_internal else cfg.get("bri_ext_min", 0))),
                int(mc.get("max", cfg.get("bri_laptop_max", 100) if m.is_internal else cfg.get("bri_ext_max", 100))),
            )

        _add_cal_row(
            "wled",
            "💡 WLED (LED za ekranem)",
            bool(cfg.get("ambilight_sync_brightness", True)),
            float(cfg.get("wled_bri_multiplier", 1.0)),
            int(cfg.get("wled_bri_offset", 0)),
            int(cfg.get("wled_bri_min", 5)),
            int(cfg.get("wled_bri_max", 100)),
            color=APPLE_CYAN,
        )
        if cfg.get("tv_enabled", False) or cfg.get("tv_ip"):
            _add_cal_row(
                "tv",
                f"📺 {cfg.get('tv_name') or 'Telewizor'}",
                bool(cfg.get("tv_sync_with_screens", False)),
                float(cfg.get("tv_multiplier", 1.0)),
                int(cfg.get("tv_offset", 0)),
                int(cfg.get("tv_min", 10)),
                int(cfg.get("tv_max", 100)),
            )

        # ================================================================
        # TAB 4: DŹWIĘKI I POWIADOMIENIA (Powiadomienia HA + Audio/TTS/Mic + Keep-Alive + Arylic!)
        # ================================================================
        aud_body = _make_scroll_tab(tab_audio)

        # --- Card 1: Powiadomienia z Home Assistant (przeniesione z Ogólnych!) ---
        v_notif = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_enabled", True)))
        v_notif_mute = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_muted", False)))
        v_notif_snd = tk.BooleanVar(master=win, value=bool(cfg.get("notification_sounds", True)))

        _, _, notif_c = _make_scard(aud_body, "🔔 POWIADOMIENIA Z HOME ASSISTANT", APPLE_AMBER, toggle_var=v_notif)
        make_toggle_row(notif_c, "Dźwięki powiadomień", v_notif_snd, font_size=f_body)[0].pack(fill="x", pady=3)
        make_toggle_row(notif_c, "🔕 Wycisz powiadomienia (Nie przeszkadzać)", v_notif_mute, font_size=f_body)[0].pack(fill="x", pady=3)
        make_apple_btn(
            notif_c, "🔔 Testuj powiadomienie",
            lambda: threading.Thread(
                target=self.mqtt_agent.notifier.handle_notify,
                args=('{"title":"DeskLink","message":"Test powiadomienia!","sound":"chime","popup":true,"duration":4}',),
                daemon=True,
            ).start(),
            bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, f_small), padx=12, pady=6,
        ).pack(anchor="w", pady=(6, 0))

        # --- Card 2: Urządzenia Audio (TTS + Mikrofon + Audio Keep-Alive) ---
        _, _, v_c = _make_scard(aud_body, "🎙 URZĄDZENIA AUDIO (KOMUNIKATY TTS I MIKROFON)", APPLE_CYAN)
        v_tts_en = tk.BooleanVar(master=win, value=bool(cfg.get("voice_tts_enabled", False)))
        v_ka = tk.BooleanVar(master=win, value=bool(cfg.get("audio_keepalive", True)))
        make_toggle_row(v_c, "Pozwól Home Assistantowi odtwarzać komunikaty głosowe (TTS) na tym PC", v_tts_en, font_size=f_body)[0].pack(fill="x", pady=3)
        make_toggle_row(
            v_c,
            "Audio Keep-Alive (brak opóźnienia DAC po pauzie)",
            v_ka,
            subtitle="Utrzymuje aktywny strumień ciszy, żeby DAC/amplituner nie usypiał",
            font_size=f_body,
        )[0].pack(fill="x", pady=3)

        # Store real device IDs separately from display labels so combobox ALWAYS shows full readable name (NEVER bare "0"!)
        v_out_label = tk.StringVar(master=win, value="")
        v_in_label = tk.StringVar(master=win, value="")
        sel_out_id = {"id": str(cfg.get("voice_output_device", "") or "")}
        sel_in_id = {"id": str(cfg.get("voice_input_device", "") or "")}
        out_map: dict[str, str] = {}
        in_map: dict[str, str] = {}

        tk.Label(v_c, text="Urządzenie wyjściowe (głośniki / komunikaty TTS):", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w", pady=(10, 3))
        r_out = tk.Frame(v_c, bg=APPLE_CARD)
        r_out.pack(fill="x", pady=(0, 8))
        out_cb = ttk.Combobox(r_out, textvariable=v_out_label, state="readonly", font=(UI_FONT, f_body))
        out_cb.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def _refresh_outputs():
            devs = list_audio_devices(is_input=False)
            out_map.clear()
            vals = []
            matched_lbl = ""
            for d in devs:
                lbl = f"{d.name}  [{d.id}]"
                out_map[lbl] = d.id
                vals.append(lbl)
                if d.id == sel_out_id["id"]:
                    matched_lbl = lbl
            vals.append(REFRESH_OPTION_LABEL)
            out_cb["values"] = vals
            if matched_lbl:
                v_out_label.set(matched_lbl)
            elif devs:
                v_out_label.set(vals[0])
                sel_out_id["id"] = devs[0].id
            else:
                v_out_label.set("Domyślne systemowe")

        def _on_out_sel(_e=None):
            cur = v_out_label.get()
            if cur == REFRESH_OPTION_LABEL:
                _refresh_outputs()
                status_lbl.config(text="Odświeżono listę wyjść audio.", fg=APPLE_GREEN)
            elif cur in out_map:
                sel_out_id["id"] = out_map[cur]

        out_cb.bind("<<ComboboxSelected>>", _on_out_sel)
        _refresh_outputs()

        make_apple_btn(
            r_out, "🔊 Test",
            lambda: threading.Thread(target=lambda: self.voice.play_test_output(sel_out_id["id"]) if self.voice else None, daemon=True).start(),
            bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6,
        ).pack(side="left")

        tk.Label(v_c, text="Mikrofon (wejście dla Asystenta HA):", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w", pady=(4, 3))
        r_in = tk.Frame(v_c, bg=APPLE_CARD)
        r_in.pack(fill="x", pady=(0, 6))
        in_cb = ttk.Combobox(r_in, textvariable=v_in_label, state="readonly", font=(UI_FONT, f_body))
        in_cb.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def _refresh_inputs():
            devs = list_audio_devices(is_input=True)
            in_map.clear()
            vals = []
            matched_lbl = ""
            for d in devs:
                lbl = f"{d.name}  [{d.id}]"
                in_map[lbl] = d.id
                vals.append(lbl)
                if d.id == sel_in_id["id"]:
                    matched_lbl = lbl
            vals.append(REFRESH_OPTION_LABEL)
            in_cb["values"] = vals
            if matched_lbl:
                v_in_label.set(matched_lbl)
            elif devs:
                v_in_label.set(vals[0])
                sel_in_id["id"] = devs[0].id
            else:
                v_in_label.set("Domyślny mikrofon systemowy")

        def _on_in_sel(_e=None):
            cur = v_in_label.get()
            if cur == REFRESH_OPTION_LABEL:
                _refresh_inputs()
                status_lbl.config(text="Odświeżono listę mikrofonów.", fg=APPLE_GREEN)
            elif cur in in_map:
                sel_in_id["id"] = in_map[cur]

        in_cb.bind("<<ComboboxSelected>>", _on_in_sel)
        _refresh_inputs()

        vu_row = tk.Frame(v_c, bg=APPLE_CARD)
        vu_row.pack(fill="x", pady=(4, 2))
        vu_canvas = tk.Canvas(vu_row, height=20, bg="#101216", highlightthickness=1, highlightbackground=APPLE_BORDER)
        vu_canvas.pack(side="left", fill="x", expand=True)
        vu_pct_lbl = tk.Label(vu_row, text="0%", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, f_small, "bold"), width=5, anchor="e")
        vu_pct_lbl.pack(side="left", padx=(8, 0))
        vu_peak = {"val": 0.0}

        def _draw_vu(lv: float):
            if self._settings_root is not win:
                return
            try:
                lv = max(0.0, min(1.0, float(lv)))
                vu_peak["val"] = max(lv, vu_peak["val"] * 0.90)
                w = max(240, vu_canvas.winfo_width())
                h = 20
                vu_canvas.delete("all")
                segs = 28
                gap = 2
                sw_s = max(4, (w - (segs + 1) * gap) / segs)
                lit = int(round(lv * segs))
                pk_idx = int(round(vu_peak["val"] * segs)) - 1
                for i in range(segs):
                    x0 = gap + i * (sw_s + gap)
                    x1 = x0 + sw_s
                    ratio = (i + 1) / segs
                    if i < lit:
                        col = APPLE_RED if ratio > 0.85 else (APPLE_AMBER if ratio > 0.65 else APPLE_GREEN)
                    elif i == pk_idx and vu_peak["val"] > 0.05:
                        col = "#FFFFFF"
                    else:
                        col = "#24262E"
                    vu_canvas.create_rectangle(x0, 3, x1, h - 3, fill=col, outline="")
                pct = int(round(lv * 100))
                vu_pct_lbl.config(
                    text=f"{pct}%",
                    fg=APPLE_RED if pct > 85 else (APPLE_AMBER if pct > 65 else (APPLE_GREEN if pct > 5 else APPLE_SUB)),
                )
            except Exception:
                pass

        win.after(60, lambda: _draw_vu(0.0))

        def _test_mic():
            if not self.voice:
                return
            vu_peak["val"] = 0.0
            status_lbl.config(text="Test mikrofonu (6 s) — mów do mikrofonu (zielony=OK, żółty=głośno, czerwony=przester)", fg=APPLE_CYAN)
            self.voice.start_mic_vu_test(
                sel_in_id["id"],
                on_level=lambda lv: win.after(0, lambda x=lv: _draw_vu(x)) if self._settings_root is win else None,
                duration=6.0,
            )

        make_apple_btn(r_in, "🎙 Test", _test_mic, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6).pack(side="left")

        # --- Card 3: Arylic Audio Bridge ---
        v_ary_en = tk.BooleanVar(master=win, value=bool(cfg.get("arylic_enabled", False)))
        v_ary_v100 = tk.BooleanVar(master=win, value=bool(cfg.get("arylic_virtual_100", True)))
        v_ary_ip = tk.StringVar(master=win, value=str(cfg.get("arylic_ip", "") or ""))
        v_ary_phys = tk.StringVar(master=win, value=str(cfg.get("arylic_physical_device", "") or ""))

        _, _, ary_c = _make_scard(aud_body, "🔊 ARYLIC / ZEWNĘTRZNY DAC (100% PCM + GAŁKA 1:1)", APPLE_GREEN, toggle_var=v_ary_en)
        make_toggle_row(ary_c, "Utwórz wirtualne wyjście 100% PCM (PipeWire / VB-Cable)", v_ary_v100, font_size=f_body)[0].pack(fill="x", pady=(0, 8))

        ar_grid = tk.Frame(ary_c, bg=APPLE_CARD)
        ar_grid.pack(fill="x")
        ar_grid.columnconfigure(0, weight=1)
        ar_grid.columnconfigure(1, weight=2)
        _aip, _ = _add_field(ar_grid, 0, 0, "Adres IP Arylic", v_ary_ip.get())
        v_ary_ip = _aip
        f_dac = tk.Frame(ar_grid, bg=APPLE_CARD)
        f_dac.grid(row=0, column=1, sticky="ew", padx=(12, 0), pady=4)
        tk.Label(f_dac, text="Fizyczny DAC / wyjście USB", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w")
        ttk.Combobox(f_dac, textvariable=v_ary_phys, values=list(out_map.values()), font=(UI_FONT, f_body)).pack(fill="x", pady=(3, 0))

        def _apply_arylic_now():
            self.cfg["arylic_enabled"] = bool(v_ary_en.get())
            self.cfg["arylic_ip"] = v_ary_ip.get().strip()
            self.cfg["arylic_virtual_100"] = bool(v_ary_v100.get())
            self.cfg["arylic_physical_device"] = v_ary_phys.get().strip()
            disk = load_config(self._config_path)
            for k in ("arylic_enabled", "arylic_ip", "arylic_virtual_100", "arylic_physical_device"):
                disk[k] = self.cfg[k]
            save_config(disk, self._config_path)
            if not self.arylic:
                return
            status_lbl.config(text="Konfigurowanie wyjścia 100% i sprawdzanie Arylic...", fg=APPLE_CYAN)

            def _bg():
                ok, msg = self.arylic.setup_virtual_output_now() if v_ary_v100.get() else self.arylic.test_connection()
                if ok and v_ary_en.get():
                    self.arylic.start()

                def _done():
                    _refresh_outputs()
                    status_lbl.config(text=("✓ " if ok else "✕ ") + msg, fg=APPLE_GREEN if ok else APPLE_RED)

                if self._settings_root is not None:
                    win.after(0, _done)

            threading.Thread(target=_bg, daemon=True).start()

        make_apple_btn(ary_c, "Zastosuj i utwórz wyjście 100%", _apply_arylic_now, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6).pack(anchor="w", pady=(8, 0))

        def on_close():
            if self.voice:
                self.voice.stop_mic_vu_test()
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
            new_smap = dict(new_cfg.get("monitor_sync_map") or {})
            new_cals = dict(new_cfg.get("monitor_calibrations") or {})
            for k, rowv in mon_cal_vars.items():
                try:
                    mul_v = float(rowv["mul"].get() or 1.0)
                    off_v = int(round(float(rowv["off"].get() or 0)))
                    min_v = int(round(float(rowv["min"].get() or 0)))
                    max_v = int(round(float(rowv["max"].get() or 100)))
                except ValueError:
                    continue
                if k.startswith("mon:"):
                    mn = k[4:]
                    new_smap[mn] = bool(rowv["sync"].get())
                    new_cals[mn] = {"multiplier": mul_v, "offset": off_v, "min": min_v, "max": max_v}
                elif k == "wled":
                    new_cfg["ambilight_sync_brightness"] = bool(rowv["sync"].get())
                    new_cfg["wled_bri_multiplier"] = mul_v
                    new_cfg["wled_bri_offset"] = off_v
                    new_cfg["wled_bri_min"] = min_v
                    new_cfg["wled_bri_max"] = max_v
                elif k == "tv":
                    new_cfg["tv_sync_with_screens"] = bool(rowv["sync"].get())
                    new_cfg["tv_multiplier"] = mul_v
                    new_cfg["tv_offset"] = off_v
                    new_cfg["tv_min"] = min_v
                    new_cfg["tv_max"] = max_v

            new_cfg.update(
                {
                    "ha_enabled": bool(v_ha_en.get()),
                    "host": v_host.get().strip() or "192.168.1.70",
                    "port": port,
                    "user": v_user.get().strip(),
                    "password": v_pass.get(),
                    "ha_url": v_ha_url.get().strip(),
                    "ha_token": v_ha_tok.get().strip(),
                    "device_name": v_name.get().strip(),
                    "mqtt_namespace": v_ns.get().strip() or "auto",
                    "audio_keepalive": bool(v_ka.get()),
                    "remote_input": bool(v_rem.get()),
                    "notifications_enabled": bool(v_notif.get()),
                    "notifications_muted": bool(v_notif_mute.get()),
                    "notification_sounds": bool(v_notif_snd.get()),
                    "ambilight_enabled": bool(v_ambi_en.get()),
                    "ambilight_port": ambi_port,
                    "ambilight_fps": int(v_ambi_fps.get().strip() or "30"),
                    "ambilight_transport": v_ambi_tr.get().strip() or "webui",
                    "ambilight_usb_port": v_ambi_usb.get().strip(),
                    "ambilight_usb_baudrate": int(v_ambi_baud.get().strip() or "230400"),
                    "ambilight_wled_ip": v_ambi_ip.get().strip(),
                    "ambilight_auto_off_on_display_off": bool(v_ambi_off.get()),
                    "ambilight_auto_resume": bool(v_ambi_res.get()),
                    "sync_laptop_keys": bool(v_fn_sync.get()),
                    "monitor_sync_map": new_smap,
                    "monitor_calibrations": new_cals,
                    "tv_enabled": bool(v_tv_en.get()),
                    "tv_name": v_tv_name.get().strip() or "Telewizor",
                    "tv_ip": v_tv_ip.get().strip(),
                    "tv_user": v_tv_user.get().strip(),
                    "tv_pass": v_tv_pass.get(),
                    "tv_use_contrast_as_brightness": bool(v_tv_con_as_bri.get()),
                    "arylic_enabled": bool(v_ary_en.get()),
                    "arylic_ip": v_ary_ip.get().strip(),
                    "arylic_virtual_100": bool(v_ary_v100.get()),
                    "arylic_physical_device": v_ary_phys.get().strip(),
                    "voice_tts_enabled": bool(v_tts_en.get()),
                    "voice_assist_enabled": bool(v_ast_en.get()),
                    "voice_output_device": sel_out_id["id"],
                    "voice_input_device": sel_in_id["id"],
                    "voice_pipeline_id": v_pipe_id["id"],
                    "voice_pipeline_name": v_pipe_name.get().strip(),
                    "enabled_sensors": {sid: bool(v.get()) for sid, v in ha_sensor_vars.items()},
                    "ui_sensors": {sid: bool(v.get()) for sid, v in ui_sensor_vars.items()},
                    "sensor_default_max_age": max(1, int(float(v_def_age.get().strip() or "30"))),
                    "sensor_overrides": _collect_sensor_overrides(),
                }
            )
            save_config(new_cfg, self._config_path)
            self.backend.set_autostart_enabled(bool(v_auto.get()))
            on_close()
            threading.Thread(target=self._on_restart, daemon=True).start()

        if self._on_quit is not None:
            make_apple_btn(
                brow, "⏻ Zakończ DeskLink",
                lambda: (on_close(), self._on_quit()),
                bg="#362124", hover_bg="#4D292D", fg=APPLE_RED, font=(UI_FONT_SEMI, f_small), padx=12, pady=7,
            ).pack(side="left")

        make_apple_btn(brow, "✓ Zapisz i uruchom ponownie", on_save, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, f_body), padx=18, pady=7).pack(side="right")
        make_apple_btn(brow, "Anuluj", on_close, bg=APPLE_ELEV, font=(UI_FONT_SEMI, f_body), padx=16, pady=7).pack(side="right", padx=(0, 8))

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda _e: on_close())
        _select_tab(initial_tab)
        win.update_idletasks()
        sw_s, sh_s = win.winfo_screenwidth(), win.winfo_screenheight()
        w_w = min(980, max(820, sw_s - 60))
        w_h = min(720, max(600, sh_s - 80))
        win.geometry(f"{w_w}x{w_h}")
        win.minsize(780, 560)
        win.after(40, win.focus_force)

    # ------------------------------------------------------------------
    # Multi-Tab Advanced Monitor (DDC/CI) + Paired LAN TV Panel
    # ------------------------------------------------------------------
    def _show_advanced(self, initial_target: Optional[str] = None) -> None:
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
            0x01: "sRGB", 0x02: "Native", 0x04: "5000K", 0x05: "6500K (Std)",
            0x06: "7500K", 0x07: "8200K", 0x08: "9300K", 0x0B: "User",
        }

        win = tk.Toplevel(self._tk_root)
        self._advanced_root = win
        win.title(f"DeskLink — Opcje ekranów (DDC/CI i TV) — {self.mqtt_agent.identity['hostname']}")
        win.configure(bg=APPLE_BG)
        win.attributes("-topmost", True)
        win.resizable(True, True)

        hdr = tk.Frame(win, bg=APPLE_BG)
        hdr.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(hdr, text="🎛 Opcje zaawansowane ekranów (DDC/CI i TV)", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 12)).pack(side="left")
        status_var = tk.StringVar(master=win, value="Odczytywanie monitorów DDC/CI...")
        tk.Label(win, textvariable=status_var, fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 8)).pack(anchor="w", padx=14, pady=(0, 6))

        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=14, pady=(0, 12))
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

        def _render(mons):
            if self._advanced_root is None:
                return
            for tab_id in nb.tabs():
                nb.forget(tab_id)

            select_idx = 0
            tab_idx = 0

            for mon in mons:
                tab = tk.Frame(nb, bg=APPLE_BG)
                nb.add(tab, text=f"🖥 {mon.name}")
                if initial_target and initial_target.lower() in mon.name.lower():
                    select_idx = tab_idx
                tab_idx += 1

                m_idx = mon.index
                caps = mon.vcp_caps
                vals = mon.values
                col_l = tk.Frame(tab, bg=APPLE_BG)
                col_r = tk.Frame(tab, bg=APPLE_BG)
                col_l.pack(side="left", fill="both", expand=True, padx=(4, 6), pady=6)
                col_r.pack(side="left", fill="both", expand=True, padx=(6, 4), pady=6)

                def _add_vcp_sld(parent, code: int, label: str, accent: str):
                    if code not in vals:
                        return
                    cur_v, max_v = vals[code]
                    row = tk.Frame(parent, bg=APPLE_CARD)
                    row.pack(fill="x", padx=10, pady=4)
                    pct = max(0, min(100, int(round(cur_v * 100 / max(1, max_v)))))
                    vv = tk.StringVar(master=win, value=f"{pct}%")
                    top = tk.Frame(row, bg=APPLE_CARD)
                    top.pack(fill="x")
                    tk.Label(top, text=label, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
                    tk.Label(top, textvariable=vv, fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="right")

                    def _chg(iv):
                        vv.set(f"{iv}%")
                        _sched_vcp(m_idx, code, int(round(iv * max(1, max_v) / 100.0)))

                    ApplePillSlider(row, value=pct, accent=accent, bg=APPLE_CARD, height=20, on_change=_chg).pack(fill="x", pady=(2, 4))

                c_img = tk.Frame(col_l, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
                c_img.pack(fill="x", pady=(0, 8))
                tk.Label(c_img, text="OBRAZ", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 2))
                _add_vcp_sld(c_img, 0x10, "Jasność (0x10)", APPLE_AMBER)
                _add_vcp_sld(c_img, 0x12, "Kontrast (0x12)", APPLE_CYAN)
                _add_vcp_sld(c_img, 0x62, "Głośność monitora (0x62)", APPLE_BLUE)

                if 0x60 in caps:
                    c_in = tk.Frame(col_l, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
                    c_in.pack(fill="x", pady=(0, 8))
                    tk.Label(c_in, text="ŹRÓDŁO WEJŚCIA (0x60)", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 4))
                    g = tk.Frame(c_in, bg=APPLE_CARD)
                    g.pack(fill="x", padx=10, pady=(0, 8))
                    for i_opt, v_opt in enumerate(caps[0x60] or [0x0F, 0x11, 0x12]):
                        make_apple_btn(
                            g, VCP_INPUT_NAMES.get(v_opt, f"0x{v_opt:02X}"),
                            lambda vo=v_opt: threading.Thread(target=self.backend.ddc_set_vcp, args=(m_idx, 0x60, vo), daemon=True).start(),
                            font=(UI_FONT_SEMI, 8), padx=6, pady=4,
                        ).pack(side="left", expand=True, fill="x", padx=2)

                c_col = tk.Frame(col_r, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
                c_col.pack(fill="x", pady=(0, 8))
                tk.Label(c_col, text="KOLORY RGB", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 2))
                _add_vcp_sld(c_col, 0x16, "Red Gain (0x16)", APPLE_RED)
                _add_vcp_sld(c_col, 0x18, "Green Gain (0x18)", APPLE_GREEN)
                _add_vcp_sld(c_col, 0x1A, "Blue Gain (0x1A)", APPLE_BLUE)
                if 0x14 in caps:
                    g2 = tk.Frame(c_col, bg=APPLE_CARD)
                    g2.pack(fill="x", padx=10, pady=(2, 8))
                    for v_opt in (caps[0x14] or [0x05, 0x08])[:4]:
                        make_apple_btn(
                            g2, VCP_COLOR_NAMES.get(v_opt, f"0x{v_opt:02X}"),
                            lambda vo=v_opt: threading.Thread(target=self.backend.ddc_set_vcp, args=(m_idx, 0x14, vo), daemon=True).start(),
                            font=(UI_FONT_SEMI, 8), padx=5, pady=4,
                        ).pack(side="left", expand=True, fill="x", padx=2)

            # Paired LAN TV tab (JointSpace picture settings!)
            if self.tv_ctrl and self.tv_ctrl.enabled:
                tv_name = str(self.cfg.get("tv_name") or "Telewizor")
                ttab = tk.Frame(nb, bg=APPLE_BG)
                nb.add(ttab, text=f"📺 {tv_name}")
                if initial_target and initial_target.lower() in tv_name.lower():
                    select_idx = tab_idx
                tab_idx += 1

                tcard = tk.Frame(ttab, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
                tcard.pack(fill="x", padx=8, pady=8)
                tk.Label(tcard, text=f"PARAMETRY OBRAZU TV ({self.cfg.get('tv_ip')})", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=12, pady=(8, 4))

                for lbl_t, cur_v, mx_v, accent, fn in [
                    ("Kontrast OLED", self.state["tv_contrast"], 100, APPLE_CYAN, self.tv_ctrl.set_contrast),
                    ("Jasność", self.state["tv_brightness"], 100, APPLE_AMBER, self.tv_ctrl.set_brightness),
                    ("Kolor", self.state.get("tv_color", 50), 100, APPLE_GREEN, self.tv_ctrl.set_color),
                    ("Ostrość (0–10)", int(self.state.get("tv_sharpness", 2)) * 10, 100, APPLE_BLUE, lambda v: self.tv_ctrl.set_sharpness(round(v / 10))),
                ]:
                    r = tk.Frame(tcard, bg=APPLE_CARD)
                    r.pack(fill="x", padx=12, pady=4)
                    vv = tk.StringVar(master=win, value=f"{cur_v}%")
                    top = tk.Frame(r, bg=APPLE_CARD)
                    top.pack(fill="x")
                    tk.Label(top, text=lbl_t, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
                    tk.Label(top, textvariable=vv, fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="right")

                    def _tchg(iv, vvar=vv, f=fn):
                        vvar.set(f"{iv}%")
                        threading.Thread(target=f, args=(iv,), daemon=True).start()

                    ApplePillSlider(r, value=cur_v, accent=accent, bg=APPLE_CARD, height=20, on_change=_tchg).pack(fill="x", pady=(2, 4))

            if tab_idx == 0:
                status_var.set("Nie wykryto monitora DDC/CI ani sparowanego TV.")
            else:
                status_var.set(f"Wykryto {tab_idx} ekran(ów) z opcjami zaawansowanymi.")
                try:
                    nb.select(select_idx)
                except Exception:
                    pass

        def _load():
            status_var.set("Odczytywanie monitorów DDC/CI...")
            threading.Thread(
                target=lambda: win.after(0, lambda m=self.backend.ddc_probe_monitors(): _render(m)) if self._advanced_root else None,
                daemon=True,
            ).start()

        make_apple_btn(hdr, "↻ Odśwież", _load, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="right")

        def on_close():
            self._advanced_root = None
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda _e: on_close())
        win.geometry("760x480")
        _load()
        win.focus_force()
