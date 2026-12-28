"""Centralized Configuration and Constants for Wireless UART Bridge.

This module serves as the authoritative single source of truth for all Python-side
timeouts, sliding-window sizes, serial COM parameters, desync thresholds, and OS flags.
"""

import os
import sys


def _load_version() -> str:
    """Read authoritative SemVer string from bundled or workspace VERSION file."""
    candidates = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(os.path.join(meipass, "VERSION"))
        candidates.append(os.path.join(os.path.dirname(sys.executable), "VERSION"))
    bridge_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(os.path.dirname(bridge_dir), "VERSION"))
    candidates.append(os.path.join(bridge_dir, "VERSION"))

    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    ver = f.read().strip()
                if ver:
                    return ver
            except OSError:
                pass
    return "6.5.0"


# ==============================================================================
# 1. Version Identifiers
# ==============================================================================
APP_VERSION: str = _load_version()
BRIDGE_VERSION: str = APP_VERSION
FIRMWARE_VERSION: str = APP_VERSION

# ==============================================================================
# 2. Serial Port, Overlapped Write & Queue Settings
# ==============================================================================
SERIAL_READ_TIMEOUT_MS: int = 250
SERIAL_PORT_TIMEOUT_S: float = SERIAL_READ_TIMEOUT_MS / 1000.0
SERIAL_WRITE_TIMEOUT_MS: int = 500
SERIAL_WRITE_MULTIPLIER_MS: int = 2
SERIAL_WRITE_MAX_TIMEOUT_MS: int = 1000
SERIAL_WRITE_STALE_S: float = 2.0
SERIAL_STALL_LOG_INTERVAL_S: float = 5.0
SERIAL_DELIVERY_QUEUE_MAXSIZE: int = 1024

# ==============================================================================
# 3. ULL-RUDP Payload, Sliding Window & Desync Thresholds
# ==============================================================================
MAX_UDP_PAYLOAD: int = 256
MAX_REDUNDANT_LEN: int = 128
TX_WINDOW_MAX: int = 32
TX_WINDOW_HIGH: int = 8  # Aligned 1:1 with ESP RX_REORDER_SLOTS (8) and 2048B TX ring

# Gap Recovery Timeout: skips missing sequence holes after >= 350ms (zero drop for <350ms fades)
DESYNC_GAP_TIMEOUT_MS: int = 350
DESYNC_GAP_TIMEOUT_S_DEFAULT: float = DESYNC_GAP_TIMEOUT_MS / 1000.0
DESYNC_GAP_MIN_MS: int = 200
DESYNC_GAP_MAX_MS: int = 500
GROSS_DESYNC_DIFF: int = 40

# ==============================================================================
# 4. ULL-RUDP Fast-ARQ, Keep-Alive & Session Timing
# ==============================================================================
FAST_ARQ_RTO_S: float = 0.012         # 12.0 ms initial fast retransmission timeout
ARQ_RTO_MAX_S: float = 0.080          # 80.0 ms cap for graded retransmission backoff (<250ms gap timeout)
NACK_MIN_INTERVAL_S: float = 0.0015   # 1.5 ms debounce between NACK-triggered resends
HEARTBEAT_STEP_S: float = 0.001       # 1.0 ms supervisor & ARQ timer loop step (paired with 1 ms Win32 timer)
KEEPALIVE_IDLE_S: float = 0.100       # 100 ms idle UDP keep-alive ping interval
PING_FORCE_INTERVAL_S: float = 0.250  # 250 ms forced ping interval under 1-way TX load
PING_TELEM_REFRESH_S: float = 1.0     # 1.0 s RF/MAC/VCC/Heap telemetry ping cadence under continuous traffic
LINK_DEAD_TIMEOUT: float = 1.0        # 1.0 s silence declares UDP session dead (< 1.5s ESP timeout)
RECONNECT_DELAY: float = 0.5          # 500 ms backoff after failed handshake or dead-link drop
RTT_SPIKE_LOG_MS: float = 40.0        # Log keep-alive RTT spikes >= 40 ms
ESP_HEAP_WARN_BYTES: int = 12288      # 12 KB free heap warning threshold (headroom for SCAN/OTA)
ESP_HEAP_CRIT_BYTES: int = 8192       # 8 KB free heap critical threshold (OOM reset risk)
ESP_HEAP_RECOVER_BYTES: int = 14336   # 14 KB free heap hysteresis recovery threshold
ESP_HEAP_BLK_WARN_BYTES: int = 6144   # 6 KB max contiguous block warning (4 KB OTA sector headroom)
ESP_HEAP_BLK_CRIT_BYTES: int = 4096   # 4 KB max contiguous block critical (OTA allocation will fail)
ESP_HEAP_BLK_RECOVER_BYTES: int = 7168  # 7 KB max contiguous block hysteresis recovery threshold
SYN_RETRY_INTERVAL_S: float = 0.15    # 150 ms per PKT_SYN handshake attempt
SYN_MAX_RETRIES: int = 10             # Up to 10 SYN attempts (1.5 s total)
UART_SET_RESEND_DELAY_S: float = 0.100
UART_SET_MAX_RESENDS: int = 3
STALL_WATCHDOG_BASE_S: float = 3.0
ESP_UART_TX_BUFFER_BYTES: int = 2048 + 128  # ESP UART_TX_RING_SIZE (2048 B) + 128 B UART0 HW FIFO
PYTHON_SWITCH_INTERVAL_S: float = 0.0005

