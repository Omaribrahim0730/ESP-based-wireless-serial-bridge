import sys
import time
import struct
import threading
import logging
import serial
import socket
import ctypes
import os
from ctypes import wintypes

# =============================================================================
# --- Debug Logging Setup ---
# =============================================================================
# This creates 'bridge_debug.log' in the same folder as your EXE
log_file = os.path.join(os.path.dirname(sys.executable if getattr(sys, 'frozen', False) else __file__), "bridge_debug.log")

logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s [%(threadName)s] %(message)s',
    handlers=[
        logging.FileHandler(log_file, mode='w'), # Fresh log every time app starts
        logging.StreamHandler(sys.stdout)
    ]
)

# =============================================================================
# --- Fixed Configuration ---
# =============================================================================
COM_PORT = r'\\.\CNG1'
TCP_HOST = '192.168.4.1'
TCP_PORT = 23                
# Replace rfc2217_active = False with:
pending_rfc_responses = 0
rfc_lock = threading.Lock()

class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ('Internal', wintypes.LPVOID),
        ('InternalHigh', wintypes.LPVOID),
        ('Offset', wintypes.DWORD),
        ('OffsetHigh', wintypes.DWORD),
        ('hEvent', wintypes.HANDLE)
    ]

def send_aggressive_rfc2217_setup(sock, settings, log_func):
    global pending_rfc_responses
    def get_suboptions():
        baud = settings['baudrate'].to_bytes(4, byteorder='big')
        p_map = {'N': 1, 'O': 2, 'E': 3, 'M': 4, 'S': 5}
        s_map = {1: 1, 2: 2, 1.5: 3}
        return (b'\xff\xfa\x2c\x01' + baud + b'\xff\xf0' +
                b'\xff\xfa\x2c\x02' + bytes([settings['bytesize']]) + b'\xff\xf0' +
                b'\xff\xfa\x2c\x03' + bytes([p_map.get(settings['parity'], 1)]) + b'\xff\xf0' +
                b'\xff\xfa\x2c\x04' + bytes([s_map.get(settings['stopbits'], 1)]) + b'\xff\xf0')

    try:
        logging.debug(f"RFC2217: Syncing {settings['baudrate']} baud")
        full_payload = b'\xff\xfb\x2c' + get_suboptions()

        # Increment counter to expect one response sequence (e.g., a "DO" command)
        with rfc_lock:
            pending_rfc_responses += 1

        sock.sendall(full_payload)
    except Exception as e:
        logging.error(f"RFC2217 Sync Error: {e}")

