"""Unified Dual-Theme Engine (Dark Slate Midnight / Light / Windows System) and styling helpers."""

import ctypes
import sys
import tkinter as tk
from tkinter import ttk
from ctypes import wintypes

if sys.platform == "win32":
    try:
        import winreg
    except ImportError:
        winreg = None
else:
    winreg = None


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


def get_windows_work_area(root=None):
    """Return visible screen work area `(left, top, width, height)` excluding the Windows taskbar."""
    if sys.platform == "win32":
        try:
            rect = wintypes.RECT()
            # SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 640 and h >= 480:
                    return (int(rect.left), int(rect.top), int(w), int(h))
        except Exception:
            pass
    if root is not None:
        try:
            sw = int(root.winfo_screenwidth())
            sh = int(root.winfo_screenheight())
            return (0, 0, sw, max(480, sh - 60))
        except Exception:
            pass
    return (0, 0, 1280, 720)


def detect_windows_theme() -> str:
    """Detect Windows Apps Light/Dark preference via Registry; defaults to 'dark' if unavailable."""
    if sys.platform == "win32" and winreg is not None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if int(val) == 1 else "dark"
        except Exception:
            pass
    return "dark"


VALID_THEME_MODES = ("dark", "light", "system")
DEFAULT_THEME_MODE = "dark"


def normalize_theme_mode(mode: str) -> str:
    m = str(mode or "").strip().lower()
    return m if m in VALID_THEME_MODES else DEFAULT_THEME_MODE


def resolve_theme_mode(mode: str) -> str:
    m = normalize_theme_mode(mode)
    if m == "system":
        return detect_windows_theme()
    return m


