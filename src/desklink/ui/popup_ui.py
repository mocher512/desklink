"""Control Center Popup window for DeskLink (Windows + Linux KDE Wayland/X11)."""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from typing import Callable, Optional

from desklink.ambilight import AMBILIGHT_MODES
from desklink.config import update_config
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
    AppleToggle,
    UI_FONT,
    UI_FONT_SEMI,
    make_apple_btn,
)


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
        for w in (box, ico, lbl):
            w.bind("<Button-1>", lambda _e=None: command())
    return box


def _detect_linux_monitor_geometry(root: tk.Toplevel) -> tuple[int, int, int, int]:
    """Resolve the (x, y, w, h) of the monitor where the tray icon was clicked (KDE Wayland & X11)."""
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
    return mon_x, mon_y, mon_w, mon_h


def _position_win32_popup(root: tk.Toplevel, pw: int, ph: int) -> None:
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
    w_left, w_top = 0, 0
    w_right, w_bottom = root.winfo_screenwidth(), root.winfo_screenheight() - 48
    if has_pt:
        user32 = ctypes.windll.user32
        user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
        user32.MonitorFromPoint.restype = wt.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(MONITORINFO)]
        user32.GetMonitorInfoW.restype = wt.BOOL
        hmon = user32.MonitorFromPoint(pt, 2)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            w_left, w_top, w_right, w_bottom = mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom
    max_h = max(200, (w_bottom - w_top) - 20)
    ph = min(ph, max_h)
    cx = hx if hx is not None else (pt.x if has_pt else (w_right - pw // 2))
    px = max(w_left + 10, min(w_right - pw - 10, cx - pw // 2))
    py = max(w_top + 10, min(w_bottom - ph - 10, w_bottom - ph - 10))
    root.geometry(f"{pw}x{ph}+{px}+{py}")


def show_popup(ui) -> None:
    """Build and display the Control Center Popup window."""
    if ui._tk_root is None:
        return
    if ui._popup_root is not None:
        ui._close_popup()
        return

    root = tk.Toplevel(ui._tk_root)
    ui._popup_root = root
    hostname = ui.mqtt_agent.identity["hostname"]
    root.title(f"DeskLink — {hostname}")
    root.overrideredirect(True)
    root.configure(bg=APPLE_BG)
    root.attributes("-topmost", True)
    root.resizable(False, False)

    outer = tk.Frame(root, bg=APPLE_BG, highlightthickness=1, highlightbackground=APPLE_BORDER)
    outer.pack(fill="both", expand=True)

    def _open_tab(tab_idx: int):
        ui._close_popup()
        ui.open_settings(tab_index=tab_idx)

    # === 1. HEADER + CLICKABLE MODULE STATUS BAR ===
    hdr = tk.Frame(outer, bg=APPLE_BG)
    hdr.pack(fill="x", padx=14, pady=(10, 4))
    tk.Label(hdr, text=hostname, fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 12)).pack(side="left")
    make_apple_btn(hdr, "✕", ui._close_popup, bg=APPLE_CARD, fg=APPLE_SUB, hover_bg=APPLE_RED, font=(UI_FONT_SEMI, 9), padx=7, pady=3).pack(side="right", padx=(4, 0))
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
    last_edit: dict[str, float] = {"all": 0.0, "vol": 0.0}

    def add_slider(card, key: str, label_text: Optional[str], init_val: int, accent: str, on_commit):
        row = tk.Frame(card, bg=APPLE_CARD)
        row.pack(fill="x", padx=10, pady=(2, 5))
        top = tk.Frame(row, bg=APPLE_CARD)
        top.pack(fill="x", pady=(0, 2))
        left_box = tk.Frame(top, bg=APPLE_CARD)
        left_box.pack(side="left")
        if isinstance(label_text, str):
            tk.Label(left_box, text=label_text, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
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

    # === 2. SYSTEM I TELEMETRIA ===
    tel_card = make_card("SYSTEM I TELEMETRIA", "⚙ Czujniki ›", lambda: _open_tab(1))
    chip_grid = tk.Frame(tel_card, bg=APPLE_CARD)
    chip_grid.pack(fill="x", padx=10, pady=(0, 8))

    chip_vars: dict[str, tk.StringVar] = {}
    chip_lbls: dict[str, tk.Label] = {}
    for cid, col_fg in (
        ("cpu", APPLE_BLUE), ("ram", APPLE_CYAN), ("gpu", APPLE_GREEN),
        ("ssd", APPLE_AMBER), ("net", APPLE_CYAN), ("wifi", APPLE_TEXT),
        ("pwr", "#FFD60A"), ("fan", APPLE_PURPLE), ("bat", APPLE_GREEN),
    ):
        v = tk.StringVar(master=root, value="")
        chip_vars[cid] = v
        chip_lbls[cid] = tk.Label(chip_grid, textvariable=v, fg=col_fg, bg=APPLE_ELEV, font=(UI_FONT_SEMI, 8), padx=6, pady=3)

    def _update_chips():
        ui_s = ui.cfg.get("ui_sensors") or ui.cfg.get("enabled_sensors") or {}
        st = ui.state
        active: list[str] = []
        if ui_s.get("cpu", True):
            ct, cf = st.get("cpu_temp"), st.get("cpu_freq")
            parts = [f"⚙ {st['cpu']:.0f}%"]
            if ct is not None and ui_s.get("cpu_temp", False):
                parts.append(f"{ct:.0f}°C")
            elif cf is not None and ui_s.get("cpu_freq", False):
                parts.append(f"{cf:.1f}G")
            chip_vars["cpu"].set(" · ".join(parts))
            active.append("cpu")
        if ui_s.get("ram", True):
            chip_vars["ram"].set(f"▦ RAM {st['ram']:.0f}%")
            active.append("ram")
        if ui_s.get("gpu", True):
            gt, gv = st.get("gpu_temp"), st.get("gpu_vram")
            if gt is not None and ui_s.get("gpu_temp", False):
                chip_vars["gpu"].set(f"▣ {st['gpu']:.0f}% · {gt:.0f}°C")
            elif gv is not None and ui_s.get("gpu_vram", False):
                chip_vars["gpu"].set(f"▣ {st['gpu']:.0f}% · V{gv:.0f}%")
            else:
                chip_vars["gpu"].set(f"▣ GPU {st['gpu']:.0f}%")
            active.append("gpu")
        dt, ds = st.get("disk_temp"), st.get("disk_speed")
        if (dt is not None and ui_s.get("disk_temp", False)) or (ds is not None and ui_s.get("disk_speed", False)):
            p = ([f"{dt:.0f}°C"] if dt is not None and ui_s.get("disk_temp", False) else []) + (
                [f"{ds:.0f}MB/s"] if ds is not None and ui_s.get("disk_speed", False) else []
            )
            chip_vars["ssd"].set("⛁ " + " · ".join(p))
            active.append("ssd")
        nd, nu = st.get("net_down"), st.get("net_up")
        if (nd is not None or nu is not None) and (ui_s.get("net_down", False) or ui_s.get("net_up", False)):
            chip_vars["net"].set(f"⬇{nd or 0:.1f} ⬆{nu or 0:.1f} Mbit/s")
            active.append("net")
        ws = st.get("wifi_speed")
        if ws is not None and ws > 0 and ui_s.get("wifi_speed", False):
            chip_vars["wifi"].set(f"📶 {int(ws)} Mbps")
            active.append("wifi")
        pw = st.get("power_w") if st.get("power_w") is not None else st.get("cpu_power")
        if pw is not None and (ui_s.get("power_w", False) or ui_s.get("cpu_power", False)):
            chip_vars["pwr"].set(f"⚡ {pw:.1f} W")
            active.append("pwr")
        fn = st.get("fan_rpm")
        if fn is not None and ui_s.get("fan_rpm", False):
            chip_vars["fan"].set(f"✦ {int(fn)} RPM")
            active.append("fan")
        bt = st.get("battery")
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

    # === 3. PODŚWIETLENIE WLED / AMBILIGHT ===
    ambi_mode_btns: dict[str, tk.Label] = {}
    wled_power_var = tk.BooleanVar(master=root, value=bool(ui.state["ambilight_on"]))
    if ui.ambilight.enabled:
        ambi_card = tk.Frame(outer, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        ambi_card.pack(fill="x", padx=12, pady=(0, 6))
        ahdr = tk.Frame(ambi_card, bg=APPLE_CARD)
        ahdr.pack(fill="x", padx=10, pady=(6, 4))
        tk.Label(ahdr, text="💡 WLED / AMBILIGHT", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9, "bold")).pack(side="left")
        AppleToggle(
            ahdr,
            variable=wled_power_var,
            command=lambda on: threading.Thread(target=ui.ambilight.set_enabled_state, args=(bool(on),), daemon=True).start(),
            bg=APPLE_CARD, width=36, height=18,
        ).pack(side="right", padx=(6, 0))
        make_apple_btn(
            ahdr, "↻",
            lambda: threading.Thread(target=ui.ambilight.restart, daemon=True).start(),
            bg=APPLE_ELEV, fg=APPLE_AMBER, padx=6, pady=1, font=(UI_FONT_SEMI, 8),
        ).pack(side="right", padx=(4, 0))
        make_apple_btn(
            ahdr, f"WebUI :{ui.ambilight.port}",
            lambda: webbrowser.open(f"http://127.0.0.1:{ui.ambilight.port}"),
            bg=APPLE_ELEV, fg=APPLE_CYAN, padx=6, pady=1, font=(UI_FONT_SEMI, 8),
        ).pack(side="right")

        short_labels = {
            "Ekran (Ambilight)": "🖥 Ambilight", "Tęcza": "🌈 Tęcza", "Świeczka": "🕯 Świeczka",
            "Ciepły biały": "☀ Ciepły", "Neutralny biały": "💡 Biały", "Błękit": "🔵 Błękit",
            "Fiolet": "🟣 Fiolet", "Czerwony": "🔴 Czerw.", "Zielony": "🟢 Zielony",
        }
        pgrid = tk.Frame(ambi_card, bg=APPLE_CARD)
        pgrid.pack(fill="x", padx=10, pady=(0, 7))
        for idx_m, m_name in enumerate(AMBILIGHT_MODES):
            r, c = divmod(idx_m, 3)
            b = make_apple_btn(
                pgrid, short_labels.get(m_name, m_name),
                lambda mn=m_name: threading.Thread(target=ui.ambilight.set_mode, args=(mn,), daemon=True).start(),
                bg=APPLE_ELEV, press_bg=APPLE_CYAN, font=(UI_FONT_SEMI, 8), padx=4, pady=3,
            )
            b.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 0), pady=(0 if r == 0 else 3, 0))
            pgrid.columnconfigure(c, weight=1)
            ambi_mode_btns[m_name] = b

    # === 4. JASNOŚĆ — WSPÓLNA RAMKA SYNCHRONIZACJI + ODPIĘTE POZA RAMKĄ ===
    has_tv = bool(ui.tv_ctrl and ui.tv_ctrl.has_tv) or bool((ui.cfg.get("tv_mqtt_prefix") or "").strip())
    tv_label = str(ui.cfg.get("tv_name") or "Telewizor").strip()
    tv_only = has_tv and not ui.state["has_laptop"] and not ui.state["has_ext"]
    mons = ui.backend.list_monitors()
    smap = ui.cfg.setdefault("monitor_sync_map", {})

    def _tv_bri_val() -> int:
        return int(ui.state["tv_contrast"] if bool(ui.cfg.get("tv_use_contrast_as_brightness", True)) else ui.state["tv_brightness"])

    bri_outer = tk.Frame(outer, bg=APPLE_BG)
    bri_outer.pack(fill="x", padx=12, pady=(0, 6))

    pill_bar = tk.Frame(bri_outer, bg=APPLE_BG)
    pill_bar.pack(fill="x", pady=(0, 0))
    auto_pill = make_apple_btn(
        pill_bar, "● Auto-jasność HA · WŁ",
        lambda: threading.Thread(target=ui.brightness.set_auto_brightness, args=(not ui.state["auto_brightness"], False), daemon=True).start(),
        bg="#0D331B", hover_bg="#144927", fg="#86EFAC", font=(UI_FONT_SEMI, 8, "bold"), padx=10, pady=3,
    )
    auto_pill.pack(side="left", padx=(6, 0))
    make_apple_btn(
        pill_bar, "⚙ Mnożniki ›", lambda: _open_tab(2),
        bg="#1B2838", hover_bg="#24364C", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 8, "bold"), padx=10, pady=3,
    ).pack(side="right", padx=(0, 6))

    sync_frame = tk.Frame(bri_outer, bg=APPLE_CARD, highlightthickness=2, highlightbackground=APPLE_GREEN)
    sync_frame.pack(fill="x")

    shared_title_var = tk.StringVar(master=root, value="☀ Wspólna jasność")
    _reposition_cb: dict[str, Optional[Callable[[], None]]] = {"fn": None}

    def _commit_shared_bri(v):
        if tv_only:
            if ui.tv_ctrl:
                ui.tv_ctrl.set_effective_brightness(v)
            else:
                ui.mqtt_agent.set_tv_contrast(v)
        else:
            ui.brightness.set_brightness_smooth(v)

    init_shared = _tv_bri_val() if tv_only else ui.state["bri_all"]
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

    linked_box = tk.Frame(sync_frame, bg=APPLE_CARD)
    linked_box.pack(fill="x", padx=10, pady=(0, 7))
    unlinked_box = tk.Frame(bri_outer, bg=APPLE_BG)
    unlinked_box.pack(fill="x", pady=(5, 0))
    unlinked_sliders: dict[str, tuple[ApplePillSlider, tk.StringVar]] = {}

    def _set_dev_sync(dev_kind: str, dev_key: str, synced: bool):
        if dev_kind == "wled":
            ui.ambilight.set_sync_brightness(synced)
            update_config({"ambilight_sync_brightness": synced}, ui._config_path)
        elif dev_kind == "mon":
            smap[dev_key] = synced
            ui.cfg["monitor_sync_map"] = dict(smap)
            update_config({"monitor_sync_map": dict(smap)}, ui._config_path)
        elif dev_kind == "tv":
            ui.cfg["tv_sync_with_screens"] = synced
            update_config({"tv_sync_with_screens": synced}, ui._config_path)
        _rebuild_sync_groups()
        if _reposition_cb["fn"] is not None:
            root.after(20, _reposition_cb["fn"])

    def _rebuild_sync_groups():
        for w in linked_box.winfo_children():
            w.destroy()
        for w in unlinked_box.winfo_children():
            w.destroy()
        unlinked_sliders.clear()

        devs: list[dict] = []
        if ui.ambilight.enabled:
            mul = float(ui.cfg.get("wled_bri_multiplier", 1.0) or 1.0)
            devs.append({
                "kind": "wled", "key": "wled", "label": f"💡 WLED (×{mul:.1f})",
                "short": "WLED", "synced": bool(ui.state.get("ambilight_sync_brightness", True)),
                "val": int(ui.state["ambilight_brightness"]), "accent": APPLE_CYAN, "extra": None,
            })
        mvals = ui.state.get("monitor_values") or {}
        for m in mons:
            mv = int(mvals.get(m.name, ui.state["bri_laptop"] if m.is_internal else ui.state["bri_ext"]))
            devs.append({
                "kind": "mon", "key": m.name,
                "label": ("💻 Ekran laptopa" if m.is_internal else f"🖥 {m.name}"),
                "short": ("Laptop" if m.is_internal else m.name[:14]),
                "synced": bool(smap.get(m.name, True)),
                "val": mv, "accent": APPLE_AMBER,
                "extra": (None if m.is_internal else ("DDC/CI", lambda mn=m.name: (ui._close_popup(), ui.open_advanced(mn)))),
            })
        if has_tv:
            devs.append({
                "kind": "tv", "key": "tv", "label": f"📺 {tv_label}", "short": tv_label[:12],
                "synced": bool(ui.cfg.get("tv_sync_with_screens", tv_only)),
                "val": _tv_bri_val(), "accent": APPLE_CYAN,
                "extra": (("TV", lambda tn=tv_label: (ui._close_popup(), ui.open_advanced(tn))) if (ui.tv_ctrl and ui.tv_ctrl.enabled) else None),
            })

        synced_devs = [d for d in devs if d["synced"]]
        unlinked_devs = [d for d in devs if not d["synced"]]
        shared_title_var.set(
            "☀ Wspólna jasność (" + " + ".join(d["short"] for d in synced_devs) + ")"
            if synced_devs else "☀ Brak spiętych urządzeń"
        )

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
                make_apple_btn(chip, ext_lbl, ext_cb, bg="#223244", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1).pack(side="right", padx=2, pady=2)

        for d in unlinked_devs:
            ucard = tk.Frame(unlinked_box, bg=APPLE_CARD, highlightthickness=1, highlightbackground="#3A4254")
            ucard.pack(fill="x", pady=(0, 4))
            ukey = f"un:{d['kind']}:{d['key']}"
            last_edit[ukey] = 0.0

            def _commit_unlinked(v, dk=d["kind"], key=d["key"]):
                if dk == "wled":
                    ui.ambilight.set_brightness(v)
                elif dk == "mon":
                    ui.brightness.set_brightness_target(key, v)
                elif dk == "tv":
                    if ui.tv_ctrl:
                        ui.tv_ctrl.set_effective_brightness(v)
                    else:
                        ui.mqtt_agent.set_tv_contrast(v)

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
                make_apple_btn(ulbox, ext_lbl, ext_cb, bg="#223244", fg=APPLE_CYAN, font=(UI_FONT_SEMI, 7), padx=5, pady=1).pack(side="left", padx=(4, 0))

    _rebuild_sync_groups()

    # === 5. DŹWIĘK I MEDIA ===
    arylic_on = bool(ui.arylic and ui.arylic.enabled)
    aud_card = make_card(
        "DŹWIĘK I MEDIA",
        "🔊 Arylic 1:1 ›" if arylic_on else None,
        (lambda: _open_tab(3)) if arylic_on else None,
    )

    def _commit_vol(v):
        if arylic_on and ui.arylic is not None:
            ui.arylic.set_volume(v)
        else:
            ui.mqtt_agent._handle_command("volume", str(v))

    s_vol, l_vol, _ = add_slider(aud_card, "vol", "🔊 Głośność", ui.state["volume"], APPLE_BLUE, _commit_vol)
    medrow = tk.Frame(aud_card, bg=APPLE_CARD)
    medrow.pack(fill="x", padx=10, pady=(2, 8))
    for idx_m, (txt, cmd) in enumerate([("⏮", "prev"), ("⏯  Play / Pauza", "play_pause"), ("⏭", "next"), ("🔇", "mute_toggle")]):
        def _do_med(c=cmd):
            if c == "mute_toggle":
                if arylic_on and ui.arylic is not None:
                    ui.arylic.set_mute(not ui.state["muted"])
                else:
                    ui.mqtt_agent._handle_command("mute", "OFF" if ui.state["muted"] else "ON")
            else:
                ui.backend.send_media_key(c)

        make_apple_btn(medrow, txt, lambda f=_do_med: threading.Thread(target=f, daemon=True).start(), padx=8, pady=4).pack(
            side="left", expand=(idx_m == 1), fill="x", padx=(0 if idx_m == 0 else 4, 0)
        )

    # === 6. SZYBKIE AKCJE HA ===
    def _toggle_notif_mute():
        nxt = not bool(ui.state.get("notifications_muted", False))
        ui.state["notifications_muted"] = nxt
        ui.cfg["notifications_muted"] = nxt
        update_config({"notifications_muted": nxt}, ui._config_path)
        ui.mqtt_agent.publish_state("notifications_muted", "ON" if nxt else "OFF", True)
        ui.mqtt_agent._on_ui_refresh()

    quick_row = tk.Frame(outer, bg=APPLE_BG)
    quick_row.pack(fill="x", padx=12, pady=(0, 6))

    def _trigger_voice_btn():
        if ui.voice and ui.voice.assist_enabled:
            threading.Thread(target=ui.voice.trigger_assist_listen, daemon=True).start()
        else:
            ui._close_popup()
            ui.open_settings(0)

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

    # === 7. ZASILANIE ===
    pwr_card = make_card("ZASILANIE")
    prow_p = tk.Frame(pwr_card, bg=APPLE_CARD)
    prow_p.pack(fill="x", padx=10, pady=(0, 9))
    can_hib = ui.backend.can_hibernate()

    awake_btn = _make_vertical_power_btn(
        prow_p, "☕", "Nie usypiaj",
        lambda: threading.Thread(target=ui.mqtt_agent.set_keep_awake, args=(not ui.state["keep_awake"],), daemon=True).start(),
        bg=APPLE_ELEV, fg=APPLE_SUB, border=APPLE_BORDER, enabled=True,
    )
    awake_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))

    for ico_t, lbl_t, cmd, bg_c, fg_c, brd_c, en in [
        ("🌙", "Wygaś", "screen_off", "#232734", "#9EC5FF", "#36415C", True),
        ("🔒", "Blokuj", "lock", "#2B2536", "#D4B8FF", "#463A5C", True),
        ("💤", "Uśpij", "sleep", "#33291B", "#FFD080", "#5C4624", True),
        ("❄", "Hibernuj", "hibernate", "#362124" if can_hib else "#19191C", "#FF8E88" if can_hib else "#55555A", "#5E3136" if can_hib else "#26262A", can_hib),
    ]:
        _make_vertical_power_btn(
            prow_p, ico_t, lbl_t,
            lambda c=cmd: threading.Thread(target=ui.mqtt_agent._handle_command, args=(c, "PRESS"), daemon=True).start(),
            bg=bg_c, fg=fg_c, border=brd_c, enabled=en,
        ).pack(side="left", expand=True, fill="x", padx=(0, 4 if cmd != "hibernate" else 0))

    def _sync_tiles():
        ha_en = bool(ui.cfg.get("ha_enabled", True))
        _style_pill(mp_ha, ha_en, ui.state["mqtt_connected"], "HA", err_col=APPLE_RED)
        _style_pill(mp_wled, ui.ambilight.enabled, bool(ui.state.get("wled_ok", False)), "WLED")
        _style_pill(mp_arylic, arylic_on, bool(ui.state.get("arylic_ok", False)), "Arylic")
        _style_pill(mp_tv, bool(ui.tv_ctrl and ui.tv_ctrl.enabled), bool(ui.state.get("tv_ok", False)), "TV")
        _style_pill(mp_tp, bool(ui.cfg.get("remote_input", True)), True, f"Touchpad :{ui.cfg.get('remote_port', 8765)}")

        auto_on = bool(ui.state["auto_brightness"])
        sync_frame.config(highlightbackground=APPLE_GREEN if auto_on else APPLE_BLUE)
        s_all.set_accent(APPLE_GREEN if auto_on else APPLE_BLUE)
        if auto_on:
            auto_pill.config(text="● Auto-jasność HA · WŁ")
            auto_pill._set_colors("#0D331B", "#144927", APPLE_PRESS, "#86EFAC")
        else:
            auto_pill.config(text="● Tryb ręczny (Auto WYŁ)")
            auto_pill._set_colors("#0F2744", "#183960", APPLE_PRESS, "#93C5FD")

        if ui.ambilight.enabled:
            if bool(wled_power_var.get()) != bool(ui.state["ambilight_on"]):
                wled_power_var.set(bool(ui.state["ambilight_on"]))
            cur_mode = ui.state.get("ambilight_mode", "Ekran (Ambilight)")
            for m_name, btn in ambi_mode_btns.items():
                if m_name == cur_mode and ui.state["ambilight_on"]:
                    acc = APPLE_CYAN if m_name == "Ekran (Ambilight)" else APPLE_AMBER
                    btn._set_colors(acc, acc, APPLE_PRESS, "#FFFFFF")
                else:
                    btn._set_colors(APPLE_ELEV, APPLE_HOVER, APPLE_PRESS, APPLE_TEXT)

        if ui.state["keep_awake"]:
            awake_btn._set_style("#142D4C", "#70D6FF", APPLE_BLUE, thick=2)
        else:
            awake_btn._set_style(APPLE_ELEV, APPLE_SUB, APPLE_BORDER, thick=1)

        if ui.state.get("voice_listening", False):
            assist_quick_btn.config(text="🎙 Słucham (HA Assist)...")
            assist_quick_btn._set_colors(APPLE_CYAN, APPLE_CYAN, APPLE_PRESS, "#000000")
        elif ui.voice and ui.voice.assist_enabled:
            assist_quick_btn.config(text="🎙 Wywołaj Asystenta HA")
            assist_quick_btn._set_colors("#16324A", "#1E4260", APPLE_PRESS, APPLE_CYAN)
        else:
            assist_quick_btn.config(text="🎙 Skonfiguruj Asystenta HA")
            assist_quick_btn._set_colors(APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_SUB)

        if ui.state.get("notifications_muted", False):
            mute_quick_btn.config(text="🔕 Powiadomienia: WYCISZONE")
            mute_quick_btn._set_colors("#3A1D1D", "#4D2525", APPLE_PRESS, APPLE_RED)
        else:
            mute_quick_btn.config(text="🔔 Powiadomienia: WŁ")
            mute_quick_btn._set_colors(APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_GREEN)

    _sync_tiles()

    def _refresh():
        if ui._popup_root is None:
            return
        try:
            _update_chips()
            _sync_tiles()
            now = time.monotonic()
            if (now - last_edit["vol"]) > 1.2:
                s_vol.set(ui.state["volume"])
                l_vol.set(f"{ui.state['volume']}%")
            if (now - last_edit["all"]) > 1.2:
                cur_v = _tv_bri_val() if tv_only else ui.state["bri_all"]
                s_all.set(cur_v)
                l_all.set(f"{cur_v}%")
            mvals = ui.state.get("monitor_values") or {}
            for ukey, (usld, uvar) in unlinked_sliders.items():
                if (now - last_edit.get(ukey, 0.0)) > 1.2:
                    _, dk, key = ukey.split(":", 2)
                    if dk == "wled":
                        v = int(ui.state["ambilight_brightness"])
                    elif dk == "tv":
                        v = _tv_bri_val()
                    else:
                        v = mvals.get(key)
                    if v is not None:
                        usld.set(v)
                        uvar.set(f"{v}%")
            root.after(650, _refresh)
        except Exception:
            pass

    root.after(650, _refresh)

    def _on_focus_out(_e=None):
        def _check():
            if ui._popup_root is root and ui._settings_root is None and ui._advanced_root is None:
                try:
                    if root.focus_displayof() is None:
                        ui._close_popup()
                except Exception:
                    ui._close_popup()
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
        if sys.platform == "win32" or ui._settings_root is not None or ui._advanced_root is not None:
            return
        _cancel_leave()
        leave_timer["id"] = root.after(1200, ui._close_popup)

    root.protocol("WM_DELETE_WINDOW", ui._close_popup)
    root.bind("<Escape>", lambda _e: ui._close_popup())
    root.bind("<FocusOut>", _on_focus_out)
    root.bind("<Deactivate>", lambda _e: _on_focus_out())
    root.bind("<Enter>", _cancel_leave)
    root.bind("<Leave>", _schedule_leave)
    root.update_idletasks()
    pw = max(388, root.winfo_reqwidth())
    ph = root.winfo_reqheight()

    mon_x, mon_y, mon_w, mon_h = 0, 0, 0, 0
    if sys.platform == "win32":
        _position_win32_popup(root, pw, ph)
    else:
        mon_x, mon_y, mon_w, mon_h = _detect_linux_monitor_geometry(root)
        max_h = max(200, mon_h - 66)
        ph = min(ph, max_h)
        px = max(mon_x + 12, min(mon_x + mon_w - pw - 14, mon_x + mon_w - pw - 16))
        py = max(mon_y + 12, min(mon_y + mon_h - ph - 12, mon_y + mon_h - ph - 54))
        root.geometry(f"{pw}x{ph}+{px}+{py}")

    def _reposition_popup():
        if ui._popup_root is not root:
            return
        root.update_idletasks()
        npw = max(388, root.winfo_reqwidth())
        nph = root.winfo_reqheight()
        if sys.platform != "win32":
            max_h = max(200, mon_h - 66)
            nph = min(nph, max_h)
            npx = max(mon_x + 12, min(mon_x + mon_w - npw - 14, mon_x + mon_w - npw - 16))
            npy = max(mon_y + 12, min(mon_y + mon_h - nph - 12, mon_y + mon_h - nph - 54))
            root.geometry(f"{npw}x{nph}+{npx}+{npy}")
        else:
            _position_win32_popup(root, npw, nph)

    _reposition_cb["fn"] = _reposition_popup

    def _bring_to_front():
        if ui._popup_root is not root:
            return
        if sys.platform == "win32":
            try:
                hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
        try:
            root.focus_force()
        except Exception:
            pass

    root.after(20, _bring_to_front)