class InBandParser:
    def __init__(self, sock, log_func):
        self.sock = sock
        self.log_func = log_func
        self.state = 'NORMAL'
        self.event_type = None
        self.expected_length = 0
        self.buffer = bytearray()
        self.EVENT_LENGTHS = {0x01: 1, 0x02: 1, 0x03: 1, 0x10: 4, 0x11: 3, 0x12: 6, 0x13: 16}
        
        # This acts as our setting state cache
        self.current_settings = {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}

    def parse_and_forward(self, data):
        net_payload = bytearray()
        pending_settings_update = False
        
        for b in data:
            if self.state == 'NORMAL':
                if b == 0xFF: 
                    self.state = 'ESC'
                else: 
                    # If we had back-to-back setting changes, send them now before real data
                    if pending_settings_update:
                        if self.sock:
                            send_aggressive_rfc2217_setup(self.sock, self.current_settings, self.log_func)
                        pending_settings_update = False
                    net_payload.append(b)
                    
            elif self.state == 'ESC':
                if b == 0x00:
                    # com0com escaping a literal 0xFF
                    if pending_settings_update:
                        if self.sock:
                            send_aggressive_rfc2217_setup(self.sock, self.current_settings, self.log_func)
                        pending_settings_update = False
                    net_payload.extend(b'\xff\xff')
                    self.state = 'NORMAL'
                elif b in self.EVENT_LENGTHS:
                    self.state = 'EVENT'
                    self.event_type = b
                    self.expected_length = self.EVENT_LENGTHS[b]
                    self.buffer = bytearray()
                else: 
                    self.state = 'NORMAL'
                    
            elif self.state == 'EVENT':
                self.buffer.append(b)
                if len(self.buffer) == self.expected_length:
                    # ONLY returns True if the parameters are genuinely different
                    settings_genuinely_changed = self._handle_event()
                    self.state = 'NORMAL'
                    
                    if settings_genuinely_changed:
                        # Flag that we need to send an update, but don't send it yet!
                        pending_settings_update = True 
                        
                        # Flush any normal data we gathered BEFORE the settings changed
                        if net_payload and self.sock:
                            try:
                                self.sock.sendall(net_payload)
                                logging.debug(f"TX: Flushed {len(net_payload)} bytes before real settings change")
                            except Exception as e:
                                logging.error(f"TX: Socket Send Error during flush: {e}")
                                raise
                            net_payload = bytearray()

        # End of the data chunk: Send the combined RFC2217 setup if a change was flagged
        if pending_settings_update and self.sock:
            send_aggressive_rfc2217_setup(self.sock, self.current_settings, self.log_func)

        # Forward any remaining normal data
        if net_payload and self.sock:
            try:
                self.sock.sendall(net_payload)
                logging.debug(f"TX: Forwarded remaining {len(net_payload)} bytes to ESP")
            except Exception as e:
                logging.error(f"TX: Socket Send Error: {e}")
                raise

    def _handle_event(self):
        """Processes events and returns True ONLY if the settings break current cache values."""
        changed = False
        if self.event_type == 0x10:
            new_baud = struct.unpack('<I', self.buffer)[0]
            # Check cache before doing anything
            if new_baud != self.current_settings['baudrate']:
                logging.info(f"PARSER: Actual Baud Change from {self.current_settings['baudrate']} to {new_baud}")
                self.current_settings['baudrate'] = new_baud
                changed = True
                
        elif self.event_type == 0x11:
            databits, parity, stop = struct.unpack('<BBB', self.buffer)
            p_map = {0: 'N', 1: 'O', 2: 'E', 3: 'M', 4: 'S'}
            s_map = {0: 1, 1: 1.5, 2: 2}
            new_parity = p_map.get(parity, 'N')
            new_stop = s_map.get(stop, 1)
            
            # Check cache before doing anything
            if (databits != self.current_settings['bytesize'] or 
                new_parity != self.current_settings['parity'] or 
                new_stop != self.current_settings['stopbits']):
                
                logging.info(f"PARSER: Actual Line Change to {databits}{new_parity}{new_stop}")
                self.current_settings['bytesize'] = databits
                self.current_settings['parity'] = new_parity
                self.current_settings['stopbits'] = new_stop
                changed = True
                
        return changed

