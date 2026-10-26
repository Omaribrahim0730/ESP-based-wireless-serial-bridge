import sys
import os
import time
import struct
import threading
import logging
import re
import serial
import socket
import select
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
BRIDGE_VERSION = "4.6"
APP_VERSION = BRIDGE_VERSION
ESP_HOST = '192.168.4.1'
DATA_PORT = 23       # Raw UART byte stream (NOT telnet / RFC2217)
CTRL_PORT = 24       # Plain-text ASCII control channel
TCP_HOST = ESP_HOST  # kept for backwards compatibility
TCP_PORT = DATA_PORT # kept for backwards compatibility
COM_PORT = r'\\.\CNG1'

CONNECT_TIMEOUT = 5.0
READY_TIMEOUT = 3.0
CMD_TIMEOUT = 1.0
RECONNECT_DELAY = 2.0

# Idle keep-alive heartbeat (keeps the Wi-Fi radios of both ends awake between ECU polls)
KEEPALIVE_IDLE_S = 0.200      # send a PING when the link has been silent for 200 ms
KEEPALIVE_PONG_TIMEOUT = 0.3  # per-ping wait (short, so SET commands are never blocked long)
LINK_DEAD_TIMEOUT = 1.0       # declare ESP dead after 1.0 s with no PONG and no ESP data
RTT_SPIKE_LOG_MS = 40.0       # log any keep-alive round trip slower than this

# ESP-supported UART parameter limits
ESP_BAUD_MIN = 300
ESP_BAUD_MAX = 2000000
ESP_BYTESIZES = (5, 6, 7, 8)
ESP_PARITIES = ('N', 'E', 'O')
ESP_STOPBITS = (1, 2)


def format_esp_status_report(raw_line: str, app_version: str = BRIDGE_VERSION, default_ip: str = '192.168.4.1'):
    """Parse unified +STATUS or +QUERY string from ESP and format a clean human-readable diagnostic report."""
    cfg = {}
    for m in re.finditer(r'([A-Z_]+)=(?:"([^"]*)"|([^,\r\n]+))', raw_line):
        key = m.group(1)
        val = m.group(2) if m.group(2) is not None else m.group(3)
        cfg[key] = val

    esp_ver = cfg.get('VER', 'N/A')
    esp_mac = cfg.get('MAC', 'N/A')
    uptime = cfg.get('UPTIME', 'N/A')
    reset_reason = cfg.get('RESET', 'N/A')
    heap = cfg.get('HEAP', 'N/A')
    data_conn = "Active (Port 23 Connected)" if cfg.get('DATA_CONN') == '1' else "Idle (Port 23 Disconnected)"
    active_mode = cfg.get('MODE', 'AP')
    active_ip = cfg.get('IP', default_ip)
    rf_ch = cfg.get('CH', cfg.get('AP_CH', '11'))
    rssi = cfg.get('RSSI', '0')
    baud = cfg.get('BAUD', '9600')
    config = cfg.get('CONFIG', '8N1')
    ap_ssid = cfg.get('AP_SSID', 'N/A')
    ap_pass = cfg.get('AP_PASS', 'N/A')
    ap_ch = cfg.get('AP_CH', rf_ch)
    sta_ssid = cfg.get('STA_SSID', '') or '(none)'
    sta_ip = cfg.get('STA_IP', 'DHCP')
    phy = cfg.get('PHY', '11G')
    power = cfg.get('POWER', '82')

    rssi_str = f"{rssi} dBm" if active_mode == "STA" else "N/A (SoftAP)"

    report = (
        f"  • Software Version: Bridge: v{app_version} | ESP Firmware: v{esp_ver} (MAC: {esp_mac})\n"
        f"  • Operating Mode  : {active_mode} (IP: {active_ip}, RF Channel: {rf_ch}, RSSI: {rssi_str})\n"
        f"  • System Health   : Uptime: {uptime} | Free Heap: {heap} | Last Reset: {reset_reason}\n"
        f"  • Serial Tunnel   : {baud} baud, {config} | Data Stream: {data_conn}\n"
        f"  • RF Settings     : PHY: {phy} | TX Power: {power}\n"
        f"  • SoftAP Config   : SSID: \"{ap_ssid}\" | Pass: \"{ap_pass}\" | Channel: {ap_ch}\n"
        f"  • Station Config  : SSID: \"{sta_ssid}\" | IP Config: {sta_ip}"
    )
    return report, cfg


# =============================================================================
# Win32 Structures and Helpers
# =============================================================================
class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ('Internal', wintypes.LPVOID),
        ('InternalHigh', wintypes.LPVOID),
        ('Offset', wintypes.DWORD),
        ('OffsetHigh', wintypes.DWORD),
        ('hEvent', wintypes.HANDLE)
    ]


class COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [
        ('ReadIntervalTimeout', wintypes.DWORD),
        ('ReadTotalTimeoutMultiplier', wintypes.DWORD),
        ('ReadTotalTimeoutConstant', wintypes.DWORD),
        ('WriteTotalTimeoutMultiplier', wintypes.DWORD),
        ('WriteTotalTimeoutConstant', wintypes.DWORD),
    ]


# Setup Win32 kernel32 function signatures for 64-bit safety
_kernel32 = ctypes.windll.kernel32

_kernel32.GetCurrentThread.argtypes = []
_kernel32.GetCurrentThread.restype = wintypes.HANDLE
_kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
_kernel32.SetThreadPriority.restype = wintypes.BOOL
THREAD_PRIORITY_HIGHEST = 2

_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.SetPriorityClass.restype = wintypes.BOOL
HIGH_PRIORITY_CLASS = 0x00000080

_kernel32.SetCommTimeouts.argtypes = [wintypes.HANDLE, ctypes.POINTER(COMMTIMEOUTS)]
_kernel32.SetCommTimeouts.restype = wintypes.BOOL

_kernel32.PurgeComm.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.PurgeComm.restype = wintypes.BOOL

_kernel32.ClearCommError.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
_kernel32.ClearCommError.restype = wintypes.BOOL

_kernel32.CreateEventA.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCSTR]
_kernel32.CreateEventA.restype = wintypes.HANDLE

_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD

_kernel32.GetOverlappedResult.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(OVERLAPPED),
    ctypes.POINTER(wintypes.DWORD),
    wintypes.BOOL,
]
_kernel32.GetOverlappedResult.restype = wintypes.BOOL

_kernel32.DeviceIoControl.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(OVERLAPPED),
]
_kernel32.DeviceIoControl.restype = wintypes.BOOL

_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


def set_process_high_priority():
    """Request HIGH process priority class so the bridge is never starved by background apps."""
    try:
        p = _kernel32.GetCurrentProcess()
        return bool(_kernel32.SetPriorityClass(p, HIGH_PRIORITY_CLASS))
    except Exception:
        return False


def set_thread_high_priority():
    """Request high thread scheduling priority for real-time I/O forwarding."""
    try:
        h = _kernel32.GetCurrentThread()
        _kernel32.SetThreadPriority(h, THREAD_PRIORITY_HIGHEST)
    except Exception:
        pass


def enable_high_resolution_timer():
    """Request 1ms timer interrupt resolution on Windows to avoid 15ms sleep/wait quantization."""
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def disable_high_resolution_timer():
    """Restore default Windows timer interrupt resolution."""
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


