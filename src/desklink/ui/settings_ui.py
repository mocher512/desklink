"""4-Tab Settings window for DeskLink: Ogólne i HA | Czujniki | Oświetlenie i ekrany | Dźwięki i powiadomienia."""
from __future__ import annotations

import sys
import threading
import tkinter as tk
from tkinter import simpledialog, ttk
import webbrowser

from desklink.ambilight import discover_wled_devices, list_serial_ports
from desklink.config import load_config, save_config, update_config
from desklink.ha_voice import REFRESH_OPTION_LABEL, fetch_ha_assist_pipelines, list_audio_devices
from desklink.philips_tv import JointSpaceClient
from desklink.sensors import SENSOR_CATALOG, needs_hardware_backend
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
    APPLE_RED,
    APPLE_SUB,
    APPLE_TEXT,
    AppleSegmented,
    AppleToggle,
    MONO_FONT,
    UI_FONT,
    UI_FONT_SEMI,
    apply_dark_titlebar,
    make_apple_btn,
    make_toggle_row,
)


def _configure_settings_styles(win: tk.Toplevel) -> None:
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


def _build_audio_device_picker(
    win: tk.Toplevel,
    parent: tk.Frame,
    *,
    is_input: bool,
    initial_id: str,
    empty_label: str,
    refresh_msg: str,
    status_lbl: tk.Label,
    f_body: int,
):
    """Build a readonly audio device Combobox with built-in refresh option; returns (row, sel_id_ref, dev_map, refresh_fn)."""
    row = tk.Frame(parent, bg=APPLE_CARD)
    var_label = tk.StringVar(master=win, value="")
    sel_id = {"id": initial_id}
    dev_map: dict[str, str] = {}
    cb = ttk.Combobox(row, textvariable=var_label, state="readonly", font=(UI_FONT, f_body))
    cb.pack(side="left", fill="x", expand=True, padx=(0, 8))

    def _refresh():
        devs = list_audio_devices(is_input=is_input)
        dev_map.clear()
        vals = []
        matched = ""
        for d in devs:
            lbl = f"{d.name}  [{d.id}]"
            dev_map[lbl] = d.id
            vals.append(lbl)
            if d.id == sel_id["id"]:
                matched = lbl
        vals.append(REFRESH_OPTION_LABEL)
        cb["values"] = vals
        if matched:
            var_label.set(matched)
        elif devs:
            var_label.set(vals[0])
            sel_id["id"] = devs[0].id
        else:
            var_label.set(empty_label)

    def _on_sel(_e=None):
        cur = var_label.get()
        if cur == REFRESH_OPTION_LABEL:
            _refresh()
            status_lbl.config(text=refresh_msg, fg=APPLE_GREEN)
        elif cur in dev_map:
            sel_id["id"] = dev_map[cur]

    cb.bind("<<ComboboxSelected>>", _on_sel)
    _refresh()
    return row, sel_id, dev_map, _refresh


