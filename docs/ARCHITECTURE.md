# Wireless Serial Bridge (ESP8266) — System Architecture, Wire Protocol & Hard Invariants

> **Authoritative Engineering Reference:**  
> Before modifying protocol, threading, or firmware timing code in this repository, review **Section 5: Hard Architectural Invariants** below and [`BUG_HISTORY.md`](BUG_HISTORY.md).  
> For user-facing option explanations, recommended field presets, telemetry diagnostics, and ESP8266 SDK RF calibration internals, see [`USER_AND_TUNING_GUIDE.md`](USER_AND_TUNING_GUIDE.md) and [`SETTINGS_REFERENCE.md`](SETTINGS_REFERENCE.md).  
> All runtime version identifiers (`APP_VERSION`, `BRIDGE_VERSION`, `FIRMWARE_VERSION`) originate exclusively from the root [`VERSION`](../VERSION) file.

---

## 1. Mission Statement & Core Priorities

This project is an ultra-low-latency **Wireless Serial/UART Bridge** engineered for **real-time automotive ECU tuning and diagnostics** (LPG/CNG gas ECU systems such as Stag, KitTap, Lovato, KME; standalone engine management; K-Line/OBD-II; and high-speed microcontroller UART links up to 2,000,000 baud).

### System Priorities (Ranked)
1. **Ultra-Low & Consistent Latency (< 15 ms Average, < 40 ms Typical Max):**
   Automotive ECU suites enforce tight request-response timeouts (50–200 ms). Real-time serial traffic runs exclusively over **Ultra-Low-Latency Reliable UDP (`ULL-RUDP`)** on **UDP Port 23**, avoiding OS/LwIP TCP's 200–300 ms `RTO_MIN` and Head-of-Line blocking.
2. **100% Binary Transparency & Strict In-Order Delivery (`< 200 ms` Blackout Zero-Drop):**
   ECU calibration maps and firmware flashes contain arbitrary raw binary payloads (`0x00`, `0xFF`, high-entropy blocks). `ULL-RUDP` frames datagrams with an 8-byte binary header and 16-bit sequence numbers, recovering from `< 200 ms` Wi-Fi blackouts with **zero dropped or duplicated bytes**.
3. **4-Tier Loss Recovery & Hardware-Equivalent Flow Control:**
   - **Tier 1 (Piggybacked `N-1` Redundancy):** Every `PKT_DATA` packet automatically carries the previous unacknowledged payload (`seq - 1`, up to `128 B`), healing single Wi-Fi packet drops in **0 ms**.
   - **Tier 2 (`FLAG_NACK` Selective Gap Detection):** Out-of-order packets trigger an immediate `FLAG_NACK` requesting `ack + 1`, recovering gaps in **~2–4 ms**.
   - **Tier 3 (Adaptive & Multi-Retry MAC-Aware Fast-ARQ Timer):** PC uses outlier-clamped RFC 6298 Jacobson/Karels **Adaptive Fast-ARQ** (`13–28 ms` dynamic base with `1.0×..3.6×` progression capped at `80 ms`, ignoring isolated `≥60 ms` NIC dwell outliers and clamping single-sample `err` to `±8 ms` while `compute_arq_rto()` preserves the static `12..80 ms` reference schedule). ESP uses **Multi-Retry Hardware-MAC-Aware Fast-ARQ** (`12 ms` default; **`4 → 8 → 14 → 22 → 36 → 60 ms`** fast recovery across retries `0..5` whenever IRAM `espMacTxErrors` or `espMacAckTimeouts` proves hardware MAC dropped the frame; **`16 ms`** retry-0 holdoff when `espMacTxSuccess` proves the peer already 802.11 hardware-ACKed the frame; cumulative `< 350 ms` gap-skipper).
   - **Tier 4 (350 ms Gap-Skip Timeout & Gross-Desync Recovery):** Sequence holes persisting $\ge 350\text{ ms}$ (`DESYNC_GAP_TIMEOUT_MS = 350`) are skipped cleanly, and gross desynchronizations ($d > 40$) fast-forward once destination buffer space permits.
   - **Bidirectional Backpressure:** ESP refuses packets via `uartTxSpace()` when its 2,048 B TX ring is full without advancing `rxExpectedSeq`; PC `tx_thread` reads in `256 B` (`MAX_UDP_PAYLOAD`) slices and pauses reading `CNG1` whenever `len(_tx_window) >= TX_WINDOW_HIGH (8)`, naturally blocking the tuning app's Win32 `WriteFile` just like an FTDI USB adapter.
