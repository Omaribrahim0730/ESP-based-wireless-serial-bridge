import sys
import os
import time
import struct
import threading
import collections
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
# Logging
# =============================================================================
logger = logging.getLogger(__name__)

# =============================================================================
# Fixed Configuration — Version 5.7 (ULL-RUDP Edition)
# =============================================================================
BRIDGE_VERSION = "5.7"
APP_VERSION = BRIDGE_VERSION
ESP_HOST = '192.168.4.1'
DATA_PORT = 23          # UDP Port 23: ULL-RUDP real-time data, baud sync & heartbeat
CTRL_PORT = 24          # TCP Port 24: Out-of-band admin, Wi-Fi scan & OTA firmware updates
DISCOVERY_PORT = 2424   # UDP Port 2424: Broadcast discovery
TCP_HOST = ESP_HOST     # Backwards compatibility alias
TCP_PORT = DATA_PORT    # Backwards compatibility alias
COM_PORT = r'\\.\CNG1'

CONNECT_TIMEOUT = 3.0
READY_TIMEOUT = 3.0
CMD_TIMEOUT = 2.0
RECONNECT_DELAY = 0.5   # Fast 500ms UDP session auto-recovery

# ULL-RUDP Protocol Constants
ULL_MAGIC = 0xA5

PKT_SYN = 0x01
PKT_SYN_ACK = 0x02
PKT_DATA = 0x03
PKT_ACK = 0x04
PKT_PING = 0x05
PKT_PONG = 0x06
PKT_UART_SET = 0x07
PKT_UART_ACK = 0x08

FLAG_NONE = 0x00
FLAG_NACK = 0x01
FLAG_FAST_UART = 0x08   # Bit 3: ESP read UART & queued UDP packet within <=3.5ms of receiving PC packet
FLAG_RETRY_MASK = 0x70  # Bits 4..6: sender retry count (0..7) on PKT_DATA
FLAG_DUP_ACK = 0x80     # Bit 7: ACK triggered by duplicate packet reception

ULL_HEADER_STRUCT = struct.Struct('<BBHHBB')  # magic, pkt_type, seq, ack, prev_len, flags (8 bytes)
UART_CFG_STRUCT = struct.Struct('<IBBB')      # baud(u32), bits(u8), parity_ascii(u8), stops(u8) (7 bytes)
PING_PAYLOAD_STRUCT = struct.Struct('<I')     # timestamp_us_low32 (4 bytes)

MAX_UDP_PAYLOAD = 256
MAX_REDUNDANT_LEN = 128
TX_WINDOW_MAX = 32

# Real-time timing parameters (engineered for <20ms avg / <50ms max latency)
FAST_ARQ_RTO_S = 0.007        # 7.0 ms fast retransmission timeout (vs 300 ms TCP RTO)
NACK_MIN_INTERVAL_S = 0.0015  # 1.5 ms minimum interval between NACK-triggered resends
KEEPALIVE_IDLE_S = 0.100      # 100 ms idle UDP keep-alive (prevents Wi-Fi & PCIe ASPM sleep)
LINK_DEAD_TIMEOUT = 1.0       # Declare UDP session dead after 1.0 s with zero response
RTT_SPIKE_LOG_MS = 40.0       # Log any keep-alive or ACK round trip >= 40 ms

# ESP-supported UART parameter limits
ESP_BAUD_MIN = 300
ESP_BAUD_MAX = 2000000
ESP_BYTESIZES = (5, 6, 7, 8)
ESP_PARITIES = ('N', 'E', 'O')
ESP_STOPBITS = (1, 2)


def seq_diff(a: int, b: int) -> int:
    """Signed 16-bit sequence number difference (a - b) in range [-32768, 32767]."""
    d = (a - b) & 0xFFFF
    return d - 0x10000 if d >= 0x8000 else d


def format_esp_status_report(raw_line: str, app_version: str = BRIDGE_VERSION, default_ip: str = '192.168.4.1'):
    """Parse unified +STATUS or +QUERY string from ESP and format a clean diagnostic report."""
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
    proto = cfg.get('PROTO', 'UDP')
    data_conn = f"Active ({proto} Port 23 Session)" if cfg.get('DATA_CONN') == '1' else f"Ready ({proto} Port 23)"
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
    phy = cfg.get('PHY', '11N')
    power = cfg.get('POWER', '82')

    rssi_str = f"{rssi} dBm" if active_mode == "STA" else "N/A (SoftAP)"

    report = (
        f"  • Software Version: Bridge: v{app_version} (ULL-RUDP) | ESP Firmware: v{esp_ver} (MAC: {esp_mac})\n"
        f"  • Operating Mode  : {active_mode} (IP: {active_ip}, RF Channel: {rf_ch}, RSSI: {rssi_str})\n"
        f"  • System Health   : Uptime: {uptime} | Free Heap: {heap} | Last Reset: {reset_reason}\n"
        f"  • Serial Tunnel   : {baud} baud, {config} | Transport: {data_conn}\n"
        f"  • RF Settings     : PHY: {phy} | TX Power: {power}\n"
        f"  • SoftAP Config   : SSID: \"{ap_ssid}\" | Pass: \"{ap_pass}\" | Channel: {ap_ch}\n"
        f"  • Station Config  : SSID: \"{sta_ssid}\" | IP Config: {sta_ip}"
    )
    return report, cfg


# =============================================================================
# Win32 Structures and Low-Latency Helpers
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


_kernel32 = ctypes.windll.kernel32

_kernel32.GetCurrentThread.argtypes = []
_kernel32.GetCurrentThread.restype = wintypes.HANDLE
_kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
_kernel32.SetThreadPriority.restype = wintypes.BOOL
THREAD_PRIORITY_HIGHEST = 2
THREAD_PRIORITY_TIME_CRITICAL = 15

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
    """Request highest real-time thread scheduling priority for I/O forwarding."""
    try:
        h = _kernel32.GetCurrentThread()
        _kernel32.SetThreadPriority(h, THREAD_PRIORITY_HIGHEST)
    except Exception:
        pass


def enable_high_resolution_timer():
    """Request 1ms timer interrupt resolution on Windows to avoid 15.6ms sleep quantization."""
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


def configure_port_timeouts(port_handle, timeout_ms=50, write_timeout_ms=50):
    """Configure Windows COMMTIMEOUTS for immediate return on available data and fast write recovery."""
    timeouts = COMMTIMEOUTS()
    timeouts.ReadIntervalTimeout = 0xFFFFFFFF
    timeouts.ReadTotalTimeoutMultiplier = 0xFFFFFFFF
    timeouts.ReadTotalTimeoutConstant = timeout_ms
    timeouts.WriteTotalTimeoutMultiplier = 0
    timeouts.WriteTotalTimeoutConstant = write_timeout_ms
    res = _kernel32.SetCommTimeouts(port_handle, ctypes.byref(timeouts))
    if not res:
        logger.warning(f"SetCommTimeouts failed (WinError {ctypes.GetLastError()})", extra={"category": log_helpers.WARN})


