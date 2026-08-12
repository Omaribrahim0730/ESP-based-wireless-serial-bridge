import time
import struct
import threading
import logging
import serial
import socket
import ctypes
from ctypes import wintypes
import log_helpers
from log_helpers import format_hex_snippet


# =============================================================================
# Logging: uses the logger provided by the application.
# =============================================================================
logger = logging.getLogger(__name__)

# =============================================================================
# Fixed Configuration
# =============================================================================
TCP_HOST = '192.168.4.1'
TCP_PORT = 23
#COM_PORT = r'\\.\CNG1'
COM_PORT = r'\\.\CNCA0'


# =============================================================================
# Win32 OVERLAPPED structure for IOCTL calls
# =============================================================================
class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ('Internal', wintypes.LPVOID),
        ('InternalHigh', wintypes.LPVOID),
        ('Offset', wintypes.DWORD),
        ('OffsetHigh', wintypes.DWORD),
        ('hEvent', wintypes.HANDLE)
    ]


# =============================================================================
# InBandParser — parses com0com in-band events from serial data
# =============================================================================
class InBandParser:
    """Parses com0com in-band escape sequences from serial data,
    extracts COM setting change events, and forwards clean data to the network."""

    PARITY_MAP = {0: 'N', 1: 'O', 2: 'E', 3: 'M', 4: 'S'}
    STOPBITS_MAP = {0: 1, 1: 1.5, 2: 2}
    EVENT_LENGTHS = {0x01: 1, 0x02: 1, 0x03: 1, 0x10: 4, 0x11: 3, 0x12: 6, 0x13: 16}

    def __init__(self, engine, log_func, logger=None, com_setting_policy='force',
                 parity_policy='N', bytesize_policy=8, stopbits_policy=1,
                 baud_range=(1200, 115200), force_settings=None, whitelist_settings=None):
        self.engine = engine
        self.log_func = log_func
        self.logger = logger or logging.getLogger('tuning_bridge')
        self.state = 'NORMAL'
        self.event_type = None
        self.expected_length = 0
        self.buffer = bytearray()
        self.com_setting_policy = com_setting_policy
        self.parity_policy = parity_policy
        self.bytesize_policy = bytesize_policy
        self.stopbits_policy = stopbits_policy
        self.baud_range = baud_range
        self.force_settings = force_settings or {}
        self.whitelist_settings = whitelist_settings or {}

        # Current COM setting state cache
        self.current_settings = {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}
        if self.com_setting_policy == 'force':
            self.current_settings['baudrate'] = self.force_settings.get('baud', self.current_settings['baudrate'])
            self.current_settings['parity'] = self.force_settings.get('parity', self.parity_policy)
            self.current_settings['bytesize'] = self.force_settings.get('bytesize', self.bytesize_policy)
            self.current_settings['stopbits'] = self.force_settings.get('stopbits', self.stopbits_policy)
        elif self.com_setting_policy == 'whitelist':
            if 'default_baud' in self.whitelist_settings:
                self.current_settings['baudrate'] = self.whitelist_settings['default_baud']

    # ---- Main parsing entry point ----

    def parse_and_forward(self, data, suppress_setting_send=False):
        """Parse raw serial data, strip in-band events, and forward clean bytes to the network."""
        net_payload = bytearray()
        pending_settings_update = set()
        sock = self.engine.sock

        for b in data:
            if self.state == 'NORMAL':
                if b == 0xFF:
                    self.state = 'ESC'
                else:
                    # If we had back-to-back setting changes, send them now before real data
                    if pending_settings_update:
                        self._flush_settings(sock, pending_settings_update, suppress_setting_send)
                        pending_settings_update = set()
                    net_payload.append(b)

            elif self.state == 'ESC':
                if b == 0x00:
                    # com0com escaping a literal 0xFF
                    if pending_settings_update:
                        self._flush_settings(sock, pending_settings_update, suppress_setting_send)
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
                        net_payload = self._flush_data(sock, net_payload)

        # End of the data chunk: Send the combined RFC2217 setup if a change was flagged
        if pending_settings_update and sock and not suppress_setting_send:
            self.engine.send_rfc2217_setup(self.current_settings, pending_settings_update)

        # Forward any remaining normal data
        self._send_to_socket(sock, net_payload)

    # ---- Data forwarding helpers ----

    def _flush_settings(self, sock, pending_updates, suppress):
        """Send pending RFC2217 setting changes to the socket."""
        if sock and not suppress:
            self.engine.send_rfc2217_setup(self.current_settings, pending_updates)

    def _flush_data(self, sock, net_payload):
        """Send accumulated data bytes to the socket, return an empty buffer."""
        if net_payload and sock:
            try:
                sock.sendall(net_payload)
                # Log a compact hex preview for the flushed payload
                try:
                    preview = format_hex_snippet(net_payload)
                except Exception:
                    preview = ''
                # Keep the flush log at DEBUG to avoid frequent INFO noise
                self.logger.debug(f"Flushed {len(net_payload)} bytes before settings change: {preview}", extra={"category": log_helpers.COM2ESP, "raw_bytes": bytes(net_payload)})
            except Exception as e:
                self.logger.error(f"Socket Send Error during flush: {e}", extra={"category": log_helpers.ERR})
                raise
        return bytearray()

    def _send_to_socket(self, sock, net_payload):
        """Send remaining data bytes to the socket."""
        if net_payload and sock:
            try:
                sock.sendall(net_payload)
                preview = format_hex_snippet(net_payload)
                # Keep regular forwarded-data logs at DEBUG level
                self.logger.debug(f"Forwarded remaining {len(net_payload)} bytes to ESP: {preview}", extra={"category": log_helpers.COM2ESP, "raw_bytes": bytes(net_payload)})
            except Exception as e:
                self.logger.error(f"Socket Send Error: {e}", extra={"category": log_helpers.ERR})
                raise

    # ---- Event dispatch ----

    def _handle_event(self):
        """Dispatch to the appropriate event handler. Returns set of changed setting keys."""
        if self.event_type == 0x10:
            return self._handle_baud_event()
        elif self.event_type == 0x11:
            return self._handle_line_event()
        return set()

    def _handle_baud_event(self):
        """Process a baud-rate change event (type 0x10). Returns set of changed keys."""
        changed = set()
        new_baud = struct.unpack('<I', self.buffer)[0]

        if self.com_setting_policy == 'force':
            # In force mode we ignore hardware-initiated baud changes
            self.logger.debug(f"Force mode active; ignoring COM port baud change to {new_baud}", extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            low, high = self.whitelist_settings.get('baud_range', self.baud_range)
            if not (low <= new_baud <= high):
                self.logger.info(f"Baud {new_baud} rejected by whitelist range {low}-{high}; ignoring", extra={"category": log_helpers.PORT_CFG})
                return changed

        if new_baud != self.current_settings['baudrate']:
            self.logger.info(f"Actual Baud Change from {self.current_settings['baudrate']} to {new_baud}", extra={"category": log_helpers.PORT_CFG})
            self.current_settings['baudrate'] = new_baud
            changed.add('baudrate')

        return changed

    def _handle_line_event(self):
        """Process a line-setting change event (type 0x11). Returns set of changed keys."""
        changed = set()
        databits, parity, stop = struct.unpack('<BBB', self.buffer)
        new_parity = self.PARITY_MAP.get(parity, 'N')
        new_stop = self.STOPBITS_MAP.get(stop, 1)

        if self.com_setting_policy == 'force':
            self.logger.debug("Force mode active; ignoring COM port line change", extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            self._apply_whitelist_changes(changed, databits, new_parity, new_stop)
        else:
            self._apply_unrestricted_changes(changed, databits, new_parity, new_stop)

        return changed

    # ---- Setting application helpers ----

    def _apply_whitelist_changes(self, changed, databits, new_parity, new_stop):
        """Apply line-setting changes, filtering through whitelist rules."""
        allowed_bytesize = self.whitelist_settings.get('bytesize', {self.bytesize_policy})
        allowed_parity = self.whitelist_settings.get('parity', {self.parity_policy})
        allowed_stopbits = self.whitelist_settings.get('stopbits', {self.stopbits_policy})

        self._apply_if_allowed('bytesize', databits, allowed_bytesize, changed)
        self._apply_if_allowed('parity', new_parity, allowed_parity, changed)
        self._apply_if_allowed('stopbits', new_stop, allowed_stopbits, changed)

    def _apply_unrestricted_changes(self, changed, databits, new_parity, new_stop):
        """Apply line-setting changes without any filtering."""
        self._apply_setting_change('bytesize', databits, changed)
        self._apply_setting_change('parity', new_parity, changed)
        self._apply_setting_change('stopbits', new_stop, changed)

    def _apply_if_allowed(self, field, new_val, allowed_set, changed):
        """Update a setting if the new value is in the allowed set, otherwise log rejection."""
        if new_val not in allowed_set:
            self.logger.info(f"{field.capitalize()} {new_val} rejected by whitelist; ignoring", extra={"category": log_helpers.PORT_CFG})
        else:
            self._apply_setting_change(field, new_val, changed)

    def _apply_setting_change(self, field, new_val, changed):
        """Update a single setting if it actually changed, and record it in the changed set."""
        if new_val != self.current_settings[field]:
            self.logger.info(f"Actual {field.capitalize()} Change from {self.current_settings[field]} to {new_val}", extra={"category": log_helpers.PORT_CFG})
            self.current_settings[field] = new_val
            changed.add(field)


# =============================================================================
# BridgeEngine — manages the serial <-> TCP bridge lifecycle
# =============================================================================
class BridgeEngine:
    """Manages the bidirectional bridge between a COM port and a TCP socket (ESPLink)."""

    # RFC2217 encoding helpers
    _RFC2217_PARITY_MAP = {'N': 1, 'O': 2, 'E': 3, 'M': 4, 'S': 5}
    _RFC2217_STOPBITS_MAP = {1: 1, 2: 2, 1.5: 3}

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

        # RFC2217 negotiation state (per-engine instance, not global)
        self._rfc_lock = threading.Lock()
        self._rfc2217_prefix_sent = False
        self._rfc2217_response_expected = False
        self._rfc2217_response_deadline = 0.0
        self._rfc2217_response_buffer = bytearray()

    # =========================================================================
    # Public lifecycle
    # =========================================================================

    def start(self):
        """Start the bridge in a background thread."""
        self._reset_rfc2217_state()
        self.shutdown_event.clear()
        t = threading.Thread(target=self.run_bridge, name="BridgeMain", daemon=True)
        t.start()

    def stop(self):
        """Signal shutdown and close serial + socket connections."""
        self.logger.info("Stopping Bridge", extra={"category": log_helpers.SYS})
        self.shutdown_event.set()
        self._close_socket()
        self._close_serial()

    def gui_log(self, message):
        """Send a message to the GUI via the shared logger."""
        self.logger.info(message)

    def cleanup_virtual_ports(self):
        """Wrapper to remove stale com0com virtual port pairs using the port manager policy."""
        import port_manager
        return port_manager.cleanup_virtual_ports()

    # =========================================================================
    # Main bridge loop
    # =========================================================================

    def run_bridge(self):
        """Main bridge routine: open connections, set up parser, run TX/RX threads."""
        try:
            self.logger.info("Initializing Bridge...", extra={"category": log_helpers.SYS})
            self._open_serial()
            self._open_socket()
            parser = self._create_parser()

            if self.use_com0com:
                self._setup_com0com(parser)

            self._send_initial_settings(parser)
            self._launch_threads(parser)

        except Exception as e:
            self.logger.error(f"Main Loop Crash: {e}", extra={"category": log_helpers.ERR})
        finally:
            self.stop()

    def _open_serial(self):
        """Open the serial port and set DTR/RTS."""
        self.ser = serial.Serial(self.serial_port, timeout=None)
        self.ser.dtr = True
        self.ser.rts = True

    def _open_socket(self):
        """Create a TCP socket and connect to the ESPLink."""
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)  # 5 second connection timeout
        self.sock.connect((TCP_HOST, TCP_PORT))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # disable nagle
        self.sock.settimeout(None)  # Back to blocking for threads

    def _create_parser(self):
        """Instantiate the InBandParser with the current engine settings."""
        return InBandParser(
            self,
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

    def _setup_com0com(self, parser):
        """Send com0com IOCTLs to enable in-band event insertion."""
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

        self.logger.info("Setting up com0com IOCTLs", extra={"category": log_helpers.SYS})
        send_ioctl(b'\x00c0c\x00\xff\xff\xff\xff')
        initial_state = send_ioctl(b'\xffc0c\x00\x02\x07\x00\x03')
        parser.parse_and_forward(initial_state, suppress_setting_send=True)

    def _send_initial_settings(self, parser):
        """Send the full current serial settings to the ESP on bridge startup."""
        self.send_rfc2217_setup(
            parser.current_settings,
            {'baudrate', 'bytesize', 'parity', 'stopbits'},
        )

    def _launch_threads(self, parser):
        """Start TX and RX threads and wait until shutdown."""
        t_tx = threading.Thread(target=self.tx_thread, args=(parser,), name="TxThread", daemon=True)
        t_rx = threading.Thread(target=self.rx_thread, name="RxThread", daemon=True)
        t_tx.start()
        t_rx.start()
        self.gui_log("Bridge is now ACTIVE.")
        while not self.shutdown_event.is_set():
            time.sleep(1)

    # =========================================================================
    # RFC2217 negotiation
    # =========================================================================

    def send_rfc2217_setup(self, settings, changed_fields):
        """Build and send RFC2217 suboption payloads for the changed serial settings."""
        try:
            fields_text = ', '.join(sorted(changed_fields)) if changed_fields else 'none'
            self.logger.debug(f"Syncing changed settings: {fields_text}", extra={"category": log_helpers.PORT_CFG})
            full_payload = self._build_rfc2217_payload(settings, changed_fields)
            if not full_payload:
                return

            with self._rfc_lock:
                if not self._rfc2217_prefix_sent:
                    full_payload = b'\xff\xfb\x2c' + full_payload
                    self._rfc2217_prefix_sent = True
                    self._rfc2217_response_expected = True
                    self._rfc2217_response_deadline = time.time() + 2.0
                    self._rfc2217_response_buffer = bytearray()

            self.sock.sendall(full_payload)
        except Exception as e:
            self.logger.error(f"RFC2217 Sync Error: {e}")

    def _build_rfc2217_payload(self, settings, fields):
        """Encode the changed serial settings into RFC2217 suboption bytes."""
        payload = bytearray()

        if 'baudrate' in fields:
            baud = settings['baudrate'].to_bytes(4, byteorder='big')
            payload.extend(b'\xff\xfa\x2c\x01' + baud + b'\xff\xf0')
        if 'bytesize' in fields:
            payload.extend(b'\xff\xfa\x2c\x02' + bytes([settings['bytesize']]) + b'\xff\xf0')
        if 'parity' in fields:
            p_code = self._RFC2217_PARITY_MAP.get(settings['parity'], 1)
            payload.extend(b'\xff\xfa\x2c\x03' + bytes([p_code]) + b'\xff\xf0')
        if 'stopbits' in fields:
            s_code = self._RFC2217_STOPBITS_MAP.get(settings['stopbits'], 1)
            payload.extend(b'\xff\xfa\x2c\x04' + bytes([s_code]) + b'\xff\xf0')

        return bytes(payload)

    def _reset_rfc2217_state(self):
        """Reset all RFC2217 negotiation state for a fresh bridge session."""
        with self._rfc_lock:
            self._rfc2217_prefix_sent = False
            self._rfc2217_response_expected = False
            self._rfc2217_response_deadline = 0.0
            self._rfc2217_response_buffer = bytearray()

    def _clear_rfc2217_expectation(self):
        """Clear the RFC2217 response-expected flag after receiving (or timing out) the response."""
        with self._rfc_lock:
            self._rfc2217_response_expected = False
            self._rfc2217_response_deadline = 0.0
            self._rfc2217_response_buffer = bytearray()

    # =========================================================================
    # TX / RX threads
    # =========================================================================

    def tx_thread(self, parser):
        """Read from serial port, parse in-band events, forward to network."""
        self.logger.info("TX thread started", extra={"category": log_helpers.SYS})
        while not self.shutdown_event.is_set():
            try:
                if not self.ser:
                    break
                data = self.ser.read(max(1, self.ser.in_waiting))
                if data:
                    time.sleep(0.001)
                    if self.ser and self.ser.in_waiting > 0:
                        data += self.ser.read(self.ser.in_waiting)
                    # Log a single, compact record for the packet read and forward it
                    try:
                        preview = format_hex_snippet(data)
                    except Exception:
                        preview = ''
                    # Traffic logs are noisy — keep them at DEBUG level and let the GUI toggle control visibility
                    self.logger.debug(f"Read {len(data)} bytes from Serial: {preview} (len={len(data)})", extra={"category": log_helpers.COM2ESP, "raw_bytes": bytes(data)})
                    parser.parse_and_forward(data)
            except Exception as e:
                if self.shutdown_event.is_set():
                    break
                self.logger.error(f"TX thread dying due to error: {e}", extra={"category": log_helpers.ERR})
                break
        self.logger.info("TX thread exited", extra={"category": log_helpers.SYS})

    def rx_thread(self):
        """Read from network socket, forward to serial port."""
        self.sock.settimeout(0.5)
        self.logger.info("RX thread started", extra={"category": log_helpers.SYS})
        response_buffer = bytearray()

        while not self.shutdown_event.is_set():
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break

                # If we are expecting the one-time RFC2217 response, inspect bytes first.
                if self._rfc2217_response_expected:
                    response_buffer = self._handle_rfc2217_response(chunk, response_buffer)
                    continue

                # Normal operation: all incoming ESP bytes are COM data.
                if chunk:
                    self.ser.write(chunk)
            except socket.timeout:
                if self._rfc2217_response_expected and time.time() > self._rfc2217_response_deadline:
                    self.logger.error("ESP did not respond to RFC2217 setup within 2 seconds", extra={"category": log_helpers.ERR})
                    if response_buffer:
                        self.ser.write(response_buffer)
                        response_buffer = bytearray()
                    self._clear_rfc2217_expectation()
                continue
            except Exception as e:
                if self.shutdown_event.is_set():
                    break
                self.logger.error(f"RX error: {e}", extra={"category": log_helpers.ERR})
                break

    def _handle_rfc2217_response(self, chunk, response_buffer):
        """Process incoming data while waiting for the RFC2217 negotiation response.
        Returns the updated response_buffer.
        """
        response_buffer.extend(chunk)
        now = time.time()

        # If the response deadline passed, treat buffered bytes as normal data.
        if now > self._rfc2217_response_deadline:
            self.logger.error("ESP did not respond to RFC2217 setup within 1 second", extra={"category": log_helpers.ERR})
            self._clear_rfc2217_expectation()
            if response_buffer:
                self.ser.write(response_buffer)
            return bytearray()

        if len(response_buffer) >= 3:
            if response_buffer[:3] == b'\xff\xfd\x2c':
                # Successful RFC2217 acknowledgement
                self._clear_rfc2217_expectation()
                extra = response_buffer[3:]
                if extra:
                    self.ser.write(extra)
                return bytearray()
            else:
                # Not the expected response, forward everything as normal data.
                self._clear_rfc2217_expectation()
                self.ser.write(response_buffer)
                return bytearray()

        return response_buffer

    # =========================================================================
    # Cleanup helpers
    # =========================================================================

    def _close_socket(self):
        """Shut down and close the TCP socket."""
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

    def _close_serial(self):
        """Close the serial port."""
        if self.ser:
            try:
                self.ser.close()
            except Exception as e:
                self.logger.debug(f"Bridge stop serial cleanup error: {e}")
            finally:
                self.ser = None
