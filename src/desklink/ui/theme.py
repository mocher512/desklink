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
