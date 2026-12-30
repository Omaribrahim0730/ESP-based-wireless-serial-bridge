"""Wireless UART Bridge GUI Application (ULL-RUDP Edition)."""

import os
import re
import sys
import time
import json
import base64
import queue
import socket
import logging
import logging.handlers
import threading
import subprocess
import ctypes
import tkinter as tk
from tkinter import scrolledtext, messagebox, filedialog, ttk
import serial.tools.list_ports
import config
import port_manager
import log_helpers

from core.protocol import APP_VERSION, ESP_BAUD_MIN, ESP_BAUD_MAX
from core.esp_control import send_esp_control_command, get_embedded_firmware_path
from core.data_capture import (
    DataCaptureRecorder,
    CAPTURE_FORMATS,
    DEFAULT_CAPTURE_FORMAT,
    normalize_capture_format,
    generate_capture_path,
)
from core.network_controller import (
    NetworkController,
    DEFAULT_STA_PRESET,
    DEFAULT_AP_PRESET,
    VALID_STA_PRESET_RATES,
    VALID_AP_PRESET_RATES,
    VALID_POWER_CODES,
    sanitize_rf_preset,
    validate_wifi_credential,
)
from config import LOW_LATENCY_WIFI_OPTIONS
from bridge_engine import BridgeEngine
from gui.theme import (
    BG_WINDOW,
    BG_CARD,
    BG_INPUT,
    FG_PRIMARY,
    FG_SECONDARY,
    FG_ACCENT,
    ACCENT_BLUE,
    ACCENT_BLUE_ACTIVE,
    ACCENT_GREEN,
    ACCENT_GREEN_ACTIVE,
    ACCENT_RED,
    ACCENT_RED_ACTIVE,
    ACCENT_AMBER,
    ACCENT_AMBER_ACTIVE,
    ACCENT_TEAL,
    ACCENT_TEAL_ACTIVE,
    BTN_SLATE_BG,
    BTN_SLATE_ACTIVE,
    BTN_DARK_SLATE,
    FONT_CARD_TITLE,
    FONT_UI,
    FONT_UI_BOLD,
    FONT_SMALL,
    FONT_SMALL_BOLD,
    FONT_MONO,
    FONT_MONO_BOLD,
    DEFAULT_THEME_MODE,
    VALID_THEME_MODES,
    normalize_theme_mode,
    resolve_theme_mode,
    set_active_palette,
    get_palette,
    configure_ttk_styles,
    apply_theme_to_widget_tree,
    apply_windows_titlebar_theme,
    style_tk_menu,
    tag_widget_role,
    get_windows_work_area,
    make_styled_button,
    attach_tooltip,
    enable_windows_dpi_awareness,
    get_dpi_scale,
    scale_px,
)
from gui.settings_window import SettingsWindow
from gui.telemetry_graph import TelemetryGraphWindow


def _ps_quote(s: str) -> str:
    """Safely single-quote a string literal for PowerShell."""
    return "'" + str(s).replace("'", "''") + "'"


def _run_elevated_powershell(elevated_body: str, timeout_s=None):
    """Run a PowerShell script body elevated via UAC using UTF-16LE Base64 -EncodedCommand
    (immune to nested quoting/expansion bugs) and returning rc=1 if UAC is cancelled.
    """
    b64 = base64.b64encode(elevated_body.encode("utf-16le")).decode("ascii")
    ps_cmd = (
        "try { "
        f"$p = Start-Process powershell.exe -ArgumentList '-NoProfile -ExecutionPolicy Bypass -EncodedCommand {b64}' "
        "-Verb RunAs -WindowStyle Hidden -Wait -PassThru -ErrorAction Stop; "
        "if ($null -eq $p) { exit 1 }; exit $p.ExitCode "
        "} catch { exit 1 }"
    )
    creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        creationflags=creation_flags,
    )


def _locate_script_file(filename: str):
    """Locate a bundled helper script in the PyInstaller bundle or repo scripts/ folder."""
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        meipass = getattr(sys, '_MEIPASS', '')
        for p in (
            os.path.join(exe_dir, "scripts", filename),
            os.path.join(exe_dir, filename),
            os.path.join(meipass, "scripts", filename) if meipass else "",
            os.path.join(meipass, filename) if meipass else "",
        ):
            if p and os.path.isfile(p):
                return p
    bridge_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(bridge_dir)
    for p in (
        os.path.join(root_dir, "scripts", filename),
        os.path.join(root_dir, filename),
        os.path.join(bridge_dir, filename),
    ):
        if os.path.isfile(p):
            return p
    return None


def get_icon_path():
    """Locate logo.ico in the PyInstaller bundle or bridge/assets/ folder."""
    if getattr(sys, 'frozen', False):
        meipass = getattr(sys, '_MEIPASS', '')
        for p in (
            os.path.join(meipass, "assets", "logo.ico") if meipass else "",
            os.path.join(meipass, "logo.ico") if meipass else "",
        ):
            if p and os.path.isfile(p):
                return p
    bridge_dir = os.path.dirname(os.path.abspath(__file__))
    local_p = os.path.join(bridge_dir, "assets", "logo.ico")
    if os.path.isfile(local_p):
        return local_p
    return None


def get_wifi_tuning_script_path():
    """Locate wifi_tuning_mode.ps1 in the local directory or PyInstaller bundle."""
    return _locate_script_file("wifi_tuning_mode.ps1")


def get_pc_hotspot_script_path():
    """Locate pc_hotspot_mode.ps1 in the local directory or PyInstaller bundle."""
    return _locate_script_file("pc_hotspot_mode.ps1")


def get_app_data_dir():
    """Return %LOCALAPPDATA%\\WirelessSerialBridgeV6 and ensure it exists."""
    app_data = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.expanduser("~")
    data_dir = os.path.join(app_data, "WirelessSerialBridgeV6")
    try:
        os.makedirs(data_dir, exist_ok=True)
    except Exception:
        pass
    return data_dir


def get_wifi_tuning_backup_path():
    """Return persistent path in %LOCALAPPDATA%\\WirelessSerialBridgeV6\\wifi_tuning_backup.json."""
    return os.path.join(get_app_data_dir(), "wifi_tuning_backup.json")


def get_pc_hotspot_state_path():
    """Return persistent path in %LOCALAPPDATA%\\WirelessSerialBridgeV6\\pc_hotspot_state.json."""
    return os.path.join(get_app_data_dir(), "pc_hotspot_state.json")


def get_gui_settings_path():
    """Return persistent path in %LOCALAPPDATA%\\WirelessSerialBridgeV6\\gui_settings.json."""
    return os.path.join(get_app_data_dir(), "gui_settings.json")


def get_default_capture_dir():
    """Return default folder for 1-click Raw Hex & UART captures."""
    return os.path.join(get_app_data_dir(), "captures")


def _read_pc_hotspot_state_json(state_path: str) -> dict:
    """Read pc_hotspot_state.json safely (handling UTF-8 BOM from PowerShell Set-Content)."""
    if not state_path or not os.path.isfile(state_path):
        return {}
    try:
        with open(state_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class OfflineNcsiResponder:
    """Lightweight UDP DNS + TCP HTTP responder bound strictly to the offline *MSLOOP IP (10.254.254.1).

    Keeps Windows 10/11 NCSI active probes (`dns.msftncsi.com` -> `131.107.255.255`,
    `www.msftconnecttest.com/connecttest.txt` -> `Microsoft Connect Test`,
    `www.msftncsi.com/ncsi.txt` -> `Microsoft NCSI`) satisfied for the duration of an
    offline PC Mobile Hotspot session without modifying any Windows NCSI registry keys.
    """

    def __init__(self, bind_ip: str = "10.254.254.1", dns_port: int = 53, http_port: int = 80):
        self.bind_ip = bind_ip
        self.dns_port = dns_port
        self.http_port = http_port
        self._stop_event = threading.Event()
        self._dns_sock = None
        self._http_sock = None
        self._threads = []

    @staticmethod
    def build_dns_response(req: bytes, web_ip: str = "10.254.254.1"):
        """Build a minimal DNS A-record reply for Windows NCSI probe domains, or NXDOMAIN otherwise."""
        if not req or len(req) < 12:
            return None
        idx = 12
        labels = []
        while idx < len(req) and req[idx] != 0:
            length = req[idx]
            idx += 1
            if length == 0 or idx + length > len(req):
                return None
            labels.append(req[idx : idx + length].decode("ascii", errors="ignore"))
            idx += length
        if idx >= len(req):
            return None
        idx += 1  # null terminator
        if idx + 4 > len(req):
            return None
        q_end = idx + 4
        q_type = (req[idx] << 8) | req[idx + 1]
        host = ".".join(labels).lower()

        is_known_ncsi = host in (
            "dns.msftncsi.com",
            "www.msftconnecttest.com",
            "www.msftncsi.com",
            "msftconnecttest.com",
            "msftncsi.com",
            "ipv6.msftconnecttest.com",
            "ipv6.msftncsi.com",
        )
        answer_ip = None
        if q_type == 1:  # A record
            if host == "dns.msftncsi.com":
                answer_ip = socket.inet_aton("131.107.255.255")
            elif host in ("www.msftconnecttest.com", "www.msftncsi.com", "msftconnecttest.com", "msftncsi.com"):
                answer_ip = socket.inet_aton(web_ip)

        # RFC 4074: Known NCSI hostnames must return NOERROR (0x80) with ANCOUNT=0 for AAAA/other types
        # so Windows 10 DnsCache does not negatively cache the hostname.
        flags2 = 0x80 if (answer_ip is not None or is_known_ncsi) else 0x83  # NOERROR vs NXDOMAIN
        ancount = 1 if answer_ip is not None else 0
        header = bytes([
            req[0], req[1],
            0x81, flags2,
            0x00, 0x01,
            0x00, ancount,
            0x00, 0x00,
            0x00, 0x00,
        ])
        question = req[12:q_end]
        if answer_ip is None:
            return header + question
        answer = b"\xC0\x0C\x00\x01\x00\x01\x00\x00\x00\x1E\x00\x04" + answer_ip
        return header + question + answer

    @staticmethod
    def build_http_response(req_bytes: bytes) -> bytes:
        """Build an HTTP 200 OK response matching Windows 10/11 NCSI active web probe expectations."""
        req_text = (req_bytes or b"").decode("ascii", errors="ignore")
        body = "Microsoft NCSI" if "ncsi.txt" in req_text.lower() else "Microsoft Connect Test"
        body_bytes = body.encode("ascii")
        resp = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/plain\r\n"
            f"Content-Length: {len(body_bytes)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body_bytes
        return resp

    def start(self):
        self._stop_event.clear()
        try:
            ds = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ds.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            ds.settimeout(0.5)
            ds.bind((self.bind_ip, self.dns_port))
            self.dns_port = ds.getsockname()[1]
            self._dns_sock = ds
            t_dns = threading.Thread(target=self._dns_loop, daemon=True)
            t_dns.start()
            self._threads.append(t_dns)
        except Exception:
            if self._dns_sock:
                try:
                    self._dns_sock.close()
                except Exception:
                    pass
                self._dns_sock = None

        try:
            hs = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            hs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            hs.settimeout(0.5)
            hs.bind((self.bind_ip, self.http_port))
            hs.listen(8)
            self.http_port = hs.getsockname()[1]
            self._http_sock = hs
            t_http = threading.Thread(target=self._http_loop, daemon=True)
            t_http.start()
            self._threads.append(t_http)
        except Exception:
            if self._http_sock:
                try:
                    self._http_sock.close()
                except Exception:
                    pass
                self._http_sock = None

    def _dns_loop(self):
        while not self._stop_event.is_set() and self._dns_sock:
            try:
                data, addr = self._dns_sock.recvfrom(512)
                resp = self.build_dns_response(data, self.bind_ip)
                if resp:
                    self._dns_sock.sendto(resp, addr)
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception:
                continue

    def _http_loop(self):
        while not self._stop_event.is_set() and self._http_sock:
            try:
                conn, _ = self._http_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception:
                continue
            try:
                conn.settimeout(1.5)
                req = conn.recv(1024)
                conn.sendall(self.build_http_response(req))
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self):
        self._stop_event.set()
        for s in (self._dns_sock, self._http_sock):
            if s:
                try:
                    s.close()
                except Exception:
                    pass
        self._dns_sock = None
        self._http_sock = None
        for t in self._threads:
            try:
                t.join(timeout=1.0)
            except Exception:
                pass
        self._threads = []


_DATA_LOG_CATEGORIES = (log_helpers.COM2ESP, log_helpers.ESP2COM, log_helpers.DATA_UART)


class _CleanLogFilter(logging.Filter):
    """Allow INFO+ and Data Traffic records always; gate non-data DEBUG on thread-safe verbose flag."""
    def __init__(self, app):
        super().__init__()
        self.app = app

    def filter(self, record):
        cat = getattr(record, 'category', None)
        if cat in _DATA_LOG_CATEGORIES:
            return True
        if record.levelno >= logging.INFO:
            return True
        return bool(getattr(self.app, '_verbose_logging_enabled', False))


class GUIHandler(logging.Handler):
    """Lock-free logging handler that forwards log records to the thread-safe GUI log queue."""
    def __init__(self, app):
        super().__init__()
        self.app = app

    def handle(self, record):
        rv = self.filter(record)
        if rv:
            self.emit(record)
        return rv

    def emit(self, record):
        try:
            category = getattr(record, 'category', None)
            if category in (log_helpers.COM2ESP, log_helpers.ESP2COM):
                if getattr(self.app, '_data_paused', False):
                    return
            elif category != log_helpers.DATA_UART and record.levelno < logging.INFO:
                if not getattr(self.app, '_verbose_logging_enabled', False):
                    return

            msg = self.format(record)
            if not msg.endswith('\n'):
                msg += '\n'
            payload = {
                'msg': msg,
                'category': category,
                'level': record.levelname,
                'levelno': record.levelno,
            }
            self.app.log_queue.put_nowait(payload)
        except Exception:
            pass