def configure_low_latency_udp_socket(sock: socket.socket):
    """Configure a Windows UDP socket with WMM Voice QoS (DSCP EF) and disable ICMP Port Unreachable resets."""
    # 1. Disable Windows SIO_UDP_CONNRESET (0x9800000C) so ICMP unreachable never raises WinError 10054
    try:
        SIO_UDP_CONNRESET = getattr(socket, 'SIO_UDP_CONNRESET', 0x9800000C)
        sock.ioctl(SIO_UDP_CONNRESET, False)
    except Exception:
        pass

    # 2. Set IP_TOS = 0xB8 (DSCP EF / 802.11e WMM Voice AC_VO queue) for minimum Wi-Fi contention window
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
    except Exception:
        pass

    # 3. Enlarge kernel socket buffers to prevent local drops during bursts
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
    except Exception:
        pass


# =============================================================================
# InBandParser — parses com0com in-band events from serial data
# =============================================================================
class InBandParser:
    """Parses com0com in-band escape sequences from serial data,
    extracts COM setting change events, and forwards clean data to the ESP."""

    PARITY_MAP = {0: 'N', 1: 'O', 2: 'E', 3: 'M', 4: 'S'}
    STOPBITS_MAP = {0: 1, 1: 1.5, 2: 2}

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
        self._last_app_baud = None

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
            default_baud = self.whitelist_settings.get('default_baud')
            if default_baud and ESP_BAUD_MIN <= default_baud <= ESP_BAUD_MAX:
                if self.current_settings['baudrate'] != default_baud:
                    self.current_settings['baudrate'] = default_baud
                    changed.add('baudrate')
        return changed

    def parse_and_forward(self, data, suppress_setting_send=False, forward_data=True):
        """Parse raw serial data, strip in-band events, and forward clean bytes to the ESP.
        Ordering is strictly preserved: data preceding a baud/framing change is queued
        before the in-sequence PKT_UART_SET packet.
        """
        if not data:
            return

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
                    if forward_data:
                        net_payload.append(0xFF)
                    self.state = 'NORMAL'
                elif b in self.EVENT_LENGTHS:
                    self.state = 'EVENT'
                    self.event_type = b
                    self.expected_length = self.EVENT_LENGTHS[b]
                    self.buffer.clear()
                else:
                    self.logger.warning(f"Ignored unrecognized com0com in-band escape byte 0x{b:02X}",
                                        extra={"category": log_helpers.WARN})
                    self.state = 'NORMAL'

            elif self.state == 'EVENT':
                needed = self.expected_length - len(self.buffer)
                chunk = data[pos:pos + needed]
                self.buffer.extend(chunk)
                pos += len(chunk)

                if len(self.buffer) == self.expected_length:
                    if self.event_type == 0x01 and len(self.buffer) >= 2 and forward_data:
                        net_payload.append(self.buffer[1])

                    changed_fields = self._handle_event()
                    self.state = 'NORMAL'

                    if changed_fields:
                        if forward_data and net_payload:
                            self._send_data(bytes(net_payload))
                            net_payload.clear()
                        accumulated_changed.update(changed_fields)

                    has_next_event = (
                        pos + 1 < n
                        and data[pos] == 0xFF
                        and data[pos + 1] in self.NON_DATA_EVENTS
                    )
                    if accumulated_changed and not has_next_event:
                        if not suppress_setting_send:
                            self.engine.apply_uart_config(self.current_settings, accumulated_changed)
                        accumulated_changed.clear()

        if accumulated_changed and not suppress_setting_send:
            self.engine.apply_uart_config(self.current_settings, accumulated_changed)
            accumulated_changed.clear()

        if forward_data and net_payload:
            self._send_data(bytes(net_payload))

    def _send_data(self, payload):
        if not payload:
            return
        self.engine.send_data(bytes(payload))

    def _handle_event(self):
        if self.event_type == 0x10:
            return self._handle_baud_event()
        elif self.event_type == 0x11:
            return self._handle_line_event()
        elif self.event_type == 0x03:
            return self._handle_modem_status_event()
        elif self.event_type in (0x01, 0x02):
            return set()
        return set()

    def _handle_modem_status_event(self):
        mst = self.buffer[0]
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
        changed = set()
        new_baud = struct.unpack('<I', self.buffer)[0]

        if new_baud != self._last_app_baud:
            self._last_app_baud = new_baud
            if hasattr(self.engine, 'on_app_baud_probe'):
                self.engine.on_app_baud_probe(new_baud)

        if self.com_setting_policy == 'force':
            self.logger.debug(f"Force mode active; ignoring COM port baud change to {new_baud}",
                              extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            low, high = self.whitelist_settings.get('baud_range', self.baud_range)
            if not (low <= new_baud <= high):
                self.logger.info(f"Baud {new_baud} rejected by whitelist range {low}-{high}; ignoring",
                                 extra={"category": log_helpers.PORT_CFG})
                return changed

        if not (ESP_BAUD_MIN <= new_baud <= ESP_BAUD_MAX):
            self.logger.warning(f"Baud {new_baud} unsupported by ESP ({ESP_BAUD_MIN}-{ESP_BAUD_MAX}); ignoring",
                                extra={"category": log_helpers.WARN})
            return changed

        if new_baud != self.current_settings['baudrate']:
            self.logger.info(f"COM Port Baud Changed from {self.current_settings['baudrate']} to {new_baud}",
                             extra={"category": log_helpers.PORT_CFG})
            self.current_settings['baudrate'] = new_baud
            changed.add('baudrate')
            # Discard stale unread RX bytes sampled at the previous baud rate from virtual COM port
            if hasattr(self.engine, '_purge_serial_tx'):
                self.engine._purge_serial_tx()

        return changed

    def _handle_line_event(self):
        changed = set()
        databits, parity, stop = struct.unpack('<BBB', self.buffer)
        new_parity = self.PARITY_MAP.get(parity, 'N')
        new_stop = self.STOPBITS_MAP.get(stop, 1)

        if self.com_setting_policy == 'force':
            self.logger.debug("Force mode active; ignoring COM port line change",
                              extra={"category": log_helpers.PORT_CFG})
            return changed

        if self.com_setting_policy == 'whitelist':
            self._apply_whitelist_changes(changed, databits, new_parity, new_stop)
        else:
            self._apply_unrestricted_changes(changed, databits, new_parity, new_stop)

        return changed

    def _apply_whitelist_changes(self, changed, databits, new_parity, new_stop):
        allowed_bytesize = self.whitelist_settings.get('bytesize', {self.bytesize_policy})
        allowed_parity = self.whitelist_settings.get('parity', {self.parity_policy})
        allowed_stopbits = self.whitelist_settings.get('stopbits', {self.stopbits_policy})

        self._apply_if_allowed('bytesize', databits, allowed_bytesize, changed)
        self._apply_if_allowed('parity', new_parity, allowed_parity, changed)
        self._apply_if_allowed('stopbits', new_stop, allowed_stopbits, changed)

    def _apply_unrestricted_changes(self, changed, databits, new_parity, new_stop):
        self._apply_setting_change('bytesize', databits, changed)
        self._apply_setting_change('parity', new_parity, changed)
        self._apply_setting_change('stopbits', new_stop, changed)

    def _apply_if_allowed(self, field, new_val, allowed_set, changed):
        if new_val not in allowed_set:
            self.logger.info(f"{field.capitalize()} {new_val} rejected by whitelist; ignoring",
                             extra={"category": log_helpers.PORT_CFG})
        else:
            self._apply_setting_change(field, new_val, changed)

    def _apply_setting_change(self, field, new_val, changed):
        supported = {
            'bytesize': ESP_BYTESIZES,
            'parity': ESP_PARITIES,
            'stopbits': ESP_STOPBITS,
        }.get(field)
        if supported is not None and new_val not in supported:
            self.logger.warning(f"{field.capitalize()} {new_val} unsupported by ESP; ignoring",
                                extra={"category": log_helpers.WARN})
            return
        if new_val != self.current_settings[field]:
            self.logger.info(f"COM Port {field.capitalize()} Changed from {self.current_settings[field]} to {new_val}",
                             extra={"category": log_helpers.PORT_CFG})
            self.current_settings[field] = new_val
            changed.add(field)


# =============================================================================
# BridgeEngine — ULL-RUDP Bidirectional Serial <-> ESP Bridge (Version 5.0)
# =============================================================================
class BridgeEngine:
    """High-performance ULL-RUDP bridge between a COM port and the ESP-01S.

    - UDP Port 23: Real-time ULL-RUDP data, in-sequence baud sync (PKT_UART_SET),
      piggybacked N-1 loss recovery, 7ms Fast-ARQ, and 100ms keep-alive (PKT_PING/PONG).
    - TCP Port 24: Out-of-band admin queries, Wi-Fi scans, and 300 KB OTA flashing.
    """

    def __init__(self, log_callback=None, serial_port=COM_PORT, use_com0com=True,
                 com_setting_policy='force', parity_policy='N', bytesize_policy=8,
                 stopbits_policy=1, baud_range=(1200, 2000000), force_settings=None,
                 whitelist_settings=None, logger=None, esp_host=None,
                 auto_discover=True, on_esp_discovered=None, on_esp_status=None,
                 on_telemetry=None, **kwargs):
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
        self.on_telemetry = on_telemetry

        self.shutdown_event = threading.Event()
        self.ser = None
        self.parser = None

        # Thread synchronization
        self._stop_lock = threading.Lock()
        self._serial_lock = threading.Lock()
        self._udp_lock = threading.Lock()
        self._ctrl_lock = threading.Lock()
        self._is_stopped = False
        self._main_thread_ref = None
        self._tx_thread_ref = None
        self._rx_thread_ref = None
        self._hb_thread_ref = None

        # Active UDP socket & session state
        self.sock = None
        self._target_addr = (self.esp_host, DATA_PORT)
        self._session_down = threading.Event()
        self._session_stop = threading.Event()
        self._connected = threading.Event()
        self._last_drop_log = 0.0
        self._initial_status_fetched = False
        self._ser_tx_stalled = False
        self._last_ser_stall_log = 0.0

        # ULL-RUDP Sequence & Sliding Window State
        self._tx_next_seq = 1
        self._rx_expected_seq = 1
        # seq -> dict(pkt_type, seq, payload, prev_data, sent_time, first_sent, retries)
        self._tx_window = {}
        # seq -> (pkt_type, payload)
        self._rx_reorder_buf = {}
        self._last_sent_data_seq = None
        self._last_sent_data_payload = b""

        # Confirmed settings cache
        self._confirmed_settings = None
        self._uart_ack_event = threading.Event()
        self._uart_ack_event.set()  # Initial state: ready to send data

        # Liveness & Telemetry trackers
        self._last_traffic_time = 0.0
        self._last_alive_time = 0.0
        self._ping_send_times = {}  # token_u32 -> perf_counter
        self.last_rtt_ms = 0.0
        self.avg_rtt_ms = 0.0
        self.max_rtt_ms = 0.0
        self.arq_retries = 0
        self.fec_recoveries = 0
        self.tx_packets_total = 0
        self.rx_packets_total = 0

        # App session state
        self._app_connected_time = 0.0
        self._app_last_disconnect_time = 0.0

        # Microsecond Packet Timeline & Spike Flight Recorder
        self.on_timeline_event = kwargs.get('on_timeline_event')
        self._flight_recorder = collections.deque(maxlen=2048)
        self._last_ser_rx_perf = 0.0

    def _record_timeline(self, event_type: str, t_perf: float = None, **fields):
        """Record a microsecond-timestamped packet lifecycle event into the ring buffer."""
        rec = {'t': time.perf_counter() if t_perf is None else t_perf, 'event': event_type}
        rec.update(fields)
        self._flight_recorder.append(rec)
        cb = self.on_timeline_event
        if cb is not None:
            try:
                cb(rec)
            except Exception:
                pass
        return rec

    def get_timeline_events(self, since_t: float = 0.0) -> list:
        """Return recorded timeline events with perf_counter >= since_t."""
        snap = list(self._flight_recorder)
        if since_t <= 0.0:
            return snap
        return [e for e in snap if e['t'] >= since_t]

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

            self.shutdown_event.set()
            self._session_down.set()

            self._close_esp()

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

            self._close_serial()

    def gui_log(self, message):
        self.logger.info(message)

    def _purge_serial_tx(self):
        """Purge unread CNG1 TX (which is COM1 RX) when the application changes baud rate,
        matching standard physical USB-UART driver behavior (discarding stale noise from old baud)."""
        try:
            ser = self.ser
            handle = getattr(ser, '_port_handle', None) if ser and ser.is_open else None
            if handle:
                _kernel32.PurgeComm(handle, 0x0001 | 0x0004)  # PURGE_TXABORT | PURGE_TXCLEAR
                errors = wintypes.DWORD()
                comstat = (ctypes.c_byte * 12)()
                _kernel32.ClearCommError(handle, ctypes.byref(errors), ctypes.byref(comstat))
        except Exception:
            pass

    def _clear_serial_tx_stall(self):
        """Reset stall flag."""
        self._ser_tx_stalled = False

    def on_app_disconnected(self):
        self._app_last_disconnect_time = time.time()

    def on_app_connected(self):
        self._app_connected_time = time.time()
        self._clear_serial_tx_stall()
        self.logger.info("Application connected to virtual port (DSR asserted, serial buffers preserved)",
                         extra={"category": log_helpers.PORT_CFG})

    def on_app_baud_probe(self, new_baud):
        """Keep serial buffers intact during tuning software baud probing."""
        self._clear_serial_tx_stall()

    def cleanup_virtual_ports(self):
        import port_manager
        return port_manager.cleanup_virtual_ports()

    def get_telemetry(self):
        """Return a snapshot dictionary of live ULL-RUDP performance metrics."""
        return {
            'connected': self._connected.is_set(),
            'last_rtt_ms': self.last_rtt_ms,
            'avg_rtt_ms': self.avg_rtt_ms,
            'max_rtt_ms': self.max_rtt_ms,
            'arq_retries': self.arq_retries,
            'fec_recoveries': self.fec_recoveries,
            'tx_packets': self.tx_packets_total,
            'rx_packets': self.rx_packets_total,
        }

    # =========================================================================
    # Main bridge loop (supervisor with instant UDP auto-reconnect)
    # =========================================================================

    def run_bridge(self):
        """Open the COM port once, then keep a ULL-RUDP ESP session alive until shutdown."""
        try:
            enable_high_resolution_timer()
            if set_process_high_priority():
                self.logger.info("Process priority elevated to HIGH (1ms timer active)",
                                 extra={"category": log_helpers.SYS})
            sys.setswitchinterval(0.0005)
            self.logger.info(f"Initializing ULL-RUDP Bridge v{BRIDGE_VERSION}...", extra={"category": log_helpers.SYS})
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
        """Establish ULL-RUDP session with the ESP, monitor it, and re-handshake on any drop."""
        while not self.shutdown_event.is_set():
            self._session_down.clear()
            session_stop = threading.Event()
            self._session_stop = session_stop
            self._confirmed_settings = None
            try:
                self._connect_esp()
            except Exception as e:
                self._close_esp()
                if self.shutdown_event.is_set():
                    break
                self.logger.error(f"ESP UDP handshake failed: {e}. Retrying in {RECONNECT_DELAY:.1f}s",
                                  extra={"category": log_helpers.ERR})
                self.shutdown_event.wait(RECONNECT_DELAY)
                continue

            session_sock = self.sock
            self.gui_log(f"Bridge is now ACTIVE (ULL-RUDP Port {DATA_PORT} <-> {self.esp_host}).")
            if self._tx_thread_ref is None or not self._tx_thread_ref.is_alive():
                t_tx = threading.Thread(target=self.tx_thread, args=(self.parser,), name="TxThread", daemon=True)
                self._tx_thread_ref = t_tx
                t_tx.start()

            rx = threading.Thread(
                target=self.rx_thread,
                args=(session_sock, session_stop),
                name="RxThread",
                daemon=True
            )
            hb = threading.Thread(
                target=self.heartbeat_thread,
                args=(session_sock, session_stop),
                name="HeartbeatThread",
                daemon=True
            )
            self._rx_thread_ref = rx
            self._hb_thread_ref = hb
            rx.start()
            hb.start()

            # Fetch detailed diagnostic status once in background without blocking UDP stream
            if not self._initial_status_fetched:
                self._initial_status_fetched = True
                threading.Thread(target=self._fetch_boot_status_async, daemon=True).start()

            while not self.shutdown_event.is_set() and not self._session_down.is_set() and not session_stop.is_set():
                self._session_down.wait(0.25)

            session_stop.set()
            self._close_esp()
            rx.join(timeout=0.5)
            hb.join(timeout=0.5)
            if not self.shutdown_event.is_set():
                self.logger.warning(f"UDP session to ESP interrupted. Re-synchronizing in {RECONNECT_DELAY:.1f}s",
                                    extra={"category": log_helpers.WARN})
                self.shutdown_event.wait(RECONNECT_DELAY)

    def _fetch_boot_status_async(self):
        """Fetch the human-readable +STATUS report over TCP Port 24 once after startup."""
        try:
            status = self.get_status()
            if status and (status.startswith('+STATUS') or status.startswith('+QUERY')):
                report, cfg = format_esp_status_report(status, app_version=BRIDGE_VERSION, default_ip=self.esp_host)
                self.logger.info(report, extra={"category": log_helpers.SYS})
                if self.on_esp_status:
                    try:
                        self.on_esp_status(cfg)
                    except Exception:
                        pass
        except Exception:
            pass

    def _open_serial(self):
        """Open the serial port with immediate-return COMMTIMEOUTS and set DTR/RTS."""
        with self._serial_lock:
            self.ser = serial.Serial(self.serial_port, timeout=0.25)
            self.ser.dtr = True
            self.ser.rts = True
            configure_port_timeouts(self.ser._port_handle, 250)

    def _create_parser(self):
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
                if not res and ctypes.GetLastError() == 997:
                    _kernel32.WaitForSingleObject(ov.hEvent, 1000)
                    _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(ret), False)
                return bytes(output_buf)[:ret.value]
            finally:
                if ov.hEvent:
                    _kernel32.CloseHandle(ov.hEvent)

        self.logger.info("Setting up com0com IOCTLs", extra={"category": log_helpers.SYS})
        initial_state = send_ioctl(b'\xffc0c\x00\x02\x07\x00\x03')
        parser.parse_and_forward(initial_state, suppress_setting_send=True, forward_data=False)

    # =========================================================================
    # ULL-RUDP Session Handshake & Packet Framing
    # =========================================================================

    def _reset_ull_state(self):
        """Reset ULL-RUDP sequence counters, sliding window, and reorder buffers."""
        with self._udp_lock:
            self._tx_next_seq = 1
            self._rx_expected_seq = 1
            self._tx_window.clear()
            self._rx_reorder_buf.clear()
            self._last_sent_data_seq = None
            self._last_sent_data_payload = b""
            self._ping_send_times.clear()
            self._uart_ack_event.set()

    @staticmethod
    def _pack_uart_cfg(settings: dict) -> bytes:
        baud = int(settings.get('baudrate', 9600))
        bits = int(settings.get('bytesize', 8))
        parity = str(settings.get('parity', 'N')).upper()[0].encode('ascii')[0]
        stops = int(settings.get('stopbits', 1))
        return UART_CFG_STRUCT.pack(baud, bits, parity, stops)

    def _connect_esp(self):
        """Establish the ULL-RUDP session via PKT_SYN -> PKT_SYN_ACK with initial UART config."""
        if self.auto_discover:
            try:
                bridges = discover_esp(timeout=0.45)
                if bridges:
                    found_ip = bridges[0].get('ip')
                    if found_ip:
                        if found_ip != self.esp_host:
                            self.logger.info(f"Auto-discovered ESP at {found_ip} (updating from {self.esp_host})",
                                             extra={"category": log_helpers.SYS})
                            self.esp_host = found_ip
                        if self.on_esp_discovered:
                            try:
                                self.on_esp_discovered(found_ip)
                            except Exception:
                                pass
            except Exception as e:
                self.logger.debug(f"Auto-discovery probe error: {e}")

        self._target_addr = (self.esp_host, DATA_PORT)
        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        configure_low_latency_udp_socket(udp_sock)
        udp_sock.bind(('', 0))
        self.sock = udp_sock

        self._reset_ull_state()
        cfg_payload = self._pack_uart_cfg(self.parser.current_settings)
        syn_pkt = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_SYN, 0, 0, 0, FLAG_NONE) + cfg_payload

        # Perform fast PKT_SYN -> PKT_SYN_ACK handshake (up to 10 attempts x 150ms)
        t0 = time.perf_counter()
        handshake_ok = False
        for attempt in range(10):
            if self.shutdown_event.is_set():
                raise ConnectionError("Shutdown requested during handshake")
            udp_sock.sendto(syn_pkt, self._target_addr)
            udp_sock.settimeout(0.15)
            try:
                data, addr = udp_sock.recvfrom(1024)
                if len(data) >= ULL_HEADER_STRUCT.size:
                    magic, pkt_type, seq, ack, prev_len, flags = ULL_HEADER_STRUCT.unpack_from(data, 0)
                    if magic == ULL_MAGIC and pkt_type == PKT_SYN_ACK:
                        handshake_ok = True
                        break
            except (socket.timeout, TimeoutError):
                continue

        if not handshake_ok:
            raise TimeoutError(f"No ULL-RUDP SYN_ACK from ESP at {self.esp_host}:{DATA_PORT}")

        handshake_ms = (time.perf_counter() - t0) * 1000.0
        self._confirmed_settings = dict(self.parser.current_settings)
        s = self._confirmed_settings
        self.logger.info(
            f"ULL-RUDP session established in {handshake_ms:.2f} ms "
            f"(UART: {s['baudrate']},{s['bytesize']},{s['parity']},{int(s['stopbits'])})",
            extra={"category": log_helpers.PORT_CFG}
        )

        udp_sock.settimeout(0.25)
        now = time.time()
        self._last_alive_time = now
        self._last_traffic_time = now
        self._connected.set()

    def is_connected(self):
        return self._connected.is_set()

    # =========================================================================
    # ULL-RUDP Packet Transmission & ARQ Helpers
    # =========================================================================

    def _current_ack_seq(self) -> int:
        return (self._rx_expected_seq - 1) & 0xFFFF

    def _send_raw_ull_packet(self, pkt_type: int, seq: int = 0, flags: int = FLAG_NONE,
                             prev_data: bytes = b"", payload: bytes = b""):
        """Assemble and transmit a single ULL-RUDP datagram."""
        sock = self.sock
        if sock is None:
            return False
        ack = self._current_ack_seq()
        prev_len = len(prev_data)
        hdr = ULL_HEADER_STRUCT.pack(ULL_MAGIC, pkt_type, seq & 0xFFFF, ack, prev_len, flags)
        pkt = hdr + prev_data + payload if (prev_data or payload) else hdr
        sock.sendto(pkt, self._target_addr)
        self.tx_packets_total += 1
        return True

    def _queue_and_send_sequenced(self, pkt_type: int, payload: bytes):
        """Assign the next 16-bit sequence number, attach N-1 redundancy if eligible,
        record in the Fast-ARQ sliding window, and transmit immediately.
        """
        with self._udp_lock:
            seq = self._tx_next_seq
            self._tx_next_seq = (seq + 1) & 0xFFFF

            # Attach N-1 redundancy if this is PKT_DATA and packet (seq - 1) was PKT_DATA <= 128B
            prev_seq = (seq - 1) & 0xFFFF
            prev_data = b""
            if (pkt_type == PKT_DATA
                    and self._last_sent_data_seq == prev_seq
                    and prev_seq in self._tx_window
                    and 0 < len(self._last_sent_data_payload) <= MAX_REDUNDANT_LEN):
                prev_data = self._last_sent_data_payload

            now_perf = time.perf_counter()
            now_wall = time.time()

            # Evict oldest entry if window exceeds safety cap
            if len(self._tx_window) >= TX_WINDOW_MAX:
                oldest_k = next(iter(self._tx_window))
                del self._tx_window[oldest_k]

            self._tx_window[seq] = {
                'pkt_type': pkt_type,
                'seq': seq,
                'payload': payload,
                'prev_data': prev_data,
                'sent_time': now_perf,
                'first_sent_perf': now_perf,
                'first_sent': now_wall,
                'retries': 0,
            }

            if pkt_type == PKT_DATA and len(payload) <= MAX_REDUNDANT_LEN:
                self._last_sent_data_seq = seq
                self._last_sent_data_payload = payload
            else:
                self._last_sent_data_seq = None
                self._last_sent_data_payload = b""

            self._last_traffic_time = now_wall
            self._send_raw_ull_packet(pkt_type, seq=seq, flags=FLAG_NONE,
                                      prev_data=prev_data, payload=payload)
            t_after_send = time.perf_counter()
            ser_to_udp_ms = (
                (t_after_send - self._last_ser_rx_perf) * 1000.0
                if self._last_ser_rx_perf > 0.0 else 0.0
            )
            self._record_timeline(
                'UDP_TX',
                t_perf=t_after_send,
                pkt_type=pkt_type,
                seq=seq,
                nbytes=len(payload),
                prev_len=len(prev_data),
                ser_to_udp_ms=ser_to_udp_ms,
            )

    def _update_rtt_sample(self, rtt_ms: float):
        """Update moving average and max RTT metrics from an ACK or PONG measurement."""
        if rtt_ms <= 0.0 or rtt_ms > 2000.0:
            return
        self.last_rtt_ms = rtt_ms
        if self.avg_rtt_ms == 0.0:
            self.avg_rtt_ms = rtt_ms
        else:
            self.avg_rtt_ms = (0.85 * self.avg_rtt_ms) + (0.15 * rtt_ms)
        if rtt_ms > self.max_rtt_ms:
            self.max_rtt_ms = rtt_ms
        if self.on_telemetry:
            try:
                self.on_telemetry(self.get_telemetry())
            except Exception:
                pass

    def _process_incoming_ack(self, peer_ack: int, flags: int):
        """Remove acknowledged packets from the TX sliding window and handle FLAG_NACK."""
        now_perf = time.perf_counter()
        rtt_sample = None

        with self._udp_lock:
            if self._tx_window:
                acked_keys = [
                    k for k in self._tx_window
                    if seq_diff(k, peer_ack) <= 0
                ]
                for k in acked_keys:
                    entry = self._tx_window.pop(k)
                    total_ack_ms = (now_perf - entry.get('first_sent_perf', entry['sent_time'])) * 1000.0
                    last_try_ms = (now_perf - entry['sent_time']) * 1000.0
                    self._record_timeline(
                        'UDP_ACKED',
                        t_perf=now_perf,
                        seq=k,
                        total_ack_ms=total_ack_ms,
                        last_try_ms=last_try_ms,
                        pc_retries=entry['retries'],
                        dup_ack=bool(flags & FLAG_DUP_ACK),
                        nack=bool(flags & FLAG_NACK),
                    )
                    # Measure RTT only on packets that were not retransmitted (Karn's algorithm)
                    if entry['retries'] == 0 and k == peer_ack:
                        rtt_sample = last_try_ms

            # Tier-2 NACK Fast Retransmit: immediately resend (peer_ack + 1)
            if flags & FLAG_NACK:
                missing_seq = (peer_ack + 1) & 0xFFFF
                entry = self._tx_window.get(missing_seq)
                if entry and (now_perf - entry['sent_time']) >= NACK_MIN_INTERVAL_S:
                    entry['retries'] += 1
                    entry['sent_time'] = now_perf
                    self.arq_retries += 1
                    retry_flags = (entry['retries'] & 0x07) << 4
                    self._send_raw_ull_packet(
                        entry['pkt_type'],
                        seq=entry['seq'],
                        flags=retry_flags,
                        prev_data=entry['prev_data'],
                        payload=entry['payload'],
                    )
                    age_ms = (now_perf - entry.get('first_sent_perf', now_perf)) * 1000.0
                    self._record_timeline(
                        'UDP_RETRY',
                        t_perf=now_perf,
                        seq=entry['seq'],
                        retry=entry['retries'],
                        reason='NACK',
                        age_ms=age_ms,
                    )

        if rtt_sample is not None:
            self._update_rtt_sample(rtt_sample)

    # =========================================================================
    # UART Configuration Synchronization (In-Sequence UDP)
    # =========================================================================

    def apply_uart_config(self, settings, changed_fields=None):
        """Queue an atomic in-sequence PKT_UART_SET packet over UDP Port 23."""
        if not self._connected.is_set():
            return

        baud = int(settings['baudrate'])
        bits = int(settings['bytesize'])
        parity = str(settings['parity']).upper()
        stops = int(settings['stopbits'])

        if not (ESP_BAUD_MIN <= baud <= ESP_BAUD_MAX and bits in ESP_BYTESIZES
                and parity in ESP_PARITIES and stops in ESP_STOPBITS):
            self.logger.warning(f"Unsupported UART config {baud},{bits},{parity},{stops}",
                                extra={"category": log_helpers.WARN})
            return

        if self._confirmed_settings is not None:
            if (self._confirmed_settings.get('baudrate') == baud and
                self._confirmed_settings.get('bytesize') == bits and
                self._confirmed_settings.get('parity') == parity and
                self._confirmed_settings.get('stopbits') == stops):
                return

        try:
            cfg_payload = self._pack_uart_cfg(settings)
            self._queue_and_send_sequenced(PKT_UART_SET, cfg_payload)
            self._confirmed_settings = dict(settings)
            self.logger.info(f"UART config synced via ULL-RUDP: {baud},{bits},{parity},{stops}",
                             extra={"category": log_helpers.PORT_CFG})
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

    # =========================================================================
    # Out-of-Band Admin & Wi-Fi Helpers (TCP Port 24)
    # =========================================================================

    def get_status(self):
        """Query the raw +STATUS line from ESP TCP Port 24."""
        try:
            reply = self.send_control_command('QUERY', expect_prefix=('+STATUS', '+QUERY'), timeout=2.5)
            return reply
        except Exception:
            return None

    def send_control_command(self, command, expect_prefix=None, timeout=2.5):
        """Execute an out-of-band ASCII control command over TCP Port 24."""
        with self._ctrl_lock:
            now = time.time()
            self._last_alive_time = now
            reply = send_esp_control_command(self.esp_host, command, timeout=timeout)
            now = time.time()
            self._last_alive_time = now
            if expect_prefix:
                prefixes = (
                    tuple(str(p).upper() for p in expect_prefix)
                    if isinstance(expect_prefix, (tuple, list))
                    else (str(expect_prefix).upper(),)
                )
                if not reply.upper().startswith(prefixes) and not reply.upper().startswith('ERR'):
                    raise RuntimeError(f"Unexpected response to '{command}': {reply}")
            return reply

    def scan_networks(self, timeout=8.0):
        """Scan 2.4GHz Wi-Fi networks via TCP Port 24 while pausing dead-link timer."""
        with self._ctrl_lock:
            self._last_alive_time = time.time()
            nets = scan_esp_networks(self.esp_host, timeout=timeout)
            self._last_alive_time = time.time()
            return nets

    def restart_esp(self):
        """Ask the ESP to reboot; the supervisor will re-establish UDP automatically."""
        try:
            return self.send_control_command('RESTART', expect_prefix='OK RESTARTING', timeout=2.5)
        except Exception as e:
            self.logger.error(f"Restart request failed: {e}", extra={"category": log_helpers.ERR})
            return None

    # =========================================================================
    # Real-Time Data Path (COM <-> ULL-RUDP Port 23)
    # =========================================================================

    def send_data(self, payload: bytes):
        """Send raw serial bytes to the ESP via ULL-RUDP. Returns True on success."""
        if self.sock is None or not self._connected.is_set():
            now = time.time()
            if now - self._last_drop_log > 5.0:
                self._last_drop_log = now
                self.logger.warning("ESP not connected; dropping serial data",
                                    extra={"category": log_helpers.WARN})
            return False
        try:
            # Segment into <= MAX_UDP_PAYLOAD (256B) chunks for optimal 802.11 airtime & reorder caching
            n = len(payload)
            for offset in range(0, n, MAX_UDP_PAYLOAD):
                chunk = payload[offset:offset + MAX_UDP_PAYLOAD]
                self._queue_and_send_sequenced(PKT_DATA, chunk)

            if self.logger.isEnabledFor(logging.DEBUG):
                preview = format_hex_snippet(payload)
                self.logger.debug(f"{len(payload)} B: {preview}",
                                  extra={"category": log_helpers.COM2ESP, "raw_bytes": payload})
            return True
        except Exception as e:
            if not self.shutdown_event.is_set():
                self.logger.error(f"UDP Send Error: {e}", extra={"category": log_helpers.ERR})
            self._session_down.set()
            return False

    # =========================================================================
    # Worker Threads (TX, RX, Fast-ARQ + Heartbeat)
    # =========================================================================

    @staticmethod
    def _safe_serial_read(ser, size):
        """Read from serial port, cleanly absorbing benign Windows/com0com zero-error timeouts."""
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
        """Write bytes to the serial port safely with fast timeout and non-blocking buffer recovery."""
        if not ser or not ser.is_open or not data:
            return False

        try:
            ser.write(data)
            return True
        except (serial.SerialTimeoutException, serial.SerialException) as e:
            now = time.time()
            if not self._ser_tx_stalled or (now - self._last_ser_stall_log) >= 5.0:
                self._last_ser_stall_log = now
                self.logger.warning(f"Serial write stalled ({e}); application may not be reading COM port",
                                    extra={"category": log_helpers.WARN})
            self._ser_tx_stalled = True
            return False
        except Exception as e:
            self.logger.warning(f"Unexpected serial write error: {e}",
                                extra={"category": log_helpers.WARN})
            return False
        finally:
            # Never allow time spent inside local serial I/O to count as a dead UDP link
            self._last_alive_time = time.time()

    def tx_thread(self, parser):
        """Read from serial port, parse in-band events, forward clean bytes to ESP via ULL-RUDP."""
        self.logger.info("TX thread started (Priority: HIGHEST)", extra={"category": log_helpers.SYS})
        set_thread_high_priority()

        while not self.shutdown_event.is_set():
            try:
                ser = self.ser
                if not ser or not ser.is_open:
                    break

                waiting = ser.in_waiting
                data = self._safe_serial_read(ser, waiting if waiting > 0 else 1)
                if not data:
                    continue

                if self._ser_tx_stalled:
                    self._clear_serial_tx_stall()

                t_ser_rx = time.perf_counter()
                self._last_ser_rx_perf = t_ser_rx
                self._last_traffic_time = time.time()

                # Drain any immediate trailing bytes from kernel buffer without waiting
                try:
                    more = ser.in_waiting
                    if more > 0:
                        data += self._safe_serial_read(ser, more)
                except Exception:
                    pass

                self._record_timeline('SER_RX', t_perf=t_ser_rx, nbytes=len(data))

                if self.use_com0com and parser:
                    parser.parse_and_forward(data)
                else:
                    self.send_data(data)
            except serial.SerialException as e:
                if self.shutdown_event.is_set():
                    break
                err_str = str(e)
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

    def _deliver_rx_bytes(self, chunk: bytes):
        """Deliver ordered UART bytes from ESP to the local COM port immediately and log traffic."""
        if not chunk:
            return
        if self.logger.isEnabledFor(logging.DEBUG):
            preview = format_hex_snippet(chunk)
            self.logger.debug(f"{len(chunk)} B: {preview}",
                              extra={"category": log_helpers.ESP2COM, "raw_bytes": chunk})
        ser = self.ser
        if ser and ser.is_open:
            t_w0 = time.perf_counter()
            self._safe_serial_write(ser, chunk)
            t_w1 = time.perf_counter()
            self._record_timeline('SER_TX', t_perf=t_w1, nbytes=len(chunk), write_ms=(t_w1 - t_w0) * 1000.0)

    def _drain_rx_reorder_buf(self, out_buf: bytearray):
        """Drain any contiguous out-of-order packets from _rx_reorder_buf into out_buf."""
        while self._rx_expected_seq in self._rx_reorder_buf:
            payload = self._rx_reorder_buf.pop(self._rx_expected_seq)
            out_buf.extend(payload)
            self._rx_expected_seq = (self._rx_expected_seq + 1) & 0xFFFF

    def rx_thread(self, session_sock=None, session_stop=None):
        """Receive ULL-RUDP datagrams from ESP Port 23, process ACKs/PONGs, and deliver ordered UART bytes."""
        self.logger.info("RX thread started (Priority: HIGHEST)", extra={"category": log_helpers.SYS})
        set_thread_high_priority()
        sock = session_sock or self.sock
        stop_ev = session_stop or self._session_stop
        hdr_size = ULL_HEADER_STRUCT.size

        while (not self.shutdown_event.is_set()
               and not self._session_down.is_set()
               and not stop_ev.is_set()
               and self.sock is sock
               and sock is not None):
            try:
                datagram, addr = sock.recvfrom(2048)
                if len(datagram) < hdr_size:
                    continue

                magic, pkt_type, seq, ack, prev_len, flags = ULL_HEADER_STRUCT.unpack_from(datagram, 0)
                if magic != ULL_MAGIC:
                    continue

                now = time.time()
                self._last_alive_time = now
                self._last_traffic_time = now
                self.rx_packets_total += 1

                # 1. Process cumulative ACK & NACK flags on all incoming packets
                self._process_incoming_ack(ack, flags)

                body_len = len(datagram) - hdr_size
                if prev_len > body_len:
                    continue

                # 2. Handle PKT_ACK / PKT_UART_ACK
                if pkt_type in (PKT_ACK, PKT_UART_ACK, PKT_SYN_ACK):
                    if pkt_type == PKT_UART_ACK:
                        self._uart_ack_event.set()
                    self._record_timeline(
                        'UDP_RX_ACK',
                        pkt_type=pkt_type,
                        ack=ack,
                        dup_ack=bool(flags & FLAG_DUP_ACK),
                        nack=bool(flags & FLAG_NACK),
                    )
                    continue

                # 3. Handle PKT_PONG (Keep-alive RTT measurement)
                if pkt_type == PKT_PONG:
                    if body_len >= PING_PAYLOAD_STRUCT.size:
                        (token,) = PING_PAYLOAD_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                        t0 = self._ping_send_times.pop(token, None)
                        if t0 is not None:
                            rtt_ms = (time.perf_counter() - t0) * 1000.0
                            self._record_timeline('UDP_RX_PONG', token=token, rtt_ms=rtt_ms, ack=ack)
                            self._update_rtt_sample(rtt_ms)
                            if rtt_ms >= RTT_SPIKE_LOG_MS:
                                self.logger.warning(f"Wi-Fi latency spike: UDP keep-alive RTT {rtt_ms:.1f} ms",
                                                    extra={"category": log_helpers.WARN})
                    continue

                # 4. Handle PKT_DATA (Sequenced UART bytes from ESP)
                if pkt_type == PKT_DATA:
                    cur_offset = hdr_size + prev_len
                    cur_data = datagram[cur_offset:]
                    diff = seq_diff(seq, self._rx_expected_seq)
                    esp_retries = (flags >> 4) & 0x07
                    esp_fast_uart = bool(flags & FLAG_FAST_UART)
                    self._record_timeline(
                        'UDP_RX_DATA',
                        seq=seq,
                        ack=ack,
                        nbytes=len(cur_data),
                        prev_len=prev_len,
                        esp_retries=esp_retries,
                        esp_fast_uart=esp_fast_uart,
                        diff=diff,
                    )

                    if diff < 0:
                        # Duplicate packet already delivered -> send immediate ACK with FLAG_DUP_ACK
                        with self._udp_lock:
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_DUP_ACK)
                    elif diff == 0:
                        # Exact expected sequence number!
                        to_deliver = bytearray(cur_data)
                        self._rx_expected_seq = (self._rx_expected_seq + 1) & 0xFFFF
                        self._drain_rx_reorder_buf(to_deliver)
                        with self._udp_lock:
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_NONE)
                        self._deliver_rx_bytes(bytes(to_deliver))
                    elif diff == 1 and prev_len > 0:
                        # Tier-1 N-1 Redundancy Hit: (rx_expected_seq) was lost, recover in 0ms!
                        prev_data = datagram[hdr_size:cur_offset]
                        self.fec_recoveries += 1
                        to_deliver = bytearray(prev_data)
                        to_deliver.extend(cur_data)
                        self._rx_expected_seq = (self._rx_expected_seq + 2) & 0xFFFF
                        self._drain_rx_reorder_buf(to_deliver)
                        with self._udp_lock:
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_NONE)
                        self._deliver_rx_bytes(bytes(to_deliver))
                    else:
                        # Tier-2 Out-of-order gap: cache packet & request immediate FLAG_NACK resend
                        if 1 <= diff <= 16:
                            self._rx_reorder_buf[seq] = cur_data
                        with self._udp_lock:
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_NACK)

            except (socket.timeout, TimeoutError):
                continue
            except ConnectionResetError:
                # Benign ICMP unreachable on Windows UDP socket
                continue
            except Exception as e:
                if (self.shutdown_event.is_set()
                        or self._session_down.is_set()
                        or stop_ev.is_set()
                        or self.sock is not sock):
                    break
                self.logger.error(f"UDP RX error: {e}", extra={"category": log_helpers.ERR})
                break

        stop_ev.set()
        if self.sock is sock:
            self._session_down.set()
        self.logger.info("RX thread exited", extra={"category": log_helpers.SYS})

    def heartbeat_thread(self, session_sock=None, session_stop=None):
        """High-resolution 7ms Fast-ARQ retransmission loop + 100ms UDP keep-alive + 1.0s dead-link monitor."""
        enable_high_resolution_timer()
        set_thread_high_priority()
        sock = session_sock or self.sock
        stop_ev = session_stop or self._session_stop
        self._last_alive_time = time.time()
        last_ping_sent = time.time()
        ping_seq_counter = 1

        while not self.shutdown_event.wait(0.002):
            if (self._session_down.is_set()
                    or self.shutdown_event.is_set()
                    or stop_ev.is_set()
                    or self.sock is not sock):
                break

            now_wall = time.time()
            now_perf = time.perf_counter()

            # Pause dead-link timeout while an out-of-band TCP command (e.g. 8s SCAN_WIFI) holds _ctrl_lock
            if self._ctrl_lock.locked():
                self._last_alive_time = now_wall
                continue

            # 1. Dead-link detection (1.0s with no UDP response from ESP)
            if (now_wall - self._last_alive_time) >= LINK_DEAD_TIMEOUT:
                if not self.shutdown_event.is_set() and not stop_ev.is_set() and self.sock is sock:
                    self.logger.error(
                        f"No UDP response from ESP for {LINK_DEAD_TIMEOUT:.1f}s; triggering fast re-sync",
                        extra={"category": log_helpers.ERR}
                    )
                    self._session_down.set()
                stop_ev.set()
                break

            # 2. Tier-3 Fast-ARQ Retransmissions (7.0 ms RTO)
            with self._udp_lock:
                if self._tx_window:
                    for seq, entry in list(self._tx_window.items()):
                        if (now_perf - entry['sent_time']) >= FAST_ARQ_RTO_S:
                            entry['retries'] += 1
                            entry['sent_time'] = now_perf
                            self.arq_retries += 1
                            retry_flags = (entry['retries'] & 0x07) << 4
                            try:
                                self._send_raw_ull_packet(
                                    entry['pkt_type'],
                                    seq=entry['seq'],
                                    flags=retry_flags,
                                    prev_data=entry['prev_data'],
                                    payload=entry['payload'],
                                )
                                age_ms = (now_perf - entry.get('first_sent_perf', now_perf)) * 1000.0
                                self._record_timeline(
                                    'UDP_RETRY',
                                    t_perf=now_perf,
                                    seq=entry['seq'],
                                    retry=entry['retries'],
                                    reason='RTO_7MS',
                                    age_ms=age_ms,
                                )
                            except Exception:
                                pass

            # 3. 100ms Idle UDP Keep-Alive (PKT_PING)
            idle_time = now_wall - self._last_traffic_time
            since_alive = now_wall - self._last_alive_time
            if (idle_time >= KEEPALIVE_IDLE_S or since_alive >= 0.250) and (now_wall - last_ping_sent >= KEEPALIVE_IDLE_S):
                last_ping_sent = now_wall
                token = ping_seq_counter & 0xFFFFFFFF
                ping_seq_counter += 1
                if len(self._ping_send_times) > 32:
                    self._ping_send_times.clear()
                self._ping_send_times[token] = now_perf
                ping_payload = PING_PAYLOAD_STRUCT.pack(token)
                with self._udp_lock:
                    try:
                        self._send_raw_ull_packet(PKT_PING, seq=0, flags=FLAG_NONE, payload=ping_payload)
                        self._record_timeline('UDP_TX_PING', t_perf=now_perf, token=token)
                    except Exception:
                        pass

    # =========================================================================
    # Cleanup helpers
    # =========================================================================

    def _close_esp(self):
        """Close the UDP socket cleanly."""
        self._connected.clear()
        self._session_stop.set()
        sock = self.sock
        self.sock = None
        if sock:
            try:
                sock.close()
            except Exception:
                pass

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
# Standalone ESP Discovery, Control & OTA Helpers
# =============================================================================
_broadcast_cache = {'time': 0.0, 'targets': ['255.255.255.255', '192.168.4.255']}