class BridgeEngine:
    def __init__(self, log_callback):
        self.log_callback = log_callback
        self.shutdown_event = threading.Event()
        self.sock = None
        self.ser = None

    def gui_log(self, message):
        self.log_callback(f"{message}\n")

    def run_bridge(self):
        try:
            logging.info("ENGINE: Initializing Bridge...")
            self.ser = serial.Serial(COM_PORT, timeout=None)
            self.ser.dtr = True
            self.ser.rts = True
            
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.settimeout(5.0) # 5 second connection timeout
            self.sock.connect((TCP_HOST, TCP_PORT))
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) #diable nagle
            self.sock.settimeout(None) # Back to blocking for threads
            
            parser = InBandParser(self.sock, self.gui_log)
            handle = self.ser._port_handle
            IOCTL_SERIAL_LSRMST_INSERT = 0x1B007C

            def send_ioctl(payload):
                input_buf = (ctypes.c_byte * len(payload))(*payload)
                output_buf = (ctypes.c_byte * 64)()
                ret = wintypes.DWORD()
                ov = OVERLAPPED()
                ov.hEvent = ctypes.windll.kernel32.CreateEventA(None, True, False, None)
                try:
                    res = ctypes.windll.kernel32.DeviceIoControl(
                        handle, IOCTL_SERIAL_LSRMST_INSERT,
                        ctypes.byref(input_buf), ctypes.sizeof(input_buf),
                        ctypes.byref(output_buf), ctypes.sizeof(output_buf),
                        ctypes.byref(ret), ctypes.byref(ov)
                    )
                    if not res and ctypes.GetLastError() == 997:
                        ctypes.windll.kernel32.WaitForSingleObject(ov.hEvent, 1000)
                    return bytes(output_buf)[:ret.value]
                finally:
                    ctypes.windll.kernel32.CloseHandle(ov.hEvent)

            logging.info("ENGINE: Setting up com0com IOCTLs")
            send_ioctl(b'\x00c0c\x00\xff\xff\xff\xff')
            initial_state = send_ioctl(b'\xffc0c\x00\x02\x07\x00\x03')
            parser.parse_and_forward(initial_state)

            t_tx = threading.Thread(target=self.tx_thread, args=(parser,), name="TxThread", daemon=True)
            t_rx = threading.Thread(target=self.rx_thread, name="RxThread", daemon=True)
            t_tx.start(); t_rx.start()

            self.gui_log("Bridge is now ACTIVE.")
            while not self.shutdown_event.is_set():
                time.sleep(1)
                
        except Exception as e:
            logging.error(f"ENGINE: Main Loop Crash: {e}")
            self.gui_log(f"Critical Error: {e}")
        finally:
            self.stop()

    def tx_thread(self, parser):
        logging.info("TX: Thread Started")
        while not self.shutdown_event.is_set():
            try:
                # Maximize efficiency by reading exactly what's available
                data = self.ser.read(max(1, self.ser.in_waiting))
                if data:
                    time.sleep(0.001)
                    if self.ser.in_waiting > 0:
                        data += self.ser.read(self.ser.in_waiting)
                    logging.debug(f"TX: Read {len(data)} bytes from Serial")
                    parser.parse_and_forward(data)
            except Exception as e:
                logging.error(f"TX: Thread Dying due to error: {e}")
                break
        logging.info("TX: Thread Exited")

    def rx_thread(self):
        global pending_rfc_responses
        self.sock.settimeout(0.5)
        state = 'NORMAL'
        logging.info("RX: Thread Started")
        while not self.shutdown_event.is_set():
            try:
                chunk = self.sock.recv(4096)
                if not chunk: break
                
                data_to_write = bytearray()
                for b in chunk:
                    if state == 'NORMAL':
                        # Only enter IAC mode if we are expecting a command response
                        if b == 255 and pending_rfc_responses > 0: 
                            state = 'IAC'
                        else: 
                            data_to_write.append(b)
                            
                    elif state == 'IAC':
                        if b == 255: # Literal 0xFF (escaped)
                            data_to_write.append(255)
                            state = 'NORMAL'
                        elif b in (251, 252, 253, 254): # WILL/WONT/DO/DONT
                            state = 'CMD'
                        elif b == 250: # Subnegotiation Start
                            state = 'SB'
                        else: 
                            state = 'NORMAL'
                            
                    elif state == 'CMD': 
                        # Finished the 3rd byte of WILL/DO etc.
                        state = 'NORMAL'
                        with rfc_lock:
                            if pending_rfc_responses > 0:
                                pending_rfc_responses -= 1
                                
                    elif state == 'SB':
                        if b == 255: state = 'SB_IAC'
                        
                    elif state == 'SB_IAC':
                        if b == 240: # Subnegotiation End (SE)
                            state = 'NORMAL'
                            with rfc_lock:
                                if pending_rfc_responses > 0:
                                    pending_rfc_responses -= 1
                        else: 
                            state = 'SB'
                
                if data_to_write:
                    self.ser.write(data_to_write)
            except socket.timeout:
                continue
            except Exception as e:
                logging.error(f"RX: Error: {e}")
                break

    def start(self):
        self.shutdown_event.clear()
        threading.Thread(target=self.run_bridge, name="BridgeMain", daemon=True).start()

    def stop(self):
        logging.info("ENGINE: Stopping Bridge")
        self.shutdown_event.set()
        if self.sock: 
            try: self.sock.shutdown(socket.SHUT_RDWR); self.sock.close()
            except: pass
        if self.ser: 
            try: self.ser.close()
            except: pass