"""Apple Control Center Obsidian dark theme widgets for Tkinter (Windows + Linux)."""
from __future__ import annotations

import sys
import tkinter as tk

APPLE_BG = "#141416"
APPLE_CARD = "#1E1E21"
APPLE_ELEV = "#28282C"
APPLE_HOVER = "#343439"
APPLE_PRESS = "#3E3E44"
APPLE_BORDER = "#2C2C2E"
APPLE_TEXT = "#F5F5F7"
APPLE_SUB = "#98989D"
APPLE_BLUE = "#0A84FF"
APPLE_GREEN = "#30D158"
APPLE_AMBER = "#FF9F0A"
APPLE_CYAN = "#64D2FF"
APPLE_RED = "#FF453A"
APPLE_PURPLE = "#BF5AF2"

UI_FONT = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
UI_FONT_SEMI = "Segoe UI Semibold" if sys.platform == "win32" else "DejaVu Sans"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"


class ApplePillSlider(tk.Canvas):
    """macOS Control Center-style 1:1 direct-manipulation pill slider."""

    def __init__(self, parent, value=50, accent=APPLE_AMBER, bg=APPLE_CARD, height=24, on_change=None):
        super().__init__(parent, height=height, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._val = max(0, min(100, int(round(float(value)))))
        self._accent = accent
        self._on_change = on_change
        self._h = height
        self._dragging = False
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Button-4>", lambda _e: self._step_wheel(5))
        self.bind("<Button-5>", lambda _e: self._step_wheel(-5))

    def set_accent(self, color: str) -> None:
        if color != self._accent:
            self._accent = color
            self._redraw()

    def _on_wheel(self, event):
        delta = getattr(event, "delta", 0)
        if delta != 0:
            self._step_wheel(5 if delta > 0 else -5)
        return "break"

    def _step_wheel(self, step: int):
        nv = max(0, min(100, self._val + step))
        if nv != self._val:
            self._val = nv
            self._redraw()
            if self._on_change:
                self._on_change(nv)
        return "break"

    def get(self) -> int:
        return self._val

    def set(self, val: float) -> None:
        nv = max(0, min(100, int(round(float(val)))))
        if nv != self._val:
            self._val = nv
            self._redraw()

    def _x_to_val(self, x: float) -> int:
        w = max(1, self.winfo_width())
        r = self._h / 2.0
        span = max(1.0, w - 2 * r)
        pct = (x - r) / span * 100.0
        return max(0, min(100, int(round(pct))))

    def _on_press(self, event):
        self._dragging = True
        self._update_from_x(event.x)

    def _on_drag(self, event):
        if self._dragging:
            self._update_from_x(event.x)

    def _on_release(self, _event):
        self._dragging = False
        self._redraw()

    def _update_from_x(self, x: float):
        nv = self._x_to_val(x)
        if nv != self._val:
            self._val = nv
            self._redraw()
            if self._on_change:
                self._on_change(nv)
        else:
            self._redraw()

    def _draw_pill(self, x1, y1, x2, y2, fill, outline=""):
        r = (y2 - y1) / 2.0
        if x2 - x1 < 2 * r:
            x2 = x1 + 2 * r
        self.create_oval(x1, y1, x1 + 2 * r, y2, fill=fill, outline=outline)
        self.create_oval(x2 - 2 * r, y1, x2, y2, fill=fill, outline=outline)
        self.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline="")

    def _redraw(self):
        self.delete("all")
        w = self.winfo_width()
        if w < 20:
            return
        h = self._h
        r = h / 2.0
        self._draw_pill(0, 1, w - 1, h - 1, fill=APPLE_ELEV)
        span = max(1.0, w - h)
        cx = r + (self._val / 100.0) * span
        self._draw_pill(0, 1, max(h, cx + r), h - 1, fill=self._accent)
        pad = 2 if self._dragging else 3
        self.create_oval(cx - (r - pad), pad, cx + (r - pad), h - pad, fill="#FFFFFF", outline="")


def make_apple_btn(
    parent,
    text,
    command,
    bg=APPLE_ELEV,
    hover_bg=APPLE_HOVER,
    press_bg=APPLE_PRESS,
    fg=APPLE_TEXT,
    font=(UI_FONT_SEMI, 9),
    padx=10,
    pady=6,
):
    lbl = tk.Label(parent, text=text, bg=bg, fg=fg, font=font, padx=padx, pady=pady, cursor="hand2")
    state = {"bg": bg, "hover": hover_bg, "press": press_bg, "inside": False}

    def set_colors(new_bg, new_hover=None, new_press=None, new_fg=None):
        state["bg"] = new_bg
        if new_hover:
            state["hover"] = new_hover
        if new_press:
            state["press"] = new_press
        lbl.config(bg=state["hover"] if state["inside"] else state["bg"])
        if new_fg is not None:
            lbl.config(fg=new_fg)

    lbl.bind("<Enter>", lambda _e: (state.__setitem__("inside", True), lbl.config(bg=state["hover"])))
    lbl.bind("<Leave>", lambda _e: (state.__setitem__("inside", False), lbl.config(bg=state["bg"])))
    lbl.bind("<ButtonPress-1>", lambda _e: lbl.config(bg=state["press"]))

    def _on_rel(_e):
        lbl.config(bg=state["hover"] if state["inside"] else state["bg"])
        if state["inside"] and command:
            command()

    lbl.bind("<ButtonRelease-1>", _on_rel)
    lbl._set_colors = set_colors
    return lbl