def configure_port_timeouts(port_handle, timeout_ms=50):
    """Configure Windows COMMTIMEOUTS for immediate return on available data.

    Setting ReadIntervalTimeout = MAXDWORD and ReadTotalTimeoutMultiplier = MAXDWORD:
    - Returns immediately if any bytes are currently in the input buffer.
    - Waits for the first incoming byte and returns immediately when it arrives.
    - Times out after timeout_ms if no bytes arrive (allowing clean thread shutdown).
    """
    timeouts = COMMTIMEOUTS()
    timeouts.ReadIntervalTimeout = 0xFFFFFFFF
    timeouts.ReadTotalTimeoutMultiplier = 0xFFFFFFFF
    timeouts.ReadTotalTimeoutConstant = timeout_ms
    timeouts.WriteTotalTimeoutMultiplier = 0
    timeouts.WriteTotalTimeoutConstant = 3000
    res = _kernel32.SetCommTimeouts(port_handle, ctypes.byref(timeouts))
    if not res:
        logger.warning(f"SetCommTimeouts failed (WinError {ctypes.GetLastError()})", extra={"category": log_helpers.WARN})


# =============================================================================
# InBandParser — parses com0com in-band events from serial data
# =============================================================================
class InBandParser:
    """Parses com0com in-band escape sequences from serial data,
    extracts COM setting change events, and forwards clean data to the ESP."""

    PARITY_MAP = {0: 'N', 1: 'O', 2: 'E', 3: 'M', 4: 'S'}
    STOPBITS_MAP = {0: 1, 1: 1.5, 2: 2}

    # Precise com0com escape payload lengths (following the 0xFF <event_byte>):
    # 0x01: SERIAL_LSRMST_LSR_DATA  -> 1 byte LSR + 1 byte data = 2 bytes
    # 0x02: SERIAL_LSRMST_LSR_NODATA-> 1 byte LSR = 1 byte
    # 0x03: SERIAL_LSRMST_MST       -> 1 byte Modem Status (DSR, CTS, etc.) = 1 byte
    # 0x10: C0CE_INSERT_RBR         -> 4 bytes Baud rate (uint32 LE) = 4 bytes
    # 0x11: C0CE_INSERT_RLC         -> 1 byte bitsize, 1 byte parity, 1 byte stop = 3 bytes
    # 0x12: C0CE_INSERT_CHARS       -> 6 bytes serial character table = 6 bytes
    # 0x13: C0CE_INSERT_HANDFLOW    -> 16 bytes handflow/handshake = 16 bytes
    EVENT_LENGTHS = {0x01: 2, 0x02: 1, 0x03: 1, 0x10: 4, 0x11: 3, 0x12: 6, 0x13: 16}
    NON_DATA_EVENTS = (0x02, 0x03, 0x10, 0x11, 0x12, 0x13)

    def __init__(self, engine, log_func, logger=None, com_setting_policy='force',
                 parity_policy='N', bytesize_policy=8, stopbits_policy=1,
                 baud_range=(1200, 2000000), force_settings=None, whitelist_settings=None):
        self.engine = engine
        self.log_func = log_func
        self.logger = logger or logging.getLogger('tuning_bridge')
        self.state = 'NORMAL'
        self.event_type = None
        self.expected_length = 0
        self.buffer = bytearray()
        self.com_setting_policy = com_setting_policy
        self.parity_policy = parity_policy if parity_policy in ESP_PARITIES else 'N'
        self.bytesize_policy = bytesize_policy if bytesize_policy in ESP_BYTESIZES else 8
        self.stopbits_policy = stopbits_policy if stopbits_policy in ESP_STOPBITS else 1
        self.baud_range = baud_range
        self.force_settings = force_settings or {}
        self.whitelist_settings = whitelist_settings or {}
        self._prev_dsr = None

        # Current COM setting state cache (validated against ESP hardware capabilities)
        self.current_settings = {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}
        if self.com_setting_policy == 'force':
            raw_baud = self.force_settings.get('baud', 9600)
            raw_parity = str(self.force_settings.get('parity', self.parity_policy)).upper()
            raw_bits = self.force_settings.get('bytesize', self.bytesize_policy)
            raw_stops = self.force_settings.get('stopbits', self.stopbits_policy)
            self.current_settings['baudrate'] = raw_baud if (ESP_BAUD_MIN <= raw_baud <= ESP_BAUD_MAX) else 9600
            self.current_settings['parity'] = raw_parity if raw_parity in ESP_PARITIES else 'N'
            self.current_settings['bytesize'] = raw_bits if raw_bits in ESP_BYTESIZES else 8
            self.current_settings['stopbits'] = raw_stops if raw_stops in ESP_STOPBITS else 1
        elif self.com_setting_policy == 'whitelist':
            default_baud = self.whitelist_settings.get('default_baud', 9600)
            if ESP_BAUD_MIN <= default_baud <= ESP_BAUD_MAX:
                self.current_settings['baudrate'] = default_baud

    def update_policy(self, com_setting_policy=None, force_settings=None, whitelist_settings=None,
                      parity_policy=None, bytesize_policy=None, stopbits_policy=None, baud_range=None):
        """Update parser policy and settings dynamically at runtime."""
        prev_policy = self.com_setting_policy
        if com_setting_policy is not None:
            self.com_setting_policy = com_setting_policy
        if force_settings is not None:
            self.force_settings = force_settings
        if whitelist_settings is not None:
            self.whitelist_settings = whitelist_settings
        if parity_policy is not None:
            self.parity_policy = parity_policy if parity_policy in ESP_PARITIES else 'N'
        if bytesize_policy is not None:
            self.bytesize_policy = bytesize_policy if bytesize_policy in ESP_BYTESIZES else 8
        if stopbits_policy is not None:
            self.stopbits_policy = stopbits_policy if stopbits_policy in ESP_STOPBITS else 1
        if baud_range is not None:
            self.baud_range = baud_range

        changed = set()
        if self.com_setting_policy == 'force':
            raw_baud = self.force_settings.get('baud', 9600)
            raw_parity = str(self.force_settings.get('parity', self.parity_policy)).upper()
            raw_bits = self.force_settings.get('bytesize', self.bytesize_policy)
            raw_stops = self.force_settings.get('stopbits', self.stopbits_policy)
            target_baud = raw_baud if (ESP_BAUD_MIN <= raw_baud <= ESP_BAUD_MAX) else 9600
            target_parity = raw_parity if raw_parity in ESP_PARITIES else 'N'
            target_bits = raw_bits if raw_bits in ESP_BYTESIZES else 8
            target_stops = raw_stops if raw_stops in ESP_STOPBITS else 1
            if self.current_settings['baudrate'] != target_baud:
                self.current_settings['baudrate'] = target_baud
                changed.add('baudrate')
            if self.current_settings['parity'] != target_parity:
                self.current_settings['parity'] = target_parity
                changed.add('parity')
            if self.current_settings['bytesize'] != target_bits:
                self.current_settings['bytesize'] = target_bits
                changed.add('bytesize')
            if self.current_settings['stopbits'] != target_stops:
                self.current_settings['stopbits'] = target_stops
                changed.add('stopbits')
        elif self.com_setting_policy == 'whitelist' and prev_policy != 'whitelist':
            # Only seed default_baud when transitioning INTO whitelist mode,
            # never clobber an active dynamically-negotiated baud rate when opening Settings!
            default_baud = self.whitelist_settings.get('default_baud')
            if default_baud and ESP_BAUD_MIN <= default_baud <= ESP_BAUD_MAX:
                if self.current_settings['baudrate'] != default_baud:
                    self.current_settings['baudrate'] = default_baud
                    changed.add('baudrate')
        return changed

    # ---- Main parsing entry point ----

    def parse_and_forward(self, data, suppress_setting_send=False, forward_data=True):
        """Parse raw serial data, strip in-band events, and forward clean bytes to the ESP.

        Uses slice-based scanning in NORMAL state so high-entropy binary chunks (containing 0xFF)
        are processed at C speed rather than iterating byte-by-byte in Python.
        Ordering is preserved: data that preceded a settings change is flushed to the
        data port before the new UART config is pushed over the control port.
        """
        if not data:
            return

        # Fast-path for normal streaming data without in-band escape sequences
        if self.state == 'NORMAL' and 0xFF not in data:
            if forward_data:
                self._send_data(data)
            return

        net_payload = bytearray()
        accumulated_changed = set()
        pos = 0
        n = len(data)

        while pos < n:
            if self.state == 'NORMAL':
                ff_idx = data.find(0xFF, pos)
                if ff_idx == -1:
                    if forward_data:
                        net_payload.extend(data[pos:])
                    break
                if ff_idx > pos and forward_data:
                    net_payload.extend(data[pos:ff_idx])
                self.state = 'ESC'
                pos = ff_idx + 1

            elif self.state == 'ESC':
                b = data[pos]
                pos += 1
                if b == 0x00 or b == 0xFF:
                    # com0com escaping a literal 0xFF -> deliver single 0xFF to ESP
                    if forward_data:
                        net_payload.append(0xFF)
                    self.state = 'NORMAL'
                elif b in self.EVENT_LENGTHS:
                    self.state = 'EVENT'
                    self.event_type = b
                    self.expected_length = self.EVENT_LENGTHS[b]
                    self.buffer.clear()
                else:
                    # Unexpected byte after 0xFF escape: safely discard and reset state
                    self.logger.warning(f"Ignored unrecognized com0com in-band escape byte 0x{b:02X}",
                                        extra={"category": log_helpers.WARN})
                    self.state = 'NORMAL'

            elif self.state == 'EVENT':
                needed = self.expected_length - len(self.buffer)
                chunk = data[pos:pos + needed]
                self.buffer.extend(chunk)
                pos += len(chunk)

                if len(self.buffer) == self.expected_length:
                    # If 0x01 (SERIAL_LSRMST_LSR_DATA), buffer[1] is the user data byte
                    if self.event_type == 0x01 and len(self.buffer) >= 2 and forward_data:
                        net_payload.append(self.buffer[1])

                    changed_fields = self._handle_event()
                    self.state = 'NORMAL'

                    if changed_fields:
                        # Immediately flush any data bytes gathered BEFORE this setting change
                        if forward_data and net_payload:
                            self._send_data(bytes(net_payload))
                            net_payload.clear()
                        accumulated_changed.update(changed_fields)

                    # Defer apply_uart_config only if the very next sequence in the chunk is a non-data setting event
                    has_next_event = (
                        pos + 1 < n
                        and data[pos] == 0xFF
                        and data[pos + 1] in self.NON_DATA_EVENTS
                    )
                    if accumulated_changed and not has_next_event:
                        if not suppress_setting_send:
                            self.engine.apply_uart_config(self.current_settings, accumulated_changed)
                        accumulated_changed.clear()

        # Flush any accumulated settings changes if end of buffer reached
        if accumulated_changed and not suppress_setting_send:
            self.engine.apply_uart_config(self.current_settings, accumulated_changed)
            accumulated_changed.clear()

        # Forward any remaining normal data
        if forward_data and net_payload:
            self._send_data(bytes(net_payload))

    # ---- Data forwarding helper ----

    def _send_data(self, payload):
        """Send data bytes to the ESP data port (engine handles connection errors)."""
        if not payload:
            return
        self.engine.send_data(bytes(payload))

    # ---- Event dispatch ----

    def _handle_event(self):
        """Dispatch to the appropriate event handler. Returns set of changed setting keys."""
        if self.event_type == 0x10:
            return self._handle_baud_event()
        elif self.event_type == 0x11:
            return self._handle_line_event()
        elif self.event_type == 0x03:
            return self._handle_modem_status_event()
        elif self.event_type in (0x01, 0x02):
            # Line status error / break event; ignore as setting change
            return set()
        return set()

    def _handle_modem_status_event(self):
        """Process a modem status change event (type 0x03). Tracks DSR to detect app connect/disconnect."""
        mst = self.buffer[0]
        # In standard 16550 UART / com0com: bit 0x20 is DSR (Data Set Ready, paired to DTR)
        dsr = bool(mst & 0x20)
        if self._prev_dsr is None or dsr != self._prev_dsr:
            self._prev_dsr = dsr
            if dsr:
                self.logger.info("Application connected to virtual port (DSR asserted)",
                                 extra={"category": log_helpers.PORT_CFG})
                self.engine.on_app_connected()
            else:
                self.logger.info("Application disconnected from virtual port (DSR dropped)",
                                 extra={"category": log_helpers.PORT_CFG})
                self.engine.on_app_disconnected()
        return set()

    def _handle_baud_event(self):
        """Process a baud-rate change event (type 0x10). Returns set of changed keys."""
        changed = set()
        new_baud = struct.unpack('<I', self.buffer)[0]

        if self.com_setting_policy == 'force':
            self.logger.debug(f"Force mode active; ignoring COM port baud change to {new_baud}", extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            low, high = self.whitelist_settings.get('baud_range', self.baud_range)
            if not (low <= new_baud <= high):
                self.logger.info(f"Baud {new_baud} rejected by whitelist range {low}-{high}; ignoring", extra={"category": log_helpers.PORT_CFG})
                return changed

        if not (ESP_BAUD_MIN <= new_baud <= ESP_BAUD_MAX):
            self.logger.warning(f"Baud {new_baud} unsupported by ESP ({ESP_BAUD_MIN}-{ESP_BAUD_MAX}); ignoring", extra={"category": log_helpers.WARN})
            return changed

        if new_baud != self.current_settings['baudrate']:
            self.logger.info(f"COM Port Baud Changed from {self.current_settings['baudrate']} to {new_baud}", extra={"category": log_helpers.PORT_CFG})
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
        """Update a single setting if it actually changed, and record it in the changed set.
        Values the ESP cannot represent are rejected."""
        supported = {
            'bytesize': ESP_BYTESIZES,
            'parity': ESP_PARITIES,
            'stopbits': ESP_STOPBITS,
        }.get(field)
        if supported is not None and new_val not in supported:
            self.logger.warning(f"{field.capitalize()} {new_val} unsupported by ESP; ignoring", extra={"category": log_helpers.WARN})
            return
        if new_val != self.current_settings[field]:
            self.logger.info(f"COM Port {field.capitalize()} Changed from {self.current_settings[field]} to {new_val}", extra={"category": log_helpers.PORT_CFG})
            self.current_settings[field] = new_val
            changed.add(field)


# =============================================================================
# BridgeEngine — manages the serial <-> ESP (data port 23 + control port 24) bridge
# =============================================================================
class BridgeEngine:
    """Bidirectional bridge between a COM port and the ESP.

    Port 23: raw UART byte stream (data pipe).
    Port 24: ASCII control channel (SET / PING / STATUS / RESTART).
    The engine auto-reconnects if the ESP drops or fails a heartbeat."""

    def __init__(self, log_callback=None, serial_port=COM_PORT, use_com0com=True,
                 com_setting_policy='force', parity_policy='N', bytesize_policy=8,
                 stopbits_policy=1, baud_range=(1200, 2000000), force_settings=None,
                 whitelist_settings=None, logger=None, esp_host=None,
                 auto_discover=True, on_esp_discovered=None, on_esp_status=None, **kwargs):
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
        self.esp_host = esp_host or ESP_HOST
        self.auto_discover = auto_discover
        self.on_esp_discovered = on_esp_discovered
        self.on_esp_status = on_esp_status or kwargs.get('on_esp_status')

        self.shutdown_event = threading.Event()
        self.ser = None
        self.parser = None

        # Thread synchronization and idempotency
        self._stop_lock = threading.Lock()
        self._serial_lock = threading.Lock()
        self._is_stopped = False
        self._main_thread_ref = None
        self._tx_thread_ref = None
        self._rx_thread_ref = None
        self._hb_thread_ref = None

        # ESP connections
        self.sock = None        # data socket (port 23)
        self.ctrl_sock = None   # control socket (port 24)
        self._ctrl_lock = threading.Lock()
        self._ctrl_buf = bytearray()
        self._send_lock = threading.Lock()
        self._session_down = threading.Event()
        self._connected = threading.Event()
        self._last_drop_log = 0.0

        # Confirmed settings cache to avoid redundant SET commands
        self._confirmed_settings = None

        # Wi-Fi link keep-alive tracker (prevents 802.11 power-save sleep between ECU polls)
        self._last_traffic_time = 0.0
        # Last proof that the ESP is alive (PONG received or data received from ESP)
        self._last_alive_time = 0.0

        # App session state (prevents rapid DTR/DSR toggles during handshake from purging active buffers)
        self._app_connected_time = 0.0
        self._app_last_disconnect_time = 0.0

    # =========================================================================
    # Public lifecycle
    # =========================================================================

    def start(self):
        """Start the bridge in a background supervisor thread."""
        self.shutdown_event.clear()
        self._is_stopped = False
        t = threading.Thread(target=self.run_bridge, name="BridgeMain", daemon=True)
        self._main_thread_ref = t
        t.start()

    def stop(self):
        """Signal shutdown and close serial + socket connections cleanly and idempotently."""
        with self._stop_lock:
            if self._is_stopped:
                return
            self._is_stopped = True
            self.logger.info("Stopping Bridge", extra={"category": log_helpers.SYS})

            # 1. Signal shutdown to all threads
            self.shutdown_event.set()
            self._session_down.set()

            # 2. Close ESP sockets first (unblocks rx_thread and control recv)
            self._close_esp()

            # 3. Wait briefly for worker threads to cleanly exit
            cur = threading.current_thread()
            tx = self._tx_thread_ref
            if tx and tx.is_alive() and cur != tx:
                if self.ser and hasattr(self.ser, 'cancel_read'):
                    try:
                        self.ser.cancel_read()
                    except Exception:
                        pass
                tx.join(timeout=0.25)

            for worker in (self._rx_thread_ref, self._hb_thread_ref, self._main_thread_ref):
                if worker and worker.is_alive() and cur != worker:
                    worker.join(timeout=0.25)

            # 4. Safely close serial port once threads are stopped
            self._close_serial()

    def gui_log(self, message):
        """Send a message to the GUI via the shared logger."""
        self.logger.info(message)

    def on_app_disconnected(self):
        """Track when tuning software drops DSR."""
        self._app_last_disconnect_time = time.time()

    def on_app_connected(self):
        """Called when tuning software opens the COM port (DSR asserted).
        COM port buffer purges are explicitly disabled so no in-band escape sequences
        (baud rate/line changes) or initial handshake bytes sent by tuning tools
        (e.g. Kittap) are destroyed upon connection.
        """
        now = time.time()
        self._app_connected_time = now
        self.logger.info("Application connected to virtual port (DSR asserted, serial buffers preserved)",
                         extra={"category": log_helpers.PORT_CFG})

    def cleanup_virtual_ports(self):
        """Wrapper to remove stale com0com virtual port pairs using the port manager policy."""
        import port_manager
        return port_manager.cleanup_virtual_ports()

    # =========================================================================
    # Main bridge loop (supervisor with auto-reconnect)
    # =========================================================================

    def run_bridge(self):
        """Open the COM port once, then keep an ESP session alive until shutdown."""
        try:
            enable_high_resolution_timer()
            if set_process_high_priority():
                self.logger.info("Process priority elevated to HIGH", extra={"category": log_helpers.SYS})
            sys.setswitchinterval(0.0005)
            self.logger.info("Initializing Bridge...", extra={"category": log_helpers.SYS})
            self._open_serial()
            self.parser = self._create_parser()

            if self.use_com0com:
                self._setup_com0com(self.parser)

            t_tx = threading.Thread(target=self.tx_thread, args=(self.parser,), name="TxThread", daemon=True)
            self._tx_thread_ref = t_tx
            t_tx.start()

            self._supervise_esp_sessions()
        except Exception as e:
            if not self.shutdown_event.is_set():
                self.logger.error(f"Main Loop Crash: {e}", extra={"category": log_helpers.ERR})
        finally:
            self.stop()
            disable_high_resolution_timer()

    def _supervise_esp_sessions(self):
        """Connect to the ESP, monitor it, and reconnect on any failure."""
        while not self.shutdown_event.is_set():
            self._session_down.clear()
            self._confirmed_settings = None
            try:
                self._connect_esp()
            except Exception as e:
                self._close_esp()
                if self.shutdown_event.is_set():
                    break
                self.logger.error(f"ESP connection failed: {e}. Retrying in {RECONNECT_DELAY:.0f}s",
                                  extra={"category": log_helpers.ERR})
                self.shutdown_event.wait(RECONNECT_DELAY)
                continue

            self.gui_log("Bridge is now ACTIVE.")
            if self._tx_thread_ref is None or not self._tx_thread_ref.is_alive():
                t_tx = threading.Thread(target=self.tx_thread, args=(self.parser,), name="TxThread", daemon=True)
                self._tx_thread_ref = t_tx
                t_tx.start()

            rx = threading.Thread(target=self.rx_thread, name="RxThread", daemon=True)
            hb = threading.Thread(target=self.heartbeat_thread, name="HeartbeatThread", daemon=True)
            self._rx_thread_ref = rx
            self._hb_thread_ref = hb
            rx.start()
            hb.start()

            while not self.shutdown_event.is_set() and not self._session_down.is_set():
                self._session_down.wait(0.5)

            self._close_esp()
            rx.join(timeout=1.0)
            hb.join(timeout=1.0)
            if not self.shutdown_event.is_set():
                self.logger.warning(f"Connection to ESP lost. Reconnecting in {RECONNECT_DELAY:.0f}s",
                                    extra={"category": log_helpers.WARN})
                self.shutdown_event.wait(RECONNECT_DELAY)

    def _open_serial(self):
        """Open the serial port with immediate-return COMMTIMEOUTS and set DTR/RTS."""
        with self._serial_lock:
            # timeout=0.05 allows pyserial to wait up to 50ms when reading 1 byte on an idle port
            self.ser = serial.Serial(self.serial_port, timeout=0.05)
            self.ser.dtr = True
            self.ser.rts = True
            configure_port_timeouts(self.ser._port_handle, 50)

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
            ret = wintypes.DWORD(0)
            ov = OVERLAPPED()
            ov.hEvent = _kernel32.CreateEventA(None, True, False, None)
            try:
                res = _kernel32.DeviceIoControl(
                    handle, IOCTL_SERIAL_LSRMST_INSERT,
                    ctypes.byref(input_buf), ctypes.sizeof(input_buf),
                    ctypes.byref(output_buf), ctypes.sizeof(output_buf),
                    ctypes.byref(ret), ctypes.byref(ov)
                )
                if not res and ctypes.GetLastError() == 997:  # ERROR_IO_PENDING
                    _kernel32.WaitForSingleObject(ov.hEvent, 1000)
                    _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(ret), False)
                return bytes(output_buf)[:ret.value]
            finally:
                if ov.hEvent:
                    _kernel32.CloseHandle(ov.hEvent)

        self.logger.info("Setting up com0com IOCTLs", extra={"category": log_helpers.SYS})
        initial_state = send_ioctl(b'\xffc0c\x00\x02\x07\x00\x03')
        # Crucial: forward_data=False ensures no IOCTL query response bytes are ever forwarded to ESP
        parser.parse_and_forward(initial_state, suppress_setting_send=True, forward_data=False)

    # =========================================================================
    # ESP connection (control port 24 first, then data port 23)
    # =========================================================================

    def _connect_esp(self):
        """Full connect sequence: auto-discovery (if enabled) -> control socket -> READY -> SET -> data socket."""
        if self.auto_discover:
            try:
                self.logger.debug("Auto-discovering ESP bridge via UDP broadcast...")
                bridges = discover_esp(timeout=0.6)
                if bridges:
                    found_ip = bridges[0].get('ip')
                    if found_ip:
                        if found_ip != self.esp_host:
                            self.logger.info(f"Auto-discovered ESP at {found_ip} (updating from {self.esp_host})",
                                             extra={"category": log_helpers.SYS})
                            self.esp_host = found_ip
                        else:
                            self.logger.debug(f"Auto-discovery confirmed ESP at {found_ip}")
                        if self.on_esp_discovered:
                            try:
                                self.on_esp_discovered(found_ip)
                            except Exception:
                                pass
                else:
                    self.logger.debug(f"Auto-discovery: no response, trying configured host {self.esp_host}")
            except Exception as e:
                self.logger.debug(f"Auto-discovery probe error: {e}")

        ctrl = socket.create_connection((self.esp_host, CTRL_PORT), timeout=CONNECT_TIMEOUT)
        ctrl.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._ctrl_buf = bytearray()
        self.ctrl_sock = ctrl

        banner = self._read_line(READY_TIMEOUT)
        if not (banner.startswith('+STATUS') or banner.startswith('+READY')):
            raise RuntimeError(f"Unexpected control banner: {banner!r}")

        # Human-readable boot status report
        if banner.startswith('+STATUS'):
            report, cfg = format_esp_status_report(banner, app_version=BRIDGE_VERSION, default_ip=self.esp_host)
            self.logger.info(report, extra={"category": log_helpers.SYS})
            if self.on_esp_status:
                try:
                    self.on_esp_status(cfg)
                except Exception:
                    pass
        else:
            self.logger.info(f"ESP ready: {banner}", extra={"category": log_helpers.SYS})

        # Push the current UART settings before opening the data pipe
        self._send_set(self.parser.current_settings)

        if not banner.startswith('+STATUS'):
            status = self.get_status()
            if status:
                report, cfg = format_esp_status_report(status, app_version=BRIDGE_VERSION, default_ip=self.esp_host)
                self.logger.info(report, extra={"category": log_helpers.SYS})
                if self.on_esp_status:
                    try:
                        self.on_esp_status(cfg)
                    except Exception:
                        pass

        data = socket.create_connection((self.esp_host, DATA_PORT), timeout=CONNECT_TIMEOUT)
        data.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        data.settimeout(1.0)
        self.sock = data
        now = time.time()
        self._last_alive_time = now
        self._last_traffic_time = now
        self._connected.set()

    def is_connected(self):
        """Return True if connected to the ESP."""
        return self._connected.is_set()

    def _read_line(self, timeout):
        """Read one CR/LF-terminated line from the control socket. Caller holds _ctrl_lock."""
        deadline = time.time() + timeout
        sock = self.ctrl_sock
        if sock is None:
            raise ConnectionError("Control socket closed")
        while True:
            idx = self._ctrl_buf.find(b'\n')
            if idx >= 0:
                line = bytes(self._ctrl_buf[:idx]).decode('ascii', errors='replace').strip()
                del self._ctrl_buf[:idx + 1]
                if line:
                    return line
                continue
            remaining = deadline - time.time()
            if remaining <= 0:
                raise socket.timeout("Timed out waiting for control response")
            sock.settimeout(max(0.01, remaining))
            chunk = sock.recv(1024)
            if not chunk:
                raise ConnectionError("Control socket closed by ESP")
            self._ctrl_buf.extend(chunk)

    @staticmethod
    def _normalize_prefixes(expect_prefix):
        if not expect_prefix:
            return None
        if isinstance(expect_prefix, (tuple, list)):
            return tuple(str(p).upper() for p in expect_prefix)
        return str(expect_prefix).upper()

    def _control_request(self, command, expect_prefix, timeout=CMD_TIMEOUT):
        """Send one command on the control channel and return the matching reply line."""
        prefixes = self._normalize_prefixes(expect_prefix)
        with self._ctrl_lock:
            sock = self.ctrl_sock
            if sock is None:
                raise ConnectionError("Control socket not connected")
            sock.settimeout(timeout)
            sock.sendall(command.encode('ascii') + b'\r\n')
            deadline = time.time() + timeout
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise socket.timeout(f"Timed out waiting for '{expect_prefix}' response")
                line = self._read_line(remaining)
                now = time.time()
                self._last_alive_time = now
                self._last_traffic_time = now
                upper = line.upper()
                if prefixes is None or upper.startswith(prefixes) or upper.startswith('ERR'):
                    return line

    def _send_set(self, settings):
        """Validate and send `SET baud,bits,parity,stops`. Raises on failure."""
        baud = int(settings['baudrate'])
        bits = int(settings['bytesize'])
        parity = str(settings['parity']).upper()
        stops = settings['stopbits']
        if not (ESP_BAUD_MIN <= baud <= ESP_BAUD_MAX and bits in ESP_BYTESIZES
                and parity in ESP_PARITIES and stops in ESP_STOPBITS):
            raise ValueError(f"Unsupported UART config {baud},{bits},{parity},{stops}")
        cmd = f"SET {baud},{bits},{parity},{int(stops)}"
        reply = self._control_request(cmd, 'OK SET')
        if not reply.upper().startswith('OK SET'):
            raise RuntimeError(f"ESP rejected '{cmd}': {reply}")
        self._confirmed_settings = dict(settings)
        self.logger.info(f"UART config confirmed by ESP: {baud},{bits},{parity},{int(stops)}",
                         extra={"category": log_helpers.PORT_CFG})

    def apply_uart_config(self, settings, changed_fields=None):
        """Push current settings to the ESP if connected, skipping redundant updates."""
        if not self._connected.is_set():
            return

        # Skip redundant SET commands if already confirmed by ESP
        if self._confirmed_settings is not None:
            if (self._confirmed_settings.get('baudrate') == settings.get('baudrate') and
                self._confirmed_settings.get('bytesize') == settings.get('bytesize') and
                self._confirmed_settings.get('parity') == settings.get('parity') and
                self._confirmed_settings.get('stopbits') == settings.get('stopbits')):
                return

        try:
            fields_text = ', '.join(sorted(changed_fields)) if changed_fields else 'all'
            self.logger.debug(f"Syncing changed settings to ESP: {fields_text}", extra={"category": log_helpers.PORT_CFG})
            self._send_set(settings)
        except ValueError as e:
            self.logger.warning(str(e), extra={"category": log_helpers.WARN})
        except Exception as e:
            self.logger.error(f"UART config sync error: {e}", extra={"category": log_helpers.ERR})
            self._session_down.set()

    def update_settings(self, com_setting_policy=None, force_settings=None, whitelist_settings=None,
                        parity_policy=None, bytesize_policy=None, stopbits_policy=None, baud_range=None):
        """Update runtime policy and push to ESP if needed without requiring a bridge restart."""
        if com_setting_policy is not None:
            self.com_setting_policy = com_setting_policy
        if force_settings is not None:
            self.force_settings = force_settings
        if whitelist_settings is not None:
            self.whitelist_settings = whitelist_settings
        if parity_policy is not None:
            self.parity_policy = parity_policy
        if bytesize_policy is not None:
            self.bytesize_policy = bytesize_policy
        if stopbits_policy is not None:
            self.stopbits_policy = stopbits_policy
        if baud_range is not None:
            self.baud_range = baud_range

        if self.parser:
            changed = self.parser.update_policy(
                com_setting_policy=self.com_setting_policy,
                force_settings=self.force_settings,
                whitelist_settings=self.whitelist_settings,
                parity_policy=self.parity_policy,
                bytesize_policy=self.bytesize_policy,
                stopbits_policy=self.stopbits_policy,
                baud_range=self.baud_range,
            )
            if changed:
                self.logger.info(f"Runtime settings updated ({self.com_setting_policy} mode): {changed}",
                                 extra={"category": log_helpers.PORT_CFG})
                self.apply_uart_config(self.parser.current_settings, changed)

    # ---- Optional control helpers ----

    def get_status(self):
        """Return the raw +STATUS or +QUERY line from the ESP (or None on failure)."""
        try:
            return self._control_request('QUERY', ('+STATUS', '+QUERY'))
        except Exception:
            return None

    def send_control_command(self, command, expect_prefix=None, timeout=2.5):
        """Send one arbitrary ASCII command on the existing control channel and return the reply."""
        prefixes = self._normalize_prefixes(expect_prefix)
        is_ping = command.strip().upper() in ('PING', 'ACK')
        with self._ctrl_lock:
            sock = self.ctrl_sock
            if sock is None:
                raise ConnectionError("Control socket not connected")
            # Clear in-memory control buffer before sending to avoid consuming stale responses
            del self._ctrl_buf[:]
            sock.sendall(command.encode('ascii') + b'\r\n')
            now = time.time()
            self._last_alive_time = now
            self._last_traffic_time = now
            deadline = now + timeout
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise socket.timeout(f"Timed out waiting for response to '{command}'")
                line = self._read_line(remaining)
                now = time.time()
                self._last_alive_time = now
                self._last_traffic_time = now
                upper = line.upper()
                # Ignore late in-flight PONG replies when waiting for non-PING commands
                if not is_ping and upper == 'PONG':
                    continue
                if prefixes is not None:
                    if upper.startswith(prefixes) or upper.startswith('ERR'):
                        return line
                else:
                    return line

    def scan_networks(self, timeout=8.0):
        """Scan 2.4GHz Wi-Fi networks using the existing active control socket without dropping connection."""
        with self._ctrl_lock:
            sock = self.ctrl_sock
            if sock is None:
                raise ConnectionError("Control socket not connected")

            del self._ctrl_buf[:]
            sock.sendall(b"SCAN_WIFI\r\n")
            now = time.time()
            self._last_alive_time = now
            self._last_traffic_time = now

            networks = []
            deadline = now + timeout
            while time.time() < deadline:
                remaining = max(0.1, deadline - time.time())
                try:
                    line = self._read_line(remaining)
                except (socket.timeout, TimeoutError):
                    break

                now = time.time()
                self._last_alive_time = now
                self._last_traffic_time = now

                if line.startswith('+NET:'):
                    body = line[len('+NET:'):]
                    parts = body.split(',', 3)
                    net = {'rssi': -100, 'auth': 'UNKNOWN', 'ch': 1, 'ssid': ''}
                    for p in parts:
                        if '=' in p:
                            k, v = p.split('=', 1)
                            k = k.strip().lower()
                            if k == 'rssi':
                                try:
                                    net['rssi'] = int(v)
                                except ValueError:
                                    pass
                            elif k == 'auth':
                                net['auth'] = v.strip()
                            elif k == 'ch':
                                try:
                                    net['ch'] = int(v)
                                except ValueError:
                                    pass
                            elif k == 'ssid':
                                net['ssid'] = v.strip()
                    if net['ssid']:
                        networks.append(net)
                elif line.startswith('OK SCAN') or line.startswith('ERR'):
                    break

            # Refresh alive times so keepalive doesn't falsely detect a dead link
            now = time.time()
            self._last_alive_time = now
            self._last_traffic_time = now

            # Sort networks by signal strength descending (highest RSSI first)
            networks.sort(key=lambda x: x['rssi'], reverse=True)

            # Deduplicate by SSID, preserving the strongest AP entry
            seen_ssids = set()
            deduped = []
            for net in networks:
                if net['ssid'] not in seen_ssids:
                    seen_ssids.add(net['ssid'])
                    deduped.append(net)
            return deduped

    def restart_esp(self):
        """Ask the ESP to reboot; the supervisor will reconnect automatically."""
        try:
            return self._control_request('RESTART', 'OK RESTARTING')
        except Exception as e:
            self.logger.error(f"Restart request failed: {e}", extra={"category": log_helpers.ERR})
            return None

    # =========================================================================
    # Data path
    # =========================================================================

    def send_data(self, payload):
        """Send raw bytes to the ESP data port. Returns True on success; drops data while disconnected."""
        sock = self.sock
        if sock is None or not self._connected.is_set():
            now = time.time()
            if now - self._last_drop_log > 5.0:
                self._last_drop_log = now
                self.logger.warning("ESP not connected; dropping serial data",
                                    extra={"category": log_helpers.WARN})
            return False
        try:
            self._last_traffic_time = time.time()
            with self._send_lock:
                sock.sendall(payload)
            if self.logger.isEnabledFor(logging.DEBUG):
                preview = format_hex_snippet(payload)
                self.logger.debug(f"{len(payload)} B: {preview}",
                                  extra={"category": log_helpers.COM2ESP, "raw_bytes": payload})
            return True
        except Exception as e:
            if not self.shutdown_event.is_set():
                self.logger.error(f"Socket Send Error: {e}", extra={"category": log_helpers.ERR})
            self._session_down.set()
            return False

    # =========================================================================
    # Threads
    # =========================================================================

    @staticmethod
    def _safe_serial_read(ser, size):
        """Read from serial port, cleanly absorbing benign Windows/com0com zero-error timeouts.

        On Windows with com0com, when a ReadFile timeout expires with 0 bytes transferred,
        pySerial's win32 layer can misinterpret the 0-byte completion and raise:
            SerialException("ReadFile failed (OSError(22, 'The operation completed successfully.', None, 0))")
        This is not a real failure; it simply means no data was received during the interval.
        We absorb this and return b'' with zero sleep and zero latency penalty.
        """
        try:
            return ser.read(size)
        except serial.SerialException as e:
            err_str = str(e)
            if ("The operation completed successfully" in err_str or
                "None, 0" in err_str or
                "ERROR_SUCCESS" in err_str):
                return b""
            raise

    def _safe_serial_write(self, ser, data):
        """Write bytes to the serial port safely with timeout and error recovery.

        If the virtual COM port write times out or stalls (e.g. tuning software slow to read or
        com0com buffer filled prior to connection), cleanly purges the stuck kernel TX buffer,
        clears driver error state, and logs a warning WITHOUT crashing rx_thread or killing
        the active ESP network session.
        """
        if not ser or not ser.is_open or not data:
            return False
        try:
            ser.write(data)
            return True
        except (serial.SerialTimeoutException, serial.SerialException) as e:
            self.logger.warning(f"Serial write stalled ({e}); recovering COM port buffers",
                                extra={"category": log_helpers.WARN})
            try:
                handle = getattr(ser, '_port_handle', None)
                if handle:
                    # PURGE_TXABORT (0x0001) | PURGE_TXCLEAR (0x0004)
                    _kernel32.PurgeComm(handle, 0x0001 | 0x0004)
                    errors = wintypes.DWORD()
                    comstat = (ctypes.c_byte * 12)()
                    _kernel32.ClearCommError(handle, ctypes.byref(errors), ctypes.byref(comstat))
            except Exception:
                pass
            return False
        except Exception as e:
            self.logger.warning(f"Unexpected serial write error: {e}",
                                extra={"category": log_helpers.WARN})
            return False

    def tx_thread(self, parser):
        """Read from serial port, parse in-band events, forward clean bytes to ESP."""
        self.logger.info("TX thread started", extra={"category": log_helpers.SYS})
        set_thread_high_priority()

        while not self.shutdown_event.is_set():
            try:
                ser = self.ser
                if not ser or not ser.is_open:
                    break

                # CRITICAL LATENCY OPTIMIZATION:
                # Never call ser.read(4096) directly when self.ser.timeout > 0!
                # pySerial's Serial.read(size) loops `while len(read) < size:` until `size` bytes
                # are collected or the 50ms timeout expires, adding a 50ms delay to every short ECU packet!
                # Reading `ser.in_waiting or 1` wakes on the very first byte in <0.05ms and exits pySerial's
                # loop immediately, then drains all trailing burst bytes in a second zero-wait read.
                waiting = ser.in_waiting
                data = self._safe_serial_read(ser, waiting if waiting > 0 else 1)
                if not data:
                    continue

                # Refresh traffic timestamp immediately so keepalive PINGs will not collide with parameter changes
                self._last_traffic_time = time.time()

                # Drain any immediate trailing bytes from kernel buffer without waiting
                try:
                    more = ser.in_waiting
                    if more > 0:
                        data += self._safe_serial_read(ser, more)
                except Exception:
                    pass

                if self.use_com0com and parser:
                    parser.parse_and_forward(data)
                else:
                    self.send_data(data)
            except serial.SerialException as e:
                if self.shutdown_event.is_set():
                    break
                err_str = str(e)
                # Catch transient Windows overlapped I/O cancellations during shutdown/purge
                if "ERROR_OPERATION_ABORTED" in err_str or "995" in err_str:
                    if self.shutdown_event.is_set():
                        break
                    continue

                self.logger.error(f"TX serial read error: {e}", extra={"category": log_helpers.ERR})
                self._session_down.set()
                break
            except Exception as e:
                if self.shutdown_event.is_set():
                    break
                self.logger.error(f"TX thread error: {e}", extra={"category": log_helpers.ERR})
                self._session_down.set()
                break

        self.logger.info("TX thread exited", extra={"category": log_helpers.SYS})

    def rx_thread(self):
        """Read raw bytes from the ESP data port and write them to the serial port."""
        self.logger.info("RX thread started", extra={"category": log_helpers.SYS})
        set_thread_high_priority()
        sock = self.sock

        while not self.shutdown_event.is_set() and not self._session_down.is_set():
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    self.logger.warning("ESP closed the data connection", extra={"category": log_helpers.WARN})
                    break
                now = time.time()
                self._last_traffic_time = now
                self._last_alive_time = now
                if self.logger.isEnabledFor(logging.DEBUG):
                    preview = format_hex_snippet(chunk)
                    self.logger.debug(f"{len(chunk)} B: {preview}",
                                      extra={"category": log_helpers.ESP2COM, "raw_bytes": chunk})
                ser = self.ser
                if ser and ser.is_open:
                    self._safe_serial_write(ser, chunk)
            except socket.timeout:
                continue
            except Exception as e:
                if self.shutdown_event.is_set() or self._session_down.is_set():
                    break
                self.logger.error(f"RX error: {e}", extra={"category": log_helpers.ERR})
                break

        self._session_down.set()
        self.logger.info("RX thread exited", extra={"category": log_helpers.SYS})

    def heartbeat_thread(self):
        """Idle keep-alive: PING/PONG whenever the line has been silent for KEEPALIVE_IDLE_S.

        - Keeps both Wi-Fi radios awake so the first ECU handshake byte is never delayed
          by 802.11 power-save wake-up.
        - Liveness is time-based (LINK_DEAD_TIMEOUT), so a short Wi-Fi stall (e.g. a
          Windows background scan) does not tear down the session by itself.
        - Pauses dead-link timeout while _ctrl_lock is held by a long command (e.g., SCAN_WIFI).
        """
        self._last_alive_time = time.time()
        consecutive_misses = 0
        rtt_max_ms = 0.0
        rtt_window_start = time.time()

        while not self.shutdown_event.wait(0.005):
            if self._session_down.is_set() or self.shutdown_event.is_set():
                break

            now = time.time()

            # Do not declare link dead or queue PING while another thread holds _ctrl_lock
            # (e.g., during an 8-second SCAN_WIFI or synchronous control query).
            if self._ctrl_lock.locked():
                self._last_alive_time = now
                continue

            # Dead-link detection: no PONG and no ESP data for LINK_DEAD_TIMEOUT
            if (now - self._last_alive_time) >= LINK_DEAD_TIMEOUT:
                if not self.shutdown_event.is_set():
                    self.logger.error(f"No response from ESP for {LINK_DEAD_TIMEOUT:.1f}s; ESP unreachable or reset",
                                      extra={"category": log_helpers.ERR})
                self._session_down.set()
                break

            # If line carried traffic recently AND we have had proof of life within 500ms, radios are awake.
            # If no proof of life for >0.5s, send PING anyway to ensure active outbound TX doesn't starve keepalive.
            if (now - self._last_traffic_time) < KEEPALIVE_IDLE_S and (now - self._last_alive_time) < 0.5:
                continue

            t0 = time.perf_counter()
            try:
                self._control_request('PING', 'PONG', timeout=KEEPALIVE_PONG_TIMEOUT)
            except (socket.timeout, TimeoutError) as e:
                consecutive_misses += 1
                self._last_traffic_time = time.time()  # pace retries at the idle interval
                if not self.shutdown_event.is_set() and not self._session_down.is_set():
                    self.logger.warning(f"Keep-alive PONG late (miss #{consecutive_misses}, {e})",
                                        extra={"category": log_helpers.WARN})
                continue
            except Exception as e:
                # Socket closed / reset: session is gone
                if not self.shutdown_event.is_set() and not self._session_down.is_set():
                    self.logger.error(f"Control channel error during keep-alive: {e}",
                                      extra={"category": log_helpers.ERR})
                self._session_down.set()
                break

            rtt_ms = (time.perf_counter() - t0) * 1000.0
            done = time.time()
            self._last_alive_time = done
            self._last_traffic_time = done
            if consecutive_misses:
                self.logger.info(f"Keep-alive recovered after {consecutive_misses} late PONG(s)",
                                 extra={"category": log_helpers.SYS})
                consecutive_misses = 0

            if rtt_ms >= RTT_SPIKE_LOG_MS:
                self.logger.warning(f"Wi-Fi latency spike: keep-alive RTT {rtt_ms:.1f} ms",
                                    extra={"category": log_helpers.WARN})
            rtt_max_ms = max(rtt_max_ms, rtt_ms)
            if done - rtt_window_start >= 60.0:
                self.logger.debug(f"Keep-alive max RTT over last 60s: {rtt_max_ms:.1f} ms",
                                  extra={"category": log_helpers.SYS})
                rtt_max_ms = 0.0
                rtt_window_start = done

    # =========================================================================
    # Cleanup helpers
    # =========================================================================

    @staticmethod
    def _close_one(sock):
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def _close_esp(self):
        """Close both ESP sockets."""
        self._connected.clear()
        data, ctrl = self.sock, self.ctrl_sock
        self.sock = None
        self.ctrl_sock = None
        self._close_one(data)
        self._close_one(ctrl)

    def _close_serial(self):
        """Close the serial port safely."""
        with self._serial_lock:
            ser = self.ser
            self.ser = None
            if ser:
                try:
                    if ser.is_open:
                        ser.close()
                except Exception as e:
                    self.logger.debug(f"Bridge stop serial cleanup error: {e}")


