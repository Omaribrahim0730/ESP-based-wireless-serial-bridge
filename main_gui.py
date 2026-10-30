import threading
import socket
import queue
import time
import re
import os
import sys
import json
import subprocess
import ctypes
import tkinter as tk
from tkinter import scrolledtext, messagebox, filedialog
from tkinter import ttk
import logging
import logging.handlers
import serial.tools.list_ports
import port_manager
from bridge_engine import (
    BridgeEngine,
    ESP_BAUD_MIN,
    ESP_BAUD_MAX,
    discover_esp,
    send_esp_control_command,
    scan_esp_networks,
    ota_upload_firmware,
    format_esp_status_report,
)
import log_helpers


def get_embedded_firmware_path():
    """Locate the bundled v5 firmware.bin within the PyInstaller bundle, local directory, or PlatformIO build."""
    if getattr(sys, 'frozen', False):
        p = os.path.join(getattr(sys, '_MEIPASS', ''), "firmware.bin")
        if os.path.isfile(p):
            return p
    local_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "firmware.bin")
    if os.path.isfile(local_p):
        return local_p
    pio_v5 = r"c:\Users\omari\Documents\PlatformIO\Projects\esp_serial_bridge_v5\.pio\build\esp01_1m\firmware.bin"
    if os.path.isfile(pio_v5):
        return pio_v5
    return None


def get_wifi_tuning_script_path():
    """Locate wifi_tuning_mode.ps1 in the local directory or PyInstaller bundle."""
    if getattr(sys, 'frozen', False):
        exe_dir_p = os.path.join(os.path.dirname(sys.executable), "wifi_tuning_mode.ps1")
        if os.path.isfile(exe_dir_p):
            return exe_dir_p
        meipass_p = os.path.join(getattr(sys, '_MEIPASS', ''), "wifi_tuning_mode.ps1")
        if os.path.isfile(meipass_p):
            return meipass_p
    local_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wifi_tuning_mode.ps1")
    if os.path.isfile(local_p):
        return local_p
    return None


def get_wifi_tuning_backup_path():
    """Return a safe persistent path in %LOCALAPPDATA%\\WirelessSerialBridgeV5\\wifi_tuning_backup.json."""
    app_data = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not app_data:
        app_data = os.path.expanduser("~")
    backup_dir = os.path.join(app_data, "WirelessSerialBridgeV5")
    try:
        os.makedirs(backup_dir, exist_ok=True)
    except Exception:
        pass
    return os.path.join(backup_dir, "wifi_tuning_backup.json")


class GUIHandler(logging.Handler):
    """Lock-free logging handler that forwards log records to the thread-safe GUI log queue."""
    def __init__(self, app):
        super().__init__()
        self.app = app

    def handle(self, record):
        # queue.Queue is already thread-safe; bypass Handler.lock contention between TX and RX threads
        rv = self.filter(record)
        if rv:
            self.emit(record)
        return rv

    def emit(self, record):
        try:
            msg = self.format(record)
            if not msg.endswith('\n'):
                msg += '\n'
            payload = {
                'msg': msg,
                'category': getattr(record, 'category', None),
                'level': record.levelname,
                'raw': getattr(record, 'raw_bytes', None),
            }
            self.app.log_queue.put_nowait(payload)
        except Exception:
            pass


APP_VERSION = "5.7"

# =========================================================================
# Unified Visual Theme Constants (Inspired by the OTA Card Design)
# =========================================================================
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


