# Wireless Serial Bridge (ESP8266)

**Latency-prioritized ESP8266 wireless serial (COM) bridge for Windows** — a general-purpose wireless replacement for USB-to-UART / FTDI adapters, built for serial tools that time out easily (microcontroller flashing, embedded debugging, industrial PLCs, CNC/telemetry, and automotive ECU tuning from `100` to `2,000,000` baud).

```text
Your PC Software (COM3) ⇄ Wireless Serial Bridge (Windows) ⇄ Wi-Fi ⇄ ESP8266 ⇄ Your Device (MCU / ECU / UART)
```

<p align="center">
  <img src="docs/images/gui_main.png" alt="Wireless Serial Bridge v7.0.0 Main Window" width="760">
</p>

### Why this exists (instead of a generic ESP Wi-Fi serial bridge)
- **Stays under strict `50–100 ms` serial timeouts:** Standard Wi-Fi serial bridges use TCP, which freezes for `200–300 ms` whenever a single Wi-Fi packet glitches. This bridge uses a custom **Reliable UDP (`RUDP`)** transport that recovers dropped packets in milliseconds without losing or reordering bytes.
- **Acts like a real USB-to-serial (FTDI) cable:** Creates a standard Windows `COM#` port so your existing software works unchanged — including automatic mid-session baud rate, parity, and stop-bit changes.
- **Works completely offline:** No router or internet required. Connect straight to the ESP8266's own Wi-Fi, or launch the built-in offline **PC Hotspot** with one click.

---

## Quick Start

### What you need
- An **ESP8266** module (`ESP-01S`, `ESP-12F`, NodeMCU, Wemos D1 Mini, etc.) with clean **3.3 V** power *(do not power an ESP8266 directly from 5 V)*.
- A USB-to-TTL serial adapter **once** for the first flash *(all future firmware updates happen wirelessly over Wi-Fi)*.
- A Windows 10/11 PC.

### Option A — Pre-Built Windows App (Recommended)
1. Download **`Wireless serial bridge v7.exe`** and **`firmware.bin`** from the **[Releases](https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/releases)** page.
2. Flash `firmware.bin` to your ESP8266 (`1 MB+` flash, `dout`, address `0x00000`) using esptool or PlatformIO, then wire ESP to your target serial device (**`TX → RX`**, **`RX → TX`**, **`GND → GND`**).
3. Run **`Wireless serial bridge v7.exe`** as Administrator:
   - Connect your laptop Wi-Fi to **`ESP-01S_Bridge`** (default password `12345678`), or click **PC Hotspot** for strict flashing sessions.
   - Click **Connect to COM** (automatically installs the bundled virtual COM port driver and assigns a `COM#` port).
   - Click **START BRIDGE**, then open your serial software on that `COM#` port.

> **Safe & reversible:** The virtual COM driver (`com0com`) is bundled and installed automatically, and **Low-Latency Wi-Fi Mode** backs up your Windows Wi-Fi settings before changing anything and restores them cleanly when turned off or when you exit.

### Option B — Run from Source
```powershell
pip install -r requirements.txt
python bridge/main_gui.py
```

---

## How It Works (Plain-English Guide)

You do **not** need a networking or RF background to use this bridge — the defaults are already tuned. This quick guide explains what the settings mean and why they matter if you ever troubleshoot lag or interference.

### 1. TCP vs. UDP — Why normal Wi-Fi serial bridges freeze (and how ours doesn't)
When data travels over Wi-Fi, two standard protocols exist:
- **TCP** (used by web browsers and most basic ESP serial bridges) guarantees delivery, but when one Wi-Fi packet gets lost in noisy air, TCP waits **`200–300 ms`** before retrying — and pauses every packet behind it until that retry finishes. Most ECU tools and microcontroller flashers give up after `50–100 ms` and disconnect.
- **UDP** sends packets immediately with zero waiting — fast, but raw UDP doesn't resend lost packets on its own.

**How this bridge solves both:** It runs on **UDP** for speed, then adds its own lightweight reliability layer (**Reliable UDP**):
1. **0 ms backup copy (`N−1 FEC`):** Every packet quietly carries a backup copy of the previous packet (`≤ 128 B`). If one packet is lost in mid-air, the next packet heals it in **0 ms** with zero retry delay.
2. **Millisecond retries (`ARQ`):** If a packet still goes missing, the PC or ESP resends it in **`4–16 ms`** instead of waiting 200+ ms — keeping every byte in exact order so flashes and binary data never corrupt.

