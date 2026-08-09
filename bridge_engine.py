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
# Logging: this module uses the logger provided by the application.
# The GUI sets up handlers (console, GUI widget, optional file) and passes a logger
# into BridgeEngine. If no logger is supplied, the root logger will be used.
logger = logging.getLogger(__name__)

# =============================================================================
# --- Fixed Configuration ---
# =============================================================================
COM_PORT = r'\\.\CNG1'
TCP_HOST = '192.168.4.1'
TCP_PORT = 23                
# Replace rfc2217_active = False with:
rfc_lock = threading.Lock()
_rfc2217_prefix_sent = False
_rfc2217_response_expected = False
_rfc2217_response_deadline = 0.0
_rfc2217_response_buffer = bytearray()

class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ('Internal', wintypes.LPVOID),
        ('InternalHigh', wintypes.LPVOID),
        ('Offset', wintypes.DWORD),
        ('OffsetHigh', wintypes.DWORD),
        ('hEvent', wintypes.HANDLE)
    ]

def send_aggressive_rfc2217_setup(sock, settings, changed_fields, log_func):
    log = logging.getLogger('tuning_bridge')

    def get_suboptions(fields):
        p_map = {'N': 1, 'O': 2, 'E': 3, 'M': 4, 'S': 5}
        s_map = {1: 1, 2: 2, 1.5: 3}
        payload = bytearray()

        if 'baudrate' in fields:
            baud = settings['baudrate'].to_bytes(4, byteorder='big')
            payload.extend(b'\xff\xfa\x2c\x01' + baud + b'\xff\xf0')
        if 'bytesize' in fields:
            payload.extend(b'\xff\xfa\x2c\x02' + bytes([settings['bytesize']]) + b'\xff\xf0')
        if 'parity' in fields:
            payload.extend(b'\xff\xfa\x2c\x03' + bytes([p_map.get(settings['parity'], 1)]) + b'\xff\xf0')
        if 'stopbits' in fields:
            payload.extend(b'\xff\xfa\x2c\x04' + bytes([s_map.get(settings['stopbits'], 1)]) + b'\xff\xf0')

        return bytes(payload)

    try:
        fields_text = ', '.join(sorted(changed_fields)) if changed_fields else 'none'
        log.debug(f"RFC2217: Syncing changed settings: {fields_text}")
        full_payload = get_suboptions(changed_fields)
        if not full_payload:
            return

        global _rfc2217_prefix_sent, _rfc2217_response_expected, _rfc2217_response_deadline, _rfc2217_response_buffer
        if not _rfc2217_prefix_sent:
            full_payload = b'\xff\xfb\x2c' + full_payload
            _rfc2217_prefix_sent = True
            _rfc2217_response_expected = True
            _rfc2217_response_deadline = time.time() + 1.0
            _rfc2217_response_buffer = bytearray()

        sock.sendall(full_payload)
    except Exception as e:
        log.error(f"RFC2217 Sync Error: {e}")