# ==============================================================================
# 5. Win32 Comm Purge Flags
# ==============================================================================
PURGE_TXABORT: int = 0x0001
PURGE_RXABORT: int = 0x0002
PURGE_TXCLEAR: int = 0x0004
PURGE_RXCLEAR: int = 0x0008
PURGE_ALL: int = PURGE_TXABORT | PURGE_RXABORT | PURGE_TXCLEAR | PURGE_RXCLEAR  # 0x000F

# ==============================================================================
# 6. Socket & Driver IOCTL Constants
# ==============================================================================
IP_TOS_BEST_EFFORT: int = 0x00  # 802.11e AC_BE (matches ESP activeUdpTos=0x00; avoids AC_VO cwMax=7 congestion bug)
IP_TOS_VOICE: int = 0xB8        # Legacy constant retained for backwards imports (unused on UDP data socket)
SIO_UDP_CONNRESET: int = 0x9800000C
IOCTL_SERIAL_LSRMST_INSERT: int = 0x1B007C

# ==============================================================================
# 7. Low-Latency Wi-Fi Optimization Keys (shared between main_gui & settings)
# ==============================================================================
LOW_LATENCY_WIFI_OPTIONS = (
    ("wlan_autoconfig_lock", "Lock WLAN AutoConfig background roaming scans (autoconfig=no)", "scans"),
    ("wifi_direct", "Disable Microsoft Wi-Fi Direct virtual adapters (P2P scans)", "scans"),
    ("bg_services", "Stop Geolocation (lfsvc), Connect Now (wcncsvc), Intel ZeroConfig & SSDP (SSDPSRV) services", "scans"),
    ("packet_coalescing", "Disable Packet Coalescing & Receive Segment Coalescing (RSC)", "driver"),
    ("throughput_booster", "Disable Throughput Booster / Frame Aggregation", "driver"),
    ("mimo_power_save", "Disable MIMO Power Save (No SMPS)", "driver"),
    ("roaming_aggressiveness", "Set Roaming Aggressiveness to Lowest", "driver"),
    ("channel_width_20mhz", "Lock 2.4 GHz Channel Width to 20 MHz (stop 20/40 OBSS scans)", "driver"),
    ("lock_24ghz_band", "Lock Dual-Band adapter to 2.4 GHz mode (WirelessMode / Band)", "driver"),
    ("vendor_driver_reg", "Apply vendor uCode anti-sleep & anti-scan registry flags", "driver"),
    ("power_plan_aspm", "Max Wireless Power Plan, PCIe ASPM Off & block device sleep", "os"),
    ("network_throttling", "Disable NDIS Multimedia Network Throttling (MMCSS)", "os"),
    ("os_network_chatter", "Silence OS chatter (NCSI probing, IPv6/LLTD/Responder & NetBIOS)", "os"),
)

__all__ = [
    # Versions
    "APP_VERSION",
    "BRIDGE_VERSION",
    "FIRMWARE_VERSION",
    # Serial & queue
    "SERIAL_READ_TIMEOUT_MS",
    "SERIAL_PORT_TIMEOUT_S",
    "SERIAL_WRITE_TIMEOUT_MS",
    "SERIAL_WRITE_MULTIPLIER_MS",
    "SERIAL_WRITE_MAX_TIMEOUT_MS",
    "SERIAL_WRITE_STALE_S",
    "SERIAL_STALL_LOG_INTERVAL_S",
    "SERIAL_DELIVERY_QUEUE_MAXSIZE",
    # Window & desync
    "MAX_UDP_PAYLOAD",
    "MAX_REDUNDANT_LEN",
    "TX_WINDOW_MAX",
    "TX_WINDOW_HIGH",
    "DESYNC_GAP_TIMEOUT_MS",
    "DESYNC_GAP_TIMEOUT_S_DEFAULT",
    "DESYNC_GAP_MIN_MS",
    "DESYNC_GAP_MAX_MS",
    "GROSS_DESYNC_DIFF",
    # Protocol timing
    "FAST_ARQ_RTO_S",
    "ARQ_RTO_MAX_S",
    "NACK_MIN_INTERVAL_S",
    "HEARTBEAT_STEP_S",
    "KEEPALIVE_IDLE_S",
    "PING_FORCE_INTERVAL_S",
    "PING_TELEM_REFRESH_S",
    "LINK_DEAD_TIMEOUT",
    "RECONNECT_DELAY",
    "RTT_SPIKE_LOG_MS",
    "ESP_HEAP_WARN_BYTES",
    "ESP_HEAP_CRIT_BYTES",
    "ESP_HEAP_RECOVER_BYTES",
    "ESP_HEAP_BLK_WARN_BYTES",
    "ESP_HEAP_BLK_CRIT_BYTES",
    "ESP_HEAP_BLK_RECOVER_BYTES",
    "SYN_RETRY_INTERVAL_S",
    "SYN_MAX_RETRIES",
    "UART_SET_RESEND_DELAY_S",
    "UART_SET_MAX_RESENDS",
    "STALL_WATCHDOG_BASE_S",
    "ESP_UART_TX_BUFFER_BYTES",
    "PYTHON_SWITCH_INTERVAL_S",
    # Win32 purge flags
    "PURGE_TXABORT",
    "PURGE_RXABORT",
    "PURGE_TXCLEAR",
    "PURGE_RXCLEAR",
    "PURGE_ALL",
    # Socket & IOCTL
    "IP_TOS_BEST_EFFORT",
    "IP_TOS_VOICE",
    "SIO_UDP_CONNRESET",
    "IOCTL_SERIAL_LSRMST_INSERT",
    # Low-Latency Wi-Fi option keys
    "LOW_LATENCY_WIFI_OPTIONS",
]