### 2. Wi-Fi Modes (`11B` / `11G` / `11N`) & Speeds (`6M` / `12M`) — Why slower is often better
Most people assume "faster Wi-Fi = lower latency." For serial data, the opposite is usually true:
- Even at `115200` baud, a serial link only uses **~0.1 Mbps**. A `6 Mbps` or `12 Mbps` Wi-Fi link is already **50–100× faster** than the serial cable.
- On **Auto** speed, Wi-Fi constantly tries to climb to `54–72 Mbps`, which needs a very clean radio signal. In a garage, lab, or near motors/inverters, high speeds fail more often, forcing retries that cause sudden latency spikes.
- **Locking a modest fixed speed (`12M` or `6M`)** uses simpler, tougher radio signals that punch through noise on the first try.

| Mode | Plain-English Summary | When to use it |
| :--- | :--- | :--- |
| **`11G` at `12M` (Default)** | Modern, low-jitter fixed speed (54 Mbps family locked to 12 Mbps). | **Best all-around default** for ESP Hotspot (`SoftAP`) and normal use. |
| **`11G` at `6M`** | Toughest `11G` signal — cuts wireless retries in weak/noisy environments. | Best if your signal is weak (`< -65 dBm`) or there is heavy interference. |
| **`11N` at `MCS0` / `MCS1`** | Newer Wi-Fi standard (`Station` mode only on ESP8266). | Great when the ESP connects to your **PC Mobile Hotspot**. |
| **`11B`** | Older, slower long-range standard (wider airtime per packet). | Only for extreme distance when `11G 6M` can't reach. |

*(TX Power controls radio loudness: `20.5 dBm` = max reach, `17.0 dBm` = cooler ESP chip and cleaner signal at close range.)*

### 3. Wi-Fi Channels (`1, 6, 11`) & `SoftAP` vs. `PC Hotspot`
- **Wi-Fi Channels** are like highway lanes on the 2.4 GHz band. Channels **`1`**, **`6`**, and **`11`** are the three lanes that don't overlap each other. If many nearby routers share Channel 11, switching the ESP to Channel 6 or 1 moves your link to a quieter lane.
- **ESP Hotspot (`SoftAP`):** The ESP8266 creates its own Wi-Fi network (`ESP-01S_Bridge`) and your laptop joins it. **Easiest setup** — works out of the box.
- **PC Hotspot (`ESP Station`):** Your laptop creates the Wi-Fi hotspot (using the built-in **PC Hotspot** button, even with zero internet) and the ESP joins your laptop. Some laptop Wi-Fi cards (such as Intel AC 8260) briefly pause for ~100 ms every minute when acting as a Wi-Fi *client*, but never pause when acting as the *hotspot* — so **PC Hotspot** gives the lowest worst-case spikes for strict flashing.

### 4. Virtual COM Port (`com0com`) & Low-Latency Wi-Fi Mode
- **Virtual COM Port:** Serial software expects a hardware port like `COM3`. The bundled `com0com` driver creates a paired virtual port (`COM3 ⇄ Bridge`) and forwards baud rate, data bits, parity, stop bits, and DSR connect/disconnect signals in real time so your software behaves identically to a physical USB-FTDI cable.
- **Low-Latency Wi-Fi Mode:** Windows periodically pauses your Wi-Fi card for `100–300 ms` to scan for nearby networks and check location services. Toggling **Low-Latency Wi-Fi: ON** temporarily pauses those background scans and power-saving sleeps during your session, then restores every original setting when turned off or when the app exits.

---

## Inside the App

### Live 60-Second Latency & Jitter Monitor
Click the live telemetry bar (or **Quick Actions → Live Latency Graph**) to watch packet round-trip time in real time. A flat blue line staying well below the dashed red **`40 ms`** line means your wireless link is healthy and safe for strict serial protocols.

<p align="center">
  <img src="docs/images/gui_latency_graph.png" alt="Live 60-Second Latency and Jitter Graph" width="700">
</p>

### Guided RF Settings & 1-Click Wireless Firmware Updates (OTA)
Safe choices are clearly tagged **`[Recommended]`** right inside the dropdowns, and firmware updates upload wirelessly over Wi-Fi in ~3 seconds so you never have to unwire the ESP8266 once installed.

