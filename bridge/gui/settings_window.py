"""Settings window and modal dialogs for Wireless Serial Bridge."""

import os
import ipaddress
import threading
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import log_helpers
import port_manager
from config import LOW_LATENCY_WIFI_OPTIONS
from core.protocol import APP_VERSION, ESP_BAUD_MIN, ESP_BAUD_MAX
from core.esp_control import (
    discover_esp,
    send_esp_control_command,
    scan_esp_networks,
    ota_upload_firmware,
    format_esp_status_report,
    get_embedded_firmware_path,
)
from core.network_controller import (
    VALID_STA_PRESET_RATES,
    VALID_AP_PRESET_RATES,
    VALID_POWER_CODES,
)
from .theme import (
    BG_WINDOW,
    BG_CARD,
    BG_INPUT,
    FG_PRIMARY,
    FG_SECONDARY,
    FG_ACCENT,
    ACCENT_GREEN,
    ACCENT_AMBER,
    ACCENT_TEAL,
    FONT_CARD_TITLE,
    FONT_UI,
    FONT_UI_BOLD,
    FONT_SMALL,
    FONT_SMALL_BOLD,
    FONT_SMALL_ITALIC,
    FONT_MONO_BOLD,
    get_palette,
    normalize_theme_mode,
    apply_theme_to_widget_tree,
    apply_windows_titlebar_theme,
    tag_widget_role,
    get_windows_work_area,
    make_styled_button,
    scale_px,
)