4. **Physical FTDI (`ftser2k.sys`) Behavioral Parity:**
   TX-only application purges (`_purge_app_bound_data`), generational queue invalidation (`_write_gen`), reusable thread-local Win32 `OVERLAPPED` writes (`write_overlapped`) with exact partial-offset resumption, 2.0 s stale RX dropping, `PKT_RST` instant brownout recovery, and in-sequence baud-switch RX purges (`UART_CTL_PURGE_RX`) with 0-byte sequence tombstones.

---

## 2. High-Level Architecture

```
+----------------------------------------------------------------------------------------------------+
| WINDOWS HOST (Laptop / Tuning PC)                                                                  |
|                                                                                                    |
|  +-------------------------------------+                                                           |
|  | Automotive ECU Tuning Software      |                                                           |
|  | (KitTap, Stag, Lovato, KME, etc.)   |                                                           |
|  +------------------+------------------+                                                           |
|                     | (Opens Virtual COM Port, e.g. COM3; calls WriteFile / ReadFile / SetCommState)|
|                     v                                                                              |
|  +------------------+------------------+                                                           |
|  | com0com Virtual Null-Modem Driver   |                                                           |
|  | (CNCB0 <===================> CNCA0) |  (Emulates baud/framing/DSR changes in-band via RFC 2217) |
|  +------------------+------------------+                                                           |
|                     | (Opens \\.\CNG1 with IOCTL_SERIAL_LSRMST_INSERT escape mode enabled)         |
|                     v                                                                              |
|  +------------------+---------------------------------------------------------------------------+  |
|  | PYTHON BRIDGE APPLICATION (Version from root VERSION file)                                   |  |
|  |                                                                                              |  |
|  |  [Version & Configuration]                                                                   |  |
|  |   - VERSION / bump_version.py : Single SemVer source of truth & CLI version bumper           |  |
|  |   - config.py                 : Authoritative timeouts (DESYNC_GAP=350ms, STALE=2.0s, etc.)  |  |
|  |                                                                                              |  |
|  |  [GUI Layer (Light Slate Theme)]                                                             |  |
|  |   - main_gui.py               : Main shell, live telemetry, persistent gui_settings.json     |  |
|  |   - gui/theme.py              : Unified light slate palette, fonts, & styled button builder  |  |
|  |   - gui/settings_window.py    : Modal settings (COM policy up to 2M baud, Wi-Fi, OTA)        |  |
|  |                                                                                              |  |
|  |  [Bridge Engine]                                                                             |  |
|  |   - bridge_engine.py          : Atomic _udp_lock RX/gap/purge delivery, 256B sliced TX reads |  |
|  |                                 with TX_WINDOW_HIGH=8 backpressure, 0-byte flush tombstones  |  |
|  |                                                                                              |  |
|  |  [Core Modules]                                                                              |  |
|  |   - core/protocol.py          : ULL-RUDP headers, PKT_RST, UART_CFG_V2_STRUCT, seq_diff      |  |
|  |   - core/win32_utils.py       : 1ms timer, thread-local OVERLAPPED WriteFile, PurgeComm      |  |
|  |   - core/com0com_parser.py    : RFC 2217 InBandParser state machine (100..2,000,000 baud)    |  |
|  |   - core/esp_control.py       : TCP Port 24 admin client, locale-safe UDP 2424 discovery, OTA|  |
|  +---------+-------------------------------------------------------+----------------------------+  |
+------------|-------------------------------------------------------|-------------------------------+
             | UDP Port 23 (ULL-RUDP Real-Time Tunnel)               | TCP Port 24 (Out-of-Band Admin)
             | DATA + 8B UART_SET + PKT_RST + Fast-ARQ + PING/PONG   | QUERY, async SCAN_WIFI, FLUSH, OTA
             v                                                       v
+----------------------------------------------------------------------------------------------------+
| ESP-01S MODULE (ESP8266 @ 160 MHz — esp_firmware/src/main.cpp)                                     |
|                                                                                                    |
|  - LwIP Stack: Higher-Bandwidth Pool (-D PIO_FRAMEWORK_ARDUINO_LWIP2_HIGHER_BANDWIDTH)             |
|  - Early-Boot & Live RF Calibration: ADC_MODE(ADC_VCC), RF_MODE(RF_CAL), RF_PRE_INIT() running     |
|    full ~200ms RF cal (powerup option 3) + high-temp crystal offset tracking + live VDD33 PA comp  |
|  - WiFi SoftAP Default: "ESP-01S_Bridge", Ch 11, 802.11g @ 12 Mbps Fixed OFDM, 20.5 dBm            |
|  - Windows Anti-Probe Isolation (SoftAP): Gateway 0.0.0.0 & DNS 127.0.0.1 (blocks NCSI/Google spam)|
|  - Station (STA) Mode: DHCP or validated Static IP/Gateway (0.0.0.0 DNS) + 20s SoftAP Fallback     |
|  - ULL-RUDP Engine (UDP Port 23): Tuned AC_BE EDCA (TOS 0x00, AIFS=1, cw=3..63, retry=15, 6M ACKs),|
|    baud-aware 1-frame UART coalescer, multi-retry MAC-aware ARQ (4..60ms / 16ms), 16 TX / 8 RX slots|
|  - Session Gating & PKT_RST: Rate-limited PKT_RST (20ms) triggers instant PC SYN re-handshake      |
|  - Purge Tombstones: purgeUartRxPath() zeroes unacked TX slot payloads without creating seq holes  |
|  - TSR Drain Delay: Idle-aware exact frame bits (10b 8N1 .. 12b 8E2) + 50us (0us if idle; sync     |
|    <= 5ms or non-blocking dynamic state machine > 5ms) before hardware baud/framing switch         |
|  - Admin & OTA Server (TCP Port 24): 256B line buffer, non-blocking SCAN_WIFI, EEPROM-safe OTA     |
|                                                                                                    |
|  Hardware UART0 (GPIO1 TX / GPIO3 RX)  =================>  To ECU / Level Shifter / Diagnostic Port|
+----------------------------------------------------------------------------------------------------+
```

