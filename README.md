# Wireless Serial Bridge (ESP8266)

**Latency-prioritized ESP8266-based wireless serial (COM) bridge for Windows** — a general-purpose wireless replacement for USB-to-UART / FTDI adapters, designed for latency-sensitive serial protocols such as microcontroller flashing, embedded debugging, industrial PLCs, CNC/telemetry, and automotive ECU tuning (`50–100 ms` strict timeouts, `100` to `2,000,000` baud, real-time baud/parity/stop-bit switching).

Instead of standard TCP (whose `200–300 ms` `RTO_MIN` and head-of-line blocking stall strict request-response serial tools), this bridge uses a custom **Reliable UDP (ULL-RUDP)** transport that trades raw bulk throughput for predictable low latency — combining **N−1 Forward Error Correction**, **Hardware-MAC-Aware Fast-ARQ**, **outlier-clamped RFC 6298 Adaptive PC ARQ**, and **Windows `com0com` virtual COM port emulation** matching physical FTDI USB-serial adapter behavior.

---

## Key Features (`v7.0.0`)

- **Custom ULL-RUDP Engine (UDP Port 23):**
  - **Tier 1 (0 ms N−1 FEC):** Piggybacks the previous unacknowledged payload (`≤ 128 B`) onto the next datagram so single-packet RF drops recover in **0 ms**.
  - **Tier 2 (Fast NACK & 8/16-Slot Reorder):** Immediate out-of-order retransmission requests (`1.5 ms` debounce) with strict sequence continuity (0-byte tombstones on buffer flushes).
  - **Tier 3 (Multi-Retry MAC-Aware & Outlier-Clamped Adaptive Fast-ARQ):**
    - **ESP8266:** Hooks `libpp.a` in IRAM (`__wrap_lmacProcess*`) to read live 802.11 hardware ACK/timeout counters; fires fast recovery (`4 → 8 → 14 → 22 → 36 → 60 ms`) when hardware MAC confirms a drop, and holds off (`16 ms`) when hardware 802.11 ACK confirms peer receipt.
    - **Windows PC:** 1 ms Win32 multimedia timer + 1 ms heartbeat with outlier-clamped RFC 6298 Jacobson/Karels adaptive RTO (`13–28 ms` base) that adapts to congested 2.4 GHz channels without letting isolated NIC dwells poison subsequent packets.
  - **Tier 4 (350 ms Gap Recovery):** Rides through `250–350 ms` RF fades without premature byte drops.
- **ESP8266 Radio & Thermal Engineering:**
  - Tuned `AC_BE` EDCA (`AIFS=1, cwMin=3, cwMax=63`), `6 Mbps` OFDM hardware ACKs, exact 4-bit hardware retry ceiling (`MAC_RETRY = 15`), and live RAM-only PHY/rate/TX-power switching (`11B` / `11G` / `11N`, `6M` / `12M` / `MCS0` / `MCS1`, `0..20.5 dBm`) with zero reconnect drops.
  - Baud-aware single-frame UART coalescer (`140..2400 µs` idle gap) + non-blocking low-baud TSR drain (`100` to `2,000,000` baud, safe down to KWP2000 360/300 baud).
  - Full boot RF calibration (`RF_CAL` + `system_phy_set_powerup_option(3)`) + 160 MHz active crystal PLL drift tracking + live `VDD33` rail & noise-floor telemetry.
  - Built-in wireless **OTA firmware updater** over TCP Port 24 (`~3 s` upload).