# =============================================================================
# Standalone ESP Discovery and One-Shot Control Helpers
# =============================================================================
_broadcast_cache = {'time': 0.0, 'targets': ['255.255.255.255', '192.168.4.255']}


def _recv_line_from_sock(sock, buf, timeout):
    """Read a single newline-terminated ASCII line from a standalone socket using a bytearray buffer."""
    deadline = time.time() + timeout
    while True:
        idx = buf.find(b'\n')
        if idx >= 0:
            line = bytes(buf[:idx]).decode('ascii', errors='replace').strip()
            del buf[:idx + 1]
            if line:
                return line
            continue
        remaining = deadline - time.time()
        if remaining <= 0:
            raise socket.timeout("Timed out waiting for response line from ESP")
        sock.settimeout(max(0.01, remaining))
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError("Socket closed by ESP")
        buf.extend(chunk)


def get_broadcast_targets():
    """Retrieve broadcast target addresses for all active local IPv4 interfaces (cached for 10s)."""
    now = time.time()
    if now - _broadcast_cache['time'] < 10.0 and _broadcast_cache['targets']:
        return list(_broadcast_cache['targets'])

    targets = {'255.255.255.255', '192.168.4.255'}
    try:
        import subprocess
        import re
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        out = subprocess.check_output('netsh interface ipv4 show addresses',
                                      text=True, stderr=subprocess.DEVNULL,
                                      creationflags=flags)
        for line in out.splitlines():
            m = re.search(r'Subnet Prefix:\s+([0-9.]+)/(\d+)', line)
            if m:
                net_str, prefix = m.group(1), int(m.group(2))
                if prefix == 24:
                    parts = net_str.split('.')
                    if len(parts) == 4 and parts[0] != '127':
                        targets.add(f"{parts[0]}.{parts[1]}.{parts[2]}.255")
    except Exception:
        pass
    res = list(targets)
    _broadcast_cache['time'] = now
    _broadcast_cache['targets'] = res
    return res