---

## 3. Repository Layout & Version Automation

```
ESP-based-wireless-serial-bridge/
├── VERSION                                  # Single SemVer source of truth (MAJOR.MINOR.PATCH)
├── build.bat                                # Builds ESP firmware, syncs esp_firmware/firmware.bin, packages EXE, cleans build/
├── requirements.txt                         # Python runtime & build dependencies
├── LICENSE                                  # GNU GPL-3.0 license
├── THIRD_PARTY_NOTICES.md                   # Third-party attributions (com0com GPLv2, pySerial, Arduino)
├── README.md                                # User-facing overview, plain-English guide & benchmarks
├── bridge/                                  # Windows Python bridge application
│   ├── main_gui.py                          # Main GUI shell, Quick Actions menu, telemetry bar & gui_settings.json
│   ├── bridge_engine.py                     # Multi-threaded RUDP & serial coordinator
│   ├── config.py                            # Loads VERSION and centralizes all protocol, serial & Low-Latency Wi-Fi option keys
│   ├── port_manager.py                      # Dual com0com v3/v2 virtual port pair manager & safe cleanup
│   ├── log_helpers.py                       # Category log formatter and hex snippet helper
│   ├── assets/
│   │   └── logo.ico                         # Window & executable icon
│   ├── core/
│   │   ├── protocol.py                      # RUDP structs, opcodes, TX_WINDOW_HIGH=8, seq_diff, RTO backoff
│   │   ├── win32_utils.py                   # 1ms multimedia timer, thread-local write_overlapped(), PurgeComm
│   │   ├── com0com_parser.py                # RFC 2217 escape parser and dynamic whitelist/force framing policy
│   │   ├── esp_control.py                   # TCP Port 24 client, PowerShell CIDR broadcast discovery, OTA client
│   │   └── wlan_diag.py                     # Windows wlanapi.dll 802.11 MAC/PHY stats, ACM/MSM kernel events & forensic classifier
│   └── gui/
│       ├── theme.py                         # Light slate theme palette, fonts, DPI helpers, and button factory
│       ├── settings_window.py               # 5-tab Settings dialog (Connection, Serial Framing, ESP Wi-Fi & RF, Diagnostics & Firmware, Low-Latency Wi-Fi)
│       └── telemetry_graph.py               # Pure-Tkinter pop-out 60s Live Latency & Forensic Event Graph (0% CPU when closed)
├── drivers/                                 # Signed Windows com0com virtual COM drivers (GPLv2)
│   ├── com0com_v3.0.0.0/                    # Windows Ports (COM & LPT) class driver + setupc.exe
│   └── com0com_v2.2.2.0/                    # Legacy CNCPORTS class driver + setupc.exe
├── scripts/                                 # Windows Wi-Fi optimization & hotspot PowerShell scripts
│   ├── wifi_tuning_mode.ps1                 # Multi-vendor Windows Low-Latency Wi-Fi lockdown (-DisabledOptions) & powercfg restore
│   └── pc_hotspot_mode.ps1                  # Offline 2.4 GHz Windows Mobile Hotspot (WinRT Tethering + auto-*MSLOOP + radio wake)
├── esp_firmware/
│   ├── platformio.ini                       # ESP-01S 160 MHz config + pre:inject_version.py hook
│   ├── inject_version.py                    # Injects -DFIRMWARE_VERSION from ../VERSION at compile time
│   ├── firmware.bin                         # Compiled ESP8266 firmware binary (synced from PlatformIO)
│   └── src/main.cpp                         # Production ESP8266 C++ firmware
├── tools/                                   # Pre-ship verification, version bumping & diagnostic CLI tools
│   ├── verify_release.py                    # 4-gate automated pre-ship verifier
│   ├── bump_version.py                      # CLI version manager (--patch, --minor, --major, --set, --show)
│   ├── latency_test.py                      # Automated serial loopback RTT & endurance benchmark
│   └── udp_timeline_monitor.py              # 6-stage microsecond packet flight-recorder & spike classifier
├── docs/                                    # Guides, architecture, history & README visuals
│   ├── images/                              # GUI screenshots, latency chart & wiring diagram
│   ├── ARCHITECTURE.md                      # System architecture, wire protocol & hard invariants
│   ├── SETTINGS_REFERENCE.md                # Full 5-tab Settings & Quick Actions visual reference
│   ├── WIFI_AND_RF_BASICS.md                # Plain-English protocol glossary, 11B/G/N speeds & RF guide
│   ├── USER_AND_TUNING_GUIDE.md             # Option-by-option user guide, field presets, telemetry & RF SDK internals
│   ├── BUG_HISTORY.md                       # Post-mortem registry of solved edge cases
│   └── CHANGELOG.txt                        # Mandatory chronological log of every change
└── tests/
    ├── native_esp_harness.py                # Compiles main.cpp into a native 64-bit DLL via MinGW g++
    ├── mock_sdk/                            # Mock ESP8266/Arduino/LwIP C++ headers for deterministic host testing
    └── test_ultimate_bridge_suite.py        # End-to-end functional & chaos verification suite
```