def show_settings(ui, initial_tab: int = 0) -> None:
    """Build and display the 4-tab Settings window."""
    if ui._tk_root is None:
        return
    if ui._settings_root is not None:
        try:
            ui._settings_root.lift()
            ui._settings_root.focus_force()
            sel_fn = getattr(ui._settings_root, "_select_tab_fn", None)
            if callable(sel_fn):
                sel_fn(initial_tab)
            return
        except Exception:
            ui._settings_root = None

    cfg = load_config(ui._config_path)
    win = tk.Toplevel(ui._tk_root)
    ui._settings_root = win
    win.title("DeskLink — Ustawienia")
    win.configure(bg=APPLE_BG)
    win.resizable(True, True)
    apply_dark_titlebar(win)

    f_body = 11 if sys.platform != "win32" else 10
    f_small = f_body - 1
    _configure_settings_styles(win)

    # Top header
    hdr_bar = tk.Frame(win, bg=APPLE_BG)
    hdr_bar.pack(fill="x", padx=18, pady=(14, 8))
    tk.Label(hdr_bar, text="⚙ Ustawienia DeskLink", fg=APPLE_TEXT, bg=APPLE_BG, font=(UI_FONT_SEMI, 15, "bold")).pack(side="left")

    # Footer
    footer_wrap = tk.Frame(win, bg="#0D0F14", highlightthickness=1, highlightbackground=APPLE_BORDER)
    footer_wrap.pack(side="bottom", fill="x")
    status_lbl = tk.Label(footer_wrap, text="", fg=APPLE_GREEN, bg="#0D0F14", font=(UI_FONT_SEMI, 9), anchor="w")
    status_lbl.pack(fill="x", padx=18, pady=(6, 0))
    brow = tk.Frame(footer_wrap, bg="#0D0F14")
    brow.pack(fill="x", padx=18, pady=(4, 12))

    # Flat tab bar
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
    tab_scroll_cvs: dict[int, tk.Canvas] = {}
    active_scroll_cv = {"cv": None}

    def _select_tab(idx: int):
        idx = max(0, min(len(tab_frames) - 1, int(idx)))
        for i, fr in enumerate(tab_frames):
            if i == idx:
                fr.pack(fill="both", expand=True)
            else:
                fr.pack_forget()
        for i, b in enumerate(tab_btns):
            b.config(bg=APPLE_BLUE if i == idx else "#10131A", fg="#FFFFFF" if i == idx else "#A8B0BE")
        if idx in tab_scroll_cvs:
            active_scroll_cv["cv"] = tab_scroll_cvs[idx]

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

    def _safe_ui(fn):
        ui.post(lambda: fn() if (ui._settings_root is win and win.winfo_exists()) else None)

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
        for ti, tf in enumerate(tab_frames):
            if tf is tab_frame:
                tab_scroll_cvs[ti] = cv
                break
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
            def _sync_vis(_on=None):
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
    # TAB 1: OGÓLNE I HA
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

            if ui._settings_root is not None:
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

    _, _, sys_c = _make_scard(gen_body, "⚙ SYSTEM I ZDALNE STEROWANIE", APPLE_AMBER)
    v_auto = tk.BooleanVar(master=win, value=ui.backend.get_autostart_enabled())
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
        lambda: webbrowser.open(f"http://{ui.state.get('ip') or '127.0.0.1'}:{cfg.get('remote_port', 8765)}"),
        bg=APPLE_ELEV, fg=APPLE_BLUE, font=(UI_FONT_SEMI, f_small), padx=12, pady=6,
    ).pack(anchor="w", pady=(6, 0))

    # ================================================================
    # TAB 2: CZUJNIKI (Apka / HA)
    # ================================================================
    sens_body = _make_scroll_tab(tab_sens)
    _, _, sens_c = _make_scard(sens_body, "📊 CZUJNIKI — PODGLĄD W APLIKACJI I WYSYŁKA DO HA", APPLE_CYAN)

    v_def_age = tk.StringVar(master=win, value=str(cfg.get("sensor_default_max_age", 30)))
    ctrl_s = tk.Frame(sens_c, bg=APPLE_CARD)
    ctrl_s.pack(fill="x", pady=(0, 8))

    ui_sensor_vars: dict[str, tk.BooleanVar] = {}
    ha_sensor_vars: dict[str, tk.BooleanVar] = {}
    age_sensor_vars: dict[str, tk.StringVar] = {}
    fast_sensor_vars: dict[str, tk.BooleanVar] = {}
    delta_sensor_vars: dict[str, tk.StringVar] = {}
    sensor_val_labels: dict[str, tk.Label] = {}

    def _format_live_state(sid: str, unit: str) -> str:
        v = ui.state.get(sid)
        if v is None:
            return "—"
        u = f" {unit}" if unit else ""
        return f"{v:.1f}{u}" if isinstance(v, float) else f"{v}{u}"

    def _run_probe():
        status_lbl.config(text="Skanowanie dostępnych parametrów sprzętowych...", fg=APPLE_CYAN)

        def _bg():
            res = ui.backend.probe_all_sensors(include_hardware=True)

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

            if ui._settings_root is not None:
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
        updates = {
            "enabled_sensors": new_ha,
            "ui_sensors": new_ui,
            "sensor_default_max_age": def_age,
            "sensor_overrides": new_ov,
        }
        ui.cfg.update(updates)
        update_config(updates, ui._config_path)
        combined = {sid: (new_ha.get(sid, False) or new_ui.get(sid, False)) for sid in new_ha}
        ui.backend.configure_hardware_sensors(combined)
        ui.mqtt_agent.publish_discovery()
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

    tbl = tk.Frame(sens_c, bg=APPLE_CARD)
    tbl.pack(fill="x")
    for ci, htxt in enumerate(("Czujnik", "Bieżąca", "W apce", "Do HA", "Szybka zmiana", "Próg (Δ)", "Co (s)")):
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

        def _sync_delta_entry(_on=None, ent=d_ent, fv=v_fast):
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
    # TAB 3: OŚWIETLENIE I EKRANY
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
    v_ambi_baud = tk.StringVar(master=win, value=str(cfg.get("ambilight_usb_baudrate", 115200)))
    v_ambi_ip = tk.StringVar(master=win, value=str(cfg.get("ambilight_wled_ip", "") or ""))

    _, whdr, w_c = _make_scard(l_body, "💡 WLED / AMBILIGHT (HYPERHDR)", APPLE_CYAN, toggle_var=v_ambi_en)
    hyper_res_lbl = tk.Label(whdr, text="⚡ HyperHDR: ...", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, f_small))
    hyper_res_lbl.pack(side="right", padx=(0, 12))

    def _poll_hyper_res():
        if ui._settings_root is not win:
            return
        try:
            if ui.ambilight.enabled and ui.state.get("ambilight_running", False):
                hcpu, hram = ui.ambilight.get_resource_usage()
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

                    _safe_ui(_done)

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
            usb_cb = ttk.Combobox(dyn_holder, textvariable=v_ambi_usb, values=list_serial_ports() + [REFRESH_OPTION_LABEL], width=18, font=(UI_FONT, f_body))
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

    def _safe_int(val: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(round(float(val.strip())))))
        except Exception:
            return default

    def _apply_led_live():
        updates = {
            "ambilight_transport": v_ambi_tr.get().strip(),
            "ambilight_usb_port": v_ambi_usb.get().strip(),
            "ambilight_usb_baudrate": _safe_int(v_ambi_baud.get(), 115200, 9600, 2000000),
            "ambilight_wled_ip": v_ambi_ip.get().strip(),
            "ambilight_fps": _safe_int(v_ambi_fps.get(), 30, 5, 120),
        }
        ui.cfg.update(updates)
        update_config(updates, ui._config_path)
        if not ui.ambilight.enabled:
            status_lbl.config(text="Zapisano w config.json (włącz Ambilight i zapisz).", fg=APPLE_AMBER)
            return
        status_lbl.config(text="Zapisywanie do hyperhdr.db i restartowanie HyperHDR...", fg=APPLE_CYAN)

        def _bg():
            res = ui.ambilight.apply_transport_config()
            _safe_ui(lambda r=res: status_lbl.config(text=("✓ " if r[0] else "✕ ") + r[1], fg=APPLE_GREEN if r[0] else APPLE_RED))

        threading.Thread(target=_bg, daemon=True).start()

    make_apple_btn(wact, "Zastosuj i przeładuj", _apply_led_live, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="left", padx=(0, 6))
    make_apple_btn(wact, "↻ Restartuj", lambda: threading.Thread(target=ui.ambilight.restart, daemon=True).start(), bg=APPLE_ELEV, fg=APPLE_AMBER, font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="left", padx=(0, 6))
    make_apple_btn(wact, "🌐 WebUI", lambda: webbrowser.open(f"http://127.0.0.1:{v_ambi_port.get().strip() or '8090'}"), bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, f_small), padx=10, pady=5).pack(side="right")

    # --- Card B: Telewizor LAN ---
    v_tv_en = tk.BooleanVar(master=win, value=bool(cfg.get("tv_enabled", False)))
    v_tv_user = tk.StringVar(master=win, value=str(cfg.get("tv_user", "") or ""))
    v_tv_pass = tk.StringVar(master=win, value=str(cfg.get("tv_pass", "") or ""))
    v_tv_con_as_bri = tk.BooleanVar(master=win, value=bool(cfg.get("tv_use_contrast_as_brightness", True)))
    v_tv_sync = tk.BooleanVar(master=win, value=bool(cfg.get("tv_sync_with_screens", False)))

    _, _, tv_c = _make_scard(l_body, "📺 TELEWIZOR LAN (ANDROID TV / PHILIPS JOINTSPACE)", APPLE_CYAN, toggle_var=v_tv_en)
    tvf = tk.Frame(tv_c, bg=APPLE_CARD)
    tvf.pack(fill="x", pady=(0, 6))
    tvf.columnconfigure(0, weight=1)
    tvf.columnconfigure(1, weight=1)
    v_tv_name, _ = _add_field(tvf, 0, 0, "Nazwa telewizora", cfg.get("tv_name", "Telewizor") or "Telewizor")
    v_tv_ip, _ = _add_field(tvf, 0, 1, "Adres IP telewizora", cfg.get("tv_ip", "") or "")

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
                _safe_ui(lambda: status_lbl.config(text="✕ TV nie odpowiedział na parowanie (port 1926).", fg=APPLE_RED))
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

                        _safe_ui(_ok)
                    else:
                        _safe_ui(lambda: status_lbl.config(text="✕ Błędny PIN lub odrzucone parowanie.", fg=APPLE_RED))

                threading.Thread(target=_grant, daemon=True).start()

            _safe_ui(_ask_pin)

        threading.Thread(target=_bg, daemon=True).start()

    def _test_tv():
        ip = v_tv_ip.get().strip()
        if not ip:
            status_lbl.config(text="Wpisz IP TV!", fg=APPLE_AMBER)
            return

        def _bg():
            pic = JointSpaceClient(ip, v_tv_user.get().strip(), v_tv_pass.get()).get_picture()
            msg = f"✓ TV OK: Kontrast {pic.get('contrast')}%, Jasność {pic.get('brightness')}%" if pic else "✕ Brak odpowiedzi / wymaga parowania PIN"
            _safe_ui(lambda: status_lbl.config(text=msg, fg=APPLE_GREEN if pic else APPLE_RED))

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

    def _add_cal_row(
        key: str, label: str, sync_init: bool, mul_i: float, off_i: int, min_i: int, max_i: int,
        color: str = APPLE_GREEN, sync_var: tk.BooleanVar | None = None,
    ):
        nonlocal row_idx
        vs = sync_var if sync_var is not None else tk.BooleanVar(master=win, value=sync_init)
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

    for m in ui.backend.list_monitors():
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
        sync_var=v_ambi_sync,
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
            sync_var=v_tv_sync,
        )

    # ================================================================
    # TAB 4: DŹWIĘKI I POWIADOMIENIA
    # ================================================================
    aud_body = _make_scroll_tab(tab_audio)

    v_notif = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_enabled", True)))
    v_notif_mute = tk.BooleanVar(master=win, value=bool(cfg.get("notifications_muted", False)))
    v_notif_snd = tk.BooleanVar(master=win, value=bool(cfg.get("notification_sounds", True)))

    _, _, notif_c = _make_scard(aud_body, "🔔 POWIADOMIENIA Z HOME ASSISTANT", APPLE_AMBER, toggle_var=v_notif)
    make_toggle_row(notif_c, "Dźwięki powiadomień", v_notif_snd, font_size=f_body)[0].pack(fill="x", pady=3)
    make_toggle_row(notif_c, "🔕 Wycisz powiadomienia (Nie przeszkadzać)", v_notif_mute, font_size=f_body)[0].pack(fill="x", pady=3)
    make_apple_btn(
        notif_c, "🔔 Testuj powiadomienie",
        lambda: threading.Thread(
            target=ui.mqtt_agent.notifier.handle_notify,
            args=('{"title":"DeskLink","message":"Test powiadomienia!","sound":"chime","popup":true,"duration":4}',),
            daemon=True,
        ).start(),
        bg=APPLE_ELEV, fg=APPLE_CYAN, font=(UI_FONT_SEMI, f_small), padx=12, pady=6,
    ).pack(anchor="w", pady=(6, 0))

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

    tk.Label(v_c, text="Urządzenie wyjściowe (głośniki / komunikaty TTS):", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w", pady=(10, 3))
    r_out, sel_out_id, out_map, _refresh_outputs = _build_audio_device_picker(
        win, v_c,
        is_input=False,
        initial_id=str(cfg.get("voice_output_device", "") or ""),
        empty_label="Domyślne systemowe",
        refresh_msg="Odświeżono listę wyjść audio.",
        status_lbl=status_lbl,
        f_body=f_body,
    )
    r_out.pack(fill="x", pady=(0, 8))
    make_apple_btn(
        r_out, "🔊 Test",
        lambda: threading.Thread(target=lambda: ui.voice.play_test_output(sel_out_id["id"]) if ui.voice else None, daemon=True).start(),
        bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6,
    ).pack(side="left")

    tk.Label(v_c, text="Mikrofon (wejście dla Asystenta HA):", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w", pady=(4, 3))
    r_in, sel_in_id, _, _ = _build_audio_device_picker(
        win, v_c,
        is_input=True,
        initial_id=str(cfg.get("voice_input_device", "") or ""),
        empty_label="Domyślny mikrofon systemowy",
        refresh_msg="Odświeżono listę mikrofonów.",
        status_lbl=status_lbl,
        f_body=f_body,
    )
    r_in.pack(fill="x", pady=(0, 6))

    vu_row = tk.Frame(v_c, bg=APPLE_CARD)
    vu_row.pack(fill="x", pady=(4, 2))
    vu_canvas = tk.Canvas(vu_row, height=20, bg="#101216", highlightthickness=1, highlightbackground=APPLE_BORDER)
    vu_canvas.pack(side="left", fill="x", expand=True)
    vu_pct_lbl = tk.Label(vu_row, text="0%", fg=APPLE_SUB, bg=APPLE_CARD, font=(MONO_FONT, f_small, "bold"), width=5, anchor="e")
    vu_pct_lbl.pack(side="left", padx=(8, 0))
    vu_peak = {"val": 0.0}

    def _draw_vu(lv: float):
        if ui._settings_root is not win:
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
                ratio = (i + 1) / segs
                if i < lit:
                    col = APPLE_RED if ratio > 0.85 else (APPLE_AMBER if ratio > 0.65 else APPLE_GREEN)
                elif i == pk_idx and vu_peak["val"] > 0.05:
                    col = "#FFFFFF"
                else:
                    col = "#24262E"
                vu_canvas.create_rectangle(x0, 3, x0 + sw_s, h - 3, fill=col, outline="")
            pct = int(round(lv * 100))
            vu_pct_lbl.config(
                text=f"{pct}%",
                fg=APPLE_RED if pct > 85 else (APPLE_AMBER if pct > 65 else (APPLE_GREEN if pct > 5 else APPLE_SUB)),
            )
        except Exception:
            pass

    win.after(60, lambda: _draw_vu(0.0))

    def _test_mic():
        if not ui.voice:
            return
        vu_peak["val"] = 0.0
        status_lbl.config(text="Test mikrofonu (6 s) — mów do mikrofonu (zielony=OK, żółty=głośno, czerwony=przester)", fg=APPLE_CYAN)
        ui.voice.start_mic_vu_test(
            sel_in_id["id"],
            on_level=lambda lv: _safe_ui(lambda x=lv: _draw_vu(x)),
            duration=6.0,
        )

    make_apple_btn(r_in, "🎙 Test", _test_mic, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6).pack(side="left")

    # --- Card 3: Arylic Audio Bridge ---
    v_ary_en = tk.BooleanVar(master=win, value=bool(cfg.get("arylic_enabled", False)))
    v_ary_v100 = tk.BooleanVar(master=win, value=bool(cfg.get("arylic_virtual_100", True)))
    v_ary_phys = tk.StringVar(master=win, value=str(cfg.get("arylic_physical_device", "") or ""))

    _, _, ary_c = _make_scard(aud_body, "🔊 ARYLIC / ZEWNĘTRZNY DAC (100% PCM + GAŁKA 1:1)", APPLE_GREEN, toggle_var=v_ary_en)
    make_toggle_row(ary_c, "Utwórz wirtualne wyjście 100% PCM (PipeWire / VB-Cable)", v_ary_v100, font_size=f_body)[0].pack(fill="x", pady=(0, 8))

    ar_grid = tk.Frame(ary_c, bg=APPLE_CARD)
    ar_grid.pack(fill="x")
    ar_grid.columnconfigure(0, weight=1)
    ar_grid.columnconfigure(1, weight=2)
    v_ary_ip, _ = _add_field(ar_grid, 0, 0, "Adres IP Arylic", cfg.get("arylic_ip", "") or "")
    f_dac = tk.Frame(ar_grid, bg=APPLE_CARD)
    f_dac.grid(row=0, column=1, sticky="ew", padx=(12, 0), pady=4)
    tk.Label(f_dac, text="Fizyczny DAC / wyjście USB", fg=APPLE_SUB, bg=APPLE_CARD, font=(UI_FONT, f_small)).pack(anchor="w")
    phys_dac_vals = [v for v in out_map.values() if v and "desklink_arylic_virtual" not in v]
    ttk.Combobox(f_dac, textvariable=v_ary_phys, values=phys_dac_vals, font=(UI_FONT, f_body)).pack(fill="x", pady=(3, 0))

    def _apply_arylic_now():
        updates = {
            "arylic_enabled": bool(v_ary_en.get()),
            "arylic_ip": v_ary_ip.get().strip(),
            "arylic_virtual_100": bool(v_ary_v100.get()),
            "arylic_physical_device": v_ary_phys.get().strip(),
        }
        ui.cfg.update(updates)
        update_config(updates, ui._config_path)
        if not ui.arylic:
            return
        status_lbl.config(text="Konfigurowanie wyjścia 100% i sprawdzanie Arylic...", fg=APPLE_CYAN)

        def _bg():
            ok, msg = ui.arylic.setup_virtual_output_now() if v_ary_v100.get() else ui.arylic.test_connection()
            if ok and v_ary_en.get():
                ui.arylic.start()

            def _done():
                _refresh_outputs()
                status_lbl.config(text=("✓ " if ok else "✕ ") + msg, fg=APPLE_GREEN if ok else APPLE_RED)

            if ui._settings_root is not None:
                win.after(0, _done)

        threading.Thread(target=_bg, daemon=True).start()

    make_apple_btn(ary_c, "Zastosuj i utwórz wyjście 100%", _apply_arylic_now, bg=APPLE_BLUE, fg="#FFFFFF", font=(UI_FONT_SEMI, f_small), padx=12, pady=6).pack(anchor="w", pady=(8, 0))

    def on_close():
        if ui.voice:
            ui.voice.stop_mic_vu_test()
        if ui._settings_root is not None:
            ui._settings_root = None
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
        new_cfg = load_config(ui._config_path)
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
                "ambilight_fps": _safe_int(v_ambi_fps.get(), 30, 5, 120),
                "ambilight_transport": v_ambi_tr.get().strip() or "webui",
                "ambilight_usb_port": v_ambi_usb.get().strip(),
                "ambilight_usb_baudrate": _safe_int(v_ambi_baud.get(), 115200, 9600, 2000000),
                "ambilight_wled_ip": v_ambi_ip.get().strip(),
                "ambilight_auto_off_on_display_off": bool(v_ambi_off.get()),
                "ambilight_auto_resume": bool(v_ambi_off.get()),
                "ambilight_sync_brightness": bool(v_ambi_sync.get()),
                "sync_laptop_keys": bool(v_fn_sync.get()),
                "monitor_sync_map": new_smap,
                "monitor_calibrations": new_cals,
                "tv_enabled": bool(v_tv_en.get()),
                "tv_name": v_tv_name.get().strip() or "Telewizor",
                "tv_ip": v_tv_ip.get().strip(),
                "tv_user": v_tv_user.get().strip(),
                "tv_pass": v_tv_pass.get(),
                "tv_use_contrast_as_brightness": bool(v_tv_con_as_bri.get()),
                "tv_sync_with_screens": bool(v_tv_sync.get()),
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
                "sensor_default_max_age": _safe_int(v_def_age.get(), 30, 1, 86400),
                "sensor_overrides": _collect_sensor_overrides(),
            }
        )
        save_config(new_cfg, ui._config_path)
        ui.backend.set_autostart_enabled(bool(v_auto.get()))
        on_close()
        threading.Thread(target=ui._on_restart, daemon=True).start()

    if ui._on_quit is not None:
        make_apple_btn(
            brow, "⏻ Zakończ DeskLink",
            lambda: (on_close(), ui._on_quit()),
            bg="#362124", hover_bg="#4D292D", fg=APPLE_RED, font=(UI_FONT_SEMI, f_small), padx=12, pady=7,
        ).pack(side="left")

    make_apple_btn(brow, "✓ Zapisz i uruchom ponownie", on_save, bg=APPLE_GREEN, fg="#FFFFFF", font=(UI_FONT_SEMI, f_body), padx=18, pady=7).pack(side="right")
    make_apple_btn(brow, "Anuluj", on_close, bg=APPLE_ELEV, font=(UI_FONT_SEMI, f_body), padx=16, pady=7).pack(side="right", padx=(0, 8))

    win.protocol("WM_DELETE_WINDOW", on_close)
    win.bind("<Escape>", lambda _e: on_close())
    _select_tab(initial_tab)
    win.update_idletasks()
    sw_s, sh_s = win.winfo_screenwidth(), win.winfo_screenheight()
    win.geometry(f"{min(980, max(820, sw_s - 60))}x{min(720, max(600, sh_s - 80))}")
    win.minsize(780, 560)
    win.after(40, win.focus_force)
