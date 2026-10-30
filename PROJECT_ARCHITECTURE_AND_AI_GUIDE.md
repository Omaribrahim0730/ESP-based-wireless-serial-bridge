# Wireless UART Bridge v5.0 (ULL-RUDP Edition) — System Architecture & AI Developer Guide

## 1. Mission Statement & Core Priorities

This project is a high-performance **Wireless Serial/UART Bridge** designed specifically for **real-time automotive ECU tuning and diagnostics** (e.g., LPG/CNG gas ECU systems, standalone engine management, K-Line/OBD, and micro-controller serial communications).

### System Priorities (Ranked)
1. **Ultra-Low & Consistent Latency (< 20 ms Average, < 50 ms Worst-Case over 10+ Minutes):**
   Automotive tuning software relies on strict request-response packet timeouts (often 50 ms to 200 ms). Version 5 replaces TCP on the real-time serial tunnel with a custom **Ultra-Low-Latency Reliable UDP (`ULL-RUDP`)** protocol on **UDP Port 23**, completely eliminating TCP's 300 ms minimum Retransmission Timeout (`RTO_MIN`) and Head-of-Line blocking.
2. **100% Binary Stream Transparency & In-Order Delivery:**
   ECU firmware flashes and tuning map reads contain arbitrary raw binary payloads (including `0x00`, `0xFF`, escape codes, and high-entropy hex dumps). `ULL-RUDP` frames packets using an 8-byte out-of-band header with 16-bit sequence numbers, guaranteeing 100% binary transparency, zero duplicate bytes, and strict ordering.
