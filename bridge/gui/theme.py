"""Unified Visual Theme Constants and styling helpers for Wireless Serial Bridge v6."""

import ctypes
import sys
import tkinter as tk


def enable_windows_dpi_awareness() -> bool:
    """Enable System High-DPI awareness on Windows before creating tk.Tk() for crisp 4K/HiDPI text."""
    if sys.platform != "win32":
        return False
    try:
        # PROCESS_SYSTEM_DPI_AWARE (1): crisp native vector text on 4K/HiDPI displays with Tk 8.6
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return True
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
            return True
        except Exception:
            return False


def get_dpi_scale(root) -> float:
    """Return the Tk display DPI scale factor relative to 96 DPI (e.g. 1.0 at 100%, 2.0 at 200%)."""
    try:
        dpi = float(root.winfo_fpixels("1i"))
        if dpi > 0:
            return max(1.0, min(3.0, dpi / 96.0))
    except Exception:
        pass
    return 1.0


def scale_px(px: int, scale: float) -> int:
    """Scale a 96-DPI pixel measurement by the active display DPI scale factor."""
    return int(round(px * max(1.0, float(scale))))

BG_WINDOW = "#f0f4f8"
BG_CARD = "#f8fafc"
BG_INPUT = "#ffffff"
FG_PRIMARY = "#0f172a"
FG_SECONDARY = "#475569"
FG_ACCENT = "#0055aa"

ACCENT_BLUE = "#007acc"
ACCENT_BLUE_ACTIVE = "#005fa3"
ACCENT_GREEN = "#107c41"
ACCENT_GREEN_ACTIVE = "#0c5e31"
ACCENT_RED = "#c42b1c"
ACCENT_RED_ACTIVE = "#9e2013"
ACCENT_AMBER = "#d97706"
ACCENT_AMBER_ACTIVE = "#b45309"
ACCENT_TEAL = "#0d9488"
ACCENT_TEAL_ACTIVE = "#0f766e"
BTN_SLATE_BG = "#e2e8f0"
BTN_SLATE_ACTIVE = "#cbd5e1"
BTN_DARK_SLATE = "#475569"

FONT_TITLE = ("Segoe UI", 11, "bold")
FONT_CARD_TITLE = ("Segoe UI", 9, "bold")
FONT_UI = ("Segoe UI", 9)
FONT_UI_BOLD = ("Segoe UI", 9, "bold")
FONT_SMALL = ("Segoe UI", 8)
FONT_SMALL_BOLD = ("Segoe UI", 8, "bold")
FONT_SMALL_ITALIC = ("Segoe UI", 8, "italic")
FONT_MONO = ("Consolas", 9)
FONT_MONO_BOLD = ("Consolas", 9, "bold")


def make_styled_button(parent, text, command, kind="secondary", font=FONT_UI_BOLD, padx=10, pady=3, width=None):
    """Create a consistently styled button matching the unified theme."""
    palette = {
        "primary": (ACCENT_BLUE, "#ffffff", ACCENT_BLUE_ACTIVE),
        "success": (ACCENT_GREEN, "#ffffff", ACCENT_GREEN_ACTIVE),
        "danger": (ACCENT_RED, "#ffffff", ACCENT_RED_ACTIVE),
        "warning": (ACCENT_AMBER, "#ffffff", ACCENT_AMBER_ACTIVE),
        "teal": (ACCENT_TEAL, "#ffffff", ACCENT_TEAL_ACTIVE),
        "dark": (BTN_DARK_SLATE, "#ffffff", "#334155"),
        "secondary": (BTN_SLATE_BG, FG_PRIMARY, BTN_SLATE_ACTIVE),
    }
    bg, fg, abg = palette.get(kind, palette["secondary"])
    relief = "groove" if kind == "secondary" else "flat"
    bd = 1 if kind == "secondary" else 0
    scale = get_dpi_scale(parent)
    btn = tk.Button(
        parent,
        text=text,
        command=command,
        bg=bg,
        fg=fg,
        activebackground=abg,
        activeforeground=fg,
        font=font,
        relief=relief,
        bd=bd,
        cursor="hand2",
        padx=scale_px(padx, scale),
        pady=scale_px(pady, scale),
    )
    if width is not None:
        btn.configure(width=width)
    return btn


def attach_tooltip(widget, text: str, delay_ms: int = 450):
    """Attach a lightweight hover tooltip to a Tk widget (safe on destroy & headless tests)."""
    state = {"after_id": None, "tip": None}

    def _hide(_event=None):
        if state["after_id"] is not None:
            try:
                widget.after_cancel(state["after_id"])
            except Exception:
                pass
            state["after_id"] = None
        if state["tip"] is not None:
            try:
                state["tip"].destroy()
            except Exception:
                pass
            state["tip"] = None

    def _show():
        state["after_id"] = None
        try:
            if not widget.winfo_exists():
                return
            tip = tk.Toplevel(widget)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            lbl = tk.Label(
                tip,
                text=text,
                font=FONT_SMALL,
                fg="#f8fafc",
                bg="#1e293b",
                padx=8,
                pady=4,
                bd=1,
                relief="solid",
                justify="left",
            )
            lbl.pack()
            tip.update_idletasks()
            x = widget.winfo_rootx()
            y = widget.winfo_rooty() - tip.winfo_reqheight() - 6
            if y < 0:
                y = widget.winfo_rooty() + widget.winfo_height() + 6
            sw = widget.winfo_screenwidth()
            if x + tip.winfo_reqwidth() > sw - 8:
                x = max(4, sw - tip.winfo_reqwidth() - 8)
            tip.wm_geometry(f"+{x}+{y}")
            state["tip"] = tip
        except Exception:
            _hide()

    def _schedule(_event=None):
        _hide()
        try:
            state["after_id"] = widget.after(delay_ms, _show)
        except Exception:
            pass

    widget.bind("<Enter>", _schedule, add="+")
    widget.bind("<Leave>", _hide, add="+")
    widget.bind("<ButtonPress>", _hide, add="+")
    widget.bind("<Destroy>", _hide, add="+")