class TuningBridgeApp:
    # =========================================================================
    # Initialization
    # =========================================================================

    def __init__(self, root):
        self.root = root
        self.root.title(f"Wireless UART Bridge v{APP_VERSION} (ULL-RUDP) by omar ibrahim")
        self.root.geometry("780x660")
        self.root.minsize(680, 500)
        self.root.configure(bg=BG_WINDOW)

        self._configure_ttk_theme()
        self._init_state()
        self._init_logging()
        self._build_status_bar(root)
        self._build_log_area(root)
        self._build_bottom_controls(root)

        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)

        self.logger.info(
            f"Wireless UART Bridge v{APP_VERSION} (ULL-RUDP Edition) started. Press 'Connect to COM' to initialize ports.",
            extra={"category": log_helpers.SYS}
        )

        # Pre-build Settings window in withdrawn state after 60ms so first click opens in <1ms
        self.root.after(60, self._prebuild_settings_window)
        # Fast non-blocking status check & crash recovery check
        self.root.after(120, lambda: self.refresh_wifi_tuning_status(check_startup_recovery=True))

    def _configure_ttk_theme(self):
        """Configure ttk Notebook, Combobox, and Progressbar styles to match the unified theme."""
        try:
            style = ttk.Style(self.root)
            available = style.theme_names()
            if 'vista' in available:
                style.theme_use('vista')
            elif 'clam' in available:
                style.theme_use('clam')

            style.configure("TNotebook", background=BG_WINDOW, borderwidth=0)
            style.configure("TNotebook.Tab", font=FONT_UI_BOLD, padding=(12, 5))
            style.configure("TFrame", background=BG_WINDOW)
        except Exception:
            pass

    def _make_btn(self, parent, text, command, kind="secondary", font=FONT_UI_BOLD, padx=10, pady=3, width=None):
        """Create a consistently styled button matching the OTA section's clean aesthetic."""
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
        kw = dict(
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=abg,
            activeforeground=fg,
            font=font,
            padx=padx,
            pady=pady,
            relief=relief,
            bd=bd,
            cursor="hand2",
        )
        if width is not None:
            kw["width"] = width
        return tk.Button(parent, **kw)

    def _make_card(self, parent, title, padx=8, pady=4):
        """Create a styled LabelFrame card matching the OTA section."""
        return tk.LabelFrame(
            parent,
            text=f" {title} ",
            font=FONT_CARD_TITLE,
            fg=FG_PRIMARY,
            bg=BG_CARD,
            bd=1,
            relief="groove",
            padx=padx,
            pady=pady,
        )

    def _init_state(self):
        """Initialize all instance variables and Tk variables."""
        self.pair_id = None
        self.engine = None
        self.created_cng = False
        self.mapped_port = None
        self.use_com0com = True
        self.connected_to_com = False
        self.settings_window = None
        self._latest_telemetry = None
        self.wifi_tuning_active = False
        self.wifi_tuning_busy = False

        # Selected port mode: 'cng' or 'existing'
        self.port_mode = tk.StringVar(value='cng')
        self.selected_com = tk.StringVar()
        self.com_setting_policy = tk.StringVar(value='whitelist')
        self.com_parity_option = tk.StringVar(value='None')
        self.com_bytesize_option = tk.StringVar(value='8')
        self.com_stopbits_option = tk.StringVar(value='1')
        self.force_baud_var = tk.StringVar(value='9600')
        self.baud_min_var = tk.StringVar(value='1200')
        self.baud_max_var = tk.StringVar(value='115200')
        self.whitelist_default_baud_var = tk.StringVar(value='9600')
        self.whitelist_parity_vars = {option: tk.BooleanVar(value=True) for option in ['None', 'Even', 'Odd']}
        self.whitelist_bytesize_vars = {str(value): tk.BooleanVar(value=True) for value in [5, 6, 7, 8]}
        self.whitelist_stopbits_vars = {str(value): tk.BooleanVar(value=True) for value in [1, 2]}

        # Logging state
        self.file_logging_var = tk.BooleanVar(value=False)
        self.sys_autoscroll_var = tk.BooleanVar(value=True)
        self.data_autoscroll_var = tk.BooleanVar(value=True)
        self.log_file_path = None
        self.file_handler = None

        # ESP Bridge & Wi-Fi configuration state
        self.esp_host_var = tk.StringVar(value='192.168.4.1')
        self.esp_wifi_mode_var = tk.StringVar(value='AP')
        self.esp_phy_mode_var = tk.StringVar(value='11N (802.11n - Lowest Latency)')
        self.esp_tx_power_var = tk.StringVar(value='20.5 dBm (Max SNR - 82)')
        self.esp_ap_ssid_var = tk.StringVar(value='ESP-01S_Bridge')
        self.esp_ap_pass_var = tk.StringVar(value='12345678')
        self.esp_ap_channel_var = tk.StringVar(value='11')
        self.esp_sta_ssid_var = tk.StringVar(value='')
        self.esp_sta_pass_var = tk.StringVar(value='')
        self.esp_sta_ip_var = tk.StringVar(value='DHCP')
        self.esp_auto_discover_var = tk.BooleanVar(value=True)

        # OTA Firmware Update state
        self.ota_firmware_path_var = tk.StringVar(value='')
        self.ota_is_embedded_var = tk.BooleanVar(value=True)
        self.ota_status_var = tk.StringVar(value='Ready')
        self.esp_firmware_ver_var = tk.StringVar(value='Unknown')

    def _init_logging(self):
        """Set up the centralized logger, console handler, and GUI handler."""
        import datetime
        self.logger = logging.getLogger('tuning_bridge')
        self.logger.setLevel(logging.DEBUG)

        fmt = log_helpers.CategoryFormatter('%(message)s')

        sh = logging.StreamHandler()
        sh.setLevel(logging.INFO)
        sh.setFormatter(fmt)
        self.logger.addHandler(sh)

        self.gui_handler = GUIHandler(self)
        self.gui_handler.setFormatter(fmt)
        self.logger.addHandler(self.gui_handler)

        self.log_queue = queue.Queue()
        self.root.after(100, self.process_log_queue)

        today_str = datetime.date.today().strftime('%Y-%m-%d')
        self.logger.info(f"=== Log Session Started: {today_str} ===", extra={"category": log_helpers.SYS})

    def _build_status_bar(self, root):
        """Build the unified top status card with COM port badge and live ULL-RUDP telemetry bar."""
        header_card = self._make_card(root, f"Wireless UART Bridge v{APP_VERSION} — Live Status & Telemetry", padx=10, pady=6)
        header_card.pack(fill=tk.X, padx=10, pady=(8, 4))

        top_row = tk.Frame(header_card, bg=BG_CARD)
        top_row.pack(fill=tk.X, pady=(0, 4))

        self.port_info = tk.Label(
            top_row,
            text="Port: Not connected",
            font=FONT_UI_BOLD,
            fg=FG_ACCENT,
            bg=BG_CARD,
            anchor='w',
        )
        self.port_info.pack(side='left', fill=tk.X, expand=True)

        target_badge_frame = tk.Frame(top_row, bg=BG_CARD)
        target_badge_frame.pack(side='right')
        tk.Label(target_badge_frame, text="Target ESP:", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left', padx=(0, 4))
        tk.Label(target_badge_frame, textvariable=self.esp_host_var, font=FONT_MONO_BOLD, fg=FG_ACCENT, bg=BG_CARD).pack(side='left')

        tel_box = tk.Frame(header_card, bg=BG_INPUT, bd=1, relief="solid", padx=8, pady=3)
        tel_box.pack(fill=tk.X)
        self.telemetry_label = tk.Label(
            tel_box,
            text="UDP Telemetry: Standby",
            font=FONT_MONO_BOLD,
            fg=FG_SECONDARY,
            bg=BG_INPUT,
            anchor='w',
        )
        self.telemetry_label.pack(fill=tk.X)

    def _build_log_area(self, root):
        """Build the split scrollable log areas (System/Events on top, Data on bottom) with a draggable splitter."""
        self.paned_window = ttk.PanedWindow(root, orient=tk.VERTICAL)
        self.paned_window.pack(padx=10, pady=4, fill=tk.BOTH, expand=True)

        # 1. Top Pane: System & Event Log
        sys_frame = self._make_card(self.paned_window, "System & Event Log", padx=6, pady=4)

        sys_ctrl_bar = tk.Frame(sys_frame, bg=BG_CARD)
        sys_ctrl_bar.pack(fill=tk.X, pady=(0, 3))

        tk.Label(sys_ctrl_bar, text="Bridge lifecycle, discovery, and Wi-Fi diagnostics", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        tk.Checkbutton(sys_ctrl_bar, text="Auto-scroll", variable=self.sys_autoscroll_var, font=FONT_SMALL, bg=BG_CARD, activebackground=BG_CARD).pack(side='right')
        clear_sys_btn = self._make_btn(sys_ctrl_bar, "Clear", self.clear_sys_log, kind="secondary", font=FONT_SMALL, padx=8, pady=1)
        clear_sys_btn.pack(side='right', padx=(0, 6))

        self.sys_log_area = scrolledtext.ScrolledText(
            sys_frame, height=9, font=FONT_MONO, bg=BG_INPUT, fg=FG_PRIMARY,
            state='disabled', wrap=tk.WORD, bd=1, relief="solid"
        )
        self.sys_log_area.pack(fill=tk.BOTH, expand=True)
        self.log_area = self.sys_log_area

        self.paned_window.add(sys_frame, weight=1)

        # 2. Bottom Pane: Data Traffic Log (COM ⇄ ESP)
        data_frame = self._make_card(self.paned_window, "Data Traffic (COM ⇄ ESP)", padx=6, pady=4)

        data_ctrl_bar = tk.Frame(data_frame, bg=BG_CARD)
        data_ctrl_bar.pack(fill=tk.X, pady=(0, 3))

        tk.Label(data_ctrl_bar, text="Real-time serial frames forwarded over ULL-RUDP", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        tk.Checkbutton(data_ctrl_bar, text="Auto-scroll", variable=self.data_autoscroll_var, font=FONT_SMALL, bg=BG_CARD, activebackground=BG_CARD).pack(side='right')
        clear_data_btn = self._make_btn(data_ctrl_bar, "Clear", self.clear_data_log, kind="secondary", font=FONT_SMALL, padx=8, pady=1)
        clear_data_btn.pack(side='right', padx=(0, 6))

        self.data_log_area = scrolledtext.ScrolledText(
            data_frame, height=9, font=FONT_MONO, bg=BG_INPUT, fg=FG_PRIMARY,
            state='disabled', wrap=tk.CHAR, bd=1, relief="solid"
        )
        self.data_log_area.pack(fill=tk.BOTH, expand=True)

        self.paned_window.add(data_frame, weight=1)

    def _build_bottom_controls(self, root):
        """Build the bottom control card with Settings, Reset ESP, COM/Bridge actions, and Wi-Fi Tuning toggle."""
        bottom_card = tk.Frame(root, bg=BG_CARD, bd=1, relief="groove", padx=8, pady=6)
        bottom_card.pack(fill=tk.X, padx=10, pady=(4, 8))

        left_frame = tk.Frame(bottom_card, bg=BG_CARD)
        left_frame.pack(side='left')

        self.settings_btn = self._make_btn(left_frame, "Settings", self.open_settings_window, kind="secondary", padx=12, pady=4)
        self.settings_btn.pack(side='left')

        self.reset_esp_btn = self._make_btn(left_frame, "Reset ESP", self.reset_esp, kind="secondary", padx=10, pady=4)
        self.reset_esp_btn.pack(side='left', padx=6)

        center_frame = tk.Frame(bottom_card, bg=BG_CARD)
        center_frame.pack(side='left', expand=True)

        self.connect_btn = self._make_btn(center_frame, "Connect to COM", self.connect_to_com, kind="primary", padx=14, pady=4)
        self.connect_btn.pack(side='left', padx=5)

        self.btn = self._make_btn(center_frame, "START BRIDGE", self.toggle, kind="success", padx=16, pady=4)
        self.btn.pack(side='left', padx=5)

        right_frame = tk.Frame(bottom_card, bg=BG_CARD)
        right_frame.pack(side='right')

        self.wifi_tuning_btn = self._make_btn(
            right_frame,
            "Wi-Fi Tuning Mode: OFF",
            self.toggle_wifi_tuning_mode,
            kind="dark",
            padx=10,
            pady=4,
        )
        self.wifi_tuning_btn.pack(side='right')

    # =========================================================================
    # Wi-Fi Tuning Mode (Generic Low-Latency Adapter & OS Lockdown)
    # =========================================================================

    def _update_wifi_tuning_btn_ui(self):
        """Update the Wi-Fi Tuning Mode button appearance based on current state."""
        if not hasattr(self, 'wifi_tuning_btn') or not self.wifi_tuning_btn:
            return
        if self.wifi_tuning_busy:
            self.wifi_tuning_btn.config(
                text="Wi-Fi Tuning: Working...",
                bg=ACCENT_AMBER,
                activebackground=ACCENT_AMBER_ACTIVE,
                fg="white",
                state='disabled'
            )
        elif self.wifi_tuning_active:
            self.wifi_tuning_btn.config(
                text="Wi-Fi Tuning Mode: ON",
                bg=ACCENT_TEAL,
                activebackground=ACCENT_TEAL_ACTIVE,
                fg="white",
                state='normal'
            )
        else:
            self.wifi_tuning_btn.config(
                text="Wi-Fi Tuning Mode: OFF",
                bg=BTN_DARK_SLATE,
                activebackground="#334155",
                fg="white",
                state='normal'
            )

    def refresh_wifi_tuning_status(self, check_startup_recovery=False):
        """Fast (~15ms) check of current Wi-Fi Tuning Mode status without spawning PowerShell."""
        def _query():
            backup_path = get_wifi_tuning_backup_path()
            is_active = False
            try:
                if os.path.isfile(backup_path):
                    with open(backup_path, "r", encoding="utf-8-sig") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and data.get("Active") is True:
                        is_active = True
            except Exception:
                pass

            if not is_active:
                try:
                    creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                    proc = subprocess.run(
                        ["netsh", "wlan", "show", "settings"],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        creationflags=creation_flags,
                    )
                    out = (proc.stdout or "")
                    if "Auto configuration logic is disabled on interface" in out:
                        is_active = True
                except Exception:
                    pass

            self.wifi_tuning_active = is_active
            self.root.after(0, self._update_wifi_tuning_btn_ui)

            if check_startup_recovery and is_active:
                def _prompt_recovery():
                    self.logger.warning(
                        "[Wi-Fi Tuning] Detected active Wi-Fi Tuning Mode from a previous session.",
                        extra={"category": log_helpers.WARN}
                    )
                    restore = messagebox.askyesno(
                        "Wi-Fi Tuning Mode Recovery",
                        "Wi-Fi Tuning Mode was left ACTIVE from a previous session (or after an unexpected exit).\n\n"
                        "Would you like to restore normal Wi-Fi settings now?"
                    )
                    if restore:
                        self.set_wifi_tuning_mode(False)

                self.root.after(150, _prompt_recovery)

        threading.Thread(target=_query, daemon=True).start()

    def toggle_wifi_tuning_mode(self):
        """Toggle Wi-Fi Tuning Mode regardless of bridge connection state."""
        if self.wifi_tuning_busy:
            return
        self.set_wifi_tuning_mode(not self.wifi_tuning_active)

    def set_wifi_tuning_mode(self, target_enable):
        """Explicitly enable (True) or disable (False) Wi-Fi Tuning Mode."""
        if self.wifi_tuning_busy:
            return
        script_path = get_wifi_tuning_script_path()
        if not script_path:
            messagebox.showerror("Missing Script", "Could not locate wifi_tuning_mode.ps1.")
            return

        action_flag = "-Enable" if target_enable else "-Disable"
        action_label = "Enabling" if target_enable else "Disabling"
        backup_path = get_wifi_tuning_backup_path()

        self.wifi_tuning_busy = True
        self._update_wifi_tuning_btn_ui()

        def _worker():
            self.logger.info(
                f"{action_label} Wi-Fi Tuning Mode ({os.path.basename(script_path)} {action_flag})...",
                extra={"category": log_helpers.SYS}
            )
            final_state_parsed = None
            error_lines = []
            try:
                is_admin = False
                try:
                    is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
                except Exception:
                    is_admin = False

                creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)

                if is_admin:
                    proc = subprocess.Popen(
                        [
                            "powershell.exe",
                            "-NoProfile",
                            "-ExecutionPolicy", "Bypass",
                            "-File", script_path,
                            action_flag,
                            "-BackupFile", backup_path,
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        creationflags=creation_flags,
                    )
                    if proc.stdout:
                        for line in proc.stdout:
                            clean = line.strip()
                            if not clean:
                                continue
                            if clean.startswith("FINAL_STATE:"):
                                final_state_parsed = "ACTIVE" in clean and "INACTIVE" not in clean
                                continue
                            if clean.startswith("[ERROR]"):
                                error_lines.append(clean)
                                self.logger.error(f"[Wi-Fi Tuning] {clean}", extra={"category": log_helpers.ERR})
                            else:
                                self.logger.info(f"[Wi-Fi Tuning] {clean}", extra={"category": log_helpers.SYS})
                    rc = proc.wait()
                else:
                    self.logger.info(
                        "[Wi-Fi Tuning] Requesting Administrator elevation (UAC)...",
                        extra={"category": log_helpers.SYS}
                    )
                    ps_cmd = (
                        f"$p = Start-Process powershell.exe -ArgumentList "
                        f"' -NoProfile -ExecutionPolicy Bypass -File \"{script_path}\" {action_flag} -BackupFile \"{backup_path}\" ' "
                        f"-Verb RunAs -WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode"
                    )
                    res = subprocess.run(
                        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                        capture_output=True,
                        text=True,
                        creationflags=creation_flags,
                    )
                    rc = res.returncode

                if final_state_parsed is not None:
                    self.wifi_tuning_active = final_state_parsed
                elif rc == 0:
                    self.wifi_tuning_active = target_enable

                if rc == 0:
                    state_str = "ACTIVE (Low-Latency Lockdown ON)" if self.wifi_tuning_active else "INACTIVE (Normal Wi-Fi Restored)"
                    self.logger.info(
                        f"Wi-Fi Tuning Mode is now {state_str}.",
                        extra={"category": log_helpers.SYS}
                    )
                else:
                    err_msg = "\n".join(error_lines) if error_lines else f"Script exited with code {rc}."
                    self.logger.error(
                        f"Wi-Fi Tuning Mode {action_label.lower()} failed: {err_msg}",
                        extra={"category": log_helpers.ERR}
                    )
                    self.root.after(0, lambda m=err_msg: messagebox.showwarning("Wi-Fi Tuning Mode", m))
            except Exception as e:
                self.logger.error(f"Failed to toggle Wi-Fi Tuning Mode: {e}", extra={"category": log_helpers.ERR})
            finally:
                self.wifi_tuning_busy = False
                self.root.after(0, self._update_wifi_tuning_btn_ui)
                self.refresh_wifi_tuning_status(check_startup_recovery=False)

        threading.Thread(target=_worker, daemon=True).start()

    # =========================================================================
    # Port helpers
    # =========================================================================

    def get_com_ports(self):
        """Return a list of available COM port names."""
        ports = []
        try:
            for p in serial.tools.list_ports.comports():
                ports.append(p.device)
        except Exception as e:
            self.logger.error(f"Error enumerating COM ports: {e}")
        return ports

    def refresh_ports(self):
        """Refresh the COM port combobox with currently available ports."""
        vals = self.get_com_ports()
        if hasattr(self, 'combobox') and self.combobox is not None:
            self.combobox['values'] = vals
            if vals:
                self.combobox.current(0)
                self.selected_com.set(vals[0])

    def cleanup_virtual_ports(self):
        """Run the com0com cleanup loop in a background thread."""
        def _do_cleanup():
            self.logger.info("Cleaning up virtual COM ports in background...", extra={"category": log_helpers.PORT})
            try:
                result = port_manager.cleanup_virtual_ports()
                if result:
                    self.logger.info("Virtual port cleanup finished successfully.", extra={"category": log_helpers.PORT})
                else:
                    self.logger.warning("Virtual port cleanup reached the 10-attempt limit.", extra={"category": log_helpers.WARN})
            except Exception as e:
                self.logger.error(f"Virtual port cleanup failed: {e}", extra={"category": log_helpers.ERR})
            self.root.after(0, self.refresh_ports)

        threading.Thread(target=_do_cleanup, daemon=True).start()

    def on_port_mode_change(self):
        """Enable/disable the port combobox based on port mode selection."""
        mode = self.port_mode.get()
        if mode == 'existing':
            self.combobox.config(state='readonly')
            if not self.combobox['values']:
                self.refresh_ports()
        else:
            self.combobox.config(state='disabled')

    # =========================================================================
    # Settings window (Pre-built in withdrawn mode for instant <1ms opening)
    # =========================================================================

    def _prebuild_settings_window(self):
        """Construct the Settings window while hidden so clicking 'Settings' is instantaneous."""
        if self.settings_window and tk.Toplevel.winfo_exists(self.settings_window):
            return
        self._create_settings_window(show=False)

    def open_settings_window(self):
        """Open the settings window immediately, or bring it to front if already open."""
        if self.settings_window and tk.Toplevel.winfo_exists(self.settings_window):
            self.update_settings_window()
            self.settings_window.deiconify()
            self.settings_window.lift()
            self.settings_window.focus_force()
            return
        self._create_settings_window(show=True)

    def _create_settings_window(self, show=True):
        """Build the Settings window with unified card styling across both tabs."""
        win = tk.Toplevel(self.root)
        # Withdraw immediately while constructing widgets so Windows GDI does not repaint 75 times
        win.withdraw()
        win.title(f"Settings — Wireless UART Bridge v{APP_VERSION}")
        win.geometry("560x660")
        win.resizable(False, False)
        win.configure(bg=BG_WINDOW)
        win.protocol("WM_DELETE_WINDOW", self.close_settings_window)
        self.settings_window = win

        self.settings_notebook = ttk.Notebook(win)
        self.settings_notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(10, 4))

        tab_com = tk.Frame(self.settings_notebook, bg=BG_WINDOW, padx=8, pady=8)
        tab_esp = tk.Frame(self.settings_notebook, bg=BG_WINDOW, padx=8, pady=8)
        self.settings_notebook.add(tab_com, text="  COM Port & Framing Policy  ")
        self.settings_notebook.add(tab_esp, text="  ESP Wi-Fi & Firmware OTA  ")

        self._build_port_settings(tab_com)
        self._build_policy_settings(tab_com)
        self._build_logging_settings(tab_com)
        self._build_esp_wifi_settings(tab_esp)

        close_frame = tk.Frame(win, bg=BG_WINDOW, padx=10, pady=4)
        close_frame.pack(fill=tk.X, pady=(0, 8))
        close_btn = self._make_btn(close_frame, "Close Settings", self.close_settings_window, kind="primary", padx=14, pady=4)
        close_btn.pack(side='right')

        self.update_settings_window()
        if show:
            win.deiconify()
            win.lift()
            win.focus_force()

    def _build_port_settings(self, parent):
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
            status_row, "Cleanup com0com Ports", self.cleanup_virtual_ports,
            kind="secondary", font=FONT_SMALL, padx=8, pady=2
        )
        cleanup_btn.pack(side='right')

        virtual_row = tk.Frame(port_frame, bg=BG_CARD)
        virtual_row.pack(fill=tk.X, pady=2)
        tk.Radiobutton(
            virtual_row,
            text="Use virtual CNG1 pair (com0com automatic pairing)",
            variable=self.port_mode,
            value='cng',
            font=FONT_UI,
            bg=BG_CARD,
            activebackground=BG_CARD,
            command=self.on_port_mode_change,
        ).pack(side='left', anchor='w')

        existing_row = tk.Frame(port_frame, bg=BG_CARD)
        existing_row.pack(fill=tk.X, pady=(4, 2))
        tk.Radiobutton(
            existing_row,
            text="Use existing physical/virtual COM port:",
            variable=self.port_mode,
            value='existing',
            font=FONT_UI,
            bg=BG_CARD,
            activebackground=BG_CARD,
            command=self.on_port_mode_change,
        ).pack(side='left', anchor='w')

        refresh_btn = self._make_btn(
            existing_row, "Refresh", self.refresh_ports,
            kind="secondary", font=FONT_SMALL, padx=8, pady=1
        )
        refresh_btn.pack(side='right')

        self.combobox = ttk.Combobox(
            existing_row, values=[], textvariable=self.selected_com,
            state='disabled', width=14, font=FONT_UI
        )
        self.combobox.pack(side='right', padx=6)
        self.on_port_mode_change()

    def _build_policy_settings(self, parent):
        policy_frame = self._make_card(parent, "Serial Framing & Baud Rate Policy", padx=10, pady=6)
        policy_frame.pack(fill=tk.X, pady=(0, 8))

        mode_row = tk.Frame(policy_frame, bg=BG_CARD)
        mode_row.pack(fill=tk.X, pady=(0, 6))
        tk.Label(mode_row, text="Policy Mode:", font=FONT_UI_BOLD, bg=BG_CARD, fg=FG_PRIMARY).pack(side='left', padx=(0, 8))
        tk.Radiobutton(
            mode_row, text="Whitelist (Dynamic RFC2217)", variable=self.com_setting_policy,
            value='whitelist', font=FONT_UI, bg=BG_CARD, activebackground=BG_CARD,
            command=self.update_settings_window
        ).pack(side='left', padx=4)
        tk.Radiobutton(
            mode_row, text="Force Fixed Framing", variable=self.com_setting_policy,
            value='force', font=FONT_UI, bg=BG_CARD, activebackground=BG_CARD,
            command=self.update_settings_window
        ).pack(side='left', padx=10)

        # Force mode sub-frame
        self.force_frame = tk.LabelFrame(
            policy_frame, text=" Forced Serial Parameters ", font=FONT_SMALL_BOLD,
            bg=BG_CARD, fg=FG_SECONDARY, padx=8, pady=6
        )

        f_grid = tk.Frame(self.force_frame, bg=BG_CARD)
        f_grid.pack(fill=tk.X)

        tk.Label(f_grid, text="Force Baud:", font=FONT_UI, bg=BG_CARD, width=12, anchor='w').grid(row=0, column=0, pady=3, sticky='w')
        self.force_baud_entry = tk.Entry(f_grid, textvariable=self.force_baud_var, width=14, font=FONT_UI, bg=BG_INPUT)
        self.force_baud_entry.grid(row=0, column=1, padx=6, pady=3, sticky='w')

        tk.Label(f_grid, text="Parity:", font=FONT_UI, bg=BG_CARD, width=10, anchor='w').grid(row=0, column=2, padx=(12, 0), pady=3, sticky='w')
        self.parity_menu = ttk.Combobox(f_grid, values=['None', 'Even', 'Odd'], textvariable=self.com_parity_option, state='readonly', width=12, font=FONT_UI)
        self.parity_menu.grid(row=0, column=3, padx=6, pady=3, sticky='w')

        tk.Label(f_grid, text="Data Bits:", font=FONT_UI, bg=BG_CARD, width=12, anchor='w').grid(row=1, column=0, pady=3, sticky='w')
        self.bytesize_menu = ttk.Combobox(f_grid, values=['5', '6', '7', '8'], textvariable=self.com_bytesize_option, state='readonly', width=12, font=FONT_UI)
        self.bytesize_menu.grid(row=1, column=1, padx=6, pady=3, sticky='w')

        tk.Label(f_grid, text="Stop Bits:", font=FONT_UI, bg=BG_CARD, width=10, anchor='w').grid(row=1, column=2, padx=(12, 0), pady=3, sticky='w')
        self.stopbits_menu = ttk.Combobox(f_grid, values=['1', '2'], textvariable=self.com_stopbits_option, state='readonly', width=12, font=FONT_UI)
        self.stopbits_menu.grid(row=1, column=3, padx=6, pady=3, sticky='w')

        # Whitelist mode sub-frame
        self.whitelist_frame = tk.Frame(policy_frame, bg=BG_CARD)

        wl_top = tk.Frame(self.whitelist_frame, bg=BG_CARD)
        wl_top.pack(fill=tk.X, pady=2)

        parity_wl = tk.LabelFrame(wl_top, text=" Allowed Parity ", font=FONT_SMALL_BOLD, bg=BG_CARD, fg=FG_SECONDARY, padx=6, pady=3)
        parity_wl.pack(side='left', fill=tk.X, expand=True, padx=(0, 4))
        for option in ['None', 'Even', 'Odd']:
            tk.Checkbutton(
                parity_wl, text=option, variable=self.whitelist_parity_vars[option],
                font=FONT_SMALL, bg=BG_CARD, activebackground=BG_CARD, command=self.update_settings_window
            ).pack(side='left', padx=3)

        stops_wl = tk.LabelFrame(wl_top, text=" Allowed Stop Bits ", font=FONT_SMALL_BOLD, bg=BG_CARD, fg=FG_SECONDARY, padx=6, pady=3)
        stops_wl.pack(side='left', fill=tk.X, expand=True, padx=(4, 0))
        for value in ['1', '2']:
            tk.Checkbutton(
                stops_wl, text=value, variable=self.whitelist_stopbits_vars[value],
                font=FONT_SMALL, bg=BG_CARD, activebackground=BG_CARD, command=self.update_settings_window
            ).pack(side='left', padx=4)

        bytesize_wl = tk.LabelFrame(self.whitelist_frame, text=" Allowed Data Bits (Bytesize) ", font=FONT_SMALL_BOLD, bg=BG_CARD, fg=FG_SECONDARY, padx=6, pady=3)
        bytesize_wl.pack(fill=tk.X, pady=4)
        for value in ['5', '6', '7', '8']:
            tk.Checkbutton(
                bytesize_wl, text=f"{value}-bit", variable=self.whitelist_bytesize_vars[value],
                font=FONT_SMALL, bg=BG_CARD, activebackground=BG_CARD, command=self.update_settings_window
            ).pack(side='left', padx=8)

        baud_frame = tk.LabelFrame(self.whitelist_frame, text=" Allowed Baud Rate Range & Default ", font=FONT_SMALL_BOLD, bg=BG_CARD, fg=FG_SECONDARY, padx=8, pady=5)
        baud_frame.pack(fill=tk.X, pady=(2, 0))
        tk.Label(baud_frame, text="Min Baud:", font=FONT_SMALL, bg=BG_CARD).pack(side='left')
        self.baud_min_entry = tk.Entry(baud_frame, textvariable=self.baud_min_var, width=8, font=FONT_UI, bg=BG_INPUT)
        self.baud_min_entry.pack(side='left', padx=(4, 8))
        tk.Label(baud_frame, text="Max Baud:", font=FONT_SMALL, bg=BG_CARD).pack(side='left')
        self.baud_max_entry = tk.Entry(baud_frame, textvariable=self.baud_max_var, width=8, font=FONT_UI, bg=BG_INPUT)
        self.baud_max_entry.pack(side='left', padx=(4, 12))
        tk.Label(baud_frame, text="Default:", font=FONT_SMALL, bg=BG_CARD).pack(side='left')
        self.whitelist_default_baud_entry = tk.Entry(baud_frame, textvariable=self.whitelist_default_baud_var, width=8, font=FONT_UI, bg=BG_INPUT)
        self.whitelist_default_baud_entry.pack(side='left', padx=(4, 0))

    def _build_logging_settings(self, parent):
        log_frame = self._make_card(parent, "Diagnostic File Logging", padx=10, pady=6)
        log_frame.pack(fill=tk.X, pady=(0, 4))

        row1 = tk.Frame(log_frame, bg=BG_CARD)
        row1.pack(fill=tk.X, pady=2)
        tk.Checkbutton(
            row1, text="Enable continuous session logging to disk",
            variable=self.file_logging_var, font=FONT_UI, bg=BG_CARD, activebackground=BG_CARD,
            command=self.toggle_file_logging
        ).pack(side='left')

        browse_btn = self._make_btn(
            row1, "Choose Log File...", self.browse_log_file,
            kind="secondary", font=FONT_SMALL, padx=8, pady=2
        )
        browse_btn.pack(side='right')

        row2 = tk.Frame(log_frame, bg=BG_CARD)
        row2.pack(fill=tk.X, pady=(2, 0))
        tk.Label(row2, text="Active File:", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left')
        self.log_file_label = tk.Label(
            row2, text=self.log_file_path or "No file selected",
            font=FONT_SMALL_BOLD, fg=FG_ACCENT, bg=BG_CARD, anchor='w'
        )
        self.log_file_label.pack(side='left', padx=6, fill=tk.X, expand=True)

    def _build_esp_wifi_settings(self, parent):
        # 1. Target Host & Discovery
        host_frame = self._make_card(parent, "ESP Address & Discovery", padx=8, pady=5)
        host_frame.pack(fill=tk.X, pady=(0, 6))

        h_row = tk.Frame(host_frame, bg=BG_CARD)
        h_row.pack(fill=tk.X, pady=2)
        tk.Label(h_row, text="Target IP / Host:", font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.esp_host_entry = tk.Entry(h_row, textvariable=self.esp_host_var, width=16, font=FONT_MONO_BOLD, bg=BG_INPUT)
        self.esp_host_entry.pack(side='left', padx=6)

        read_btn = self._make_btn(h_row, "Query ESP", self.query_esp_settings, kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=2)
        read_btn.pack(side='right', padx=2)

        discover_btn = self._make_btn(h_row, "Discover ESP", self.discover_esp_bridge, kind="primary", font=FONT_SMALL_BOLD, padx=8, pady=2)
        discover_btn.pack(side='right', padx=4)

        h_row2 = tk.Frame(host_frame, bg=BG_CARD)
        h_row2.pack(fill=tk.X, pady=(2, 0))
        tk.Checkbutton(
            h_row2, text="Auto-discover ESP IP on Start & Reconnect",
            variable=self.esp_auto_discover_var, font=FONT_SMALL, bg=BG_CARD, activebackground=BG_CARD
        ).pack(side='left')

        # 2. Operating Mode
        mode_frame = self._make_card(parent, "Wi-Fi Operating Mode", padx=8, pady=5)
        mode_frame.pack(fill=tk.X, pady=(0, 6))

        m_row = tk.Frame(mode_frame, bg=BG_CARD)
        m_row.pack(fill=tk.X, pady=2)
        tk.Radiobutton(
            m_row, text="SoftAP (ESP Creates Hotspot)", variable=self.esp_wifi_mode_var,
            value='AP', font=FONT_UI, bg=BG_CARD, activebackground=BG_CARD, command=self.on_esp_mode_change
        ).pack(side='left', padx=4)
        tk.Radiobutton(
            m_row, text="Station (ESP Joins Router/Hotspot)", variable=self.esp_wifi_mode_var,
            value='STA', font=FONT_UI, bg=BG_CARD, activebackground=BG_CARD, command=self.on_esp_mode_change
        ).pack(side='left', padx=10)

        # 2a. SoftAP settings sub-frame
        self.ap_frame = tk.LabelFrame(
            mode_frame, text=" SoftAP Hotspot Parameters ", font=FONT_SMALL_BOLD,
            bg=BG_CARD, fg=FG_SECONDARY, padx=6, pady=4
        )
        self.ap_frame.pack(fill=tk.X, pady=4)

        ap_row1 = tk.Frame(self.ap_frame, bg=BG_CARD, pady=2)
        ap_row1.pack(fill=tk.X)
        tk.Label(ap_row1, text="SSID:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(ap_row1, textvariable=self.esp_ap_ssid_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)

        ap_row2 = tk.Frame(self.ap_frame, bg=BG_CARD, pady=2)
        ap_row2.pack(fill=tk.X)
        tk.Label(ap_row2, text="Password:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(ap_row2, textvariable=self.esp_ap_pass_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)

        ap_row3 = tk.Frame(self.ap_frame, bg=BG_CARD, pady=2)
        ap_row3.pack(fill=tk.X)
        tk.Label(ap_row3, text="RF Channel:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.ap_channel_combo = ttk.Combobox(
            ap_row3,
            values=[str(ch) for ch in range(1, 14)],
            textvariable=self.esp_ap_channel_var,
            width=24,
            state='readonly',
            font=FONT_UI,
        )
        self.ap_channel_combo.pack(side='left', padx=4)

        # 2b. STA settings sub-frame
        self.sta_frame = tk.LabelFrame(
            mode_frame, text=" Station (STA) Parameters ", font=FONT_SMALL_BOLD,
            bg=BG_CARD, fg=FG_SECONDARY, padx=6, pady=4
        )

        sta_row1 = tk.Frame(self.sta_frame, bg=BG_CARD, pady=2)
        sta_row1.pack(fill=tk.X)
        tk.Label(sta_row1, text="Router SSID:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        self.sta_ssid_combo = ttk.Combobox(sta_row1, textvariable=self.esp_sta_ssid_var, width=36, font=FONT_UI)
        self.sta_ssid_combo.pack(side='left', padx=4)
        self.sta_ssid_combo.bind('<<ComboboxSelected>>', self._on_sta_ssid_selected)

        # Note: Avoid non-BMP emoji (U+1F50D) so Tcl/Tk on Windows does not freeze scanning system fonts
        self.scan_wifi_btn = self._make_btn(
            sta_row1, "Scan Networks", self.scan_wifi_networks,
            kind="primary", font=FONT_SMALL_BOLD, padx=8, pady=2
        )
        self.scan_wifi_btn.pack(side='right', padx=2)

        sta_row2 = tk.Frame(self.sta_frame, bg=BG_CARD, pady=2)
        sta_row2.pack(fill=tk.X)
        tk.Label(sta_row2, text="Password:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(sta_row2, textvariable=self.esp_sta_pass_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)

        sta_row3 = tk.Frame(self.sta_frame, bg=BG_CARD, pady=2)
        sta_row3.pack(fill=tk.X)
        tk.Label(sta_row3, text="Static IP:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        tk.Entry(sta_row3, textvariable=self.esp_sta_ip_var, width=26, font=FONT_UI, bg=BG_INPUT).pack(side='left', padx=4)
        tk.Label(sta_row3, text="(use DHCP or IP)", font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD).pack(side='left', padx=4)

        sta_note = tk.Label(
            self.sta_frame,
            text="* Fail-safe: ESP falls back to SoftAP (ESP-01S_Bridge) if router is unreachable for 20s.",
            font=FONT_SMALL_ITALIC, fg=FG_ACCENT, bg=BG_CARD
        )
        sta_note.pack(anchor='w', pady=(2, 2))

        # 3. PHY & RF Power Settings
        phy_frame = self._make_card(parent, "PHY Mode & RF Power", padx=8, pady=5)
        phy_frame.pack(fill=tk.X, pady=(0, 6))

        p_row1 = tk.Frame(phy_frame, bg=BG_CARD, pady=2)
        p_row1.pack(fill=tk.X)
        tk.Label(p_row1, text="PHY Mode:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        phy_combo = ttk.Combobox(p_row1, values=[
            '11N (802.11n - Lowest Latency)',
            '11G (802.11g - 54 Mbps)',
            '11B (802.11b - Long Range)'
        ], textvariable=self.esp_phy_mode_var, width=32, state='readonly', font=FONT_UI)
        phy_combo.pack(side='left', padx=4)

        p_row2 = tk.Frame(phy_frame, bg=BG_CARD, pady=2)
        p_row2.pack(fill=tk.X)
        tk.Label(p_row2, text="RF TX Power:", width=12, anchor='w', font=FONT_UI, bg=BG_CARD).pack(side='left')
        pwr_combo = ttk.Combobox(p_row2, values=[
            '20.5 dBm (Max SNR - 82)',
            '17.0 dBm (High - 68)',
            '13.0 dBm (Medium - 52)',
            '10.0 dBm (Low - 40)'
        ], textvariable=self.esp_tx_power_var, width=32, state='readonly', font=FONT_UI)
        pwr_combo.pack(side='left', padx=4)

        btn_row = tk.Frame(phy_frame, bg=BG_CARD, pady=4)
        btn_row.pack(fill=tk.X, pady=(4, 0))
        apply_btn = self._make_btn(
            btn_row, "Apply to ESP & Reboot", self.apply_esp_settings,
            kind="primary", font=FONT_UI_BOLD, padx=12, pady=3
        )
        apply_btn.pack(side='left')

        reset_btn = self._make_btn(
            btn_row, "Factory Reset ESP", self.factory_reset_esp,
            kind="danger", font=FONT_SMALL_BOLD, padx=10, pady=3
        )
        reset_btn.pack(side='right')

        # 4. Over-The-Air (OTA) Firmware Flashing
        ota_frame = self._make_card(parent, "Wireless Firmware Update (OTA)", padx=8, pady=5)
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
            ota_row2, textvariable=self.ota_status_var,
            font=FONT_SMALL, fg=FG_SECONDARY, bg=BG_CARD, width=18, anchor='e'
        )
        self.ota_status_lbl.pack(side='right', padx=(0, 2))

        ota_row3 = tk.Frame(ota_frame, bg=BG_CARD, pady=2)
        ota_row3.pack(fill=tk.X, pady=(2, 2))
        self.ota_flash_btn = self._make_btn(
            ota_row3, "Upload Firmware Over-The-Air (OTA)", self.start_ota_upload,
            kind="primary", font=FONT_UI_BOLD, padx=12, pady=3
        )
        self.ota_flash_btn.pack(fill=tk.X)

        self.on_esp_mode_change()

    def _get_ota_display_name(self):
        if self.ota_is_embedded_var.get():
            emb = get_embedded_firmware_path()
            if emb and os.path.exists(emb):
                size_kb = os.path.getsize(emb) // 1024
                return f"Embedded v{APP_VERSION} ({size_kb} KB)"
            return f"Embedded v{APP_VERSION}"
        custom_path = self.ota_firmware_path_var.get()
        if custom_path:
            return os.path.basename(custom_path)
        return "No file selected"

    def select_ota_file(self):
        file_path = filedialog.askopenfilename(
            title="Select ESP Firmware Binary",
            filetypes=[("ESP Firmware Binary", "*.bin"), ("All Files", "*.*")]
        )
        if file_path:
            self.ota_firmware_path_var.set(file_path)
            self.ota_is_embedded_var.set(False)
            if hasattr(self, 'ota_file_label'):
                self.ota_file_label.config(text=self._get_ota_display_name(), fg=FG_PRIMARY)
            self.logger.info(f"Selected custom OTA firmware: {file_path}", extra={"category": log_helpers.SYS})

    def reset_ota_to_embedded(self):
        self.ota_is_embedded_var.set(True)
        self.ota_firmware_path_var.set("")
        if hasattr(self, 'ota_file_label'):
            self.ota_file_label.config(text=self._get_ota_display_name(), fg=FG_ACCENT)
        self.logger.info("Reset OTA firmware to embedded default.", extra={"category": log_helpers.SYS})

    def start_ota_upload(self):
        host = self.esp_host_var.get().strip() or '192.168.4.1'

        if self.ota_is_embedded_var.get():
            fw_path = get_embedded_firmware_path()
            if not fw_path or not os.path.isfile(fw_path):
                messagebox.showerror("OTA Error", "Embedded firmware.bin not found!")
                return
        else:
            fw_path = self.ota_firmware_path_var.get()
            if not fw_path or not os.path.isfile(fw_path):
                messagebox.showerror("OTA Error", "Please select a valid .bin firmware file!")
                return

        fw_size_kb = os.path.getsize(fw_path) // 1024
        source_name = "embedded firmware" if self.ota_is_embedded_var.get() else os.path.basename(fw_path)

        if not messagebox.askyesno(
            "Confirm OTA Firmware Update",
            f"Flash ESP at {host} with {source_name} ({fw_size_kb} KB) over Wi-Fi?\n\n"
            "• Active serial traffic will be paused during flashing.\n"
            "• EEPROM settings will be erased to clean defaults to avoid corruption.\n"
            "• ESP will automatically reboot when complete."
        ):
            return

        if self.engine:
            self.logger.info("Stopping active serial bridge to dedicate Port 24 to OTA...", extra={"category": log_helpers.SYS})
            self._stop_bridge()

        self.ota_flash_btn.config(state='disabled')
        if hasattr(self, 'ota_select_btn'):
            self.ota_select_btn.config(state='disabled')
        if hasattr(self, 'ota_reset_btn'):
            self.ota_reset_btn.config(state='disabled')
        self.ota_progress['value'] = 0
        self.ota_status_var.set("Connecting...")

        def _progress_cb(sent, total):
            pct = int((sent / total) * 100)
            def _update():
                self.ota_progress['value'] = pct
                self.ota_status_var.set(f"{pct}% ({sent // 1024}/{total // 1024} KB)")
            self.root.after(0, _update)

        def _do_ota():
            self.logger.info(f"Starting wireless OTA flash to {host}:24 ({source_name}, {fw_size_kb} KB)...",
                             extra={"category": log_helpers.SYS})
            success, msg = ota_upload_firmware(host, fw_path, progress_callback=_progress_cb)

            def _done():
                self.ota_flash_btn.config(state='normal')
                if hasattr(self, 'ota_select_btn'):
                    self.ota_select_btn.config(state='normal')
                if hasattr(self, 'ota_reset_btn'):
                    self.ota_reset_btn.config(state='normal')

                if success:
                    self.ota_progress['value'] = 100
                    self.ota_status_var.set("Complete! Bridge auto-starting...")
                    self.logger.info(f"OTA SUCCESS: {msg} (EEPROM wiped to defaults)", extra={"category": log_helpers.SYS})
                    self.logger.info("Firmware update complete. Auto-starting bridge in 2 seconds...", extra={"category": log_helpers.SYS})
                    self._auto_restart_bridge_after_ota(host)
                else:
                    self.ota_status_var.set("Failed")
                    self.logger.error(f"OTA FAILED: {msg}", extra={"category": log_helpers.ERR})
                    messagebox.showerror("OTA Failed", f"Firmware upload failed:\n\n{msg}")

            self.root.after(0, _done)

        threading.Thread(target=_do_ota, daemon=True).start()

    def _auto_restart_bridge_after_ota(self, host=None):
        def _wait_and_start():
            self.logger.info("Waiting 2.0s for ESP reboot...", extra={"category": log_helpers.SYS})
            time.sleep(2.0)

            def _do_start():
                if not self.engine:
                    if not self.mapped_port:
                        if self.port_mode.get() == 'cng':
                            try:
                                n, port, created = port_manager.ensure_cng_port()
                                if n and port:
                                    self.pair_id = n
                                    self.mapped_port = r'\\.\CNG1'
                                    self.created_cng = created
                                    self.use_com0com = True
                                    self.connected_to_com = True
                                    self.connect_btn.config(text="Disconnect COM", bg=ACCENT_AMBER, activebackground=ACCENT_AMBER_ACTIVE)
                                    self.port_info.config(text=f"Port: {port} ⇄ CNG1 (Ready — Start bridge to use)")
                                    self.logger.info(f"System Ready. CNCB{n} mapped to {port}", extra={"category": log_helpers.PORT})
                                    self.update_settings_window()
                            except Exception as e:
                                self.logger.error(f"Auto-connect CNG1 error: {e}", extra={"category": log_helpers.ERR})
                    if self.mapped_port:
                        self.logger.info("Auto-starting bridge now...", extra={"category": log_helpers.SYS})
                        self._start_bridge()
                    else:
                        self.logger.warning("Could not auto-start bridge: No COM port selected/connected.", extra={"category": log_helpers.WARN})

            self.root.after(0, _do_start)

        threading.Thread(target=_wait_and_start, daemon=True).start()

    def on_esp_mode_change(self):
        if not hasattr(self, 'ap_frame') or not hasattr(self, 'sta_frame'):
            return
        mode = self.esp_wifi_mode_var.get()
        if mode == 'STA':
            self.ap_frame.pack_forget()
            self.sta_frame.pack(fill=tk.X, pady=4)
        else:
            self.sta_frame.pack_forget()
            self.ap_frame.pack(fill=tk.X, pady=4)

    def _on_sta_ssid_selected(self, event=None):
        val = self.esp_sta_ssid_var.get()
        if hasattr(self, '_scanned_ssids_map') and val in self._scanned_ssids_map:
            self.esp_sta_ssid_var.set(self._scanned_ssids_map[val])
        elif "  (" in val:
            raw_ssid = val.split("  (")[0].strip()
            self.esp_sta_ssid_var.set(raw_ssid)

    def scan_wifi_networks(self):
        host = self.esp_host_var.get().strip() or '192.168.4.1'

        if hasattr(self, 'scan_wifi_btn') and self.scan_wifi_btn.winfo_exists():
            self.scan_wifi_btn.config(state='disabled', text="Scanning...")

        def _do_scan():
            self.logger.info(f"Scanning 2.4GHz Wi-Fi networks via ESP ({host}:24)...",
                             extra={"category": log_helpers.SYS})
            try:
                if self.engine and self.engine.is_connected():
                    networks = self.engine.scan_networks(timeout=8.0)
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

                self.sta_ssid_combo['values'] = display_list
                self.logger.info(f"Discovered {len(display_list)} 2.4GHz Wi-Fi networks. Select from Router SSID dropdown.",
                                 extra={"category": log_helpers.SYS})

            self.root.after(0, _update_ui)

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
                ver = bridges[0].get('ver', '5.0')
                self.logger.info(
                    f"Discovered ESP Bridge v{ver} at {found_ip} (MAC: {mac}, Mode: {mode}, PHY: {phy})",
                    extra={"category": log_helpers.SYS}
                )
                if found_ip:
                    self.root.after(0, lambda ip=found_ip: self.esp_host_var.set(ip))
            else:
                self.logger.warning("No ESP bridge responded to UDP discovery broadcast", extra={"category": log_helpers.WARN})

        threading.Thread(target=_do_discover, daemon=True).start()

    def query_esp_settings(self):
        def _do_query():
            host = self.esp_host_var.get().strip() or '192.168.4.1'
            self.logger.info(f"Querying ESP system & configuration from {host}:24...", extra={"category": log_helpers.SYS})

            def _send_cmd(cmd, expect_prefix=None):
                if self.engine and self.engine.is_connected():
                    return self.engine.send_control_command(cmd, expect_prefix=expect_prefix, timeout=3.0)
                else:
                    return send_esp_control_command(host, cmd, timeout=3.0)

            try:
                reply = _send_cmd("QUERY", expect_prefix=("+STATUS", "+QUERY"))
            except Exception as e:
                reply = f"ERR {e}"

            if reply and reply.startswith(("+STATUS:", "+QUERY:")):
                report, cfg = format_esp_status_report(reply, app_version=APP_VERSION, default_ip=host)
                self._handle_esp_status(cfg)
                self.logger.info(report, extra={"category": log_helpers.SYS})
            else:
                self.logger.error(f"Failed to query ESP configuration: {reply}", extra={"category": log_helpers.ERR})

        threading.Thread(target=_do_query, daemon=True).start()

    def _handle_esp_status(self, cfg):
        def _update_ui():
            esp_ver = cfg.get('VER', 'Unknown')
            self.esp_firmware_ver_var.set(esp_ver)
            mode = cfg.get('MODE', 'AP').upper()
            is_fallback = (cfg.get('FALLBACK') == '1' or mode == 'FALLBACK_AP')
            if is_fallback:
                self.esp_wifi_mode_var.set('STA')
                self.logger.warning("ESP is currently running in SoftAP Fallback mode (router connection timed out).",
                                    extra={"category": log_helpers.WARN})
            elif mode in ('AP', 'STA'):
                self.esp_wifi_mode_var.set(mode)

            phy = cfg.get('PHY', '11N').upper()
            for val in ['11N (802.11n - Lowest Latency)', '11G (802.11g - 54 Mbps)', '11B (802.11b - Long Range)']:
                if phy in val:
                    self.esp_phy_mode_var.set(val)
                    break

            power = cfg.get('POWER', '82')
            for val in ['20.5 dBm (Max SNR - 82)', '17.0 dBm (High - 68)', '13.0 dBm (Medium - 52)', '10.0 dBm (Low - 40)']:
                if power in val:
                    self.esp_tx_power_var.set(val)
                    break

            ch = cfg.get('AP_CH') or cfg.get('CH')
            if ch:
                self.esp_ap_channel_var.set(ch)
            if 'AP_SSID' in cfg:
                self.esp_ap_ssid_var.set(cfg['AP_SSID'])
            if 'AP_PASS' in cfg:
                self.esp_ap_pass_var.set(cfg['AP_PASS'])
            if 'STA_SSID' in cfg:
                self.esp_sta_ssid_var.set(cfg['STA_SSID'])
            if 'STA_PASS' in cfg:
                self.esp_sta_pass_var.set(cfg['STA_PASS'])
            if 'STA_IP' in cfg:
                self.esp_sta_ip_var.set(cfg['STA_IP'])
            if 'IP' in cfg and cfg['IP']:
                self.esp_host_var.set(cfg['IP'])
            self.on_esp_mode_change()

        self.root.after(0, _update_ui)

    def apply_esp_settings(self):
        def _do_apply():
            host = self.esp_host_var.get().strip() or '192.168.4.1'
            self.logger.info(f"Applying settings to ESP ({host}:24)...", extra={"category": log_helpers.SYS})

            def _send_cmd(cmd, expect_prefix="OK"):
                try:
                    if self.engine and self.engine.is_connected():
                        return self.engine.send_control_command(cmd, expect_prefix=expect_prefix, timeout=3.0)
                    else:
                        return send_esp_control_command(host, cmd, timeout=3.0)
                except Exception as e:
                    return f"ERR {e}"

            phy_raw = self.esp_phy_mode_var.get()
            phy_code = '11N'
            if '11B' in phy_raw:
                phy_code = '11B'
            elif '11G' in phy_raw:
                phy_code = '11G'

            pwr_raw = self.esp_tx_power_var.get()
            pwr_val = '82'
            for token in pwr_raw.replace('(', ' ').replace(')', ' ').split():
                if token.isdigit():
                    pwr_val = token
                    break

            phy_cmd = f"SET_PHY {phy_code} {pwr_val}"
            res1 = _send_cmd(phy_cmd)
            self.logger.info(f"Set PHY: {res1}", extra={"category": log_helpers.SYS})

            mode = self.esp_wifi_mode_var.get()
            if mode == 'STA':
                ssid = self.esp_sta_ssid_var.get().strip()
                password = self.esp_sta_pass_var.get().strip() or 'NONE'
                ip_val = self.esp_sta_ip_var.get().strip() or 'DHCP'
                if not ssid:
                    self.logger.error("STA SSID cannot be empty!", extra={"category": log_helpers.ERR})
                    return
                if hasattr(self, '_scanned_ssids_map') and ssid in self._scanned_ssids_map:
                    ssid = self._scanned_ssids_map[ssid]
                elif "  (" in ssid:
                    ssid = ssid.split("  (")[0].strip()

                ssid_clean = ssid.replace('"', '')
                pass_clean = password.replace('"', '')
                sta_cmd = f'SET_STA_CFG "{ssid_clean}" "{pass_clean}" "{ip_val}"'
                res2 = _send_cmd(sta_cmd)
                self.logger.info(f"Set STA Config: {res2}", extra={"category": log_helpers.SYS})

                res3 = _send_cmd("SET_WIFI_MODE STA")
                self.logger.info(f"Set Wi-Fi Mode STA: {res3}", extra={"category": log_helpers.SYS})
            else:
                ssid = self.esp_ap_ssid_var.get().strip() or 'ESP-01S_Bridge'
                password = self.esp_ap_pass_var.get().strip() or 'NONE'
                if password != 'NONE' and 0 < len(password) < 8:
                    self.logger.error("SoftAP WPA2 password must be at least 8 characters (or empty/NONE for open network)!",
                                      extra={"category": log_helpers.ERR})
                    return
                ch = self.esp_ap_channel_var.get().strip() or '11'
                ssid_clean = ssid.replace('"', '')
                pass_clean = password.replace('"', '')
                ap_cmd = f'SET_AP_CFG "{ssid_clean}" "{pass_clean}" {ch}'
                res2 = _send_cmd(ap_cmd)
                self.logger.info(f"Set SoftAP Config: {res2}", extra={"category": log_helpers.SYS})

                res3 = _send_cmd("SET_WIFI_MODE AP")
                self.logger.info(f"Set Wi-Fi Mode AP: {res3}", extra={"category": log_helpers.SYS})

            res4 = _send_cmd("SAVE_CONFIG")
            self.logger.info(f"Save Config: {res4}", extra={"category": log_helpers.SYS})

            res5 = _send_cmd("RESTART")
            self.logger.info(f"Restarting ESP: {res5}", extra={"category": log_helpers.SYS})
            self.logger.info("ESP is rebooting. If switching to STA mode, ensure your PC joins the same Wi-Fi router.", extra={"category": log_helpers.SYS})

        threading.Thread(target=_do_apply, daemon=True).start()

    def factory_reset_esp(self):
        if not messagebox.askyesno("Factory Reset", "Are you sure you want to restore the ESP to factory default settings?"):
            return

        def _do_reset():
            host = self.esp_host_var.get().strip() or '192.168.4.1'
            self.logger.info(f"Sending FACTORY_RESET to ESP ({host}:24)...", extra={"category": log_helpers.SYS})
            try:
                if self.engine and self.engine.is_connected():
                    res = self.engine.send_control_command("FACTORY_RESET", expect_prefix="OK")
                else:
                    res = send_esp_control_command(host, "FACTORY_RESET")
            except Exception as e:
                res = f"ERR {e}"
            self.logger.info(f"Factory Reset response: {res}", extra={"category": log_helpers.SYS})

        threading.Thread(target=_do_reset, daemon=True).start()

    def close_settings_window(self):
        if self.settings_window:
            try:
                if tk.Toplevel.winfo_exists(self.settings_window):
                    self.settings_window.withdraw()
            except Exception:
                self.settings_window = None

    def update_settings_window(self):
        if not self.settings_window or not tk.Toplevel.winfo_exists(self.settings_window):
            return

        try:
            if hasattr(self, 'port_status_label'):
                if self.connected_to_com and self.mapped_port:
                    self.port_status_label.config(text=f"Connected: {self.mapped_port}", fg=ACCENT_GREEN)
                else:
                    self.port_status_label.config(text="Current port: Not connected", fg=FG_ACCENT)
            if hasattr(self, 'log_file_label'):
                self.log_file_label.config(text=self.log_file_path or "No file selected")
            if hasattr(self, 'parity_menu'):
                self.parity_menu.set(self.com_parity_option.get())
            if hasattr(self, 'bytesize_menu'):
                self.bytesize_menu.set(self.com_bytesize_option.get())
            if hasattr(self, 'stopbits_menu'):
                self.stopbits_menu.set(self.com_stopbits_option.get())

            if hasattr(self, 'force_baud_entry'):
                val = self.force_baud_var.get() or '9600'
                self.force_baud_entry.delete(0, tk.END)
                self.force_baud_entry.insert(0, val)
            if hasattr(self, 'baud_min_entry'):
                val = self.baud_min_var.get() or '1200'
                self.baud_min_entry.delete(0, tk.END)
                self.baud_min_entry.insert(0, val)
            if hasattr(self, 'baud_max_entry'):
                val = self.baud_max_var.get() or '115200'
                self.baud_max_entry.delete(0, tk.END)
                self.baud_max_entry.insert(0, val)
            if hasattr(self, 'whitelist_default_baud_entry'):
                val = self.whitelist_default_baud_var.get() or '9600'
                self.whitelist_default_baud_entry.delete(0, tk.END)
                self.whitelist_default_baud_entry.insert(0, val)

            policy_mode = self.com_setting_policy.get()
            if hasattr(self, 'force_frame') and hasattr(self, 'whitelist_frame'):
                if policy_mode == 'force':
                    self.whitelist_frame.pack_forget()
                    self.force_frame.pack(fill=tk.X, pady=2)
                else:
                    self.force_frame.pack_forget()
                    self.whitelist_frame.pack(fill=tk.X, pady=2)

            if hasattr(self, 'ap_frame') and hasattr(self, 'sta_frame'):
                self.on_esp_mode_change()

            self._sync_live_engine_settings()
        except tk.TclError:
            pass

    def _sync_live_engine_settings(self):
        if not self.engine or not hasattr(self.engine, 'update_settings'):
            return
        policy = self.com_setting_policy.get()
        force_settings = {
            'baud': self._get_baud_force(),
            'parity': self._get_parity_code(),
            'bytesize': self._get_bytesize_code(),
            'stopbits': self._get_stopbits_code(),
        }
        whitelist_settings = {
            'baud_range': self._get_baud_range(),
            'default_baud': self._get_whitelist_default_baud(),
            'parity': self._get_whitelist_parity(),
            'bytesize': self._get_whitelist_bytesize(),
            'stopbits': self._get_whitelist_stopbits(),
        }
        try:
            self.engine.update_settings(
                com_setting_policy=policy,
                force_settings=force_settings,
                whitelist_settings=whitelist_settings,
                parity_policy=self._get_parity_code(),
                bytesize_policy=self._get_bytesize_code(),
                stopbits_policy=self._get_stopbits_code(),
                baud_range=self._get_baud_range(),
            )
        except Exception as e:
            self.logger.debug(f"Live engine settings sync error: {e}")

    # =========================================================================
    # Logging & Telemetry Queue Processing
    # =========================================================================

    def browse_log_file(self):
        path = filedialog.asksaveasfilename(defaultextension='.log', filetypes=[('Log files', '*.log'), ('All files', '*.*')])
        if path:
            self.log_file_path = path
            self.logger.info(f"Log file set to: {path}")
            if hasattr(self, 'log_file_label'):
                self.log_file_label.config(text=self.log_file_path)
            self.update_settings_window()

    def toggle_file_logging(self):
        enabled = self.file_logging_var.get()
        if enabled and self.log_file_path:
            if not self.file_handler:
                fh = logging.FileHandler(self.log_file_path, mode='a', encoding='utf-8')
                fh.setFormatter(log_helpers.CategoryFormatter('%(message)s'))
                self.logger.addHandler(fh)
                self.file_handler = fh
                self.logger.info(f"File logging enabled: {self.log_file_path}", extra={"category": log_helpers.SYS})
        elif enabled and not self.log_file_path:
            messagebox.showwarning("Log file", "Please choose a log file path before enabling file logging.")
            self.file_logging_var.set(False)
        else:
            if self.file_handler:
                try:
                    self.logger.removeHandler(self.file_handler)
                    self.file_handler.close()
                except Exception:
                    pass
                self.file_handler = None
            self.logger.info("File logging disabled", extra={"category": log_helpers.SYS})

    def clear_sys_log(self):
        try:
            if hasattr(self, 'sys_log_area') and tk.Text.winfo_exists(self.sys_log_area):
                self.sys_log_area.config(state='normal')
                self.sys_log_area.delete('1.0', tk.END)
                self.sys_log_area.config(state='disabled')
        except Exception:
            pass

    def clear_data_log(self):
        try:
            if hasattr(self, 'data_log_area') and tk.Text.winfo_exists(self.data_log_area):
                self.data_log_area.config(state='normal')
                self.data_log_area.delete('1.0', tk.END)
                self.data_log_area.config(state='disabled')
        except Exception:
            pass

    def _on_engine_telemetry(self, tel: dict):
        """Thread-safe callback storing the latest ULL-RUDP telemetry snapshot."""
        self._latest_telemetry = tel

    def process_log_queue(self):
        """Drain the log queue and update telemetry & log panes on the main UI thread."""
        try:
            sys_chunks = []
            data_chunks = []
            while True:
                try:
                    item = self.log_queue.get_nowait()
                except queue.Empty:
                    break

                if isinstance(item, dict):
                    msg = item.get('msg', '')
                    category = item.get('category')
                    if category in (log_helpers.COM2ESP, log_helpers.ESP2COM):
                        data_chunks.append(msg)
                    else:
                        sys_chunks.append(msg)
                else:
                    sys_chunks.append(str(item))

            if sys_chunks and hasattr(self, 'sys_log_area') and tk.Text.winfo_exists(self.sys_log_area):
                combined_sys = "".join(sys_chunks)
                self.sys_log_area.config(state='normal')
                self.sys_log_area.insert(tk.END, combined_sys)
                try:
                    line_count = int(float(self.sys_log_area.index('end-1c')))
                    if line_count > 5000:
                        self.sys_log_area.delete('1.0', f'{line_count - 4000}.0')
                except Exception:
                    pass
                if getattr(self, 'sys_autoscroll_var', None) is None or self.sys_autoscroll_var.get():
                    self.sys_log_area.see(tk.END)
                self.sys_log_area.config(state='disabled')

            if data_chunks and hasattr(self, 'data_log_area') and tk.Text.winfo_exists(self.data_log_area):
                if len(data_chunks) > 40:
                    data_chunks = data_chunks[-40:]
                combined_data = "".join(data_chunks)
                self.data_log_area.config(state='normal')
                self.data_log_area.insert(tk.END, combined_data)
                try:
                    line_count = int(float(self.data_log_area.index('end-1c')))
                    if line_count > 1500:
                        self.data_log_area.delete('1.0', f'{line_count - 1000}.0')
                except Exception:
                    pass
                if getattr(self, 'data_autoscroll_var', None) is None or self.data_autoscroll_var.get():
                    self.data_log_area.see(tk.END)
                self.data_log_area.config(state='disabled')

            # Refresh ULL-RUDP live telemetry bar
            if hasattr(self, 'telemetry_label') and self.telemetry_label.winfo_exists():
                if self.engine and self.engine.is_connected():
                    t = self.engine.get_telemetry()
                    last_ms = t['last_rtt_ms']
                    avg_ms = t['avg_rtt_ms']
                    max_ms = t['max_rtt_ms']
                    fec = t['fec_recoveries']
                    retries = t['arq_retries']
                    color = ACCENT_GREEN if avg_ms < 20.0 else (ACCENT_AMBER if avg_ms < 40.0 else ACCENT_RED)
                    self.telemetry_label.config(
                        text=(
                            f"UDP Active | RTT: {last_ms:4.1f} ms "
                            f"(Avg: {avg_ms:4.1f} ms, Max: {max_ms:4.1f} ms) | "
                            f"FEC: {fec} | Fast-ARQ: {retries}"
                        ),
                        fg=color
                    )
                elif self.engine:
                    self.telemetry_label.config(text="UDP Telemetry: Handshaking with ESP...", fg=ACCENT_AMBER)
                else:
                    self.telemetry_label.config(text="UDP Telemetry: Standby", fg=FG_SECONDARY)
        except Exception:
            pass

        try:
            if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                self.root.after(100, self.process_log_queue)
        except Exception:
            pass

    def log(self, msg):
        try:
            target = getattr(self, 'sys_log_area', getattr(self, 'log_area', None))
            if target and tk.Text.winfo_exists(target):
                target.config(state='normal')
                target.insert(tk.END, msg)
                target.see(tk.END)
                target.config(state='disabled')
        except Exception:
            pass

    # =========================================================================
    # COM settings getters
    # =========================================================================

    def _get_parity_code(self):
        mapping = {'None': 'N', 'Even': 'E', 'Odd': 'O'}
        return mapping.get(self.com_parity_option.get(), 'N')

    def _get_bytesize_code(self):
        try:
            val = int(self.com_bytesize_option.get())
            return val if val in (5, 6, 7, 8) else 8
        except ValueError:
            return 8

    def _get_stopbits_code(self):
        try:
            val = int(float(self.com_stopbits_option.get()))
            return val if val in (1, 2) else 1
        except ValueError:
            return 1

    def _get_baud_range(self):
        try:
            low = int(self.baud_min_var.get())
            high = int(self.baud_max_var.get())
            if low > high:
                low, high = high, low
            low = max(ESP_BAUD_MIN, min(low, ESP_BAUD_MAX))
            high = max(ESP_BAUD_MIN, min(high, ESP_BAUD_MAX))
            return (low, high)
        except ValueError:
            return (1200, 115200)

    def _get_baud_force(self):
        try:
            val = int(self.force_baud_var.get())
            return val if (ESP_BAUD_MIN <= val <= ESP_BAUD_MAX) else 9600
        except ValueError:
            return 9600

    def _get_whitelist_default_baud(self):
        try:
            val = int(self.whitelist_default_baud_var.get())
            return val if (ESP_BAUD_MIN <= val <= ESP_BAUD_MAX) else 9600
        except ValueError:
            return 9600

    def _get_whitelist_parity(self):
        mapping = {'None': 'N', 'Even': 'E', 'Odd': 'O'}
        return {
            mapping[key]
            for key, var in self.whitelist_parity_vars.items()
            if var.get()
        }

    def _get_whitelist_bytesize(self):
        return {
            int(key)
            for key, var in self.whitelist_bytesize_vars.items()
            if var.get() and int(key) in (5, 6, 7, 8)
        }

    def _get_whitelist_stopbits(self):
        return {
            int(key)
            for key, var in self.whitelist_stopbits_vars.items()
            if var.get() and int(key) in (1, 2)
        }

    # =========================================================================
    # Connection
    # =========================================================================

    def connect_to_com(self):
        if self.connected_to_com:
            self.disconnect_com()
            return

        mode = self.port_mode.get()
        if mode == 'cng':
            success = self._connect_cng_port()
        else:
            success = self._connect_existing_port()

        if success:
            self.update_settings_window()

    def _connect_cng_port(self):
        self.connect_btn.config(state='disabled', text="Connecting...")
        self.port_info.config(text="Setting up virtual CNG1 port...", fg=ACCENT_AMBER)
        self.logger.info("Requested: Ensure CNG1 (com0com) mapping", extra={"category": log_helpers.PORT})

        def _do_connect():
            try:
                n, port, created = port_manager.ensure_cng_port()
            except Exception as e:
                n, port, created = None, None, False
                self.logger.error(f"Port setup error: {e}", extra={"category": log_helpers.ERR})

            def _done():
                self.connect_btn.config(state='normal')
                if not (n and port):
                    self.connect_btn.config(text="Connect to COM", bg=ACCENT_BLUE, activebackground=ACCENT_BLUE_ACTIVE)
                    self.port_info.config(text="Port: Not connected", fg=FG_ACCENT)
                    self._show_cng_error()
                    return

                self.pair_id = n
                self.mapped_port = r'\\.\CNG1'
                self.created_cng = created
                self.use_com0com = True
                self.connected_to_com = True
                self.connect_btn.config(text="Disconnect COM", bg=ACCENT_AMBER, activebackground=ACCENT_AMBER_ACTIVE)
                self.port_info.config(text=f"Port: {port} ⇄ CNG1 (Ready — Start bridge to use)", fg=ACCENT_GREEN)
                self.logger.info(f"System Ready. CNCB{n} mapped to {port} (created_now={created})", extra={"category": log_helpers.PORT})
                self.update_settings_window()

            self.root.after(0, _done)

        threading.Thread(target=_do_connect, daemon=True).start()
        return True

    def _show_cng_error(self):
        err = getattr(port_manager, 'last_error', None)
        if err:
            self.logger.error(f"Could not create/verify CNG1: {err}", extra={"category": log_helpers.ERR})
            messagebox.showerror("CNG1 Error", f"Could not create/verify CNG1: {err}\n\nThis operation may require Administrator privileges.")
        else:
            self.logger.error("Could not verify or create CNG1 port. Check logs for details.", extra={"category": log_helpers.ERR})
            messagebox.showerror("Error", "Could not verify or create CNG1 port. Check logs for details.")

    def _connect_existing_port(self):
        com = self.selected_com.get()
        if not com:
            messagebox.showwarning("Select port", "Please select an existing COM port from the list.")
            return False

        self.mapped_port = com
        self.created_cng = False
        self.use_com0com = False
        self.connected_to_com = True
        self.connect_btn.config(text="Disconnect COM", bg=ACCENT_AMBER, activebackground=ACCENT_AMBER_ACTIVE)
        self.logger.info(f"Using existing COM port: {com}", extra={"category": log_helpers.PORT})
        self.port_info.config(text=f"Using existing port: {com}", fg=ACCENT_GREEN)
        return True

    def disconnect_com(self):
        if self.engine:
            eng = self.engine
            self.engine = None
            eng.stop()
            self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE)
            self.logger.info("Bridge stopped", extra={"category": log_helpers.SYS})

        if self.created_cng and self.pair_id:
            try:
                port_manager.remove_cng_port(self.pair_id)
                self.logger.info(f"Removed com0com pair {self.pair_id} on disconnect", extra={"category": log_helpers.PORT})
            except Exception as e:
                self.logger.error(f"Failed to remove com0com pair {self.pair_id}: {e}", extra={"category": log_helpers.ERR})
            self.created_cng = False
            self.pair_id = None

        self.mapped_port = None
        self.use_com0com = True
        self.connected_to_com = False
        self.connect_btn.config(text="Connect to COM", bg=ACCENT_BLUE, activebackground=ACCENT_BLUE_ACTIVE)
        self.port_info.config(text="Port: Not connected", fg=FG_ACCENT)
        self.update_settings_window()

    # =========================================================================
    # Bridge control
    # =========================================================================

    def toggle(self):
        if not self.engine:
            self._start_bridge()
        else:
            self._stop_bridge()

    def _start_bridge(self):
        if not self.mapped_port:
            messagebox.showerror("No Port", "No port selected. Press 'Connect to COM' or choose an existing port first.")
            return

        policy = self.com_setting_policy.get()
        force_settings = {
            'baud': self._get_baud_force(),
            'parity': self._get_parity_code(),
            'bytesize': self._get_bytesize_code(),
            'stopbits': self._get_stopbits_code(),
        }
        whitelist_settings = {
            'baud_range': self._get_baud_range(),
            'default_baud': self._get_whitelist_default_baud(),
            'parity': self._get_whitelist_parity(),
            'bytesize': self._get_whitelist_bytesize(),
            'stopbits': self._get_whitelist_stopbits(),
        }
        target_esp_host = self.esp_host_var.get().strip() or '192.168.4.1'
        self.engine = BridgeEngine(
            self.log,
            serial_port=self.mapped_port,
            use_com0com=self.use_com0com,
            com_setting_policy=policy,
            parity_policy=self._get_parity_code(),
            bytesize_policy=self._get_bytesize_code(),
            stopbits_policy=self._get_stopbits_code(),
            baud_range=self._get_baud_range(),
            force_settings=force_settings,
            whitelist_settings=whitelist_settings,
            logger=self.logger,
            esp_host=target_esp_host,
            auto_discover=self.esp_auto_discover_var.get(),
            on_esp_discovered=lambda ip: self.root.after(0, lambda: self.esp_host_var.set(ip)),
            on_esp_status=self._handle_esp_status,
            on_telemetry=self._on_engine_telemetry,
        )
        self.engine.start()
        self.btn.config(text="STOP BRIDGE", bg=ACCENT_RED, activebackground=ACCENT_RED_ACTIVE)
        self.logger.info(f"Bridge started (Target ESP: {target_esp_host}, Transport: ULL-RUDP)", extra={"category": log_helpers.SYS})

    def _stop_bridge(self):
        if self.engine:
            eng = self.engine
            self.engine = None
            eng.stop()
            self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE)
            self.logger.info("Bridge stopped", extra={"category": log_helpers.SYS})

    def reset_esp(self):
        def _do_reset():
            if self.engine and hasattr(self.engine, 'is_connected') and self.engine.is_connected():
                self.logger.info("Sending restart command to ESP...", extra={"category": log_helpers.SYS})
                reply = self.engine.restart_esp()
                if reply:
                    self.logger.info(f"ESP response: {reply}", extra={"category": log_helpers.SYS})
                else:
                    self.logger.error("Failed to restart ESP via active bridge", extra={"category": log_helpers.ERR})
            else:
                target_esp_host = self.esp_host_var.get().strip() or '192.168.4.1'
                self.logger.info(f"Connecting to ESP ({target_esp_host}:24) to send restart...", extra={"category": log_helpers.SYS})
                reply = send_esp_control_command(target_esp_host, "RESTART", timeout=3.0)
                if reply and not reply.startswith("ERR"):
                    self.logger.info(f"ESP response: {reply}", extra={"category": log_helpers.SYS})
                else:
                    self.logger.error(f"Failed to reset ESP: {reply}", extra={"category": log_helpers.ERR})

        threading.Thread(target=_do_reset, daemon=True).start()

    # =========================================================================
    # Lifecycle
    # =========================================================================

    def on_exit(self):
        try:
            self.disconnect_com()
        except Exception as e:
            self.logger.error(f"Error during disconnect on exit: {e}")

        if hasattr(self, 'settings_window') and self.settings_window:
            try:
                if tk.Toplevel.winfo_exists(self.settings_window):
                    self.settings_window.destroy()
            except Exception:
                pass
            self.settings_window = None

        try:
            if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                self.root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    root = tk.Tk()
    app = TuningBridgeApp(root)
    root.mainloop()