def _recv_line_from_sock(sock, buf, timeout):
    """Read a single newline-terminated ASCII line from a TCP control socket."""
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
        configure_low_latency_udp_socket(s)
        s.settimeout(0.25)
        s.bind(('', 0))

        for target in get_broadcast_targets():
            try:
                s.sendto(b"DISCOVER_ESP_BRIDGE\r\n", (target, DISCOVERY_PORT))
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
    """Send a one-shot ASCII command to ESP TCP Port 24."""
    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        # Read the +STATUS / +READY boot banner line
        banner = _recv_line_from_sock(s, buf, timeout)
        if command.strip().upper() in ('QUERY', 'STATUS') and banner.startswith('+STATUS:'):
            return banner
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
    """Ask ESP to scan 2.4GHz Wi-Fi networks via TCP Port 24 and return a list of parsed results."""
    networks = []
    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=4.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        _recv_line_from_sock(s, buf, 4.0)

        s.sendall(b"SCAN_WIFI\r\n")

        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            try:
                line = _recv_line_from_sock(s, buf, remaining)
            except (socket.timeout, TimeoutError):
                break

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
    except Exception as e:
        logger.debug(f"Scan networks error: {e}")
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass

    networks.sort(key=lambda x: x['rssi'], reverse=True)
    seen_ssids = set()
    deduped = []
    for net in networks:
        if net['ssid'] not in seen_ssids:
            seen_ssids.add(net['ssid'])
            deduped.append(net)
    return deduped


def ota_upload_firmware(host, firmware_data, progress_callback=None, timeout=30.0):
    """Upload a raw binary firmware (.bin) to the ESP over TCP Port 24 OTA protocol."""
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

        _recv_line_from_sock(s, buf, 5.0)

        cmd = f"OTA_START {total_size}\r\n"
        s.sendall(cmd.encode('ascii'))

        reply = _recv_line_from_sock(s, buf, 5.0)
        if not reply.startswith("OK OTA_READY"):
            return False, f"ESP rejected OTA start: {reply}"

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

            time.sleep(0.008)

            r, _, _ = select.select([s], [], [], 0)
            if r:
                early_chunk = s.recv(512)
                if early_chunk:
                    buf.extend(early_chunk)
                    early_text = bytes(buf).decode('ascii', errors='replace').strip()
                    if "ERR" in early_text:
                        return False, f"ESP reported error during flash: {early_text}"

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