3. **Three-Tier Packet Loss Recovery (0 ms to 15 ms vs TCP's 300 ms):**
   - **Tier 1 (Piggybacked `N-1` Redundancy):** Every `PKT_DATA` packet automatically carries a redundant copy of the previous packet (`seq - 1`, up to 128 B) if unacknowledged, recovering single dropped Wi-Fi frames in **0 ms**.
   - **Tier 2 (`FLAG_NACK` Selective Gap Detection):** Out-of-order packets are cached in a 4-slot reorder buffer and trigger an immediate `FLAG_NACK` response, recovering gaps in **~2–4 ms**.
   - **Tier 3 (7.0 ms Fast-ARQ Timer):** Unacknowledged packets in the sliding window are automatically retransmitted every **7.0 ms** (over 40x faster than TCP's 300 ms RTO).
4. **Resilience & Autonomous Auto-Recovery:**
   The bridge detects dead links within **1.0 second** (`LINK_DEAD_TIMEOUT = 1.0`) and re-synchronizes the UDP session via `PKT_SYN` / `PKT_SYN_ACK` in `< 5 ms` without closing the virtual COM port or interrupting the tuning software.

---

## 2. High-Level Architecture (Version 5.0 Hybrid UDP + TCP)

```
+-----------------------------------------------------------------------------------+
| WINDOWS HOST (Laptop / Tuning PC)                                                 |
|                                                                                   |
|  +----------------------------------+                                             |
|  | Automotive ECU Tuning Software   |                                             |
|  | (TunerStudio, Gas ECU Tool, etc.)|                                             |
|  +-----------------+----------------+                                             |
|                    | (Opens Virtual COM Port, e.g. COM10)                         |
|                    v                                                              |
|  +-----------------+----------------+                                             |
|  | com0com Virtual Null-Modem Driver|                                             |
|  | (CNCB0 <===============> CNCA0)  |  (Emulates baud/parity changes in-band)     |
|  +-----------------+----------------+                                             |
|                    | (Opens CNCA0 / CNG1 with in-band escape mode enabled)        |
|                    v                                                              |
|  +-----------------+-----------------------------------------------------------+  |
|  | PYTHON BRIDGE APPLICATION v5.0 (main_gui.py + bridge_engine.py)             |  |
|  |  - InBandParser: extracts dynamic baud/parity/stop bit events               |  |
|  |  - TX Thread: reads CNG1 -> segments & queues ULL-RUDP packets to Port 23   |  |
|  |  - RX Thread: receives ULL-RUDP Port 23 -> N-1 FEC / Reorder -> CNG1        |  |
|  |  - Heartbeat & Fast-ARQ Thread: 7ms retry timer + 100ms UDP PKT_PING        |  |
|  |  - WMM Voice QoS: IP_TOS = 0xB8 (AC_VO) + SIO_UDP_CONNRESET disabled        |  |
|  |  - Dual-Pane GUI + Live UDP Telemetry Bar (RTT, Avg, Max, FEC, Fast-ARQ)    |  |
|  +--------+---------------------------------------+----------------------------+  |
+-----------|---------------------------------------|-------------------------------+
            | UDP Port 23 (ULL-RUDP Real-Time)      | TCP Port 24 (Out-of-Band Admin)
            | Data + PKT_UART_SET + PKT_PING/PONG   | QUERY, SCAN_WIFI, EEPROM & OTA
            v                                       v
+-----------------------------------------------------------------------------------+
| ESP-01S MODULE (ESP8266 @ 160 MHz - Firmware: esp_serial_bridge_v5 / main.cpp)    |
|                                                                                   |
|  - LwIP Stack: High-Capacity Pool (-D PIO_FRAMEWORK_ARDUINO_LWIP2_HIGHER_BANDWIDTH) |
|  - WiFi SoftAP: "ESP-01S_Bridge", Channel 11 (802.11n, Max Power 20.5 dBm)       |
|  - Station Fallback: Autonomous 20s watchdog restores SoftAP if router lost       |
|  - DHCP Gateway: 0.0.0.0 & Loopback DNS: 127.0.0.1 (silences Windows probes)      |
|  - ULL-RUDP Engine (UDP Port 23): WMM Voice TOS 0xB8, 7ms ARQ, N-1 Redundancy     |
|  - Cut-Through Coalescing: 0us wait at <=38400 baud, <=350us at >38400 baud       |
|  - Admin & OTA Server (TCP Port 24): QUERY, SCAN_WIFI, SET_*, OTA_START           |
|                                                                                   |
|  Hardware UART0 (GPIO1 TX / GPIO3 RX)                                             |
|  ==================================> To ECU / Level Shifter / Diagnostic Port     |
+-----------------------------------------------------------------------------------+
```

---

## 3. ULL-RUDP Wire Protocol (UDP Port 23)

Every UDP datagram on Port 23 starts with an **8-byte little-endian header** (`struct.Struct('<BBHHBB')`):

| Byte Offset | Field | Type | Description |
| :--- | :--- | :--- | :--- |
| `0` | `magic` | `uint8` | Constant `0xA5` |
| `1` | `pkt_type` | `uint8` | `0x01` `SYN`, `0x02` `SYN_ACK`, `0x03` `DATA`, `0x04` `ACK`, `0x05` `PING`, `0x06` `PONG`, `0x07` `UART_SET`, `0x08` `UART_ACK` |
| `2..3` | `seq` | `uint16 LE` | Sequence number (`1..65535`, wrapping modulo `65536`) |
| `4..5` | `ack` | `uint16 LE` | Cumulative sequence number of last contiguous in-order packet received |
| `6` | `prev_len` | `uint8` | Length (`0..128`) of piggybacked `seq - 1` payload immediately following header |
| `7` | `flags` | `uint8` | `0x01` = `FLAG_NACK` (requests immediate retransmission of `ack + 1`) |
| `8 .. 8+prev_len` | `prev_data` | `bytes` | Redundant payload of packet `seq - 1` (present when `prev_len > 0`) |
| `8+prev_len .. end` | `payload` | `bytes` | Current packet payload (`0..256` bytes) |

---

## 4. Repository & File Manifest

### Windows Python Application (`w:\gas tuning project\bridge software devolopment\exe file - v5 UDP`)
- **`main_gui.py`**: Tkinter user interface (v5.0) with live UDP telemetry bar, dual-pane logs, COM Port & Policy settings, ESP Wi-Fi & PHY settings, Wi-Fi scanner, and wireless OTA flasher.
- **`bridge_engine.py`**: Core ULL-RUDP multi-threaded networking engine (v5.0) with `InBandParser`, `tx_thread`, `rx_thread`, `heartbeat_thread`, UDP discovery, and TCP Port 24 admin/OTA helpers.
- **`port_manager.py`**: Silent `com0com` (`setupc.exe`) virtual port pair manager.
- **`log_helpers.py`**: Category logging formatters and hex snippet generators.
- **`latency_test.py`**: Round-trip latency and 10-minute endurance benchmark tool (`--duration 600`).
- **`wifi_tuning_mode.ps1`**: PowerShell script to disable Windows background Wi-Fi scanning during tuning.
- **`build.bat`**: Copies compiled ESP v5 `firmware.bin` and packages `dist\Wireless serial bridge v5.exe`.

### ESP-01S Firmware Project (`C:\Users\omari\Documents\PlatformIO\Projects\esp_serial_bridge_v5`)
- **`platformio.ini`**: ESP-01S (1MB flash, 160 MHz CPU, 80 MHz flash, `-D PIO_FRAMEWORK_ARDUINO_LWIP2_HIGHER_BANDWIDTH`).
- **`src/main.cpp`**: Firmware v5.0 implementing ULL-RUDP on UDP Port 23, Admin & OTA on TCP Port 24, Discovery on UDP Port 2424, SoftAP/STA fallback watchdog, and non-blocking GPIO2 LED status indicator.

