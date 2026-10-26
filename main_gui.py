import threading
import socket
import queue
import time
import re
import os
import sys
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
    """Locate the bundled firmware.bin within the PyInstaller bundle or local directory."""
    if getattr(sys, 'frozen', False):
        p = os.path.join(getattr(sys, '_MEIPASS', ''), "firmware.bin")
        if os.path.isfile(p):
            return p
    local_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "firmware.bin")
    if os.path.isfile(local_p):
        return local_p
    pio_p = r"c:\Users\omari\Documents\PlatformIO\Projects\esp_serial_bridge_v4\.pio\build\esp01_1m\firmware.bin"
    if os.path.isfile(pio_p):
        return pio_p
    return None


class GUIHandler(logging.Handler):
    """Logging handler that forwards formatted log records to the thread-safe GUI log queue."""
    def __init__(self, app):
        super().__init__()
        self.app = app

    def emit(self, record):
        try:
            # Produce a small payload and enqueue it. Do NOT access tkinter vars here (thread-unsafe).
            msg = self.format(record)
            if not msg.endswith('\n'):
                msg += '\n'
            payload = {
                'msg': msg,
                'category': getattr(record, 'category', None),
                'level': record.levelname,
                'raw': getattr(record, 'raw_bytes', None),
            }
            # Non-blocking enqueue; queue can be drained by the main thread
            self.app.log_queue.put(payload)
        except Exception:
            # Never let logging errors crash the application
            pass


APP_VERSION = "4.6"


class TuningBridgeApp:
    # =========================================================================
    # Initialization
    # =========================================================================

    def __init__(self, root):
        self.root = root
        self.root.title(f"Wireless UART Bridge v{APP_VERSION} by omar ibrahim")
        self.root.geometry("760x620")
        self.root.minsize(640, 480)

        self._init_state()
        self._init_logging()
        self._build_status_bar(root)
        self._build_log_area(root)
        self._build_bottom_controls(root)

        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)

        # Note: do not auto-initialize com0com on startup. Wait for user to press Connect.
        self.logger.info(f"Wireless UART Bridge v{APP_VERSION} started. Press 'Connect to COM' to initialize ports.", extra={"category": log_helpers.SYS})

    def _init_state(self):
        """Initialize all instance variables and Tk variables."""
        self.pair_id = None
        self.engine = None
        self.created_cng = False
        self.mapped_port = None
        self.use_com0com = True
        self.connected_to_com = False
        self.settings_window = None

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

        # Use the CategoryFormatter to ensure consistent timestamp + [CATEGORY] output
        fmt = log_helpers.CategoryFormatter('%(message)s')

        # Stream handler for console (INFO level so synchronous console I/O never stalls high-speed DEBUG data traffic)
        sh = logging.StreamHandler()
        sh.setLevel(logging.INFO)
        sh.setFormatter(fmt)
        self.logger.addHandler(sh)
        # GUI handler (receives all records including DEBUG data traffic asynchronously via queue)
        self.gui_handler = GUIHandler(self)
        self.gui_handler.setFormatter(fmt)
        self.logger.addHandler(self.gui_handler)

        self.log_queue = queue.Queue()
        self.root.after(50, self.process_log_queue)

        today_str = datetime.date.today().strftime('%Y-%m-%d')
        self.logger.info(f"=== Log Session Started: {today_str} ===", extra={"category": log_helpers.SYS})

    def _build_status_bar(self, root):
        """Build the app title and port status label."""
        tk.Label(root, text="Wireless UART Bridge", font=("Arial", 12, "bold")).pack(pady=5)
        self.port_info = tk.Label(root, text="Port: Not connected", font=("Arial", 10))
        self.port_info.pack()

    def _build_log_area(self, root):
        """Build the split scrollable log areas (System/Events on top, Data on bottom) with a draggable splitter."""
        self.paned_window = ttk.PanedWindow(root, orient=tk.VERTICAL)
        self.paned_window.pack(padx=10, pady=(5, 5), fill=tk.BOTH, expand=True)

        # -------------------------------------------------------------
        # 1. Top Pane: System & Event Log
        # -------------------------------------------------------------
        sys_frame = tk.LabelFrame(self.paned_window, text=" System & Event Log ", font=("Arial", 9, "bold"))

        sys_ctrl_bar = tk.Frame(sys_frame)
        sys_ctrl_bar.pack(fill=tk.X, padx=4, pady=(2, 2))

        tk.Checkbutton(sys_ctrl_bar, text="Auto-scroll", variable=self.sys_autoscroll_var, font=("Arial", 8)).pack(side='right')
        clear_sys_btn = tk.Button(sys_ctrl_bar, text="Clear", command=self.clear_sys_log, font=("Arial", 8), padx=6, pady=0)
        clear_sys_btn.pack(side='right', padx=(0, 6))

        self.sys_log_area = scrolledtext.ScrolledText(sys_frame, height=9, font=("Consolas", 9), state='disabled', wrap=tk.WORD)
        self.sys_log_area.pack(padx=4, pady=(0, 4), fill=tk.BOTH, expand=True)
        # Keep self.log_area as alias for backward compatibility
        self.log_area = self.sys_log_area

        self.paned_window.add(sys_frame, weight=1)

        # -------------------------------------------------------------
        # 2. Bottom Pane: Data Traffic Log (COM ⇄ ESP)
        # -------------------------------------------------------------
        data_frame = tk.LabelFrame(self.paned_window, text=" Data Traffic (COM ⇄ ESP) ", font=("Arial", 9, "bold"))

        data_ctrl_bar = tk.Frame(data_frame)
        data_ctrl_bar.pack(fill=tk.X, padx=4, pady=(2, 2))

        tk.Checkbutton(data_ctrl_bar, text="Auto-scroll", variable=self.data_autoscroll_var, font=("Arial", 8)).pack(side='right')
        clear_data_btn = tk.Button(data_ctrl_bar, text="Clear", command=self.clear_data_log, font=("Arial", 8), padx=6, pady=0)
        clear_data_btn.pack(side='right', padx=(0, 6))

        self.data_log_area = scrolledtext.ScrolledText(data_frame, height=9, font=("Consolas", 9), state='disabled', wrap=tk.CHAR)
        self.data_log_area.pack(padx=4, pady=(0, 4), fill=tk.BOTH, expand=True)

        self.paned_window.add(data_frame, weight=1)

    def _build_bottom_controls(self, root):
        """Build the bottom bar with Settings and Reset ESP buttons on bottom left and action buttons centered."""
        bottom_frame = tk.Frame(root)
        bottom_frame.pack(fill=tk.X, padx=6, pady=6)

        left_frame = tk.Frame(bottom_frame)
        left_frame.pack(side='left')

        self.settings_btn = tk.Button(left_frame, text="Settings", command=self.open_settings_window)
        self.settings_btn.pack(side='left')

        self.reset_esp_btn = tk.Button(left_frame, text="Reset ESP", command=self.reset_esp)
        self.reset_esp_btn.pack(side='left', padx=5)

        center_frame = tk.Frame(bottom_frame)
        center_frame.pack(side='left', expand=True)

        self.connect_btn = tk.Button(center_frame, text="Connect to COM", command=self.connect_to_com)
        self.connect_btn.pack(side='left', padx=5)

        self.btn = tk.Button(center_frame, text="START BRIDGE", bg="green", fg="white", command=self.toggle)
        self.btn.pack(side='left', padx=5)

    # =========================================================================
    # Port helpers
    # =========================================================================

    def get_com_ports(self):
        """Return a list of available COM port names (e.g., ['COM3', 'COM4'])."""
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
        """Run the com0com cleanup loop in a background thread to clear stale virtual port mappings without freezing UI."""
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
    # Settings window
    # =========================================================================

    def open_settings_window(self):
        """Open the settings window, or bring it to front if already open."""
        if self.settings_window and tk.Toplevel.winfo_exists(self.settings_window):
            self.settings_window.deiconify()
            self.settings_window.lift()
            self.update_settings_window()
            return

        self.settings_window = tk.Toplevel(self.root)
        self.settings_window.title(f"Settings - Wireless Bridge v{APP_VERSION}")
        self.settings_window.geometry("530x645")
        self.settings_window.resizable(False, False)
        self.settings_window.protocol("WM_DELETE_WINDOW", self.close_settings_window)

        # Tabbed notebook interface
        self.settings_notebook = ttk.Notebook(self.settings_window)
        self.settings_notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 2))

        tab_com = ttk.Frame(self.settings_notebook, padding=6)
        tab_esp = ttk.Frame(self.settings_notebook, padding=6)
        self.settings_notebook.add(tab_com, text=" COM Port & Policy ")
        self.settings_notebook.add(tab_esp, text=" ESP Wi-Fi & PHY Settings ")

        # Tab 1: COM Settings
        self._build_port_settings(tab_com)
        self._build_policy_settings(tab_com)
        self._build_logging_settings(tab_com)

        # Tab 2: ESP Wi-Fi & PHY Settings
        self._build_esp_wifi_settings(tab_esp)

        close_frame = tk.Frame(self.settings_window, padx=8, pady=2)
        close_frame.pack(fill=tk.X, pady=(2, 6))
        close_btn = tk.Button(close_frame, text="Close", command=self.close_settings_window)
        close_btn.pack(side='right')

        self.update_settings_window()

    def _build_port_settings(self, parent):
        """Build the COM Port Settings section of the settings window."""
        port_frame = tk.LabelFrame(parent, text="COM Port Settings")
        port_frame.pack(fill=tk.X, pady=4)

        virtual_row = tk.Frame(port_frame)
        virtual_row.pack(fill=tk.X, pady=2)
        tk.Radiobutton(virtual_row, text="Use virtual CNG1 (com0com)", variable=self.port_mode, value='cng', command=self.on_port_mode_change).pack(side='left', anchor='w')
        cleanup_btn = tk.Button(virtual_row, text="Cleanup all com0com ports", command=self.cleanup_virtual_ports)
        cleanup_btn.pack(side='left', padx=(8, 0))

        tk.Radiobutton(port_frame, text="Use existing COM port", variable=self.port_mode, value='existing', command=self.on_port_mode_change).pack(anchor='w', pady=2)

        existing_frame = tk.Frame(port_frame)
        existing_frame.pack(fill=tk.X, pady=2)
        self.combobox = ttk.Combobox(existing_frame, values=[], textvariable=self.selected_com, state='disabled', width=20)
        self.combobox.pack(side='left')
        refresh_btn = tk.Button(existing_frame, text='Refresh', command=self.refresh_ports)
        refresh_btn.pack(side='left', padx=6)
        self.on_port_mode_change()

        self.port_status_label = tk.Label(port_frame, text="Current port: Not connected")
        self.port_status_label.pack(anchor='w', pady=4)

    def _build_policy_settings(self, parent):
        """Build the COM Port Policy section (force / whitelist) of the settings window."""
        policy_frame = tk.LabelFrame(parent, text="COM Port Policy")
        policy_frame.pack(fill=tk.X, pady=4)

        rb_force = tk.Radiobutton(policy_frame, text="Force", variable=self.com_setting_policy, value='force', command=self.update_settings_window)
        rb_force.pack(anchor='w', pady=2)
        rb_whitelist = tk.Radiobutton(policy_frame, text="Whitelist", variable=self.com_setting_policy, value='whitelist', command=self.update_settings_window)
        rb_whitelist.pack(anchor='w', pady=2)

        # --- Force sub-frame ---
        self.force_frame = tk.Frame(policy_frame)
        self.force_frame.pack(fill=tk.X, pady=2)

        parity_frame = tk.Frame(self.force_frame)
        parity_frame.pack(fill=tk.X, pady=2)
        tk.Label(parity_frame, text="Parity:").pack(side='left')
        self.parity_menu = ttk.Combobox(parity_frame, values=['None', 'Even', 'Odd'], textvariable=self.com_parity_option, state='readonly', width=12)
        self.parity_menu.pack(side='left', padx=6)

        bytesize_frame = tk.Frame(self.force_frame)
        bytesize_frame.pack(fill=tk.X, pady=2)
        tk.Label(bytesize_frame, text="Bytesize:").pack(side='left')
        self.bytesize_menu = ttk.Combobox(bytesize_frame, values=['5', '6', '7', '8'], textvariable=self.com_bytesize_option, state='readonly', width=12)
        self.bytesize_menu.pack(side='left', padx=6)

        stopbits_frame = tk.Frame(self.force_frame)
        stopbits_frame.pack(fill=tk.X, pady=2)
        tk.Label(stopbits_frame, text="Stop bits:").pack(side='left')
        self.stopbits_menu = ttk.Combobox(stopbits_frame, values=['1', '2'], textvariable=self.com_stopbits_option, state='readonly', width=12)
        self.stopbits_menu.pack(side='left', padx=6)

        force_baud_frame = tk.Frame(self.force_frame)
        force_baud_frame.pack(fill=tk.X, pady=2)
        tk.Label(force_baud_frame, text="Force baud:").pack(side='left')
        self.force_baud_entry = tk.Entry(force_baud_frame, textvariable=self.force_baud_var, width=12)
        self.force_baud_entry.pack(side='left', padx=6)

        # --- Whitelist sub-frame ---
        self.whitelist_frame = tk.Frame(policy_frame)

        parity_whitelist_frame = tk.LabelFrame(self.whitelist_frame, text="Parity whitelist")
        parity_whitelist_frame.pack(fill=tk.X, pady=2)
        for option in ['None', 'Even', 'Odd']:
            cb = tk.Checkbutton(parity_whitelist_frame, text=option, variable=self.whitelist_parity_vars[option], command=self.update_settings_window)
            cb.pack(side='left', padx=4)

        bytesize_whitelist_frame = tk.LabelFrame(self.whitelist_frame, text="Bytesize whitelist")
        bytesize_whitelist_frame.pack(fill=tk.X, pady=2)
        for value in ['5', '6', '7', '8']:
            cb = tk.Checkbutton(bytesize_whitelist_frame, text=value, variable=self.whitelist_bytesize_vars[value], command=self.update_settings_window)
            cb.pack(side='left', padx=4)

        stopbits_whitelist_frame = tk.LabelFrame(self.whitelist_frame, text="Stop bits whitelist")
        stopbits_whitelist_frame.pack(fill=tk.X, pady=2)
        for value in ['1', '2']:
            cb = tk.Checkbutton(stopbits_whitelist_frame, text=value, variable=self.whitelist_stopbits_vars[value], command=self.update_settings_window)
            cb.pack(side='left', padx=4)

        baud_frame = tk.Frame(self.whitelist_frame)
        baud_frame.pack(fill=tk.X, pady=2)
        tk.Label(baud_frame, text="Baud range:").pack(side='left')
        self.baud_min_entry = tk.Entry(baud_frame, textvariable=self.baud_min_var, width=8)
        self.baud_min_entry.pack(side='left', padx=(4, 2))
        tk.Label(baud_frame, text="to").pack(side='left')
        self.baud_max_entry = tk.Entry(baud_frame, textvariable=self.baud_max_var, width=8)
        self.baud_max_entry.pack(side='left', padx=(2, 6))

        tk.Label(baud_frame, text="Default baud:").pack(side='left', padx=(6, 2))
        self.whitelist_default_baud_entry = tk.Entry(baud_frame, textvariable=self.whitelist_default_baud_var, width=8)
        self.whitelist_default_baud_entry.pack(side='left', padx=(2, 4))

    def _build_logging_settings(self, parent):
        """Build the Logging & Diagnostics section of the settings window."""
        log_frame = tk.LabelFrame(parent, text="Logging & Diagnostics")
        log_frame.pack(fill=tk.X, pady=4)

        file_chk = tk.Checkbutton(log_frame, text="Enable file logging", variable=self.file_logging_var, command=self.toggle_file_logging)
        file_chk.pack(anchor='w', pady=2)
        browse_frame = tk.Frame(log_frame)
        browse_frame.pack(fill=tk.X, pady=2)
        browse_btn = tk.Button(browse_frame, text="Browse...", command=self.browse_log_file)
        browse_btn.pack(side='left')
        self.log_file_label = tk.Label(browse_frame, text=self.log_file_path or "No file selected", anchor='w')
        self.log_file_label.pack(side='left', padx=8)

    def _build_esp_wifi_settings(self, parent):
        """Build the ESP Wi-Fi mode and PHY configuration tab."""
        pad_frame = tk.Frame(parent, padx=6, pady=6)
        pad_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Target Host & Discovery
        host_frame = tk.LabelFrame(pad_frame, text=" ESP Address & Discovery ", font=("Arial", 9, "bold"))
        host_frame.pack(fill=tk.X, pady=(0, 6))

        h_row = tk.Frame(host_frame, padx=6, pady=6)
        h_row.pack(fill=tk.X)
        tk.Label(h_row, text="Target IP / Host:").pack(side='left')
        self.esp_host_entry = tk.Entry(h_row, textvariable=self.esp_host_var, width=16)
        self.esp_host_entry.pack(side='left', padx=6)

        discover_btn = tk.Button(h_row, text="Discover ESP", command=self.discover_esp_bridge, padx=6)
        discover_btn.pack(side='left', padx=4)

        read_btn = tk.Button(h_row, text="Query ESP", command=self.query_esp_settings, padx=6)
        read_btn.pack(side='left', padx=4)

        h_row2 = tk.Frame(host_frame, padx=6, pady=2)
        h_row2.pack(fill=tk.X, pady=(0, 4))
        tk.Checkbutton(h_row2, text="Auto-discover ESP IP on Start & Reconnect",
                       variable=self.esp_auto_discover_var).pack(side='left')

        # 2. Operating Mode
        mode_frame = tk.LabelFrame(pad_frame, text=" Wi-Fi Operating Mode ", font=("Arial", 9, "bold"))
        mode_frame.pack(fill=tk.X, pady=6)

        m_row = tk.Frame(mode_frame, padx=6, pady=4)
        m_row.pack(fill=tk.X)
        tk.Radiobutton(m_row, text="SoftAP (ESP Creates Hotspot)", variable=self.esp_wifi_mode_var,
                       value='AP', command=self.on_esp_mode_change).pack(side='left', padx=4)
        tk.Radiobutton(m_row, text="Station (ESP Joins Router/Hotspot)", variable=self.esp_wifi_mode_var,
                       value='STA', command=self.on_esp_mode_change).pack(side='left', padx=10)

        # 2a. SoftAP settings sub-frame
        self.ap_frame = tk.LabelFrame(mode_frame, text="SoftAP Parameters")
        self.ap_frame.pack(fill=tk.X, padx=6, pady=4)

        ap_row1 = tk.Frame(self.ap_frame, pady=2)
        ap_row1.pack(fill=tk.X, padx=4)
        tk.Label(ap_row1, text="SSID:", width=12, anchor='w').pack(side='left')
        tk.Entry(ap_row1, textvariable=self.esp_ap_ssid_var, width=24).pack(side='left', padx=4)

        ap_row2 = tk.Frame(self.ap_frame, pady=2)
        ap_row2.pack(fill=tk.X, padx=4)
        tk.Label(ap_row2, text="Password:", width=12, anchor='w').pack(side='left')
        tk.Entry(ap_row2, textvariable=self.esp_ap_pass_var, width=24).pack(side='left', padx=4)

        ap_row3 = tk.Frame(self.ap_frame, pady=2)
        ap_row3.pack(fill=tk.X, padx=4)
        tk.Label(ap_row3, text="RF Channel:", width=12, anchor='w').pack(side='left')
        self.ap_channel_combo = ttk.Combobox(
            ap_row3,
            values=[str(ch) for ch in range(1, 14)],
            textvariable=self.esp_ap_channel_var,
            width=22,
            state='readonly'
        )
        self.ap_channel_combo.pack(side='left', padx=4)

        # 2b. STA settings sub-frame
        self.sta_frame = tk.LabelFrame(mode_frame, text="Station (STA) Parameters")

        sta_row1 = tk.Frame(self.sta_frame, pady=2)
        sta_row1.pack(fill=tk.X, padx=4)
        tk.Label(sta_row1, text="Router SSID:", width=12, anchor='w').pack(side='left')
        self.sta_ssid_combo = ttk.Combobox(sta_row1, textvariable=self.esp_sta_ssid_var, width=45)
        self.sta_ssid_combo.pack(side='left', padx=4)
        self.sta_ssid_combo.bind('<<ComboboxSelected>>', self._on_sta_ssid_selected)

        self.scan_wifi_btn = tk.Button(sta_row1, text="🔍 Scan", font=("Arial", 8, "bold"),
                                       bg="#007acc", fg="white", command=self.scan_wifi_networks, padx=4)
        self.scan_wifi_btn.pack(side='left', padx=4)

        sta_row2 = tk.Frame(self.sta_frame, pady=2)
        sta_row2.pack(fill=tk.X, padx=4)
        tk.Label(sta_row2, text="Password:", width=12, anchor='w').pack(side='left')
        tk.Entry(sta_row2, textvariable=self.esp_sta_pass_var, width=24).pack(side='left', padx=4)

        sta_row3 = tk.Frame(self.sta_frame, pady=2)
        sta_row3.pack(fill=tk.X, padx=4)
        tk.Label(sta_row3, text="Static IP:", width=12, anchor='w').pack(side='left')
        tk.Entry(sta_row3, textvariable=self.esp_sta_ip_var, width=24).pack(side='left', padx=4)
        tk.Label(sta_row3, text="(use DHCP or IP)", font=("Arial", 8), fg="gray").pack(side='left', padx=4)

        sta_note = tk.Label(self.sta_frame, text="* Fail-safe: ESP falls back to SoftAP (ESP-01S_Bridge) if router unreachable in 20s.",
                            font=("Arial", 8, "italic"), fg="#0055aa")
        sta_note.pack(anchor='w', padx=4, pady=(2, 4))

        # 3. PHY & RF Power Settings
        phy_frame = tk.LabelFrame(pad_frame, text=" PHY Mode & RF Power ", font=("Arial", 9, "bold"))
        phy_frame.pack(fill=tk.X, pady=6)

        p_row1 = tk.Frame(phy_frame, padx=6, pady=4)
        p_row1.pack(fill=tk.X)
        tk.Label(p_row1, text="PHY Mode:", width=12, anchor='w').pack(side='left')
        phy_combo = ttk.Combobox(p_row1, values=[
            '11N (802.11n - Lowest Latency)',
            '11G (802.11g - 54 Mbps)',
            '11B (802.11b - Long Range)'
        ], textvariable=self.esp_phy_mode_var, width=32, state='readonly')
        phy_combo.pack(side='left', padx=4)

        p_row2 = tk.Frame(phy_frame, padx=6, pady=4)
        p_row2.pack(fill=tk.X)
        tk.Label(p_row2, text="RF TX Power:", width=12, anchor='w').pack(side='left')
        pwr_combo = ttk.Combobox(p_row2, values=[
            '20.5 dBm (Max SNR - 82)',
            '17.0 dBm (High - 68)',
            '13.0 dBm (Medium - 52)',
            '10.0 dBm (Low - 40)'
        ], textvariable=self.esp_tx_power_var, width=32, state='readonly')
        pwr_combo.pack(side='left', padx=4)

        # 4. Action Buttons
        btn_frame = tk.Frame(pad_frame, pady=8)
        btn_frame.pack(fill=tk.X)

        apply_btn = tk.Button(btn_frame, text="Apply to ESP & Reboot", bg="#007acc", fg="white",
                              font=("Arial", 9, "bold"), command=self.apply_esp_settings, padx=10, pady=4)
        apply_btn.pack(side='left', padx=4)

        reset_btn = tk.Button(btn_frame, text="Factory Reset ESP", bg="#cc3333", fg="white",
                              font=("Arial", 9), command=self.factory_reset_esp, padx=8, pady=4)
        reset_btn.pack(side='left', padx=6)

        # 5. Over-The-Air (OTA) Firmware Flashing
        ota_frame = tk.LabelFrame(pad_frame, text=" Wireless Firmware Update (OTA) ", font=("Arial", 9, "bold"))
        ota_frame.pack(fill=tk.X, pady=(6, 2))

        ota_row1 = tk.Frame(ota_frame, padx=4, pady=2)
        ota_row1.pack(fill=tk.X)

        self.ota_reset_btn = tk.Button(ota_row1, text="Use Embedded", font=("Arial", 8), command=self.reset_ota_to_embedded, padx=5, pady=1)
        self.ota_reset_btn.pack(side='right', padx=(2, 0))

        self.ota_select_btn = tk.Button(ota_row1, text="Select .bin...", font=("Arial", 8), command=self.select_ota_file, padx=5, pady=1)
        self.ota_select_btn.pack(side='right', padx=2)

        self.ota_file_label = tk.Label(ota_row1, text=self._get_ota_display_name(), font=("Arial", 8, "bold"), fg="#0055aa", anchor='w')
        self.ota_file_label.pack(side='left', fill=tk.X, expand=True, padx=(2, 4))

        ota_row2 = tk.Frame(ota_frame, padx=4, pady=2)
        ota_row2.pack(fill=tk.X)
        self.ota_progress = ttk.Progressbar(ota_row2, orient='horizontal', mode='determinate')
        self.ota_progress.pack(side='left', fill=tk.X, expand=True, padx=(2, 4))
        self.ota_status_lbl = tk.Label(ota_row2, textvariable=self.ota_status_var, font=("Arial", 8), width=18, anchor='e')
        self.ota_status_lbl.pack(side='right', padx=(0, 2))

        ota_row3 = tk.Frame(ota_frame, padx=4, pady=2)
        ota_row3.pack(fill=tk.X, pady=(2, 4))
        self.ota_flash_btn = tk.Button(ota_row3, text="⚡ Upload OTA", font=("Arial", 9, "bold"), bg="#007acc", fg="white", command=self.start_ota_upload, padx=12, pady=2)
        self.ota_flash_btn.pack(fill=tk.X, padx=2)

        self.on_esp_mode_change()

    def _get_ota_display_name(self):
        """Return human-readable firmware source name."""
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
        """Prompt user to select custom .bin firmware file."""
        file_path = filedialog.askopenfilename(
            title="Select ESP Firmware Binary",
            filetypes=[("ESP Firmware Binary", "*.bin"), ("All Files", "*.*")]
        )
        if file_path:
            self.ota_firmware_path_var.set(file_path)
            self.ota_is_embedded_var.set(False)
            if hasattr(self, 'ota_file_label'):
                self.ota_file_label.config(text=self._get_ota_display_name(), fg="#333333")
            self.logger.info(f"Selected custom OTA firmware: {file_path}", extra={"category": log_helpers.SYS})

    def reset_ota_to_embedded(self):
        """Reset OTA target to the embedded firmware binary."""
        self.ota_is_embedded_var.set(True)
        self.ota_firmware_path_var.set("")
        if hasattr(self, 'ota_file_label'):
            self.ota_file_label.config(text=self._get_ota_display_name(), fg="#0055aa")
        self.logger.info("Reset OTA firmware to embedded default.", extra={"category": log_helpers.SYS})

    def start_ota_upload(self):
        """Initiate wireless OTA firmware flashing to ESP."""
        host = self.esp_host_var.get().strip() or '192.168.4.1'

        # Resolve firmware source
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

        # Stop active bridge engine to prevent supervisor reconnect / heartbeat collisions on Port 24
        if self.engine:
            self.logger.info("Stopping active serial bridge to dedicate Port 24 to OTA...", extra={"category": log_helpers.SYS})
            self._stop_bridge()

        # Disable buttons and start progress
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
        """Wait 2 seconds following OTA update and automatically start the bridge."""
        def _wait_and_start():
            self.logger.info("Waiting 2.0s for ESP reboot...", extra={"category": log_helpers.SYS})
            time.sleep(2.0)

            def _do_start():
                if not self.engine:
                    # If COM port is not connected yet, auto-setup CNG1 virtual port pair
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
                                    self.connect_btn.config(text="Disconnect COM", bg="orange")
                                    self.port_info.config(text=f"{port} created, start the bridge to use it.")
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
        """Toggle between SoftAP and Station parameter frames."""
        if not hasattr(self, 'ap_frame') or not hasattr(self, 'sta_frame'):
            return
        mode = self.esp_wifi_mode_var.get()
        if mode == 'STA':
            self.ap_frame.pack_forget()
            self.sta_frame.pack(fill=tk.X, padx=6, pady=4)
        else:
            self.sta_frame.pack_forget()
            self.ap_frame.pack(fill=tk.X, padx=6, pady=4)

    def _on_sta_ssid_selected(self, event=None):
        """Clean up decorated combobox selection (e.g. 'SSID  (-55 dBm, WPA2)') into raw SSID."""
        val = self.esp_sta_ssid_var.get()
        if hasattr(self, '_scanned_ssids_map') and val in self._scanned_ssids_map:
            self.esp_sta_ssid_var.set(self._scanned_ssids_map[val])
        elif "  (" in val:
            raw_ssid = val.split("  (")[0].strip()
            self.esp_sta_ssid_var.set(raw_ssid)

    def scan_wifi_networks(self):
        """Trigger ESP to scan surrounding 2.4GHz Wi-Fi networks and populate the combobox."""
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
                    self.scan_wifi_btn.config(state='normal', text="🔍 Scan")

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
        """Broadcast a UDP discovery packet to locate ESP bridges on the network."""
        def _do_discover():
            self.logger.info("Broadcasting UDP discovery beacon (port 2424)...", extra={"category": log_helpers.SYS})
            bridges = discover_esp(timeout=1.5)
            if bridges:
                found_ip = bridges[0].get('ip')
                mac = bridges[0].get('mac', 'N/A')
                mode = bridges[0].get('mode', 'UNKNOWN')
                phy = bridges[0].get('phy', '11N')
                self.logger.info(f"Discovered ESP Bridge at {found_ip} (MAC: {mac}, Mode: {mode}, PHY: {phy})", extra={"category": log_helpers.SYS})
                if found_ip:
                    self.root.after(0, lambda ip=found_ip: self.esp_host_var.set(ip))
            else:
                self.logger.warning("No ESP bridge responded to UDP discovery broadcast", extra={"category": log_helpers.WARN})

        threading.Thread(target=_do_discover, daemon=True).start()

    def query_esp_settings(self):
        """Query unified system and configuration data from ESP and populate GUI fields."""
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
        """Update GUI variables from ESP +STATUS dictionary and trigger UI refresh."""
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
        """Send PHY and Wi-Fi mode/credentials to ESP, save to EEPROM, and restart ESP."""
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

            # 1. Parse PHY mode and TX power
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

            # 2. Wi-Fi mode & parameters
            mode = self.esp_wifi_mode_var.get()
            if mode == 'STA':
                ssid = self.esp_sta_ssid_var.get().strip()
                password = self.esp_sta_pass_var.get().strip() or 'NONE'
                ip_val = self.esp_sta_ip_var.get().strip() or 'DHCP'
                if not ssid:
                    self.logger.error("STA SSID cannot be empty!", extra={"category": log_helpers.ERR})
                    return
                # Strip decorators if user didn't trigger selection event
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

            # 3. Save config
            res4 = _send_cmd("SAVE_CONFIG")
            self.logger.info(f"Save Config: {res4}", extra={"category": log_helpers.SYS})

            # 4. Reboot ESP
            res5 = _send_cmd("RESTART")
            self.logger.info(f"Restarting ESP: {res5}", extra={"category": log_helpers.SYS})
            self.logger.info("ESP is rebooting. If switching to STA mode, ensure your PC joins the same Wi-Fi router.", extra={"category": log_helpers.SYS})

        threading.Thread(target=_do_apply, daemon=True).start()

    def factory_reset_esp(self):
        """Send FACTORY_RESET to restore ESP EEPROM to defaults and reboot."""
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
        """Hide the settings window rather than destroying it for instant re-opening."""
        if self.settings_window:
            try:
                if tk.Toplevel.winfo_exists(self.settings_window):
                    self.settings_window.withdraw()
            except Exception:
                self.settings_window = None

    def update_settings_window(self):
        """Sync settings window widgets with current application state."""
        if not self.settings_window or not tk.Toplevel.winfo_exists(self.settings_window):
            return

        try:
            if hasattr(self, 'port_status_label'):
                if self.connected_to_com and self.mapped_port:
                    self.port_status_label.config(text=f"Connected: {self.mapped_port}")
                else:
                    self.port_status_label.config(text="Current port: Not connected")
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
        """Push current GUI COM policy/baud settings to the running BridgeEngine without needing a restart."""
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
    # Logging
    # =========================================================================

    def browse_log_file(self):
        """Prompt the user to choose a log file path."""
        path = filedialog.asksaveasfilename(defaultextension='.log', filetypes=[('Log files', '*.log'), ('All files', '*.*')])
        if path:
            self.log_file_path = path
            self.logger.info(f"Log file set to: {path}")
            if hasattr(self, 'log_file_label'):
                self.log_file_label.config(text=self.log_file_path)
            self.update_settings_window()

    def toggle_file_logging(self):
        """Enable or disable file logging based on the checkbox state."""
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
            # disable
            if self.file_handler:
                try:
                    self.logger.removeHandler(self.file_handler)
                    self.file_handler.close()
                except Exception:
                    pass
                self.file_handler = None
            self.logger.info("File logging disabled", extra={"category": log_helpers.SYS})

    def clear_sys_log(self):
        """Clear the System & Event log area."""
        try:
            if hasattr(self, 'sys_log_area') and tk.Text.winfo_exists(self.sys_log_area):
                self.sys_log_area.config(state='normal')
                self.sys_log_area.delete('1.0', tk.END)
                self.sys_log_area.config(state='disabled')
        except Exception:
            pass

    def clear_data_log(self):
        """Clear the Data Traffic log area."""
        try:
            if hasattr(self, 'data_log_area') and tk.Text.winfo_exists(self.data_log_area):
                self.data_log_area.config(state='normal')
                self.data_log_area.delete('1.0', tk.END)
                self.data_log_area.config(state='disabled')
        except Exception:
            pass

    def process_log_queue(self):
        """Drain the log queue and append messages to respective log areas in batches."""
        try:
            sys_chunks = []
            data_chunks = []
            while True:
                try:
                    item = self.log_queue.get_nowait()
                except queue.Empty:
                    break

                # Support both legacy string messages and payload dicts
                if isinstance(item, dict):
                    msg = item.get('msg', '')
                    category = item.get('category')
                    if category in (log_helpers.COM2ESP, log_helpers.ESP2COM):
                        data_chunks.append(msg)
                    else:
                        sys_chunks.append(msg)
                else:
                    sys_chunks.append(str(item))

            # 1. Update System & Event Log Pane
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

            # 2. Update Data Traffic Log Pane
            if data_chunks and hasattr(self, 'data_log_area') and tk.Text.winfo_exists(self.data_log_area):
                combined_data = "".join(data_chunks)
                self.data_log_area.config(state='normal')
                self.data_log_area.insert(tk.END, combined_data)
                try:
                    line_count = int(float(self.data_log_area.index('end-1c')))
                    if line_count > 5000:
                        self.data_log_area.delete('1.0', f'{line_count - 4000}.0')
                except Exception:
                    pass
                if getattr(self, 'data_autoscroll_var', None) is None or self.data_autoscroll_var.get():
                    self.data_log_area.see(tk.END)
                self.data_log_area.config(state='disabled')
        except Exception:
            pass

        try:
            if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                self.root.after(50, self.process_log_queue)
        except Exception:
            pass

    def log(self, msg):
        """Direct-write a message to the system log area (used as callback by BridgeEngine)."""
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
        """Convert the GUI parity selection to a serial parity code letter."""
        mapping = {'None': 'N', 'Even': 'E', 'Odd': 'O'}
        return mapping.get(self.com_parity_option.get(), 'N')

    def _get_bytesize_code(self):
        """Convert the GUI bytesize selection to an integer supported by ESP (5..8)."""
        try:
            val = int(self.com_bytesize_option.get())
            return val if val in (5, 6, 7, 8) else 8
        except ValueError:
            return 8

    def _get_stopbits_code(self):
        """Convert the GUI stop bits selection to a numeric value supported by ESP (1 or 2)."""
        try:
            val = int(float(self.com_stopbits_option.get()))
            return val if val in (1, 2) else 1
        except ValueError:
            return 1

    def _get_baud_range(self):
        """Return the (low, high) baud range from the GUI entries, clamped to ESP limits."""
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
        """Return the forced baud rate from the GUI entry, validated against ESP limits."""
        try:
            val = int(self.force_baud_var.get())
            return val if (ESP_BAUD_MIN <= val <= ESP_BAUD_MAX) else 9600
        except ValueError:
            return 9600

    def _get_whitelist_default_baud(self):
        """Return the default baud rate for whitelist mode, validated against ESP limits."""
        try:
            val = int(self.whitelist_default_baud_var.get())
            return val if (ESP_BAUD_MIN <= val <= ESP_BAUD_MAX) else 9600
        except ValueError:
            return 9600

    def _get_whitelist_parity(self):
        """Return the set of allowed parity codes from the whitelist checkboxes."""
        mapping = {'None': 'N', 'Even': 'E', 'Odd': 'O'}
        return {
            mapping[key]
            for key, var in self.whitelist_parity_vars.items()
            if var.get()
        }

    def _get_whitelist_bytesize(self):
        """Return the set of allowed byte sizes from the whitelist checkboxes."""
        return {
            int(key)
            for key, var in self.whitelist_bytesize_vars.items()
            if var.get() and int(key) in (5, 6, 7, 8)
        }

    def _get_whitelist_stopbits(self):
        """Return the set of allowed stop bits from the whitelist checkboxes."""
        return {
            int(key)
            for key, var in self.whitelist_stopbits_vars.items()
            if var.get() and int(key) in (1, 2)
        }

    # =========================================================================
    # Connection
    # =========================================================================

    def connect_to_com(self):
        """Handle the Connect/Disconnect button click."""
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
        """Attempt to create/verify the CNG1 virtual port via com0com asynchronously."""
        self.connect_btn.config(state='disabled', text="Connecting...")
        self.port_info.config(text="Setting up virtual CNG1 port...")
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
                    self.connect_btn.config(text="Connect to COM", bg=self.root.cget('bg'))
                    self.port_info.config(text="Port: Not connected")
                    self._show_cng_error()
                    return

                self.pair_id = n
                self.mapped_port = r'\\.\CNG1'
                self.created_cng = created
                self.use_com0com = True
                self.connected_to_com = True
                self.connect_btn.config(text="Disconnect COM", bg="orange")
                self.port_info.config(text=f"{port} created, start the bridge to use it.")
                self.logger.info(f"System Ready. CNCB{n} mapped to {port} (created_now={created})", extra={"category": log_helpers.PORT})
                self.update_settings_window()

            self.root.after(0, _done)

        threading.Thread(target=_do_connect, daemon=True).start()
        return True

    def _show_cng_error(self):
        """Display the appropriate error dialog when CNG1 setup fails."""
        err = getattr(port_manager, 'last_error', None)
        if err:
            self.logger.error(f"Could not create/verify CNG1: {err}", extra={"category": log_helpers.ERR})
            messagebox.showerror("CNG1 Error", f"Could not create/verify CNG1: {err}\n\nThis operation may require Administrator privileges.")
        else:
            self.logger.error("Could not verify or create CNG1 port. Check logs for details.", extra={"category": log_helpers.ERR})
            messagebox.showerror("Error", "Could not verify or create CNG1 port. Check logs for details.")

    def _connect_existing_port(self):
        """Use a user-selected existing COM port.
        Returns True on success, False on failure.
        """
        com = self.selected_com.get()
        if not com:
            messagebox.showwarning("Select port", "Please select an existing COM port from the list.")
            return False

        self.mapped_port = com
        self.created_cng = False
        self.use_com0com = False
        self.connected_to_com = True
        self.connect_btn.config(text="Disconnect COM", bg="orange")
        self.logger.info(f"Using existing COM port: {com}", extra={"category": log_helpers.PORT})
        self.port_info.config(text=f"Using existing port: {com}")
        return True

    def disconnect_com(self):
        """Stop the bridge engine and release the COM port."""
        if self.engine:
            eng = self.engine
            self.engine = None
            eng.stop()
            self.btn.config(text="START BRIDGE", bg="green")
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
        self.connect_btn.config(text="Connect to COM", bg=self.root.cget('bg'))
        self.port_info.config(text="Port: Not connected")
        self.update_settings_window()

    # =========================================================================
    # Bridge control
    # =========================================================================

    def toggle(self):
        """Start or stop the bridge engine."""
        if not self.engine:
            self._start_bridge()
        else:
            self._stop_bridge()

    def _start_bridge(self):
        """Validate state, build settings, and start the bridge engine."""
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
            on_esp_status=self._handle_esp_status
        )
        self.engine.start()
        self.btn.config(text="STOP BRIDGE", bg="red")
        self.logger.info(f"Bridge started (Target ESP: {target_esp_host})", extra={"category": log_helpers.SYS})

    def _stop_bridge(self):
        """Stop the running bridge engine."""
        if self.engine:
            eng = self.engine
            self.engine = None
            eng.stop()
            self.btn.config(text="START BRIDGE", bg="green")
            self.logger.info("Bridge stopped", extra={"category": log_helpers.SYS})

    def reset_esp(self):
        """Send a restart/reset command to the ESP in a background thread."""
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
        """Handle window close: stop the bridge, clean up, and destroy the window."""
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