def discover_esp(timeout=1.5):
    """Broadcasts a UDP discovery probe on port 2424 to find ESP bridges on any local network interface."""
    found = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        s.bind(('', 0))

        # Send probe across all detected subnet broadcast addresses + global 255.255.255.255
        for target in get_broadcast_targets():
            try:
                s.sendto(b"DISCOVER_ESP_BRIDGE\r\n", (target, 2424))
            except Exception:
                pass

        start = time.time()
        while time.time() - start < timeout:
            try:
                data, addr = s.recvfrom(1024)
                msg = data.decode('ascii', errors='replace').strip()
                if msg.startswith('+ESP_BRIDGE:'):
                    info = {'ip': addr[0], 'raw': msg}
                    for part in msg[len('+ESP_BRIDGE:'):].split(','):
                        if '=' in part:
                            k, v = part.split('=', 1)
                            info[k.lower()] = v
                    if not any(f['ip'] == info['ip'] for f in found):
                        found.append(info)
            except (socket.timeout, TimeoutError):
                continue
        s.close()
    except Exception:
        pass
    return found


def send_esp_control_command(host, command, timeout=2.5):
    """Send a one-shot ASCII command to ESP Port 24 without starting the full bridge."""
    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        # Read the +READY / +STATUS boot banner line
        _recv_line_from_sock(s, buf, timeout)
        # Send command and read reply line
        s.sendall(command.encode('ascii') + b'\r\n')
        reply = _recv_line_from_sock(s, buf, timeout)
        return reply
    except Exception as e:
        return f"ERR {e}"
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass


def scan_esp_networks(host, timeout=8.0):
    """Ask ESP to scan 2.4GHz Wi-Fi networks and return a list of parsed results."""
    networks = []
    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=4.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        # Read +READY / +STATUS boot banner line
        _recv_line_from_sock(s, buf, 4.0)

        # Send SCAN_WIFI command
        s.sendall(b"SCAN_WIFI\r\n")

        # Allow up to timeout seconds for channel hopping scan
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            try:
                line = _recv_line_from_sock(s, buf, remaining)
            except (socket.timeout, TimeoutError):
                break

            if line.startswith('+NET:'):
                # Format: +NET:RSSI=%d,AUTH=%s,CH=%d,SSID=%s
                body = line[len('+NET:'):]
                parts = body.split(',', 3)
                net = {'rssi': -100, 'auth': 'UNKNOWN', 'ch': 1, 'ssid': ''}
                for p in parts:
                    if '=' in p:
                        k, v = p.split('=', 1)
                        k = k.strip().lower()
                        if k == 'rssi':
                            try:
                                net['rssi'] = int(v)
                            except ValueError:
                                pass
                        elif k == 'auth':
                            net['auth'] = v.strip()
                        elif k == 'ch':
                            try:
                                net['ch'] = int(v)
                            except ValueError:
                                pass
                        elif k == 'ssid':
                            net['ssid'] = v.strip()
                if net['ssid']:
                    networks.append(net)
            elif line.startswith('OK SCAN') or line.startswith('ERR'):
                break
    except Exception as e:
        logger.debug(f"Scan networks error: {e}")
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass

    # Sort networks by signal strength descending (highest RSSI first)
    networks.sort(key=lambda x: x['rssi'], reverse=True)

    # Deduplicate by SSID, preserving the strongest AP entry
    seen_ssids = set()
    deduped = []
    for net in networks:
        if net['ssid'] not in seen_ssids:
            seen_ssids.add(net['ssid'])
            deduped.append(net)
    return deduped


