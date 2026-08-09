import queue
import tkinter as tk
from tkinter import scrolledtext, messagebox, filedialog
from tkinter import ttk
import logging
import logging.handlers
import serial.tools.list_ports
import port_manager
from bridge_engine import BridgeEngine

class GUIHandler(logging.Handler):
    """Logging handler that forwards formatted log records to the GUI log widget."""
    def __init__(self, app):
        super().__init__()
        self.app = app

    def emit(self, record):
        try:
            msg = self.format(record)
            if not msg.endswith('\n'):
                msg += '\n'
            self.app.log_queue.put(msg)
        except Exception:
            pass

class TuningBridgeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Automotive Tuning Bridge")
        self.root.geometry("700x480")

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
        self.com_setting_policy = tk.StringVar(value='force')
        self.com_parity_option = tk.StringVar(value='None')
        self.com_bytesize_option = tk.StringVar(value='8')
        self.com_stopbits_option = tk.StringVar(value='1')
        self.force_baud_var = tk.StringVar(value='9600')
        self.baud_min_var = tk.StringVar(value='1200')
        self.baud_max_var = tk.StringVar(value='115200')
        self.whitelist_parity_vars = {option: tk.BooleanVar(value=True) for option in ['None', 'Even', 'Odd']}
        self.whitelist_bytesize_vars = {str(value): tk.BooleanVar(value=True) for value in [5, 6, 7, 8, 9]}
        self.whitelist_stopbits_vars = {str(value): tk.BooleanVar(value=True) for value in [1, 2]}

        # File logging state
        self.file_logging_var = tk.BooleanVar(value=False)
        self.log_file_path = None
        self.file_handler = None

        # ---- Logging setup (centralized) ----
        self.logger = logging.getLogger('tuning_bridge')
        self.logger.setLevel(logging.DEBUG)
        # Stream handler for console
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
        self.logger.addHandler(sh)
        # GUI handler
        self.gui_handler = GUIHandler(self)
        self.gui_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
        self.logger.addHandler(self.gui_handler)

        self.log_queue = queue.Queue()
        self.root.after(50, self.process_log_queue)

        # ---- Top controls ----
        control_frame = tk.Frame(root)
        control_frame.pack(fill=tk.X, padx=6, pady=6)

        self.connect_btn = tk.Button(control_frame, text="Connect to COM", command=self.connect_to_com)
        self.connect_btn.pack(side='left')

        # ---- App title and status ----
        tk.Label(root, text="CNG/Gasoline ECU Bridge", font=("Arial", 12, "bold")).pack(pady=5)
        self.port_info = tk.Label(root, text="Port: Not connected", font=("Arial", 10))
        self.port_info.pack()
        # Log area
        self.log_area = scrolledtext.ScrolledText(root, height=18, state='disabled')
        self.log_area.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

        # Bottom controls
        bottom_frame = tk.Frame(root)
        bottom_frame.pack(fill=tk.X, padx=6, pady=6)
        self.settings_btn = tk.Button(bottom_frame, text="Settings", command=self.open_settings_window)
        self.settings_btn.pack(side='left')
        self.btn = tk.Button(bottom_frame, text="START BRIDGE", bg="green", fg="white", command=self.toggle)
        self.btn.pack(side='right')

        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)

        # Note: do not auto-initialize com0com on startup. Wait for user to press Connect.
        self.logger.info("Application started. Select port mode and press 'Connect to COM' to initialize ports.")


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
        vals = self.get_com_ports()
        if hasattr(self, 'combobox') and self.combobox is not None:
            self.combobox['values'] = vals
            if vals:
                self.combobox.current(0)
                self.selected_com.set(vals[0])

    def on_port_mode_change(self):
        mode = self.port_mode.get()
        if mode == 'existing':
            self.combobox.config(state='readonly')
        else:
            self.combobox.config(state='disabled')

    def browse_log_file(self):
        path = filedialog.asksaveasfilename(defaultextension='.log', filetypes=[('Log files','*.log'), ('All files','*.*')])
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
                fh = logging.FileHandler(self.log_file_path, mode='a')
                fh.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
                self.logger.addHandler(fh)
                self.file_handler = fh
                self.logger.info(f"File logging enabled: {self.log_file_path}")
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
            self.logger.info("File logging disabled")

    def open_settings_window(self):
        if self.settings_window and tk.Toplevel.winfo_exists(self.settings_window):
            self.settings_window.lift()
            return

        self.settings_window = tk.Toplevel(self.root)
        self.settings_window.title("Settings")
        self.settings_window.geometry("480x500")
        self.settings_window.resizable(False, False)
        self.settings_window.protocol("WM_DELETE_WINDOW", self.close_settings_window)

        settings_frame = tk.Frame(self.settings_window, padx=10, pady=10)
        settings_frame.pack(fill=tk.BOTH, expand=True)

        port_frame = tk.LabelFrame(settings_frame, text="COM Port Settings")
        port_frame.pack(fill=tk.X, pady=4)

        tk.Radiobutton(port_frame, text="Use virtual CNG1 (com0com)", variable=self.port_mode, value='cng', command=self.on_port_mode_change).pack(anchor='w', pady=2)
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

        policy_frame = tk.LabelFrame(settings_frame, text="COM Port Policy")
        policy_frame.pack(fill=tk.X, pady=4)

        rb_force = tk.Radiobutton(policy_frame, text="Force", variable=self.com_setting_policy, value='force', command=self.update_settings_window)
        rb_force.pack(anchor='w', pady=2)
        rb_whitelist = tk.Radiobutton(policy_frame, text="Whitelist", variable=self.com_setting_policy, value='whitelist', command=self.update_settings_window)
        rb_whitelist.pack(anchor='w', pady=2)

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
        self.baud_min_entry.pack(side='left', padx=(6,2))
        tk.Label(baud_frame, text="to").pack(side='left')
        self.baud_max_entry = tk.Entry(baud_frame, textvariable=self.baud_max_var, width=8)
        self.baud_max_entry.pack(side='left', padx=(2,6))

        log_frame = tk.LabelFrame(settings_frame, text="Logging")
        log_frame.pack(fill=tk.X, pady=4)

        file_chk = tk.Checkbutton(log_frame, text="Enable file logging", variable=self.file_logging_var, command=self.toggle_file_logging)
        file_chk.pack(anchor='w', pady=2)

        browse_frame = tk.Frame(log_frame)
        browse_frame.pack(fill=tk.X, pady=2)
        browse_btn = tk.Button(browse_frame, text="Browse...", command=self.browse_log_file)
        browse_btn.pack(side='left')
        self.log_file_label = tk.Label(browse_frame, text=self.log_file_path or "No file selected", anchor='w')
        self.log_file_label.pack(side='left', padx=8)

        close_frame = tk.Frame(settings_frame)
        close_frame.pack(fill=tk.X, pady=10)
        close_btn = tk.Button(close_frame, text="Close", command=self.close_settings_window)
        close_btn.pack(side='right')

        self.update_settings_window()

    def close_settings_window(self):
        if self.settings_window:
            self.settings_window.destroy()
            self.settings_window = None

    def update_settings_window(self):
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
            self.force_baud_entry.delete(0, tk.END)
            self.force_baud_entry.insert(0, self.force_baud_var.get())
        if hasattr(self, 'baud_min_entry'):
            self.baud_min_entry.delete(0, tk.END)
            self.baud_min_entry.insert(0, self.baud_min_var.get())
        if hasattr(self, 'baud_max_entry'):
            self.baud_max_entry.delete(0, tk.END)
            self.baud_max_entry.insert(0, self.baud_max_var.get())

        policy_mode = self.com_setting_policy.get()
        if hasattr(self, 'force_frame') and hasattr(self, 'whitelist_frame'):
            if policy_mode == 'force':
                self.whitelist_frame.pack_forget()
                self.force_frame.pack(fill=tk.X, pady=2)
            else:
                self.force_frame.pack_forget()
                self.whitelist_frame.pack(fill=tk.X, pady=2)

    def _get_parity_code(self):
        mapping = {
            'None': 'N',
            'Even': 'E',
            'Odd': 'O'
        }
        return mapping.get(self.com_parity_option.get(), 'N')

    def _get_bytesize_code(self):
        try:
            return int(self.com_bytesize_option.get())
        except ValueError:
            return 8

    def _get_stopbits_code(self):
        try:
            val = float(self.com_stopbits_option.get())
            return 1.5 if val == 1.5 else int(val)
        except ValueError:
            return 1

    def _get_baud_range(self):
        try:
            low = int(self.baud_min_var.get())
            high = int(self.baud_max_var.get())
            if low > high:
                low, high = high, low
            return (low, high)
        except ValueError:
            return (1200, 115200)

    def _get_baud_force(self):
        try:
            return int(self.force_baud_var.get())
        except ValueError:
            return 9600

    def _get_whitelist_parity(self):
        mapping = {
            'None': 'N',
            'Even': 'E',
            'Odd': 'O'
        }
        return {
            mapping[key]
            for key, var in self.whitelist_parity_vars.items()
            if var.get()
        }

    def _get_whitelist_bytesize(self):
        return {
            int(key)
            for key, var in self.whitelist_bytesize_vars.items()
            if var.get()
        }

    def _get_whitelist_stopbits(self):
        return {
            int(key)
            for key, var in self.whitelist_stopbits_vars.items()
            if var.get()
        }

    def connect_to_com(self):
        if self.connected_to_com:
            self.disconnect_com()
            return

        mode = self.port_mode.get()
        if mode == 'cng':
            self.logger.info("Requested: Ensure CNG1 (com0com) mapping")
            n, port, created = port_manager.ensure_cng_port()
            if n and port:
                self.pair_id = n
                self.mapped_port = r'\\.\CNG1'
                self.created_cng = created
                self.use_com0com = True
                self.connected_to_com = True
                self.connect_btn.config(text="Disconnect COM", bg="orange")
                self.port_info.config(text=f"Connect physical device to {port} (CNG1 is used by the bridge)")
                self.logger.info(f"System Ready. CNCB{n} mapped to {port} (created_now={created})")
            else:
                err = getattr(port_manager, 'last_error', None)
                if err:
                    self.logger.error(f"Could not create/verify CNG1: {err}")
                    messagebox.showerror("CNG1 Error", f"Could not create/verify CNG1: {err}\n\nThis operation may require Administrator privileges.")
                else:
                    self.logger.error("Could not verify or create CNG1 port. See console for details.")
                    messagebox.showerror("Error", "Could not verify or create CNG1 port. Check logs for details.")
                return
        else:
            com = self.selected_com.get()
            if not com:
                messagebox.showwarning("Select port", "Please select an existing COM port from the list.")
                return
            self.mapped_port = com
            self.created_cng = False
            self.use_com0com = False
            self.connected_to_com = True
            self.connect_btn.config(text="Disconnect COM", bg="orange")
            self.logger.info(f"Using existing COM port: {com}")
            self.port_info.config(text=f"Using existing port: {com}")

        self.update_settings_window()

    def disconnect_com(self):
        if self.engine:
            self.engine.stop()
            self.engine = None
            self.btn.config(text="START BRIDGE", bg="green")
            self.logger.info("Bridge stopped")

        if self.created_cng and self.pair_id:
            try:
                port_manager.remove_cng_port(self.pair_id)
                self.logger.info(f"Removed com0com pair {self.pair_id} on disconnect")
            except Exception as e:
                self.logger.error(f"Failed to remove com0com pair {self.pair_id}: {e}")
            self.created_cng = False
            self.pair_id = None

        self.mapped_port = None
        self.use_com0com = True
        self.connected_to_com = False
        self.connect_btn.config(text="Connect to COM", bg=self.root.cget('bg'))
        self.port_info.config(text="Port: Not connected")
        self.update_settings_window()

    def process_log_queue(self):
        while True:
            try:
                msg = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log_area.config(state='normal')
            self.log_area.insert(tk.END, msg)
            self.log_area.see(tk.END)
            self.log_area.config(state='disabled')
        self.root.after(50, self.process_log_queue)

    def log(self, msg):
        self.log_area.config(state='normal')
        self.log_area.insert(tk.END, msg)
        self.log_area.see(tk.END)
        self.log_area.config(state='disabled')

    def init_hardware(self):
        # Backwards-compatible: attempt to ensure CNG1 (used by older behavior)
        n, port, created = port_manager.ensure_cng_port()
        if n and port:
            self.pair_id = n
            self.mapped_port = port
            self.created_cng = created
            self.port_info.config(text=f"Mapped Port: {port} (Connect Omegas here)")
            self.logger.info(f"System Ready. CNCB{n} mapped to {port} (created_now={created})")
        else:
            messagebox.showerror("Error", "Could not verify CNG1 port.")

    def toggle(self):
        if not self.engine:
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
            self.logger.info("Bridge started")
        else:
            self.engine.stop()
            self.engine = None
            self.btn.config(text="START BRIDGE", bg="green")
            self.logger.info("Bridge stopped")

    def on_exit(self):
        if self.engine:
            self.engine.stop()
            self.logger.info("Engine stopped on exit")
        if self.created_cng and self.pair_id:
            try:
                port_manager.remove_cng_port(self.pair_id)
                self.logger.info(f"Removed com0com pair {self.pair_id} on exit")
            except Exception as e:
                self.logger.error(f"Failed to remove com0com pair {self.pair_id}: {e}")
        self.root.destroy()

if __name__ == "__main__":
    root = tk.Tk()
    # THIS IS THE MISSING LINE: It connects your class to the window
    app = TuningBridgeApp(root) 
    root.mainloop()