def apply_windows_titlebar_theme(window, dark: bool) -> bool:
    """Toggle Windows 10/11 native DWM immersive dark title bar on a Tk root or Toplevel window."""
    if sys.platform != "win32" or window is None:
        return False
    try:
        if not window.winfo_exists():
            return False
        window.update_idletasks()
        wid = window.winfo_id()
        hwnd = ctypes.windll.user32.GetParent(wid) or wid
        if not hwnd:
            return False
        val = ctypes.c_int(1 if dark else 0)
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 20H1+), fallback 19 (Win10 1903)
        res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
        if res != 0:
            res = dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(val), ctypes.sizeof(val))
        # Subtle non-client repaint so an already-visible title bar flips immediately
        try:
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020
            ctypes.windll.user32.SetWindowPos(
                hwnd, 0, 0, 0, 0, 0,
                SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        except Exception:
            pass
        return res == 0
    except Exception:
        return False


# ============================================================================
# Dual-Theme Color Palettes (Dark: Slate Midnight | Light: Slate Daylight)
# ============================================================================
LIGHT_THEME = {
    "name": "light",
    "is_dark": False,
    "bg_window": "#f0f4f8",
    "bg_card": "#ffffff",
    "bg_input": "#ffffff",
    "bg_terminal": "#ffffff",
    "bg_disabled_input": "#f1f5f9",
    "border": "#cbd5e1",
    "border_subtle": "#e2e8f0",
    "divider": "#cbd5e1",
    "fg_primary": "#0f172a",
    "fg_secondary": "#475569",
    "fg_muted": "#64748b",
    "fg_accent": "#0055aa",
    "accent_blue": "#007acc",
    "accent_blue_active": "#005fa3",
    "accent_green": "#107c41",
    "accent_green_active": "#0c5e31",
    "accent_red": "#c42b1c",
    "accent_red_active": "#9e2013",
    "accent_amber": "#d97706",
    "accent_amber_active": "#b45309",
    "accent_teal": "#0d9488",
    "accent_teal_active": "#0f766e",
    "btn_slate_bg": "#e2e8f0",
    "btn_slate_active": "#cbd5e1",
    "btn_slate_border": "#cbd5e1",
    "btn_dark_bg": "#475569",
    "btn_dark_active": "#334155",
    "btn_disabled_bg": "#e2e8f0",
    "btn_disabled_fg": "#94a3b8",
    "btn_disabled_border": "#cbd5e1",
    "switch_track_bg": "#1e293b",
    "switch_track_border": "#1e293b",
    "switch_unselected_bg": "#334155",
    "switch_unselected_hover": "#475569",
    "switch_unselected_fg": "#cbd5e1",
    "switch_active_dot_fg": "#5eead4",
    "status_ok": "#107c41",
    "status_warn": "#b45309",
    "status_err": "#dc2626",
    "status_info": "#0055aa",
    "status_teal": "#0d9488",
    "status_muted": "#475569",
    "log_warn": "#b45309",
    "log_err": "#dc2626",
    "log_port": "#0f766e",
    "log_dbg": "#64748b",
    "data_tx": "#1d4ed8",
    "data_rx": "#047857",
    "data_uart": "#b45309",
    "select_bg": "#007acc",
    "select_fg": "#ffffff",
    "tab_bg": "#e2e8f0",
    "tab_fg": "#334155",
    "tab_selected_bg": "#ffffff",
    "tab_selected_fg": "#0f172a",
    "tab_hover_bg": "#cbd5e1",
    "scroll_bg": "#cbd5e1",
    "scroll_trough": "#f1f5f9",
    "tooltip_bg": "#1e293b",
    "tooltip_fg": "#f8fafc",
    "tooltip_border": "#334155",
    "banner_err_bg": "#fef2f2",
    "banner_err_fg": "#991b1b",
    "banner_err_border": "#ef4444",
    "graph_grid": "#e2e8f0",
    "graph_axis": "#94a3b8",
    "graph_jitter_band": "#dbeafe",
    "graph_esp_arq": "#7c3aed",
    "graph_warn_40": "#ef4444",
}

DARK_THEME = {
    "name": "dark",
    "is_dark": True,
    "bg_window": "#0f172a",
    "bg_card": "#1e293b",
    "bg_input": "#0b1120",
    "bg_terminal": "#0b1120",
    "bg_disabled_input": "#162032",
    "border": "#334155",
    "border_subtle": "#263348",
    "divider": "#334155",
    "fg_primary": "#f1f5f9",
    "fg_secondary": "#94a3b8",
    "fg_muted": "#64748b",
    "fg_accent": "#38bdf8",
    "accent_blue": "#0284c7",
    "accent_blue_active": "#0369a1",
    "accent_green": "#15803d",
    "accent_green_active": "#166534",
    "accent_red": "#dc2626",
    "accent_red_active": "#b91c1c",
    "accent_amber": "#d97706",
    "accent_amber_active": "#b45309",
    "accent_teal": "#0d9488",
    "accent_teal_active": "#0f766e",
    "btn_slate_bg": "#273449",
    "btn_slate_active": "#334155",
    "btn_slate_border": "#3b4c68",
    "btn_dark_bg": "#334155",
    "btn_dark_active": "#475569",
    "btn_disabled_bg": "#172032",
    "btn_disabled_fg": "#64748b",
    "btn_disabled_border": "#263348",
    "switch_track_bg": "#0b1120",
    "switch_track_border": "#334155",
    "switch_unselected_bg": "#1e293b",
    "switch_unselected_hover": "#334155",
    "switch_unselected_fg": "#94a3b8",
    "switch_active_dot_fg": "#5eead4",
    "status_ok": "#4ade80",
    "status_warn": "#fbbf24",
    "status_err": "#f87171",
    "status_info": "#38bdf8",
    "status_teal": "#2dd4bf",
    "status_muted": "#94a3b8",
    "log_warn": "#fbbf24",
    "log_err": "#f87171",
    "log_port": "#2dd4bf",
    "log_dbg": "#94a3b8",
    "data_tx": "#38bdf8",
    "data_rx": "#4ade80",
    "data_uart": "#fbbf24",
    "select_bg": "#0284c7",
    "select_fg": "#ffffff",
    "tab_bg": "#162032",
    "tab_fg": "#94a3b8",
    "tab_selected_bg": "#1e293b",
    "tab_selected_fg": "#f8fafc",
    "tab_hover_bg": "#273449",
    "scroll_bg": "#334155",
    "scroll_trough": "#0b1120",
    "tooltip_bg": "#0b1120",
    "tooltip_fg": "#f1f5f9",
    "tooltip_border": "#475569",
    "banner_err_bg": "#3b151a",
    "banner_err_fg": "#fecaca",
    "banner_err_border": "#ef4444",
    "graph_grid": "#1e293b",
    "graph_axis": "#64748b",
    "graph_jitter_band": "#1e3a5f",
    "graph_esp_arq": "#a78bfa",
    "graph_warn_40": "#f87171",
}

_ACTIVE_PALETTE = dict(DARK_THEME)


def get_palette(resolved_mode: str = None) -> dict:
    """Return the palette dict for 'dark' or 'light' (defaults to currently active palette)."""
    if resolved_mode is None:
        return dict(_ACTIVE_PALETTE)
    return dict(DARK_THEME if str(resolved_mode).lower() == "dark" else LIGHT_THEME)


def set_active_palette(resolved_mode: str) -> dict:
    """Set the module-level active palette so newly created widgets inherit it automatically."""
    global _ACTIVE_PALETTE
    _ACTIVE_PALETTE = dict(DARK_THEME if str(resolved_mode).lower() == "dark" else LIGHT_THEME)
    return dict(_ACTIVE_PALETTE)


# Legacy module-level constants preserved for backwards-compatibility
BG_WINDOW = LIGHT_THEME["bg_window"]
BG_CARD = LIGHT_THEME["bg_card"]
BG_INPUT = LIGHT_THEME["bg_input"]
FG_PRIMARY = LIGHT_THEME["fg_primary"]
FG_SECONDARY = LIGHT_THEME["fg_secondary"]
FG_ACCENT = LIGHT_THEME["fg_accent"]

ACCENT_BLUE = LIGHT_THEME["accent_blue"]
ACCENT_BLUE_ACTIVE = LIGHT_THEME["accent_blue_active"]
ACCENT_GREEN = LIGHT_THEME["accent_green"]
ACCENT_GREEN_ACTIVE = LIGHT_THEME["accent_green_active"]
ACCENT_RED = LIGHT_THEME["accent_red"]
ACCENT_RED_ACTIVE = LIGHT_THEME["accent_red_active"]
ACCENT_AMBER = LIGHT_THEME["accent_amber"]
ACCENT_AMBER_ACTIVE = LIGHT_THEME["accent_amber_active"]
ACCENT_TEAL = LIGHT_THEME["accent_teal"]
ACCENT_TEAL_ACTIVE = LIGHT_THEME["accent_teal_active"]
BTN_SLATE_BG = LIGHT_THEME["btn_slate_bg"]
BTN_SLATE_ACTIVE = LIGHT_THEME["btn_slate_active"]
BTN_DARK_SLATE = LIGHT_THEME["btn_dark_bg"]

FONT_TITLE = ("Segoe UI", 11, "bold")
FONT_CARD_TITLE = ("Segoe UI", 9, "bold")
FONT_UI = ("Segoe UI", 9)
FONT_UI_BOLD = ("Segoe UI", 9, "bold")
FONT_SMALL = ("Segoe UI", 8)
FONT_SMALL_BOLD = ("Segoe UI", 8, "bold")
FONT_SMALL_ITALIC = ("Segoe UI", 8, "italic")
FONT_MONO = ("Consolas", 9)
FONT_MONO_BOLD = ("Consolas", 9, "bold")


def _button_colors_for_kind(kind: str, palette: dict):
    """Return `(bg, fg, active_bg, border_color)` for a semantic button kind in the given palette."""
    mapping = {
        "primary": (palette["accent_blue"], "#ffffff", palette["accent_blue_active"], palette["accent_blue"]),
        "success": (palette["accent_green"], "#ffffff", palette["accent_green_active"], palette["accent_green"]),
        "danger": (palette["accent_red"], "#ffffff", palette["accent_red_active"], palette["accent_red"]),
        "warning": (palette["accent_amber"], "#ffffff", palette["accent_amber_active"], palette["accent_amber"]),
        "teal": (palette["accent_teal"], "#ffffff", palette["accent_teal_active"], palette["accent_teal"]),
        "dark": (palette["btn_dark_bg"], "#ffffff", palette["btn_dark_active"], palette["btn_dark_bg"]),
        "secondary": (
            palette["btn_slate_bg"],
            palette["fg_primary"],
            palette["btn_slate_active"],
            palette["btn_slate_border"],
        ),
    }
    return mapping.get(kind, mapping["secondary"])


class ThemedButton(tk.Button):
    """tk.Button subclass with automatic theme-aware styling and high-contrast disabled state.

    When `state='disabled'` is set on any colored button (e.g. `Re-apply Now`, `Upload Firmware OTA`,
    `Apply Live`), the button automatically switches to a clean neutral muted surface with readable
    dimmed text instead of leaving Windows gray disabled text on a vivid blue/green background.
    """

    def __init__(self, parent, kind="secondary", palette=None, **kwargs):
        self._btn_kind = kind
        self._palette = dict(palette or _ACTIVE_PALETTE)
        self._custom_override = None  # Optional explicit (bg, fg, abg) set by dynamic callers
        self._is_disabled = False
        super().__init__(parent, **kwargs)
        self._apply_visual_state()

    def set_kind(self, kind: str):
        self._btn_kind = kind
        self._custom_override = None
        self._apply_visual_state()

    def apply_theme(self, palette: dict):
        self._palette = dict(palette)
        self._apply_visual_state()

    def _apply_visual_state(self):
        p = self._palette
        if self._is_disabled:
            if self._custom_override is not None and self._custom_override[0] is not None:
                # Explicit busy override (e.g. amber 'Working...' while disabled): keep crisp fg
                bg, fg, abg = self._custom_override
                super().configure(
                    bg=bg,
                    fg=fg,
                    activebackground=abg or bg,
                    activeforeground=fg,
                    disabledforeground=fg,
                    highlightthickness=0,
                    cursor="arrow",
                )
            else:
                super().configure(
                    bg=p["btn_disabled_bg"],
                    fg=p["btn_disabled_fg"],
                    activebackground=p["btn_disabled_bg"],
                    activeforeground=p["btn_disabled_fg"],
                    disabledforeground=p["btn_disabled_fg"],
                    highlightthickness=1,
                    highlightbackground=p["btn_disabled_border"],
                    highlightcolor=p["btn_disabled_border"],
                    cursor="arrow",
                )
            return

        if self._custom_override is not None and self._custom_override[0] is not None:
            bg, fg, abg = self._custom_override
            super().configure(
                bg=bg,
                fg=fg,
                activebackground=abg or bg,
                activeforeground=fg,
                disabledforeground=p["btn_disabled_fg"],
                highlightthickness=0,
                cursor="hand2",
            )
            return

        bg, fg, abg, bdr = _button_colors_for_kind(self._btn_kind, p)
        is_sec = (self._btn_kind == "secondary")
        super().configure(
            bg=bg,
            fg=fg,
            activebackground=abg,
            activeforeground=fg,
            disabledforeground=p["btn_disabled_fg"],
            relief="flat",
            bd=0,
            highlightthickness=1 if is_sec else 0,
            highlightbackground=bdr,
            highlightcolor=bdr,
            cursor="hand2",
        )

    def configure(self, cnf=None, **kw):
        if cnf is None and not kw:
            return super().configure()
        merged = {}
        if isinstance(cnf, dict):
            merged.update(cnf)
        elif isinstance(cnf, str):
            return super().configure(cnf)
        merged.update(kw)

        state_changed = "state" in merged
        new_state = merged.get("state")
        if state_changed:
            self._is_disabled = (str(new_state).lower() == "disabled")

        has_explicit_bg = ("bg" in merged or "background" in merged)
        if has_explicit_bg:
            bg = merged.get("bg", merged.get("background"))
            fg = merged.get("fg", merged.get("foreground", "#ffffff"))
            abg = merged.get("activebackground", bg)
            self._custom_override = (bg, fg, abg)
            # If caller also disabled with explicit bg (e.g. Working...), guarantee readable disabled fg
            if self._is_disabled and "disabledforeground" not in merged:
                merged["disabledforeground"] = fg
        elif state_changed and not self._is_disabled and self._custom_override is not None:
            # Restoring from disabled without explicit bg: keep custom override unless cleared
            pass

        res = super().configure(**merged)
        if state_changed and not has_explicit_bg:
            if self._is_disabled:
                # Clear stale normal override on plain disable so neutral muted style applies cleanly
                self._custom_override = None
            self._apply_visual_state()
        return res

    config = configure


def make_styled_button(parent, text, command, kind="secondary", font=FONT_UI_BOLD, padx=10, pady=3, width=None):
    """Create a consistently styled, theme-aware flat button with high-contrast disabled state."""
    scale = get_dpi_scale(parent)
    btn = ThemedButton(
        parent,
        kind=kind,
        palette=_ACTIVE_PALETTE,
        text=text,
        command=command,
        font=font,
        relief="flat",
        bd=0,
        cursor="hand2",
        padx=scale_px(padx, scale),
        pady=scale_px(pady, scale),
    )
    if width is not None:
        btn.configure(width=width)
    return btn


def _hex_to_rgb(h: str):
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _blend_hex(fg_rgb, bg_rgb, alpha: float) -> str:
    a = max(0.0, min(1.0, float(alpha)))
    r = int(round(fg_rgb[0] * a + bg_rgb[0] * (1.0 - a)))
    g = int(round(fg_rgb[1] * a + bg_rgb[1] * (1.0 - a)))
    b = int(round(fg_rgb[2] * a + bg_rgb[2] * (1.0 - a)))
    return f"#{r:02x}{g:02x}{b:02x}"


def _dist_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-9:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    cx, cy = ax + t * dx, ay + t * dy
    return ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5


def _render_checkbox_photo(root, size: int, bg_hex: str, fill_hex: str, border_hex: str, check_hex: str = None, pad_right: int = 0):
    """Render a crisp 2x2 anti-aliased rounded checkbox with a true checkmark (✓) in pure Tk."""
    total_w = size + max(0, int(pad_right))
    img = tk.PhotoImage(master=root, width=total_w, height=size)
    bg_rgb = _hex_to_rgb(bg_hex)
    fill_rgb = _hex_to_rgb(fill_hex)
    bdr_rgb = _hex_to_rgb(border_hex)
    chk_rgb = _hex_to_rgb(check_hex) if check_hex else None

    rad = max(2.2, size * 0.22)
    bdr_w = max(1.0, size * 0.085)
    m = 0.7
    half = size * 0.5 - m
    cx0 = size * 0.5
    cy0 = size * 0.5

    # Checkmark geometry (Windows 11 Fluent proportions)
    p1 = (size * 0.23, size * 0.52)
    p2 = (size * 0.42, size * 0.71)
    p3 = (size * 0.78, size * 0.30)
    stroke_r = max(0.95, size * 0.085)

    pad_tail = [bg_hex] * max(0, int(pad_right))
    rows = []
    sub = (-0.25, 0.25)
    for y in range(size):
        row_cols = []
        for x in range(size):
            r_acc = g_acc = b_acc = 0.0
            for sy in sub:
                py = y + 0.5 + sy
                for sx in sub:
                    px = x + 0.5 + sx
                    qx = abs(px - cx0) - (half - rad)
                    qy = abs(py - cy0) - (half - rad)
                    outside = ((max(qx, 0.0) ** 2) + (max(qy, 0.0) ** 2)) ** 0.5
                    sdf = outside + min(max(qx, qy), 0.0) - rad

                    if sdf > 0.0:
                        col = bg_rgb
                    elif sdf > -bdr_w:
                        col = bdr_rgb
                    else:
                        col = fill_rgb

                    if chk_rgb is not None and sdf <= 0.0:
                        d1 = _dist_seg(px, py, p1[0], p1[1], p2[0], p2[1])
                        d2 = _dist_seg(px, py, p2[0], p2[1], p3[0], p3[1])
                        if min(d1, d2) <= stroke_r:
                            col = chk_rgb

                    r_acc += col[0]
                    g_acc += col[1]
                    b_acc += col[2]
            row_cols.append(f"#{int(round(r_acc * 0.25)):02x}{int(round(g_acc * 0.25)):02x}{int(round(b_acc * 0.25)):02x}")
        if pad_tail:
            row_cols.extend(pad_tail)
        rows.append("{" + " ".join(row_cols) + "}")
    img.put(" ".join(rows))
    return img


def _render_radio_photo(root, size: int, bg_hex: str, fill_hex: str, border_hex: str, dot_hex: str = None, pad_right: int = 0):
    """Render a crisp 2x2 anti-aliased circular radio indicator in pure Tk."""
    total_w = size + max(0, int(pad_right))
    img = tk.PhotoImage(master=root, width=total_w, height=size)
    bg_rgb = _hex_to_rgb(bg_hex)
    fill_rgb = _hex_to_rgb(fill_hex)
    bdr_rgb = _hex_to_rgb(border_hex)
    dot_rgb = _hex_to_rgb(dot_hex) if dot_hex else None

    cx0 = size * 0.5
    cy0 = size * 0.5
    outer_r = size * 0.5 - 0.7
    bdr_w = max(1.0, size * 0.09)
    inner_dot_r = size * 0.21

    pad_tail = [bg_hex] * max(0, int(pad_right))
    rows = []
    sub = (-0.25, 0.25)
    for y in range(size):
        row_cols = []
        for x in range(size):
            r_acc = g_acc = b_acc = 0.0
            for sy in sub:
                py = y + 0.5 + sy
                for sx in sub:
                    px = x + 0.5 + sx
                    dist = ((px - cx0) ** 2 + (py - cy0) ** 2) ** 0.5
                    if dist > outer_r:
                        col = bg_rgb
                    elif dist > outer_r - bdr_w:
                        col = bdr_rgb
                    elif dot_rgb is not None and dist <= inner_dot_r:
                        col = dot_rgb
                    else:
                        col = fill_rgb
                    r_acc += col[0]
                    g_acc += col[1]
                    b_acc += col[2]
            row_cols.append(f"#{int(round(r_acc * 0.25)):02x}{int(round(g_acc * 0.25)):02x}{int(round(b_acc * 0.25)):02x}")
        if pad_tail:
            row_cols.extend(pad_tail)
        rows.append("{" + " ".join(row_cols) + "}")
    img.put(" ".join(rows))
    return img


def _ensure_dark_indicator_elements(root, style, palette: dict, dpi_scale: float):
    """Create and cache DPI-scaled checkmark (✓) & round radio indicator elements for Dark Mode."""
    sz = max(14, scale_px(14, dpi_scale))
    gap = scale_px(5, dpi_scale)
    cache = getattr(root, "_wsb_dark_ind_cache", None)
    if cache is None:
        cache = {}
        root._wsb_dark_ind_cache = cache

    key = (sz, gap, palette["bg_card"], palette["accent_blue"])
    if key not in cache:
        bg_card = palette["bg_card"]
        bg_in = palette["bg_input"]
        bg_dis = palette["bg_disabled_input"]
        bdr = palette["border"]
        accent = palette["accent_blue"]
        fg_mut = palette["fg_muted"]
        cache[key] = {
            "chk_off": _render_checkbox_photo(root, sz, bg_card, bg_in, bdr, None, pad_right=gap),
            "chk_on": _render_checkbox_photo(root, sz, bg_card, accent, accent, "#ffffff", pad_right=gap),
            "chk_dis_off": _render_checkbox_photo(root, sz, bg_card, bg_dis, bdr, None, pad_right=gap),
            "chk_dis_on": _render_checkbox_photo(root, sz, bg_card, bg_dis, bdr, fg_mut, pad_right=gap),
            "rad_off": _render_radio_photo(root, sz, bg_card, bg_in, bdr, None, pad_right=gap),
            "rad_on": _render_radio_photo(root, sz, bg_card, accent, accent, "#ffffff", pad_right=gap),
            "rad_dis_off": _render_radio_photo(root, sz, bg_card, bg_dis, bdr, None, pad_right=gap),
            "rad_dis_on": _render_radio_photo(root, sz, bg_card, bg_dis, bdr, fg_mut, pad_right=gap),
        }

    imgs = cache[key]
    existing = set(style.element_names())
    if "DarkCheck.indicator" not in existing:
        try:
            style.element_create(
                "DarkCheck.indicator",
                "image",
                imgs["chk_off"],
                ("disabled", "selected", imgs["chk_dis_on"]),
                ("disabled", imgs["chk_dis_off"]),
                ("selected", imgs["chk_on"]),
                border=0,
                sticky="w",
            )
        except tk.TclError:
            pass
    if "DarkRadio.indicator" not in existing:
        try:
            style.element_create(
                "DarkRadio.indicator",
                "image",
                imgs["rad_off"],
                ("disabled", "selected", imgs["rad_dis_on"]),
                ("disabled", imgs["rad_dis_off"]),
                ("selected", imgs["rad_on"]),
                border=0,
                sticky="w",
            )
        except tk.TclError:
            pass

    gap = scale_px(6, dpi_scale)
    chk_layout = [
        ("Checkbutton.padding", {
            "sticky": "nswe",
            "children": [
                ("DarkCheck.indicator", {"side": "left", "sticky": ""}),
                ("Checkbutton.focus", {
                    "side": "left",
                    "sticky": "w",
                    "children": [("Checkbutton.label", {"sticky": "nswe"})],
                }),
            ],
        })
    ]
    rad_layout = [
        ("Radiobutton.padding", {
            "sticky": "nswe",
            "children": [
                ("DarkRadio.indicator", {"side": "left", "sticky": ""}),
                ("Radiobutton.focus", {
                    "side": "left",
                    "sticky": "w",
                    "children": [("Radiobutton.label", {"sticky": "nswe"})],
                }),
            ],
        })
    ]
    for st_name in ("Card.TCheckbutton", "CardSmall.TCheckbutton"):
        style.layout(st_name, chk_layout)
        style.configure(st_name, padding=(0, 1, 2, 1), compound="left")
    style.layout("Card.TRadiobutton", rad_layout)
    style.configure("Card.TRadiobutton", padding=(0, 1, 2, 1), compound="left")
    # Add clean spacing between indicator image and label via focus padding
    style.configure("Card.TCheckbutton", focuscolor=palette["bg_card"])
    style.configure("CardSmall.TCheckbutton", focuscolor=palette["bg_card"])
    style.configure("Card.TRadiobutton", focuscolor=palette["bg_card"])
    try:
        # Spacing between custom image indicator and text label
        style.configure("Card.TCheckbutton", indicatormargin=(0, 0, gap, 0))
        style.configure("CardSmall.TCheckbutton", indicatormargin=(0, 0, gap, 0))
        style.configure("Card.TRadiobutton", indicatormargin=(0, 0, gap, 0))
    except Exception:
        pass


def configure_ttk_styles(root, palette: dict, dpi_scale: float = 1.0):
    """Configure ttk.Style and Combobox Listbox option defaults for the active Dark or Light palette."""
    style = ttk.Style(root)
    available = style.theme_names()
    is_dark = bool(palette.get("is_dark"))

    if is_dark:
        if "clam" in available:
            style.theme_use("clam")
    else:
        if "vista" in available:
            style.theme_use("vista")
        elif "clam" in available:
            style.theme_use("clam")

    bg_win = palette["bg_window"]
    bg_card = palette["bg_card"]
    bg_in = palette["bg_input"]
    bg_dis_in = palette["bg_disabled_input"]
    fg_pri = palette["fg_primary"]
    fg_sec = palette["fg_secondary"]
    fg_mut = palette["fg_muted"]
    bdr = palette["border"]
    accent = palette["accent_blue"]

    # Base frames, separators & paned sash
    style.configure("TFrame", background=bg_win)
    style.configure("Card.TFrame", background=bg_card)
    style.configure("TSeparator", background=bdr)
    style.configure("TPanedwindow", background=bg_win)
    style.configure("Sash", sashthickness=scale_px(6, dpi_scale), gripcount=0, background=bg_win)

    # Notebook & Tabs — tuned to match Light (vista) width & clean subtle lift with ZERO vertical drop
    tab_pad = (scale_px(10, dpi_scale), scale_px(6, dpi_scale))
    if is_dark:
        style.configure(
            "TNotebook",
            background=bg_win,
            borderwidth=1,
            bordercolor=bdr,
            lightcolor=bg_win,
            darkcolor=bg_win,
            tabmargins=(scale_px(2, dpi_scale), scale_px(4, dpi_scale), scale_px(2, dpi_scale), 0),
        )
        style.configure(
            "TNotebook.Tab",
            font=FONT_UI_BOLD,
            padding=tab_pad,
            background=palette["tab_bg"],
            foreground=palette["tab_fg"],
            borderwidth=1,
            lightcolor=palette["tab_bg"],
            darkcolor=bg_win,
            bordercolor=bdr,
            focuscolor=palette["tab_selected_bg"],
        )
        # Explicitly map IDENTICAL padding on selected so clam's built-in "6 4 6 2" never shrinks the active tab!
        style.map(
            "TNotebook.Tab",
            padding=[("selected", tab_pad), ("!selected", tab_pad)],
            background=[
                ("selected", palette["tab_selected_bg"]),
                ("active", palette["tab_hover_bg"]),
            ],
            foreground=[
                ("selected", palette["tab_selected_fg"]),
                ("active", fg_pri),
            ],
            lightcolor=[
                ("selected", palette["tab_selected_bg"]),
                ("active", palette["tab_hover_bg"]),
            ],
            bordercolor=[
                ("selected", accent),
                ("active", bdr),
            ],
            expand=[("selected", (0, scale_px(2, dpi_scale), 0, 0))],
        )
    else:
        style.configure(
            "TNotebook",
            background=bg_win,
            borderwidth=0,
            tabmargins=(scale_px(2, dpi_scale), scale_px(3, dpi_scale), scale_px(2, dpi_scale), 0),
        )
        style.configure(
            "TNotebook.Tab",
            font=FONT_UI_BOLD,
            padding=tab_pad,
        )
        style.map(
            "TNotebook.Tab",
            padding=[("selected", tab_pad), ("!selected", tab_pad)],
        )

    # Checkbuttons & Radiobuttons on cards
    if is_dark:
        _ensure_dark_indicator_elements(root, style, palette, dpi_scale)
    else:
        # Restore native vista/default check & radio layouts when switching back to Light Mode
        try:
            base_chk = style.layout("TCheckbutton")
            base_rad = style.layout("TRadiobutton")
            if base_chk:
                style.layout("Card.TCheckbutton", base_chk)
                style.layout("CardSmall.TCheckbutton", base_chk)
            if base_rad:
                style.layout("Card.TRadiobutton", base_rad)
        except Exception:
            pass

    for st_name, fnt in (
        ("Card.TCheckbutton", FONT_UI),
        ("CardSmall.TCheckbutton", FONT_SMALL),
        ("Card.TRadiobutton", FONT_UI),
    ):
        style.configure(
            st_name,
            background=bg_card,
            foreground=fg_pri,
            font=fnt,
            focuscolor=bg_card,
        )
        if is_dark:
            style.map(
                st_name,
                background=[("active", bg_card), ("disabled", bg_card)],
                foreground=[("disabled", fg_mut), ("active", fg_pri)],
            )
        else:
            style.map(
                st_name,
                background=[("active", bg_card), ("disabled", bg_card)],
                foreground=[("disabled", fg_mut)],
            )

    # Comboboxes & Dropdown Listbox colors
    if is_dark:
        style.configure(
            "TCombobox",
            fieldbackground=bg_in,
            background=palette["btn_slate_bg"],
            foreground=fg_pri,
            arrowcolor=fg_pri,
            bordercolor=bdr,
            lightcolor=bdr,
            darkcolor=bdr,
            selectbackground=accent,
            selectforeground="#ffffff",
            insertcolor=fg_pri,
        )
        style.map(
            "TCombobox",
            fieldbackground=[
                ("disabled", bg_dis_in),
                ("readonly", bg_in),
                ("focus", bg_in),
            ],
            foreground=[
                ("disabled", fg_mut),
                ("readonly", fg_pri),
            ],
            background=[
                ("disabled", bg_dis_in),
                ("active", palette["btn_slate_active"]),
                ("readonly", palette["btn_slate_bg"]),
            ],
            arrowcolor=[
                ("disabled", fg_mut),
                ("active", "#ffffff"),
            ],
        )
        style.configure(
            "Horizontal.TProgressbar",
            background=accent,
            troughcolor=bg_in,
            bordercolor=bdr,
            lightcolor=accent,
            darkcolor=accent,
        )
        style.configure(
            "Vertical.TScrollbar",
            background=palette["scroll_bg"],
            troughcolor=palette["scroll_trough"],
            arrowcolor=fg_sec,
            bordercolor=palette["scroll_trough"],
            lightcolor=palette["scroll_bg"],
            darkcolor=palette["scroll_bg"],
            gripcount=0,
        )
        style.map(
            "Vertical.TScrollbar",
            background=[("active", "#475569"), ("pressed", "#64748b")],
            arrowcolor=[("active", "#f8fafc")],
        )
    else:
        style.configure(
            "TCombobox",
            fieldbackground=bg_in,
            foreground=fg_pri,
        )
        style.configure("Horizontal.TProgressbar", background=accent)

    try:
        root.option_add("*TCombobox*Listbox.background", bg_in)
        root.option_add("*TCombobox*Listbox.foreground", fg_pri)
        root.option_add("*TCombobox*Listbox.selectBackground", palette["select_bg"])
        root.option_add("*TCombobox*Listbox.selectForeground", palette["select_fg"])
    except Exception:
        pass


def tag_widget_role(widget, role: str):
    """Attach a semantic theme role to a Tk widget so live theme repaints preserve its intent."""
    try:
        widget._theme_role = role
    except Exception:
        pass
    return widget


def apply_theme_to_widget_tree(widget, palette: dict):
    """Recursively repaint standard Tk widgets and ThemedButtons to match `palette`."""
    if widget is None:
        return
    try:
        if not widget.winfo_exists():
            return
    except Exception:
        return

    role = getattr(widget, "_theme_role", None)
    if role == "skip":
        return

    p = palette
    is_dark = bool(p.get("is_dark"))
    try:
        if isinstance(widget, ThemedButton):
            widget.apply_theme(p)
        elif isinstance(widget, (tk.Tk, tk.Toplevel)):
            widget.configure(bg=p["bg_window"])
        elif isinstance(widget, tk.LabelFrame):
            fg = p["fg_secondary"] if role == "subcard" else p["fg_primary"]
            widget.configure(
                bg=p["bg_card"],
                fg=fg,
                highlightbackground=p["border"],
                highlightcolor=p["border"],
                relief="solid" if is_dark else "groove",
                bd=1,
            )
        elif isinstance(widget, tk.Frame):
            if role == "window":
                widget.configure(bg=p["bg_window"])
            elif role == "divider":
                widget.configure(bg=p["divider"])
            elif role == "input_box":
                widget.configure(
                    bg=p["bg_input"],
                    highlightthickness=1,
                    highlightbackground=p["border"],
                    bd=0 if is_dark else 1,
                    relief="flat" if is_dark else "solid",
                )
            elif role == "bottom_card":
                widget.configure(
                    bg=p["bg_card"],
                    highlightthickness=1,
                    highlightbackground=p["border"],
                    bd=0 if is_dark else 1,
                    relief="flat" if is_dark else "groove",
                )
            elif role == "banner_err":
                widget.configure(
                    bg=p["banner_err_bg"],
                    highlightthickness=1,
                    highlightbackground=p["banner_err_border"],
                )
            elif role == "card":
                widget.configure(bg=p["bg_card"])
            else:
                # Infer container surface from parent (tabs sit on bg_window; inner rows sit on bg_card)
                parent_cls = ""
                try:
                    parent_w = widget.nametowidget(widget.winfo_parent())
                    parent_cls = parent_w.winfo_class()
                    parent_role = getattr(parent_w, "_theme_role", None)
                except Exception:
                    parent_role = None
                if parent_cls in ("TNotebook", "Tk", "Toplevel") or parent_role == "window":
                    widget.configure(bg=p["bg_window"])
                else:
                    widget.configure(bg=p["bg_card"])
        elif isinstance(widget, tk.Label):
            # Determine surface bg from parent frame
            bg = p["bg_card"]
            try:
                parent_w = widget.nametowidget(widget.winfo_parent())
                parent_role = getattr(parent_w, "_theme_role", None)
                if parent_role == "window" or parent_w.winfo_class() in ("TNotebook", "Tk", "Toplevel"):
                    bg = p["bg_window"]
                elif parent_role == "input_box":
                    bg = p["bg_input"]
                elif parent_role == "banner_err":
                    bg = p["banner_err_bg"]
                elif isinstance(parent_w, (tk.Frame, tk.LabelFrame)):
                    bg = parent_w.cget("bg")
            except Exception:
                pass
            if role == "fg_accent":
                fg = p["fg_accent"]
            elif role == "fg_secondary":
                fg = p["fg_secondary"]
            elif role == "fg_muted":
                fg = p["fg_muted"]
            elif role == "legend_tx":
                fg = p["data_tx"]
            elif role == "legend_rx":
                fg = p["data_rx"]
            elif role == "legend_uart":
                fg = p["data_uart"]
            elif role == "banner_err_fg":
                fg = p["banner_err_fg"]
            elif role == "status_dynamic":
                # Keep dynamic status fg refreshed by dedicated update method; only update bg
                widget.configure(bg=bg)
                fg = None
            else:
                # Heuristic for untagged static labels: preserve secondary vs primary intent
                cur_fg = str(widget.cget("fg")).lower()
                if cur_fg in (LIGHT_THEME["fg_accent"], DARK_THEME["fg_accent"]):
                    fg = p["fg_accent"]
                elif cur_fg in (
                    LIGHT_THEME["fg_secondary"],
                    DARK_THEME["fg_secondary"],
                    LIGHT_THEME["fg_muted"],
                    DARK_THEME["fg_muted"],
                ):
                    fg = p["fg_secondary"]
                else:
                    fg = p["fg_primary"]
            if fg is not None:
                widget.configure(bg=bg, fg=fg)
        elif isinstance(widget, tk.Entry):
            widget.configure(
                bg=p["bg_input"],
                fg=p["fg_primary"],
                insertbackground=p["fg_primary"],
                disabledbackground=p["bg_disabled_input"],
                disabledforeground=p["fg_muted"],
                readonlybackground=p["bg_disabled_input"],
                selectbackground=p["select_bg"],
                selectforeground=p["select_fg"],
                relief="flat" if is_dark else "sunken",
                bd=0 if is_dark else 1,
                highlightthickness=1,
                highlightbackground=p["border"],
                highlightcolor=p["accent_blue"],
            )
        elif isinstance(widget, tk.Text):
            widget.configure(
                bg=p["bg_terminal"],
                fg=p["fg_primary"],
                insertbackground=p["fg_primary"],
                selectbackground=p["select_bg"],
                selectforeground=p["select_fg"],
                relief="flat",
                bd=0,
                highlightthickness=0,
            )
        elif isinstance(widget, tk.Scrollbar):
            widget.configure(
                bg=p["scroll_bg"],
                troughcolor=p["scroll_trough"],
                activebackground=p["border"],
                highlightthickness=0,
                bd=0,
            )
    except Exception:
        pass

    try:
        for child in widget.winfo_children():
            apply_theme_to_widget_tree(child, p)
    except Exception:
        pass


def style_tk_menu(menu, palette: dict):
    """Apply active theme colors to a Tk popup Menu."""
    if menu is None:
        return
    try:
        menu.configure(
            bg=palette["bg_card"],
            fg=palette["fg_primary"],
            activebackground=palette["accent_blue"],
            activeforeground="#ffffff",
            disabledforeground=palette["fg_muted"],
            selectcolor=palette["fg_accent"],
            bd=1,
            relief="solid",
        )
    except Exception:
        pass


def attach_tooltip(widget, text: str, delay_ms: int = 450):
    """Attach a lightweight, theme-aware hover tooltip to a Tk widget (safe on destroy & headless tests)."""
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
            p = _ACTIVE_PALETTE
            tip = tk.Toplevel(widget)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            tip.configure(bg=p["tooltip_border"])
            lbl = tk.Label(
                tip,
                text=text,
                font=FONT_SMALL,
                fg=p["tooltip_fg"],
                bg=p["tooltip_bg"],
                padx=8,
                pady=4,
                bd=0,
                justify="left",
            )
            lbl.pack(padx=1, pady=1)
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