def ota_upload_firmware(host, firmware_data, progress_callback=None, timeout=30.0):
    """Upload a raw binary firmware (.bin) to the ESP over Port 24 OTA protocol.

    Args:
        host: Target ESP IP address (e.g. '192.168.4.1')
        firmware_data: bytes or filepath of the firmware.bin
        progress_callback: Optional callable(bytes_sent, total_bytes)
        timeout: Socket communication timeout in seconds

    Returns:
        (success: bool, message: str)
    """
    if isinstance(firmware_data, (str, os.PathLike)):
        if not os.path.isfile(firmware_data):
            return False, f"Firmware file not found: {firmware_data}"
        with open(firmware_data, "rb") as f:
            data = f.read()
    elif isinstance(firmware_data, (bytes, bytearray)):
        data = bytes(firmware_data)
    else:
        return False, "Invalid firmware data format (expected bytes or filepath)"

    total_size = len(data)
    if total_size < 10000:
        return False, f"Firmware image suspiciously small ({total_size} bytes)"
    if total_size > 500000:
        return False, f"Firmware image exceeds maximum 1MB flash sketch space ({total_size} bytes > 500 KB)"

    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=5.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()

        # 1. Read +READY / +STATUS banner line
        _recv_line_from_sock(s, buf, 5.0)

        # 2. Send OTA_START <total_size>
        cmd = f"OTA_START {total_size}\r\n"
        s.sendall(cmd.encode('ascii'))

        # 3. Read OK OTA_READY line
        reply = _recv_line_from_sock(s, buf, 5.0)
        if not reply.startswith("OK OTA_READY"):
            return False, f"ESP rejected OTA start: {reply}"

        # 4. Stream binary data in chunks with hardware flash pacing
        chunk_size = 1024
        sent = 0
        s.settimeout(timeout)
        while sent < total_size:
            chunk = data[sent:sent + chunk_size]
            s.sendall(chunk)
            sent += len(chunk)
            if progress_callback:
                try:
                    progress_callback(sent, total_size)
                except Exception:
                    pass

            # 8 ms pacing between 1KB chunks allows ESP8266 SPI flash sector erases
            # and LwIP Wi-Fi background servicing to execute smoothly
            time.sleep(0.008)

            # Check if ESP returned an early error
            r, _, _ = select.select([s], [], [], 0)
            if r:
                early_chunk = s.recv(512)
                if early_chunk:
                    buf.extend(early_chunk)
                    early_text = bytes(buf).decode('ascii', errors='replace').strip()
                    if "ERR" in early_text:
                        return False, f"ESP reported error during flash: {early_text}"

        # 5. Wait for OK OTA_COMPLETE line
        final_reply = _recv_line_from_sock(s, buf, 12.0)

        if "OK OTA_COMPLETE" in final_reply:
            return True, "Firmware updated successfully! ESP is rebooting into new firmware..."
        else:
            return False, f"OTA verification failed: {final_reply}"

    except ConnectionResetError:
        return False, "Connection reset by ESP. Ensure the serial bridge is stopped and Wi-Fi signal is stable."
    except Exception as e:
        return False, f"OTA upload error: {e}"
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass
