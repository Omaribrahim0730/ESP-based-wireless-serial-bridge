import queue
import tkinter as tk
from tkinter import scrolledtext, messagebox, filedialog
from tkinter import ttk
import logging
import logging.handlers
import serial.tools.list_ports
import port_manager
from bridge_engine import BridgeEngine
import log_helpers


class GUIHandler(logging.Handler):
    """Logging handler that forwards formatted log records to the GUI log widget.

    Uses record.category (from log_helpers) to filter data traffic when the GUI checkbox is off.
    """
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


class TuningBridgeApp:
    # =========================================================================
    # Initialization
    # =========================================================================

    def __init__(self, root):
        self.root = root
        self.root.title("Wireless UART Bridge by omar ibrahim")
        self.root.geometry("700x480")

        self._init_state()
        self._init_logging()
        self._build_status_bar(root)
        self._build_log_area(root)
        self._build_bottom_controls(root)

        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)

        # Note: do not auto-initialize com0com on startup. Wait for user to press Connect.
        self.logger.info("Application started. press 'Connect to COM' to initialize ports.", extra={"category": log_helpers.SYS})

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
        self.whitelist_bytesize_vars = {str(value): tk.BooleanVar(value=True) for value in [5, 6, 7, 8, 9]}
        self.whitelist_stopbits_vars = {str(value): tk.BooleanVar(value=True) for value in [1, 2]}

        # Logging state
        self.file_logging_var = tk.BooleanVar(value=False)
        # Traffic logging is verbose; hide by default to avoid UI flooding
        self.show_data_traffic_var = tk.BooleanVar(value=False)
        self.log_file_path = None
        self.file_handler = None

    def _init_logging(self):
        """Set up the centralized logger, console handler, and GUI handler."""
        import datetime
        self.logger = logging.getLogger('tuning_bridge')
        self.logger.setLevel(logging.DEBUG)

        # Use the CategoryFormatter to ensure consistent timestamp + [CATEGORY] output
        fmt = log_helpers.CategoryFormatter('%(message)s')

        # Stream handler for console
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        self.logger.addHandler(sh)
        # GUI handler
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
        """Build the scrollable log text area."""
        self.log_area = scrolledtext.ScrolledText(root, height=18, state='disabled')
        self.log_area.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

    def _build_bottom_controls(self, root):
        """Build the bottom bar with Settings button on bottom left and action buttons centered."""
        bottom_frame = tk.Frame(root)
        bottom_frame.pack(fill=tk.X, padx=6, pady=6)

        self.settings_btn = tk.Button(bottom_frame, text="Settings", command=self.open_settings_window)
        self.settings_btn.pack(side='left')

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
        """Run the com0com cleanup loop to clear stale virtual port mappings."""
        try:
            result = port_manager.cleanup_virtual_ports()
            if result:
                self.logger.info("Virtual port cleanup finished successfully.", extra={"category": log_helpers.PORT})
            else:
                self.logger.warning("Virtual port cleanup reached the 10-attempt limit.", extra={"category": log_helpers.WARN})
        except Exception as e:
            self.logger.error(f"Virtual port cleanup failed: {e}", extra={"category": log_helpers.ERR})

    def on_port_mode_change(self):
        """Enable/disable the port combobox based on port mode selection."""
        mode = self.port_mode.get()
        if mode == 'existing':
            self.combobox.config(state='readonly')
        else:
            self.combobox.config(state='disabled')

    # =========================================================================
    # Settings window
    # =========================================================================

    def open_settings_window(self):
        """Open the settings window, or bring it to front if already open."""
        if self.settings_window and tk.Toplevel.winfo_exists(self.settings_window):
            self.settings_window.lift()
            return

        self.settings_window = tk.Toplevel(self.root)
        self.settings_window.title("Settings")
        self.settings_window.geometry("480x580")
        self.settings_window.resizable(False, False)
        self.settings_window.protocol("WM_DELETE_WINDOW", self.close_settings_window)

        settings_frame = tk.Frame(self.settings_window, padx=10, pady=10)
        settings_frame.pack(fill=tk.BOTH, expand=True)

        self._build_port_settings(settings_frame)
        self._build_policy_settings(settings_frame)
        self._build_logging_settings(settings_frame)

        close_frame = tk.Frame(settings_frame)
        close_frame.pack(fill=tk.X, pady=10)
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
        self.combobox = ttk.Combobox(existing_frame, values=self.get_com_ports(), textvariable=self.selected_com, state='disabled', width=20)
        self.combobox.pack(side='left')
        refresh_btn = tk.Button(existing_frame, text='Refresh', command=self.refresh_ports)
        refresh_btn.pack(side='left', padx=6)
        self.on_port_mode_change()
        self.refresh_ports()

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
        self.bytesize_menu = ttk.Combobox(bytesize_frame, values=['5', '6', '7', '8', '9'], textvariable=self.com_bytesize_option, state='readonly', width=12)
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
        for value in ['5', '6', '7', '8', '9']:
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
        """Build the Logging section of the settings window."""
        log_frame = tk.LabelFrame(parent, text="Logging")
        log_frame.pack(fill=tk.X, pady=4)

        file_chk = tk.Checkbutton(log_frame, text="Enable file logging", variable=self.file_logging_var, command=self.toggle_file_logging)
        file_chk.pack(anchor='w', pady=2)

        traffic_chk = tk.Checkbutton(log_frame, text="Show data hex traffic ([COM ➔ ESP] / [ESP ➔ COM])", variable=self.show_data_traffic_var)
        traffic_chk.pack(anchor='w', pady=2)

        browse_frame = tk.Frame(log_frame)
        browse_frame.pack(fill=tk.X, pady=2)
        browse_btn = tk.Button(browse_frame, text="Browse...", command=self.browse_log_file)
        browse_btn.pack(side='left')
        self.log_file_label = tk.Label(browse_frame, text=self.log_file_path or "No file selected", anchor='w')
        self.log_file_label.pack(side='left', padx=8)

    def close_settings_window(self):
        """Destroy the settings window and clear the reference."""
        if self.settings_window:
            try:
                if tk.Toplevel.winfo_exists(self.settings_window):
                    self.settings_window.destroy()
            except Exception:
                pass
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
        except tk.TclError:
            pass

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
                fh = logging.FileHandler(self.log_file_path, mode='a')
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

    def process_log_queue(self):
        """Drain the log queue and append messages to the log area widget."""
        try:
            while True:
                try:
                    item = self.log_queue.get_nowait()
                except queue.Empty:
                    break

                # Support both legacy string messages and the new payload dict
                if isinstance(item, dict):
                    msg = item.get('msg', '')
                    category = item.get('category')
                    # Filter traffic messages on the main thread using tkinter-safe access
                    try:
                        if category in (log_helpers.COM2ESP, log_helpers.ESP2COM) and not self.show_data_traffic_var.get():
                            continue
                    except Exception:
                        # If anything goes wrong reading tk var, default to showing the message
                        pass
                else:
                    msg = item

                if hasattr(self, 'log_area') and tk.Text.winfo_exists(self.log_area):
                    self.log_area.config(state='normal')
                    self.log_area.insert(tk.END, msg)
                    self.log_area.see(tk.END)
                    self.log_area.config(state='disabled')
        except Exception:
            pass

        try:
            if hasattr(self, 'root') and self.root and tk.Tk.winfo_exists(self.root):
                self.root.after(50, self.process_log_queue)
        except Exception:
            pass

    def log(self, msg):
        """Direct-write a message to the log area (used as callback by BridgeEngine)."""
        try:
            if hasattr(self, 'log_area') and self.log_area and tk.Text.winfo_exists(self.log_area):
                self.log_area.config(state='normal')
                self.log_area.insert(tk.END, msg)
                self.log_area.see(tk.END)
                self.log_area.config(state='disabled')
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
        """Convert the GUI bytesize selection to an integer."""
        try:
            return int(self.com_bytesize_option.get())
        except ValueError:
            return 8

    def _get_stopbits_code(self):
        """Convert the GUI stop bits selection to a numeric value."""
        try:
            val = float(self.com_stopbits_option.get())
            return 1.5 if val == 1.5 else int(val)
        except ValueError:
            return 1

    def _get_baud_range(self):
        """Return the (low, high) baud range from the GUI entries."""
        try:
            low = int(self.baud_min_var.get())
            high = int(self.baud_max_var.get())
            if low > high:
                low, high = high, low
            return (low, high)
        except ValueError:
            return (1200, 115200)

    def _get_baud_force(self):
        """Return the forced baud rate from the GUI entry."""
        try:
            return int(self.force_baud_var.get())
        except ValueError:
            return 9600

    def _get_whitelist_default_baud(self):
        """Return the default baud rate for whitelist mode."""
        try:
            return int(self.whitelist_default_baud_var.get())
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
            if var.get()
        }

    def _get_whitelist_stopbits(self):
        """Return the set of allowed stop bits from the whitelist checkboxes."""
        return {
            int(key)
            for key, var in self.whitelist_stopbits_vars.items()
            if var.get()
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
        """Attempt to create/verify the CNG1 virtual port via com0com.
        Returns True on success, False on failure.
        """
        self.logger.info("Requested: Ensure CNG1 (com0com) mapping", extra={"category": log_helpers.PORT})
        n, port, created = port_manager.ensure_cng_port()
        if not (n and port):
            self._show_cng_error()
            return False

        self.pair_id = n
        self.mapped_port = r'\\.\CNG1'
        self.created_cng = created
        self.use_com0com = True
        self.connected_to_com = True
        self.connect_btn.config(text="Disconnect COM", bg="orange")
        self.port_info.config(text=f"{port} created, start the bridge to use it.")
        self.logger.info(f"System Ready. CNCB{n} mapped to {port} (created_now={created})", extra={"category": log_helpers.PORT})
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
            self.engine.stop()
            self.engine = None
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
            logger=self.logger
        )
        self.engine.start()
        self.btn.config(text="STOP BRIDGE", bg="red")
        self.logger.info("Bridge started", extra={"category": log_helpers.SYS})

    def _stop_bridge(self):
        """Stop the running bridge engine."""
        self.engine.stop()
        self.engine = None
        self.btn.config(text="START BRIDGE", bg="green")
        self.logger.info("Bridge stopped", extra={"category": log_helpers.SYS})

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