### Version Management Workflow (`VERSION` + `tools/bump_version.py` + `build.bat`)
Version strings are **never** hardcoded in Python, batch scripts, or PlatformIO configs:
- **Check current version:** `python tools/bump_version.py --show`
- **Increment version explicitly:**
  - `python tools/bump_version.py --patch` *(or simply `python tools/bump_version.py`: `7.0.0 -> 7.0.1`)*
  - `python tools/bump_version.py --minor` *(`7.0.1 -> 7.1.0`)*
  - `python tools/bump_version.py --major` *(`7.1.0 -> 8.0.0`)*
  - `python tools/bump_version.py --set 7.0.0`
- **Build firmware + standalone Windows `.exe`:**
  - `.\build.bat` — compiles without changing `VERSION`, syncs `esp_firmware\firmware.bin`, builds `dist\Wireless serial bridge v7.exe` (bundling `VERSION`, `bridge\assets\logo.ico`, `esp_firmware\firmware.bin`, `drivers\com0com_v2.2.2.0\`, `drivers\com0com_v3.0.0.0\`, `scripts\wifi_tuning_mode.ps1`, and `scripts\pc_hotspot_mode.ps1`), and removes the temporary `build\` directory and `.spec` file.
  - `.\build.bat --bump` *(or `--bump-minor` / `--bump-major`)* — increments `VERSION` first, then builds everything cleanly.
- **Dual `com0com` Virtual COM Driver (`bridge/port_manager.py`):**
  - Bundles **v3.0.0.0** (`drivers/com0com_v3.0.0.0/`, Microsoft WHQL-signed `com0com.sys` + CyberCircuits `com0com.cat`, puts app-facing `COM#` port into Windows `Ports (COM & LPT)` class for legacy apps) and **v2.2.2.0** (`drivers/com0com_v2.2.2.0/`, Pete Batard signed legacy fallback), switchable in **Settings → Connection** (`port_manager.switch_driver()`). `parse_cng_pair_from_list()` supports both `RealPortName=COMx` (v3) and `PortName=COMx` (v2).

---

## 4. Wire & Administrative Protocol Specifications

### 4.1 ULL-RUDP Wire Header (UDP Port 23)
Every UDP datagram on Port 23 begins with an **8-byte little-endian header** (`ULL_HEADER_STRUCT = struct.Struct('<BBHHBB')`):

| Offset | Field | Type | Description |
| :--- | :--- | :--- | :--- |
| `0` | `magic` | `uint8` | Constant `0xA5` (`ULL_MAGIC`) |
| `1` | `pkt_type` | `uint8` | `0x01` `SYN`, `0x02` `SYN_ACK`, `0x03` `DATA`, `0x04` `ACK`, `0x05` `PING`, `0x06` `PONG`, `0x07` `UART_SET`, `0x08` `UART_ACK`, `0x09` `RST` |
| `2..3` | `seq` | `uint16 LE` | Sequence number (`DATA` and `UART_SET`; starts at `1`, wraps modulo `65536` **through `0`**) |
| `4..5` | `ack` | `uint16 LE` | Cumulative sequence number of last contiguous in-order packet applied |
| `6` | `prev_len` | `uint8` | Byte length (`0..128`) of piggybacked `seq - 1` payload immediately following header |
| `7` | `flags` | `uint8` | `0x01` `FLAG_NACK`, `0x02` `FLAG_STRICT_MODE`, `0x04` `FLAG_STRICT_ABORT`, `0x08` `FLAG_FAST_UART`, `0x70` `FLAG_RETRY_MASK` (retries `0..7` << 4), `0x80` `FLAG_DUP_ACK` |
| `8 .. 8+prev_len` | `prev_data` | `bytes` | Redundant payload of `seq - 1` (`PKT_DATA` when unacked and $\le 128\text{ B}$) |
| `8+prev_len .. end` | `payload` | `bytes` | Current packet payload (`0..256\text{ B}`) |

- **`PKT_SYN` / `PKT_SYN_ACK` Payload:** `UART_CFG_STRUCT` (`<IBBB`, 7 bytes: `baud, bits, parity_ascii, stops`).
- **`PKT_UART_SET` Payload:** `UART_CFG_V2_STRUCT` (`<IBBBB`, 8 bytes: `baud, bits, parity_ascii, stops, ctl`), where `ctl & 0x01` (`UART_CTL_PURGE_RX`) atomically purges the ESP hardware UART RX FIFO and converts active ESP TX slots into 0-byte tombstones at the exact moment the baud rate changes.
- **`PKT_PONG` Telemetry Payload:** Standard 4-byte `PKT_PING` (`<I`, timestamp token) returns a 24-byte `PKT_PONG` (`PONG_FULL_TELEM_STRUCT = '<IHHbbHHHHHHH'`: `token_u32, vcc_now_mv_u16, vcc_min_mv_u16, esp_rssi_dbm_i8, esp_noise_dbm_i8, mac_ackto_u16, mac_coll_u16, mac_txok_u16, free_heap_u16, min_heap_u16, max_free_block_u16, rx_overruns_u16`; backward-compatible with legacy 8 B / 16 B / 22 B parsers), reporting `(0, 0)` for VCC when `VCC_MON` is disabled; non-4-byte pings echo up to 16 bytes verbatim.
- **`PKT_ACK` + `FLAG_DUP_ACK` Forensic `Δt_esp` Payload:** When ESP responds to a duplicate `PKT_DATA` (`diff < 0`), it attaches a 2-byte little-endian `uint16_t` (`DUP_ACK_TELEM_STRUCT = '<H'`) reporting elapsed time in `0.1 ms` units since that `seq` was first recorded in `rxSeqTimeRing[32]`, enabling the PC forensic logger to distinguish outbound PC TX stalls (`< 3.5 ms`) from return ESP→PC delays (`≥ 7.0 ms`). Normal ACKs and `PKT_UART_ACK` remain 8 bytes (0-byte payload).

### 4.2 TCP Port 24 Administrative Commands
ASCII newline-terminated commands (`CTRL_LINE_BUF_SIZE = 256` bytes; lines $> 255\text{ B}$ return `ERR LINE_TOO_LONG`):
- `QUERY` / `STATUS` — Returns `+STATUS:VER="...",MAC="...",MODE=...,PHY=...,POWER=...,RATE=...,BAUD=...,STA_IP="...",VCC=...,VCC_BOOT=...,VCC_MIN=...,VCC_RIPPLE=...,VCC_MON=...,LOOP_MAX=...,ESP_ARQ=...,PLL_OFF=...,FREQ_FILT=...,FREQ_RAW=...,NOISE=...,MAC_OK=...,MAC_ACKTO=...,MAC_COLL=...,MAC_ERR=...`.
- `VER` / `VERSION` — Returns `OK VER <FIRMWARE_VERSION>`.
- `SCAN_WIFI` — Starts a **non-blocking asynchronous** 2.4 GHz scan (`WiFi.scanNetworks(true, true)`) polled in `handleControlClient()` so `handleUdpData()` continues servicing real-time serial packets uninterrupted; streams `+NETWORKS:COUNT=n`, `+NET:...`, `OK SCAN`.
- `FLUSH` — Purges ESP `uartTxRing`, drains UART0 RX FIFO, converts active `txWindow` slots to 0-byte tombstones, and clears `rxReorderBuf`.
- `VCC_MON <0|1|OFF|ON>` — Enables or disables idle-gap `ESP.getVcc()` sampling (0.5 s cadence) and `system_phy_set_tpw_via_vdd33()` compensation to eliminate SAR ADC `InterruptLock` RF jitter when desired.
- `SET_LIVE_RF <rate|KEEP> [power|KEEP] [SAVE]` *(alias `SET_RATE`)* — Switches fixed modulation rate (within active PHY: `11B` `0x00..0x03`, `11G` `0x08..0x0F`, `11N` `0x10..0x17`/`0x1F`, or `AUTO`) and/or RF TX power (`0..82`) **live in RAM** (`applyRateAndPowerLive()`) with zero `wifi_set_phy_mode()` MAC reset, zero Wi-Fi drop, and zero EEPROM flash stall unless `SAVE` is passed.
- `SET_PHY <11B|11G|11N> <0..82> <AUTO|rate>` — Configures PHY mode (SoftAP clamps `11N -> 11G`), RF power, and fixed modulation rate.
- `SET_WIFI_MODE <AP|STA>`, `SET_AP_CFG "<ssid>" "<pass|NONE>" <ch>`, `SET_STA_CFG "<ssid>" "<pass|NONE>" "<DHCP|IP|IP/GW>"`, `SAVE_CONFIG`.
- `OTA_START <size> [WIPE]` — Pauses UDP and flashes `<size>` raw binary bytes. **Preserves EEPROM Wi-Fi/RF configuration by default**; wipes EEPROM to factory defaults only when `WIPE` is passed (or via `FACTORY_RESET` / `ERASE_EEPROM`).
- `RESTART` / `RESET` — Flushes TCP/Serial and performs a clean delayed teardown (`100 ms`) before `ESP.restart()` (SDK `system_restart()`), which invokes `RF_PRE_INIT()` for full RF/VDD33 recalibration on reboot.

---

## 5. Hard Architectural Invariants & Anti-Regression Rules

Violating any invariant below will re-introduce historical regressions and break real-time ECU communication:

### 5.1 Transport, Network Isolation & Wire Invariants
1. **Transport Split:** Never use TCP for real-time serial data (**HIST-01**). UDP Port 23 is exclusively `ULL-RUDP`; TCP Port 24 is exclusively admin/OTA and all host calls during an active session MUST acquire `self._ctrl_lock` (**BUG-63-07**).
2. **Windows Anti-Probe Isolation in SoftAP Mode:** SoftAP (`192.168.4.1`) MUST advertise `apGateway = 0.0.0.0` and `DNS = 127.0.0.1` (`main.cpp:startSoftAP`). Never set `apGateway` to `192.168.4.1`, or Windows will treat the ESP as an internet router and flood it with NCSI/Google/DNS background traffic. In Station (`STA`) mode, pass `0.0.0.0` DNS to `WiFi.config()` so the ESP never emits DNS traffic.
3. **Immutable Binary Structs & Modular Math:** Keep `ULL_HEADER_STRUCT` (8 B), `UART_CFG_STRUCT` (7 B), and `UART_CFG_V2_STRUCT` (8 B) unchanged. Never compare 16-bit sequence numbers with `<` or `>`; always use signed half-space `seq_diff(a, b)` / `seqDiff(a, b)`.

### 5.2 The Sequence Continuity & Atomic Delivery Invariants
1. **Never Delete Unacknowledged Sequence Numbers (Zero-Byte Tombstones, `BUG-63-01` & `BUG-65-01`):**
   - Once a sequence number is assigned in an active session, it MUST NEVER be removed from PC `_tx_window` or ESP `txWindow` before peer acknowledgment (except on full session reset or saturated $>1.0\text{ s}$ emergency expiry when new UART bytes are waiting).
   - When purging unacknowledged data (`flush_buffers()` on PC, `purgeUartRxPath()` on ESP), keep the slot active and set its payload length to `0` (`payload = b"", prev_data = b""` / `len = 0, prev_len = 0`).
2. **Atomic RX Sequence, Queue & Generation Locking (`BUG-65-02`):**
   - In `bridge_engine.py`, computing `diff = seq_diff(seq, self._rx_expected_seq)`, checking `_serial_tx_queue.full()`, advancing `_rx_expected_seq`, draining `_rx_reorder_buf`, and enqueuing `(self._write_gen, t_perf, bytes)` via `_deliver_rx_bytes()` MUST happen inside a **single atomic `with self._udp_lock:` critical section** in both `rx_thread` and `heartbeat_thread`.

### 5.3 COM Port (`com0com` / `CNG1`) & Backpressure Invariants
1. **Never Purge `CNG1` RX Automatically (`HIST-02`):** Bytes just written by the tuning app to `COMx` sit in `CNG1` RX. Automatic purges (`on_app_connected`, `on_app_disconnected`, `_handle_baud_event`, `_purge_app_bound_data`) MUST ONLY call `purge_serial_tx()` (`PURGE_TXABORT | PURGE_TXCLEAR`). `purge_comm_all()` is strictly reserved for explicit user clicks on **Flush Buffers** under `self._serial_lock`.
2. **Never Gate Serial I/O on `DSR == True` (`HIST-03`):** 3-wire ECU apps disable DTR. Keep `_app_open` tri-state (`None` = deliver, `True` = open, `False` = observed DSR drop, auto-reconnecting on any TX byte or baud/line event).
3. **256-Byte Sliced TX Reads & Matched Window Depth (`BUG-63-12`, `BUG-65-01`, `BUG-65-03`):** `tx_thread` must read at most `MAX_UDP_PAYLOAD (256)` bytes per loop iteration and pause while `len(_tx_window) >= TX_WINDOW_HIGH (8)`, matching ESP `RX_REORDER_SLOTS (8)`.
4. **Backpressure vs. Packet-Loss Separation (`BUG-63-02`, `BUG-63-03`, `BUG-63-14`):** Never store out-of-order packets, emit `FLAG_NACK`, or run the 350 ms gap-skipper while the local destination buffer is full (`_serial_tx_queue.full()` on PC; `uartTxSpace() < len` or `uartTxCount > 0` on ESP).
5. **In-Band Escape Chronological Ordering (`BUG-63-16`):** `InBandParser.parse_and_forward()` must flush accumulated `net_payload` bytes BEFORE executing `_handle_event()` for any `NON_DATA_EVENTS`.

### 5.4 ESP8266 Real-Time Timing, RF Calibration & Testing Invariants
1. **Zero Data Loss for Blackouts $< 200\text{ ms}$ (`BUG-63-10`, `BUG-63-11`):** Keep reorder gap-skipper timeouts $\ge 250\text{ ms}$ on both PC and ESP, and never overwrite active unacknowledged `txWindow` slots when all 16 slots are in flight.
2. **No Main-Loop Blocking $> 5\text{ ms}$ (`HIST-13`, `BUG-65-05`):** TSR drain time uses the **exact active outgoing frame length** (`1 + dataBits + parityBit + stopBits`: `10` bits for `8N1`, `11` for `8E1`/`8O1`, `12` for `8E2`/`8O2`, plus `50 us`) with **idle-aware tracking** (`updateUartTxTsrState()`): switches complete in `0 us` when TX is already idle, or wait only the remaining shift-out microseconds. Synchronous `delayMicroseconds()` in `applySerialConfig()` is only used when remaining wait `<= 5000 us`; when `> 5000 us` (e.g., low bauds down to `100 baud`), `validateAndApplyUartParams()` transitions to the non-blocking dynamic TSR state machine (`servicePendingBaudSwitch()`), which polls hardware TX FIFO emptiness (`(USS(0) >> USTXC) & 0xFF == 0`) and waits the exact unclamped frame time across `loop()` ticks while holding `rxExpectedSeq` at `baudSwitchSeq`, caching new-baud `PKT_DATA` in `rxReorderBuf`, and deferring `UART_CTL_PURGE_RX` + `PKT_UART_ACK` until the switch completes. Also keep `SCAN_WIFI` asynchronous (`WiFi.scanNetworks(true, true)`).
3. **Early-Boot & Thermal RF Calibration Invariant (`BUG-65-06`):** `system_phy_set_powerup_option(3)` and `system_phy_freq_trace_enable(true)` store flags in volatile SDK `.bss` RAM and are only read prior to `register_chipv6_phy()`. They MUST reside at global scope inside `RF_PRE_INIT()` alongside `ADC_MODE(ADC_VCC);` and `RF_MODE(RF_CAL);` — NEVER immediately before `ESP.restart()`, where reboot wipes RAM and falls back to stale flash `RF_CAL` (`phy_init_data[114] = 1`). Runtime `sampleVccRail()` MUST pass the raw `1/1024 V` `ESP.getVcc()` reading to `system_phy_set_tpw_via_vdd33(raw)` (gated to boot or $\ge 25\text{ mV}$ rail shift, followed by `system_phy_set_max_tpw(bridgeCfg.tx_power)` so custom power caps are preserved) and convert to millivolts via `((uint32_t)raw * 1000UL + 512UL) >> 10`, sampling only during idle gaps ($\le 2\text{ Hz}$) when `vccMonitorEnabled` is true.
   - **Verified `NONOSDK22x_190703` `phy_init_data[112]` & BBPLL Constraint (Do NOT Set Byte `112 = 1`):** Disassembly of `firmware.elf` (`flash_data_check` at `0x4023dea4`–`0x4023e123`, `change_bbpll160` at `0x40234358`) and `core_esp8266_phy.cpp:268-289` proves:
     1. Default `phy_init_data[112]` (`freq_correct_en`) is `0` (OFF); when `freq_trace_enable == 0`, `flash_data_check` overwrites `{0, 1, 3} -> 0` and clears runtime tracking `[a0+95] = 0`.
     2. Calling `system_phy_freq_trace_enable(true)` (`freq_trace_enable == 1`) in `RF_PRE_INIT()` causes `flash_data_check` to overwrite `{0, 1, 3} -> 3` (`+` offset tracking only, **160 MHz BBPLL**) and set runtime tracking `[a0+95] = 1` while keeping UART0 baud clocks exact.
     3. **NEVER attempt to force `phy_init_data[112] = 1` (`+`/`-` offset, 168 MHz BBPLL) with static `21/20` UART0 baud scaling:** `libphy.a` actively clamps `112 = 1` unless an undocumented `freq_trace_enable = 2` bypass is used, `change_bbpll160` dynamically switches BBPLL between `160 MHz` and `168 MHz` across RF/sleep transitions (making static UART scaling go `-5%` off and corrupt ECU frames), and `168 MHz` overclocks CPU/APB/SPI Flash by `+5%` at the 85 °C thermal ceiling (see `USER_AND_TUNING_GUIDE.md` Section 5).
4. **Functional Testing Only (Zero Source-Text Matching):** Tests in `tests/` must never read `.py`/`.cpp` files as strings to run `assertIn` on source code. All firmware and engine changes must be verified functionally against `BridgeEngine` and compiled C++ `NativeEspFirmware`:
   ```powershell
   python -m unittest discover -s tests -p "test_*.py" -v
   ```

### 5.5 Mandatory Changelog Maintenance (`CHANGELOG.txt`)
- **Always Log Every Change:** Whenever any code, firmware, script, driver, or configuration change is made to this project — **even if `VERSION` is NOT bumped** — append a brief, clear bullet entry at the top of `CHANGELOG.txt` (under the current version header or a `[vX.Y.Z - post-bump fixes]` section with the date) describing what changed and which files were touched, so any future regression can be traced back immediately.
