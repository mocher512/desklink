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
    MONO_FONT,
    UI_FONT,
    UI_FONT_SEMI,
    make_apple_btn,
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

        # === 3. PODŚWIETLENIE LED (WLED / HYPERHDR) — kompaktowy nagłówek w jednej linii ===
        ambi_mode_btns: dict[str, tk.Label] = {}
        if self.ambilight.enabled:
            ambi_card = tk.Frame(outer, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            ambi_card.pack(fill="x", padx=12, pady=(0, 4))
            ahdr = tk.Frame(ambi_card, bg=APPLE_CARD)
            ahdr.pack(fill="x", padx=10, pady=(5, 4))
            tk.Label(ahdr, text="PODŚWIETLENIE LED", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(side="left")
            make_apple_btn(
                ahdr, "↻",
                lambda: threading.Thread(target=self.ambilight.restart, daemon=True).start(),
                bg=APPLE_ELEV, fg=APPLE_AMBER, padx=6, pady=1, font=(UI_FONT_SEMI, 8),
            ).pack(side="right", padx=(4, 0))
            make_apple_btn(
                ahdr, f"⚙ :{self.ambilight.port}",
                lambda: webbrowser.open(f"http://127.0.0.1:{self.ambilight.port}"),
                bg=APPLE_ELEV, fg=APPLE_CYAN, padx=6, pady=1, font=(UI_FONT_SEMI, 8),
            ).pack(side="right")

            short_labels = {
                "Ekran (Ambilight)": "🖥 Ekran", "Tęcza": "🌈 Tęcza", "Świeczka": "🕯 Świeczka",
                "Ciepły biały": "☀ Ciepły", "Neutralny biały": "💡 Biały", "Błękit": "🔵 Błękit",
                "Fiolet": "🟣 Fiolet", "Czerwony": "🔴 Czerw.", "Zielony": "🟢 Zielony",
            }
            pgrid = tk.Frame(ambi_card, bg=APPLE_CARD)
            pgrid.pack(fill="x", padx=10, pady=(0, 6))
            for idx_m, m_name in enumerate(AMBILIGHT_MODES):
                r, c = divmod(idx_m, 3)
                b = make_apple_btn(
                    pgrid, short_labels.get(m_name, m_name),
                    lambda mn=m_name: threading.Thread(target=self.ambilight.set_mode, args=(mn,), daemon=True).start(),
                    bg=APPLE_ELEV, press_bg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=4, pady=2,
                )
                b.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 3, 0))
                pgrid.columnconfigure(c, weight=1)
                ambi_mode_btns[m_name] = b

        # === 4. DŹWIĘK I MEDIA (below WLED presets!) ===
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

        # === 5. JASNOŚĆ EKRANÓW, TV I WLED (per-monitor sync checkboxes + live synced sliders + per-monitor DDC/CI) ===
        bri_card = make_card("JASNOŚĆ EKRANÓW I WLED", "⚙ Mnożniki ›", lambda: _open_tab(2))
        has_tv = bool(self.tv_ctrl and self.tv_ctrl.has_tv) or bool((self.cfg.get("tv_mqtt_prefix") or "").strip())
        tv_only = has_tv and not self.state["has_laptop"] and not self.state["has_ext"]

        s_all = l_all = None
        s_tv = l_tv = None
        s_ambi_bri = l_ambi_bri = None
        ambi_lock_btn = None
        mon_sliders: dict[str, tuple[ApplePillSlider, tk.StringVar]] = {}

        _reposition_cb = {"fn": None}
        if not tv_only:
            s_all, l_all, all_lbox = add_slider(
                bri_card, "all", "☀ Wszystkie", self.state["bri_all"], APPLE_AMBER,
                lambda v: self.brightness.set_brightness_target("all", v),
            )
            mons = self.backend.list_monitors()
            mon_expanded = {"open": False}
            mon_details = tk.Frame(bri_card, bg=APPLE_CARD)

            if mons:
                exp_btn = make_apple_btn(
                    all_lbox, f"▸ Ekrany ({len(mons)})", lambda: None,
                    bg="#263040", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=6, pady=1,
                )
                exp_btn.pack(side="left", padx=(6, 0))

                def _toggle_mons():
                    mon_expanded["open"] = not mon_expanded["open"]
                    if mon_expanded["open"]:
                        mon_details.pack(fill="x", after=prow)
                        exp_btn.config(text=f"▾ Ekrany ({len(mons)})")
                    else:
                        mon_details.pack_forget()
                        exp_btn.config(text=f"▸ Ekrany ({len(mons)})")
                    if _reposition_cb["fn"] is not None:
                        root.after(15, _reposition_cb["fn"])

                exp_btn.bind("<Button-1>", lambda _e: _toggle_mons())

            prow = tk.Frame(bri_card, bg=APPLE_CARD)
            prow.pack(fill="x", padx=10, pady=(0, 5))
            for idx_p, p in enumerate((20, 50, 80, 100)):
                def _do_preset(val=p):
                    last_edit["all"] = time.monotonic()
                    s_all.set(val)
                    l_all.set(f"{val}%")
                    threading.Thread(target=self.brightness.set_brightness_target, args=("all", val), daemon=True).start()

                make_apple_btn(prow, f"{p}%", _do_preset, bg=APPLE_ELEV, press_bg=APPLE_AMBER, font=(UI_FONT_SEMI, 8), padx=4, pady=2).pack(
                    side="left", expand=True, fill="x", padx=(0 if idx_p == 0 else 4, 0)
                )

            # Individual monitor rows (collapsed by default for compact height — click "▸ Ekrany" to expand!)
            smap = self.cfg.setdefault("monitor_sync_map", {})
            mvals = self.state.get("monitor_values") or {}
            for m in mons:
                init_mv = int(mvals.get(m.name, self.state["bri_laptop"] if m.is_internal else self.state["bri_ext"]))
                m_key = f"mon:{m.name}"
                last_edit[m_key] = 0.0
                msld, mvar, mlbox = add_slider(
                    mon_details, m_key, None, init_mv, "#FFD60A" if m.is_internal else "#FFB340",
                    lambda v, mn=m.name: self.brightness.set_brightness_target(mn, v),
                )
                mon_sliders[m.name] = (msld, mvar)
                sync_var = tk.BooleanVar(master=root, value=bool(smap.get(m.name, True)))

                def _toggle_msync(mn=m.name, sv=sync_var):
                    smap[mn] = bool(sv.get())
                    disk = load_config(self._config_path)
                    disk["monitor_sync_map"] = dict(smap)
                    save_config(disk, self._config_path)

                tk.Checkbutton(
                    mlbox, variable=sync_var, command=_toggle_msync,
                    bg=APPLE_CARD, fg=APPLE_GREEN, selectcolor=APPLE_ELEV,
                    activebackground=APPLE_CARD, highlightthickness=0, bd=0,
                ).pack(side="left", padx=(0, 3))
                tk.Label(mlbox, text="Ekran laptopa" if m.is_internal else m.name, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left")
                if not m.is_internal:
                    make_apple_btn(
                        mlbox, "DDC/CI", lambda mn=m.name: (self._close_popup(), self.open_advanced(mn)),
                        bg="#263040", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1,
                    ).pack(side="left", padx=(5, 0))

        # TV slider (shown when paired/configured)
        if has_tv:
            tv_label = str(self.cfg.get("tv_name") or "Telewizor").strip()
            use_con = bool(self.cfg.get("tv_use_contrast_as_brightness", True))
            init_tv = self.state["tv_contrast"] if use_con else self.state["tv_brightness"]
            s_tv, l_tv, tv_lbox = add_slider(
                bri_card, "tv", None, init_tv, APPLE_CYAN,
                lambda v: (self.tv_ctrl.set_effective_brightness(v) if self.tv_ctrl else self.mqtt_agent.set_tv_contrast(v)),
            )
            tk.Label(tv_lbox, text=f"📺 {tv_label}", fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left")
            if self.tv_ctrl and self.tv_ctrl.enabled:
                make_apple_btn(
                    tv_lbox, "TV", lambda tn=tv_label: (self._close_popup(), self.open_advanced(tn)),
                    bg="#263040", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1,
                ).pack(side="left", padx=(5, 0))
            if tv_only:
                tv_prow = tk.Frame(bri_card, bg=APPLE_CARD)
                tv_prow.pack(fill="x", padx=10, pady=(0, 6))
                for idx_tp, tp in enumerate((25, 50, 75, 100)):
                    make_apple_btn(
                        tv_prow, f"{tp}%",
                        lambda val=tp: threading.Thread(
                            target=(self.tv_ctrl.set_effective_brightness if self.tv_ctrl else self.mqtt_agent.set_tv_contrast),
                            args=(val,), daemon=True,
                        ).start(),
                        bg=APPLE_ELEV, press_bg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=4, pady=3,
                    ).pack(side="left", expand=True, fill="x", padx=(0 if idx_tp == 0 else 4, 0))

        # WLED Brightness slider with lock pill
        if self.ambilight.enabled:
            def _on_ambi_bri_commit(val):
                if self.state.get("ambilight_sync_brightness", True):
                    self.ambilight.set_sync_brightness(False)
                self.ambilight.set_brightness(val)

            s_ambi_bri, l_ambi_bri, ambi_lbox = add_slider(
                bri_card, "ambi_bri", None, self.state["ambilight_brightness"], APPLE_CYAN, _on_ambi_bri_commit
            )
            tk.Label(ambi_lbox, text="💡 Jasność WLED", fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left")
            ambi_lock_btn = make_apple_btn(
                ambi_lbox, "🔒 Z ekranem",
                lambda: threading.Thread(target=self.ambilight.set_sync_brightness, args=(not self.state["ambilight_sync_brightness"],), daemon=True).start(),
                bg="#1E2F3B", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1,
            )
            ambi_lock_btn.pack(side="left", padx=(5, 0))

        # === 6. TRYBY (Auto + WLED) ===
        mode_card = make_card("TRYBY")
        mgrid = tk.Frame(mode_card, bg=APPLE_CARD)
        mgrid.pack(fill="x", padx=10, pady=(0, 8))

        def _tile_style(active: bool, accent: str):
            return (accent, accent, APPLE_PRESS, "#FFFFFF") if active else (APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_SUB)

        def _toggle_notif_mute():
            nxt = not bool(self.state.get("notifications_muted", False))
            self.state["notifications_muted"] = nxt
            self.cfg["notifications_muted"] = nxt
            disk = load_config(self._config_path)
            disk["notifications_muted"] = nxt
            save_config(disk, self._config_path)
            self.mqtt_agent.publish_state("notifications_muted", "ON" if nxt else "OFF", True)
            self.mqtt_agent._on_ui_refresh()

        notif_btn = None
        auto_btn = make_apple_btn(
            mgrid, "☀ Auto (HA)",
            lambda: threading.Thread(target=self.brightness.set_auto_brightness, args=(not self.state["auto_brightness"], False), daemon=True).start(),
            font=(UI_FONT_SEMI, 8), padx=4, pady=5,
        )

        led_btn = grab_btn = None
        if self.ambilight.enabled:
            auto_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))
            led_btn = make_apple_btn(
                mgrid, "💡 Taśma LED",
                lambda: threading.Thread(target=self.ambilight.set_enabled_state, args=(not self.state["ambilight_on"],), daemon=True).start(),
                font=(UI_FONT_SEMI, 8), padx=4, pady=5,
            )
            led_btn.grid(row=0, column=1, sticky="ew", padx=3)
            grab_btn = make_apple_btn(
                mgrid, "🖥 Śledź ekran",
                lambda: threading.Thread(target=self.ambilight.set_grabber, args=(not self.state["ambilight_grabber"],), daemon=True).start(),
                font=(UI_FONT_SEMI, 8), padx=4, pady=5,
            )
            grab_btn.grid(row=0, column=2, sticky="ew", padx=(3, 0))
            mgrid.columnconfigure(0, weight=1)
            mgrid.columnconfigure(1, weight=1)
            mgrid.columnconfigure(2, weight=1)
        else:
            auto_btn.grid(row=0, column=0, sticky="ew")
            mgrid.columnconfigure(0, weight=1)

        # === 6B. SZYBKIE AKCJE HA: ASYSTENT GŁOSOWY + WYCISZENIE POWIADOMIEŃ ===
        quick_row = tk.Frame(outer, bg=APPLE_BG)
        quick_row.pack(fill="x", padx=12, pady=(0, 6))

        def _trigger_voice_btn():
            if self.voice and self.voice.assist_enabled:
                threading.Thread(target=self.voice.trigger_assist_listen, daemon=True).start()
            else:
                self._close_popup()
                self.open_settings(3)

        assist_quick_btn = make_apple_btn(
            quick_row, "🎙 Wywołaj Asystenta HA", _trigger_voice_btn,
            bg="#1E2F3B", hover_bg="#263D4E", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=8, pady=6,
        )
        assist_quick_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))

        mute_quick_btn = make_apple_btn(
            quick_row, "🔔 Powiadomienia AKTYWNE", _toggle_notif_mute,
            bg=APPLE_CARD, hover_bg=APPLE_ELEV, fg=APPLE_TEXT, font=(UI_FONT_SEMI, 8), padx=8, pady=6,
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

            auto_btn._set_colors(*_tile_style(self.state["auto_brightness"], APPLE_GREEN))
            auto_btn.config(text="☀ Auto (HA) · WŁ" if self.state["auto_brightness"] else "☀ Auto (HA) · WYŁ")
            if notif_btn is not None:
                muted = bool(self.state.get("notifications_muted", False))
                notif_btn._set_colors(*_tile_style(not muted, APPLE_GREEN if not muted else APPLE_AMBER))
                notif_btn.config(text="🔕 Wyciszone" if muted else "🔔 Powiad. · WŁ")

            if led_btn is not None:
                led_btn._set_colors(*_tile_style(self.state["ambilight_on"], APPLE_AMBER))
                led_btn.config(text="💡 LED · WŁ" if self.state["ambilight_on"] else "💡 LED · WYŁ")
            if grab_btn is not None:
                grab_btn._set_colors(*_tile_style(self.state["ambilight_grabber"], APPLE_CYAN))
                grab_btn.config(text="🖥 Ekran · WŁ" if self.state["ambilight_grabber"] else "🖥 Ekran · WYŁ")
            if ambi_lock_btn is not None:
                linked = bool(self.state["ambilight_sync_brightness"])
                mul = float(self.cfg.get("wled_bri_multiplier", 1.0) or 1.0)
                ambi_lock_btn._set_colors("#1B3647" if linked else APPLE_ELEV, "#224459", APPLE_PRESS, APPLE_CYAN if linked else APPLE_SUB)
                ambi_lock_btn.config(text=f"🔒 Z ekranem (×{mul:.1f})" if linked else "🔓 Oddzielnie")

            cur_mode = self.state.get("ambilight_mode", "Ekran (Ambilight)")
            for m_name, btn in ambi_mode_btns.items():
                if m_name == cur_mode and self.state["ambilight_on"]:
                    btn._set_colors(APPLE_CYAN, APPLE_CYAN, APPLE_PRESS, "#FFFFFF")
                else:
                    btn._set_colors(APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_TEXT)

            if self.state["keep_awake"]:
                awake_btn._set_style("#142D4C", "#70D6FF", APPLE_BLUE, thick=2)
            else:
                awake_btn._set_style(APPLE_ELEV, APPLE_SUB, APPLE_BORDER, thick=1)

            # Sync quick HA Assist + Notifications Mute buttons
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
                mute_quick_btn.config(text="🔕 Powiadomienia WYCISZONE")
                mute_quick_btn._set_colors("#3A1D1D", "#4D2525", APPLE_PRESS, APPLE_RED)
            else:
                mute_quick_btn.config(text="🔔 Wycisz powiadomienia")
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
                    s_all.set(self.state["bri_all"])
                    l_all.set(f"{self.state['bri_all']}%")
                # Live-sync EVERY individual monitor slider!
                mvals = self.state.get("monitor_values") or {}
                for mn, (msld, mvar) in mon_sliders.items():
                    if (now - last_edit.get(f"mon:{mn}", 0.0)) > 1.2:
                        mv = mvals.get(mn)
                        if mv is not None:
                            msld.set(mv)
                            mvar.set(f"{mv}%")
                if s_tv is not None and (now - last_edit["tv"]) > 1.2:
                    use_con = bool(self.cfg.get("tv_use_contrast_as_brightness", True))
                    tvv = self.state["tv_contrast"] if use_con else self.state["tv_brightness"]
                    s_tv.set(tvv)
                    l_tv.set(f"{tvv}%")
                if s_ambi_bri is not None and (now - last_edit["ambi_bri"]) > 1.2:
                    s_ambi_bri.set(self.state["ambilight_brightness"])
                    l_ambi_bri.set(f"{self.state['ambilight_brightness']}%")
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
    # 4-Tab Settings Window: Ogólne i HA | Czujniki | Oświetlenie i ekrany | Dźwięk i Asystent HA
    # ------------------------------------------------------------------
    def _show_settings(self, initial_tab: int = 0) -> None:
        if self._tk_root is None:
            return
        if self._settings_root is not None:
            try:
                self._settings_root.lift()
                self._settings_root.focus_force()
                for w in self._settings_root.winfo_children():
                    if w.winfo_class() == "TNotebook":
                        w.select(initial_tab)
                        break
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

        f_body = 11 if sys.platform != "win32" else 10
        style = ttk.Style(win)
        style.theme_use("clam")
        style.configure("DL.TNotebook", background=APPLE_BG, borderwidth=0)
        style.configure(
            "DL.TNotebook.Tab", background=APPLE_CARD, foreground="#D0D0D8",
            padding=[18, 10], font=(UI_FONT_SEMI, 10, "bold"), borderwidth=0,
        )
        style.map(
            "DL.TNotebook.Tab",
            background=[("selected", APPLE_BLUE), ("active", APPLE_ELEV)],
            foreground=[("selected", "#FFFFFF"), ("active", "#FFFFFF")],
        )
        style.configure("DL.TCheckbutton", background=APPLE_BG, foreground=APPLE_TEXT, font=(UI_FONT, f_body))
        style.map("DL.TCheckbutton", background=[("active", APPLE_BG)], indicatorcolor=[("selected", APPLE_GREEN), ("!selected", APPLE_ELEV)])
        style.configure("TCombobox", fieldbackground=APPLE_ELEV, background=APPLE_ELEV, foreground=APPLE_TEXT, arrowcolor=APPLE_TEXT, padding=5)

        tk.Label(win, text="⚙ Ustawienia DeskLink", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 15, "bold")).pack(anchor="w", padx=18, pady=(14, 6))
        brow = tk.Frame(win, bg=APPLE_BG)
        brow.pack(side="bottom", fill="x", padx=14, pady=(6, 10))
        status_lbl = tk.Label(win, text="", fg=APPLE_GREEN, bg=APPLE_BG, font=(UI_FONT_SEMI, 9))
        status_lbl.pack(side="bottom", anchor="w", padx=14)

        nb = ttk.Notebook(win, style="DL.TNotebook")
        nb.pack(fill="both", expand=True, padx=14, pady=(2, 4))

        tab_gen = tk.Frame(nb, bg=APPLE_BG)
        tab_sens = tk.Frame(nb, bg=APPLE_BG)
        tab_light = tk.Frame(nb, bg=APPLE_BG)
        tab_audio = tk.Frame(nb, bg=APPLE_BG)
        nb.add(tab_gen, text="Ogólne i HA")
        nb.add(tab_sens, text="Czujniki (Apka / HA)")
        nb.add(tab_light, text="Oświetlenie i ekrany")
        nb.add(tab_audio, text="🔊 Dźwięk i Asystent HA")

        # ================================================================
        # TAB 1: OGÓLNE I HA (scrollable so nothing is ever clipped on 14" HiDPI!)
        # ================================================================
        def _make_scroll_tab(tab_frame):
            cv = tk.Canvas(tab_frame, bg=APPLE_BG, highlightthickness=0)
            sbar = ttk.Scrollbar(tab_frame, orient="vertical", command=cv.yview)
            body = tk.Frame(cv, bg=APPLE_BG)
            body.bind("<Configure>", lambda _e: cv.configure(scrollregion=cv.bbox("all")))
            win_id = cv.create_window((0, 0), window=body, anchor="nw")
            cv.bind("<Configure>", lambda e: cv.itemconfig(win_id, width=e.width))
            cv.configure(yscrollcommand=sbar.set)
            cv.pack(side="left", fill="both", expand=True)
            sbar.pack(side="right", fill="y")
            def _on_wheel(ev):
                delta = -1 if (getattr(ev, "delta", 0) > 0 or getattr(ev, "num", 0) == 4) else 1
                cv.yview_scroll(delta * 2, "units")
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                cv.bind(seq, _on_wheel)
                body.bind(seq, _on_wheel)
            return body

        gen_body = _make_scroll_tab(tab_gen)
        v_ha_en = tk.BooleanVar(master=win, value=bool(cfg.get("ha_enabled", True)))
        ttk.Checkbutton(
            gen_body,
            text="Włącz integrację z Home Assistant (MQTT) — bez niej działa 100% lokalnie",
            variable=v_ha_en, style="DL.TCheckbutton",
        ).pack(anchor="w", padx=12, pady=(8, 4))

        form = tk.Frame(gen_body, bg=APPLE_BG)
        form.pack(fill="x", padx=12, pady=2)
        form.columnconfigure(0, weight=3)
        form.columnconfigure(1, weight=2)

        def add_field(parent, row, col, label, value, show=None):
            f = tk.Frame(parent, bg=APPLE_BG)
            f.grid(row=row, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0), pady=2)
            tk.Label(f, text=label, fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 8)).pack(anchor="w")
            var = tk.StringVar(master=win, value=str(value))
            ent = tk.Entry(
                f, textvariable=var, bg=APPLE_CARD, fg=APPLE_TEXT, insertbackground=APPLE_TEXT,
                relief="flat", highlightthickness=1, highlightbackground=APPLE_BORDER, font=(UI_FONT, 9), show=show or "",
            )
            ent.pack(fill="x", ipady=3, pady=(1, 0))
            return var, ent

        v_host, _ = add_field(form, 0, 0, "Broker MQTT (IP / host)", cfg.get("host", "192.168.1.70"))
        v_port, _ = add_field(form, 0, 1, "Port MQTT", cfg.get("port", 1883))
        v_user, _ = add_field(form, 1, 0, "Użytkownik MQTT", cfg.get("user", ""))
        v_pass, _ = add_field(form, 1, 1, "Hasło MQTT", cfg.get("password", ""), show="•")
        v_ha_url, _ = add_field(form, 2, 0, "URL Home Assistanta (do Asystenta głosowego)", cfg.get("ha_url", ""))
        v_ha_tok, _ = add_field(form, 2, 1, "Token HA (Long-Lived Access Token)", cfg.get("ha_token", ""), show="•")
        v_name, _ = add_field(form, 3, 0, "Nazwa komputera", cfg.get("device_name", ""))
        v_ns, _ = add_field(form, 3, 1, "Prefix MQTT (auto / winlink / desklink)", cfg.get("mqtt_namespace", "auto"))

        v_auto = tk.BooleanVar(master=win, value=self.backend.get_autostart_enabled())
        v_ka = tk.BooleanVar(master=win, value=bool(cfg.get("audio_keepalive", True)))
        v_rem = tk.BooleanVar(master=win, value=bool(cfg.get("remote_input", True)))
        v_notif = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_enabled", True)))
        v_notif_mute = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_muted", False)))
        v_notif_snd = tk.BooleanVar(master=win, value=bool(cfg.get("notification_sounds", True)))

        for txt, var in [
            ("Uruchamiaj automatycznie przy starcie systemu", v_auto),
            ("Audio Keep-Alive (brak opóźnienia DAC po pauzie)", v_ka),
            ("Zdalny Touchpad i Klawiatura (serwer WWW :8765)", v_rem),
            ("Powiadomienia z Home Assistant (toasty / komunikaty)", v_notif),
            ("🔕 Wycisz powiadomienia (Nie przeszkadzać)", v_notif_mute),
            ("Dźwięki powiadomień", v_notif_snd),
        ]:
            ttk.Checkbutton(gen_body, text=txt, variable=var, style="DL.TCheckbutton").pack(anchor="w", padx=12, pady=2)

        gen_btns = tk.Frame(gen_body, bg=APPLE_BG)
        gen_btns.pack(fill="x", padx=12, pady=(8, 10))
        make_apple_btn(
            gen_btns, f"🌐 Otwórz Touchpad (:{cfg.get('remote_port', 8765)})",
            lambda: webbrowser.open(f"http://{self.state.get('ip') or '127.0.0.1'}:{cfg.get('remote_port', 8765)}"),
            bg=APPLE_CARD, fg=APPLE_BLUE, font=(UI_FONT_SEMI, 8), padx=8, pady=5,
        ).pack(side="left", padx=(0, 6))
        make_apple_btn(
            gen_btns, "🔔 Testuj powiadomienie",
            lambda: threading.Thread(
                target=self.mqtt_agent.notifier.handle_notify,
                args=('{"title":"DeskLink","message":"Test powiadomienia!","sound":"chime","popup":true,"duration":4}',),
                daemon=True,
            ).start(),
            bg=APPLE_CARD, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=8, pady=5,
        ).pack(side="left", padx=(0, 6))
        if self._on_quit is not None:
            make_apple_btn(
                gen_btns, "Zakończ DeskLink",
                lambda: (on_close(), self._on_quit()),
                bg="#362124", fg=APPLE_RED, font=(UI_FONT_SEMI, 8), padx=8, pady=5,
            ).pack(side="right")

        # ================================================================
        # TAB 2: CZUJNIKI — 2 INDEPENDENT CHECKBOXES (Podgląd w apce vs Do HA)
        # ================================================================
        top_s = tk.Frame(tab_sens, bg=APPLE_BG)
        top_s.pack(fill="x", padx=10, pady=(6, 4))
        tk.Label(
            top_s,
            text="Wysyła cyklicznie co [Co ile s]. Gdy zaznaczysz ⚡ Skok, wyśle natychmiast po zmianie wartości o min. Δ.",
            fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 9),
        ).pack(anchor="w")

        # Global polling frequency bar at the top of Sensors tab
        g_freq = tk.Frame(tab_sens, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        g_freq.pack(fill="x", padx=12, pady=(2, 6))
        tk.Label(g_freq, text="⏱ Globalna częstotliwość wysyłki [s]:", fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="left", padx=(10, 6), pady=7)
        v_def_age = tk.StringVar(master=win, value=str(cfg.get("sensor_default_max_age", 30)))
        tk.Entry(g_freq, textvariable=v_def_age, bg=APPLE_ELEV, fg=APPLE_TEXT, insertbackground=APPLE_TEXT, relief="flat", width=6, font=(MONO_FONT, 10)).pack(side="left", padx=4, pady=6)

        s_btns = tk.Frame(tab_sens, bg=APPLE_BG)
        s_btns.pack(fill="x", padx=12, pady=(0, 6))

        ui_sensor_vars: dict[str, tk.BooleanVar] = {}
        ha_sensor_vars: dict[str, tk.BooleanVar] = {}
        age_sensor_vars: dict[str, tk.StringVar] = {}
        fast_sensor_vars: dict[str, tk.BooleanVar] = {}
        delta_sensor_vars: dict[str, tk.StringVar] = {}
        sensor_val_labels: dict[str, tk.Label] = {}
        probe_cache: dict[str, SensorProbeItem] = {}

        def _apply_global_age_to_all():
            val = v_def_age.get().strip() or "30"
            for sv in age_sensor_vars.values():
                sv.set(val)
            status_lbl.config(text=f"Ustawiono interwał {val}s dla wszystkich czujników (kliknij Zastosuj).", fg=APPLE_CYAN)

        make_apple_btn(g_freq, "Zastosuj do wszystkich", _apply_global_age_to_all, bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=8, pady=3).pack(side="left", padx=6)

        sc_frame = tk.Frame(tab_sens, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        sc_frame.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        hdr_s = tk.Frame(sc_frame, bg=APPLE_ELEV)
        hdr_s.pack(fill="x")
        tk.Label(hdr_s, text="Parametr", fg=APPLE_SUB, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), width=20, anchor="w").pack(side="left", padx=(8, 0), pady=5)
        tk.Label(hdr_s, text="👁 Apka", fg=APPLE_CYAN, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), width=7).pack(side="left")
        tk.Label(hdr_s, text="📡 HA", fg=APPLE_GREEN, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), width=7).pack(side="left")
        tk.Label(hdr_s, text="Co ile [s]", fg=APPLE_SUB, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), width=8).pack(side="left")
        tk.Label(hdr_s, text="⚡ Skok", fg=APPLE_AMBER, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), width=7).pack(side="left")
        tk.Label(hdr_s, text="Zmiana Δ", fg=APPLE_SUB, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), width=8).pack(side="left")
        tk.Label(hdr_s, text="Aktualny odczyt", fg=APPLE_SUB, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 9), anchor="w").pack(side="left", padx=6)

        canvas = tk.Canvas(sc_frame, bg=APPLE_CARD, highlightthickness=0, height=340)
        sb = ttk.Scrollbar(sc_frame, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=APPLE_CARD)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        enabled_cfg = cfg.get("enabled_sensors", {})
        ui_cfg = cfg.get("ui_sensors", enabled_cfg)
        ov_cfg = cfg.get("sensor_overrides", {}) or {}
        for spec in SENSOR_CATALOG:
            ov = ov_cfg.get(spec.id, {}) if isinstance(ov_cfg, dict) else {}
            v_ui = tk.BooleanVar(master=win, value=bool(ui_cfg.get(spec.id, spec.default_enabled)))
            v_ha = tk.BooleanVar(master=win, value=bool(enabled_cfg.get(spec.id, spec.default_enabled)))
            v_age = tk.StringVar(master=win, value=str(int(ov.get("max_age", spec.max_age))))
            v_fast = tk.BooleanVar(master=win, value=bool(ov.get("fast_change", True)))
            raw_d = ov.get("delta", spec.delta)
            v_delta = tk.StringVar(master=win, value="" if raw_d is None else str(raw_d))
            ui_sensor_vars[spec.id] = v_ui
            ha_sensor_vars[spec.id] = v_ha
            age_sensor_vars[spec.id] = v_age
            fast_sensor_vars[spec.id] = v_fast
            delta_sensor_vars[spec.id] = v_delta
            row = tk.Frame(inner, bg=APPLE_CARD)
            row.pack(fill="x", padx=6, pady=2)
            tk.Label(row, text=spec.name, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, f_body - 1), width=20, anchor="w").pack(side="left")
            tk.Checkbutton(row, variable=v_ui, bg=APPLE_CARD, fg=APPLE_CYAN, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, width=5).pack(side="left")
            tk.Checkbutton(row, variable=v_ha, bg=APPLE_CARD, fg=APPLE_GREEN, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, width=5).pack(side="left")
            tk.Entry(row, textvariable=v_age, bg=APPLE_ELEV, fg=APPLE_TEXT, insertbackground=APPLE_TEXT, relief="flat", width=6, font=(MONO_FONT, 9), justify="center").pack(side="left", padx=6)
            tk.Checkbutton(row, variable=v_fast, bg=APPLE_CARD, fg=APPLE_AMBER, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, width=5).pack(side="left", padx=4)
            tk.Entry(row, textvariable=v_delta, bg=APPLE_ELEV, fg=APPLE_TEXT, insertbackground=APPLE_TEXT, relief="flat", width=6, font=(MONO_FONT, 9), justify="center").pack(side="left", padx=4)
            vlbl = tk.Label(row, text="—", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, f_body - 1), anchor="w")
            vlbl.pack(side="left", fill="x", expand=True, padx=6)
            sensor_val_labels[spec.id] = vlbl

        def _collect_sensor_overrides() -> dict:
            out: dict = {}
            for spec in SENSOR_CATALOG:
                try:
                    ma = max(1, int(float(age_sensor_vars[spec.id].get().strip() or spec.max_age)))
                except Exception:
                    ma = int(spec.max_age)
                fc = bool(fast_sensor_vars[spec.id].get())
                ds = delta_sensor_vars[spec.id].get().strip()
                dv = None
                if ds:
                    try:
                        dv = float(ds.replace(",", "."))
                    except Exception:
                        dv = spec.delta
                out[spec.id] = {"max_age": ma, "fast_change": fc, "delta": dv}
            return out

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
                            lbl.config(text=f"✓ {item.value}{u}", fg=APPLE_GREEN)
                        else:
                            lbl.config(text=f"✕ {item.reason or 'Niedostępny'}", fg=APPLE_RED)
                    status_lbl.config(text=f"Wykryto {avail}/{len(res)} dostępnych parametrów.", fg=APPLE_GREEN)

                if self._settings_root is not None:
                    win.after(0, _apply_ui)

            threading.Thread(target=_bg, daemon=True).start()

        def _preset_local_only():
            for sid in ha_sensor_vars:
                ha_sensor_vars[sid].set(False)
                if sid in probe_cache:
                    ui_sensor_vars[sid].set(probe_cache[sid].available)

        def _preset_all_avail():
            if not probe_cache:
                status_lbl.config(text="Najpierw kliknij 'Sprawdź dostępne'!", fg=APPLE_AMBER)
                return
            for sid, item in probe_cache.items():
                if sid in ui_sensor_vars:
                    ui_sensor_vars[sid].set(item.available)
                    ha_sensor_vars[sid].set(item.available)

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
            status_lbl.config(text=f"Zastosowano czujniki! Biblioteka sprzętowa: {hw_str}", fg=APPLE_GREEN)

        make_apple_btn(s_btns, "🔍 Sprawdź dostępne", _run_probe, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="left", padx=(0, 4))
        make_apple_btn(s_btns, "Tylko w apce (bez HA)", _preset_local_only, font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="left", padx=2)
        make_apple_btn(s_btns, "Wszystkie dostępne", _preset_all_avail, font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="left", padx=2)
        make_apple_btn(s_btns, "Zastosuj teraz", _apply_sensors_live, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="right")

        # ================================================================
        # TAB 3: OŚWIETLENIE I EKRANY (Monitory + Mnożniki + WLED/Hz + Generic TV JointSpace)
        # ================================================================
        # Scrollable container for Tab 3
        l_canvas = tk.Canvas(tab_light, bg=APPLE_BG, highlightthickness=0)
        l_sb = ttk.Scrollbar(tab_light, orient="vertical", command=l_canvas.yview)
        l_body = tk.Frame(l_canvas, bg=APPLE_BG)
        l_body.bind("<Configure>", lambda _e: l_canvas.configure(scrollregion=l_canvas.bbox("all")))
        l_canvas.create_window((0, 0), window=l_body, anchor="nw")
        l_canvas.configure(yscrollcommand=l_sb.set)
        l_canvas.pack(side="left", fill="both", expand=True)
        l_sb.pack(side="right", fill="y")

        # --- Card A: WLED / Ambilight (HyperHDR) with clean single-mode dynamic UI + Hz (FPS) + live CPU/RAM ---
        wcard = tk.Frame(l_body, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        wcard.pack(fill="x", padx=10, pady=(8, 6))
        whdr = tk.Frame(wcard, bg=APPLE_CARD)
        whdr.pack(fill="x", padx=10, pady=(6, 3))
        tk.Label(whdr, text="🌈 WLED / AMBILIGHT (HYPERHDR)", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9, "bold")).pack(side="left")
        hyper_res_lbl = tk.Label(whdr, text="⚡ HyperHDR: sprawdzam...", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, 8))
        hyper_res_lbl.pack(side="right")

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

        for txt, var in [
            ("Włącz wbudowany Ambilight (HyperHDR) — gdy wyłączone: 0% CPU / 0 MB RAM", v_ambi_en),
            ("Synchronizuj jasność WLED z ekranem (z poniższym mnożnikiem WLED)", v_ambi_sync),
            ("Gaś LED-y przy wygaszeniu ekranu / uśpieniu i wznawiaj po wybudzeniu", v_ambi_off),
        ]:
            tk.Checkbutton(wcard, text=txt, variable=var, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(anchor="w", padx=10, pady=1)

        # Single mode selector row (no duplicate Wi-Fi!)
        tr_row = tk.Frame(wcard, bg=APPLE_CARD)
        tr_row.pack(fill="x", padx=10, pady=(4, 4))
        dyn_holder = tk.Frame(wcard, bg=APPLE_CARD)
        dyn_holder.pack(fill="x", padx=10, pady=(0, 4))

        wled_found_map: dict[str, str] = {}

        def _render_transport_row():
            for w in dyn_holder.winfo_children():
                w.destroy()
            mode = v_ambi_tr.get()
            if mode == "ip":
                tk.Label(dyn_holder, text="IP WLED:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 6))
                ip_cb = ttk.Combobox(dyn_holder, textvariable=v_ambi_ip, values=[REFRESH_OPTION_LABEL], width=28)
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
                make_apple_btn(dyn_holder, "🔍 Skanuj", _scan_wled, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 8), padx=6, pady=2).pack(side="left")

            elif mode == "usb":
                tk.Label(dyn_holder, text="Port COM/USB:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 6))
                pts = list_serial_ports() + [REFRESH_OPTION_LABEL]
                usb_cb = ttk.Combobox(dyn_holder, textvariable=v_ambi_usb, values=pts, width=16)
                usb_cb.pack(side="left", padx=(0, 8))

                def _on_usb_sel(_e=None):
                    if v_ambi_usb.get() == REFRESH_OPTION_LABEL:
                        npts = list_serial_ports()
                        usb_cb["values"] = npts + [REFRESH_OPTION_LABEL]
                        v_ambi_usb.set(npts[0] if npts else "")
                        status_lbl.config(text=f"Porty USB: {', '.join(npts) or 'brak'}", fg=APPLE_GREEN if npts else APPLE_AMBER)

                usb_cb.bind("<<ComboboxSelected>>", _on_usb_sel)
                tk.Label(dyn_holder, text="Baud:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 4))
                ttk.Combobox(dyn_holder, textvariable=v_ambi_baud, values=["115200", "230400", "500000"], width=8).pack(side="left")
            else:
                tk.Label(dyn_holder, text="Tryb ręczny — sterownik ustawiasz bezpośrednio w WebUI HyperHDR (:8090).", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left")

        for val_tr, lbl_tr in (("ip", "📶 Wi-Fi (WLED IP)"), ("usb", "🔌 USB (COM)"), ("webui", "⚙ Ręcznie WebUI")):
            tk.Radiobutton(
                tr_row, text=lbl_tr, variable=v_ambi_tr, value=val_tr, command=_render_transport_row,
                bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT_SEMI, 8),
            ).pack(side="left", padx=(0, 10))
        _render_transport_row()

        # Hz (FPS) + Apply + Restart + WebUI
        wact = tk.Frame(wcard, bg=APPLE_CARD)
        wact.pack(fill="x", padx=10, pady=(2, 8))
        tk.Label(wact, text="Odświeżanie (Hz):", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 4))
        ttk.Combobox(wact, textvariable=v_ambi_fps, values=["25", "30", "45", "60"], width=5).pack(side="left", padx=(0, 8))
        tk.Label(wact, text="Port:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 4))
        tk.Entry(wact, textvariable=v_ambi_port, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=5, font=(UI_FONT, 8)).pack(side="left", padx=(0, 8))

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

        make_apple_btn(wact, "Zastosuj i przeładuj", _apply_led_live, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=7, pady=3).pack(side="left", padx=(0, 4))
        make_apple_btn(wact, "↻ Restartuj", lambda: threading.Thread(target=self.ambilight.restart, daemon=True).start(), bg=APPLE_ELEV, fg=APPLE_AMBER, font=(UI_FONT_SEMI, 8), padx=6, pady=3).pack(side="left", padx=(0, 4))
        make_apple_btn(wact, "🌐 WebUI", lambda: webbrowser.open(f"http://127.0.0.1:{v_ambi_port.get().strip() or '8090'}"), bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=6, pady=3).pack(side="right")

        # --- Card B: Generic LAN TV (JointSpace — 100% standalone, PIN pairing!) ---
        tvcard = tk.Frame(l_body, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        tvcard.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(tvcard, text="📺 TELEWIZOR LAN (PHILIPS JOINTSPACE — BEZ HA)", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 3))

        v_tv_en = tk.BooleanVar(master=win, value=bool(cfg.get("tv_enabled", False)))
        v_tv_name = tk.StringVar(master=win, value=str(cfg.get("tv_name", "Telewizor") or "Telewizor"))
        v_tv_ip = tk.StringVar(master=win, value=str(cfg.get("tv_ip", "") or ""))
        v_tv_user = tk.StringVar(master=win, value=str(cfg.get("tv_user", "") or ""))
        v_tv_pass = tk.StringVar(master=win, value=str(cfg.get("tv_pass", "") or ""))
        v_tv_con_as_bri = tk.BooleanVar(master=win, value=bool(cfg.get("tv_use_contrast_as_brightness", True)))
        v_tv_sync = tk.BooleanVar(master=win, value=bool(cfg.get("tv_sync_with_screens", False)))

        tk.Checkbutton(tvcard, text="Włącz bezpośrednie sterowanie telewizorem po LAN (działa bez Home Assistanta)", variable=v_tv_en, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(anchor="w", padx=10)
        tvr1 = tk.Frame(tvcard, bg=APPLE_CARD)
        tvr1.pack(fill="x", padx=10, pady=3)
        tk.Label(tvr1, text="Nazwa:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 4))
        tk.Entry(tvr1, textvariable=v_tv_name, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=14, font=(UI_FONT, 8)).pack(side="left", padx=(0, 8))
        tk.Label(tvr1, text="IP TV:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 4))
        tk.Entry(tvr1, textvariable=v_tv_ip, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=15, font=(UI_FONT, 8)).pack(side="left", padx=(0, 8))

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

        make_apple_btn(tvr1, "🔑 Sparuj PIN", _pair_tv, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=7, pady=2).pack(side="left", padx=(0, 4))
        make_apple_btn(tvr1, "Test", _test_tv, bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=6, pady=2).pack(side="left")

        tvr2 = tk.Frame(tvcard, bg=APPLE_CARD)
        tvr2.pack(fill="x", padx=10, pady=(0, 6))
        tk.Checkbutton(tvr2, text="Używaj kontrastu jako jasności (zalecane dla OLED)", variable=v_tv_con_as_bri, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left", padx=(0, 10))
        tk.Checkbutton(tvr2, text="Synchronizuj z ekranami", variable=v_tv_sync, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(side="left")

        # --- Card C: Multipliers & Calibration Table (Monitors + WLED + paired TV!) ---
        mcard = tk.Frame(l_body, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        mcard.pack(fill="x", padx=10, pady=(0, 8))
        tk.Label(mcard, text="⚙ MNOŻNIKI I KALIBRACJA JASNOŚCI (EKRANY / WLED / TV)", fg=APPLE_AMBER, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 4))

        v_fn_sync = tk.BooleanVar(master=win, value=bool(cfg.get("sync_laptop_keys", True)))
        tk.Checkbutton(mcard, text="Synchronizuj pozostałe ekrany z klawiszami jasności laptopa (Fn)", variable=v_fn_sync, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(anchor="w", padx=10, pady=(0, 4))

        mtbl = tk.Frame(mcard, bg=APPLE_CARD)
        mtbl.pack(fill="x", padx=10, pady=(0, 8))
        for col_i, htxt in enumerate(("Synch.", "Urządzenie", "Mnożnik", "Offset", "Min %", "Max %")):
            tk.Label(mtbl, text=htxt, fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).grid(row=0, column=col_i, sticky="w", padx=4, pady=2)

        mon_cal_vars: dict[str, dict] = {}
        cals_cfg = cfg.get("monitor_calibrations") or {}
        smap_cfg = cfg.get("monitor_sync_map") or {}
        row_idx = 1

        def _add_cal_row(key: str, label: str, sync_init: bool, mul_i: float, off_i: int, min_i: int, max_i: int):
            nonlocal row_idx
            vs = tk.BooleanVar(master=win, value=sync_init)
            vmul = tk.StringVar(master=win, value=f"{mul_i:.2f}")
            voff = tk.StringVar(master=win, value=str(off_i))
            vmin = tk.StringVar(master=win, value=str(min_i))
            vmax = tk.StringVar(master=win, value=str(max_i))
            tk.Checkbutton(mtbl, variable=vs, bg=APPLE_CARD, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD).grid(row=row_idx, column=0, padx=4)
            tk.Label(mtbl, text=label, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 8), width=22, anchor="w").grid(row=row_idx, column=1, sticky="w", padx=4)
            for ci, vv in enumerate((vmul, voff, vmin, vmax), start=2):
                tk.Entry(mtbl, textvariable=vv, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=6, font=(UI_FONT, 8)).grid(row=row_idx, column=ci, padx=4, pady=2)
            mon_cal_vars[key] = {"sync": vs, "mul": vmul, "off": voff, "min": vmin, "max": vmax}
            row_idx += 1

        for m in self.backend.list_monitors():
            mc = cals_cfg.get(m.name) or {}
            _add_cal_row(
                f"mon:{m.name}",
                "Ekran laptopa" if m.is_internal else m.name,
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
        # TAB 4: DŹWIĘK I ASYSTENT HA (Voice Output/Input + VU Meter + Arylic 100% Bridge)
        # ================================================================
        vcard = tk.Frame(tab_audio, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        vcard.pack(fill="x", padx=10, pady=(8, 6))
        tk.Label(vcard, text="🎙 WEJŚCIE / WYJŚCIE AUDIO DLA HOME ASYSTENTA", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 10, "bold")).pack(anchor="w", padx=12, pady=(10, 6))

        v_tts_en = tk.BooleanVar(master=win, value=bool(cfg.get("voice_tts_enabled", False)))
        v_ast_en = tk.BooleanVar(master=win, value=bool(cfg.get("voice_assist_enabled", False)))
        v_out_dev = tk.StringVar(master=win, value=str(cfg.get("voice_output_device", "") or ""))
        v_in_dev = tk.StringVar(master=win, value=str(cfg.get("voice_input_device", "") or ""))
        v_pipe_name = tk.StringVar(master=win, value=str(cfg.get("voice_pipeline_name", "") or ""))
        v_pipe_id = {"id": str(cfg.get("voice_pipeline_id", "") or "")}

        tk.Checkbutton(vcard, text="Pozwól Home Assistantowi odtwarzać komunikaty głosowe (TTS) na tym PC", variable=v_tts_en, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 10)).pack(anchor="w", padx=12, pady=2)
        tk.Checkbutton(vcard, text="Włącz mikrofon dla Asystenta HA (PPM na ikonie w zasobniku = nasłuchuj)", variable=v_ast_en, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 10)).pack(anchor="w", padx=12, pady=(2, 8))

        out_map: dict[str, str] = {}
        in_map: dict[str, str] = {}
        pipe_map: dict[str, str] = {}

        # Output dropdown with built-in "↻ Odśwież listę"
        r_out = tk.Frame(vcard, bg=APPLE_CARD)
        r_out.pack(fill="x", padx=12, pady=4)
        tk.Label(r_out, text="Wyjście:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 10), width=11, anchor="w").pack(side="left")
        out_cb = ttk.Combobox(r_out, textvariable=v_out_dev, width=48, font=(UI_FONT, 9))
        out_cb.pack(side="left", padx=(0, 8))

        def _refresh_outputs():
            devs = list_audio_devices(is_input=False)
            out_map.clear()
            vals = []
            for d in devs:
                lbl = f"{d.name} [{d.id}]"
                out_map[lbl] = d.id
                vals.append(lbl)
            vals.append(REFRESH_OPTION_LABEL)
            out_cb["values"] = vals

        def _on_out_sel(_e=None):
            if v_out_dev.get() == REFRESH_OPTION_LABEL:
                v_out_dev.set("")
                _refresh_outputs()
                status_lbl.config(text="Odświeżono listę wyjść audio.", fg=APPLE_GREEN)
            elif v_out_dev.get() in out_map:
                v_out_dev.set(out_map[v_out_dev.get()])

        out_cb.bind("<<ComboboxSelected>>", _on_out_sel)
        _refresh_outputs()

        make_apple_btn(
            r_out, "🔊 Test",
            lambda: threading.Thread(target=lambda: self.voice.play_test_output(v_out_dev.get().strip()) if self.voice else None, daemon=True).start(),
            bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=7, pady=2,
        ).pack(side="left")

        # Input mic dropdown + live VU-meter
        r_in = tk.Frame(vcard, bg=APPLE_CARD)
        r_in.pack(fill="x", padx=12, pady=4)
        tk.Label(r_in, text="Mikrofon:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 10), width=11, anchor="w").pack(side="left")
        in_cb = ttk.Combobox(r_in, textvariable=v_in_dev, width=48, font=(UI_FONT, 9))
        in_cb.pack(side="left", padx=(0, 8))

        def _refresh_inputs():
            devs = list_audio_devices(is_input=True)
            in_map.clear()
            vals = []
            for d in devs:
                lbl = f"{d.name} [{d.id}]"
                in_map[lbl] = d.id
                vals.append(lbl)
            vals.append(REFRESH_OPTION_LABEL)
            in_cb["values"] = vals

        def _on_in_sel(_e=None):
            if v_in_dev.get() == REFRESH_OPTION_LABEL:
                v_in_dev.set("")
                _refresh_inputs()
                status_lbl.config(text="Odświeżono listę mikrofonów.", fg=APPLE_GREEN)
            elif v_in_dev.get() in in_map:
                v_in_dev.set(in_map[v_in_dev.get()])

        in_cb.bind("<<ComboboxSelected>>", _on_in_sel)
        _refresh_inputs()

        # Color segmented Canvas VU-meter (25 FPS: green 0-65%, amber 65-85%, red clip 85-100%)
        vu_row = tk.Frame(vcard, bg=APPLE_CARD)
        vu_row.pack(fill="x", padx=12, pady=(4, 6))
        vu_canvas = tk.Canvas(vu_row, height=18, bg="#121214", highlightthickness=1, highlightbackground=APPLE_BORDER)
        vu_canvas.pack(side="left", fill="x", expand=True)
        vu_pct_lbl = tk.Label(vu_row, text="0%", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, 9), width=5, anchor="e")
        vu_pct_lbl.pack(side="left", padx=(6, 0))
        vu_peak = {"val": 0.0}

        def _draw_vu(lv: float):
            if self._settings_root is not win:
                return
            try:
                lv = max(0.0, min(1.0, float(lv)))
                vu_peak["val"] = max(lv, vu_peak["val"] * 0.90)
                w = max(200, vu_canvas.winfo_width())
                h = 18
                vu_canvas.delete("all")
                segs = 28
                gap = 2
                sw_s = max(3, (w - (segs + 1) * gap) / segs)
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
                        col = "#242428"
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
                v_in_dev.get().strip(),
                on_level=lambda lv: win.after(0, lambda x=lv: _draw_vu(x)) if self._settings_root is win else None,
                duration=6.0,
            )

        make_apple_btn(r_in, "🎙 Test", _test_mic, bg=APPLE_ELEV, fg=APPLE_GREEN, font=(UI_FONT_SEMI, 8), padx=7, pady=2).pack(side="left")

        # HA Assist Pipeline dropdown with built-in "↻ Odśwież listę"
        r_pipe = tk.Frame(vcard, bg=APPLE_CARD)
        r_pipe.pack(fill="x", padx=10, pady=(2, 8))
        tk.Label(r_pipe, text="Asystent HA:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8), width=10, anchor="w").pack(side="left")
        pipe_cb = ttk.Combobox(r_pipe, textvariable=v_pipe_name, values=[REFRESH_OPTION_LABEL], width=36)
        pipe_cb.pack(side="left", padx=(0, 6))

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
        make_apple_btn(r_pipe, "🔄 Z HA", _refresh_pipelines, bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=6, pady=2).pack(side="left")

        # --- Card: Arylic Audio Bridge (100% pass-through + 1:1 LAN sync) ---
        acard = tk.Frame(tab_audio, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        acard.pack(fill="x", padx=10, pady=(0, 8))
        tk.Label(acard, text="🔊 ARYLIC / ZEWNĘTRZNY DAC (100% SYGNAŁ + GAŁKA 1:1)", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=10, pady=(6, 4))

        v_ary_en = tk.BooleanVar(master=win, value=bool(cfg.get("arylic_enabled", False)))
        v_ary_v100 = tk.BooleanVar(master=win, value=bool(cfg.get("arylic_virtual_100", True)))
        v_ary_ip = tk.StringVar(master=win, value=str(cfg.get("arylic_ip", "") or ""))
        v_ary_phys = tk.StringVar(master=win, value=str(cfg.get("arylic_physical_device", "") or ""))

        tk.Checkbutton(acard, text="Włącz dwukierunkową synchronizację głośności z Arylic po LAN", variable=v_ary_en, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(anchor="w", padx=10)
        tk.Checkbutton(acard, text="Wirtualne wyjście 100% PCM (Linux: PipeWire auto · Windows: 100% DAC / VB-Cable)", variable=v_ary_v100, bg=APPLE_CARD, fg=APPLE_TEXT, selectcolor=APPLE_ELEV, activebackground=APPLE_CARD, font=(UI_FONT, 8)).pack(anchor="w", padx=10, pady=(0, 4))

        ar1 = tk.Frame(acard, bg=APPLE_CARD)
        ar1.pack(fill="x", padx=10, pady=2)
        tk.Label(ar1, text="IP Arylic:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8), width=10, anchor="w").pack(side="left")
        tk.Entry(ar1, textvariable=v_ary_ip, bg=APPLE_ELEV, fg=APPLE_TEXT, relief="flat", width=18, font=(UI_FONT, 8)).pack(side="left", padx=(0, 6))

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

        make_apple_btn(ar1, "Zastosuj i utwórz wyjście 100%", _apply_arylic_now, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, 8), padx=8, pady=3).pack(side="left")

        ar2 = tk.Frame(acard, bg=APPLE_CARD)
        ar2.pack(fill="x", padx=10, pady=(2, 8))
        tk.Label(ar2, text="Fiz. DAC:", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, 8), width=10, anchor="w").pack(side="left")
        ttk.Combobox(ar2, textvariable=v_ary_phys, values=list(out_map.values()), width=42).pack(side="left")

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
                    "voice_output_device": v_out_dev.get().strip(),
                    "voice_input_device": v_in_dev.get().strip(),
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

        make_apple_btn(brow, "Zapisz i uruchom ponownie", on_save, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, 10), padx=14, pady=8).pack(side="left", expand=True, fill="x", padx=(0, 8))
        make_apple_btn(brow, "Anuluj", on_close, bg=APPLE_CARD, font=(UI_FONT_SEMI, 10), padx=16, pady=8).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Escape>", lambda _e: on_close())
        if initial_tab:
            try:
                nb.select(initial_tab)
            except Exception:
                pass
        win.update_idletasks()
        sw_s, sh_s = win.winfo_screenwidth(), win.winfo_screenheight()
        # Fit safely even on 14" HiDPI monitors (e.g. 1920x1080 @ 145% scale -> ~745px logical height)
        w_w = min(920, max(760, sw_s - 60))
        w_h = min(660, max(560, sh_s - 90))
        win.geometry(f"{w_w}x{w_h}")
        win.minsize(740, 520)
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