class SettingsWindow:
    """Pre-built modal settings window organized into 5 logical tabs:
    Connection, Serial Framing, ESP Wi-Fi & RF, Diagnostics & Firmware, and Low-Latency Wi-Fi."""

    WINDOW_WIDTH = 645

    # ESP8266 SoftAP hardware only supports 802.11g and 802.11b (802.11n is Station-only)
    PHY_OPTIONS_AP = [
        '11G (802.11g - 54 Mbps OFDM) [Recommended]',
        '11B (802.11b - 11 Mbps Long Range)',
    ]

    PHY_OPTIONS_STA = [
        '11G (802.11g - 54 Mbps OFDM) [Recommended]',
        '11N (802.11n - 72.2 Mbps HT20 - STA Only)',
        '11B (802.11b - 11 Mbps Long Range)',
    ]

    DATA_RATE_OPTIONS = {
        '11G': [
            ('12 Mbps Fixed (QPSK 1/2 - Low Jitter) [Recommended]', '12M'),
            ('Auto (Dynamic 1-54 Mbps)', 'AUTO'),
            ('6 Mbps Fixed (BPSK 1/2 - Max Stability)', '6M'),
            ('9 Mbps Fixed (BPSK 3/4)', '9M'),
            ('18 Mbps Fixed (QPSK 3/4 - Fast & Robust)', '18M'),
            ('24 Mbps Fixed (16-QAM 1/2)', '24M'),
            ('36 Mbps Fixed (16-QAM 3/4)', '36M'),
            ('48 Mbps Fixed (64-QAM 2/3)', '48M'),
            ('54 Mbps Fixed (64-QAM 3/4 - Max 11G Speed)', '54M'),
        ],
        '11N': [
            ('MCS1 - 13 Mbps Fixed (QPSK 1/2) [Recommended]', 'MCS1'),
            ('Auto (Dynamic MCS0-MCS7 / 72.2 Mbps)', 'AUTO'),
            ('MCS0 - 6.5 Mbps Fixed (BPSK 1/2 - Max Stability)', 'MCS0'),
            ('MCS2 - 19.5 Mbps Fixed (QPSK 3/4)', 'MCS2'),
            ('MCS3 - 26 Mbps Fixed (16-QAM 1/2)', 'MCS3'),
            ('MCS4 - 39 Mbps Fixed (16-QAM 3/4)', 'MCS4'),
            ('MCS5 - 52 Mbps Fixed (64-QAM 2/3)', 'MCS5'),
            ('MCS6 - 58.5 Mbps Fixed (64-QAM 3/4)', 'MCS6'),
            ('MCS7 - 65 Mbps Fixed (64-QAM 5/6)', 'MCS7'),
            ('MCS7S - 72.2 Mbps Fixed (64-QAM Short-GI - Max 11N Speed)', 'MCS7S'),
        ],
        '11B': [
            ('11 Mbps Fixed (CCK - Max 11B Speed) [Recommended]', '11M'),
            ('Auto (Dynamic 1-11 Mbps)', 'AUTO'),
            ('1 Mbps Fixed (DBPSK - Extreme Range)', '1M'),
            ('2 Mbps Fixed (DQPSK - Long Range)', '2M'),
            ('5.5 Mbps Fixed (CCK - Balanced Range)', '5.5M'),
        ],
    }

    def __init__(self, app):
        self.app = app
        self.root = app.root
        self.logger = app.logger
        self.win = None
        self._scanned_ssids_map = {}
        self.wifi_opt_badge_labels = {}

    def _palette(self) -> dict:
        if hasattr(self.app, "get_active_theme_palette"):
            return self.app.get_active_theme_palette()
        return get_palette()

    def _make_btn(self, parent, text, command, kind="secondary", font=FONT_UI_BOLD, padx=10, pady=3, width=None):
        return make_styled_button(parent, text, command, kind=kind, font=font, padx=padx, pady=pady, width=width)

    def _make_card(self, parent, title, padx=8, pady=4):
        scale = self._dpi_scale()
        p = self._palette()
        return tk.LabelFrame(
            parent,
            text=f" {title} ",
            font=FONT_CARD_TITLE,
            fg=p["fg_primary"],
            bg=p["bg_card"],
            bd=1,
            relief="solid" if p["is_dark"] else "groove",
            highlightbackground=p["border"],
            highlightcolor=p["border"],
            padx=scale_px(padx, scale),
            pady=scale_px(pady, scale),
        )

    def _make_subcard(self, parent, title, padx=6, pady=4):
        scale = self._dpi_scale()
        p = self._palette()
        return tag_widget_role(
            tk.LabelFrame(
                parent,
                text=f" {title} ",
                font=FONT_SMALL_BOLD,
                bg=p["bg_card"],
                fg=p["fg_secondary"],
                bd=1,
                relief="solid" if p["is_dark"] else "groove",
                highlightbackground=p["border"],
                highlightcolor=p["border"],
                padx=scale_px(padx, scale),
                pady=scale_px(pady, scale),
            ),
            "subcard",
        )

    def _dpi_scale(self) -> float:
        return getattr(self.app, "dpi_scale", 1.0)

    def _scaled_window_width(self) -> int:
        scale = self._dpi_scale()
        base_w = scale_px(self.WINDOW_WIDTH, scale)
        try:
            if self.win and tk.Toplevel.winfo_exists(self.win) and hasattr(self, "notebook"):
                self.win.update_idletasks()
                req_w = self.notebook.winfo_reqwidth() + scale_px(24, scale)
                base_w = max(base_w, req_w)
        except Exception:
            pass
        return base_w

    def _compute_active_height(self) -> int:
        """Calculate one consistent height that cleanly fits ALL 5 tabs without jumping between tabs."""
        scale = self._dpi_scale()
        fallback_h = scale_px(520, scale)
        if not self.win or not tk.Toplevel.winfo_exists(self.win):
            return fallback_h
        try:
            self.win.update_idletasks()
            tabs = self.notebook.tabs()
            if not tabs:
                return fallback_h
            tab_widgets = [self.notebook.nametowidget(t) for t in tabs]
            max_tab_h = max(w.winfo_reqheight() for w in tab_widgets)
            nb_hdr_h = max(scale_px(34, scale), self.notebook.winfo_reqheight() - max_tab_h)
            win_extra_h = max(scale_px(56, scale), self.win.winfo_reqheight() - self.notebook.winfo_reqheight())
            desired_h = max_tab_h + nb_hdr_h + win_extra_h
            _, _, _, wa_h = get_windows_work_area(self.root)
            return min(desired_h, max(scale_px(440, scale), int(wa_h * 0.92)))
        except Exception:
            return fallback_h

    def _adjust_window_height(self, event=None):
        """Ensure the Settings window remains at its consistent height (never jumps across tabs)."""
        if not self.win or not tk.Toplevel.winfo_exists(self.win):
            return
        try:
            w = self._scaled_window_width()
            h = self._compute_active_height()
            cur_w = self.win.winfo_width()
            cur_h = self.win.winfo_height()
            if abs(cur_w - w) > 4 or abs(cur_h - h) > 4:
                self.win.geometry(f"{w}x{h}")
        except Exception:
            pass

    def _reset_to_default_position(self):
        """Reset the Settings window centered over the main GUI and clamped inside the screen work area."""
        if not self.win or not tk.Toplevel.winfo_exists(self.win):
            return
        try:
            w = self._scaled_window_width()
            h = self._compute_active_height()
            wa_l, wa_t, wa_w, wa_h = get_windows_work_area(self.root)
            self.root.update_idletasks()
            rx = self.root.winfo_rootx()
            ry = self.root.winfo_rooty()
            rw = self.root.winfo_width()
            rh = self.root.winfo_height()
            if rw > 100 and rh > 100:
                x = rx + (rw - w) // 2
                y = ry + (rh - h) // 2
            else:
                x = wa_l + (wa_w - w) // 2
                y = wa_t + (wa_h - h) // 2
            x = max(wa_l, min(x, wa_l + max(0, wa_w - w)))
            y = max(wa_t, min(y, wa_t + max(0, wa_h - h)))
            self.win.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass

    def prebuild(self):
        """Construct the Settings window while hidden so clicking 'Settings' is instantaneous."""
        if self.win and tk.Toplevel.winfo_exists(self.win):
            return
        self.create_window(show=False)

    def show(self):
        """Open the settings window at its default position, or bring it to front if already open."""
        if self.win and tk.Toplevel.winfo_exists(self.win):
            self.apply_theme(self._palette())
            self.update_view()
            self._reset_to_default_position()
            self.win.deiconify()
            apply_windows_titlebar_theme(self.win, self._palette()["is_dark"])
            self.win.lift()
            self.win.focus_force()
            return
        self.create_window(show=True)

    def close(self):
        try:
            self.app._sync_live_engine_settings()
            if hasattr(self.app, "save_gui_settings"):
                self.app.save_gui_settings()
        except Exception:
            pass
        if self.win:
            try:
                if tk.Toplevel.winfo_exists(self.win):
                    self.win.withdraw()
            except Exception:
                self.win = None

    def create_window(self, show=True):
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.transient(self.root)
        win.title(f"Settings — Wireless UART Bridge v{APP_VERSION}")
        win.resizable(False, False)
        win.configure(bg=BG_WINDOW)
        win.protocol("WM_DELETE_WINDOW", self.close)
        self.win = win

        s = self._dpi_scale()
        close_frame = tk.Frame(win, bg=BG_WINDOW, padx=scale_px(10, s), pady=scale_px(4, s))
        close_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=(0, scale_px(8, s)))
        self.reset_all_btn = self._make_btn(
            close_frame, "Reset All (App & ESP)", self.app.reset_all_settings_and_esp,
            kind="danger", font=FONT_SMALL_BOLD, padx=10, pady=4
        )
        self.reset_all_btn.pack(side='left')
        close_btn = self._make_btn(close_frame, "Close Settings", self.close, kind="primary", padx=14, pady=4)
        close_btn.pack(side='right')

        self.notebook = ttk.Notebook(win)
        self.notebook.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=scale_px(10, s), pady=(scale_px(10, s), scale_px(4, s)))

        tab_px, tab_py = scale_px(8, s), scale_px(6, s)
        tab_conn = tk.Frame(self.notebook, bg=BG_WINDOW, padx=tab_px, pady=tab_py)
        tab_framing = tk.Frame(self.notebook, bg=BG_WINDOW, padx=tab_px, pady=tab_py)
        tab_esp_rf = tk.Frame(self.notebook, bg=BG_WINDOW, padx=tab_px, pady=tab_py)
        tab_diag_ota = tk.Frame(self.notebook, bg=BG_WINDOW, padx=tab_px, pady=tab_py)
        tab_wifi_opt = tk.Frame(self.notebook, bg=BG_WINDOW, padx=tab_px, pady=tab_py)

        self.notebook.add(tab_conn, text=" Connection ")
        self.notebook.add(tab_framing, text=" Serial Framing ")
        self.notebook.add(tab_esp_rf, text=" ESP Wi-Fi & OTA ")
        self.notebook.add(tab_diag_ota, text=" Diagnostics & Logs ")
        self.notebook.add(tab_wifi_opt, text=" Low-Latency Wi-Fi ")
        self.notebook.bind("<<NotebookTabChanged>>", self._adjust_window_height)

        self._build_port_settings(tab_conn)
        self._build_esp_host_settings(tab_conn)
        self._build_pc_hotspot_settings(tab_conn)
        self._build_policy_settings(tab_framing)
        self._build_esp_wifi_rf_settings(tab_esp_rf)
        self._build_ota_settings(tab_esp_rf)
        self._build_vcc_diagnostics_settings(tab_diag_ota)
        self._build_logging_settings(tab_diag_ota)
        self._build_low_latency_wifi_settings(tab_wifi_opt)

        self.apply_theme(self._palette())
        self.update_view()
        self._reset_to_default_position()
        if show:
            win.deiconify()
            apply_windows_titlebar_theme(win, self._palette()["is_dark"])
            win.lift()
            win.focus_force()

    def apply_theme(self, palette: dict = None):
        """Repaint the Settings window and all 5 tabs live when theme switches."""
        if not self.win or not tk.Toplevel.winfo_exists(self.win):
            return
        p = palette or self._palette()
        try:
            apply_theme_to_widget_tree(self.win, p)
            apply_windows_titlebar_theme(self.win, p["is_dark"])
            if hasattr(self, "port_status_label") and self.port_status_label.winfo_exists():
                if self.app.connected_to_com and self.app.mapped_port:
                    self.port_status_label.config(fg=p["status_ok"], bg=p["bg_card"])
                else:
                    self.port_status_label.config(fg=p["fg_accent"], bg=p["bg_card"])
            self.update_vcc_status_ui()
            self.refresh_wifi_tuning_tab()
            self.update_pc_hotspot_ui()
        except Exception:
            pass

    def _build_port_settings(self, parent):
        app = self.app
        port_frame = self._make_card(parent, "COM Port Selection", padx=10, pady=6)
        port_frame.pack(fill=tk.X, pady=(0, 8))

        status_row = tk.Frame(port_frame, bg=BG_CARD)
        status_row.pack(fill=tk.X, pady=(0, 6))
        self.port_status_label = tk.Label(
            status_row,
            text="Current port: Not connected",
            font=FONT_SMALL_BOLD,
            fg=FG_ACCENT,
            bg=BG_CARD,
            anchor='w',
        )
        self.port_status_label.pack(side='left', fill=tk.X, expand=True)

        cleanup_btn = self._make_btn(
            status_row, "Cleanup com0com Ports", app.cleanup_virtual_ports,
            kind="secondary", font=FONT_SMALL, padx=8, pady=2
        )
        cleanup_btn.pack(side='right')

        virtual_row = tk.Frame(port_frame, bg=BG_CARD)
        virtual_row.pack(fill=tk.X, pady=2)
        ttk.Radiobutton(
            virtual_row,
            text="Use virtual CNG1 pair (com0com automatic pairing)",
            variable=app.port_mode,
            value='cng',
            style="Card.TRadiobutton",
            command=self.on_port_mode_change,
        ).pack(side='left', anchor='w')

        existing_row = tk.Frame(port_frame, bg=BG_CARD)
        existing_row.pack(fill=tk.X, pady=(4, 2))
        ttk.Radiobutton(
            existing_row,
            text="Use existing physical/virtual COM port:",
            variable=app.port_mode,
            value='existing',
            style="Card.TRadiobutton",
            command=self.on_port_mode_change,
        ).pack(side='left', anchor='w')

        refresh_btn = self._make_btn(
            existing_row, "Refresh", self.refresh_ports,
            kind="secondary", font=FONT_SMALL, padx=8, pady=1
        )
        refresh_btn.pack(side='right')

        self.combobox = ttk.Combobox(
            existing_row, values=[], textvariable=app.selected_com,
            state='disabled', width=14, font=FONT_UI
        )
        self.combobox.pack(side='right', padx=6)

        drv_sep = tag_widget_role(tk.Frame(port_frame, bg=self._palette()["divider"], height=1), "divider")
        drv_sep.pack(fill=tk.X, pady=(6, 5))

        drv_row = tk.Frame(port_frame, bg=BG_CARD)
        drv_row.pack(fill=tk.X, pady=1)
        tk.Label(
            drv_row, text="Virtual Driver:", font=FONT_UI_BOLD,
            bg=BG_CARD, fg=FG_PRIMARY, width=13, anchor='w'
        ).pack(side='left')
        self.com0com_driver_combo = ttk.Combobox(
            drv_row,
            values=[
                port_manager.DRIVER_LABELS[port_manager.DRIVER_V3],
                port_manager.DRIVER_LABELS[port_manager.DRIVER_V2],
            ],
            textvariable=app.com0com_driver_var,
            state='readonly',
            width=36,
            font=FONT_SMALL,
        )
        self.com0com_driver_combo.pack(side='left', padx=(0, 6))
        self.com0com_switch_btn = self._make_btn(
            drv_row, "Switch Driver", app.switch_com0com_driver,
            kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=1
        )
        self.com0com_switch_btn.pack(side='right')

        self.com0com_driver_status_lbl = tk.Label(
            port_frame,
            text=(
                "Use v3.0.0.0 for older apps compatibility (registers com port under Device Manager 'COM & LPT' instead of 'com0com'). "
                "\nUse v2.2.2.0 if v3 is blocked on this PC."
            ),
            font=FONT_SMALL_ITALIC,
            fg=FG_SECONDARY,
            bg=BG_CARD,
            anchor='w',
            justify='left',
            wraplength=scale_px(580, self._dpi_scale()),
        )
        self.com0com_driver_status_lbl.pack(fill=tk.X, pady=(2, 0))
        self.refresh_com0com_driver_ui()
        self.on_port_mode_change()

    def refresh_com0com_driver_ui(self):
        app = self.app
        try:
            if hasattr(self, 'com0com_switch_btn'):
                if getattr(app, 'com0com_driver_busy', False):
                    self.com0com_switch_btn.config(text="Switching...", state='disabled')
                else:
                    self.com0com_switch_btn.config(text="Switch Driver", state='normal')
        except tk.TclError:
            pass

    def _build_policy_settings(self, parent):
        app = self.app
        policy_frame = self._make_card(parent, "Serial Framing & Baud Rate Policy", padx=10, pady=6)
        policy_frame.pack(fill=tk.X, pady=(0, 8))

        mode_row = tk.Frame(policy_frame, bg=BG_CARD)
        mode_row.pack(fill=tk.X, pady=(0, 6))
        tk.Label(mode_row, text="Policy Mode:", font=FONT_UI_BOLD, bg=BG_CARD, fg=FG_PRIMARY).pack(side='left', padx=(0, 8))
        ttk.Radiobutton(
            mode_row, text="Whitelist (Dynamic RFC2217)", variable=app.com_setting_policy,
            value='whitelist', style="Card.TRadiobutton",
            command=self.update_view
        ).pack(side='left', padx=4)
        ttk.Radiobutton(
            mode_row, text="Force Fixed Framing", variable=app.com_setting_policy,
            value='force', style="Card.TRadiobutton",
            command=self.update_view
        ).pack(side='left', padx=10)

        # Force mode sub-frame
        self.force_frame = self._make_subcard(policy_frame, "Forced Serial Parameters", padx=8, pady=6)

        f_grid = tk.Frame(self.force_frame, bg=BG_CARD)
        f_grid.pack(fill=tk.X)

        tk.Label(f_grid, text="Force Baud:", font=FONT_UI, bg=BG_CARD, width=12, anchor='w').grid(row=0, column=0, pady=3, sticky='w')
        self.force_baud_entry = tk.Entry(f_grid, textvariable=app.force_baud_var, width=14, font=FONT_UI, bg=BG_INPUT)
        self.force_baud_entry.grid(row=0, column=1, padx=6, pady=3, sticky='w')
        self.force_baud_entry.bind("<Return>", lambda e: app._sync_live_engine_settings())
        self.force_baud_entry.bind("<FocusOut>", lambda e: app._sync_live_engine_settings())

        tk.Label(f_grid, text="Parity:", font=FONT_UI, bg=BG_CARD, width=10, anchor='w').grid(row=0, column=2, padx=(12, 0), pady=3, sticky='w')
        self.parity_menu = ttk.Combobox(f_grid, values=['None', 'Even', 'Odd'], textvariable=app.com_parity_option, state='readonly', width=12, font=FONT_UI)
        self.parity_menu.grid(row=0, column=3, padx=6, pady=3, sticky='w')
        self.parity_menu.bind("<<ComboboxSelected>>", lambda e: app._sync_live_engine_settings())

        tk.Label(f_grid, text="Data Bits:", font=FONT_UI, bg=BG_CARD, width=12, anchor='w').grid(row=1, column=0, pady=3, sticky='w')
        self.bytesize_menu = ttk.Combobox(f_grid, values=['5', '6', '7', '8'], textvariable=app.com_bytesize_option, state='readonly', width=12, font=FONT_UI)
        self.bytesize_menu.grid(row=1, column=1, padx=6, pady=3, sticky='w')
        self.bytesize_menu.bind("<<ComboboxSelected>>", lambda e: app._sync_live_engine_settings())

        tk.Label(f_grid, text="Stop Bits:", font=FONT_UI, bg=BG_CARD, width=10, anchor='w').grid(row=1, column=2, padx=(12, 0), pady=3, sticky='w')
        self.stopbits_menu = ttk.Combobox(f_grid, values=['1', '2'], textvariable=app.com_stopbits_option, state='readonly', width=12, font=FONT_UI)
        self.stopbits_menu.grid(row=1, column=3, padx=6, pady=3, sticky='w')
        self.stopbits_menu.bind("<<ComboboxSelected>>", lambda e: app._sync_live_engine_settings())

        # Whitelist mode sub-frame
        self.whitelist_frame = tk.Frame(policy_frame, bg=BG_CARD)

        wl_top = tk.Frame(self.whitelist_frame, bg=BG_CARD)
        wl_top.pack(fill=tk.X, pady=2)

        parity_wl = self._make_subcard(wl_top, "Allowed Parity", padx=6, pady=3)
        parity_wl.pack(side='left', fill=tk.X, expand=True, padx=(0, 4))
        for option in ['None', 'Even', 'Odd']:
            ttk.Checkbutton(
                parity_wl, text=option, variable=app.whitelist_parity_vars[option],
                style="CardSmall.TCheckbutton", command=self.update_view
            ).pack(side='left', padx=3)

        stops_wl = self._make_subcard(wl_top, "Allowed Stop Bits", padx=6, pady=3)
        stops_wl.pack(side='left', fill=tk.X, expand=True, padx=(4, 0))
        for value in ['1', '2']:
            ttk.Checkbutton(
                stops_wl, text=value, variable=app.whitelist_stopbits_vars[value],
                style="CardSmall.TCheckbutton", command=self.update_view
            ).pack(side='left', padx=4)

        bytesize_wl = self._make_subcard(self.whitelist_frame, "Allowed Data Bits (Bytesize)", padx=6, pady=3)
        bytesize_wl.pack(fill=tk.X, pady=4)
        for value in ['5', '6', '7', '8']:
            ttk.Checkbutton(
                bytesize_wl, text=f"{value}-bit", variable=app.whitelist_bytesize_vars[value],
                style="CardSmall.TCheckbutton", command=self.update_view
            ).pack(side='left', padx=8)

        baud_frame = self._make_subcard(self.whitelist_frame, "Allowed Baud Rate Range & Default", padx=8, pady=5)
        baud_frame.pack(fill=tk.X, pady=(2, 0))
        tk.Label(baud_frame, text="Min Baud:", font=FONT_SMALL, bg=BG_CARD).pack(side='left')
        self.baud_min_entry = tk.Entry(baud_frame, textvariable=app.baud_min_var, width=8, font=FONT_UI, bg=BG_INPUT)
        self.baud_min_entry.pack(side='left', padx=(4, 8))
        self.baud_min_entry.bind("<Return>", lambda e: app._sync_live_engine_settings())
        self.baud_min_entry.bind("<FocusOut>", lambda e: app._sync_live_engine_settings())
        tk.Label(baud_frame, text="Max Baud:", font=FONT_SMALL, bg=BG_CARD).pack(side='left')
        self.baud_max_entry = tk.Entry(baud_frame, textvariable=app.baud_max_var, width=8, font=FONT_UI, bg=BG_INPUT)
        self.baud_max_entry.pack(side='left', padx=(4, 12))
        self.baud_max_entry.bind("<Return>", lambda e: app._sync_live_engine_settings())
        self.baud_max_entry.bind("<FocusOut>", lambda e: app._sync_live_engine_settings())
        tk.Label(baud_frame, text="Default:", font=FONT_SMALL, bg=BG_CARD).pack(side='left')
        self.whitelist_default_baud_entry = tk.Entry(baud_frame, textvariable=app.whitelist_default_baud_var, width=8, font=FONT_UI, bg=BG_INPUT)
        self.whitelist_default_baud_entry.pack(side='left', padx=(4, 0))
        self.whitelist_default_baud_entry.bind("<Return>", lambda e: app._sync_live_engine_settings())
        self.whitelist_default_baud_entry.bind("<FocusOut>", lambda e: app._sync_live_engine_settings())

        strict_frame = self._make_card(parent, "Strict Lossless Mode (ECU / MCU Flashing)", padx=10, pady=6)
        strict_frame.pack(fill=tk.X, pady=(0, 4))
        ttk.Checkbutton(
            strict_frame,
            text="Enable Strict Lossless Mode (abort & halt bridge on any unrecoverable byte loss)",
            variable=app.strict_mode_var,
            style="Card.TCheckbutton",
            command=app.on_strict_mode_toggled,
        ).pack(anchor='w')
        tk.Label(
            strict_frame,
            text=(
                "Disables 350 ms gap skipping, gross desync fast-forward, ESP TX tombstoning, and silent "
                "auto-reconnect. Any unrecoverable gap, ESP UART0 RX overflow, or link drop immediately "
                "halts the bridge so flashing software aborts cleanly instead of writing shifted bytes."
            ),
            font=FONT_SMALL_ITALIC,
            fg=FG_SECONDARY,
            bg=BG_CARD,
            anchor='w',
            justify='left',
            wraplength=scale_px(580, self._dpi_scale()),
        ).pack(fill=tk.X, pady=(3, 0))

    def _build_logging_settings(self, parent):
        app = self.app
        log_frame = self._make_card(parent, "Logging & Diagnostics", padx=10, pady=6)
        log_frame.pack(fill=tk.X, pady=(0, 4))

        row1 = tk.Frame(log_frame, bg=BG_CARD)
        row1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(
            row1, text="Enable continuous session logging to disk",
            variable=app.file_logging_var, style="Card.TCheckbutton",
            command=app.toggle_file_logging
        ).pack(side='left')

        browse_btn = self._make_btn(
            row1, "Choose Log File...", app.browse_log_file,
            kind="secondary", font=FONT_SMALL, padx=8, pady=2
        )
        browse_btn.pack(side='right')

        row2 = tk.Frame(log_frame, bg=BG_CARD)
        row2.pack(fill=tk.X, pady=(2, 0))
        tk.Label(row2, text="Active File:", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        self.log_file_label = tk.Label(
            row2, text=app.log_file_path or "No file selected",
            font=FONT_SMALL_BOLD, fg=FG_ACCENT, bg=BG_CARD, anchor='w'
        )
        self.log_file_label.pack(side='left', padx=6, fill=tk.X, expand=True)

        row_v = tk.Frame(log_frame, bg=BG_CARD)
        row_v.pack(fill=tk.X, pady=(4, 0))
        ttk.Checkbutton(
            row_v,
            text="Verbose / Debug Logs (show thread, PowerShell, and low-level protocol details)",
            variable=app.verbose_logging_var,
            style="CardSmall.TCheckbutton",
            command=app.toggle_verbose_logging,
        ).pack(side='left')

        # --- Raw Hex & UART Data Capture (1-Click Record) ---
        ttk.Separator(log_frame, orient='horizontal').pack(fill=tk.X, pady=(8, 6))

        tk.Label(
            log_frame,
            text="Raw Hex & UART Data Capture (1-Click Record in Data Traffic Bar)",
            font=FONT_SMALL_BOLD, fg=FG_PRIMARY, bg=BG_CARD, anchor='w',
        ).pack(fill=tk.X, pady=(0, 3))

        cap_row1 = tk.Frame(log_frame, bg=BG_CARD)
        cap_row1.pack(fill=tk.X, pady=2)
        tk.Label(cap_row1, text="Capture Folder:", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        self.capture_dir_label = tk.Label(
            cap_row1, text=app.capture_dir,
            font=FONT_SMALL_BOLD, fg=FG_ACCENT, bg=BG_CARD, anchor='w',
        )
        self.capture_dir_label.pack(side='left', padx=6, fill=tk.X, expand=True)
        self._make_btn(
            cap_row1, "Open Folder", app.open_capture_dir,
            kind="secondary", font=FONT_SMALL, padx=8, pady=2,
        ).pack(side='right', padx=(4, 0))
        self._make_btn(
            cap_row1, "Browse...", app.browse_capture_dir,
            kind="secondary", font=FONT_SMALL, padx=8, pady=2,
        ).pack(side='right')

        cap_row2 = tk.Frame(log_frame, bg=BG_CARD)
        cap_row2.pack(fill=tk.X, pady=(3, 0))
        tk.Label(cap_row2, text="Format:", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        self._cap_fmt_labels = {
            "log": "Hex Log (.log) [Default]",
            "jsonl": "JSON Lines (.jsonl)",
            "csv": "CSV (.csv)",
        }
        self._cap_label_to_key = {v: k for k, v in self._cap_fmt_labels.items()}
        cur_fmt = str(app.capture_format_var.get() or "log").lower()
        self._cap_fmt_combo_var = tk.StringVar(
            value=self._cap_fmt_labels.get(cur_fmt, self._cap_fmt_labels["log"])
        )
        self.capture_format_combo = ttk.Combobox(
            cap_row2,
            textvariable=self._cap_fmt_combo_var,
            values=list(self._cap_fmt_labels.values()),
            state="readonly",
            width=24,
            font=FONT_SMALL,
        )
        self.capture_format_combo.pack(side='left', padx=(6, 12))

        def _on_cap_fmt_selected(_ev=None):
            key = self._cap_label_to_key.get(self._cap_fmt_combo_var.get(), "log")
            app.capture_format_var.set(key)
            app.on_capture_settings_changed()

        self.capture_format_combo.bind("<<ComboboxSelected>>", _on_cap_fmt_selected)

        ttk.Checkbutton(
            cap_row2,
            text="Include ASCII preview",
            variable=app.capture_include_ascii_var,
            style="CardSmall.TCheckbutton",
            command=app.on_capture_settings_changed,
        ).pack(side='left')

        cap_row3 = tk.Frame(log_frame, bg=BG_CARD)
        cap_row3.pack(fill=tk.X, pady=(3, 0))
        ttk.Checkbutton(
            cap_row3,
            text="Auto-start capture when Bridge starts (auto-saves on Stop)",
            variable=app.capture_auto_start_var,
            style="CardSmall.TCheckbutton",
            command=app.on_capture_settings_changed,
        ).pack(side='left')

        tk.Label(
            log_frame,
            text=(
                "Stores 100% untruncated TX/RX hex + UART framing (baud, bits, parity, stop bits) + "
                "overrun/gap-skip corruption markers (no RTT/Wi-Fi noise). Continues even if GUI Data Traffic is paused."
            ),
            font=FONT_SMALL,
            fg=FG_SECONDARY,
            bg=BG_CARD,
            anchor='w',
            justify='left',
            wraplength=scale_px(580, self._dpi_scale()),
        ).pack(fill=tk.X, pady=(3, 0))

    def refresh_capture_settings_ui(self):
        app = self.app
        try:
            if hasattr(self, 'capture_dir_label') and self.capture_dir_label.winfo_exists():
                self.capture_dir_label.config(text=app.capture_dir)
            if hasattr(self, '_cap_fmt_combo_var') and hasattr(self, '_cap_fmt_labels'):
                cur_fmt = str(app.capture_format_var.get() or "log").lower()
                self._cap_fmt_combo_var.set(self._cap_fmt_labels.get(cur_fmt, self._cap_fmt_labels["log"]))
        except Exception:
            pass

    def _build_esp_host_settings(self, parent):
        app = self.app
        host_frame = self._make_card(parent, "ESP Address & Discovery", padx=10, pady=6)
        host_frame.pack(fill=tk.X, pady=(0, 4))

        h_row = tk.Frame(host_frame, bg=BG_CARD)
        h_row.pack(fill=tk.X, pady=2)
        tk.Label(h_row, text="Target IP / Host:", font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.esp_host_entry = tk.Entry(h_row, textvariable=app.esp_host_var, width=16, font=FONT_MONO_BOLD, bg=BG_INPUT)
        self.esp_host_entry.pack(side='left', padx=6)

        read_btn = self._make_btn(h_row, "Query ESP", self.query_esp_settings, kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=2)
        read_btn.pack(side='right', padx=2)

        discover_btn = self._make_btn(h_row, "Discover ESP", self.discover_esp_bridge, kind="primary", font=FONT_SMALL_BOLD, padx=8, pady=2)
        discover_btn.pack(side='right', padx=4)

        h_row2 = tk.Frame(host_frame, bg=BG_CARD)
        h_row2.pack(fill=tk.X, pady=(2, 0))
        ttk.Checkbutton(
            h_row2, text="Auto-discover ESP IP on Start & Reconnect",
            variable=app.esp_auto_discover_var, style="CardSmall.TCheckbutton"
        ).pack(side='left')

    def _on_hotspot_cred_edited(self, event=None):
        self.app._pc_hotspot_custom_saved = True
        self.app.save_gui_settings()

    def _build_pc_hotspot_settings(self, parent):
        app = self.app
        hs_frame = self._make_card(parent, "Host Mode & PC Host Hotspot (2.4 GHz)", padx=10, pady=6)
        hs_frame.pack(fill=tk.X, pady=(2, 2))

        row1 = tk.Frame(hs_frame, bg=BG_CARD)
        row1.pack(fill=tk.X, pady=2)
        tk.Label(row1, text="SSID:", font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.pc_hotspot_ssid_entry = tk.Entry(row1, textvariable=app.pc_hotspot_ssid_var, width=18, font=FONT_UI, bg=BG_INPUT)
        self.pc_hotspot_ssid_entry.pack(side='left', padx=(4, 12))
        self.pc_hotspot_ssid_entry.bind("<FocusOut>", self._on_hotspot_cred_edited)
        self.pc_hotspot_ssid_entry.bind("<Return>", self._on_hotspot_cred_edited)

        tk.Label(row1, text="Password:", font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.pc_hotspot_pass_entry = tk.Entry(row1, textvariable=app.pc_hotspot_pass_var, width=16, font=FONT_UI, bg=BG_INPUT)
        self.pc_hotspot_pass_entry.pack(side='left', padx=4)
        self.pc_hotspot_pass_entry.bind("<FocusOut>", self._on_hotspot_cred_edited)
        self.pc_hotspot_pass_entry.bind("<Return>", self._on_hotspot_cred_edited)

        row2 = tk.Frame(hs_frame, bg=BG_CARD)
        row2.pack(fill=tk.X, pady=(4, 0))
        self.pc_hotspot_status_lbl = tk.Label(
            row2,
            text="Mode: OFF (Normal Wi-Fi)",
            font=FONT_SMALL_BOLD,
            fg=FG_SECONDARY,
            bg=BG_CARD,
            anchor='w',
        )
        self.pc_hotspot_status_lbl.pack(side='left', fill=tk.X, expand=True)

        self.find_esp_hotspot_btn = self._make_btn(
            row2, "Find ESP", app.find_esp_on_hotspot_action,
            kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=2
        )
        self.find_esp_hotspot_btn.pack(side='right')

        self.copy_hotspot_sta_btn = self._make_btn(
            row2, "Copy to ESP STA", app.copy_pc_hotspot_to_esp_sta,
            kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=2
        )
        self.copy_hotspot_sta_btn.pack(side='right', padx=(0, 6))

        # --- Unified Mode Options & Saved RF Presets ---
        ttk.Separator(hs_frame, orient='horizontal').pack(fill=tk.X, pady=(6, 5))

        sw_opt_row = tk.Frame(hs_frame, bg=BG_CARD)
        sw_opt_row.pack(fill=tk.X, pady=1)
        ttk.Checkbutton(
            sw_opt_row, text="Auto-configure ESP mode & RF preset when activating",
            variable=app.mode_switch_auto_esp_var, style="CardSmall.TCheckbutton",
            command=app.save_gui_settings,
        ).pack(side='left')

        preset_row = tk.Frame(hs_frame, bg=BG_CARD)
        preset_row.pack(fill=tk.X, pady=(3, 1))
        tk.Label(preset_row, text="PC Host Preset:", font=FONT_SMALL_BOLD, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        self.sta_preset_phy_cb = ttk.Combobox(
            preset_row, textvariable=app.sta_preset_phy_var,
            values=list(VALID_STA_PRESET_RATES.keys()), state='readonly', width=5, font=FONT_SMALL,
        )
        self.sta_preset_phy_cb.pack(side='left', padx=(3, 2))
        self.sta_preset_rate_cb = ttk.Combobox(
            preset_row, textvariable=app.sta_preset_rate_var,
            values=list(VALID_STA_PRESET_RATES.get(app.sta_preset_phy_var.get(), VALID_STA_PRESET_RATES['11N'])),
            state='readonly', width=6, font=FONT_SMALL,
        )
        self.sta_preset_rate_cb.pack(side='left', padx=(0, 2))
        self.sta_preset_pwr_cb = ttk.Combobox(
            preset_row, textvariable=app.sta_preset_power_var,
            values=list(VALID_POWER_CODES), state='readonly', width=3, font=FONT_SMALL,
        )
        self.sta_preset_pwr_cb.pack(side='left', padx=(0, 10))

        tk.Label(preset_row, text="ESP Host Preset:", font=FONT_SMALL_BOLD, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        self.ap_preset_phy_cb = ttk.Combobox(
            preset_row, textvariable=app.ap_preset_phy_var,
            values=list(VALID_AP_PRESET_RATES.keys()), state='readonly', width=5, font=FONT_SMALL,
        )
        self.ap_preset_phy_cb.pack(side='left', padx=(3, 2))
        self.ap_preset_rate_cb = ttk.Combobox(
            preset_row, textvariable=app.ap_preset_rate_var,
            values=list(VALID_AP_PRESET_RATES.get(app.ap_preset_phy_var.get(), VALID_AP_PRESET_RATES['11G'])),
            state='readonly', width=6, font=FONT_SMALL,
        )
        self.ap_preset_rate_cb.pack(side='left', padx=(0, 2))
        self.ap_preset_pwr_cb = ttk.Combobox(
            preset_row, textvariable=app.ap_preset_power_var,
            values=list(VALID_POWER_CODES), state='readonly', width=3, font=FONT_SMALL,
        )
        self.ap_preset_pwr_cb.pack(side='left')

        def _on_sta_phy_preset(_e=None):
            phy = app.sta_preset_phy_var.get()
            rates = list(VALID_STA_PRESET_RATES.get(phy, VALID_STA_PRESET_RATES['11N']))
            self.sta_preset_rate_cb['values'] = rates
            if app.sta_preset_rate_var.get() not in rates:
                app.sta_preset_rate_var.set('MCS1' if phy == '11N' else ('12M' if phy == '11G' else '11M'))
            app.save_gui_settings()

        def _on_ap_phy_preset(_e=None):
            phy = app.ap_preset_phy_var.get()
            rates = list(VALID_AP_PRESET_RATES.get(phy, VALID_AP_PRESET_RATES['11G']))
            self.ap_preset_rate_cb['values'] = rates
            if app.ap_preset_rate_var.get() not in rates:
                app.ap_preset_rate_var.set('12M' if phy == '11G' else '11M')
            app.save_gui_settings()

        self.sta_preset_phy_cb.bind("<<ComboboxSelected>>", _on_sta_phy_preset)
        self.sta_preset_rate_cb.bind("<<ComboboxSelected>>", lambda _e: app.save_gui_settings())
        self.sta_preset_pwr_cb.bind("<<ComboboxSelected>>", lambda _e: app.save_gui_settings())
        self.ap_preset_phy_cb.bind("<<ComboboxSelected>>", _on_ap_phy_preset)
        self.ap_preset_rate_cb.bind("<<ComboboxSelected>>", lambda _e: app.save_gui_settings())
        self.ap_preset_pwr_cb.bind("<<ComboboxSelected>>", lambda _e: app.save_gui_settings())

        self.mode_switch_status_lbl = tk.Label(
            hs_frame,
            textvariable=app.mode_switch_status_var,
            font=FONT_SMALL_ITALIC,
            fg=FG_ACCENT,
            bg=BG_CARD,
            anchor='w',
        )
        self.mode_switch_status_lbl.pack(fill=tk.X, pady=(2, 0))
        self.update_pc_hotspot_ui()

    def update_pc_hotspot_ui(self):
        app = self.app
        p = self._palette()
        try:
            any_busy = bool(
                app.pc_hotspot_busy
                or app.wifi_tuning_busy
                or getattr(app, '_mode_switch_busy', False)
                or getattr(app, '_wifi_reconnect_busy', False)
            )
            if hasattr(self, 'pc_hotspot_status_lbl') and self.pc_hotspot_status_lbl.winfo_exists():
                if any_busy:
                    self.pc_hotspot_status_lbl.config(text="Mode: Working...", fg=p["status_warn"], bg=p["bg_card"])
                elif app.pc_hotspot_active:
                    self.pc_hotspot_status_lbl.config(
                        text=f"Active: PC Host ({app.pc_hotspot_ip} - 2.4 GHz)",
                        fg=p["status_ok"],
                        bg=p["bg_card"],
                    )
                elif app.wifi_tuning_active:
                    self.pc_hotspot_status_lbl.config(
                        text="Active: ESP Host (192.168.4.1)",
                        fg=p["status_ok"],
                        bg=p["bg_card"],
                    )
                else:
                    self.pc_hotspot_status_lbl.config(text="Mode: OFF (Normal Wi-Fi)", fg=p["fg_secondary"], bg=p["bg_card"])
            btn_state = 'disabled' if any_busy else 'normal'
            if hasattr(self, 'find_esp_hotspot_btn') and self.find_esp_hotspot_btn.winfo_exists():
                self.find_esp_hotspot_btn.config(state=btn_state)
            if hasattr(self, 'sta_preset_rate_cb') and self.sta_preset_rate_cb.winfo_exists():
                sta_phy = app.sta_preset_phy_var.get()
                self.sta_preset_rate_cb['values'] = list(VALID_STA_PRESET_RATES.get(sta_phy, VALID_STA_PRESET_RATES['11N']))
            if hasattr(self, 'ap_preset_rate_cb') and self.ap_preset_rate_cb.winfo_exists():
                ap_phy = app.ap_preset_phy_var.get()
                self.ap_preset_rate_cb['values'] = list(VALID_AP_PRESET_RATES.get(ap_phy, VALID_AP_PRESET_RATES['11G']))
        except Exception:
            pass

    def _build_esp_wifi_rf_settings(self, parent):
        app = self.app
        mode_frame = self._make_card(parent, "Wi-Fi Operating Mode", padx=8, pady=5)
        mode_frame.pack(fill=tk.X, pady=(0, 6))

        m_row = tk.Frame(mode_frame, bg=BG_CARD)
        m_row.pack(fill=tk.X, pady=2)
        ttk.Radiobutton(
            m_row, text="SoftAP (ESP Creates Hotspot)", variable=app.esp_wifi_mode_var,
            value='AP', style="Card.TRadiobutton", command=self.on_esp_mode_change
        ).pack(side='left', padx=4)
        ttk.Radiobutton(
            m_row, text="Station (ESP Joins Router/Hotspot)", variable=app.esp_wifi_mode_var,
            value='STA', style="Card.TRadiobutton", command=self.on_esp_mode_change
        ).pack(side='left', padx=10)

        # SoftAP sub-frame
        self.ap_frame = self._make_subcard(mode_frame, "SoftAP Hotspot Parameters", padx=6, pady=4)
        self.ap_frame.pack(fill=tk.X, pady=4)

        ap_row1 = tk.Frame(self.ap_frame, bg=BG_CARD, pady=2)
        ap_row1.pack(fill=tk.X)
        tk.Label(ap_row1, text="SSID:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(ap_row1, textvariable=app.esp_ap_ssid_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)

        ap_row2 = tk.Frame(self.ap_frame, bg=BG_CARD, pady=2)
        ap_row2.pack(fill=tk.X)
        tk.Label(ap_row2, text="Password:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(ap_row2, textvariable=app.esp_ap_pass_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)

        ap_row3 = tk.Frame(self.ap_frame, bg=BG_CARD, pady=2)
        ap_row3.pack(fill=tk.X)
        tk.Label(ap_row3, text="RF Channel:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.ap_channel_combo = ttk.Combobox(
            ap_row3,
            values=[str(ch) for ch in range(1, 14)],
            textvariable=app.esp_ap_channel_var,
            width=24,
            state='readonly',
            font=FONT_UI,
        )
        self.ap_channel_combo.pack(side='left', padx=4)

        # STA sub-frame
        self.sta_frame = self._make_subcard(mode_frame, "Station (STA) Parameters", padx=6, pady=4)

        sta_row1 = tk.Frame(self.sta_frame, bg=BG_CARD, pady=2)
        sta_row1.pack(fill=tk.X)
        tk.Label(sta_row1, text="Router SSID:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.sta_ssid_combo = ttk.Combobox(sta_row1, textvariable=app.esp_sta_ssid_var, width=36, font=FONT_UI)
        self.sta_ssid_combo.pack(side='left', padx=4)
        self.sta_ssid_combo.bind('<<ComboboxSelected>>', self._on_sta_ssid_selected)

        self.scan_wifi_btn = self._make_btn(
            sta_row1, "Scan Networks", self.scan_wifi_networks,
            kind="primary", font=FONT_SMALL_BOLD, padx=8, pady=2
        )
        self.scan_wifi_btn.pack(side='right', padx=2)

        sta_row2 = tk.Frame(self.sta_frame, bg=BG_CARD, pady=2)
        sta_row2.pack(fill=tk.X)
        tk.Label(sta_row2, text="Password:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(sta_row2, textvariable=app.esp_sta_pass_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)

        sta_row3 = tk.Frame(self.sta_frame, bg=BG_CARD, pady=2)
        sta_row3.pack(fill=tk.X)
        tk.Label(sta_row3, text="Static IP:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(sta_row3, textvariable=app.esp_sta_ip_var, width=22, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)
        tk.Label(sta_row3, text="(DHCP, IP, or IP/GW)", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left', padx=4)

        sta_note = tk.Label(
            self.sta_frame,
            text="* Fail-safe: ESP falls back to SoftAP (ESP-01S_Bridge) if router is unreachable for 20s.",
            font=FONT_SMALL_ITALIC, fg=FG_ACCENT, bg=BG_CARD
        )
        sta_note.pack(anchor='w', pady=(2, 2))

        # PHY, Data Rate & RF Power
        phy_frame = self._make_card(parent, "PHY Mode, Data Rate & RF Power", padx=8, pady=5)
        phy_frame.pack(fill=tk.X, pady=(0, 6))

        p_row1 = tk.Frame(phy_frame, bg=BG_CARD, pady=2)
        p_row1.pack(fill=tk.X)
        tk.Label(p_row1, text="PHY Mode:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.phy_combo = ttk.Combobox(
            p_row1,
            values=self.PHY_OPTIONS_AP,
            textvariable=app.esp_phy_mode_var,
            width=50,
            state='readonly',
            font=FONT_UI,
        )
        self.phy_combo.pack(side='left', fill=tk.X, expand=True, padx=4)
        self.phy_combo.bind('<<ComboboxSelected>>', self.on_phy_mode_change)

        p_row_rate = tk.Frame(phy_frame, bg=BG_CARD, pady=2)
        p_row_rate.pack(fill=tk.X)
        tk.Label(p_row_rate, text="Data Rate:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.data_rate_combo = ttk.Combobox(
            p_row_rate,
            values=[lbl for lbl, _ in self.DATA_RATE_OPTIONS['11G']],
            textvariable=app.esp_data_rate_var,
            width=50,
            state='readonly',
            font=FONT_UI,
        )
        self.data_rate_combo.pack(side='left', fill=tk.X, expand=True, padx=4)

        p_row2 = tk.Frame(phy_frame, bg=BG_CARD, pady=2)
        p_row2.pack(fill=tk.X)
        tk.Label(p_row2, text="RF TX Power:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        pwr_combo = ttk.Combobox(p_row2, values=[
            '20.5 dBm (Max SNR - 82) [Recommended]',
            '17.0 dBm (High - 68)',
            '13.0 dBm (Medium - 52)',
            '10.0 dBm (Low - 40)'
        ], textvariable=app.esp_tx_power_var, width=50, state='readonly', font=FONT_UI)
        pwr_combo.pack(side='left', fill=tk.X, expand=True, padx=4)

        self.phy_mode_hint_lbl = tk.Label(
            phy_frame,
            text="* SoftAP supports 802.11g/b only (802.11n is Station-only on ESP8266).",
            font=FONT_SMALL_ITALIC,
            fg=FG_ACCENT,
            bg=BG_CARD,
            anchor='w',
        )
        self.phy_mode_hint_lbl.pack(fill=tk.X, pady=(2, 0))

        btn_row = tk.Frame(phy_frame, bg=BG_CARD, pady=4)
        btn_row.pack(fill=tk.X, pady=(4, 0))
        reset_btn = self._make_btn(
            btn_row, "Factory Reset ESP", self.factory_reset_esp,
            kind="danger", font=FONT_SMALL_BOLD, padx=10, pady=3
        )
        reset_btn.pack(side='left')

        apply_btn = self._make_btn(
            btn_row, "Apply to ESP & Reboot", self.apply_esp_settings,
            kind="primary", font=FONT_UI_BOLD, padx=12, pady=3
        )
        apply_btn.pack(side='right')

        self.apply_live_rf_btn = self._make_btn(
            btn_row, "Apply Live (No Reboot)", self.apply_live_rf_settings,
            kind="success", font=FONT_SMALL_BOLD, padx=10, pady=3
        )
        self.apply_live_rf_btn.pack(side='right', padx=(0, 6))
        self.on_esp_mode_change()

    def _build_vcc_diagnostics_settings(self, parent):
        app = self.app
        vcc_frame = self._make_card(parent, "ESP Power-Rail Diagnostics (VDD3P3)", padx=10, pady=6)
        vcc_frame.pack(fill=tk.X, pady=(0, 6))

        row1 = tk.Frame(vcc_frame, bg=BG_CARD)
        row1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(
            row1,
            text="Enable live ESP 3.3V power-rail check (uncheck for zero SAR ADC jitter)",
            variable=app.vcc_monitor_var,
            style="Card.TCheckbutton",
            command=app.on_vcc_monitor_checkbox_changed,
        ).pack(side='left')

        self.vcc_diag_status_lbl = tk.Label(
            row1,
            text="Active (2 Hz idle)",
            font=FONT_SMALL_BOLD,
            fg=ACCENT_GREEN,
            bg=BG_CARD,
            anchor='e',
        )
        self.vcc_diag_status_lbl.pack(side='right')

        tk.Label(
            vcc_frame,
            text="* Default OFF for zero RF jitter. Boot-time VDD33 PA calibration still runs automatically on every ESP startup.",
            font=FONT_SMALL_ITALIC,
            fg=FG_SECONDARY,
            bg=BG_CARD,
            anchor='w',
            wraplength=scale_px(580, self._dpi_scale()),
            justify='left',
        ).pack(fill=tk.X, pady=(1, 0))
        self.update_vcc_status_ui()

    def update_vcc_status_ui(self):
        if not hasattr(self, 'vcc_diag_status_lbl') or not self.vcc_diag_status_lbl:
            return
        try:
            if not self.vcc_diag_status_lbl.winfo_exists():
                return
            p = self._palette()
            if self.app.vcc_monitor_var.get():
                self.vcc_diag_status_lbl.config(text="Active (2 Hz idle)", fg=p["status_ok"], bg=p["bg_card"])
            else:
                self.vcc_diag_status_lbl.config(text="Disabled (0 jitter)", fg=p["fg_secondary"], bg=p["bg_card"])
        except Exception:
            pass

    def _build_ota_settings(self, parent):
        app = self.app
        # OTA Flashing
        ota_frame = self._make_card(parent, "Wireless Firmware Update (OTA)", padx=10, pady=6)
        ota_frame.pack(fill=tk.X, pady=(0, 2))

        ota_row1 = tk.Frame(ota_frame, bg=BG_CARD, pady=2)
        ota_row1.pack(fill=tk.X)

        self.ota_reset_btn = self._make_btn(
            ota_row1, "Use Embedded", self.reset_ota_to_embedded,
            kind="secondary", font=FONT_SMALL, padx=6, pady=1
        )
        self.ota_reset_btn.pack(side='right', padx=(2, 0))

        self.ota_select_btn = self._make_btn(
            ota_row1, "Select .bin...", self.select_ota_file,
            kind="secondary", font=FONT_SMALL, padx=6, pady=1
        )
        self.ota_select_btn.pack(side='right', padx=2)

        self.ota_file_label = tk.Label(
            ota_row1, text=self._get_ota_display_name(),
            font=FONT_SMALL_BOLD, fg=FG_ACCENT, bg=BG_CARD, anchor='w'
        )
        self.ota_file_label.pack(side='left', fill=tk.X, expand=True, padx=(2, 4))

        ota_row2 = tk.Frame(ota_frame, bg=BG_CARD, pady=2)
        ota_row2.pack(fill=tk.X)
        self.ota_progress = ttk.Progressbar(ota_row2, orient='horizontal', mode='determinate')
        self.ota_progress.pack(side='left', fill=tk.X, expand=True, padx=(2, 4))
        self.ota_status_lbl = tk.Label(
            ota_row2, textvariable=app.ota_status_var,
            font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD, width=18, anchor='e'
        )
        self.ota_status_lbl.pack(side='right', padx=(0, 2))

        ota_wipe_row = tk.Frame(ota_frame, bg=BG_CARD, pady=1)
        ota_wipe_row.pack(fill=tk.X)
        ttk.Checkbutton(
            ota_wipe_row,
            text="Reset Wi-Fi settings to factory defaults after OTA",
            variable=app.ota_wipe_eeprom_var,
            style="CardSmall.TCheckbutton",
        ).pack(side='left')

        ota_row3 = tk.Frame(ota_frame, bg=BG_CARD, pady=2)
        ota_row3.pack(fill=tk.X, pady=(2, 2))
        self.ota_flash_btn = self._make_btn(
            ota_row3, "Upload Firmware Over-The-Air (OTA)", self.start_ota_upload,
            kind="primary", font=FONT_UI_BOLD, padx=12, pady=3
        )
        self.ota_flash_btn.pack(fill=tk.X)

    def _build_low_latency_wifi_settings(self, parent):
        app = self.app
        self.wifi_opt_badge_labels = {}

        hdr_card = self._make_card(parent, "Low-Latency Wi-Fi Profile & Compatibility", padx=8, pady=5)
        hdr_card.pack(fill=tk.X, pady=(0, 6))

        top_row = tk.Frame(hdr_card, bg=BG_CARD)
        top_row.pack(fill=tk.X, pady=1)

        self.wifi_opt_state_lbl = tk.Label(
            top_row,
            text="Profile State: OFF",
            font=FONT_UI_BOLD,
            fg=FG_SECONDARY,
            bg=BG_CARD,
            anchor='w',
        )
        self.wifi_opt_state_lbl.pack(side='left', fill=tk.X, expand=True)

        self.wifi_defaults_btn = self._make_btn(
            top_row, "Restore Defaults", app.restore_default_wifi_tuning_options,
            kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=2
        )
        self.wifi_defaults_btn.pack(side='right', padx=(4, 0))

        self.wifi_reapply_btn = self._make_btn(
            top_row, "Re-apply Now", app.reapply_wifi_tuning_mode,
            kind="primary", font=FONT_SMALL_BOLD, padx=10, pady=2
        )
        self.wifi_reapply_btn.pack(side='right', padx=4)
        self.wifi_reapply_btn.config(state='disabled')

        group_defs = (
            ("scans", "Scan Lock & Background Services"),
            ("driver", "Wi-Fi Adapter Driver Properties"),
            ("os", "Windows Power Plan & Network Stack"),
        )
        for grp_key, grp_title in group_defs:
            grp_card = self._make_card(parent, grp_title, padx=8, pady=4)
            grp_card.pack(fill=tk.X, pady=(0, 5))
            for opt_key, opt_label, opt_grp in LOW_LATENCY_WIFI_OPTIONS:
                if opt_grp != grp_key:
                    continue
                r = tk.Frame(grp_card, bg=BG_CARD)
                r.pack(fill=tk.X, pady=1)
                ttk.Checkbutton(
                    r,
                    text=opt_label,
                    variable=app.wifi_tuning_opt_vars[opt_key],
                    style="CardSmall.TCheckbutton",
                    command=app.save_gui_settings,
                ).pack(side='left', fill=tk.X, expand=True)
                badge = tk.Label(
                    r,
                    text="—",
                    font=FONT_SMALL_BOLD,
                    fg=FG_SECONDARY,
                    bg=BG_CARD,
                    width=18,
                    anchor='e',
                )
                badge.pack(side='right', padx=(6, 0))
                self.wifi_opt_badge_labels[opt_key] = badge

        tk.Label(
            parent,
            text="* Target SSID pinning & reconnect check always run. Turning OFF restores your full backup snapshot.",
            font=FONT_SMALL_ITALIC,
            fg=FG_SECONDARY,
            bg=BG_WINDOW,
            anchor='w',
        ).pack(fill=tk.X, pady=(1, 0))
        self.refresh_wifi_tuning_tab()

    def refresh_wifi_tuning_tab(self):
        app = self.app
        p = self._palette()
        try:
            if hasattr(self, 'wifi_opt_state_lbl') and self.wifi_opt_state_lbl.winfo_exists():
                if app.wifi_tuning_busy:
                    self.wifi_opt_state_lbl.config(text="Profile State: Applying / Restoring...", fg=p["status_warn"], bg=p["bg_card"])
                elif app.wifi_tuning_active:
                    self.wifi_opt_state_lbl.config(text="Profile State: ACTIVE", fg=p["status_ok"], bg=p["bg_card"])
                else:
                    self.wifi_opt_state_lbl.config(text="Profile State: OFF (Normal Wi-Fi)", fg=p["fg_secondary"], bg=p["bg_card"])

            if hasattr(self, 'wifi_reapply_btn') and self.wifi_reapply_btn.winfo_exists():
                can_reapply = bool(app.wifi_tuning_active and not app.wifi_tuning_busy)
                self.wifi_reapply_btn.config(state='normal' if can_reapply else 'disabled')

            results = getattr(app, 'wifi_tuning_opt_results', {}) or {}
            for opt_key, badge in self.wifi_opt_badge_labels.items():
                if not badge or not badge.winfo_exists():
                    continue
                status = results.get(opt_key, "")
                if not status:
                    badge.config(text="—", fg=p["fg_secondary"], bg=p["bg_card"])
                elif status == "Applied":
                    badge.config(text="Applied", fg=p["status_ok"], bg=p["bg_card"])
                elif status in ("Already set", "Protected (Hotspot)"):
                    badge.config(text=status, fg=p["status_teal"], bg=p["bg_card"])
                elif status == "Not supported":
                    badge.config(text="Not supported", fg=p["status_warn"], bg=p["bg_card"])
                elif status == "Skipped (OFF)":
                    badge.config(text="Skipped (OFF)", fg=p["fg_secondary"], bg=p["bg_card"])
                else:
                    badge.config(text=status, fg=p["fg_secondary"], bg=p["bg_card"])
        except Exception:
            pass

    def _get_ota_display_name(self):
        app = self.app
        if app.ota_is_embedded_var.get():
            getter = getattr(app, 'get_embedded_firmware_path', get_embedded_firmware_path)
            emb = getter()
            if emb and os.path.exists(emb):
                size_kb = os.path.getsize(emb) // 1024
                return f"Embedded v{APP_VERSION} ({size_kb} KB)"
            return f"Embedded v{APP_VERSION}"
        custom_path = app.ota_firmware_path_var.get()
        if custom_path:
            return os.path.basename(custom_path)
        return "No file selected"

    def select_ota_file(self):
        parent_win = self.win if (self.win and tk.Toplevel.winfo_exists(self.win)) else self.root
        file_path = filedialog.askopenfilename(
            parent=parent_win,
            title="Select ESP Firmware Binary",
            filetypes=[("ESP Firmware Binary", "*.bin"), ("All Files", "*.*")]
        )
        if self.win and tk.Toplevel.winfo_exists(self.win):
            self.win.lift()
            self.win.focus_force()
        if file_path:
            self.app.ota_firmware_path_var.set(file_path)
            self.app.ota_is_embedded_var.set(False)
            if hasattr(self, 'ota_file_label'):
                self.ota_file_label.config(text=self._get_ota_display_name(), fg=FG_PRIMARY)
            self.logger.info(f"Selected custom OTA firmware: {file_path}", extra={"category": log_helpers.SYS})

    def reset_ota_to_embedded(self):
        self.app.ota_is_embedded_var.set(True)
        self.app.ota_firmware_path_var.set("")
        if hasattr(self, 'ota_file_label'):
            self.ota_file_label.config(text=self._get_ota_display_name(), fg=FG_ACCENT)
        self.logger.info("Reset OTA firmware to embedded default.", extra={"category": log_helpers.SYS})

    def start_ota_upload(self):
        app = self.app
        host = app.esp_host_var.get().strip() or '192.168.4.1'
        parent_win = self.win if (self.win and tk.Toplevel.winfo_exists(self.win)) else self.root

        if app.ota_is_embedded_var.get():
            getter = getattr(app, 'get_embedded_firmware_path', get_embedded_firmware_path)
            fw_path = getter()
            if not fw_path or not os.path.isfile(fw_path):
                messagebox.showerror("OTA Error", "Embedded firmware.bin not found!", parent=parent_win)
                return
        else:
            fw_path = app.ota_firmware_path_var.get()
            if not fw_path or not os.path.isfile(fw_path):
                messagebox.showerror("OTA Error", "Please select a valid .bin firmware file!", parent=parent_win)
                return

        fw_size_kb = os.path.getsize(fw_path) // 1024
        source_name = "embedded firmware" if app.ota_is_embedded_var.get() else os.path.basename(fw_path)
        wipe_eeprom = bool(app.ota_wipe_eeprom_var.get())
        eeprom_bullet = (
            "• EEPROM Wi-Fi & RF settings will be RESET to factory defaults (192.168.4.1)."
            if wipe_eeprom
            else "• Saved EEPROM Wi-Fi & RF settings will be PRESERVED."
        )

        confirmed = messagebox.askyesno(
            "Confirm OTA Firmware Update",
            f"Flash ESP at {host} with {source_name} ({fw_size_kb} KB) over Wi-Fi?\n\n"
            "• Active serial traffic will be paused during flashing.\n"
            f"{eeprom_bullet}\n"
            "• ESP will automatically reboot when complete.",
            parent=parent_win,
        )
        if self.win and tk.Toplevel.winfo_exists(self.win):
            self.win.lift()
            self.win.focus_force()
        if not confirmed:
            return

        was_bridge_running = bool(app.engine)
        if was_bridge_running:
            self.logger.info("Stopping active serial bridge to dedicate Port 24 to OTA...", extra={"category": log_helpers.SYS})
            app._stop_bridge()

        self.ota_flash_btn.config(state='disabled')
        if hasattr(self, 'ota_select_btn'):
            self.ota_select_btn.config(state='disabled')
        if hasattr(self, 'ota_reset_btn'):
            self.ota_reset_btn.config(state='disabled')
        self.ota_progress['value'] = 0
        app.ota_status_var.set("Connecting...")

        def _progress_cb(sent, total):
            pct = int((sent / total) * 100) if total else 0
            def _update():
                try:
                    if hasattr(self, 'ota_progress') and self.ota_progress.winfo_exists():
                        self.ota_progress['value'] = pct
                    app.ota_status_var.set(f"{pct}% ({sent // 1024}/{total // 1024} KB)")
                except tk.TclError:
                    pass
            app._safe_ui(_update)

        def _do_ota():
            self.logger.info(
                f"Starting wireless OTA flash to {host}:24 ({source_name}, {fw_size_kb} KB, wipe_eeprom={wipe_eeprom})...",
                extra={"category": log_helpers.SYS}
            )
            try:
                success, msg = ota_upload_firmware(
                    host,
                    fw_path,
                    progress_callback=_progress_cb,
                    wipe_eeprom=wipe_eeprom,
                )
            except Exception as e:
                success, msg = False, f"OTA upload error: {e}"

            def _done():
                try:
                    if hasattr(self, 'ota_flash_btn') and self.ota_flash_btn.winfo_exists():
                        self.ota_flash_btn.config(state='normal')
                    if hasattr(self, 'ota_select_btn') and self.ota_select_btn.winfo_exists():
                        self.ota_select_btn.config(state='normal')
                    if hasattr(self, 'ota_reset_btn') and self.ota_reset_btn.winfo_exists():
                        self.ota_reset_btn.config(state='normal')
                except tk.TclError:
                    pass

                if success:
                    try:
                        if hasattr(self, 'ota_progress') and self.ota_progress.winfo_exists():
                            self.ota_progress['value'] = 100
                    except tk.TclError:
                        pass
                    eeprom_note = "EEPROM reset to factory defaults" if wipe_eeprom else "EEPROM Wi-Fi settings preserved"
                    self.logger.info(f"OTA SUCCESS: {msg} ({eeprom_note})", extra={"category": log_helpers.SYS})
                    target_after = host
                    if wipe_eeprom:
                        app.esp_host_var.set('192.168.4.1')
                        target_after = '192.168.4.1'
                    if was_bridge_running:
                        app.ota_status_var.set("Complete! Bridge auto-starting...")
                        self.logger.info("Firmware update complete. Auto-starting bridge in 2 seconds...", extra={"category": log_helpers.SYS})
                        app._auto_restart_bridge_after_ota(target_after, ensure_com=False)
                    else:
                        app.ota_status_var.set("Complete! ESP rebooting...")
                        self.logger.info(
                            "Firmware update complete. ESP is rebooting (bridge was stopped — leaving COM/bridge stopped).",
                            extra={"category": log_helpers.SYS},
                        )
                else:
                    app.ota_status_var.set("Failed")
                    self.logger.error(f"OTA FAILED: {msg}", extra={"category": log_helpers.ERR})
                    dlg_parent = self.win if (self.win and tk.Toplevel.winfo_exists(self.win)) else self.root
                    messagebox.showerror("OTA Failed", f"Firmware upload failed:\n\n{msg}", parent=dlg_parent)
                    if self.win and tk.Toplevel.winfo_exists(self.win):
                        self.win.lift()
                        self.win.focus_force()

            app._safe_ui(_done)

        threading.Thread(target=_do_ota, daemon=True).start()

    def _get_selected_phy_code(self) -> str:
        phy_raw = self.app.esp_phy_mode_var.get().upper()
        if '11B' in phy_raw:
            return '11B'
        if '11N' in phy_raw and self.app.esp_wifi_mode_var.get() == 'STA':
            return '11N'
        return '11G'

    def _get_selected_rate_code(self) -> str:
        phy_code = self._get_selected_phy_code()
        cur_label = self.app.esp_data_rate_var.get()
        for lbl, code in self.DATA_RATE_OPTIONS.get(phy_code, self.DATA_RATE_OPTIONS['11G']):
            if lbl == cur_label:
                return code
        # Fallback if a raw code or partial string was set
        upper = cur_label.strip().upper()
        for opts in self.DATA_RATE_OPTIONS.values():
            for lbl, code in opts:
                if upper == code or lbl.upper().startswith(upper):
                    return code
        return '12M' if phy_code == '11G' else ('MCS1' if phy_code == '11N' else '11M')

    def on_phy_mode_change(self, event=None):
        """Filter the Data Rate dropdown to only show modulations valid for the active PHY protocol."""
        phy_code = self._get_selected_phy_code()
        rate_pairs = self.DATA_RATE_OPTIONS.get(phy_code, self.DATA_RATE_OPTIONS['11G'])
        rate_labels = [lbl for lbl, _ in rate_pairs]
        if hasattr(self, 'data_rate_combo') and self.data_rate_combo.winfo_exists():
            self.data_rate_combo['values'] = rate_labels
        cur_rate = self.app.esp_data_rate_var.get()
        if cur_rate not in rate_labels:
            # Select the [Recommended] rate (first item) for the newly selected PHY protocol
            self.app.esp_data_rate_var.set(rate_labels[0])

    def sync_phy_and_rate_from_esp(self, phy_code: str, rate_code: str):
        """Synchronize GUI PHY Mode and Data Rate dropdowns from an ESP STATUS/QUERY response."""
        mode = self.app.esp_wifi_mode_var.get()
        allowed_phy = self.PHY_OPTIONS_STA if mode == 'STA' else self.PHY_OPTIONS_AP
        phy_upper = (phy_code or '11G').upper()
        if mode != 'STA' and phy_upper == '11N':
            phy_upper = '11G'
        matched_phy = allowed_phy[0]
        for opt in allowed_phy:
            if opt.startswith(phy_upper):
                matched_phy = opt
                break
        self.app.esp_phy_mode_var.set(matched_phy)
        self.on_phy_mode_change()

        rate_upper = (rate_code or 'AUTO').upper()
        rate_pairs = self.DATA_RATE_OPTIONS.get(phy_upper, self.DATA_RATE_OPTIONS['11G'])
        for lbl, code in rate_pairs:
            if code.upper() == rate_upper:
                self.app.esp_data_rate_var.set(lbl)
                break

    def on_esp_mode_change(self):
        if not hasattr(self, 'ap_frame') or not hasattr(self, 'sta_frame'):
            return
        mode = self.app.esp_wifi_mode_var.get()
        if mode == 'STA':
            self.ap_frame.pack_forget()
            self.sta_frame.pack(fill=tk.X, pady=4)
            allowed_phy = self.PHY_OPTIONS_STA
            hint_text = "* Station mode supports 802.11g/n/b. Recommended: 11G + 12 Mbps Fixed (or 11N + MCS1)."
        else:
            self.sta_frame.pack_forget()
            self.ap_frame.pack(fill=tk.X, pady=4)
            allowed_phy = self.PHY_OPTIONS_AP
            hint_text = "* SoftAP supports 802.11g/b only (802.11n is Station-only on ESP8266)."

        if hasattr(self, 'phy_combo') and self.phy_combo.winfo_exists():
            self.phy_combo['values'] = allowed_phy
        if hasattr(self, 'phy_mode_hint_lbl') and self.phy_mode_hint_lbl.winfo_exists():
            self.phy_mode_hint_lbl.config(text=hint_text)

        cur_phy = self.app.esp_phy_mode_var.get()
        if cur_phy not in allowed_phy:
            # Map by prefix (11G / 11B / 11N) if supported in new mode, otherwise pick [Recommended] (index 0)
            matched = None
            for prefix in ('11G', '11B', '11N'):
                if prefix in cur_phy.upper():
                    for opt in allowed_phy:
                        if opt.startswith(prefix):
                            matched = opt
                            break
            self.app.esp_phy_mode_var.set(matched or allowed_phy[0])

        self.on_phy_mode_change()
        self._adjust_window_height()

    def _on_sta_ssid_selected(self, event=None):
        val = self.app.esp_sta_ssid_var.get()
        if hasattr(self, '_scanned_ssids_map') and val in self._scanned_ssids_map:
            self.app.esp_sta_ssid_var.set(self._scanned_ssids_map[val])
        elif "  (" in val:
            raw_ssid = val.split("  (")[0].strip()
            self.app.esp_sta_ssid_var.set(raw_ssid)

    def scan_wifi_networks(self):
        app = self.app
        host = app.esp_host_var.get().strip() or '192.168.4.1'

        if hasattr(self, 'scan_wifi_btn') and self.scan_wifi_btn.winfo_exists():
            self.scan_wifi_btn.config(state='disabled', text="Scanning...")

        def _do_scan():
            self.logger.info(f"Scanning 2.4GHz Wi-Fi networks via ESP ({host}:24)...",
                             extra={"category": log_helpers.SYS})
            try:
                if app.engine and app.engine.is_connected():
                    networks = app.engine.scan_networks(timeout=8.0)
                else:
                    networks = scan_esp_networks(host, timeout=8.0)
            except Exception as e:
                self.logger.error(f"Scan error: {e}", extra={"category": log_helpers.ERR})
                networks = []

            def _update_ui():
                if hasattr(self, 'scan_wifi_btn') and self.scan_wifi_btn.winfo_exists():
                    self.scan_wifi_btn.config(state='normal', text="Scan Networks")

                if not hasattr(self, 'sta_ssid_combo') or not self.sta_ssid_combo.winfo_exists():
                    return

                if not networks:
                    self.logger.warning("No Wi-Fi networks found or ESP scan timed out.",
                                        extra={"category": log_helpers.WARN})
                    return

                self._scanned_ssids_map = {}
                display_list = []
                for net in networks:
                    ssid = net.get('ssid', '')
                    if not ssid:
                        continue
                    rssi = net.get('rssi', -100)
                    auth = net.get('auth', 'UNKNOWN')
                    display_str = f"{ssid}  ({rssi} dBm, {auth})"
                    self._scanned_ssids_map[display_str] = ssid
                    display_list.append(display_str)

                if hasattr(self, 'sta_ssid_combo') and self.sta_ssid_combo.winfo_exists():
                    self.sta_ssid_combo['values'] = display_list
                self.logger.info(f"Discovered {len(display_list)} 2.4GHz Wi-Fi networks. Select from Router SSID dropdown.",
                                 extra={"category": log_helpers.SYS})

            self.app._safe_ui(_update_ui)

        threading.Thread(target=_do_scan, daemon=True).start()

    def discover_esp_bridge(self):
        def _do_discover():
            self.logger.info("Broadcasting UDP discovery beacon (port 2424)...", extra={"category": log_helpers.SYS})
            bridges = discover_esp(timeout=1.5)
            if bridges:
                found_ip = bridges[0].get('ip')
                mac = bridges[0].get('mac', 'N/A')
                mode = bridges[0].get('mode', 'UNKNOWN')
                phy = bridges[0].get('phy', '11N')
                ver = bridges[0].get('ver', APP_VERSION)
                self.logger.info(
                    f"Discovered ESP Bridge v{ver} at {found_ip} (MAC: {mac}, Mode: {mode}, PHY: {phy})",
                    extra={"category": log_helpers.SYS}
                )
                if found_ip:
                    self.app._safe_ui(lambda ip=found_ip: self.app.esp_host_var.set(ip))
            else:
                self.logger.warning("No ESP bridge responded to UDP discovery broadcast", extra={"category": log_helpers.WARN})

        threading.Thread(target=_do_discover, daemon=True).start()

    def query_esp_settings(self):
        app = self.app
        host = app.esp_host_var.get().strip() or '192.168.4.1'
        def _do_query():
            self.logger.info(f"Querying ESP system & configuration from {host}:24...", extra={"category": log_helpers.SYS})

            def _send_cmd(cmd, expect_prefix=None):
                if app.engine and app.engine.is_connected():
                    return app.engine.send_control_command(cmd, expect_prefix=expect_prefix, timeout=3.0)
                else:
                    return send_esp_control_command(host, cmd, timeout=3.0)

            try:
                reply = _send_cmd("QUERY", expect_prefix=("+STATUS", "+QUERY"))
            except Exception as e:
                reply = f"ERR {e}"

            if reply and reply.startswith(("+STATUS:", "+QUERY:")):
                report, cfg = format_esp_status_report(reply, app_version=APP_VERSION, default_ip=host)
                app._handle_esp_status(cfg)
                self.logger.info(report, extra={"category": log_helpers.SYS})
            else:
                self.logger.error(f"Failed to query ESP configuration: {reply}", extra={"category": log_helpers.ERR})

        threading.Thread(target=_do_query, daemon=True).start()

    def apply_live_rf_settings(self):
        """Apply Data Rate & RF TX Power live on the ESP without rebooting or dropping Wi-Fi/ECU."""
        app = self.app
        sel_phy = self._get_selected_phy_code()
        active_phy = getattr(app, '_esp_active_phy_mode', None)
        if active_phy and sel_phy != active_phy:
            parent_win = self.win if (self.win and tk.Toplevel.winfo_exists(self.win)) else self.root
            messagebox.showinfo(
                "PHY Mode Change Requires Reboot",
                f"The ESP is currently running in {active_phy} mode.\n\n"
                f"• Data Rate & RF TX Power within {active_phy} apply live instantly with zero disconnect.\n"
                f"• Switching PHY standard ({active_phy} → {sel_phy}) resets the ESP Wi-Fi MAC — click 'Apply to ESP & Reboot' instead.",
                parent=parent_win,
            )
            if self.win and tk.Toplevel.winfo_exists(self.win):
                self.win.lift()
                self.win.focus_force()
            return

        rate_code = self._get_selected_rate_code()
        pwr_raw = app.esp_tx_power_var.get()
        pwr_val = '82'
        for token in pwr_raw.replace('(', ' ').replace(')', ' ').split():
            if token.isdigit():
                pwr_val = token
                break
        app.apply_live_rf(rate_code=rate_code, power_val=pwr_val, save_eeprom=False)

    def apply_esp_settings(self):
        app = self.app
        # Snapshot & validate all Tk StringVars on the main thread BEFORE mutating the ESP
        host = app.esp_host_var.get().strip() or '192.168.4.1'
        phy_code = self._get_selected_phy_code()
        rate_code = self._get_selected_rate_code()
        pwr_raw = app.esp_tx_power_var.get()
        pwr_val = '82'
        for token in pwr_raw.replace('(', ' ').replace(')', ' ').split():
            if token.isdigit():
                pwr_val = token
                break

        mode = app.esp_wifi_mode_var.get()
        dlg_parent = self.win if (self.win and tk.Toplevel.winfo_exists(self.win)) else self.root

        if mode == 'STA':
            ssid = app.esp_sta_ssid_var.get().strip()
            password = app.esp_sta_pass_var.get().strip() or 'NONE'
            ip_val = app.esp_sta_ip_var.get().strip() or 'DHCP'
            if not ssid:
                self.logger.error("STA SSID cannot be empty!", extra={"category": log_helpers.ERR})
                messagebox.showerror("Invalid Station SSID", "Station Router SSID cannot be empty.", parent=dlg_parent)
                return
            if ip_val.upper() != 'DHCP':
                parts = ip_val.split('/', 1)
                try:
                    parsed_ip = ipaddress.IPv4Address(parts[0].strip())
                    if parsed_ip.is_unspecified:
                        raise ValueError("0.0.0.0 is not a valid Station IP")
                    if len(parts) == 2:
                        ipaddress.IPv4Address(parts[1].strip())
                except ValueError as ve:
                    self.logger.error(f"Invalid Station Static IP '{ip_val}': {ve}", extra={"category": log_helpers.ERR})
                    messagebox.showerror(
                        "Invalid Static IP",
                        f"Invalid Station Static IP '{ip_val}'.\n\nUse 'DHCP', an IPv4 address (e.g. 192.168.1.50), or IP/Gateway (e.g. 192.168.1.50/192.168.1.1).",
                        parent=dlg_parent,
                    )
                    return
            else:
                ip_val = 'DHCP'
            if hasattr(self, '_scanned_ssids_map') and ssid in self._scanned_ssids_map:
                ssid = self._scanned_ssids_map[ssid]
            elif "  (" in ssid:
                ssid = ssid.split("  (")[0].strip()
            ssid_clean = ssid.replace('"', '')
            pass_clean = password.replace('"', '')
            mode_cmd_1 = f'SET_STA_CFG "{ssid_clean}" "{pass_clean}" "{ip_val}"'
            mode_cmd_2 = "SET_WIFI_MODE STA"
            mode_label = "STA"
        else:
            ssid = app.esp_ap_ssid_var.get().strip() or 'ESP-01S_Bridge'
            password = app.esp_ap_pass_var.get().strip() or 'NONE'
            if password != 'NONE' and 0 < len(password) < 8:
                self.logger.error("SoftAP WPA2 password must be at least 8 characters (or empty/NONE for open network)!",
                                  extra={"category": log_helpers.ERR})
                messagebox.showerror(
                    "Invalid SoftAP Password",
                    "SoftAP WPA2 password must be at least 8 characters (or empty for an open network).",
                    parent=dlg_parent,
                )
                return
            ch = app.esp_ap_channel_var.get().strip() or '11'
            ssid_clean = ssid.replace('"', '')
            pass_clean = password.replace('"', '')
            mode_cmd_1 = f'SET_AP_CFG "{ssid_clean}" "{pass_clean}" {ch}'
            mode_cmd_2 = "SET_WIFI_MODE AP"
            mode_label = "SoftAP"

        phy_cmd = f"SET_PHY {phy_code} {pwr_val} {rate_code}"

        def _do_apply():
            self.logger.info(f"Applying settings to ESP ({host}:24)...", extra={"category": log_helpers.SYS})

            def _send_cmd(cmd, expect_prefix="OK"):
                try:
                    if app.engine and app.engine.is_connected():
                        return app.engine.send_control_command(cmd, expect_prefix=expect_prefix, timeout=3.0)
                    else:
                        return send_esp_control_command(host, cmd, timeout=3.0)
                except Exception as e:
                    return f"ERR {e}"

            steps = [
                (f"Set {mode_label} Config", mode_cmd_1),
                (f"Set Wi-Fi Mode {mode}", mode_cmd_2),
                ("Set PHY & Rate", phy_cmd),
                ("Save Config", "SAVE_CONFIG"),
            ]
            for label, cmd in steps:
                res = _send_cmd(cmd)
                if not res or str(res).upper().startswith("ERR"):
                    self.logger.error(
                        f"{label} failed ({res}) — aborting ESP apply before SAVE/RESTART",
                        extra={"category": log_helpers.ERR},
                    )
                    return
                self.logger.info(f"{label}: {res}", extra={"category": log_helpers.SYS})

            res_rst = _send_cmd("RESTART")
            if not res_rst or str(res_rst).upper().startswith("ERR"):
                self.logger.error(f"Restarting ESP failed: {res_rst}", extra={"category": log_helpers.ERR})
                return
            self.logger.info(f"Restarting ESP: {res_rst}", extra={"category": log_helpers.SYS})
            self.logger.info("ESP is rebooting. If switching to STA mode, ensure your PC joins the same Wi-Fi router.", extra={"category": log_helpers.SYS})

        threading.Thread(target=_do_apply, daemon=True).start()

    def factory_reset_esp(self):
        parent_win = self.win if (self.win and tk.Toplevel.winfo_exists(self.win)) else self.root
        confirmed = messagebox.askyesno(
            "Factory Reset",
            "Are you sure you want to restore the ESP to factory default settings?",
            parent=parent_win,
        )
        if self.win and tk.Toplevel.winfo_exists(self.win):
            self.win.lift()
            self.win.focus_force()
        if not confirmed:
            return

        host = self.app.esp_host_var.get().strip() or '192.168.4.1'
        def _do_reset():
            self.logger.info(f"Sending FACTORY_RESET to ESP ({host}:24)...", extra={"category": log_helpers.SYS})
            try:
                if self.app.engine and self.app.engine.is_connected():
                    res = self.app.engine.send_control_command("FACTORY_RESET", expect_prefix="OK")
                else:
                    res = send_esp_control_command(host, "FACTORY_RESET")
            except Exception as e:
                res = f"ERR {e}"
            self.logger.info(f"Factory Reset response: {res}", extra={"category": log_helpers.SYS})

        threading.Thread(target=_do_reset, daemon=True).start()

    def update_view(self):
        if not self.win or not tk.Toplevel.winfo_exists(self.win):
            return

        app = self.app
        try:
            p = self._palette()
            if hasattr(self, 'port_status_label'):
                if app.connected_to_com and app.mapped_port:
                    self.port_status_label.config(text=f"Connected: {app.mapped_port}", fg=p["status_ok"], bg=p["bg_card"])
                else:
                    self.port_status_label.config(text="Current port: Not connected", fg=p["fg_accent"], bg=p["bg_card"])
            if hasattr(self, 'log_file_label'):
                self.log_file_label.config(text=app.log_file_path or "No file selected")
            if hasattr(self, 'parity_menu'):
                self.parity_menu.set(app.com_parity_option.get())
            if hasattr(self, 'bytesize_menu'):
                self.bytesize_menu.set(app.com_bytesize_option.get())
            if hasattr(self, 'stopbits_menu'):
                self.stopbits_menu.set(app.com_stopbits_option.get())

            if hasattr(self, 'force_baud_entry') and not app.force_baud_var.get():
                app.force_baud_var.set('9600')
            if hasattr(self, 'baud_min_entry') and not app.baud_min_var.get():
                app.baud_min_var.set(str(ESP_BAUD_MIN))
            if hasattr(self, 'baud_max_entry') and not app.baud_max_var.get():
                app.baud_max_var.set(str(ESP_BAUD_MAX))
            if hasattr(self, 'whitelist_default_baud_entry') and not app.whitelist_default_baud_var.get():
                app.whitelist_default_baud_var.set('9600')

            policy_mode = app.com_setting_policy.get()
            if hasattr(self, 'force_frame') and hasattr(self, 'whitelist_frame'):
                if policy_mode == 'force':
                    self.whitelist_frame.pack_forget()
                    self.force_frame.pack(fill=tk.X, pady=2)
                else:
                    self.force_frame.pack_forget()
                    self.whitelist_frame.pack(fill=tk.X, pady=2)

            self.update_vcc_status_ui()
            self.refresh_wifi_tuning_tab()
            self.update_pc_hotspot_ui()
            self.refresh_com0com_driver_ui()

            if hasattr(self, 'ap_frame') and hasattr(self, 'sta_frame'):
                self.on_esp_mode_change()
            else:
                self._adjust_window_height()

            app._sync_live_engine_settings()
        except tk.TclError:
            pass

    def on_port_mode_change(self):
        if not hasattr(self, 'combobox'):
            return
        if self.app.port_mode.get() == 'cng':
            self.combobox.config(state='disabled')
        else:
            self.combobox.config(state='readonly')
            self.refresh_ports()

    def refresh_ports(self):
        if not hasattr(self, 'combobox'):
            return
        ports = self.app.get_com_ports()
        self.combobox['values'] = ports
        if ports and not self.app.selected_com.get():
            self.app.selected_com.set(ports[0])