class InBandParser:
    def __init__(self, sock, log_func, logger=None, com_setting_policy='force', parity_policy='N',
                 bytesize_policy=8, stopbits_policy=1, baud_range=(1200, 115200),
                 force_settings=None, whitelist_settings=None):
        self.sock = sock
        self.log_func = log_func
        self.logger = logger or logging.getLogger('tuning_bridge')
        self.state = 'NORMAL'
        self.event_type = None
        self.expected_length = 0
        self.buffer = bytearray()
        self.EVENT_LENGTHS = {0x01: 1, 0x02: 1, 0x03: 1, 0x10: 4, 0x11: 3, 0x12: 6, 0x13: 16}
        self.com_setting_policy = com_setting_policy
        self.parity_policy = parity_policy
        self.bytesize_policy = bytesize_policy
        self.stopbits_policy = stopbits_policy
        self.baud_range = baud_range
        self.force_settings = force_settings or {}
        self.whitelist_settings = whitelist_settings or {}
        
        # This acts as our setting state cache
        self.current_settings = {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}
        if self.com_setting_policy == 'force':
            self.current_settings['baudrate'] = self.force_settings.get('baud', self.current_settings['baudrate'])
            self.current_settings['parity'] = self.force_settings.get('parity', self.parity_policy)
            self.current_settings['bytesize'] = self.force_settings.get('bytesize', self.bytesize_policy)
            self.current_settings['stopbits'] = self.force_settings.get('stopbits', self.stopbits_policy)

    def parse_and_forward(self, data, suppress_setting_send=False):
        net_payload = bytearray()
        pending_settings_update = set()
        
        for b in data:
            if self.state == 'NORMAL':
                if b == 0xFF: 
                    self.state = 'ESC'
                else: 
                    # If we had back-to-back setting changes, send them now before real data
                    if pending_settings_update:
                        if self.sock and not suppress_setting_send:
                            send_aggressive_rfc2217_setup(self.sock, self.current_settings, pending_settings_update, self.log_func)
                        pending_settings_update = set()
                    net_payload.append(b)
                    
            elif self.state == 'ESC':
                if b == 0x00:
                    # com0com escaping a literal 0xFF
                    if pending_settings_update:
                        if self.sock and not suppress_setting_send:
                            send_aggressive_rfc2217_setup(self.sock, self.current_settings, pending_settings_update, self.log_func)
                        pending_settings_update = set()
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
                    changed_fields = self._handle_event()
                    self.state = 'NORMAL'
                    
                    if changed_fields:
                        # Flag that we need to send an update, but don't send it yet!
                        pending_settings_update |= changed_fields

                        # Flush any normal data we gathered BEFORE the settings changed
                        if net_payload and self.sock:
                            try:
                                self.sock.sendall(net_payload)
                                self.logger.debug(f"TX: Flushed {len(net_payload)} bytes before real settings change")
                            except Exception as e:
                                self.logger.error(f"TX: Socket Send Error during flush: {e}")
                                raise
                            net_payload = bytearray()

        # End of the data chunk: Send the combined RFC2217 setup if a change was flagged
        if pending_settings_update and self.sock and not suppress_setting_send:
            send_aggressive_rfc2217_setup(self.sock, self.current_settings, pending_settings_update, self.log_func)

        # Forward any remaining normal data
        if net_payload and self.sock:
            try:
                self.sock.sendall(net_payload)
                self.logger.debug(f"TX: Forwarded remaining {len(net_payload)} bytes to ESP")
            except Exception as e:
                self.logger.error(f"TX: Socket Send Error: {e}")
                raise

    def _handle_event(self):
        """Processes events and returns a set of setting keys that changed."""
        changed = set()
        if self.event_type == 0x10:
            new_baud = struct.unpack('<I', self.buffer)[0]
            if self.com_setting_policy == 'force':
                self.logger.debug(f"PARSER: Force mode active; ignoring COM port baud change to {new_baud}")
                return changed

            if self.com_setting_policy == 'whitelist':
                low, high = self.whitelist_settings.get('baud_range', self.baud_range)
                if not (low <= new_baud <= high):
                    self.logger.info(f"PARSER: Baud {new_baud} rejected by whitelist range {low}-{high}; ignoring")
                    return changed

            if new_baud != self.current_settings['baudrate']:
                self.logger.info(f"PARSER: Actual Baud Change from {self.current_settings['baudrate']} to {new_baud}")
                self.current_settings['baudrate'] = new_baud
                changed.add('baudrate')
                
        elif self.event_type == 0x11:
            databits, parity, stop = struct.unpack('<BBB', self.buffer)
            p_map = {0: 'N', 1: 'O', 2: 'E', 3: 'M', 4: 'S'}
            s_map = {0: 1, 1: 1.5, 2: 2}
            new_parity = p_map.get(parity, 'N')
            new_stop = s_map.get(stop, 1)

            if self.com_setting_policy == 'force':
                self.logger.debug(f"PARSER: Force mode active; ignoring COM port line change")
                return changed

            if self.com_setting_policy == 'whitelist':
                allowed_bytesize = self.whitelist_settings.get('bytesize', {self.bytesize_policy})
                allowed_parity = self.whitelist_settings.get('parity', {self.parity_policy})
                allowed_stopbits = self.whitelist_settings.get('stopbits', {self.stopbits_policy})

                if databits not in allowed_bytesize:
                    self.logger.info(f"PARSER: Bytesize {databits} rejected by whitelist; ignoring bytesize change")
                elif databits != self.current_settings['bytesize']:
                    self.logger.info(f"PARSER: Actual Data Bits Change from {self.current_settings['bytesize']} to {databits}")
                    self.current_settings['bytesize'] = databits
                    changed.add('bytesize')

                if new_parity not in allowed_parity:
                    self.logger.info(f"PARSER: Parity {new_parity} rejected by whitelist; ignoring parity change")
                elif new_parity != self.current_settings['parity']:
                    self.logger.info(f"PARSER: Actual Parity Change from {self.current_settings['parity']} to {new_parity}")
                    self.current_settings['parity'] = new_parity
                    changed.add('parity')

                if new_stop not in allowed_stopbits:
                    self.logger.info(f"PARSER: Stop bits {new_stop} rejected by whitelist; ignoring stopbit change")
                elif new_stop != self.current_settings['stopbits']:
                    self.logger.info(f"PARSER: Actual Stop Bits Change from {self.current_settings['stopbits']} to {new_stop}")
                    self.current_settings['stopbits'] = new_stop
                    changed.add('stopbits')
            else:
                if databits != self.current_settings['bytesize']:
                    self.logger.info(f"PARSER: Actual Data Bits Change from {self.current_settings['bytesize']} to {databits}")
                    self.current_settings['bytesize'] = databits
                    changed.add('bytesize')
                if new_parity != self.current_settings['parity']:
                    self.logger.info(f"PARSER: Actual Parity Change from {self.current_settings['parity']} to {new_parity}")
                    self.current_settings['parity'] = new_parity
                    changed.add('parity')
                if new_stop != self.current_settings['stopbits']:
                    self.logger.info(f"PARSER: Actual Stop Bits Change from {self.current_settings['stopbits']} to {new_stop}")
                    self.current_settings['stopbits'] = new_stop
                    changed.add('stopbits')

        return changed