- **Windows Virtual COM & Anti-Jitter Toolkit:**
  - Bundled signed **`com0com` v3.0.0.0** (Windows `Ports (COM & LPT)` class) and **`com0com` v2.2.2.0** (legacy fallback) with full RFC 2217 in-band baud/framing/DSR forwarding (`Auto`, `Whitelist`, and `Force` policies).
  - **Offline-Capable PC Mobile Hotspot (`scripts/pc_hotspot_mode.ps1`):** Hosts a 2.4 GHz Windows Mobile Hotspot even with zero internet (auto-creates temporary `*MSLOOP` loopback + local NCSI responder).
  - **Multi-Vendor Low-Latency Wi-Fi Mode (`scripts/wifi_tuning_mode.ps1`):** Automatically snapshots and disables Windows background scans (`autoconfig=no`), Trigger-Start geolocation/WCN/PROSet services (`lfsvc`, `wcncsvc`, `ZeroConfigService`), Wi-Fi Direct virtual adapters, Packet Coalescing, MIMO Power Save, PCIe ASPM, and enables `CTS-to-self` mixed-mode protection — with 1-click full restore.
  - **Live Diagnostics:** Rolling 60 s `1% Worst (P99)` latency graph, microsecond flight recorder, WLAN kernel event monitor, and Session Health Scorecard.

---

## Live-Silicon Benchmark Results (`v7.0.0`)

Measured end-to-end on an **ESP-01S** (hardware UART TX↔RX loopback, `16 B` frames, `115200` baud) paired with an **Intel Dual Band Wireless-AC 8260** Windows 11 laptop over **2-minute continuous runs**:

| Mode | Packets | Median | P95 | P99 | P99.5 | Max | `≥ 40 ms` | `≥ 80 ms` | ESP-ARQ |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **ESP SoftAP** (`11G 12M`, Ch 6, Low-Latency ON) | 7,769 / 7,769 (`0` lost) | **3.44 ms** | **5.21 ms** | **7.44 ms** | **8.66 ms** | 113.75 ms\* | 6 | 2\* | **0** |
| **PC Mobile Hotspot** (`ESP STA`, `11N MCS0`, Ch 11) | 7,773 / 7,773 (`0` lost) | 3.84 ms | 8.85 ms | 15.65 ms | 18.77 ms | **36.45 ms** | **0** | **0** | **0** |

*\*In SoftAP client mode, Intel AC 8260 firmware runs a private ~51.6 s client dwell (`~100–115 ms`). Running **PC Mobile Hotspot** (Intel = AP, ESP = STA) eliminates it completely (`max 36.45 ms`, zero `≥ 40 ms` spikes in 2 minutes) — recommended for strict 50 ms flashing or streaming protocols.*

At **9600 baud** (`16 B` frames where UART wire + idle flush alone = `17.9 ms`):
- `11G 12M`: `med = 19.61 ms` (**+1.7 ms** Wi-Fi/PC overhead), `P99 = 23.42 ms`, `ESP-ARQ = 0`.
- `11G 6M`: `med = 19.69 ms`, `P99 = 23.71 ms`, `ESP-ARQ = 0`, **`−27%` ESP hardware MAC ACK timeouts** (best for weak/noisy RF environments).

---

## Quick Start

### Option A — Pre-Built Windows Executable (Easiest)
1. Download **`Wireless serial bridge v7.exe`** (and `firmware.bin` for first-time UART flashing) from the **[Releases](../../releases)** page.
2. Flash `firmware.bin` to your ESP8266 (`ESP-01S` / `ESP-12F`, 1 MB+ flash, `dout`, `0x00000`) via esptool or PlatformIO (subsequent updates can be flashed wirelessly via **Settings → OTA Update**).
3. Run `Wireless serial bridge v7.exe` as Administrator:
   - Connect your laptop Wi-Fi to **`ESP-01S_Bridge`** (default password `12345678`), or start **PC Hotspot**.
   - Click **Connect to COM** → **START BRIDGE** → open your serial software (flasher, terminal, tuning tool, etc.) on the displayed `COM#` port.

### Option B — Run from Source
```powershell
pip install -r requirements.txt
python bridge/main_gui.py
```

---

## Building & Automated Verification

The project includes a 4-gate automated release verifier (Python AST checks, PowerShell AST checks, PlatformIO ESP8266 build + `VERSION` parity, and **50 native-C++ + Python functional tests** compiling the real `esp_firmware/src/main.cpp` via MinGW `g++`):

```powershell
# Run all 4 pre-ship gates (compiles firmware, syncs esp_firmware/firmware.bin, runs all 50 tests)
python tools/verify_release.py --sync-fw

# Package standalone Windows executable -> dist\Wireless serial bridge v7.exe
.\build.bat
```