class TuningBridgeApp:
    def __init__(self, root, settings_file=None):
        self.root = root
        if settings_file is not None:
            self._settings_file = settings_file if settings_file else None
        elif "unittest" in sys.modules:
            self._settings_file = None
        else:
            self._settings_file = get_gui_settings_path()

        self.dpi_scale = get_dpi_scale(self.root)
        self.root.title(f"Wireless UART Bridge v{APP_VERSION} (ULL-RUDP) by omar ibrahim")
        _ico = get_icon_path()
        if _ico:
            try:
                self.root.iconbitmap(default=_ico)
            except Exception:
                pass
        wa_l, wa_t, wa_w, wa_h = get_windows_work_area(self.root)
        init_w = min(scale_px(840, self.dpi_scale), int(wa_w * 0.92))
        init_h = min(scale_px(660, self.dpi_scale), int(wa_h * 0.88))
        min_w = min(scale_px(650, self.dpi_scale), init_w)
        min_h = min(scale_px(500, self.dpi_scale), init_h)
        init_x = wa_l + max(0, (wa_w - init_w) // 2)
        init_y = wa_t + max(0, (wa_h - init_h) // 2)
        self.root.geometry(f"{init_w}x{init_h}+{init_x}+{init_y}")
        self.root.minsize(min_w, min_h)

        self._init_state()
        self._theme_palette = set_active_palette(resolve_theme_mode(self.theme_mode_var.get()))
        self.root.configure(bg=self._theme_palette["bg_window"])

        self._configure_ttk_theme()
        self._init_logging()
        self._build_status_bar(root)
        self._build_log_area(root)
        self._build_bottom_controls(root)

        self.settings_dialog = SettingsWindow(self)
        self.settings_window = None  # Aliased dynamically
        self.telemetry_graph = TelemetryGraphWindow(self)

        self.apply_theme(persist=False)
        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)

        self.logger.info(
            f"Wireless UART Bridge v{APP_VERSION} (ULL-RUDP Edition) started. Press 'START BRIDGE' to initialize COM and connect.",
            extra={"category": log_helpers.SYS}
        )

        self.root.after(60, self._prebuild_settings_window)
        if "unittest" not in sys.modules:
            self.root.after(120, lambda: self.check_startup_network_modes(check_recovery=True))

    def _configure_ttk_theme(self):
        try:
            p = getattr(self, "_theme_palette", None) or get_palette()
            configure_ttk_styles(self.root, p, dpi_scale=self.dpi_scale)
        except Exception:
            pass

    def _make_btn(self, parent, text, command, kind="secondary", font=FONT_UI_BOLD, padx=10, pady=3, width=None):
        return make_styled_button(parent, text, command, kind=kind, font=font, padx=padx, pady=pady, width=width)

    def _make_card(self, parent, title, padx=8, pady=4):
        p = getattr(self, "_theme_palette", None) or get_palette()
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
            padx=scale_px(padx, self.dpi_scale),
            pady=scale_px(pady, self.dpi_scale),
        )

    def get_active_theme_palette(self) -> dict:
        return getattr(self, "_theme_palette", None) or get_palette()

    def _update_theme_toggle_btn_ui(self):
        btn = getattr(self, "theme_toggle_btn", None)
        if btn is None:
            return
        try:
            if not btn.winfo_exists():
                return
            mode = normalize_theme_mode(self.theme_mode_var.get())
            labels = {
                "dark": "\u263d Dark",
                "light": "\u2600 Light",
                "system": "\u25d0 System",
            }
            btn.configure(text=labels.get(mode, "\u263d Dark"))
        except Exception:
            pass

    def cycle_theme_mode(self):
        """Cycle theme mode: Dark -> Light -> System -> Dark on each click."""
        cur = normalize_theme_mode(self.theme_mode_var.get())
        nxt = {"dark": "light", "light": "system", "system": "dark"}.get(cur, "dark")
        self.set_theme_mode(nxt, persist=True)

    def set_theme_mode(self, mode: str, persist: bool = True):
        """Switch theme mode ('dark', 'light', or 'system') and repaint live."""
        norm = normalize_theme_mode(mode)
        self.theme_mode_var.set(norm)
        self.apply_theme(persist=persist)

    def apply_theme(self, persist: bool = False):
        """Instantly repaint Main GUI, open Settings tabs, Telemetry Graph, menus, and log tags."""
        resolved = resolve_theme_mode(self.theme_mode_var.get())
        p = set_active_palette(resolved)
        self._theme_palette = p

        try:
            configure_ttk_styles(self.root, p, dpi_scale=self.dpi_scale)
        except Exception:
            pass
        try:
            apply_theme_to_widget_tree(self.root, p)
        except Exception:
            pass
        try:
            apply_windows_titlebar_theme(self.root, p["is_dark"])
        except Exception:
            pass

        # Re-color log and Data Traffic text tags for high contrast in the active theme
        try:
            if hasattr(self, "sys_log_area") and self.sys_log_area.winfo_exists():
                self.sys_log_area.tag_configure("warn", foreground=p["log_warn"])
                self.sys_log_area.tag_configure("err", foreground=p["log_err"])
                self.sys_log_area.tag_configure("port", foreground=p["log_port"])
                self.sys_log_area.tag_configure("dbg", foreground=p["log_dbg"])
            if hasattr(self, "data_log_area") and self.data_log_area.winfo_exists():
                self.data_log_area.tag_configure("tx", foreground=p["data_tx"])
                self.data_log_area.tag_configure("rx", foreground=p["data_rx"])
                self.data_log_area.tag_configure("uart", foreground=p["data_uart"], font=FONT_MONO_BOLD)
        except Exception:
            pass

        # Style popup menus
        style_tk_menu(getattr(self, "quick_actions_menu", None), p)
        style_tk_menu(getattr(self, "live_rate_menu", None), p)
        style_tk_menu(getattr(self, "theme_menu", None), p)

        # Refresh dynamic widgets & buttons
        self._update_theme_toggle_btn_ui()
        self._update_net_mode_controls_ui()
        self._update_data_pause_btn_ui()
        self._last_capture_btn_text = ""
        self._update_data_record_btn_ui()
        self._last_telem_ui_state = None
        try:
            if hasattr(self, "port_info") and self.port_info.winfo_exists():
                if self.connected_to_com:
                    self.port_info.config(fg=p["status_ok"], bg=p["bg_card"])
                else:
                    self.port_info.config(fg=p["fg_accent"], bg=p["bg_card"])
            if hasattr(self, "telemetry_label") and self.telemetry_label.winfo_exists():
                if self._strict_abort_banner:
                    self.telemetry_label.config(fg=p["status_err"], bg=p["bg_input"])
                elif self.engine is None:
                    self.telemetry_label.config(fg=p["fg_secondary"], bg=p["bg_input"])
                else:
                    self.telemetry_label.config(bg=p["bg_input"])
        except Exception:
            pass

        # Propagate live repaint to Settings window and Telemetry Graph window
        if hasattr(self, "settings_dialog") and self.settings_dialog is not None:
            try:
                self.settings_dialog.apply_theme(p)
            except Exception:
                pass
        if hasattr(self, "telemetry_graph") and self.telemetry_graph is not None:
            try:
                self.telemetry_graph.apply_theme(p)
            except Exception:
                pass

        if persist:
            self.save_gui_settings()

    def _init_state(self):
        self.pair_id = None
        self.engine = None
        self.created_cng = False
        self.mapped_port = None
        self.mapped_port_display = None
        self.use_com0com = True
        self.connected_to_com = False
        self._bridge_starting = False
        self.wifi_tuning_active = False
        self.wifi_tuning_busy = False
        self._wifi_scan_unlocked = False
        self._wifi_scan_unlock_remaining = 0
        self._wifi_scan_unlock_cancel = threading.Event()
        self._wifi_scan_relock_on_cancel = True
        self._wifi_reconnect_busy = False
        self._udp_disconnected_since = 0.0
        self._last_auto_wifi_reconnect = 0.0
        self.pc_hotspot_active = False
        self.pc_hotspot_busy = False
        self.pc_hotspot_ip = "192.168.137.1"
        self.pc_hotspot_ssid_var = tk.StringVar(value="")
        self.pc_hotspot_pass_var = tk.StringVar(value="")
        self._pc_hotspot_custom_saved = False
        self._mode_switch_busy = False
        self._network_controller = None
        self.net_mode_var = tk.StringVar(value="softap")
        self.mode_switch_status_var = tk.StringVar(value="")
        self.mode_switch_auto_esp_var = tk.BooleanVar(value=True)
        self.mode_switch_enable_ll_var = tk.BooleanVar(value=True)
        self.sta_preset_phy_var = tk.StringVar(value=DEFAULT_STA_PRESET["phy"])
        self.sta_preset_rate_var = tk.StringVar(value=DEFAULT_STA_PRESET["rate"])
        self.sta_preset_power_var = tk.StringVar(value=DEFAULT_STA_PRESET["power"])
        self.ap_preset_phy_var = tk.StringVar(value=DEFAULT_AP_PRESET["phy"])
        self.ap_preset_rate_var = tk.StringVar(value=DEFAULT_AP_PRESET["rate"])
        self.ap_preset_power_var = tk.StringVar(value=DEFAULT_AP_PRESET["power"])
        self.vcc_monitor_enabled = False
        self.vcc_monitor_busy = False
        self._ncsi_responder = None
        self.vcc_monitor_var = tk.BooleanVar(value=False)
        self.strict_mode_var = tk.BooleanVar(value=False)
        self.theme_mode_var = tk.StringVar(value=DEFAULT_THEME_MODE)
        self._strict_abort_banner = None
        self.wifi_tuning_opt_vars = {
            k: tk.BooleanVar(value=True) for k, _, _ in LOW_LATENCY_WIFI_OPTIONS
        }
        self.wifi_tuning_opt_results = {
            k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS
        }

        self.port_mode = tk.StringVar(value='cng')
        self.selected_com = tk.StringVar()
        self.com0com_driver_busy = False
        _init_drv_key = port_manager.get_installed_driver_key() or port_manager.DEFAULT_DRIVER
        port_manager.set_selected_driver(_init_drv_key)
        self.com0com_driver_var = tk.StringVar(value=port_manager.DRIVER_LABELS[_init_drv_key])
        self._com0com_driver_saved = False
        self.com_setting_policy = tk.StringVar(value='whitelist')
        self.com_parity_option = tk.StringVar(value='None')
        self.com_bytesize_option = tk.StringVar(value='8')
        self.com_stopbits_option = tk.StringVar(value='1')
        self.force_baud_var = tk.StringVar(value='9600')
        self.baud_min_var = tk.StringVar(value=str(ESP_BAUD_MIN))
        self.baud_max_var = tk.StringVar(value=str(ESP_BAUD_MAX))
        self.whitelist_default_baud_var = tk.StringVar(value='9600')
        self.whitelist_parity_vars = {option: tk.BooleanVar(value=True) for option in ['None', 'Even', 'Odd']}
        self.whitelist_bytesize_vars = {str(value): tk.BooleanVar(value=True) for value in [5, 6, 7, 8]}
        self.whitelist_stopbits_vars = {str(value): tk.BooleanVar(value=True) for value in [1, 2]}

        self.file_logging_var = tk.BooleanVar(value=False)
        self._verbose_logging_enabled = False
        self._data_paused = False
        self.verbose_logging_var = tk.BooleanVar(value=False)
        self.data_paused_var = tk.BooleanVar(value=False)
        self.capture_dir = get_default_capture_dir()
        self.capture_format_var = tk.StringVar(value=DEFAULT_CAPTURE_FORMAT)
        self.capture_auto_start_var = tk.BooleanVar(value=False)
        self.capture_include_ascii_var = tk.BooleanVar(value=False)
        self._data_capture = None
        self._capture_auto_started = False
        self._last_capture_btn_text = ""
        self.verbose_logging_var.trace_add(
            "write", lambda *_: setattr(self, "_verbose_logging_enabled", bool(self.verbose_logging_var.get()))
        )
        self.data_paused_var.trace_add(
            "write", lambda *_: setattr(self, "_data_paused", bool(self.data_paused_var.get()))
        )
        self.sys_autoscroll_var = tk.BooleanVar(value=True)
        self.data_autoscroll_var = tk.BooleanVar(value=True)
        self._last_telem_ui_t = 0.0
        self._last_telem_ui_state = None
        self._last_telem_engine_key = None
        self._log_poll_after_id = None
        self.log_file_path = None
        self.file_handler = None
        self._file_log_listener = None
        self._file_log_queue_handler = None

        self.esp_host_var = tk.StringVar(value='192.168.4.1')
        self.esp_wifi_mode_var = tk.StringVar(value='AP')
        self.esp_phy_mode_var = tk.StringVar(value='11G (802.11g - 54 Mbps OFDM) [Recommended]')
        self.esp_data_rate_var = tk.StringVar(value='12 Mbps Fixed (QPSK 1/2 - Low Jitter) [Recommended]')
        self.esp_tx_power_var = tk.StringVar(value='20.5 dBm (Max SNR - 82) [Recommended]')
        self.esp_ap_ssid_var = tk.StringVar(value='ESP-01S_Bridge')
        self.esp_ap_pass_var = tk.StringVar(value='12345678')
        self.esp_ap_channel_var = tk.StringVar(value='11')
        self.esp_sta_ssid_var = tk.StringVar(value='')
        self.esp_sta_pass_var = tk.StringVar(value='')
        self.esp_sta_ip_var = tk.StringVar(value='DHCP')
        self.esp_auto_discover_var = tk.BooleanVar(value=True)

        self.ota_firmware_path_var = tk.StringVar(value='')
        self.ota_is_embedded_var = tk.BooleanVar(value=True)
        self.ota_wipe_eeprom_var = tk.BooleanVar(value=False)
        self.ota_status_var = tk.StringVar(value='Ready')
        self.esp_firmware_ver_var = tk.StringVar(value='Unknown')
        self._esp_active_phy_mode = '11G'
        self._esp_active_rate = '12M'
        self._esp_vcc_summary = ""

        self.load_gui_settings()

    def load_gui_settings(self):
        """Load persisted PC-side preferences from gui_settings.json if available."""
        if not self._settings_file or not os.path.isfile(self._settings_file):
            return
        try:
            with open(self._settings_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            if data.get("port_mode") in ("cng", "existing"):
                self.port_mode.set(data["port_mode"])
            if isinstance(data.get("selected_com"), str):
                self.selected_com.set(data["selected_com"])
            if data.get("com0com_driver") in port_manager.DRIVER_LABELS:
                drv_k = data["com0com_driver"]
                port_manager.set_selected_driver(drv_k)
                self.com0com_driver_var.set(port_manager.DRIVER_LABELS[drv_k])
                self._com0com_driver_saved = True
            if data.get("com_setting_policy") in ("whitelist", "force"):
                self.com_setting_policy.set(data["com_setting_policy"])
            if data.get("com_parity_option") in ("None", "Even", "Odd"):
                self.com_parity_option.set(data["com_parity_option"])
            if str(data.get("com_bytesize_option")) in ("5", "6", "7", "8"):
                self.com_bytesize_option.set(str(data["com_bytesize_option"]))
            if str(data.get("com_stopbits_option")) in ("1", "2"):
                self.com_stopbits_option.set(str(data["com_stopbits_option"]))
            for key, var in (
                ("force_baud", self.force_baud_var),
                ("baud_min", self.baud_min_var),
                ("baud_max", self.baud_max_var),
                ("whitelist_default_baud", self.whitelist_default_baud_var),
                ("esp_host", self.esp_host_var),
            ):
                if key in data and str(data[key]).strip():
                    var.set(str(data[key]).strip())
            if isinstance(data.get("whitelist_parity"), dict):
                for k, v in data["whitelist_parity"].items():
                    if k in self.whitelist_parity_vars:
                        self.whitelist_parity_vars[k].set(bool(v))
            if isinstance(data.get("whitelist_bytesize"), dict):
                for k, v in data["whitelist_bytesize"].items():
                    if str(k) in self.whitelist_bytesize_vars:
                        self.whitelist_bytesize_vars[str(k)].set(bool(v))
            if isinstance(data.get("whitelist_stopbits"), dict):
                for k, v in data["whitelist_stopbits"].items():
                    if str(k) in self.whitelist_stopbits_vars:
                        self.whitelist_stopbits_vars[str(k)].set(bool(v))
            if "esp_auto_discover" in data:
                self.esp_auto_discover_var.set(bool(data["esp_auto_discover"]))
            if "ota_wipe_eeprom" in data:
                self.ota_wipe_eeprom_var.set(bool(data["ota_wipe_eeprom"]))
            if isinstance(data.get("pc_hotspot_ssid"), str) and data["pc_hotspot_ssid"].strip():
                self.pc_hotspot_ssid_var.set(data["pc_hotspot_ssid"].strip())
                self._pc_hotspot_custom_saved = True
            if isinstance(data.get("pc_hotspot_pass"), str) and data["pc_hotspot_pass"].strip():
                self.pc_hotspot_pass_var.set(data["pc_hotspot_pass"].strip())
                self._pc_hotspot_custom_saved = True
            if "vcc_monitor_enabled" in data:
                vcc_val = bool(data["vcc_monitor_enabled"])
                self.vcc_monitor_enabled = vcc_val
                self.vcc_monitor_var.set(vcc_val)
            if "strict_mode" in data:
                self.strict_mode_var.set(bool(data["strict_mode"]))
            if data.get("theme_mode") in VALID_THEME_MODES:
                self.theme_mode_var.set(normalize_theme_mode(data["theme_mode"]))
            opts_data = data.get("low_latency_wifi_options")
            if not isinstance(opts_data, dict):
                opts_data = data.get("wifi_tuning_options")
            if isinstance(opts_data, dict):
                for k, v in opts_data.items():
                    if k in self.wifi_tuning_opt_vars:
                        self.wifi_tuning_opt_vars[k].set(bool(v))
            if isinstance(data.get("log_file_path"), str) and data["log_file_path"].strip():
                self.log_file_path = data["log_file_path"].strip()
            if "verbose_logging" in data:
                self.verbose_logging_var.set(bool(data["verbose_logging"]))
            if isinstance(data.get("capture_dir"), str) and data["capture_dir"].strip():
                self.capture_dir = data["capture_dir"].strip()
            if isinstance(data.get("capture_format"), str) and data["capture_format"].strip():
                self.capture_format_var.set(normalize_capture_format(data["capture_format"]))
            if "capture_auto_start" in data:
                self.capture_auto_start_var.set(bool(data["capture_auto_start"]))
            if "capture_include_ascii" in data:
                self.capture_include_ascii_var.set(bool(data["capture_include_ascii"]))
            if data.get("selected_net_mode") in ("softap", "hotspot"):
                self.net_mode_var.set(data["selected_net_mode"])
            if "mode_switch_auto_esp" in data:
                self.mode_switch_auto_esp_var.set(bool(data["mode_switch_auto_esp"]))
            # Hotspot mode always includes Low-Latency Wi-Fi
            self.mode_switch_enable_ll_var.set(True)
            sta_p = sanitize_rf_preset(
                {
                    "phy": data.get("sta_preset_phy", DEFAULT_STA_PRESET["phy"]),
                    "rate": data.get("sta_preset_rate", DEFAULT_STA_PRESET["rate"]),
                    "power": data.get("sta_preset_power", DEFAULT_STA_PRESET["power"]),
                },
                for_mode="STA",
            )
            self.sta_preset_phy_var.set(sta_p["phy"])
            self.sta_preset_rate_var.set(sta_p["rate"])
            self.sta_preset_power_var.set(sta_p["power"])
            ap_p = sanitize_rf_preset(
                {
                    "phy": data.get("ap_preset_phy", DEFAULT_AP_PRESET["phy"]),
                    "rate": data.get("ap_preset_rate", DEFAULT_AP_PRESET["rate"]),
                    "power": data.get("ap_preset_power", DEFAULT_AP_PRESET["power"]),
                },
                for_mode="AP",
            )
            self.ap_preset_phy_var.set(ap_p["phy"])
            self.ap_preset_rate_var.set(ap_p["rate"])
            self.ap_preset_power_var.set(ap_p["power"])
        except Exception:
            pass

    def save_gui_settings(self):
        """Persist PC-side preferences to gui_settings.json."""
        if not self._settings_file:
            return
        try:
            parent = os.path.dirname(self._settings_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                "port_mode": self.port_mode.get(),
                "selected_com": self.selected_com.get(),
                "com0com_driver": self.get_selected_com0com_driver_key(),
                "com_setting_policy": self.com_setting_policy.get(),
                "com_parity_option": self.com_parity_option.get(),
                "com_bytesize_option": self.com_bytesize_option.get(),
                "com_stopbits_option": self.com_stopbits_option.get(),
                "force_baud": self.force_baud_var.get(),
                "baud_min": self.baud_min_var.get(),
                "baud_max": self.baud_max_var.get(),
                "whitelist_default_baud": self.whitelist_default_baud_var.get(),
                "whitelist_parity": {k: bool(v.get()) for k, v in self.whitelist_parity_vars.items()},
                "whitelist_bytesize": {k: bool(v.get()) for k, v in self.whitelist_bytesize_vars.items()},
                "whitelist_stopbits": {k: bool(v.get()) for k, v in self.whitelist_stopbits_vars.items()},
                "esp_host": self.esp_host_var.get().strip() or "192.168.4.1",
                "esp_auto_discover": bool(self.esp_auto_discover_var.get()),
                "ota_wipe_eeprom": bool(self.ota_wipe_eeprom_var.get()),
                "pc_hotspot_ssid": self.pc_hotspot_ssid_var.get().strip() if self._pc_hotspot_custom_saved else "",
                "pc_hotspot_pass": self.pc_hotspot_pass_var.get().strip() if self._pc_hotspot_custom_saved else "",
                "vcc_monitor_enabled": bool(self.vcc_monitor_var.get()),
                "strict_mode": bool(self.strict_mode_var.get()),
                "theme_mode": normalize_theme_mode(self.theme_mode_var.get()),
                "low_latency_wifi_options": {
                    k: bool(v.get()) for k, v in self.wifi_tuning_opt_vars.items()
                },
                "log_file_path": self.log_file_path or "",
                "verbose_logging": bool(self.verbose_logging_var.get()),
                "capture_dir": self.capture_dir or get_default_capture_dir(),
                "capture_format": normalize_capture_format(self.capture_format_var.get()),
                "capture_auto_start": bool(self.capture_auto_start_var.get()),
                "capture_include_ascii": bool(self.capture_include_ascii_var.get()),
                "selected_net_mode": self.net_mode_var.get() if self.net_mode_var.get() in ("softap", "hotspot") else "softap",
                "mode_switch_auto_esp": bool(self.mode_switch_auto_esp_var.get()),
                "mode_switch_enable_ll": True,
                "sta_preset_phy": self.sta_preset_phy_var.get(),
                "sta_preset_rate": self.sta_preset_rate_var.get(),
                "sta_preset_power": self.sta_preset_power_var.get(),
                "ap_preset_phy": self.ap_preset_phy_var.get(),
                "ap_preset_rate": self.ap_preset_rate_var.get(),
                "ap_preset_power": self.ap_preset_power_var.get(),
            }
            with open(self._settings_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception:
            pass

    def _init_logging(self):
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

        self.log_queue = queue.Queue(maxsize=2048)
        self._ui_queue = queue.Queue()
        self._log_poll_after_id = self.root.after(250, self.process_log_queue)

        today_str = datetime.date.today().strftime('%Y-%m-%d')
        self.logger.info(f"=== Log Session Started: {today_str} ===", extra={"category": log_helpers.SYS})

    def _build_status_bar(self, root):
        p = self.get_active_theme_palette()
        header_card = self._make_card(root, f"Wireless UART Bridge v{APP_VERSION} — Live Status & Telemetry", padx=10, pady=6)
        header_card.pack(fill=tk.X, padx=10, pady=(8, 4))

        top_row = tag_widget_role(tk.Frame(header_card, bg=p["bg_card"]), "card")
        top_row.pack(fill=tk.X, pady=(0, 4))

        self.port_info = tag_widget_role(
            tk.Label(
                top_row,
                text="Port: Not connected",
                font=FONT_UI_BOLD,
                fg=p["fg_accent"],
                bg=p["bg_card"],
                anchor='w',
            ),
            "status_dynamic",
        )
        self.port_info.pack(side='left', fill=tk.X, expand=True)

        target_badge_frame = tag_widget_role(tk.Frame(top_row, bg=p["bg_card"]), "card")
        target_badge_frame.pack(side='right')
        tag_widget_role(
            tk.Label(target_badge_frame, text="Target ESP:", font=FONT_SMALL, fg=p["fg_secondary"], bg=p["bg_card"]),
            "fg_secondary",
        ).pack(side='left', padx=(0, 4))
        tag_widget_role(
            tk.Label(target_badge_frame, textvariable=self.esp_host_var, font=FONT_MONO_BOLD, fg=p["fg_accent"], bg=p["bg_card"]),
            "fg_accent",
        ).pack(side='left', padx=(0, 8))

        self.theme_toggle_btn = self._make_btn(
            target_badge_frame,
            "\u263d Dark",
            self.cycle_theme_mode,
            kind="secondary",
            font=FONT_SMALL_BOLD,
            padx=7,
            pady=1,
        )
        self.theme_toggle_btn.pack(side='left')
        attach_tooltip(self.theme_toggle_btn, "Click to cycle theme: Dark \u2192 Light \u2192 Follow Windows System")

        tel_box = tag_widget_role(
            tk.Frame(
                header_card,
                bg=p["bg_input"],
                bd=0 if p["is_dark"] else 1,
                relief="flat" if p["is_dark"] else "solid",
                highlightthickness=1,
                highlightbackground=p["border"],
                padx=8,
                pady=3,
            ),
            "input_box",
        )
        tel_box.pack(fill=tk.X)
        self.telemetry_label = tag_widget_role(
            tk.Label(
                tel_box,
                text="UDP Telemetry: Standby",
                font=FONT_MONO_BOLD,
                fg=p["fg_secondary"],
                bg=p["bg_input"],
                anchor='w',
                cursor='hand2',
            ),
            "status_dynamic",
        )
        self.telemetry_label.pack(fill=tk.X)
        self.telemetry_label.bind("<Button-1>", lambda _e: self.open_telemetry_graph())

    def _build_log_area(self, root):
        p = self.get_active_theme_palette()
        self.paned_window = ttk.PanedWindow(root, orient=tk.VERTICAL)
        self.paned_window.pack(padx=10, pady=4, fill=tk.BOTH, expand=True)

        sys_frame = self._make_card(self.paned_window, "System & Event Log", padx=6, pady=4)
        sys_ctrl_bar = tag_widget_role(tk.Frame(sys_frame, bg=p["bg_card"]), "card")
        sys_ctrl_bar.pack(fill=tk.X, pady=(0, 3))

        tag_widget_role(
            tk.Label(sys_ctrl_bar, text="Bridge lifecycle, discovery, and Wi-Fi diagnostics", font=FONT_SMALL, fg=p["fg_secondary"], bg=p["bg_card"]),
            "fg_secondary",
        ).pack(side='left')
        ttk.Checkbutton(sys_ctrl_bar, text="Auto-scroll", variable=self.sys_autoscroll_var, style="CardSmall.TCheckbutton").pack(side='right')
        clear_sys_btn = self._make_btn(sys_ctrl_bar, "Clear", self.clear_sys_log, kind="secondary", font=FONT_SMALL, padx=8, pady=1)
        clear_sys_btn.pack(side='right', padx=(0, 6))

        sys_text_wrap = tag_widget_role(
            tk.Frame(sys_frame, bg=p["bg_terminal"], highlightthickness=1, highlightbackground=p["border"], bd=0),
            "input_box",
        )
        sys_text_wrap.pack(fill=tk.BOTH, expand=True)
        sys_vbar = ttk.Scrollbar(sys_text_wrap, orient=tk.VERTICAL)
        sys_vbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.sys_log_area = tk.Text(
            sys_text_wrap, height=9, font=FONT_MONO, bg=p["bg_terminal"], fg=p["fg_primary"],
            state='disabled', wrap=tk.WORD, bd=0, highlightthickness=0,
            yscrollcommand=sys_vbar.set,
        )
        sys_vbar.config(command=self.sys_log_area.yview)
        self.sys_log_area.tag_configure("warn", foreground=p["log_warn"])
        self.sys_log_area.tag_configure("err", foreground=p["log_err"])
        self.sys_log_area.tag_configure("port", foreground=p["log_port"])
        self.sys_log_area.tag_configure("dbg", foreground=p["log_dbg"])
        self.sys_log_area.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.paned_window.add(sys_frame, weight=1)

        data_frame = self._make_card(self.paned_window, "Data Traffic (COM ⇄ ESP)", padx=6, pady=4)
        data_ctrl_bar = tag_widget_role(tk.Frame(data_frame, bg=p["bg_card"]), "card")
        data_ctrl_bar.pack(fill=tk.X, pady=(0, 3))

        legend_bar = tag_widget_role(tk.Frame(data_ctrl_bar, bg=p["bg_card"]), "card")
        legend_bar.pack(side='left')
        tag_widget_role(
            tk.Label(legend_bar, text="TX \u25b8 PC\u2192ESP", font=FONT_SMALL_BOLD, fg=p["data_tx"], bg=p["bg_card"]),
            "legend_tx",
        ).pack(side='left', padx=(0, 10))
        tag_widget_role(
            tk.Label(legend_bar, text="RX \u25c2 ESP\u2192PC", font=FONT_SMALL_BOLD, fg=p["data_rx"], bg=p["bg_card"]),
            "legend_rx",
        ).pack(side='left', padx=(0, 10))
        tag_widget_role(
            tk.Label(legend_bar, text="\u2500\u2500 UART framing", font=FONT_SMALL_BOLD, fg=p["data_uart"], bg=p["bg_card"]),
            "legend_uart",
        ).pack(side='left')

        ttk.Checkbutton(data_ctrl_bar, text="Auto-scroll", variable=self.data_autoscroll_var, style="CardSmall.TCheckbutton").pack(side='right')
        clear_data_btn = self._make_btn(data_ctrl_bar, "Clear", self.clear_data_log, kind="secondary", font=FONT_SMALL, padx=8, pady=1)
        clear_data_btn.pack(side='right', padx=(0, 6))
        self.data_pause_btn = self._make_btn(data_ctrl_bar, "Pause", self.toggle_data_pause, kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=1)
        self.data_pause_btn.pack(side='right', padx=(0, 6))
        self.data_record_btn = self._make_btn(data_ctrl_bar, "● Record", self.toggle_data_capture, kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=1)
        self.data_record_btn.pack(side='right', padx=(0, 6))

        data_text_wrap = tag_widget_role(
            tk.Frame(data_frame, bg=p["bg_terminal"], highlightthickness=1, highlightbackground=p["border"], bd=0),
            "input_box",
        )
        data_text_wrap.pack(fill=tk.BOTH, expand=True)
        data_vbar = ttk.Scrollbar(data_text_wrap, orient=tk.VERTICAL)
        data_vbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.data_log_area = tk.Text(
            data_text_wrap, height=9, font=FONT_MONO, bg=p["bg_terminal"], fg=p["fg_primary"],
            state='disabled', wrap=tk.CHAR, bd=0, highlightthickness=0,
            yscrollcommand=data_vbar.set,
        )
        data_vbar.config(command=self.data_log_area.yview)
        self.data_log_area.tag_configure("tx", foreground=p["data_tx"])
        self.data_log_area.tag_configure("rx", foreground=p["data_rx"])
        self.data_log_area.tag_configure("uart", foreground=p["data_uart"], font=FONT_MONO_BOLD)
        self.data_log_area.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.paned_window.add(data_frame, weight=1)

    def _build_bottom_controls(self, root):
        s = self.dpi_scale
        p = self.get_active_theme_palette()
        bottom_card = tag_widget_role(
            tk.Frame(
                root,
                bg=p["bg_card"],
                bd=0 if p["is_dark"] else 1,
                relief="flat" if p["is_dark"] else "groove",
                highlightthickness=1,
                highlightbackground=p["border"],
                padx=scale_px(8, s),
                pady=scale_px(6, s),
            ),
            "bottom_card",
        )
        bottom_card.pack(fill=tk.X, padx=scale_px(10, s), pady=(scale_px(4, s), scale_px(8, s)))

        left_frame = tag_widget_role(tk.Frame(bottom_card, bg=p["bg_card"]), "card")
        left_frame.pack(side='left')

        self.settings_btn = self._make_btn(left_frame, "Settings", self.open_settings_window, kind="secondary", padx=12, pady=4)
        self.settings_btn.pack(side='left')

        self.quick_actions_menu = tk.Menu(
            root,
            tearoff=0,
            font=FONT_UI,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            activebackground=ACCENT_BLUE,
            activeforeground="white",
        )
        # Group 1 — Live Monitoring & RF
        self.quick_actions_menu.add_command(label="Live Latency Graph", command=self.open_telemetry_graph)
        self.live_rate_menu = tk.Menu(
            self.quick_actions_menu,
            tearoff=0,
            font=FONT_UI,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            activebackground=ACCENT_BLUE,
            activeforeground="white",
        )
        self.quick_actions_menu.add_cascade(label="Live Data Rate", menu=self.live_rate_menu)
        self.quick_actions_menu.add_separator()
        # Group 2 — Low-Latency Wi-Fi Recovery
        self._qa_reconnect_wifi_idx = 3
        self.quick_actions_menu.add_command(
            label="Reconnect Wi-Fi",
            command=self.reconnect_low_latency_wifi,
            state="disabled",
        )
        self._qa_scan_unlock_idx = 4
        self.quick_actions_menu.add_command(
            label="Unlock Wi-Fi Scan (20s)",
            command=self.toggle_wifi_scan_unlock,
            state="disabled",
        )
        self.quick_actions_menu.add_separator()
        # Group 3 — ESP & Serial Actions
        self.quick_actions_menu.add_command(label="Flush Buffers", command=self.flush_com_fifo)
        self.quick_actions_menu.add_command(label="Reset ESP", command=self.reset_esp)
        self.quick_actions_menu.add_command(label="Query ESP", command=self.query_esp_settings)
        self.quick_actions_menu.add_separator()
        self.quick_actions_menu.add_checkbutton(
            label="Strict Lossless Mode (ECU Flashing)",
            variable=self.strict_mode_var,
            command=self.on_strict_mode_toggled,
        )
        self.quick_actions_menu.add_separator()
        # Group 4 — PC Host ESP Discovery Helper & Theme
        self.quick_actions_menu.add_command(
            label="Find & Connect ESP (PC Host)",
            command=self.find_esp_on_hotspot_action,
        )
        self._qa_find_esp_hotspot_idx = self.quick_actions_menu.index("end")
        self.quick_actions_menu.add_separator()
        self.theme_menu = tk.Menu(
            self.quick_actions_menu,
            tearoff=0,
            font=FONT_UI,
            bg=p["bg_card"],
            fg=p["fg_primary"],
            activebackground=p["accent_blue"],
            activeforeground="white",
        )
        self.theme_menu.add_radiobutton(
            label="Dark (Slate Midnight)",
            variable=self.theme_mode_var,
            value="dark",
            command=lambda: self.set_theme_mode("dark", persist=True),
        )
        self.theme_menu.add_radiobutton(
            label="Light (Slate Daylight)",
            variable=self.theme_mode_var,
            value="light",
            command=lambda: self.set_theme_mode("light", persist=True),
        )
        self.theme_menu.add_radiobutton(
            label="Follow Windows System",
            variable=self.theme_mode_var,
            value="system",
            command=lambda: self.set_theme_mode("system", persist=True),
        )
        self.quick_actions_menu.add_cascade(label="Theme", menu=self.theme_menu)
        self._rebuild_live_rate_submenu()

        self.quick_actions_btn = self._make_btn(
            left_frame, "Quick Actions \u25be", self.show_quick_actions_menu, kind="secondary", padx=10, pady=4
        )
        self.quick_actions_btn.pack(side='left', padx=(6, 0))

        center_frame = tk.Frame(bottom_card, bg=BG_CARD)
        center_frame.pack(side='left', expand=True)

        self.btn = self._make_btn(center_frame, "START BRIDGE", self.toggle, kind="success", padx=16, pady=4, width=18)
        self.btn.pack(side='left', padx=5)

        right_frame = tk.Frame(bottom_card, bg=BG_CARD)
        right_frame.pack(side='right')

        # Unified Network Mode Control: dark-slate [ ESP Host | PC Host ] pill switch + Activate/Deactivate button
        self.net_mode_action_btn = self._make_btn(
            right_frame,
            "Activate",
            self.toggle_selected_net_mode,
            kind="dark",
            padx=12,
            pady=4,
        )
        self.net_mode_action_btn.pack(side='right')

        self.net_mode_switch_frame = tag_widget_role(
            tk.Frame(
                right_frame,
                bg=p["switch_track_bg"],
                bd=0,
                relief="flat",
                highlightthickness=1,
                highlightbackground=p["switch_track_border"],
                padx=2,
                pady=2,
            ),
            "skip",
        )
        self.net_mode_switch_frame.pack(side='right', padx=(0, 6))

        self.mode_switch_wifi_btn = tk.Button(
            self.net_mode_switch_frame,
            text="ESP Host",
            command=lambda: self.select_net_mode("softap"),
            font=FONT_SMALL_BOLD,
            relief="flat",
            bd=0,
            padx=scale_px(9, s),
            pady=scale_px(3, s),
            cursor="hand2",
        )
        self.mode_switch_wifi_btn.pack(side='left')

        self.mode_switch_hotspot_btn = tk.Button(
            self.net_mode_switch_frame,
            text="PC Host",
            command=lambda: self.select_net_mode("hotspot"),
            font=FONT_SMALL_BOLD,
            relief="flat",
            bd=0,
            padx=scale_px(9, s),
            pady=scale_px(3, s),
            cursor="hand2",
        )
        self.mode_switch_hotspot_btn.pack(side='left', padx=(2, 0))
        attach_tooltip(
            self.mode_switch_wifi_btn,
            "ESP Host: ESP creates the Wi-Fi network (auto-configures ESP to AP mode & connects laptop)",
        )
        attach_tooltip(
            self.mode_switch_hotspot_btn,
            "PC Host: PC creates a 2.4 GHz Hotspot (auto-configures ESP to Station mode & finds its IP)",
        )
        self._update_net_mode_controls_ui()

    def _safe_ui(self, fn, delay_ms: int = 0):
        """Enqueue a UI callback for execution on the Tk main thread without touching Tcl from worker threads."""
        q = getattr(self, '_ui_queue', None)
        if q is not None:
            if delay_ms > 0:
                q.put_nowait(lambda f=fn, ms=delay_ms: self.root.after(ms, f))
            else:
                q.put_nowait(fn)

    def show_quick_actions_menu(self):
        """Pop up the bundled Quick Actions menu anchored above the Quick Actions button."""
        if not hasattr(self, 'quick_actions_menu') or not hasattr(self, 'quick_actions_btn'):
            return
        self._rebuild_live_rate_submenu()
        self._refresh_wifi_quick_actions_state()
        try:
            self.quick_actions_btn.update_idletasks()
            x = self.quick_actions_btn.winfo_rootx()
            req_h = self.quick_actions_menu.winfo_reqheight()
            btn_y = self.quick_actions_btn.winfo_rooty()
            y = (btn_y - req_h) if btn_y >= req_h else (btn_y + self.quick_actions_btn.winfo_height())
            self.quick_actions_menu.tk_popup(x, y)
        finally:
            try:
                self.quick_actions_menu.grab_release()
            except Exception:
                pass

    def _rebuild_live_rate_submenu(self):
        """Populate Quick Actions -> Live Data Rate submenu for the ESP's active PHY mode."""
        if not hasattr(self, 'live_rate_menu') or not self.live_rate_menu:
            return
        try:
            self.live_rate_menu.delete(0, tk.END)
            phy = getattr(self, '_esp_active_phy_mode', '11G') or '11G'
            cur_rate = (getattr(self, '_esp_active_rate', '12M') or '12M').upper()
            rate_choices = {
                '11G': [
                    ('6M', '6 Mbps (BPSK 1/2 — Max Stability)'),
                    ('9M', '9 Mbps (BPSK 3/4)'),
                    ('12M', '12 Mbps (QPSK 1/2 — Recommended)'),
                    ('18M', '18 Mbps (QPSK 3/4)'),
                    ('24M', '24 Mbps (16-QAM 1/2)'),
                    ('36M', '36 Mbps (16-QAM 3/4)'),
                    ('48M', '48 Mbps (64-QAM 2/3)'),
                    ('54M', '54 Mbps (64-QAM 3/4)'),
                    ('AUTO', 'Auto (Dynamic 1-54 Mbps)'),
                ],
                '11N': [
                    ('MCS0', 'MCS0 — 6.5 Mbps (Max Stability)'),
                    ('MCS1', 'MCS1 — 13 Mbps (Recommended)'),
                    ('MCS2', 'MCS2 — 19.5 Mbps'),
                    ('MCS3', 'MCS3 — 26 Mbps'),
                    ('MCS4', 'MCS4 — 39 Mbps'),
                    ('MCS5', 'MCS5 — 52 Mbps'),
                    ('MCS6', 'MCS6 — 58.5 Mbps'),
                    ('MCS7', 'MCS7 — 65 Mbps'),
                    ('MCS7S', 'MCS7S — 72.2 Mbps (Short-GI)'),
                    ('AUTO', 'Auto (Dynamic MCS0-MCS7)'),
                ],
                '11B': [
                    ('1M', '1 Mbps (DBPSK — Extreme Range)'),
                    ('2M', '2 Mbps (DQPSK — Long Range)'),
                    ('5.5M', '5.5 Mbps (CCK — Balanced)'),
                    ('11M', '11 Mbps (CCK — Recommended)'),
                    ('AUTO', 'Auto (Dynamic 1-11 Mbps)'),
                ],
            }.get(phy.upper(), [])
            for code, desc in rate_choices:
                prefix = "\u2713 " if code == cur_rate else "   "
                self.live_rate_menu.add_command(
                    label=f"{prefix}{desc}",
                    command=lambda r=code: self.apply_live_rf(rate_code=r, power_val=None, save_eeprom=False),
                )
        except Exception:
            pass

    def apply_live_rf(self, rate_code=None, power_val=None, save_eeprom: bool = False):
        """Send SET_LIVE_RF over TCP Port 24 to switch Data Rate and/or RF TX Power in real time
        (zero reboot, zero Wi-Fi drop, zero EEPROM flash stall unless save_eeprom=True).
        """
        host = self.esp_host_var.get().strip() or '192.168.4.1'
        r_tok = str(rate_code).strip().upper() if rate_code else "KEEP"
        p_tok = str(power_val).strip() if (power_val is not None and str(power_val).strip()) else "KEEP"
        cmd = f"SET_LIVE_RF {r_tok} {p_tok}" + (" SAVE" if save_eeprom else "")

        def _worker():
            try:
                if self.engine and self.engine.is_connected():
                    reply = self.engine.send_control_command(cmd, expect_prefix="OK", timeout=2.5)
                else:
                    reply = send_esp_control_command(host, cmd, timeout=2.5)
            except Exception as e:
                reply = f"ERR {e}"

            if reply and reply.startswith("OK LIVE_RF"):
                parsed = {}
                for m in re.finditer(r'([A-Z_]+)=([^,\s\r\n]+)', reply):
                    parsed[m.group(1)] = m.group(2)
                new_phy = parsed.get('PHY', self._esp_active_phy_mode).upper()
                new_rate = parsed.get('RATE', r_tok).upper()
                new_pwr = parsed.get('POWER', '')
                saved_flag = parsed.get('SAVED', '0') == '1'

                def _sync_ui():
                    self._esp_active_phy_mode = new_phy
                    self._esp_active_rate = new_rate
                    if hasattr(self, 'settings_dialog') and self.settings_dialog:
                        self.settings_dialog.sync_phy_and_rate_from_esp(new_phy, new_rate)
                    if new_pwr:
                        for val in [
                            '20.5 dBm (Max SNR - 82) [Recommended]',
                            '17.0 dBm (High - 68)',
                            '13.0 dBm (Medium - 52)',
                            '10.0 dBm (Low - 40)',
                        ]:
                            if f"- {new_pwr})" in val:
                                self.esp_tx_power_var.set(val)
                                break
                    self._rebuild_live_rate_submenu()

                self._safe_ui(_sync_ui)
                persist_note = "saved to EEPROM" if saved_flag else "live in RAM, no reboot"
                self.logger.info(
                    f"Live RF applied ({persist_note}): PHY={new_phy}, Rate={new_rate}, Power={new_pwr}",
                    extra={"category": log_helpers.SYS},
                )
            else:
                self.logger.warning(
                    f"Live RF change failed ({cmd}): {reply}",
                    extra={"category": log_helpers.WARN},
                )

        threading.Thread(target=_worker, daemon=True).start()

    def query_esp_settings(self):
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.query_esp_settings()

    def on_vcc_monitor_checkbox_changed(self):
        self.set_vcc_monitor(bool(self.vcc_monitor_var.get()), quiet_if_offline=False)

    def _on_bridge_session_connected(self):
        """Synchronize the user's saved VCC Check preference to the ESP whenever UDP connects."""
        desired = bool(self.vcc_monitor_enabled)
        cmd = "VCC_MON 1" if desired else "VCC_MON 0"
        eng = self.engine
        if not eng:
            return
        try:
            eng.send_control_command(cmd, expect_prefix="OK", timeout=2.0)
        except Exception as e:
            self.logger.debug(f"Auto-sync {cmd} on connect skipped: {e}")

    def set_vcc_monitor(self, target_enable: bool, quiet_if_offline: bool = False):
        target_enable = bool(target_enable)
        self.vcc_monitor_var.set(target_enable)
        self.vcc_monitor_enabled = target_enable
        if not target_enable:
            self._esp_vcc_summary = ""
            if self.engine:
                self.engine.esp_vcc_mv = 0
                self.engine.esp_vcc_min_mv = 0
        self.save_gui_settings()
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.update_vcc_status_ui()

        target_host = self.esp_host_var.get().strip() or '192.168.4.1'
        cmd = "VCC_MON 1" if target_enable else "VCC_MON 0"
        self.vcc_monitor_busy = True

        def _worker():
            ok = False
            err_msg = None
            try:
                if self.engine and self.engine.is_connected():
                    reply = self.engine.send_control_command(cmd, expect_prefix="OK", timeout=2.0)
                else:
                    reply = send_esp_control_command(target_host, cmd, timeout=2.0)
                ok = bool(reply and reply.upper().startswith("OK"))
                if not ok:
                    err_msg = str(reply)
            except Exception as e:
                err_msg = str(e)

            def _done():
                self.vcc_monitor_busy = False
                if ok:
                    state_txt = "ENABLED" if target_enable else "DISABLED (zero ADC jitter)"
                    self.logger.info(f"ESP VCC monitoring {state_txt}.", extra={"category": log_helpers.SYS})
                elif not quiet_if_offline:
                    self.logger.warning(
                        f"Saved VCC monitoring preference locally; ESP offline ({cmd}): {err_msg}",
                        extra={"category": log_helpers.WARN},
                    )
                if hasattr(self, 'settings_dialog') and self.settings_dialog:
                    self.settings_dialog.update_vcc_status_ui()

            self._safe_ui(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def get_disabled_wifi_options_csv(self) -> str:
        return ",".join(
            k for k, _, _ in LOW_LATENCY_WIFI_OPTIONS
            if not self.wifi_tuning_opt_vars[k].get()
        )

    def _load_wifi_option_results_from_backup(self, backup_path: str):
        if not backup_path or not os.path.isfile(backup_path):
            self.wifi_tuning_opt_results = {k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS}
            return
        try:
            with open(backup_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("Active") is True and isinstance(data.get("OptionResults"), dict):
                raw_res = data["OptionResults"]
                self.wifi_tuning_opt_results = {
                    k: str(raw_res.get(k, "")) for k, _, _ in LOW_LATENCY_WIFI_OPTIONS
                }
            elif isinstance(data, dict) and data.get("Active") is not True:
                self.wifi_tuning_opt_results = {k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS}
        except Exception:
            pass

    def restore_default_wifi_tuning_options(self):
        for k, var in self.wifi_tuning_opt_vars.items():
            var.set(True)
        self.save_gui_settings()
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.refresh_wifi_tuning_tab()
        self.logger.info("Restored all Low-Latency Wi-Fi optimization toggles to ON (default).", extra={"category": log_helpers.SYS})

    def reapply_wifi_tuning_mode(self):
        if self.wifi_tuning_busy or not self.wifi_tuning_active:
            return
        self.set_wifi_tuning_mode(True, reapply=True)

    def get_active_net_mode(self) -> str:
        """Return currently active network mode: 'hotspot', 'softap', or '' (normal Wi-Fi)."""
        if self.pc_hotspot_active:
            return "hotspot"
        if self.wifi_tuning_active:
            return "softap"
        return ""

    def select_net_mode(self, mode: str):
        """Toggle the bottom-bar mode switch between 'softap' (Low-Latency Wi-Fi) and 'hotspot' (PC Hotspot + LL)."""
        if mode not in ("softap", "hotspot"):
            return
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or getattr(self, '_wifi_reconnect_busy', False):
            return
        if self.net_mode_var.get() != mode:
            self.net_mode_var.set(mode)
            self.save_gui_settings()
        self._update_net_mode_controls_ui()

    def _update_net_mode_controls_ui(self):
        """Synchronize the dark-slate [ESP Host | PC Host] pill switch and Activate/Deactivate button."""
        selected = self.net_mode_var.get() if self.net_mode_var.get() in ("softap", "hotspot") else "softap"
        active = self.get_active_net_mode()
        busy = bool(
            self._mode_switch_busy
            or self.pc_hotspot_busy
            or self.wifi_tuning_busy
            or getattr(self, '_wifi_reconnect_busy', False)
        )
        sw_state = 'disabled' if busy else 'normal'
        p = self.get_active_theme_palette()
        unselected_bg = p["switch_unselected_bg"]
        unselected_hover = p["switch_unselected_hover"]
        unselected_fg = p["switch_unselected_fg"]
        active_dot_fg = p["switch_active_dot_fg"]
        if hasattr(self, 'net_mode_switch_frame') and self.net_mode_switch_frame:
            try:
                self.net_mode_switch_frame.config(
                    bg=p["switch_track_bg"],
                    highlightbackground=p["switch_track_border"],
                )
            except Exception:
                pass

        if hasattr(self, 'mode_switch_wifi_btn') and self.mode_switch_wifi_btn:
            wifi_sel = (selected == "softap")
            wifi_act = (active == "softap")
            wifi_lbl = "\u25cf ESP Host" if wifi_act else "ESP Host"
            if wifi_sel and wifi_act:
                wifi_bg, wifi_abg, wifi_fg = p["accent_teal"], p["accent_teal_active"], "white"
            elif wifi_sel:
                wifi_bg, wifi_abg, wifi_fg = p["accent_blue"], p["accent_blue_active"], "white"
            else:
                wifi_bg, wifi_abg = unselected_bg, unselected_hover
                wifi_fg = active_dot_fg if wifi_act else unselected_fg
            self.mode_switch_wifi_btn.config(
                text=wifi_lbl,
                bg=wifi_bg,
                activebackground=wifi_abg,
                fg=wifi_fg,
                activeforeground=wifi_fg,
                disabledforeground=wifi_fg,
                state=sw_state,
            )
        if hasattr(self, 'mode_switch_hotspot_btn') and self.mode_switch_hotspot_btn:
            hs_sel = (selected == "hotspot")
            hs_act = (active == "hotspot")
            hs_lbl = "\u25cf PC Host" if hs_act else "PC Host"
            if hs_sel and hs_act:
                hs_bg, hs_abg, hs_fg = p["accent_teal"], p["accent_teal_active"], "white"
            elif hs_sel:
                hs_bg, hs_abg, hs_fg = p["accent_blue"], p["accent_blue_active"], "white"
            else:
                hs_bg, hs_abg = unselected_bg, unselected_hover
                hs_fg = active_dot_fg if hs_act else unselected_fg
            self.mode_switch_hotspot_btn.config(
                text=hs_lbl,
                bg=hs_bg,
                activebackground=hs_abg,
                fg=hs_fg,
                activeforeground=hs_fg,
                disabledforeground=hs_fg,
                state=sw_state,
            )

        if hasattr(self, 'net_mode_action_btn') and self.net_mode_action_btn:
            if busy:
                busy_lbl = "Reconnecting..." if getattr(self, '_wifi_reconnect_busy', False) else "Working..."
                self.net_mode_action_btn.config(
                    text=busy_lbl,
                    bg=p["accent_amber"],
                    activebackground=p["accent_amber_active"],
                    fg="white",
                    disabledforeground="white",
                    state='disabled',
                )
            elif active == "softap" and selected == "softap" and getattr(self, '_wifi_scan_unlocked', False):
                rem = max(0, int(getattr(self, '_wifi_scan_unlock_remaining', 0)))
                self.net_mode_action_btn.config(
                    text=f"Scan ({rem}s)",
                    bg=p["accent_amber"],
                    activebackground=p["accent_amber_active"],
                    fg="white",
                    state='normal',
                )
            elif active and active == selected:
                self.net_mode_action_btn.config(
                    text="Deactivate",
                    bg=p["accent_teal"],
                    activebackground=p["accent_teal_active"],
                    fg="white",
                    state='normal',
                )
            elif active and active != selected:
                lbl = "Switch \u2192 PC Host" if selected == "hotspot" else "Switch \u2192 ESP Host"
                self.net_mode_action_btn.config(
                    text=lbl,
                    bg=p["accent_blue"],
                    activebackground=p["accent_blue_active"],
                    fg="white",
                    state='normal',
                )
            else:
                self.net_mode_action_btn.config(
                    text="Activate",
                    bg=p["btn_dark_bg"],
                    activebackground=p["btn_dark_active"],
                    fg="white",
                    state='normal',
                )

    def _update_wifi_tuning_btn_ui(self):
        self._update_net_mode_controls_ui()
        self._refresh_wifi_quick_actions_state()
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.refresh_wifi_tuning_tab()
            self.settings_dialog.update_pc_hotspot_ui()

    def _abort_wifi_scan_unlock(self):
        """Cancel any active 20s Wi-Fi scan unlock countdown WITHOUT calling -LockScan."""
        self._wifi_scan_relock_on_cancel = False
        if getattr(self, '_wifi_scan_unlock_cancel', None):
            self._wifi_scan_unlock_cancel.set()

    def _is_wifi_scan_lock_bypassed(self) -> bool:
        """Return True if wlan_autoconfig_lock was skipped/protected so scanning is not locked."""
        res = (getattr(self, 'wifi_tuning_opt_results', {}) or {}).get('wlan_autoconfig_lock', '')
        return res in ('Skipped (OFF)', 'Protected (Hotspot)')

    def _refresh_wifi_quick_actions_state(self):
        """Enable/disable Quick Actions Wi-Fi entries based on Low-Latency Wi-Fi & Hotspot state."""
        if not hasattr(self, 'quick_actions_menu'):
            return
        try:
            unlocked = bool(getattr(self, '_wifi_scan_unlocked', False))
            busy = bool(
                self.wifi_tuning_busy
                or getattr(self, '_wifi_reconnect_busy', False)
                or self.pc_hotspot_busy
                or getattr(self, '_mode_switch_busy', False)
            )
            eligible = bool(self.wifi_tuning_active and not self.pc_hotspot_active and not busy)
            can_reconnect = bool(eligible and not unlocked)
            can_scan_unlock = bool(
                (unlocked and not busy)
                or (eligible and not self._is_wifi_scan_lock_bypassed())
            )
            if hasattr(self, '_qa_reconnect_wifi_idx'):
                self.quick_actions_menu.entryconfig(
                    self._qa_reconnect_wifi_idx,
                    state=('normal' if can_reconnect else 'disabled'),
                )
            if hasattr(self, '_qa_scan_unlock_idx'):
                if unlocked:
                    rem = max(0, int(getattr(self, '_wifi_scan_unlock_remaining', 0)))
                    lbl = f"Lock Wi-Fi Scan Now ({rem}s)"
                else:
                    lbl = "Unlock Wi-Fi Scan (20s)"
                self.quick_actions_menu.entryconfig(
                    self._qa_scan_unlock_idx,
                    label=lbl,
                    state=('normal' if can_scan_unlock else 'disabled'),
                )
            mode_state = 'disabled' if busy else 'normal'
            if hasattr(self, '_qa_find_esp_hotspot_idx'):
                self.quick_actions_menu.entryconfig(self._qa_find_esp_hotspot_idx, state=mode_state)
        except Exception:
            pass

    def _run_wifi_scan_script_action(self, flag_arg: str, extra_args=None, timeout_s: int = 20):
        """Run a fast, zero-adapter-restart action (-UnlockScan, -LockScan, -Reconnect) on wifi_tuning_mode.ps1."""
        script_path = get_wifi_tuning_script_path()
        if not script_path:
            return -1, "Missing wifi_tuning_mode.ps1"
        backup_path = get_wifi_tuning_backup_path()
        creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        is_admin = False
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False

        extra = list(extra_args or [])
        if is_admin:
            cmd = [
                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", script_path, flag_arg, "-BackupFile", backup_path,
            ] + extra
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, creationflags=creation_flags)
            return res.returncode, ((res.stdout or "") + "\n" + (res.stderr or "")).strip()

        extra_ps = " ".join(_ps_quote(a) for a in extra)
        arg_tail = f" {extra_ps}" if extra_ps else ""
        elevated_body = f"& {_ps_quote(script_path)} {flag_arg} -BackupFile {_ps_quote(backup_path)}{arg_tail}; exit $LASTEXITCODE"
        res = _run_elevated_powershell(elevated_body, timeout_s=timeout_s + 5)
        return res.returncode, ((res.stdout or "") + "\n" + (res.stderr or "")).strip()

    @staticmethod
    def _query_current_wifi_ssid():
        """Return `(connected: bool, ssid: str)` from `netsh wlan show interfaces` without elevation."""
        try:
            flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
            res = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True, text=True, timeout=3, creationflags=flags,
            )
            state_conn = False
            ssid = ""
            for line in (res.stdout or "").splitlines():
                if re.match(r"^\s*State\s*:\s*connected\b", line, re.IGNORECASE):
                    state_conn = True
                elif re.match(r"^\s*SSID\s*:\s*(.+)$", line, re.IGNORECASE) and not re.match(r"^\s*BSSID", line, re.IGNORECASE):
                    ssid = line.split(":", 1)[1].strip()
            return state_conn, ssid
        except Exception:
            return False, ""

    def reconnect_low_latency_wifi(self, auto: bool = False):
        """Temporarily unlock Wi-Fi scan, reconnect to the locked ESP SSID, and immediately re-lock scan
        without turning off Low-Latency Wi-Fi or restarting the Wi-Fi adapter.
        No-op when Low-Latency Wi-Fi is OFF, PC Hotspot is ON/busy, or scan unlock is already active.
        """
        if (
            not self.wifi_tuning_active
            or self.wifi_tuning_busy
            or self._wifi_reconnect_busy
            or self._wifi_scan_unlocked
            or self.pc_hotspot_active
            or self.pc_hotspot_busy
            or self._mode_switch_busy
        ):
            return

        self._wifi_reconnect_busy = True
        self._safe_ui(self._update_wifi_tuning_btn_ui)

        def _worker():
            prefix = "[Auto Wi-Fi Reconnect]" if auto else "[Wi-Fi Reconnect]"
            try:
                if auto:
                    conn_now, cur_ssid = self._query_current_wifi_ssid()
                    if conn_now and cur_ssid:
                        return
                    self.logger.warning(
                        f"{prefix} Windows Wi-Fi disconnected while Low-Latency mode is ON — reconnecting to locked SSID...",
                        extra={"category": log_helpers.WARN},
                    )
                else:
                    self.logger.info(
                        f"{prefix} Temporarily unlocking scan to reconnect locked Wi-Fi SSID (keeping Low-Latency mode ON)...",
                        extra={"category": log_helpers.SYS},
                    )

                rc, out = self._run_wifi_scan_script_action("-Reconnect", timeout_s=22)
                if rc == 0:
                    self.logger.info(
                        f"{prefix} Reconnected and re-locked Wi-Fi scanning (zero adapter restart).",
                        extra={"category": log_helpers.SYS},
                    )
                else:
                    self.logger.warning(
                        f"{prefix} Could not reconnect automatically (rc={rc}). Use 'Quick Actions -> Unlock Wi-Fi Scan (20s)' to choose a network manually.",
                        extra={"category": log_helpers.WARN},
                    )
            except Exception as e:
                self.logger.warning(f"{prefix} Error: {e}", extra={"category": log_helpers.WARN})
            finally:
                self._wifi_reconnect_busy = False
                self._safe_ui(self._update_wifi_tuning_btn_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def toggle_wifi_scan_unlock(self, duration_s: int = 20):
        """Temporarily unlock Windows Wi-Fi scanning (autoconfig=yes) so networks appear in the Windows tray
        while keeping all Low-Latency Wi-Fi driver/power tweaks ON, then auto-relock on connect or timeout.
        No-op when Low-Latency Wi-Fi is OFF, PC Hotspot is ON/busy, or scan lock was disabled.
        """
        if self.wifi_tuning_busy or self._wifi_reconnect_busy or self.pc_hotspot_busy or self._mode_switch_busy:
            return
        if self._wifi_scan_unlocked:
            # User clicked "Lock Wi-Fi Scan Now" -> end countdown immediately and relock
            self._wifi_scan_relock_on_cancel = True
            self._wifi_scan_unlock_cancel.set()
            return
        if (
            not self.wifi_tuning_active
            or self.pc_hotspot_active
            or self._is_wifi_scan_lock_bypassed()
        ):
            return

        self._wifi_scan_relock_on_cancel = True
        self._wifi_scan_unlock_cancel.clear()
        self._wifi_scan_unlocked = True
        self._wifi_scan_unlock_remaining = int(duration_s)
        self._safe_ui(self._update_wifi_tuning_btn_ui)

        def _worker():
            try:
                was_conn, orig_ssid = self._query_current_wifi_ssid()
                rc, _ = self._run_wifi_scan_script_action("-UnlockScan", timeout_s=12)
                if rc != 0:
                    self.logger.warning("Failed to unlock Wi-Fi scan (autoconfig=yes).", extra={"category": log_helpers.WARN})
                    return

                self.logger.info(
                    f"Wi-Fi scan UNLOCKED for {duration_s}s (Low-Latency driver/power tweaks stay ON). "
                    "Connect via Windows Wi-Fi tray — auto-relocking once connected or when timer ends.",
                    extra={"category": log_helpers.SYS},
                )

                elapsed = 0
                connect_grace = 0
                while elapsed < duration_s and not self._wifi_scan_unlock_cancel.is_set():
                    self._wifi_scan_unlock_remaining = max(0, duration_s - elapsed)
                    self._safe_ui(self._update_wifi_tuning_btn_ui)
                    self._wifi_scan_unlock_cancel.wait(1.0)
                    if self._wifi_scan_unlock_cancel.is_set():
                        break
                    elapsed += 1
                    if elapsed >= 2:
                        now_conn, now_ssid = self._query_current_wifi_ssid()
                        # Auto-relock early once a disconnected PC reconnects (or user switched SSID)
                        if now_conn and now_ssid and ((not was_conn) or (now_ssid != orig_ssid)):
                            connect_grace += 1
                            if connect_grace >= 2:
                                self.logger.info(
                                    f"Connected to '{now_ssid}' — re-locking Wi-Fi scan now.",
                                    extra={"category": log_helpers.SYS},
                                )
                                break
                        else:
                            connect_grace = 0

                if (
                    self._wifi_scan_relock_on_cancel
                    and self.wifi_tuning_active
                    and not self.wifi_tuning_busy
                    and not self.pc_hotspot_active
                    and not self.pc_hotspot_busy
                ):
                    rc_lock, _ = self._run_wifi_scan_script_action("-LockScan", timeout_s=12)
                    if rc_lock == 0:
                        _, final_ssid = self._query_current_wifi_ssid()
                        ssid_note = f" onto '{final_ssid}'" if final_ssid else ""
                        self.logger.info(
                            f"Wi-Fi scan RE-LOCKED{ssid_note} (Low-Latency Wi-Fi active).",
                            extra={"category": log_helpers.SYS},
                        )
                    else:
                        self.logger.warning("Could not re-lock Wi-Fi scan automatically.", extra={"category": log_helpers.WARN})
            except Exception as e:
                self.logger.warning(f"Wi-Fi scan unlock error: {e}", extra={"category": log_helpers.WARN})
            finally:
                self._wifi_scan_unlocked = False
                self._wifi_scan_unlock_remaining = 0
                self._wifi_scan_unlock_cancel.clear()
                self._safe_ui(self._update_wifi_tuning_btn_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def refresh_wifi_tuning_status(self, check_startup_recovery=False):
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
                script_p = get_wifi_tuning_script_path()
                if script_p:
                    try:
                        creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                        proc = subprocess.run(
                            [
                                "powershell.exe",
                                "-NoProfile",
                                "-ExecutionPolicy", "Bypass",
                                "-File", script_p,
                                "-Status",
                                "-BackupFile", backup_path,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=4,
                            creationflags=creation_flags,
                        )
                        out = (proc.stdout or "")
                        if "STATUS: ACTIVE" in out:
                            is_active = True
                    except Exception:
                        pass

            if not (self.wifi_tuning_busy or self.pc_hotspot_busy or self._mode_switch_busy):
                self.wifi_tuning_active = is_active
                self._load_wifi_option_results_from_backup(backup_path)
                self._safe_ui(self._update_wifi_tuning_btn_ui)

            if check_startup_recovery and is_active and not (self.wifi_tuning_busy or self.pc_hotspot_busy or self._mode_switch_busy):
                def _prompt_recovery():
                    self.logger.warning(
                        "[Low-Latency Wi-Fi] Detected active Low-Latency Wi-Fi profile from a previous session.",
                        extra={"category": log_helpers.WARN}
                    )
                    restore = messagebox.askyesno(
                        "Low-Latency Wi-Fi Recovery",
                        "Low-Latency Wi-Fi optimizations were left ACTIVE from a previous session (or after an unexpected exit).\n\n"
                        "Would you like to restore normal Wi-Fi settings now?"
                    )
                    if restore:
                        self.set_wifi_tuning_mode(False)

                self._safe_ui(_prompt_recovery, delay_ms=150)

        threading.Thread(target=_query, daemon=True).start()

    def toggle_wifi_tuning_mode(self):
        if self.wifi_tuning_busy or self.pc_hotspot_busy or self._wifi_reconnect_busy or self._mode_switch_busy:
            return
        self.set_wifi_tuning_mode(not self.wifi_tuning_active)

    def set_wifi_tuning_mode(self, target_enable, reapply=False):
        if self.wifi_tuning_busy or self.pc_hotspot_busy or self._wifi_reconnect_busy or self._mode_switch_busy:
            return
        if getattr(self, '_wifi_scan_unlocked', False):
            self._abort_wifi_scan_unlock()
        script_path = get_wifi_tuning_script_path()
        if not script_path:
            messagebox.showerror("Missing Script", "Could not locate wifi_tuning_mode.ps1.")
            return

        self.save_gui_settings()
        disabled_csv = self.get_disabled_wifi_options_csv() if target_enable else ""
        action_flag = "-Enable" if target_enable else "-Disable"
        action_label = "Re-applying" if reapply else ("Enabling" if target_enable else "Disabling")
        backup_path = get_wifi_tuning_backup_path()

        self.wifi_tuning_busy = True
        self._update_wifi_tuning_btn_ui()

        def _worker():
            self.logger.debug(
                f"{action_label} Low-Latency Wi-Fi ({os.path.basename(script_path)} {action_flag})...",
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

                def _run_ps_direct(flag_arg, dis_csv, skip_hs_restart=False):
                    nonlocal final_state_parsed
                    cmd_args = [
                        "powershell.exe",
                        "-NoProfile",
                        "-ExecutionPolicy", "Bypass",
                        "-File", script_path,
                        flag_arg,
                        "-BackupFile", backup_path,
                    ]
                    if dis_csv:
                        cmd_args.extend(["-DisabledOptions", dis_csv])
                    if skip_hs_restart:
                        cmd_args.append("-SkipHotspotRestart")
                    proc = subprocess.Popen(
                        cmd_args,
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
                            if clean.startswith("OPTION_STATUS:") and "=" in clean:
                                k_v = clean[len("OPTION_STATUS:"):].split("=", 1)
                                opt_k, opt_v = k_v[0].strip(), k_v[1].strip()
                                if opt_k in self.wifi_tuning_opt_results:
                                    self.wifi_tuning_opt_results[opt_k] = opt_v
                                continue
                            if clean.startswith("FINAL_STATE:"):
                                final_state_parsed = "ACTIVE" in clean and "INACTIVE" not in clean
                                continue
                            if clean.startswith("[ERROR]"):
                                error_lines.append(clean)
                                self.logger.error(f"[Low-Latency Wi-Fi] {clean}", extra={"category": log_helpers.ERR})
                            else:
                                self.logger.debug(f"[Low-Latency Wi-Fi] {clean}", extra={"category": log_helpers.SYS})
                    return proc.wait()

                if is_admin:
                    if reapply:
                        rc = _run_ps_direct("-Disable", "", skip_hs_restart=True)
                        if rc == 0:
                            rc = _run_ps_direct("-Enable", disabled_csv)
                    else:
                        rc = _run_ps_direct(action_flag, disabled_csv)
                else:
                    self.logger.info(
                        "[Low-Latency Wi-Fi] Requesting Administrator elevation (UAC)...",
                        extra={"category": log_helpers.SYS}
                    )
                    dis_arg = f" -DisabledOptions {_ps_quote(disabled_csv)}" if disabled_csv else ""
                    if reapply:
                        elevated_body = (
                            f"& {_ps_quote(script_path)} -Disable -SkipHotspotRestart -BackupFile {_ps_quote(backup_path)}; "
                            f"if ($LASTEXITCODE -eq 0) {{ & {_ps_quote(script_path)} -Enable -BackupFile {_ps_quote(backup_path)}{dis_arg} }}; "
                            f"exit $LASTEXITCODE"
                        )
                    else:
                        elevated_body = (
                            f"& {_ps_quote(script_path)} {action_flag} -BackupFile {_ps_quote(backup_path)}{dis_arg}; "
                            f"exit $LASTEXITCODE"
                        )
                    res = _run_elevated_powershell(elevated_body)
                    rc = res.returncode

                if final_state_parsed is not None:
                    self.wifi_tuning_active = final_state_parsed
                elif rc == 0:
                    self.wifi_tuning_active = target_enable

                self._load_wifi_option_results_from_backup(backup_path)
                if rc == 0:
                    if self.pc_hotspot_active:
                        hs_st = _read_pc_hotspot_state_json(get_pc_hotspot_state_path())
                        if hs_st.get("LoopbackTouched") and not self._ncsi_responder:
                            self._start_offline_ncsi_responder()
                    if self.wifi_tuning_active:
                        applied_n = sum(1 for v in self.wifi_tuning_opt_results.values() if v.lower().startswith("applied"))
                        already_n = sum(1 for v in self.wifi_tuning_opt_results.values() if "already" in v.lower())
                        parts = []
                        if applied_n:
                            parts.append(f"{applied_n} applied")
                        if already_n:
                            parts.append(f"{already_n} already set")
                        detail = f" ({', '.join(parts)})" if parts else ""
                        self.logger.info(
                            f"Low-Latency Wi-Fi: ON{detail}",
                            extra={"category": log_helpers.SYS}
                        )
                    else:
                        self.logger.info(
                            "Low-Latency Wi-Fi: OFF (normal Wi-Fi restored)",
                            extra={"category": log_helpers.SYS}
                        )
                else:
                    err_msg = "\n".join(error_lines) if error_lines else f"Script exited with code {rc}."
                    self.logger.error(
                        f"Low-Latency Wi-Fi {action_label.lower()} failed: {err_msg}",
                        extra={"category": log_helpers.ERR}
                    )
                    self._safe_ui(lambda m=err_msg: messagebox.showwarning("Low-Latency Wi-Fi", m))
            except Exception as e:
                self.logger.error(f"Failed to toggle Low-Latency Wi-Fi: {e}", extra={"category": log_helpers.ERR})
            finally:
                self.wifi_tuning_busy = False
                self._safe_ui(self._update_wifi_tuning_btn_ui)
                if final_state_parsed is None or rc != 0:
                    self.refresh_wifi_tuning_status(check_startup_recovery=False)

        threading.Thread(target=_worker, daemon=True).start()

    def _update_pc_hotspot_btn_ui(self):
        self._update_net_mode_controls_ui()
        self._refresh_wifi_quick_actions_state()
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.update_pc_hotspot_ui()

    def copy_pc_hotspot_to_esp_sta(self):
        """Copy PC Mobile Hotspot credentials into ESP Wi-Fi & RF Station settings and switch to that tab."""
        ssid = self.pc_hotspot_ssid_var.get().strip()
        pw = self.pc_hotspot_pass_var.get().strip()
        parent_win = (
            self.settings_dialog.win
            if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
            else self.root
        )
        if not ssid:
            messagebox.showwarning("PC Hotspot", "Please enter a PC Hotspot SSID first.", parent=parent_win)
            return
        if len(pw) < 8:
            messagebox.showwarning("PC Hotspot", "Hotspot WPA2 password must be at least 8 characters.", parent=parent_win)
            return

        self.esp_sta_ssid_var.set(ssid)
        self.esp_sta_pass_var.set(pw)
        self.esp_wifi_mode_var.set('STA')
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.on_esp_mode_change()
            if getattr(self.settings_dialog, 'notebook', None):
                try:
                    self.settings_dialog.notebook.select(2)
                except Exception:
                    pass
        self.logger.info(
            f"Copied PC Hotspot credentials ('{ssid}') to ESP Station config.",
            extra={"category": log_helpers.SYS},
        )

    def _start_offline_ncsi_responder(self):
        self._stop_offline_ncsi_responder()
        try:
            resp = OfflineNcsiResponder("10.254.254.1", dns_port=53, http_port=80)
            resp.start()
            self._ncsi_responder = resp
        except Exception:
            self._ncsi_responder = None

    def _stop_offline_ncsi_responder(self):
        if getattr(self, "_ncsi_responder", None):
            try:
                self._ncsi_responder.stop()
            except Exception:
                pass
            self._ncsi_responder = None

    def _run_network_teardown_sync(self, disable_hotspot: bool, disable_low_latency: bool, timeout_s: int = 45):
        """Synchronously tear down active PC Hotspot / Loopback adapter and/or Low-Latency Wi-Fi."""
        if not disable_hotspot and not disable_low_latency:
            return 0
        if disable_hotspot:
            self._stop_offline_ncsi_responder()
        hs_script = get_pc_hotspot_script_path()
        hs_state = get_pc_hotspot_state_path()
        wt_script = get_wifi_tuning_script_path()
        wt_backup = get_wifi_tuning_backup_path()
        creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)

        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False

        rc = 0
        hs_rc = 0
        wt_rc = 0
        if is_admin:
            if disable_hotspot and disable_low_latency and wt_script and hs_script:
                # Combined teardown fast path: restore Low-Latency Wi-Fi FIRST (-SkipHotspotRestart)
                # in a single PowerShell process so its adapter restart also tears down Mobile Hotspot
                # cleanly (~2 s instead of waiting ~15 s in StopTetheringAsync), then run pc_hotspot -Disable
                # to finalize state/loopback/firewall cleanup (and StopTetheringAsync only if still On).
                combined_cmd = (
                    f"& {_ps_quote(wt_script)} -Disable -SkipHotspotRestart -BackupFile {_ps_quote(wt_backup)}; "
                    f"$wtRc = $LASTEXITCODE; "
                    f"& {_ps_quote(hs_script)} -Disable -StateFile {_ps_quote(hs_state)} -WifiBackupFile {_ps_quote(wt_backup)}; "
                    f"$hsRc = $LASTEXITCODE; "
                    f"Write-Host \"TEARDOWN_RC:WT=$wtRc;HS=$hsRc\"; "
                    f"if ($wtRc -ne 0) {{ exit $wtRc }} else {{ exit $hsRc }}"
                )
                res = subprocess.run(
                    [
                        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-Command", combined_cmd,
                    ],
                    capture_output=True, text=True, timeout=timeout_s, creationflags=creation_flags,
                )
                rc = res.returncode
                wt_rc = rc
                hs_rc = rc
                for line in (res.stdout or "").splitlines():
                    if line.startswith("TEARDOWN_RC:"):
                        try:
                            parts = dict(p.split("=", 1) for p in line.split(":", 1)[1].split(";") if "=" in p)
                            wt_rc = int(parts.get("WT", rc))
                            hs_rc = int(parts.get("HS", rc))
                        except Exception:
                            pass
            else:
                if disable_hotspot and hs_script:
                    res = subprocess.run(
                        [
                            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", hs_script, "-Disable", "-StateFile", hs_state, "-WifiBackupFile", wt_backup,
                        ],
                        capture_output=True, text=True, timeout=timeout_s, creationflags=creation_flags,
                    )
                    hs_rc = res.returncode
                    rc = hs_rc
                if disable_low_latency and wt_script:
                    res2 = subprocess.run(
                        [
                            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", wt_script, "-Disable", "-BackupFile", wt_backup,
                        ],
                        capture_output=True, text=True, timeout=timeout_s, creationflags=creation_flags,
                    )
                    wt_rc = res2.returncode
                    if wt_rc != 0:
                        rc = wt_rc
        else:
            cmds = []
            if disable_low_latency and wt_script:
                skip_arg = " -SkipHotspotRestart" if disable_hotspot else ""
                cmds.append(f"& {_ps_quote(wt_script)} -Disable{skip_arg} -BackupFile {_ps_quote(wt_backup)}")
            if disable_hotspot and hs_script:
                cmds.append(f"& {_ps_quote(hs_script)} -Disable -StateFile {_ps_quote(hs_state)} -WifiBackupFile {_ps_quote(wt_backup)}")
            if cmds:
                elevated_body = "; ".join(cmds) + "; exit $LASTEXITCODE"
                res = _run_elevated_powershell(elevated_body, timeout_s=timeout_s + 15)
                rc = res.returncode
                hs_rc = rc
                wt_rc = rc

        if disable_hotspot and hs_rc == 0:
            self.pc_hotspot_active = False
        if disable_low_latency and wt_rc == 0:
            self.wifi_tuning_active = False
            self.wifi_tuning_opt_results = {k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS}
        return rc

    def _detect_stranded_states(self):
        """Return (hotspot_stranded_or_active, low_latency_active, hs_status_info)."""
        hs_state_path = get_pc_hotspot_state_path()
        hs_script = get_pc_hotspot_script_path()
        hs_state_active = False
        hs_loopback_touched = False
        try:
            if os.path.isfile(hs_state_path):
                with open(hs_state_path, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    hs_state_active = bool(d.get("Active") is True)
                    hs_loopback_touched = bool(d.get("LoopbackTouched") is True)
        except Exception:
            pass

        hs_info = {"active": hs_state_active, "ssid": "", "pass": "", "ip": "192.168.137.1", "loopback": False}
        if hs_script:
            try:
                creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                proc = subprocess.run(
                    [
                        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", hs_script, "-Status", "-StateFile", hs_state_path,
                    ],
                    capture_output=True, text=True, timeout=6, creationflags=creation_flags,
                )
                for line in (proc.stdout or "").splitlines():
                    s = line.strip()
                    if s.startswith("HOTSPOT_STATUS:"):
                        hs_info["active"] = ("ACTIVE" in s and "INACTIVE" not in s)
                    elif s.startswith("HOTSPOT_IP:"):
                        val = s.split(":", 1)[1].strip()
                        if val:
                            hs_info["ip"] = val
                    elif s.startswith("HOTSPOT_SSID:"):
                        hs_info["ssid"] = s.split(":", 1)[1].strip()
                    elif s.startswith("HOTSPOT_PASS:"):
                        hs_info["pass"] = s.split(":", 1)[1].strip()
                    elif s.startswith("LOOPBACK_ACTIVE:"):
                        hs_info["loopback"] = ("true" in s.lower())
            except Exception:
                pass

        wt_backup = get_wifi_tuning_backup_path()
        wt_script = get_wifi_tuning_script_path()
        ll_active = False
        try:
            if os.path.isfile(wt_backup):
                with open(wt_backup, "r", encoding="utf-8-sig") as f:
                    wb = json.load(f)
                if isinstance(wb, dict) and wb.get("Active") is True:
                    ll_active = True
        except Exception:
            pass
        if not ll_active and wt_script:
            try:
                creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                proc = subprocess.run(
                    [
                        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", wt_script, "-Status", "-BackupFile", wt_backup,
                    ],
                    capture_output=True, text=True, timeout=4, creationflags=creation_flags,
                )
                if "STATUS: ACTIVE" in (proc.stdout or ""):
                    ll_active = True
            except Exception:
                pass

        hs_stranded = bool(hs_state_active or hs_loopback_touched or hs_info["loopback"])
        return hs_stranded, ll_active, hs_info

    def check_startup_network_modes(self, check_recovery=True):
        """Sync initial PC Hotspot & Low-Latency Wi-Fi states and recover from any prior crash."""
        def _worker():
            hs_stranded, ll_active, hs_info = self._detect_stranded_states()
            wt_backup = get_wifi_tuning_backup_path()
            self.wifi_tuning_active = ll_active
            self.pc_hotspot_active = bool(hs_info.get("active"))
            if hs_info.get("ip"):
                self.pc_hotspot_ip = hs_info["ip"]
            self._load_wifi_option_results_from_backup(wt_backup)

            def _sync_ui():
                if not self._pc_hotspot_custom_saved:
                    if not self.pc_hotspot_ssid_var.get().strip() and hs_info.get("ssid"):
                        self.pc_hotspot_ssid_var.set(hs_info["ssid"])
                    if not self.pc_hotspot_pass_var.get().strip() and hs_info.get("pass"):
                        self.pc_hotspot_pass_var.set(hs_info["pass"])
                if self.pc_hotspot_active:
                    self.net_mode_var.set("hotspot")
                elif self.wifi_tuning_active:
                    self.net_mode_var.set("softap")
                self._update_wifi_tuning_btn_ui()
                self._update_pc_hotspot_btn_ui()

            self._safe_ui(_sync_ui)

            if check_recovery and (ll_active or hs_stranded):
                def _prompt_recovery():
                    items = []
                    if hs_stranded or self.pc_hotspot_active:
                        items.append("PC Hotspot / Loopback Adapter")
                    if ll_active:
                        items.append("Low-Latency Wi-Fi")
                    joined = " and ".join(items)
                    self.logger.warning(
                        f"[Recovery] Detected active {joined} from a previous session.",
                        extra={"category": log_helpers.WARN},
                    )
                    restore = messagebox.askyesno(
                        "Network Mode Recovery",
                        f"{joined} remained ACTIVE from a previous session (or after an unexpected exit).\n\n"
                        "Would you like to turn them OFF and restore normal Wi-Fi / disable the loopback adapter now?",
                    )
                    if restore:
                        self.pc_hotspot_busy = bool(hs_stranded or self.pc_hotspot_active)
                        self.wifi_tuning_busy = bool(ll_active)
                        self._update_pc_hotspot_btn_ui()
                        self._update_wifi_tuning_btn_ui()

                        def _do_recover():
                            try:
                                self._run_network_teardown_sync(
                                    disable_hotspot=bool(hs_stranded or self.pc_hotspot_active),
                                    disable_low_latency=bool(ll_active),
                                )
                                self.logger.info(
                                    f"Recovered and restored normal Windows settings ({joined} -> OFF).",
                                    extra={"category": log_helpers.SYS},
                                )
                            finally:
                                self.pc_hotspot_busy = False
                                self.wifi_tuning_busy = False
                                self._safe_ui(self._update_pc_hotspot_btn_ui)
                                self._safe_ui(self._update_wifi_tuning_btn_ui)

                        threading.Thread(target=_do_recover, daemon=True).start()

                self._safe_ui(_prompt_recovery, delay_ms=150)

        threading.Thread(target=_worker, daemon=True).start()

    def toggle_pc_hotspot(self):
        if self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy or self._mode_switch_busy:
            return
        self.set_pc_hotspot(not self.pc_hotspot_active)

    def set_pc_hotspot(self, target_enable: bool):
        if self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy or self._mode_switch_busy:
            return
        if getattr(self, '_wifi_scan_unlocked', False):
            self._abort_wifi_scan_unlock()
        hs_script = get_pc_hotspot_script_path()
        if not hs_script:
            messagebox.showerror("Missing Script", "Could not locate pc_hotspot_mode.ps1.")
            return

        ssid = self.pc_hotspot_ssid_var.get().strip() or "UART_Bridge_PC"
        pw = self.pc_hotspot_pass_var.get().strip() or "12345678"
        if target_enable:
            if len(ssid) > 32:
                messagebox.showwarning("PC Hotspot", "Hotspot SSID cannot exceed 32 characters.")
                return
            if len(pw) < 8 or len(pw) > 63:
                messagebox.showwarning("PC Hotspot", "Hotspot WPA2 password must be 8 to 63 characters.")
                return
            if not self.pc_hotspot_ssid_var.get().strip():
                self.pc_hotspot_ssid_var.set(ssid)
            if not self.pc_hotspot_pass_var.get().strip():
                self.pc_hotspot_pass_var.set(pw)

        hs_state = get_pc_hotspot_state_path()
        wt_script = get_wifi_tuning_script_path()
        wt_backup = get_wifi_tuning_backup_path()

        also_disable_ll = False
        if not target_enable:
            also_disable_ll = bool(self.wifi_tuning_active)
            if not also_disable_ll and os.path.isfile(wt_backup):
                try:
                    with open(wt_backup, "r", encoding="utf-8-sig") as f:
                        wb = json.load(f)
                    if isinstance(wb, dict) and wb.get("Active") is True:
                        also_disable_ll = True
                except Exception:
                    pass

        self.pc_hotspot_busy = True
        if also_disable_ll:
            self.wifi_tuning_busy = True
        self._update_pc_hotspot_btn_ui()
        if also_disable_ll:
            self._update_wifi_tuning_btn_ui()

        def _worker():
            action_label = "Enabling" if target_enable else "Disabling"
            self.logger.debug(
                f"{action_label} 2.4 GHz Offline PC Hotspot"
                + (" & restoring Low-Latency Wi-Fi..." if also_disable_ll else "..."),
                extra={"category": log_helpers.SYS},
            )
            final_hs_state = None
            error_lines = []
            try:
                creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                try:
                    is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
                except Exception:
                    is_admin = False

                if target_enable:
                    if is_admin:
                        proc = subprocess.Popen(
                            [
                                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                                "-File", hs_script, "-Enable", "-Ssid", ssid, "-Password", pw,
                                "-StateFile", hs_state, "-WifiBackupFile", wt_backup,
                            ],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, creationflags=creation_flags,
                        )
                        if proc.stdout:
                            for line in proc.stdout:
                                clean = line.strip()
                                if not clean:
                                    continue
                                if clean.startswith("HOTSPOT_IP:"):
                                    self.pc_hotspot_ip = clean.split(":", 1)[1].strip() or "192.168.137.1"
                                elif clean.startswith("FINAL_STATE:"):
                                    final_hs_state = ("ACTIVE" in clean and "INACTIVE" not in clean)
                                elif clean.startswith("[ERROR]"):
                                    error_lines.append(clean)
                                    self.logger.error(f"[PC Hotspot] {clean}", extra={"category": log_helpers.ERR})
                                else:
                                    self.logger.debug(f"[PC Hotspot] {clean}", extra={"category": log_helpers.SYS})
                        rc = proc.wait()
                    else:
                        self.logger.info("[PC Hotspot] Requesting Administrator elevation (UAC)...", extra={"category": log_helpers.SYS})
                        elevated_body = (
                            f"& {_ps_quote(hs_script)} -Enable -Ssid {_ps_quote(ssid)} -Password {_ps_quote(pw)} "
                            f"-StateFile {_ps_quote(hs_state)} -WifiBackupFile {_ps_quote(wt_backup)}; exit $LASTEXITCODE"
                        )
                        res = _run_elevated_powershell(elevated_body)
                        rc = res.returncode
                    if final_hs_state is not None:
                        self.pc_hotspot_active = final_hs_state
                    elif rc == 0:
                        self.pc_hotspot_active = True

                    self._load_wifi_option_results_from_backup(wt_backup)
                    hs_state_data = _read_pc_hotspot_state_json(hs_state)
                    if rc == 0 and self.pc_hotspot_active:
                        if hs_state_data.get("HotspotIp"):
                            self.pc_hotspot_ip = hs_state_data["HotspotIp"]
                        if hs_state_data.get("LoopbackTouched"):
                            self._start_offline_ncsi_responder()
                        self.logger.info(
                            f"PC Hotspot ACTIVE (SSID: '{ssid}', Gateway: {self.pc_hotspot_ip}, Band: 2.4 GHz).",
                            extra={"category": log_helpers.SYS},
                        )
                    else:
                        if not error_lines:
                            last_err = str(hs_state_data.get("LastError", "") or "").strip()
                            if last_err:
                                error_lines.append(last_err)
                        err_msg = "\n".join(error_lines) if error_lines else f"Script exited with code {rc}."
                        self.logger.error(f"PC Hotspot enable failed: {err_msg}", extra={"category": log_helpers.ERR})
                        self._safe_ui(lambda m=err_msg: messagebox.showwarning("PC Hotspot", m))
                else:
                    rc = self._run_network_teardown_sync(
                        disable_hotspot=True,
                        disable_low_latency=also_disable_ll,
                    )
                    if rc == 0:
                        msg = (
                            "PC Hotspot and Low-Latency Wi-Fi are now OFF (loopback disabled & normal Wi-Fi restored)."
                            if also_disable_ll
                            else "PC Hotspot is now OFF (loopback adapter disabled)."
                        )
                        self.logger.info(msg, extra={"category": log_helpers.SYS})
                    else:
                        self.logger.warning(f"PC Hotspot teardown returned exit code {rc}.", extra={"category": log_helpers.WARN})
            except Exception as e:
                self.logger.error(f"PC Hotspot operation error: {e}", extra={"category": log_helpers.ERR})
            finally:
                self.pc_hotspot_busy = False
                if also_disable_ll:
                    self.wifi_tuning_busy = False
                self._safe_ui(self._update_pc_hotspot_btn_ui)
                self._safe_ui(self._update_wifi_tuning_btn_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def get_network_controller(self) -> NetworkController:
        """Return the singleton NetworkController (preserving its operation lock) with up-to-date paths."""
        if self._network_controller is None:
            self._network_controller = NetworkController(
                wifi_script_path=get_wifi_tuning_script_path() or "",
                hotspot_script_path=get_pc_hotspot_script_path() or "",
                wifi_backup_path=get_wifi_tuning_backup_path(),
                hotspot_state_path=get_pc_hotspot_state_path(),
                logger=self.logger,
            )
        else:
            self._network_controller.wifi_script_path = get_wifi_tuning_script_path() or ""
            self._network_controller.hotspot_script_path = get_pc_hotspot_script_path() or ""
            self._network_controller.wifi_backup_path = get_wifi_tuning_backup_path()
            self._network_controller.hotspot_state_path = get_pc_hotspot_state_path()
        return self._network_controller

    def _active_dialog_parent(self):
        if (
            hasattr(self, 'settings_dialog')
            and getattr(self.settings_dialog, 'win', None)
            and self.settings_dialog.win.winfo_exists()
            and self.settings_dialog.win.winfo_viewable()
        ):
            return self.settings_dialog.win
        return self.root

    def _get_sta_rf_preset(self) -> dict:
        return sanitize_rf_preset(
            {
                "phy": self.sta_preset_phy_var.get(),
                "rate": self.sta_preset_rate_var.get(),
                "power": self.sta_preset_power_var.get(),
            },
            for_mode="STA",
        )

    def _get_ap_rf_preset(self) -> dict:
        return sanitize_rf_preset(
            {
                "phy": self.ap_preset_phy_var.get(),
                "rate": self.ap_preset_rate_var.get(),
                "power": self.ap_preset_power_var.get(),
            },
            for_mode="AP",
        )

    def _set_mode_switch_status(self, text: str):
        self._safe_ui(lambda t=text: self.mode_switch_status_var.set(t))

    def _reconnect_bridge_to_host(self, new_host: str, force_start: bool = False):
        """Update target ESP host and restart (or start if `force_start`) the bridge engine."""
        if not new_host:
            return
        self.esp_host_var.set(new_host)
        self.save_gui_settings()
        if self.engine is not None:
            self._stop_bridge()
            self._start_bridge()
        elif force_start and self.mapped_port:
            self._start_bridge()

    def toggle_selected_net_mode(self):
        """Main Activate/Deactivate/Switch button handler driven by the [Wi-Fi | Hotspot] switch."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        selected = self.net_mode_var.get() if self.net_mode_var.get() in ("softap", "hotspot") else "softap"
        active = self.get_active_net_mode()
        if active and active == selected:
            self.deactivate_net_mode()
        elif selected == "hotspot":
            self.switch_to_hotspot_mode()
        else:
            self.activate_wifi_softap_mode()

    def activate_wifi_softap_mode(self):
        """Activate Low-Latency Wi-Fi Mode on ESP SoftAP (auto-switching ESP to SoftAP + AP preset if needed)."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        parent_win = self._active_dialog_parent()
        if self.engine is not None and self.engine.running and self.strict_mode_var.get():
            messagebox.showwarning(
                "Strict Lossless Mode Active",
                "Strict Lossless Mode is currently running on the bridge.\n"
                "Stop the bridge before activating Low-Latency Wi-Fi Mode.",
                parent=parent_win,
            )
            return

        if getattr(self, '_wifi_scan_unlocked', False):
            self._abort_wifi_scan_unlock()

        ap_ssid = self.esp_ap_ssid_var.get().strip() or "ESP-01S_Bridge"
        ap_pass = self.esp_ap_pass_var.get().strip()
        ssid_err = validate_wifi_credential(ap_ssid, "SoftAP SSID", 1, 32)
        if ssid_err:
            messagebox.showwarning("Low-Latency Wi-Fi Mode", ssid_err, parent=parent_win)
            return
        if ap_pass and ap_pass.upper() != "NONE":
            pass_err = validate_wifi_credential(ap_pass, "SoftAP password", 8, 63)
            if pass_err:
                messagebox.showwarning("Low-Latency Wi-Fi Mode", pass_err, parent=parent_win)
                return

        self.net_mode_var.set("softap")
        self.save_gui_settings()
        was_running = bool(self.engine is not None and self.engine.running)
        auto_esp = bool(self.mode_switch_auto_esp_var.get())
        ap_preset = self._get_ap_rf_preset()
        ap_ch = self.esp_ap_channel_var.get().strip() or "11"
        esp_host = self.esp_host_var.get().strip() or "192.168.4.1"
        disabled_csv = self.get_disabled_wifi_options_csv()
        active_engine = self.engine

        hs_disk = _read_pc_hotspot_state_json(get_pc_hotspot_state_path())
        hs_currently_active = bool(self.pc_hotspot_active or hs_disk.get("Active") or hs_disk.get("LoopbackTouched"))
        ll_currently_active = bool(self.wifi_tuning_active)

        self._mode_switch_busy = True
        self.wifi_tuning_busy = True
        if hs_currently_active:
            self.pc_hotspot_busy = True
        self._set_mode_switch_status("[1/3] Activating Low-Latency Wi-Fi (ESP SoftAP)...")
        self._update_net_mode_controls_ui()
        self._update_wifi_tuning_btn_ui()

        def _pause_bridge_during_switch():
            if was_running:
                self._safe_ui(self._stop_bridge)

        def _worker():
            controller = self.get_network_controller()
            res = None
            err_exc = None
            try:
                self.logger.info(
                    f"[Wi-Fi Mode] Activating Low-Latency Wi-Fi on '{ap_ssid}' (Preset={ap_preset['phy']}/{ap_preset['rate']}/PWR={ap_preset['power']})...",
                    extra={"category": log_helpers.SYS},
                )
                res = controller.activate_wifi_softap_mode(
                    ap_ssid=ap_ssid,
                    ap_pass=ap_pass,
                    ap_channel=ap_ch,
                    esp_host=esp_host,
                    ap_preset=ap_preset,
                    auto_switch_esp=auto_esp,
                    hotspot_currently_active=hs_currently_active,
                    low_latency_currently_active=ll_currently_active,
                    disabled_wifi_options_csv=disabled_csv,
                    strict_mode_running=False,
                    engine=active_engine,
                    on_after_esp_config=_pause_bridge_during_switch,
                    progress_cb=self._set_mode_switch_status,
                )
            except Exception as e:
                err_exc = e
                self.logger.error(f"[Wi-Fi Mode] Unexpected error: {e}", extra={"category": log_helpers.ERR})
            finally:
                def _finish_ui():
                    if res is not None:
                        self.pc_hotspot_active = bool(res.hotspot_active)
                        self.wifi_tuning_active = bool(res.low_latency_active)
                        if not self.pc_hotspot_active:
                            self._stop_offline_ncsi_responder()
                        elif res.loopback_touched and not self._ncsi_responder:
                            self._start_offline_ncsi_responder()
                        self._load_wifi_option_results_from_backup(get_wifi_tuning_backup_path())
                        if res.ok:
                            self.logger.info(f"[Wi-Fi Mode] {res.message}", extra={"category": log_helpers.SYS})
                            target_ip = res.esp_ip or "192.168.4.1"
                            self.mode_switch_status_var.set(f"Active: Wi-Fi ({target_ip})")
                            if was_running:
                                self._reconnect_bridge_to_host(target_ip, force_start=True)
                            else:
                                self.esp_host_var.set(target_ip)
                                self.save_gui_settings()
                        else:
                            self.logger.error(f"[Wi-Fi Mode] {res.message}", extra={"category": log_helpers.ERR})
                            self.mode_switch_status_var.set(f"Failed: {res.step_failed}")
                            messagebox.showwarning("Low-Latency Wi-Fi Mode", res.message, parent=self._active_dialog_parent())
                    elif err_exc is not None:
                        self.mode_switch_status_var.set(f"Error: {err_exc}")

                    self._mode_switch_busy = False
                    self.pc_hotspot_busy = False
                    self.wifi_tuning_busy = False
                    self._update_wifi_tuning_btn_ui()
                    if res is None:
                        self.check_startup_network_modes(check_recovery=False)

                self._safe_ui(_finish_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def deactivate_net_mode(self):
        """Deactivate whichever mode is active (Hotspot and/or Low-Latency Wi-Fi) and restore normal Wi-Fi."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        parent_win = self._active_dialog_parent()
        if self.engine is not None and self.engine.running and self.strict_mode_var.get():
            messagebox.showwarning(
                "Strict Lossless Mode Active",
                "Strict Lossless Mode is currently running on the bridge.\n"
                "Stop the bridge before deactivating Hotspot / Low-Latency Wi-Fi.",
                parent=parent_win,
            )
            return

        if getattr(self, '_wifi_scan_unlocked', False):
            self._abort_wifi_scan_unlock()

        hs_disk = _read_pc_hotspot_state_json(get_pc_hotspot_state_path())
        need_hs = bool(self.pc_hotspot_active or hs_disk.get("Active") or hs_disk.get("LoopbackTouched"))
        need_ll = bool(self.wifi_tuning_active)
        if not need_ll and os.path.isfile(get_wifi_tuning_backup_path()):
            try:
                with open(get_wifi_tuning_backup_path(), "r", encoding="utf-8-sig") as f:
                    wb_d = json.load(f)
                if isinstance(wb_d, dict) and wb_d.get("Active") is True:
                    need_ll = True
            except Exception:
                pass
        if not need_hs and not need_ll:
            self._update_net_mode_controls_ui()
            return

        self._mode_switch_busy = True
        self.pc_hotspot_busy = need_hs
        self.wifi_tuning_busy = need_ll
        self._set_mode_switch_status("Deactivating & restoring normal Wi-Fi...")
        self._update_wifi_tuning_btn_ui()

        def _worker():
            controller = self.get_network_controller()
            res = None
            err_exc = None
            try:
                res = controller.deactivate_network_mode(
                    disable_hotspot=need_hs,
                    disable_low_latency=need_ll,
                    strict_mode_running=False,
                    progress_cb=self._set_mode_switch_status,
                )
            except Exception as e:
                err_exc = e
                self.logger.error(f"[Deactivate] Unexpected error: {e}", extra={"category": log_helpers.ERR})
            finally:
                def _finish_ui():
                    if res is not None:
                        self.pc_hotspot_active = bool(res.hotspot_active)
                        self.wifi_tuning_active = bool(res.low_latency_active)
                        if not self.pc_hotspot_active:
                            self._stop_offline_ncsi_responder()
                        elif res.loopback_touched and not self._ncsi_responder:
                            self._start_offline_ncsi_responder()
                        if not self.wifi_tuning_active:
                            self.wifi_tuning_opt_results = {k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS}
                        if res.ok:
                            self.logger.info(f"[Network Mode] {res.message}", extra={"category": log_helpers.SYS})
                            self.mode_switch_status_var.set("Normal Wi-Fi restored")
                        else:
                            self.logger.error(f"[Network Mode] {res.message}", extra={"category": log_helpers.ERR})
                            self.mode_switch_status_var.set("Deactivate failed")
                            messagebox.showwarning("Deactivate Mode", res.message, parent=self._active_dialog_parent())
                    elif err_exc is not None:
                        self.mode_switch_status_var.set(f"Error: {err_exc}")

                    self._mode_switch_busy = False
                    self.pc_hotspot_busy = False
                    self.wifi_tuning_busy = False
                    self._update_wifi_tuning_btn_ui()
                    if res is None:
                        self.check_startup_network_modes(check_recovery=False)

                self._safe_ui(_finish_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def switch_to_hotspot_mode(self):
        """1-Click switch: configure ESP STA + RF preset, apply Low-Latency Wi-Fi + 2.4 GHz PC Hotspot, discover ESP."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        parent_win = self._active_dialog_parent()
        if self.engine is not None and self.engine.running and self.strict_mode_var.get():
            messagebox.showwarning(
                "Strict Lossless Mode Active",
                "Strict Lossless Mode is currently running on the bridge.\n"
                "Stop the bridge before switching to PC Hotspot Mode.",
                parent=parent_win,
            )
            return

        if getattr(self, '_wifi_scan_unlocked', False):
            self._abort_wifi_scan_unlock()

        ssid = self.pc_hotspot_ssid_var.get().strip() or "UART_Bridge_PC"
        pw = self.pc_hotspot_pass_var.get().strip() or "12345678"
        for err in (
            validate_wifi_credential(ssid, "Hotspot SSID", 1, 32),
            validate_wifi_credential(pw, "Hotspot WPA2 password", 8, 63),
        ):
            if err:
                messagebox.showwarning("PC Hotspot", err, parent=parent_win)
                return
        if not self.pc_hotspot_ssid_var.get().strip():
            self.pc_hotspot_ssid_var.set(ssid)
        if not self.pc_hotspot_pass_var.get().strip():
            self.pc_hotspot_pass_var.set(pw)

        self.net_mode_var.set("hotspot")
        self.save_gui_settings()
        was_running = bool(self.engine is not None and self.engine.running)
        # Hotspot Mode ALWAYS uses Low-Latency Wi-Fi
        enable_ll = True
        auto_esp = bool(self.mode_switch_auto_esp_var.get())
        sta_preset = self._get_sta_rf_preset()
        disabled_csv = self.get_disabled_wifi_options_csv() if enable_ll else ""
        esp_host = self.esp_host_var.get().strip() or "192.168.4.1"
        active_engine = self.engine
        ll_already_active = bool(self.wifi_tuning_active)

        self._mode_switch_busy = True
        self.pc_hotspot_busy = True
        if enable_ll and not ll_already_active:
            self.wifi_tuning_busy = True
        self._set_mode_switch_status("[1/4] Preparing PC Hotspot Mode...")
        self._update_pc_hotspot_btn_ui()
        self._update_wifi_tuning_btn_ui()

        def _pause_bridge_during_switch():
            if was_running:
                self._safe_ui(self._stop_bridge)

        def _worker():
            controller = self.get_network_controller()
            res = None
            err_exc = None
            try:
                self.logger.info(
                    f"[1-Click Hotspot] Starting single-pass switch (SSID='{ssid}', Preset={sta_preset['phy']}/{sta_preset['rate']}/PWR={sta_preset['power']}, Low-Latency={'ON' if enable_ll else 'OFF'})...",
                    extra={"category": log_helpers.SYS},
                )
                res = controller.switch_to_hotspot_mode(
                    hotspot_ssid=ssid,
                    hotspot_pass=pw,
                    esp_host=esp_host,
                    sta_preset=sta_preset,
                    auto_switch_esp=auto_esp,
                    enable_low_latency=enable_ll,
                    low_latency_already_active=ll_already_active,
                    disabled_wifi_options_csv=disabled_csv,
                    strict_mode_running=False,
                    engine=active_engine,
                    on_after_esp_config=_pause_bridge_during_switch,
                    progress_cb=self._set_mode_switch_status,
                )
            except Exception as e:
                err_exc = e
                self.logger.error(f"[1-Click Hotspot] Unexpected error: {e}", extra={"category": log_helpers.ERR})
            finally:
                def _finish_ui():
                    if res is not None:
                        self.pc_hotspot_active = bool(res.hotspot_active)
                        self.wifi_tuning_active = bool(res.low_latency_active)
                        if res.hotspot_ip:
                            self.pc_hotspot_ip = res.hotspot_ip
                        self._load_wifi_option_results_from_backup(get_wifi_tuning_backup_path())
                        if res.hotspot_active and res.loopback_touched:
                            self._start_offline_ncsi_responder()
                        elif not res.hotspot_active:
                            self._stop_offline_ncsi_responder()

                        if res.ok:
                            if res.esp_ip:
                                self.logger.info(f"[1-Click Hotspot] {res.message}", extra={"category": log_helpers.SYS})
                                self.mode_switch_status_var.set(f"Ready: ESP at {res.esp_ip}")
                                if was_running:
                                    self._reconnect_bridge_to_host(res.esp_ip, force_start=True)
                                else:
                                    self.esp_host_var.set(res.esp_ip)
                                    self.save_gui_settings()
                            else:
                                self.logger.warning(f"[1-Click Hotspot] {res.message}", extra={"category": log_helpers.WARN})
                                self.mode_switch_status_var.set("Hotspot ON — waiting for ESP (use Find ESP)")
                        else:
                            self.logger.error(f"[1-Click Hotspot] {res.message}", extra={"category": log_helpers.ERR})
                            self.mode_switch_status_var.set(f"Failed: {res.step_failed}")
                            messagebox.showwarning("1-Click PC Hotspot", res.message, parent=self._active_dialog_parent())
                    elif err_exc is not None:
                        self.mode_switch_status_var.set(f"Error: {err_exc}")

                    self._mode_switch_busy = False
                    self.pc_hotspot_busy = False
                    self.wifi_tuning_busy = False
                    self._update_pc_hotspot_btn_ui()
                    self._update_wifi_tuning_btn_ui()
                    if res is None:
                        self.check_startup_network_modes(check_recovery=False)

                self._safe_ui(_finish_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def switch_to_softap_mode(self):
        """1-Click switch back: ESP SoftAP + saved AP preset, teardown Hotspot/LL, connect laptop to ESP SoftAP."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        parent_win = self._active_dialog_parent()
        if self.engine is not None and self.engine.running and self.strict_mode_var.get():
            messagebox.showwarning(
                "Strict Lossless Mode Active",
                "Strict Lossless Mode is currently running on the bridge.\n"
                "Stop the bridge before switching to ESP SoftAP Mode.",
                parent=parent_win,
            )
            return

        if getattr(self, '_wifi_scan_unlocked', False):
            self._abort_wifi_scan_unlock()

        ap_ssid = self.esp_ap_ssid_var.get().strip() or "ESP-01S_Bridge"
        ap_pass = self.esp_ap_pass_var.get().strip()  # Empty / "NONE" = open SoftAP (never overwrite!)
        ssid_err = validate_wifi_credential(ap_ssid, "SoftAP SSID", 1, 32)
        if ssid_err:
            messagebox.showwarning("ESP SoftAP", ssid_err, parent=parent_win)
            return
        if ap_pass and ap_pass.upper() != "NONE":
            pass_err = validate_wifi_credential(ap_pass, "SoftAP password", 8, 63)
            if pass_err:
                messagebox.showwarning("ESP SoftAP", pass_err, parent=parent_win)
                return

        self.save_gui_settings()
        was_running = bool(self.engine is not None and self.engine.running)
        auto_esp = bool(self.mode_switch_auto_esp_var.get())
        ap_preset = self._get_ap_rf_preset()
        ap_ch = self.esp_ap_channel_var.get().strip() or "11"
        esp_host = self.esp_host_var.get().strip() or "192.168.4.1"
        active_engine = self.engine

        # Check both live flags and persisted state files so we never skip cleanup OR trigger unnecessary UAC
        hs_disk = _read_pc_hotspot_state_json(get_pc_hotspot_state_path())
        need_disable_hs = bool(self.pc_hotspot_active or hs_disk.get("Active") or hs_disk.get("LoopbackTouched"))
        need_disable_ll = bool(self.wifi_tuning_active)
        if not need_disable_ll and os.path.isfile(get_wifi_tuning_backup_path()):
            try:
                with open(get_wifi_tuning_backup_path(), "r", encoding="utf-8-sig") as f:
                    wb_d = json.load(f)
                if isinstance(wb_d, dict) and wb_d.get("Active") is True:
                    need_disable_ll = True
            except Exception:
                pass

        self._mode_switch_busy = True
        self.pc_hotspot_busy = True
        if need_disable_ll:
            self.wifi_tuning_busy = True
        self._set_mode_switch_status("[1/4] Switching back to ESP SoftAP Mode...")
        self._update_pc_hotspot_btn_ui()
        self._update_wifi_tuning_btn_ui()

        def _pause_bridge_during_switch():
            if was_running:
                self._safe_ui(self._stop_bridge)

        def _worker():
            controller = self.get_network_controller()
            res = None
            err_exc = None
            try:
                self.logger.info(
                    f"[1-Click SoftAP] Switching to ESP SoftAP '{ap_ssid}' (Preset={ap_preset['phy']}/{ap_preset['rate']}/PWR={ap_preset['power']})...",
                    extra={"category": log_helpers.SYS},
                )
                res = controller.switch_to_softap_mode(
                    ap_ssid=ap_ssid,
                    ap_pass=ap_pass,
                    ap_channel=ap_ch,
                    esp_host=esp_host,
                    ap_preset=ap_preset,
                    auto_switch_esp=auto_esp,
                    disable_hotspot=need_disable_hs,
                    disable_low_latency=need_disable_ll,
                    re_enable_low_latency_on_softap=False,
                    strict_mode_running=False,
                    engine=active_engine,
                    on_after_esp_config=_pause_bridge_during_switch,
                    progress_cb=self._set_mode_switch_status,
                )
            except Exception as e:
                err_exc = e
                self.logger.error(f"[1-Click SoftAP] Unexpected error: {e}", extra={"category": log_helpers.ERR})
            finally:
                def _finish_ui():
                    if res is not None:
                        self.pc_hotspot_active = bool(res.hotspot_active)
                        self.wifi_tuning_active = bool(res.low_latency_active)
                        if not self.pc_hotspot_active:
                            self._stop_offline_ncsi_responder()
                        elif res.loopback_touched and not self._ncsi_responder:
                            self._start_offline_ncsi_responder()
                        if not self.wifi_tuning_active:
                            self.wifi_tuning_opt_results = {k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS}
                        if res.ok:
                            self.logger.info(f"[1-Click SoftAP] {res.message}", extra={"category": log_helpers.SYS})
                            target_ip = res.esp_ip or "192.168.4.1"
                            self.mode_switch_status_var.set(f"SoftAP Ready ({target_ip})")
                            if was_running:
                                self._reconnect_bridge_to_host(target_ip, force_start=True)
                            else:
                                self.esp_host_var.set(target_ip)
                                self.save_gui_settings()
                        else:
                            self.logger.error(f"[1-Click SoftAP] {res.message}", extra={"category": log_helpers.ERR})
                            self.mode_switch_status_var.set(f"Failed: {res.step_failed}")
                            messagebox.showwarning("1-Click ESP SoftAP", res.message, parent=self._active_dialog_parent())
                    elif err_exc is not None:
                        self.mode_switch_status_var.set(f"Error: {err_exc}")

                    self._mode_switch_busy = False
                    self.pc_hotspot_busy = False
                    self.wifi_tuning_busy = False
                    self._update_pc_hotspot_btn_ui()
                    self._update_wifi_tuning_btn_ui()
                    if res is None:
                        self.check_startup_network_modes(check_recovery=False)

                self._safe_ui(_finish_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def find_esp_on_hotspot_action(self):
        """Fast 1-click ESP lookup on PC Hotspot (UDP 2424 + ARP/TCP:24 fallback) & reconnect if running."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        self._mode_switch_busy = True
        was_running = bool(self.engine is not None and self.engine.running)
        self._set_mode_switch_status("Searching for ESP on 192.168.137.x...")
        self._update_pc_hotspot_btn_ui()
        self._update_wifi_tuning_btn_ui()

        def _worker():
            controller = self.get_network_controller()
            found_ip = None
            msg = ""
            err_exc = None
            try:
                found_ip, msg = controller.find_esp_on_hotspot(
                    timeout_s=15.0,
                    subnet_prefix="192.168.137.",
                    progress_cb=self._set_mode_switch_status,
                )
            except Exception as e:
                err_exc = e
                self.logger.error(f"[Find ESP] Error: {e}", extra={"category": log_helpers.ERR})
            finally:
                def _finish_ui():
                    if found_ip:
                        self.logger.info(f"[Find ESP] {msg}", extra={"category": log_helpers.SYS})
                        self.mode_switch_status_var.set(f"Found ESP at {found_ip}")
                        if was_running:
                            self._reconnect_bridge_to_host(found_ip, force_start=True)
                        else:
                            self.esp_host_var.set(found_ip)
                            self.save_gui_settings()
                    elif err_exc is not None:
                        self.mode_switch_status_var.set(f"Find error: {err_exc}")
                    else:
                        self.logger.warning(f"[Find ESP] {msg}", extra={"category": log_helpers.WARN})
                        self.mode_switch_status_var.set("ESP not found on 192.168.137.x")
                    self._mode_switch_busy = False
                    self._update_pc_hotspot_btn_ui()
                    self._update_wifi_tuning_btn_ui()

                self._safe_ui(_finish_ui)

        threading.Thread(target=_worker, daemon=True).start()

    def reset_all_settings_and_esp(self):
        """Factory-reset the connected ESP (first), disable Hotspot & Low-Latency Wi-Fi, and reset all PC preferences."""
        if self._mode_switch_busy or self.pc_hotspot_busy or self.wifi_tuning_busy or self._wifi_reconnect_busy:
            return
        parent_win = (
            self.settings_dialog.win
            if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
            else self.root
        )
        confirmed = messagebox.askyesno(
            "Reset All Settings (App & ESP)",
            "This will reset ALL application settings AND factory-reset the ESP-01S:\n\n"
            "• Send FACTORY_RESET to the ESP (resets Wi-Fi/RF/AP/STA to defaults)\n"
            "• Turn OFF PC Hotspot (disable loopback) & Low-Latency Wi-Fi if active\n"
            "• Stop any active bridge session and reset all COM / Framing / Wi-Fi / Diagnostics settings\n\n"
            "Continue?",
            parent=parent_win,
        )
        if not confirmed:
            return

        current_host = self.esp_host_var.get().strip() or '192.168.4.1'

        def _worker():
            self.logger.info(
                f"Resetting ESP ({current_host}:24) and restoring all PC Bridge defaults...",
                extra={"category": log_helpers.SYS},
            )
            # 1. Factory reset ESP BEFORE tearing down PC Hotspot (in case ESP is connected to PC Hotspot)
            try:
                if self.engine and hasattr(self.engine, 'is_connected') and self.engine.is_connected():
                    esp_res = self.engine.send_control_command("FACTORY_RESET", expect_prefix="OK", timeout=3.0)
                else:
                    esp_res = send_esp_control_command(current_host, "FACTORY_RESET", timeout=3.0)
                self.logger.info(f"ESP Factory Reset response: {esp_res}", extra={"category": log_helpers.SYS})
            except Exception as e:
                self.logger.warning(
                    f"ESP unreachable during Reset All ({current_host}): {e}. Resetting PC app settings anyway.",
                    extra={"category": log_helpers.WARN},
                )

            # 2. Tear down PC Hotspot & Low-Latency Wi-Fi if active
            self._abort_wifi_scan_unlock()
            need_hs = bool(self.pc_hotspot_active)
            need_ll = bool(self.wifi_tuning_active)
            if not need_hs and os.path.isfile(get_pc_hotspot_state_path()):
                try:
                    with open(get_pc_hotspot_state_path(), "r", encoding="utf-8-sig") as f:
                        d = json.load(f)
                    if isinstance(d, dict) and (d.get("Active") or d.get("LoopbackTouched")):
                        need_hs = True
                except Exception:
                    pass
            if not need_ll and os.path.isfile(get_wifi_tuning_backup_path()):
                try:
                    with open(get_wifi_tuning_backup_path(), "r", encoding="utf-8-sig") as f:
                        wb = json.load(f)
                    if isinstance(wb, dict) and wb.get("Active"):
                        need_ll = True
                except Exception:
                    pass
            if need_hs or need_ll:
                try:
                    self._run_network_teardown_sync(disable_hotspot=need_hs, disable_low_latency=need_ll)
                except Exception as e:
                    self.logger.warning(f"Network mode teardown during Reset All warning: {e}", extra={"category": log_helpers.WARN})

            def _apply_app_defaults():
                if self.engine:
                    try:
                        self._stop_bridge()
                    except Exception:
                        pass

                self.port_mode.set('cng')
                self.selected_com.set('')
                port_manager.set_selected_driver(port_manager.DEFAULT_DRIVER)
                self.com0com_driver_var.set(port_manager.DRIVER_LABELS[port_manager.DEFAULT_DRIVER])
                self._com0com_driver_saved = False
                self.com_setting_policy.set('whitelist')
                self.com_parity_option.set('None')
                self.com_bytesize_option.set('8')
                self.com_stopbits_option.set('1')
                self.force_baud_var.set('9600')
                self.baud_min_var.set(str(ESP_BAUD_MIN))
                self.baud_max_var.set(str(ESP_BAUD_MAX))
                self.whitelist_default_baud_var.set('9600')
                for v in self.whitelist_parity_vars.values():
                    v.set(True)
                for v in self.whitelist_bytesize_vars.values():
                    v.set(True)
                for v in self.whitelist_stopbits_vars.values():
                    v.set(True)

                if self.file_logging_var.get():
                    self.file_logging_var.set(False)
                    self.toggle_file_logging()
                self.log_file_path = None
                self.verbose_logging_var.set(False)
                self.stop_data_capture(silent=True)
                self.capture_dir = get_default_capture_dir()
                self.capture_format_var.set(DEFAULT_CAPTURE_FORMAT)
                self.capture_auto_start_var.set(False)
                self.capture_include_ascii_var.set(False)
                if hasattr(self, 'settings_dialog') and hasattr(self.settings_dialog, 'refresh_capture_settings_ui'):
                    self.settings_dialog.refresh_capture_settings_ui()
                self.data_paused_var.set(False)
                self._update_data_pause_btn_ui()
                self.sys_autoscroll_var.set(True)
                self.data_autoscroll_var.set(True)

                self.esp_host_var.set('192.168.4.1')
                self.esp_wifi_mode_var.set('AP')
                self.esp_phy_mode_var.set('11G (802.11g - 54 Mbps OFDM) [Recommended]')
                self.esp_data_rate_var.set('12 Mbps Fixed (QPSK 1/2 - Low Jitter) [Recommended]')
                self.esp_tx_power_var.set('20.5 dBm (Max SNR - 82) [Recommended]')
                self.esp_ap_ssid_var.set('ESP-01S_Bridge')
                self.esp_ap_pass_var.set('12345678')
                self.esp_ap_channel_var.set('11')
                self.esp_sta_ssid_var.set('')
                self.esp_sta_pass_var.set('')
                self.esp_sta_ip_var.set('DHCP')
                self.esp_auto_discover_var.set(True)

                self.ota_firmware_path_var.set('')
                self.ota_is_embedded_var.set(True)
                self.ota_wipe_eeprom_var.set(False)
                self.ota_status_var.set('Ready')

                self.vcc_monitor_var.set(False)
                self.vcc_monitor_enabled = False
                self.strict_mode_var.set(False)
                self._strict_abort_banner = None
                for v in self.wifi_tuning_opt_vars.values():
                    v.set(True)
                self.wifi_tuning_opt_results = {k: "" for k, _, _ in LOW_LATENCY_WIFI_OPTIONS}
                self._pc_hotspot_custom_saved = False
                self.pc_hotspot_ssid_var.set('')
                self.pc_hotspot_pass_var.set('')
                self.net_mode_var.set('softap')
                self.mode_switch_auto_esp_var.set(True)
                self.mode_switch_enable_ll_var.set(True)
                self.sta_preset_phy_var.set(DEFAULT_STA_PRESET["phy"])
                self.sta_preset_rate_var.set(DEFAULT_STA_PRESET["rate"])
                self.sta_preset_power_var.set(DEFAULT_STA_PRESET["power"])
                self.ap_preset_phy_var.set(DEFAULT_AP_PRESET["phy"])
                self.ap_preset_rate_var.set(DEFAULT_AP_PRESET["rate"])
                self.ap_preset_power_var.set(DEFAULT_AP_PRESET["power"])
                self.mode_switch_status_var.set("")
                self.pc_hotspot_active = False
                self.wifi_tuning_active = False

                self.save_gui_settings()
                self._update_pc_hotspot_btn_ui()
                self._update_wifi_tuning_btn_ui()
                if hasattr(self, 'settings_dialog') and self.settings_dialog:
                    self.settings_dialog.update_view()
                self.logger.info("All App & ESP settings reset to factory defaults.", extra={"category": log_helpers.SYS})

            self._safe_ui(_apply_app_defaults)

        threading.Thread(target=_worker, daemon=True).start()

    def get_com_ports(self):
        ports = []
        try:
            for p in serial.tools.list_ports.comports():
                ports.append(p.device)
        except Exception as e:
            self.logger.error(f"Error enumerating COM ports: {e}")
        return ports

    def refresh_ports(self):
        self.settings_dialog.refresh_ports()

    def get_selected_com0com_driver_key(self) -> str:
        """Map the Settings Virtual Driver combobox value to 'v3' or 'v2'."""
        val = self.com0com_driver_var.get()
        for k, lbl in port_manager.DRIVER_LABELS.items():
            if val == lbl:
                return k
        return port_manager.DRIVER_V2 if "2.2" in val else port_manager.DEFAULT_DRIVER

    def switch_com0com_driver(self):
        """Uninstall existing com0com pairs/driver and switch cleanly between v3.0.0.0 (Ports class) and v2.2.2.0."""
        if self.com0com_driver_busy:
            return
        target_key = self.get_selected_com0com_driver_key()
        target_label = port_manager.DRIVER_LABELS[target_key]
        parent_win = (
            self.settings_dialog.win
            if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
            else self.root
        )
        confirmed = messagebox.askyesno(
            "Switch Virtual COM Driver",
            f"Switch the Windows virtual COM driver to:\n\n  • {target_label}\n\n"
            "This will disconnect any active COM/bridge session, remove existing com0com pairs, "
            "and install the selected driver package.\n\nContinue?",
            parent=parent_win,
        )
        if parent_win is not self.root and parent_win.winfo_exists():
            parent_win.lift()
            parent_win.focus_force()
        if not confirmed:
            return

        if self.connected_to_com or self.engine:
            self.created_cng = False
            self.disconnect_com()

        self.com0com_driver_busy = True
        self._com0com_driver_saved = True
        if hasattr(self, 'settings_dialog') and self.settings_dialog:
            self.settings_dialog.refresh_com0com_driver_ui()

        def _worker():
            self.logger.info(f"Switching virtual COM driver to {target_label}...", extra={"category": log_helpers.PORT})
            try:
                ok, msg = port_manager.switch_driver(target_key)
            except Exception as e:
                ok, msg = False, f"Driver switch error: {e}"

            def _done():
                self.com0com_driver_busy = False
                self.save_gui_settings()
                if hasattr(self, 'settings_dialog') and self.settings_dialog:
                    self.settings_dialog.refresh_com0com_driver_ui()
                self.refresh_ports()
                if ok:
                    self.logger.info(
                        f"{msg} Click 'Connect to COM' to create a fresh port pair.",
                        extra={"category": log_helpers.PORT},
                    )
                else:
                    p_win = (
                        self.settings_dialog.win
                        if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
                        else self.root
                    )
                    self.logger.error(msg, extra={"category": log_helpers.ERR})
                    messagebox.showwarning("Virtual COM Driver", msg, parent=p_win)

            self._safe_ui(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def cleanup_virtual_ports(self):
        parent_win = (
            self.settings_dialog.win
            if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
            else self.root
        )
        pairs = port_manager.list_com0com_pairs()
        if not pairs:
            messagebox.showinfo(
                "com0com Cleanup",
                "No com0com virtual port pairs were found on this system.",
                parent=parent_win,
            )
            if parent_win is not self.root and parent_win.winfo_exists():
                parent_win.lift()
                parent_win.focus_force()
            return

        pairs_bullet_list = "\n".join(f"  • {desc}" for _, desc in pairs)
        active_note = (
            "\n\nNote: The active bridge/COM connection will be disconnected first."
            if (self.connected_to_com or self.engine)
            else ""
        )
        confirmed = messagebox.askyesno(
            "Confirm com0com Port Cleanup",
            f"Remove ALL {len(pairs)} com0com virtual port pair(s) listed below?\n\n"
            f"{pairs_bullet_list}{active_note}",
            parent=parent_win,
        )
        if parent_win is not self.root and parent_win.winfo_exists():
            parent_win.lift()
            parent_win.focus_force()
        if not confirmed:
            return

        if self.connected_to_com or self.engine:
            self.created_cng = False  # Cleanup loop removes all pairs directly
            self.disconnect_com()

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
            self._safe_ui(self.refresh_ports)

        threading.Thread(target=_do_cleanup, daemon=True).start()

    def on_port_mode_change(self):
        self.settings_dialog.on_port_mode_change()

    def get_embedded_firmware_path(self):
        """Return the path to the bundled or built firmware.bin."""
        return get_embedded_firmware_path()

    def _prebuild_settings_window(self):
        try:
            self.settings_dialog.prebuild()
            self.settings_window = self.settings_dialog.win
        except Exception as e:
            self.logger.warning(f"Settings pre-build deferred: {e}", extra={"category": log_helpers.SYS})

    def open_settings_window(self):
        self.settings_dialog.show()
        self.settings_window = self.settings_dialog.win

    def open_telemetry_graph(self):
        if hasattr(self, 'telemetry_graph') and self.telemetry_graph:
            self.telemetry_graph.show()

    def update_settings_window(self):
        self.settings_dialog.update_view()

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

    def browse_log_file(self):
        parent_win = (
            self.settings_dialog.win
            if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
            else self.root
        )
        path = filedialog.asksaveasfilename(
            defaultextension='.log',
            filetypes=[('Log files', '*.log'), ('All files', '*.*')],
            parent=parent_win,
        )
        if parent_win is not self.root and parent_win.winfo_exists():
            parent_win.lift()
            parent_win.focus_force()
        if path:
            old_path = self.log_file_path
            self.log_file_path = path
            if self.file_logging_var.get() and (old_path != path or not self.file_handler):
                self._stop_async_file_logging()
                self.toggle_file_logging()
            self.logger.info(f"Log file set to: {path}")
            if hasattr(self.settings_dialog, 'log_file_label'):
                self.settings_dialog.log_file_label.config(text=self.log_file_path)
            self.save_gui_settings()
            self.update_settings_window()

    def _stop_async_file_logging(self):
        if getattr(self, '_file_log_queue_handler', None):
            try:
                self.logger.removeHandler(self._file_log_queue_handler)
            except Exception:
                pass
            self._file_log_queue_handler = None
        if getattr(self, '_file_log_listener', None):
            try:
                self._file_log_listener.stop()
            except Exception:
                pass
            self._file_log_listener = None
        if self.file_handler:
            try:
                self.logger.removeHandler(self.file_handler)
                self.file_handler.close()
            except Exception:
                pass
            self.file_handler = None

    def toggle_file_logging(self):
        enabled = self.file_logging_var.get()
        if enabled and self.log_file_path:
            if not self.file_handler:
                try:
                    # Non-blocking QueueHandler -> QueueListener keeps slow-HDD disk writes off bridge I/O threads
                    fh = logging.FileHandler(self.log_file_path, mode='a', encoding='utf-8')
                    fh.setFormatter(log_helpers.CategoryFormatter('%(message)s'))
                    log_q = queue.Queue(maxsize=4096)

                    class _NonBlockingQueueHandler(logging.handlers.QueueHandler):
                        def enqueue(self, record):
                            try:
                                self.queue.put_nowait(record)
                            except queue.Full:
                                pass

                    qh = _NonBlockingQueueHandler(log_q)
                    qh.addFilter(_CleanLogFilter(self))
                    listener = logging.handlers.QueueListener(log_q, fh, respect_handler_level=False)
                    listener.start()
                    self.logger.addHandler(qh)
                    self.file_handler = fh
                    self._file_log_queue_handler = qh
                    self._file_log_listener = listener
                    self.logger.info(f"File logging enabled (async non-blocking): {self.log_file_path}", extra={"category": log_helpers.SYS})
                except OSError as e:
                    self.file_logging_var.set(False)
                    self.logger.error(f"Could not open log file '{self.log_file_path}': {e}", extra={"category": log_helpers.ERR})
                    messagebox.showerror("Log File Error", f"Could not open log file:\n{self.log_file_path}\n\n{e}")
        elif enabled and not self.log_file_path:
            messagebox.showwarning("Log file", "Please choose a log file path before enabling file logging.")
            self.file_logging_var.set(False)
        else:
            self._stop_async_file_logging()
            self.logger.info("File logging disabled", extra={"category": log_helpers.SYS})

    def toggle_verbose_logging(self):
        enabled = bool(self.verbose_logging_var.get())
        if self.engine is not None:
            self.engine.verbose_logging = enabled
        self.save_gui_settings()
        self.logger.info(
            "Verbose / Debug logging: ON" if enabled else "Verbose / Debug logging: OFF (clean log mode)",
            extra={"category": log_helpers.SYS},
        )

    def _update_data_pause_btn_ui(self):
        btn = getattr(self, 'data_pause_btn', None)
        if btn is None:
            return
        try:
            if not btn.winfo_exists():
                return
            if self.data_paused_var.get():
                btn.set_kind("warning")
                btn.config(text="Resume (Paused)")
            else:
                btn.set_kind("secondary")
                btn.config(text="Pause")
        except Exception:
            pass

    def toggle_data_pause(self):
        paused = not bool(self.data_paused_var.get())
        self.data_paused_var.set(paused)
        if self.engine is not None:
            self.engine.log_hex_traffic = not paused
        self._update_data_pause_btn_ui()

    @staticmethod
    def _format_byte_size(nbytes: int) -> str:
        if nbytes < 1024:
            return f"{nbytes} B"
        if nbytes < 1024 * 1024:
            return f"{nbytes / 1024.0:.1f} KB"
        return f"{nbytes / (1024.0 * 1024.0):.2f} MB"

    def _update_data_record_btn_ui(self):
        btn = getattr(self, 'data_record_btn', None)
        if btn is None:
            return
        try:
            if not btn.winfo_exists():
                return
            rec = self._data_capture
            if rec is not None and rec.is_active:
                st = rec.get_stats()
                warn_tag = f" !{st['integrity_warnings']}" if st['integrity_warnings'] else ""
                txt = f"■ Rec ({st['frames']} | {self._format_byte_size(st['bytes'])}{warn_tag})"
                if txt != self._last_capture_btn_text:
                    self._last_capture_btn_text = txt
                    btn.set_kind("danger")
                    btn.config(text=txt)
            else:
                txt = "● Record"
                if txt != self._last_capture_btn_text:
                    self._last_capture_btn_text = txt
                    btn.set_kind("secondary")
                    btn.config(text=txt)
        except Exception:
            pass

    def start_data_capture(self, auto_started: bool = False) -> bool:
        """Start 1-click non-blocking Raw Hex + UART framing capture to a timestamped file."""
        if self._data_capture is not None and self._data_capture.is_active:
            return True
        folder = (self.capture_dir or "").strip() or get_default_capture_dir()
        fmt = normalize_capture_format(self.capture_format_var.get())
        include_ascii = bool(self.capture_include_ascii_var.get())
        try:
            path = generate_capture_path(folder, fmt=fmt)
            meta = {
                "version": APP_VERSION,
                "com_port": self.mapped_port or self.selected_com.get() or "n/a",
                "esp_host": self.esp_host_var.get().strip() or "192.168.4.1",
                "strict_mode": bool(self.strict_mode_var.get()),
            }
            rec = DataCaptureRecorder(path, fmt=fmt, include_ascii=include_ascii, metadata=meta)
            rec.start()
        except OSError as e:
            self.logger.error(f"Could not start hex capture in '{folder}': {e}", extra={"category": log_helpers.ERR})
            if not auto_started:
                messagebox.showerror("Capture Error", f"Could not create capture file in:\n{folder}\n\n{e}")
            return False

        self._data_capture = rec
        self._capture_auto_started = bool(auto_started)
        if self.engine is not None:
            self.engine.set_data_capture(rec)
        self._last_capture_btn_text = ""
        self._update_data_record_btn_ui()
        mode_tag = " (auto-started)" if auto_started else ""
        self.logger.info(f"Raw Hex & UART capture started{mode_tag}: {path}", extra={"category": log_helpers.SYS})
        return True

    def stop_data_capture(self, silent: bool = False):
        """Stop active Raw Hex + UART capture, flush all queued frames, and close the file."""
        rec = self._data_capture
        self._data_capture = None
        self._capture_auto_started = False
        if self.engine is not None:
            try:
                self.engine.set_data_capture(None)
            except Exception:
                pass
        if rec is None:
            self._last_capture_btn_text = ""
            self._update_data_record_btn_ui()
            return None
        stats = rec.stop()
        self._last_capture_btn_text = ""
        self._update_data_record_btn_ui()
        if not silent:
            warn_part = f", {stats['integrity_warnings']} integrity warning(s)" if stats['integrity_warnings'] else ""
            drop_part = f", {stats['dropped_events']} dropped" if stats['dropped_events'] else ""
            self.logger.info(
                f"Raw Hex & UART capture saved: {stats['file_path']} "
                f"({stats['frames']} frames, {self._format_byte_size(stats['bytes'])}{warn_part}{drop_part})",
                extra={"category": log_helpers.SYS},
            )
        return stats

    def toggle_data_capture(self):
        if self._data_capture is not None and self._data_capture.is_active:
            self.stop_data_capture()
        else:
            self.start_data_capture(auto_started=False)

    def browse_capture_dir(self):
        parent_win = (
            self.settings_dialog.win
            if hasattr(self, 'settings_dialog') and getattr(self.settings_dialog, 'win', None) and self.settings_dialog.win.winfo_exists()
            else self.root
        )
        initial = self.capture_dir if (self.capture_dir and os.path.isdir(self.capture_dir)) else get_app_data_dir()
        folder = filedialog.askdirectory(
            parent=parent_win,
            title="Select Folder for Raw Hex & UART Captures",
            initialdir=initial,
        )
        if folder:
            self.capture_dir = folder
            self.save_gui_settings()
            if hasattr(self, 'settings_dialog') and hasattr(self.settings_dialog, 'refresh_capture_settings_ui'):
                self.settings_dialog.refresh_capture_settings_ui()
            self.logger.info(f"Raw hex capture folder set to: {folder}", extra={"category": log_helpers.SYS})

    def open_capture_dir(self):
        folder = (self.capture_dir or "").strip() or get_default_capture_dir()
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)
        except Exception as e:
            self.logger.error(f"Could not open capture folder '{folder}': {e}", extra={"category": log_helpers.ERR})

    def on_capture_settings_changed(self):
        self.capture_format_var.set(normalize_capture_format(self.capture_format_var.get()))
        self.save_gui_settings()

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

    @staticmethod
    def _insert_tagged_runs(widget, items):
        """Insert (text, tag) pairs with minimal Tk calls by coalescing adjacent same-tag entries."""
        if not items:
            return
        cur_tag = items[0][1]
        buf = [items[0][0]]
        for text, tag in items[1:]:
            if tag == cur_tag:
                buf.append(text)
            else:
                chunk = "".join(buf)
                if cur_tag:
                    widget.insert(tk.END, chunk, cur_tag)
                else:
                    widget.insert(tk.END, chunk)
                cur_tag = tag
                buf = [text]
        chunk = "".join(buf)
        if cur_tag:
            widget.insert(tk.END, chunk, cur_tag)
        else:
            widget.insert(tk.END, chunk)

    def process_log_queue(self):
        if getattr(self, '_log_poll_after_id', None) is not None:
            try:
                self.root.after_cancel(self._log_poll_after_id)
            except Exception:
                pass
            self._log_poll_after_id = None

        try:
            ui_q = getattr(self, '_ui_queue', None)
            while ui_q is not None:
                try:
                    cb = ui_q.get_nowait()
                except queue.Empty:
                    break
                try:
                    cb()
                except Exception:
                    pass

            sys_items = []
            data_items = []
            data_paused = bool(getattr(self, 'data_paused_var', None) and self.data_paused_var.get())
            while True:
                try:
                    item = self.log_queue.get_nowait()
                except queue.Empty:
                    break

                if isinstance(item, dict):
                    msg = item.get('msg', '')
                    category = item.get('category')
                    level = item.get('level', 'INFO')
                    levelno = item.get('levelno', logging.INFO)
                    if category == log_helpers.COM2ESP:
                        if not data_paused:
                            data_items.append((msg, "tx"))
                    elif category == log_helpers.ESP2COM:
                        if not data_paused:
                            data_items.append((msg, "rx"))
                    elif category == log_helpers.DATA_UART:
                        data_items.append((msg, "uart"))
                    else:
                        if category == log_helpers.ERR or level == 'ERROR':
                            tag = "err"
                        elif category == log_helpers.WARN or level == 'WARNING':
                            tag = "warn"
                        elif levelno < logging.INFO:
                            tag = "dbg"
                        elif category in (log_helpers.PORT, log_helpers.PORT_CFG):
                            tag = "port"
                        else:
                            tag = None
                        sys_items.append((msg, tag))
                else:
                    sys_items.append((str(item), None))

            if sys_items and hasattr(self, 'sys_log_area') and tk.Text.winfo_exists(self.sys_log_area):
                self.sys_log_area.config(state='normal')
                self._insert_tagged_runs(self.sys_log_area, sys_items)
                try:
                    line_count = int(float(self.sys_log_area.index('end-1c')))
                    if line_count > 1000:
                        self.sys_log_area.delete('1.0', f'{line_count - 800}.0')
                except Exception:
                    pass
                if getattr(self, 'sys_autoscroll_var', None) is None or self.sys_autoscroll_var.get():
                    self.sys_log_area.see(tk.END)
                self.sys_log_area.config(state='disabled')

            if data_items and hasattr(self, 'data_log_area') and tk.Text.winfo_exists(self.data_log_area):
                if len(data_items) > 30:
                    dropped_uart = [it for it in data_items[:-30] if it[1] == "uart"]
                    data_items = dropped_uart + data_items[-30:]
                self.data_log_area.config(state='normal')
                self._insert_tagged_runs(self.data_log_area, data_items)
                try:
                    line_count = int(float(self.data_log_area.index('end-1c')))
                    if line_count > 350:
                        self.data_log_area.delete('1.0', f'{line_count - 300}.0')
                except Exception:
                    pass
                if getattr(self, 'data_autoscroll_var', None) is None or self.data_autoscroll_var.get():
                    self.data_log_area.see(tk.END)
                self.data_log_area.config(state='disabled')

            if hasattr(self, 'telemetry_label') and self.telemetry_label.winfo_exists():
                now_m = time.monotonic()
                eng = self.engine
                is_conn = bool(eng and eng.is_connected())
                eng_key = (id(eng) if eng is not None else 0, is_conn)
                need_telem_refresh = (
                    self._last_telem_ui_t == 0.0
                    or eng_key != self._last_telem_engine_key
                    or (now_m - self._last_telem_ui_t) >= 0.4
                )
                if need_telem_refresh:
                    self._last_telem_ui_t = now_m
                    self._last_telem_engine_key = eng_key
                    self._update_data_record_btn_ui()
                    if is_conn:
                        self._udp_disconnected_since = 0.0
                        t = eng.get_telemetry()
                        last_ms = t['last_rtt_ms']
                        avg_ms = t.get('avg_60s_rtt_ms', t['avg_rtt_ms'])
                        p99_ms = t.get('p99_rtt_ms', t['max_rtt_ms'])
                        fec = t['fec_recoveries']
                        pc_arq = t['arq_retries']
                        esp_arq = t.get('esp_arq_retries', 0)
                        dups = t.get('dup_acks', 0)
                        vcc_now = t.get('esp_vcc_mv', 0)
                        vcc_min = t.get('esp_vcc_min_mv', 0)
                        heap_now = t.get('esp_free_heap', 0)
                        heap_blk = t.get('esp_max_free_block', 0)
                        rx_ovr = t.get('esp_rx_overruns', 0)
                        strict_on = bool(t.get('strict_mode', False))
                        if not self.vcc_monitor_enabled:
                            vcc_part = " | VCC: Off"
                        elif vcc_now > 0:
                            vcc_part = f" | VCC: {vcc_now / 1000.0:.2f}V (Min {(vcc_min or vcc_now) / 1000.0:.2f}V)"
                        elif self._esp_vcc_summary:
                            vcc_part = f" | {self._esp_vcc_summary}"
                        else:
                            vcc_part = ""
                        ram_part = ""
                        ram_crit = (
                            (0 < heap_now < config.ESP_HEAP_CRIT_BYTES)
                            or (0 < heap_blk < config.ESP_HEAP_BLK_CRIT_BYTES)
                        )
                        ram_warn = (
                            (0 < heap_now < config.ESP_HEAP_WARN_BYTES)
                            or (0 < heap_blk < config.ESP_HEAP_BLK_WARN_BYTES)
                        )
                        if ram_crit:
                            ram_part = f" | RAM CRIT: {heap_now / 1024.0:.1f}KB"
                        elif ram_warn:
                            ram_part = f" | RAM LOW: {heap_now / 1024.0:.1f}KB"
                        ovr_part = f" | RX OVR: {rx_ovr}" if rx_ovr > 0 else ""
                        p_cur = self.get_active_theme_palette()
                        if avg_ms < 20.0 and p99_ms < 40.0:
                            color = p_cur["status_ok"]
                        elif avg_ms < 40.0 and p99_ms < 80.0:
                            color = p_cur["status_warn"]
                        else:
                            color = p_cur["status_err"]
                        if ram_crit or rx_ovr > 0:
                            color = p_cur["status_err"]
                        elif ram_warn and color == p_cur["status_ok"]:
                            color = p_cur["status_warn"]
                        strict_part = " [STRICT]" if strict_on else ""
                        new_text = (
                            f"UDP Active{strict_part} | RTT: {last_ms:4.1f} ms "
                            f"(1% Worst: {p99_ms:4.1f}, Avg: {avg_ms:4.1f}) | "
                            f"FEC: {fec} | PC-ARQ: {pc_arq} | ESP-ARQ: {esp_arq} | Dup: {dups}{vcc_part}{ram_part}{ovr_part}"
                        )
                        new_state = (new_text, color)
                        if new_state != self._last_telem_ui_state:
                            self._last_telem_ui_state = new_state
                            self.telemetry_label.config(text=new_text, fg=color)
                    elif eng is not None and getattr(eng, 'strict_aborted', False):
                        p_cur = self.get_active_theme_palette()
                        reason_s = getattr(eng, 'strict_abort_reason', None) or 'Unrecoverable byte loss'
                        new_state = (f"STRICT ABORT: {reason_s} — Bridge halted", p_cur["status_err"])
                        if new_state != self._last_telem_ui_state:
                            self._last_telem_ui_state = new_state
                            self.telemetry_label.config(text=new_state[0], fg=new_state[1])
                    elif eng is not None:
                        p_cur = self.get_active_theme_palette()
                        new_state = ("UDP Telemetry: Handshaking with ESP...", p_cur["status_warn"])
                        if new_state != self._last_telem_ui_state:
                            self._last_telem_ui_state = new_state
                            self.telemetry_label.config(text=new_state[0], fg=new_state[1])
                        if self._udp_disconnected_since == 0.0:
                            self._udp_disconnected_since = now_m
                        elif (
                            "unittest" not in sys.modules
                            and self.wifi_tuning_active
                            and not self.wifi_tuning_busy
                            and not self._wifi_reconnect_busy
                            and not self._wifi_scan_unlocked
                            and not self.pc_hotspot_active
                            and not self._mode_switch_busy
                            and (now_m - self._udp_disconnected_since) >= 3.0
                            and (now_m - self._last_auto_wifi_reconnect) >= 15.0
                        ):
                            self._last_auto_wifi_reconnect = now_m
                            self.reconnect_low_latency_wifi(auto=True)
                    else:
                        p_cur = self.get_active_theme_palette()
                        self._udp_disconnected_since = 0.0
                        if self._strict_abort_banner:
                            new_state = (self._strict_abort_banner, p_cur["status_err"])
                        else:
                            new_state = ("UDP Telemetry: Standby", p_cur["fg_secondary"])
                        if new_state != self._last_telem_ui_state:
                            self._last_telem_ui_state = new_state
                            self.telemetry_label.config(text=new_state[0], fg=new_state[1])
        except Exception:
            pass

        try:
            if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                self._log_poll_after_id = self.root.after(250, self.process_log_queue)
        except Exception:
            pass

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
            return (ESP_BAUD_MIN, ESP_BAUD_MAX)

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

    def connect_to_com(self, auto_start: bool = False):
        if self.connected_to_com and not auto_start:
            self.disconnect_com()
            return

        mode = self.port_mode.get()
        if mode == 'cng':
            success = self._connect_cng_port(auto_start=auto_start)
        else:
            success = self._connect_existing_port()
            if success and auto_start:
                self._start_bridge()

        if success:
            self.update_settings_window()

    def _connect_cng_port(self, auto_start: bool = False):
        self._bridge_starting = True
        if hasattr(self, 'btn') and self.btn and self.btn.winfo_exists():
            self.btn.config(
                state='disabled',
                text="Starting...",
                bg=ACCENT_AMBER,
                activebackground=ACCENT_AMBER_ACTIVE,
            )
        self.port_info.config(text="Setting up virtual CNG1 port...", fg=ACCENT_AMBER)
        self.logger.debug("Requested: Ensure CNG1 (com0com) mapping", extra={"category": log_helpers.PORT})
        drv_key = self.get_selected_com0com_driver_key()

        def _do_connect():
            port_manager.set_selected_driver(drv_key)
            try:
                n, port, created = port_manager.ensure_cng_port()
            except Exception as e:
                n, port, created = None, None, False
                self.logger.error(f"Port setup error: {e}", extra={"category": log_helpers.ERR})

            def _done():
                self._bridge_starting = False
                if getattr(self, '_exiting', False) or not hasattr(self, 'btn') or not self.btn.winfo_exists():
                    return
                self.btn.config(state='normal')
                if not (n and port):
                    self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE)
                    self.port_info.config(text="Port: Not connected", fg=FG_ACCENT)
                    self._show_cng_error()
                    return

                self.pair_id = n
                self.mapped_port = r'\\.\CNG1'
                self.mapped_port_display = f"{port} \u21c4 CNG1"
                self.created_cng = created
                self.use_com0com = True
                self.connected_to_com = True
                self.port_info.config(text=f"Port: {port} \u21c4 CNG1", fg=ACCENT_GREEN)
                inst_ver = port_manager.get_installed_driver_version() or drv_key
                self.logger.info(f"Port Ready: {port} \u21c4 CNG1 (com0com {inst_ver})", extra={"category": log_helpers.PORT})
                self.logger.debug(f"CNCB{n} mapped to {port} (created_now={created})", extra={"category": log_helpers.PORT})
                self.update_settings_window()
                if auto_start:
                    self._start_bridge()
                else:
                    self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE)

            self._safe_ui(_done)

        threading.Thread(target=_do_connect, daemon=True).start()
        return True

    def _show_cng_error(self):
        err = getattr(port_manager, 'last_error', None)
        if err:
            self.logger.error(f"Could not create/verify CNG1: {err}", extra={"category": log_helpers.ERR})
            messagebox.showerror("CNG1 Error", f"Could not create/verify CNG1:\n\n{err}")
        else:
            self.logger.error("Could not verify or create CNG1 port. Check logs for details.", extra={"category": log_helpers.ERR})
            messagebox.showerror("CNG1 Error", "Could not verify or create CNG1 port. Check the System Log for details.")

    def _connect_existing_port(self):
        com = self.selected_com.get()
        if not com:
            messagebox.showwarning(
                "Select COM Port",
                "Please select an existing COM port in Settings \u2192 Connection (or switch to virtual CNG1).",
            )
            return False

        self.mapped_port = com
        self.mapped_port_display = com
        self.created_cng = False
        self.use_com0com = False
        self.connected_to_com = True
        self.logger.info(f"Using existing COM port: {com}", extra={"category": log_helpers.PORT})
        self.port_info.config(text=f"Port: {com}", fg=ACCENT_GREEN)
        return True

    def disconnect_com(self):
        if self.engine:
            eng = self.engine
            self.engine = None
            eng.stop()
            if hasattr(self, 'btn') and self.btn and self.btn.winfo_exists():
                self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE, state='normal')
            self.logger.info("Bridge stopped", extra={"category": log_helpers.SYS})

        if self.created_cng and self.pair_id:
            try:
                port_manager.remove_cng_port(self.pair_id)
                self.logger.debug(f"Removed com0com pair {self.pair_id} on disconnect", extra={"category": log_helpers.PORT})
            except Exception as e:
                self.logger.error(f"Failed to remove com0com pair {self.pair_id}: {e}", extra={"category": log_helpers.ERR})
            self.created_cng = False
            self.pair_id = None

        self.mapped_port = None
        self.mapped_port_display = None
        self.use_com0com = True
        self.connected_to_com = False
        if hasattr(self, 'port_info') and self.port_info and self.port_info.winfo_exists():
            self.port_info.config(text="Port: Not connected", fg=FG_ACCENT)
        self.update_settings_window()

    def toggle(self):
        if self._bridge_starting:
            return
        if self.engine:
            self._stop_bridge()
            return

        mode = self.port_mode.get()
        if mode == 'cng':
            # Reuse active CNG1 pair if already connected; otherwise auto-create & start in 1 click
            if self.connected_to_com and self.use_com0com and self.mapped_port:
                self._start_bridge()
            else:
                if self.connected_to_com and not self.use_com0com:
                    self.disconnect_com()
                self._connect_cng_port(auto_start=True)
        else:
            desired_com = self.selected_com.get().strip()
            if self.connected_to_com and (not self.use_com0com) and self.mapped_port == desired_com and desired_com:
                self._start_bridge()
            else:
                if self.connected_to_com:
                    self.disconnect_com()
                if self._connect_existing_port():
                    self.update_settings_window()
                    self._start_bridge()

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
        self._strict_abort_banner = None
        self.save_gui_settings()
        if self.capture_auto_start_var.get() and not (self._data_capture and self._data_capture.is_active):
            self.start_data_capture(auto_started=True)
        engine_ref = []
        new_engine = BridgeEngine(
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
            strict_mode=bool(self.strict_mode_var.get()),
            data_capture=self._data_capture,
            on_esp_discovered=lambda ip: self._safe_ui(lambda ip=ip: self.esp_host_var.set(ip)),
            on_esp_status=self._handle_esp_status,
            on_session_connected=self._on_bridge_session_connected,
            on_strict_abort=lambda reason: self._on_bridge_strict_abort(reason, engine_ref[0] if engine_ref else None),
        )
        engine_ref.append(new_engine)
        self.engine = new_engine
        if hasattr(self.engine, 'desync_gap_timeout_s'):
            self.engine.desync_gap_timeout_s = config.DESYNC_GAP_TIMEOUT_S_DEFAULT
        self.engine.log_hex_traffic = not bool(self.data_paused_var.get())
        self.engine.verbose_logging = bool(self.verbose_logging_var.get())
        self.engine.start()
        self.btn.config(text="STOP BRIDGE", bg=ACCENT_RED, activebackground=ACCENT_RED_ACTIVE)
        self.logger.debug(f"Bridge started (Target ESP: {target_esp_host}, Transport: ULL-RUDP)", extra={"category": log_helpers.SYS})

    def _stop_bridge(self):
        self._strict_abort_banner = None
        if self.engine:
            eng = self.engine
            self.engine = None
            eng.stop()
            if self._data_capture is not None and self._capture_auto_started:
                self.stop_data_capture()
            self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE)
            self.logger.info("Bridge stopped", extra={"category": log_helpers.SYS})

    def on_strict_mode_toggled(self):
        """Handle Strict Lossless Mode checkbox change from Settings or Quick Actions."""
        enabled = bool(self.strict_mode_var.get())
        self.save_gui_settings()
        state_str = "ENABLED" if enabled else "DISABLED"
        if self.engine is not None:
            self.logger.info(
                f"Strict Lossless Mode {state_str} — stop and restart bridge to negotiate with ESP",
                extra={"category": log_helpers.SYS},
            )
        else:
            self.logger.info(
                f"Strict Lossless Mode {state_str} (will apply on next START BRIDGE)",
                extra={"category": log_helpers.SYS},
            )

    def _on_bridge_strict_abort(self, reason: str, aborted_eng=None):
        """Worker callback invoked when Strict Mode halts the bridge on unrecoverable data loss."""
        def _finish_ui():
            if aborted_eng is not None and self.engine is not aborted_eng:
                return
            eng = self.engine
            self.engine = None
            if eng is not None:
                threading.Thread(target=eng.stop, daemon=True).start()
            if self._data_capture is not None and self._capture_auto_started:
                self.stop_data_capture()
            self._strict_abort_banner = f"STRICT ABORT: {reason} — Bridge halted"
            self._last_telem_ui_state = None
            try:
                self.btn.config(text="START BRIDGE", bg=ACCENT_GREEN, activebackground=ACCENT_GREEN_ACTIVE)
                self.telemetry_label.config(text=self._strict_abort_banner, fg=ACCENT_RED)
            except Exception:
                pass

        self._safe_ui(_finish_ui)

    def reset_esp(self):
        target_esp_host = self.esp_host_var.get().strip() or '192.168.4.1'

        def _do_reset():
            if self.engine and hasattr(self.engine, 'is_connected') and self.engine.is_connected():
                self.logger.info("Sending restart command to ESP...", extra={"category": log_helpers.SYS})
                reply = self.engine.restart_esp()
                if reply:
                    self.logger.info(f"ESP response: {reply}", extra={"category": log_helpers.SYS})
                else:
                    self.logger.error("Failed to restart ESP via active bridge", extra={"category": log_helpers.ERR})
            else:
                self.logger.info(f"Connecting to ESP ({target_esp_host}:24) to send restart...", extra={"category": log_helpers.SYS})
                reply = send_esp_control_command(target_esp_host, "RESTART", timeout=3.0)
                if reply and not reply.startswith("ERR"):
                    self.logger.info(f"ESP response: {reply}", extra={"category": log_helpers.SYS})
                else:
                    self.logger.error(f"Failed to reset ESP: {reply}", extra={"category": log_helpers.ERR})

        threading.Thread(target=_do_reset, daemon=True).start()

    def flush_com_fifo(self):
        """Purge Windows COM driver queues, bridge software buffers, and ESP hardware UART FIFOs."""
        target_host = self.esp_host_var.get().strip() or '192.168.4.1'

        def _do_flush():
            self.logger.info("Flushing COM port buffers, software queues, and ESP FIFOs...", extra={"category": log_helpers.SYS})
            # 1. Flush Python engine reorder, sliding window, and Win32 COM buffers under _serial_lock
            if self.engine and hasattr(self.engine, 'flush_buffers'):
                self.engine.flush_buffers()
            elif self.engine and getattr(self.engine, 'ser', None) and self.engine.ser.is_open:
                try:
                    from core.win32_utils import purge_comm_all
                    purge_comm_all(self.engine.ser)
                except Exception as e:
                    self.logger.warning(f"Win32 COM flush warning: {e}", extra={"category": log_helpers.WARN})

            # 2. Send FLUSH command to ESP via TCP Port 24 (using engine._ctrl_lock when connected)
            try:
                if self.engine and self.engine.is_connected():
                    reply = self.engine.send_control_command("FLUSH", expect_prefix="OK", timeout=2.0)
                else:
                    reply = send_esp_control_command(target_host, "FLUSH", timeout=2.0)
                if reply and "OK" in reply:
                    self.logger.info("Flush complete: COM buffers, reorder queues, and ESP UART FIFOs cleared.", extra={"category": log_helpers.SYS})
                else:
                    self.logger.info(f"Local COM and bridge queues flushed (ESP FLUSH response: {reply})", extra={"category": log_helpers.SYS})
            except Exception as e:
                self.logger.warning(f"ESP TCP flush command warning: {e}", extra={"category": log_helpers.WARN})

        threading.Thread(target=_do_flush, daemon=True).start()

    def _auto_restart_bridge_after_ota(self, host=None, ensure_com: bool = False):
        def _wait_and_start():
            self.logger.info("Waiting 2.0s for ESP reboot...", extra={"category": log_helpers.SYS})
            time.sleep(2.0)

            def _do_start():
                if getattr(self, '_exiting', False):
                    return
                if not self.engine:
                    if not self.mapped_port and ensure_com:
                        if self.port_mode.get() == 'cng':
                            try:
                                n, port, created = port_manager.ensure_cng_port()
                                if n and port:
                                    self.pair_id = n
                                    self.mapped_port = r'\\.\CNG1'
                                    self.mapped_port_display = f"{port} \u21c4 CNG1"
                                    self.created_cng = created
                                    self.use_com0com = True
                                    self.connected_to_com = True
                                    self.port_info.config(text=f"Port: {port} \u21c4 CNG1", fg=ACCENT_GREEN)
                                    self.logger.info(f"Port Ready: {port} \u21c4 CNG1", extra={"category": log_helpers.PORT})
                                    self.update_settings_window()
                            except Exception as e:
                                self.logger.error(f"Auto-connect CNG1 error: {e}", extra={"category": log_helpers.ERR})
                    if self.mapped_port:
                        self.logger.info("Auto-starting bridge now...", extra={"category": log_helpers.SYS})
                        self._start_bridge()
                    else:
                        self.logger.info("Skipping bridge auto-start after OTA: COM port is not connected.", extra={"category": log_helpers.SYS})

            self._safe_ui(_do_start)

        threading.Thread(target=_wait_and_start, daemon=True).start()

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

            phy = cfg.get('PHY', '11G').upper()
            rate = cfg.get('RATE', '12M').upper()
            self._esp_active_phy_mode = phy
            self._esp_active_rate = rate
            self.settings_dialog.sync_phy_and_rate_from_esp(phy, rate)
            self._rebuild_live_rate_submenu()

            power = cfg.get('POWER', '82')
            for val in [
                '20.5 dBm (Max SNR - 82) [Recommended]',
                '17.0 dBm (High - 68)',
                '13.0 dBm (Medium - 52)',
                '10.0 dBm (Low - 40)',
            ]:
                if f"- {power})" in val:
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

            if 'VCC_MON' in cfg:
                esp_vcc_mon = (str(cfg['VCC_MON']).strip() != '0')
                desired_vcc_mon = bool(self.vcc_monitor_var.get())
                if esp_vcc_mon != desired_vcc_mon:
                    self.set_vcc_monitor(desired_vcc_mon, quiet_if_offline=True)
                else:
                    self.settings_dialog.update_vcc_status_ui()

            if 'VCC' in cfg:
                try:
                    v_now = int(cfg['VCC'])
                    v_min = int(cfg.get('VCC_MIN', v_now))
                    v_boot = int(cfg.get('VCC_BOOT', v_now))
                    v_rip = int(cfg.get('VCC_RIPPLE', max(0, v_now - v_min)))
                    if v_now > 0:
                        self._esp_vcc_summary = f"VCC: {v_now / 1000.0:.2f}V (Min {v_min / 1000.0:.2f}V)"
                        if v_min < 3050 or (v_boot - v_min) > 150 or v_rip > 150:
                            self.logger.warning(
                                f"ESP 3.3V power rail sag/ripple detected! Now={v_now} mV, Min={v_min} mV, "
                                f"Boot={v_boot} mV, Ripple={v_rip} mV (check regulator & 470uF bulk cap)",
                                extra={"category": log_helpers.WARN},
                            )
                except ValueError:
                    pass

            self.settings_dialog.on_esp_mode_change()

        self._safe_ui(_update_ui)

    def on_exit(self):
        # Guard against re-entrant WM_DELETE_WINDOW clicks while teardown is running
        if getattr(self, '_exiting', False):
            return
        self._exiting = True

        if getattr(self, '_log_poll_after_id', None) is not None:
            try:
                self.root.after_cancel(self._log_poll_after_id)
            except Exception:
                pass
            self._log_poll_after_id = None
        self._abort_wifi_scan_unlock()
        self._stop_offline_ncsi_responder()
        self.stop_data_capture(silent=True)
        self._stop_async_file_logging()
        self.save_gui_settings()

        # Close child windows immediately so they cannot freeze or accept clicks during exit
        if hasattr(self, 'telemetry_graph') and self.telemetry_graph:
            try:
                self.telemetry_graph.destroy()
            except Exception:
                pass

        if hasattr(self, 'settings_dialog') and self.settings_dialog and self.settings_dialog.win:
            try:
                if tk.Toplevel.winfo_exists(self.settings_dialog.win):
                    self.settings_dialog.win.destroy()
            except Exception:
                pass
            self.settings_dialog.win = None
            self.settings_window = None

        try:
            self.disconnect_com()
        except Exception as e:
            self.logger.error(f"Error during disconnect on exit: {e}")

        # Auto-cleanup: if PC Hotspot (or *MSLOOP) or Low-Latency Wi-Fi is active, disable both cleanly on exit.
        need_hs = bool(self.pc_hotspot_active)
        need_ll = bool(self.wifi_tuning_active)
        hs_state_path = get_pc_hotspot_state_path()
        wt_backup_path = get_wifi_tuning_backup_path()
        if not need_hs and os.path.isfile(hs_state_path):
            try:
                with open(hs_state_path, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                if isinstance(d, dict) and (d.get("Active") is True or d.get("LoopbackTouched") is True):
                    need_hs = True
            except Exception:
                pass
        if not need_ll and os.path.isfile(wt_backup_path):
            try:
                with open(wt_backup_path, "r", encoding="utf-8-sig") as f:
                    wb = json.load(f)
                if isinstance(wb, dict) and wb.get("Active") is True:
                    need_ll = True
            except Exception:
                pass

        if need_hs or need_ll:
            # Show closing state and run PowerShell teardown off the Tk main thread while pumping
            # UI events so Windows NEVER marks the app "Not Responding" or kills _MEIPASS mid-restore.
            try:
                if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                    self.root.title("Closing — Restoring Wi-Fi settings, please wait...")
                    if hasattr(self, 'telemetry_label') and self.telemetry_label:
                        self.telemetry_label.config(text="Restoring Windows Wi-Fi settings before exit...", fg=ACCENT_AMBER)
                    self.root.update()
            except Exception:
                pass

            done_ev = threading.Event()
            err_box = [None]

            def _teardown_worker():
                try:
                    self._run_network_teardown_sync(
                        disable_hotspot=need_hs,
                        disable_low_latency=need_ll,
                    )
                except Exception as exc:
                    err_box[0] = exc
                finally:
                    done_ev.set()

            t_td = threading.Thread(target=_teardown_worker, daemon=True)
            t_td.start()
            deadline = time.monotonic() + 65.0
            while not done_ev.wait(timeout=0.05):
                try:
                    if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                        self.root.update()
                except Exception:
                    pass
                if time.monotonic() >= deadline:
                    self.logger.error("Timed out waiting for network teardown on exit.")
                    break
            if err_box[0] is not None:
                self.logger.error(f"Error restoring network state on exit: {err_box[0]}")

        try:
            if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                self.root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    enable_windows_dpi_awareness()
    root = tk.Tk()
    app = TuningBridgeApp(root)
    root.mainloop()

