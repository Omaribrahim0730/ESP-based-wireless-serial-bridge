# Wireless UART Bridge — System Architecture & AI Developer Guide

## 1. Mission Statement & Core Priorities

This project is a high-performance **Wireless Serial/UART Bridge** designed specifically for **real-time automotive ECU tuning and diagnostics** (e.g., LPG/CNG gas ECU systems, standalone engine management, K-Line/OBD, and micro-controller serial communications).

### System Priorities (Ranked)
1. **Ultra-Low & Consistent Latency (Zero Jitter):**
   Automotive tuning software relies on strict request-response packet timeouts (often 50 ms to 200 ms). Latency spikes or Wi-Fi radio sleep delays will cause ECU timeouts, table corruption, or communication drops during tuning. Every architectural choice is made to minimize jitter.
2. **100% Binary Stream Transparency:**
   ECU firmware flashes and tuning map reads contain arbitrary raw binary payloads (including `0x00`, `0xFF`, escape codes, and high-entropy hex dumps). No in-band byte escaping, Telnet RFC2217 framing, or modification is permitted on the raw data stream.
3. **Resilience & Autonomous Auto-Recovery:**
   The bridge must detect link failure immediately (within 1 second) and cleanly re-establish TCP sockets and UART synchronization without requiring the user to restart the ECU tuning application or the GUI.

---

## 2. High-Level Architecture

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
|                    | (Opens CNCA0 with in-band escape mode enabled)               |
|                    v                                                              |
|  +-----------------+-----------------------------------------------------------+  |
|  | PYTHON BRIDGE APPLICATION (main_gui.py + bridge_engine.py)                  |  |
|  |  - InBandParser: extracts dynamic baud/parity/stop bit events               |  |
|  |  - TX Thread: reads CNCA0 -> forwards clean bytes to Data Port 23           |  |
|  |  - RX Thread: reads Data Port 23 -> writes to CNCA0                        |  |
|  |  - Heartbeat Thread: 200ms idle keep-alive ping/pong on Port 24             |  |
|  |  - Native Windows TCP Auto-Tuning: unhindered window scaling & SACK         |  |
|  |  - Dual-Pane GUI: System Logs (Top) vs Data Traffic Logs (Bottom)           |  |
|  +--------+---------------------------------------+----------------------------+  |
+-----------|---------------------------------------|-------------------------------+
            | TCP Port 23 (Raw Data Stream)         | TCP Port 24 (Control Channel)
            | 192.168.4.1:23                        | 192.168.4.1:24
            v                                       v