class AppleToggle(tk.Canvas):
    """Crisp pill-shaped ON/OFF toggle switch (replaces ugly Tk checkbuttons on Win & Linux)."""

    def __init__(
        self,
        parent,
        variable: tk.BooleanVar | None = None,
        value: bool = False,
        command=None,
        on_color: str = APPLE_GREEN,
        off_color: str = "#2A2D36",
        bg: str = APPLE_CARD,
        width: int = 38,
        height: int = 20,
    ):
        super().__init__(parent, width=width, height=height, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._tw = width
        self._th = height
        self._on_color = on_color
        self._off_color = off_color
        self._command = command
        self._var = variable if variable is not None else tk.BooleanVar(master=parent, value=bool(value))
        self.bind("<Button-1>", self._on_click)
        self.bind("<Configure>", lambda _e: self._redraw())
        try:
            self._var.trace_add("write", lambda *_a: self._redraw())
        except Exception:
            pass
        self._redraw()

    def get(self) -> bool:
        return bool(self._var.get())

    def set(self, val: bool) -> None:
        self._var.set(bool(val))
        self._redraw()

    def _on_click(self, _e=None):
        self._var.set(not bool(self._var.get()))
        self._redraw()
        if self._command:
            try:
                self._command(bool(self._var.get()))
            except TypeError:
                self._command()

    def _redraw(self):
        self.delete("all")
        w, h = self._tw, self._th
        on = bool(self._var.get())
        fill = self._on_color if on else self._off_color
        outline = "#4ADE80" if (on and self._on_color == APPLE_GREEN) else (
            "#22D3EE" if (on and self._on_color == APPLE_CYAN) else "#3E4352"
        )
        r = h / 2.0
        self.create_oval(1, 1, h - 1, h - 1, fill=fill, outline=outline)
        self.create_oval(w - h + 1, 1, w - 1, h - 1, fill=fill, outline=outline)
        self.create_rectangle(r, 1, w - r, h - 1, fill=fill, outline="")
        self.create_line(r, 1, w - r, 1, fill=outline)
        self.create_line(r, h - 1, w - r, h - 1, fill=outline)
        pad = 3
        d = h - 2 * pad
        kx = (w - pad - d) if on else pad
        knob_col = "#FFFFFF" if on else "#B8BEC8"
        self.create_oval(kx, pad, kx + d, pad + d, fill=knob_col, outline="")


def make_toggle_row(
    parent,
    label: str,
    variable: tk.BooleanVar,
    subtitle: str = "",
    command=None,
    bg: str = APPLE_CARD,
    on_color: str = APPLE_GREEN,
    font_size: int = 10,
) -> tuple[tk.Frame, AppleToggle]:
    """Full-width clickable row with label (+ optional subtitle) on left and AppleToggle on right."""
    row = tk.Frame(parent, bg=bg, cursor="hand2")
    left = tk.Frame(row, bg=bg, cursor="hand2")
    left.pack(side="left", fill="x", expand=True)
    l1 = tk.Label(left, text=label, bg=bg, fg=APPLE_TEXT, font=(UI_FONT_SEMI, font_size), anchor="w", cursor="hand2")
    l1.pack(fill="x", anchor="w")
    l2 = None
    if subtitle:
        l2 = tk.Label(left, text=subtitle, bg=bg, fg=APPLE_SUB, font=(UI_FONT, max(8, font_size - 1)), anchor="w", cursor="hand2")
        l2.pack(fill="x", anchor="w")
    tog = AppleToggle(row, variable=variable, command=command, on_color=on_color, bg=bg)
    tog.pack(side="right", padx=(10, 0))
    for w in (row, left, l1) + ((l2,) if l2 else ()):
        w.bind("<Button-1>", lambda _e: tog._on_click())
    return row, tog


class AppleSegmented(tk.Frame):
    """Flat modern segmented control (replaces legacy Tk Radiobuttons)."""

    def __init__(self, parent, options: list[tuple[str, str]], variable: tk.StringVar, command=None, bg: str = APPLE_CARD):
        super().__init__(parent, bg="#0D0F14", highlightbackground=APPLE_BORDER, highlightthickness=1, padx=3, pady=3)
        self._var = variable
        self._command = command
        self._btns: dict[str, tk.Label] = {}
        for val, text in options:
            b = tk.Label(
                self,
                text=text,
                bg="#0D0F14",
                fg=APPLE_SUB,
                font=(UI_FONT_SEMI, 9),
                padx=12,
                pady=5,
                cursor="hand2",
            )
            b.pack(side="left", padx=2)
            b.bind("<Button-1>", lambda _e, v=val: self._select(v))
            self._btns[val] = b
        self._refresh()

    def _select(self, val: str) -> None:
        self._var.set(val)
        self._refresh()
        if self._command:
            try:
                self._command(val)
            except TypeError:
                self._command()

    def _refresh(self) -> None:
        cur = self._var.get()
        for val, b in self._btns.items():
            if val == cur:
                b.config(bg=APPLE_BLUE, fg="#FFFFFF")
            else:
                b.config(bg="#0D0F14", fg=APPLE_SUB)


def apply_dark_titlebar(win: tk.Misc) -> None:
    """Enable native dark titlebar on Windows 10/11 and replace default Tk feather icon."""
    try:
        from PIL import Image, ImageDraw, ImageTk

        img = Image.new("RGBA", (32, 32), (0, 0, 0, 255))
        dr = ImageDraw.Draw(img)
        dr.rectangle([0, 0, 31, 31], outline=(48, 209, 88, 255), width=2)
        dr.rectangle([8, 8, 23, 23], fill=(10, 132, 255, 255))
        photo = ImageTk.PhotoImage(img)
        win.iconphoto(False, photo)
        win._desklink_icon_ref = photo  # prevent GC
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        import ctypes

        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        val = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 1903+)
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_int(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            if res == 0:
                break
    except Exception:
        pass
