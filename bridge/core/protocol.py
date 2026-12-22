"""ULL-RUDP Protocol Constants, Structs, and Arithmetic for Wireless Serial Bridge."""

import struct
import sys
from pathlib import Path

# Centralized configuration imports
try:
    from config import (
        APP_VERSION,
        BRIDGE_VERSION,
        FIRMWARE_VERSION,
        IP_TOS_VOICE,
        SIO_UDP_CONNRESET,
        IOCTL_SERIAL_LSRMST_INSERT,
        MAX_UDP_PAYLOAD,
        MAX_REDUNDANT_LEN,
        TX_WINDOW_MAX,
        TX_WINDOW_HIGH,
        FAST_ARQ_RTO_S,
        ARQ_RTO_MAX_S,
        NACK_MIN_INTERVAL_S,
        KEEPALIVE_IDLE_S,
        LINK_DEAD_TIMEOUT,
        RECONNECT_DELAY,
        RTT_SPIKE_LOG_MS,
    )
except ImportError:
    _root = str(Path(__file__).resolve().parent.parent)
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from config import (
        APP_VERSION,
        BRIDGE_VERSION,
        FIRMWARE_VERSION,
        IP_TOS_VOICE,
        SIO_UDP_CONNRESET,
        IOCTL_SERIAL_LSRMST_INSERT,
        MAX_UDP_PAYLOAD,
        MAX_REDUNDANT_LEN,
        TX_WINDOW_MAX,
        TX_WINDOW_HIGH,
        FAST_ARQ_RTO_S,
        ARQ_RTO_MAX_S,
        NACK_MIN_INTERVAL_S,
        KEEPALIVE_IDLE_S,
        LINK_DEAD_TIMEOUT,
        RECONNECT_DELAY,
        RTT_SPIKE_LOG_MS,
    )

# Application & Network Endpoints
ESP_HOST = '192.168.4.1'
DATA_PORT = 23          # UDP Port 23: ULL-RUDP real-time data, baud sync & heartbeat
CTRL_PORT = 24          # TCP Port 24: Out-of-band admin, Wi-Fi scan & OTA firmware updates
DISCOVERY_PORT = 2424   # UDP Port 2424: Broadcast discovery
COM_PORT = r'\\.\CNG1'

# ULL-RUDP Wire Opcodes & Flags
ULL_MAGIC = 0xA5

PKT_SYN = 0x01
PKT_SYN_ACK = 0x02
PKT_DATA = 0x03
PKT_ACK = 0x04
PKT_PING = 0x05
PKT_PONG = 0x06
PKT_UART_SET = 0x07
PKT_UART_ACK = 0x08
PKT_RST = 0x09

FLAG_NONE = 0x00
FLAG_NACK = 0x01
FLAG_STRICT_MODE = 0x02   # Bit 1: negotiated on PKT_SYN / PKT_SYN_ACK for strict lossless mode
FLAG_STRICT_ABORT = 0x04  # Bit 2: set on PKT_RST when Strict Mode aborts on unrecoverable loss
FLAG_FAST_UART = 0x08     # Bit 3: ESP read UART & queued UDP packet within <=3.5ms of receiving PC packet
FLAG_RETRY_MASK = 0x70    # Bits 4..6: sender retry count (0..7) on PKT_DATA
FLAG_DUP_ACK = 0x80       # Bit 7: ACK triggered by duplicate packet reception

STRICT_ABORT_RX_GAP = 1
STRICT_ABORT_GROSS_DESYNC = 2
STRICT_ABORT_TX_EXPIRE = 3
STRICT_ABORT_UART_OVERRUN = 4
STRICT_ABORT_SERIAL_DROP = 5
STRICT_ABORT_LINK_DEAD = 6

STRICT_ABORT_REASONS = {
    STRICT_ABORT_RX_GAP: "Unrecoverable RX sequence gap (>=350ms)",
    STRICT_ABORT_GROSS_DESYNC: "Gross sequence desynchronization (>40 packets)",
    STRICT_ABORT_TX_EXPIRE: "ESP TX window slot expired (>1.0s unacknowledged)",
    STRICT_ABORT_UART_OVERRUN: "ESP UART0 RX buffer overflow",
    STRICT_ABORT_SERIAL_DROP: "PC serial delivery stalled (>2.0s)",
    STRICT_ABORT_LINK_DEAD: "Wi-Fi link lost / ESP session reset mid-stream",
}

ULL_HEADER_STRUCT = struct.Struct('<BBHHBB')  # magic, pkt_type, seq, ack, prev_len, flags (8 bytes)
UART_CFG_STRUCT = struct.Struct('<IBBB')      # baud(u32), bits(u8), parity_ascii(u8), stops(u8) (7 bytes)
UART_CFG_V2_STRUCT = struct.Struct('<IBBBB')  # baud(u32), bits(u8), parity_ascii(u8), stops(u8), ctl(u8) (8 bytes)
UART_CTL_PURGE_RX = 0x01                      # Bit 0 of ctl: purge ESP UART RX FIFO and in-flight buffers