+-----------------------------------------------------------------------------------+
| ESP-01S MODULE (ESP8266 @ 160 MHz - Firmware: esp_serial_bridge_v4 / main.cpp)    |
|                                                                                   |
|  - LwIP Stack: Low-Latency Mode (-D PIO_FRAMEWORK_ARDUINO_LWIP2_LOW_LATENCY)      |
|  - WiFi SoftAP: "ESP-01S_Bridge", Channel 11 (802.11n, Max Power 20.5 dBm)       |
|  - SoftAP Beacon Interval: 100 ms standard (prevents RF packet collisions)        |
|  - Station Fallback: Autonomous 20s watchdog restores SoftAP if router lost       |
|  - DHCP Gateway: 0.0.0.0 (prevents Windows from sending internet probes)          |
|  - DHCP DNS: 127.0.0.1 (prevents Windows from spamming DNS queries)               |
|  - Data Server (Port 23): sets TCP_NODELAY, direct DMA/FIFO to UART0              |
|  - Control Server (Port 24): SET, PING/PONG, QUERY, SCAN_WIFI, RESTART, RESET      |
|  - Stream Coalescing: adaptive inter-byte timeout (~1.2 byte durations)           |
|  - Ultra-Lean LED Manager: GPIO2 status indicator with zero main loop overhead    |
|                                                                                   |
|  Hardware UART0 (GPIO1 TX / GPIO3 RX)                                             |
|  ==================================> To ECU / Level Shifter / Diagnostic Port     |
+-----------------------------------------------------------------------------------+
```

---

## 3. Key Design Decisions & Why They Exist

### A. Dual-Port Architecture (Port 23 vs Port 24)
- **Problem with single-port bridges (e.g., Telnet/RFC2217):** In RFC2217, control commands use `0xFF` byte escapes. If the ECU transmits binary data containing `0xFF`, RFC2217 doubles it to `0xFF 0xFF`. If a packet boundary splits an escape, data corrupts.
- **Our Solution:** 
  - **Port 23:** 100% pure raw byte pipe. Zero parsing, zero escaping, zero overhead. Directly wired to ESP hardware UART0.
  - **Port 24:** Dedicated ASCII control channel. All commands (`SET <baud>,<bits>,<parity>,<stops>`, `PING`, `QUERY`, `STATUS`, `RESTART`) take place out-of-band without touching the data stream.

### B. DHCP Gateway & DNS Cloaking (The Windows Wi-Fi Problem)
- **Problem:** When Windows connects to a SoftAP without internet, it spams DNS queries (for `bing.com`, `google.com`, `msftconnecttest.com`) and attempts NCSI HTTP checks. This generates massive airtime congestion and latency jitter.
- **Our Solution (`main.cpp`):**
  - **Gateway is set to `0.0.0.0`:** The DHCP server deliberately omits a default router. Windows immediately classifies the network as local-only and stops routing internet traffic through the ESP.
  - **DNS Server is set to `127.0.0.1`:** Any lingering DNS lookup requests loop back to the host machine and are never transmitted over the Wi-Fi link.


### D. 1.0-Second Dead-Link Detection & Auto-Recovery
- If neither incoming data from the ECU nor a `PONG` response from the ESP arrives for **1.0 second** (`LINK_DEAD_TIMEOUT = 1.0`), the bridge engine declares the link dead, resets sockets, and triggers an autonomous background reconnect without crashing the virtual COM port or interrupting the tuning software.

### E. Autonomous Station (STA) Fallback Watchdog (20s)
- **Problem:** If configured in Station mode (joining a router or mobile hotspot), an unreachable router or unexpected mid-session Wi-Fi disconnection could leave the ESP inaccessible.
- **Our Solution (`main.cpp`):**
  - Continuous runtime watchdog checks connection health in `loop()`.
  - If disconnected in STA mode for **20 seconds**, the ESP automatically activates emergency SoftAP (`ESP-01S_Bridge`, 192.168.4.1, Channel 11).
  - Distinct LED signal: Slow blink (500ms) indicates Wi-Fi searching; Fast strobe (100ms) indicates emergency Fallback SoftAP mode.
  - If the router Wi-Fi returns, the ESP can automatically re-associate.

### F. Unified System & Configuration Query (`QUERY`)
- **Problem:** Previous versions used fragmented commands (`STATUS`, `GET_CONFIG`, `GET_WIFI`, `INFO`), requiring multiple round trips.
- **Our Solution:**
  - Consolidated single ASCII command: `QUERY` (returns unified `+STATUS:...` matching the connection banner).
  - Response & connection banner format:
    ```text
    +STATUS:VER="4.52",MAC="%s",UPTIME=%lus,RESET="%s",HEAP=%uB,DATA_CONN=%d,MODE=%s,PHY=%s,POWER=%u,CH=%u,IP="%s",RSSI=%d,FALLBACK=%d,BAUD=%u,CONFIG=%u%c%u,AP_SSID="%s",AP_PASS="%s",AP_CH=%u,STA_SSID="%s",STA_PASS="%s",STA_IP="%s"\r\n
    ```
  - Includes hardware MAC address for identification in multi-device deployments.
  - GUI parses parameters robustly using regex tokenization and outputs a clean diagnostic report to the System Log while populating all UI fields.

### G. com0com In-Band Parameter Synchronization
- The tuning software can change baud rates (e.g., connecting at 9600 to handshake, then bumping to 57600 or 115200 for map transfer).
- `com0com` injects escape sequences into `CNCA0` (`0xFF 0x10...`).
- `InBandParser` intercepts these escapes, removes them from the stream, and sends an atomic `SET <baud>,<bits>,<parity>,<stops>` command over Port 24 to the ESP before forwarding the new data.

### H. Windows High-Resolution Timer & High Process/Thread Priority
- Windows defaults thread sleeps and socket timeouts to ~15.6 ms quantization.
- `bridge_engine.py` invokes `timeBeginPeriod(1)` to force **1 ms timer resolution**.
- On startup, `bridge_engine.py` elevates the entire process to **`HIGH_PRIORITY_CLASS`** (`SetPriorityClass`) and sets `SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST)` on the TX and RX forwarding threads, bringing them to **Priority Level 15** (maximum user-mode priority) so Windows background tasks (antivirus, Windows Update, browsers) never starve tuning traffic.

### I. GUI Window Optimization & Silent Subprocesses
- Lazy-loads COM port enumeration and caches broadcast targets for 10s to eliminate UI freezing (400–800ms delays).
- Replaces widget destruction on settings window close with `withdraw()` / `deiconify()` for instant re-opening.
- Adds `CREATE_NO_WINDOW` to all `subprocess` invocations (`netsh`, `setupc.exe`) to prevent black console window flashes.

---

## 4. Repository & File Manifest

### Python Desktop Application (`exe file code - v4 custom esp/`)
- **`main_gui.py`**: Tkinter user interface with:
  - Top pane: System and connection events.
  - Bottom pane: Live hex data traffic monitor (`[COM ➔ ESP]` and `[ESP ➔ COM]`), capped at 5000 lines.
  - Virtual COM port creation and connection controls.
  - Tabbed settings window (COM Port & Policy, ESP Wi-Fi & PHY Settings) with instant show/hide.
  - Unified `QUERY` parser with multi-parameter diagnostic summary (displaying Bridge & ESP v4.52 versions) and automatic SoftAP/STA frame toggling.
  - Integrated wireless OTA firmware flasher (with embedded default `firmware.bin` v4.52, custom file browser, and live progress bar).
- **`bridge_engine.py`**: The core multi-threaded networking engine (v4.52):
  - `InBandParser`: Parses com0com parameter escapes.
  - `tx_thread`: Reads virtual serial port using `_safe_serial_read()` and sends to ESP Port 23.
  - `rx_thread`: Receives raw bytes from ESP Port 23 and writes to virtual serial port.
  - `heartbeat_thread`: 200 ms idle keep-alive and 1.0 s dead-link monitor.
  - Supervisor: Auto-reconnects on Wi-Fi drops.
  - Cached `get_broadcast_targets()` and `discover_esp()`.
  - `ota_upload_firmware()`: Streams binary `.bin` updates over Port 24 to native Arduino `Update`.
- **`port_manager.py`**: Interfaces with `com0com` command-line utility (`setupc.exe`) to configure virtual port pairs silently without flashing console windows.
- **`log_helpers.py`**: Category logging formatters and hex snippet generators.
- **`wifi_tuning_mode.ps1`**: Administrative script to disable Windows Wi-Fi background scanning and active network probing during tuning sessions.
- **`build.bat`**: PyInstaller build script embedding `firmware.bin` and `com0com` into the standalone `dist\Wireless serial bridge v2.exe`.

### ESP Firmware Project (`esp_serial_bridge_v4/`)
- **`platformio.ini`**: Configured for ESP-01S (1MB flash), CPU overclocked to **160 MHz** (`board_build.f_cpu = 160000000L`), LwIP Low-Latency build flag (`-D PIO_FRAMEWORK_ARDUINO_LWIP2_LOW_LATENCY`).
- **`src/main.cpp`**: Multi-server firmware (v4.52):
  - Flash EEPROM configuration storage (Wi-Fi Mode, PHY Mode, RF Power, Channel, Credentials).
  - SoftAP Mode (SSID: `ESP-01S_Bridge`, Password: `12345678`, Channel: 11, Beacon interval: 100 ms, PHY: 802.11n, Power: 20.5 dBm).
  - Station (STA) Mode with 20s fail-safe runtime fallback to SoftAP (`ESP-01S_Bridge`) if router disconnects.
  - Non-blocking LED manager on GPIO2 (Solid ON: Connected, Slow blink: Searching, Fast blink: Fallback AP, Strobe: Active OTA Flashing).
  - Port 23 raw UART streaming with adaptive inter-byte coalescing (64-byte chunks, 10 ms max window).
  - Port 24 ASCII command processor (`OTA_START <size>`, `OTA_ABORT`, `VER`/`VERSION`, `QUERY`, `STATUS`, `GET_CONFIG`, `SET <baud>`, `PING`, `SCAN_WIFI`, `SET_PHY`, `SET_WIFI_MODE`, `SET_AP_CFG`, `SET_STA_CFG`, `SAVE_CONFIG`, `FACTORY_RESET`, `ERASE_EEPROM`, `RESTART`).
  - Automatic EEPROM wipe to `0xFF` upon verified OTA update completion (forces newly flashed firmware to initialize clean factory defaults on reboot, preventing EEPROM struct reformat corruption).
  - UDP Port 2424 discovery responder (`DISCOVER_ESP_BRIDGE` returning IP, `VER=4.52`, Mode, PHY, Power).

---

## 5. Developer & AI Guardrails (Do's and Don'ts)

When modifying or refactoring this project:

1. **DO NOT introduce sleep calls in the forwarding hot-paths:**
   Never add `time.sleep()` inside `tx_thread()` or `rx_thread()`. Any delay in these loops adds directly to ECU round-trip time.
2. **DO NOT send control commands on Port 23:**
   Port 23 must remain 100% transparent. Never inject text or command banners into the data socket.
3. **DO NOT remove `TCP_NODELAY`:**
   Both Port 23 and Port 24 sockets on both Python and ESP must always have `TCP_NODELAY` (Nagle algorithm disabled).
4. **DO NOT restore the DHCP default gateway on the ESP in SoftAP:**
   Setting a non-zero gateway in `WiFi.softAPConfig()` will cause Windows to route internet traffic to the ESP, causing Wi-Fi channel congestion.
5. **Preserve thread safety when updating the GUI:**
   Background threads must never touch Tkinter widgets directly. All log messages must pass through `log_queue` and be processed on the main thread via `process_log_queue()`.
6. **When rebuilding the executable:**
   Ensure `Wireless serial bridge v2.exe` is closed before running `build.bat` to avoid Windows file-lock `PermissionError` [WinError 5].

---

### Folder Paths
- Windows GUI Application: `W:\gas tuning project\exe file code - v4 custom esp`
- ESP-01S PlatformIO Firmware: `C:\Users\omari\Documents\PlatformIO\Projects\esp_serial_bridge_v4`