**Build Requirements:**
- Python 3.10+ (`pip install -r requirements.txt`)
- [PlatformIO CLI](https://platformio.org/) (for compiling `esp_firmware/`)
- MinGW-W64 `g++` (for running the native C++ firmware tests inside `tools/verify_release.py`)

---

## Repository Layout

```text
├── bridge/                                  # Windows Python bridge application
│   ├── main_gui.py                          # Tkinter GUI (Telemetry, Quick Actions, OTA, Settings)
│   ├── bridge_engine.py                     # ULL-RUDP protocol engine, threads, flight recorder
│   ├── config.py                            # Authoritative protocol timeouts & constants
│   ├── port_manager.py                      # Dual com0com v3/v2 driver & virtual port manager
│   ├── log_helpers.py                       # Structured logging & diagnostic formatting helpers
│   ├── assets/                              # Application icon (logo.ico)
│   ├── core/                                # Protocol packing, InBandParser, Win32 I/O, WLAN diag
│   └── gui/                                 # Settings dialog, rolling P99 graph, theme
├── esp_firmware/                            # PlatformIO ESP8266 firmware (C++, IRAM MAC hooks, OTA)
│   ├── src/main.cpp                         # Authoritative ESP8266 firmware source
│   ├── firmware.bin                         # Pre-compiled binary synced with VERSION
│   ├── platformio.ini                       # Build configuration & ldscript MAC-hook wraps
│   └── inject_version.py                    # Injects root VERSION into firmware build flags
├── drivers/                                 # Signed Windows com0com virtual COM drivers (GPLv2)
│   ├── com0com_v3.0.0.0/                    # Ports (COM & LPT) class driver + setupc.exe
│   └── com0com_v2.2.2.0/                    # Legacy CNCPORTS class driver + setupc.exe
├── scripts/                                 # Windows Wi-Fi optimization & hotspot PowerShell scripts
│   ├── wifi_tuning_mode.ps1                 # Multi-vendor Low-Latency Wi-Fi Mode (with restore)
│   └── pc_hotspot_mode.ps1                  # Offline-capable 2.4 GHz Windows Mobile Hotspot
├── tools/                                   # Verification, version management & latency CLI tools
│   ├── verify_release.py                    # 4-gate pre-ship static + firmware + test runner
│   ├── bump_version.py                      # Single-source SemVer bumper for VERSION & firmware
│   ├── latency_test.py                      # COM loopback RTT & endurance benchmark
│   └── udp_timeline_monitor.py              # Microsecond 6-stage packet spike forensic monitor
├── tests/                                   # 50 automated tests + native C++ ESP mock SDK harness
├── docs/                                    # Engineering documentation, guides & history
│   ├── USER_AND_TUNING_GUIDE.md             # Field tuning, RF thermal & channel guide
│   ├── PROJECT_ARCHITECTURE_AND_AI_GUIDE.md # Deep system architecture & contributor invariants
│   ├── BUG_HISTORY.md                       # Post-mortem registry of solved edge cases
│   └── CHANGELOG.txt                        # Full chronological release history
├── build.bat                                # One-command firmware build + PyInstaller packager
├── VERSION                                  # Single authoritative SemVer string
├── requirements.txt                         # Python runtime & build dependencies
├── LICENSE                                  # GNU General Public License v3.0
└── THIRD_PARTY_NOTICES.md                   # Third-party attributions (com0com, pySerial, Arduino)
```

---

## Documentation
- **[User & Field Tuning Guide](docs/USER_AND_TUNING_GUIDE.md)** — Recommended profiles, RF thermal calibration, PLL drift diagnostics, and Intel AC 8260 tuning.
- **[Architecture & Contributor Guide](docs/PROJECT_ARCHITECTURE_AND_AI_GUIDE.md)** — Protocol framing, thread model, and mandatory invariants.
- **[Bug History & Post-Mortems](docs/BUG_HISTORY.md)** — Engineering lessons learned across v4–v7.
- **[Changelog](docs/CHANGELOG.txt)** — Complete version history.

---

## License
Licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [`LICENSE`](LICENSE) and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
