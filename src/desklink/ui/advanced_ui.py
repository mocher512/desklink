"""Multi-Tab Advanced Monitor (DDC/CI) + Paired LAN TV Panel."""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import ttk
from typing import Optional

from desklink.ui.theme import (
    APPLE_AMBER,
    APPLE_BG,
    APPLE_BLUE,
    APPLE_BORDER,
    APPLE_CARD,
    APPLE_CYAN,
    APPLE_GREEN,
    APPLE_RED,
    APPLE_SUB,
    APPLE_TEXT,
    ApplePillSlider,
    UI_FONT,
    UI_FONT_SEMI,
    apply_dark_titlebar,
    make_apple_btn,
)

VCP_INPUT_NAMES = {
    0x01: "VGA 1", 0x02: "VGA 2", 0x03: "DVI 1", 0x04: "DVI 2",
    0x0F: "DisplayPort 1", 0x10: "DisplayPort 2",
    0x11: "HDMI 1", 0x12: "HDMI 2", 0x13: "HDMI 3", 0x1B: "USB-C / DP-Alt",
}
VCP_COLOR_NAMES = {
    0x01: "sRGB", 0x02: "Native", 0x04: "5000K", 0x05: "6500K (Std)",
    0x06: "7500K", 0x07: "8200K", 0x08: "9300K", 0x0B: "User",
}


def show_advanced(ui, initial_target: Optional[str] = None) -> None:
    """Build and display the Multi-Tab DDC/CI Monitor & Paired LAN TV window."""
    if ui._tk_root is None:
        return
    if ui._advanced_root is not None:
        try:
            ui._advanced_root.lift()
            ui._advanced_root.focus_force()
            return
        except Exception:
            ui._advanced_root = None

    win = tk.Toplevel(ui._tk_root)
    ui._advanced_root = win
    win.title(f"DeskLink — Opcje ekranów (DDC/CI i TV) — {ui.mqtt_agent.identity['hostname']}")
    win.configure(bg=APPLE_BG)
    win.resizable(True, True)
    apply_dark_titlebar(win)

    style = ttk.Style(win)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("DL.TNotebook", background=APPLE_BG, borderwidth=0, tabmargins=[2, 4, 2, 0])
    style.configure("DL.TNotebook.Tab", background="#10131A", foreground="#A8B0BE", padding=[12, 6], borderwidth=0)
    style.map(
        "DL.TNotebook.Tab",
        background=[("selected", APPLE_BLUE), ("active", APPLE_ELEV)],
        foreground=[("selected", "#FFFFFF"), ("active", APPLE_TEXT)],
    )

    hdr = tk.Frame(win, bg=APPLE_BG)
    hdr.pack(fill="x", padx=14, pady=(10, 4))
    tk.Label(hdr, text="🎛 Opcje zaawansowane ekranów (DDC/CI i TV)", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 12)).pack(side="left")
    status_var = tk.StringVar(master=win, value="Odczytywanie monitorów DDC/CI...")
    tk.Label(win, textvariable=status_var, fg=APPLE_SUB, bg=APPLE_BG, font=(UI_FONT, 8)).pack(anchor="w", padx=14, pady=(0, 6))

    nb = ttk.Notebook(win, style="DL.TNotebook")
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
            70, lambda m=m_idx, c=code, v=val: threading.Thread(target=ui.backend.ddc_set_vcp, args=(m, c, v), daemon=True).start()
        )

    def _render(mons):
        if ui._advanced_root is None:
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
                for v_opt in caps[0x60] or [0x0F, 0x11, 0x12]:
                    make_apple_btn(
                        g, VCP_INPUT_NAMES.get(v_opt, f"0x{v_opt:02X}"),
                        lambda vo=v_opt: threading.Thread(target=ui.backend.ddc_set_vcp, args=(m_idx, 0x60, vo), daemon=True).start(),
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
                        lambda vo=v_opt: threading.Thread(target=ui.backend.ddc_set_vcp, args=(m_idx, 0x14, vo), daemon=True).start(),
                        font=(UI_FONT_SEMI, 8), padx=5, pady=4,
                    ).pack(side="left", expand=True, fill="x", padx=2)

        if ui.tv_ctrl and ui.tv_ctrl.enabled:
            tv_name = str(ui.cfg.get("tv_name") or "Telewizor")
            ttab = tk.Frame(nb, bg=APPLE_BG)
            nb.add(ttab, text=f"📺 {tv_name}")
            if initial_target and initial_target.lower() in tv_name.lower():
                select_idx = tab_idx
            tab_idx += 1

            tcard = tk.Frame(ttab, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
            tcard.pack(fill="x", padx=8, pady=8)
            tk.Label(tcard, text=f"PARAMETRY OBRAZU TV ({ui.cfg.get('tv_ip')})", fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8)).pack(anchor="w", padx=12, pady=(8, 4))

            tv_timers: dict[str, str] = {}
            for lbl_t, cur_v, accent, fn in [
                ("Kontrast OLED", ui.state["tv_contrast"], APPLE_CYAN, ui.tv_ctrl.set_contrast),
                ("Jasność", ui.state["tv_brightness"], APPLE_AMBER, ui.tv_ctrl.set_brightness),
                ("Kolor", ui.state.get("tv_color", 50), APPLE_GREEN, ui.tv_ctrl.set_color),
                ("Ostrość (0–10)", int(ui.state.get("tv_sharpness", 2)) * 10, APPLE_BLUE, lambda v: ui.tv_ctrl.set_sharpness(round(v / 10))),
            ]:
                r = tk.Frame(tcard, bg=APPLE_CARD)
                r.pack(fill="x", padx=12, pady=4)
                vv = tk.StringVar(master=win, value=f"{cur_v}%")
                top = tk.Frame(r, bg=APPLE_CARD)
                top.pack(fill="x")
                tk.Label(top, text=lbl_t, fg=APPLE_TEXT, bg=APPLE_CARD, font=(UI_FONT, 9)).pack(side="left")
                tk.Label(top, textvariable=vv, fg=APPLE_CYAN, bg=APPLE_CARD, font=(UI_FONT_SEMI, 9)).pack(side="right")

                def _tchg(iv, vvar=vv, f=fn, key=lbl_t):
                    vvar.set(f"{iv}%")
                    if key in tv_timers:
                        try:
                            win.after_cancel(tv_timers[key])
                        except Exception:
                            pass
                    tv_timers[key] = win.after(
                        80, lambda v=iv, fn_call=f: threading.Thread(target=fn_call, args=(v,), daemon=True).start()
                    )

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

        def _bg():
            mons = ui.backend.ddc_probe_monitors()
            ui.post(lambda m=mons: _render(m) if (ui._advanced_root is win and win.winfo_exists()) else None)

        threading.Thread(target=_bg, daemon=True, name="DeskLinkDdcProbe").start()

    make_apple_btn(hdr, "↻ Odśwież", _load, bg=APPLE_CARD, font=(UI_FONT_SEMI, 8), padx=8, pady=4).pack(side="right")

    def on_close():
        ui._advanced_root = None
        try:
            win.destroy()
        except Exception:
            pass

    win.protocol("WM_DELETE_WINDOW", on_close)
    win.bind("<Escape>", lambda _e: on_close())
    win.geometry("760x480")
    _load()
    win.focus_force()