class BridgeEngine:
    def __init__(self, log_callback=None, serial_port=COM_PORT, use_com0com=True,
                 com_setting_policy='force', parity_policy='N', bytesize_policy=8,
                stopbits_policy=1, baud_range=(1200, 115200), force_settings=None,
                whitelist_settings=None, logger=None):
        self.log_callback = log_callback
        self.serial_port = serial_port
        self.use_com0com = use_com0com
        self.com_setting_policy = com_setting_policy
        self.parity_policy = parity_policy
        self.bytesize_policy = bytesize_policy
        self.stopbits_policy = stopbits_policy
        self.baud_range = baud_range
        self.force_settings = force_settings or {}
        self.whitelist_settings = whitelist_settings or {}
        self.logger = logger or logging.getLogger('tuning_bridge')
        self.shutdown_event = threading.Event()
        self.sock = None
        self.ser = None

    def gui_log(self, message):
        # BridgeEngine uses the logger to send messages to the GUI via the shared handler.
        self.logger.info(message)

    def _clear_rfc2217_expectation(self):
        global _rfc2217_response_expected, _rfc2217_response_deadline, _rfc2217_response_buffer
        _rfc2217_response_expected = False
        _rfc2217_response_deadline = 0.0
        _rfc2217_response_buffer = bytearray()

    def run_bridge(self):
        try:
            self.logger.info("ENGINE: Initializing Bridge...")
            self.ser = serial.Serial(self.serial_port, timeout=None)
            self.ser.dtr = True
            self.ser.rts = True
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.settimeout(5.0) # 5 second connection timeout
            self.sock.connect((TCP_HOST, TCP_PORT))
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) #diable nagle
            self.sock.settimeout(None) # Back to blocking for threads
            parser = InBandParser(
                self.sock,
                self.gui_log,
                com_setting_policy=self.com_setting_policy,
                parity_policy=self.parity_policy,
                bytesize_policy=self.bytesize_policy,
                stopbits_policy=self.stopbits_policy,
                baud_range=self.baud_range,
                force_settings=self.force_settings,
                whitelist_settings=self.whitelist_settings,
                logger=self.logger
            )

            if self.use_com0com:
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

                self.logger.info("ENGINE: Setting up com0com IOCTLs")
                send_ioctl(b'\x00c0c\x00\xff\xff\xff\xff')
                initial_state = send_ioctl(b'\xffc0c\x00\x02\x07\x00\x03')
                parser.parse_and_forward(initial_state, suppress_setting_send=True)

            # On each bridge startup, send the full current serial settings once.
            send_aggressive_rfc2217_setup(
                self.sock,
                parser.current_settings,
                {'baudrate', 'bytesize', 'parity', 'stopbits'},
                self.gui_log
            )

            t_tx = threading.Thread(target=self.tx_thread, args=(parser,), name="TxThread", daemon=True)
            t_rx = threading.Thread(target=self.rx_thread, name="RxThread", daemon=True)
            t_tx.start(); t_rx.start()
            self.gui_log("Bridge is now ACTIVE.")
            while not self.shutdown_event.is_set():
                time.sleep(1)
                
        except Exception as e:
            self.logger.error(f"ENGINE: Main Loop Crash: {e}")
        finally:
            self.stop()
    def tx_thread(self, parser):
        self.logger.info("TX: Thread Started")
        while not self.shutdown_event.is_set():
            try:
                data = self.ser.read(max(1, self.ser.in_waiting))
                if data:
                    time.sleep(0.001)
                    if self.ser.in_waiting > 0:
                        data += self.ser.read(self.ser.in_waiting)
                    self.logger.debug(f"TX: Read {len(data)} bytes from Serial: {data[:64].hex()}")
                    parser.parse_and_forward(data)
            except Exception as e:
                self.logger.error(f"TX: Thread Dying due to error: {e}")
                break
        self.logger.info("TX: Thread Exited")

    def rx_thread(self):
        self.sock.settimeout(0.5)
        self.logger.info("RX: Thread Started")
        response_buffer = bytearray()

        while not self.shutdown_event.is_set():
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break

                # If we are expecting the one-time RFC2217 response, inspect bytes first.
                if _rfc2217_response_expected:
                    response_buffer.extend(chunk)
                    now = time.time()

                    # If the response deadline passed without a full match, complain and treat buffered bytes as data.
                    if now > _rfc2217_response_deadline:
                        self.logger.error("RX: ESP did not respond to RFC2217 setup within 1 second")
                        self._clear_rfc2217_expectation()
                        if response_buffer:
                            self.ser.write(response_buffer)
                            response_buffer = bytearray()
                        continue

                    if len(response_buffer) >= 3:
                        if response_buffer[:3] == b'\xff\xfd\x2c':
                            self._clear_rfc2217_expectation()
                            extra = response_buffer[3:]
                            response_buffer = bytearray()
                            if extra:
                                self.ser.write(extra)
                        else:
                            # Not the expected response, forward everything as normal data.
                            self._clear_rfc2217_expectation()
                            self.ser.write(response_buffer)
                            response_buffer = bytearray()
                    continue

                # Normal operation: all incoming ESP bytes are COM data.
                if chunk:
                    self.ser.write(chunk)
            except socket.timeout:
                if _rfc2217_response_expected and time.time() > _rfc2217_response_deadline:
                    self.logger.error("RX: ESP did not respond to RFC2217 setup within 1 second")
                    if response_buffer:
                        self.ser.write(response_buffer)
                        response_buffer = bytearray()
                    self._clear_rfc2217_expectation()
                continue
            except Exception as e:
                if self.shutdown_event.is_set():
                    break
                self.logger.error(f"RX: Error: {e}")
                break

    def start(self):
        global _rfc2217_prefix_sent, _rfc2217_response_expected, _rfc2217_response_deadline, _rfc2217_response_buffer
        _rfc2217_prefix_sent = False
        _rfc2217_response_expected = False
        _rfc2217_response_deadline = 0.0
        _rfc2217_response_buffer = bytearray()
        self.shutdown_event.clear()
        t = threading.Thread(target=self.run_bridge, name="BridgeMain", daemon=True)
        t.start()

    def stop(self):
        self.logger.info("ENGINE: Stopping Bridge")
        self.shutdown_event.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception as e:
                self.logger.debug(f"Bridge stop socket cleanup error: {e}")
            finally:
                self.sock = None
        if self.ser:
            try:
                self.ser.close()
            except Exception as e:
                self.logger.debug(f"Bridge stop serial cleanup error: {e}")
            finally:
                self.ser = None
