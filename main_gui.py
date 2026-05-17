import tkinter as tk
from tkinter import scrolledtext, messagebox
import port_manager
from bridge_engine import BridgeEngine

class TuningBridgeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Automotive Tuning Bridge")
        self.root.geometry("500x400")
        
        self.pair_id = None
        self.engine = None
        
        # UI Setup
        tk.Label(root, text="CNG/Gasoline ECU Bridge", font=("Arial", 12, "bold")).pack(pady=5)
        self.port_info = tk.Label(root, text="Port: Initializing...", font=("Arial", 10))
        self.port_info.pack()
        
        self.log_area = scrolledtext.ScrolledText(root, height=12, state='disabled')
        self.log_area.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)
        
        self.btn = tk.Button(root, text="START BRIDGE", bg="green", fg="white", command=self.toggle)
        self.btn.pack(pady=10)
        
        self.root.protocol("WM_DELETE_WINDOW", self.on_exit)
        self.init_hardware()

    def log(self, msg):
        self.log_area.config(state='normal')
        self.log_area.insert(tk.END, msg)
        self.log_area.see(tk.END)
        self.log_area.config(state='disabled')

    def init_hardware(self):
        n, port = port_manager.ensure_cng_port()
        if n and port:
            self.pair_id = n
            self.port_info.config(text=f"Mapped Port: {port} (Connect Omegas here)")
            self.log(f"System Ready. CNCB{n} mapped to {port}\n")
        else:
            messagebox.showerror("Error", "Could not verify CNG1 port.")

    def toggle(self):
        if not self.engine:
            self.engine = BridgeEngine(self.log)
            self.engine.start()
            self.btn.config(text="STOP BRIDGE", bg="red")
        else:
            self.engine.stop()
            self.engine = None
            self.btn.config(text="START BRIDGE", bg="green")

    def on_exit(self):
        if self.engine: self.engine.stop()
        if self.pair_id: port_manager.remove_cng_port(self.pair_id)
        self.root.destroy()

if __name__ == "__main__":
    root = tk.Tk()
    # THIS IS THE MISSING LINE: It connects your class to the window
    app = TuningBridgeApp(root) 
    root.mainloop()