| ESP Wi-Fi & RF Settings | Wireless Firmware Update (OTA) & Diagnostics |
| :---: | :---: |
| ![ESP Wi-Fi & RF Settings](docs/images/gui_settings_wifi.png) | ![Diagnostics and Wireless OTA](docs/images/gui_settings_ota.png) |

---

## Measured Live-Silicon Performance (`v7.0.0`)

**How to read these numbers:** **Median** is a typical packet; **P99 (`1% Worst`)** is the slowest 1 in 100 packets — and **P99 + Max** are what actually decide whether a strict 50 ms serial tool stays connected.

Measured end-to-end on a real **ESP-01S** (hardware UART TX↔RX loopback, `16 B` frames, `115200` baud) paired with an **Intel Dual Band Wireless-AC 8260** Windows 11 laptop over **2-minute continuous runs**:

| Mode | Packets (0 Lost) | Median (ms) | P95 (ms) | P99 (ms) | Max (ms) | `≥ 40 ms` | ESP Retries |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **ESP Hotspot (`SoftAP`)**<br>`11G 12M`, Ch 6, Low-Latency ON | 7,769 / 7,769 | **3.44** | **5.21** | **7.44** | 113.75\* | 6 | **0** |
| **PC Mobile Hotspot (`ESP STA`)**<br>`11N MCS0`, Ch 11 | 7,773 / 7,773 | 3.84 | 8.85 | 15.65 | **36.45** | **0** | **0** |

*\*In SoftAP client mode, Intel AC 8260 firmware performs a private ~51.6 s client dwell (~100–115 ms). Using **PC Mobile Hotspot** (laptop = AP, ESP = STA) eliminates it completely (`max 36.45 ms`, zero `≥ 40 ms` spikes in 2 minutes) — recommended for strict 50 ms flashing or continuous streaming.*

At **9600 baud** (`16 B` frames where raw UART wire + idle gap alone takes `17.9 ms`):
- `11G 12M`: Median `19.61 ms` (**+1.7 ms** total Wi-Fi + PC overhead), P99 `23.42 ms`, `ESP-ARQ = 0`.
- `11G 6M`: Median `19.69 ms`, P99 `23.71 ms`, `ESP-ARQ = 0`, **`−27%` ESP hardware MAC ACK timeouts** (best for noisy RF environments).

---

<details>
<summary><strong>Under the Hood: Deep Engineering & Protocol Specs (click to expand)</strong></summary>

- **4-Tier Reliable UDP Engine (UDP Port 23):**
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
  - Wireless **OTA firmware updater** over TCP Port 24 (`~3 s` upload).
- **Windows Virtual COM & Anti-Jitter Toolkit:**
  - Bundled signed **`com0com` v3.0.0.0** (Windows `Ports (COM & LPT)` class) and **`com0com` v2.2.2.0** (legacy fallback) with full RFC 2217 in-band baud/framing/DSR forwarding (`Auto`, `Whitelist`, and `Force` policies).
  - **Offline-Capable PC Mobile Hotspot (`scripts/pc_hotspot_mode.ps1`):** Hosts a 2.4 GHz Windows Mobile Hotspot with zero internet (auto-creates temporary `*MSLOOP` loopback + local NCSI responder).
  - **Multi-Vendor Low-Latency Wi-Fi Mode (`scripts/wifi_tuning_mode.ps1`):** Snapshots and disables Windows background scans (`autoconfig=no`), Trigger-Start geolocation/WCN/PROSet services (`lfsvc`, `wcncsvc`, `ZeroConfigService`), Wi-Fi Direct virtual adapters, Packet Coalescing, MIMO Power Save, PCIe ASPM, and enables `CTS-to-self` mixed-mode protection — with 1-click full restore.

</details>

---

## Building & Automated Verification

The project includes a 4-gate automated verifier (Python AST checks, PowerShell AST checks, PlatformIO ESP8266 build + `VERSION` parity, and **50 native-C++ + Python functional tests** compiling the real `esp_firmware/src/main.cpp` via MinGW `g++`):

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
│   ├── bridge_engine.py                     # Reliable UDP protocol engine, threads, flight recorder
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
├── docs/                                    # Engineering documentation, screenshots & history
│   ├── images/                              # GUI screenshots embedded in README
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