PING_PAYLOAD_STRUCT = struct.Struct('<I')         # timestamp_us_low32 (4 bytes)
PONG_TELEM_STRUCT = struct.Struct('<IHH')         # token(u32), vcc_now_mv(u16), vcc_min_mv(u16) (8 bytes)
PONG_RF_TELEM_STRUCT = struct.Struct('<IHHbbHHH') # + esp_rssi_dbm(i8), esp_noise_dbm(i8), mac_ackto(u16), mac_coll(u16), mac_txok(u16) (16 bytes)
PONG_HEALTH_TELEM_STRUCT = struct.Struct('<IHHbbHHHHHH')   # + free_heap(u16), min_heap(u16), max_free_block(u16) (22 bytes)
PONG_FULL_TELEM_STRUCT = struct.Struct('<IHHbbHHHHHHH')    # + rx_overruns(u16) (24 bytes)
DUP_ACK_TELEM_STRUCT = struct.Struct('<H')        # esp_dup_delta_0p1ms(u16): 0.1 ms units between original & dup RX on ESP

# ESP-supported UART parameter limits
ESP_BAUD_MIN = 100
ESP_BAUD_MAX = 2000000
ESP_BYTESIZES = (5, 6, 7, 8)
ESP_PARITIES = ('N', 'E', 'O')
ESP_STOPBITS = (1, 2)


def seq_diff(a: int, b: int) -> int:
    """Signed 16-bit sequence number difference (a - b) in range [-32768, 32767]."""
    d = (a - b) & 0xFFFF
    return d - 0x10000 if d >= 0x8000 else d


_ARQ_BACKOFF_MULTS = (1.0, 1.5, 2.0, 3.0, 4.5)


def compute_arq_rto(retries: int) -> float:
    """Compute Fast-ARQ Retransmission TimeOut (RTO) in seconds based on retry count.

    Graded 1.5x progression: 12, 18, 24, 36, 54 ms, capped at ARQ_RTO_MAX_S (80 ms)
    for retries >= 5 (cumulative 224 ms < 250 ms gap-skipper threshold).
    """
    if retries <= 0:
        return min(FAST_ARQ_RTO_S, ARQ_RTO_MAX_S)
    if retries < len(_ARQ_BACKOFF_MULTS):
        return min(round(FAST_ARQ_RTO_S * _ARQ_BACKOFF_MULTS[retries], 6), ARQ_RTO_MAX_S)
    return ARQ_RTO_MAX_S


__all__ = [
    "APP_VERSION",
    "BRIDGE_VERSION",
    "FIRMWARE_VERSION",
    "IP_TOS_VOICE",
    "SIO_UDP_CONNRESET",
    "IOCTL_SERIAL_LSRMST_INSERT",
    "ESP_HOST",
    "DATA_PORT",
    "CTRL_PORT",
    "DISCOVERY_PORT",
    "COM_PORT",
    "RECONNECT_DELAY",
    "ULL_MAGIC",
    "PKT_SYN",
    "PKT_SYN_ACK",
    "PKT_DATA",
    "PKT_ACK",
    "PKT_PING",
    "PKT_PONG",
    "PKT_UART_SET",
    "PKT_UART_ACK",
    "PKT_RST",
    "FLAG_NONE",
    "FLAG_NACK",
    "FLAG_STRICT_MODE",
    "FLAG_STRICT_ABORT",
    "FLAG_FAST_UART",
    "FLAG_RETRY_MASK",
    "FLAG_DUP_ACK",
    "STRICT_ABORT_RX_GAP",
    "STRICT_ABORT_GROSS_DESYNC",
    "STRICT_ABORT_TX_EXPIRE",
    "STRICT_ABORT_UART_OVERRUN",
    "STRICT_ABORT_SERIAL_DROP",
    "STRICT_ABORT_LINK_DEAD",
    "STRICT_ABORT_REASONS",
    "ULL_HEADER_STRUCT",
    "UART_CFG_STRUCT",
    "UART_CFG_V2_STRUCT",
    "UART_CTL_PURGE_RX",
    "PING_PAYLOAD_STRUCT",
    "PONG_TELEM_STRUCT",
    "PONG_RF_TELEM_STRUCT",
    "PONG_HEALTH_TELEM_STRUCT",
    "PONG_FULL_TELEM_STRUCT",
    "DUP_ACK_TELEM_STRUCT",
    "MAX_UDP_PAYLOAD",
    "MAX_REDUNDANT_LEN",
    "TX_WINDOW_MAX",
    "TX_WINDOW_HIGH",
    "FAST_ARQ_RTO_S",
    "ARQ_RTO_MAX_S",
    "NACK_MIN_INTERVAL_S",
    "KEEPALIVE_IDLE_S",
    "LINK_DEAD_TIMEOUT",
    "RTT_SPIKE_LOG_MS",
    "ESP_BAUD_MIN",
    "ESP_BAUD_MAX",
    "ESP_BYTESIZES",
    "ESP_PARITIES",
    "ESP_STOPBITS",
    "seq_diff",
    "compute_arq_rto",
]
