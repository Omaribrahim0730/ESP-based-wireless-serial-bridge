# Wireless Serial Bridge (ESP8266)

<p align="center">
  <a href="https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/actions/workflows/ci.yml"><img src="https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/actions/workflows/ci.yml/badge.svg" alt="CI Status"></a>
  <a href="https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/releases/latest"><img src="https://img.shields.io/github/v/release/Omaribrahim0730/ESP-based-wireless-serial-bridge?color=2563eb" alt="Latest Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-green.svg" alt="License: GPL-3.0"></a>
  <img src="https://img.shields.io/badge/Platform-ESP8266%20%2B%20Windows%2010%2F11-0f766e" alt="Platform: ESP8266 + Windows 10/11">
  <img src="https://img.shields.io/badge/Tests-74%20Native%20C%2B%2B%20%26%20Python-1d4ed8" alt="74 Native C++ and Python Tests">
</p>

**Latency-prioritized ESP8266 wireless serial (`COM`) bridge for Windows** — an open-source wireless replacement for USB-to-UART / FTDI cables engineered for serial protocols with strict `50–100 ms` response timeouts (microcontroller & ECU flashing, embedded debugging, industrial PLCs, CNC/telemetry, and live automotive ECU tuning from `100` to `2,000,000` baud).

```mermaid
flowchart LR
    A["Serial App (Virtual COM#)"] <--> B["Windows Bridge App (Python + Win32)"]
    B <--> C["2.4 GHz Wi-Fi (Reliable UDP)"]
    C <--> D["ESP8266 Module (C++ / IRAM MAC Hooks)"]
    D <--> E["Target UART Hardware"]
```

<p align="center">
  <img src="docs/images/gui_main.png" alt="Wireless Serial Bridge Main Window" width="760">
</p>

<p align="center">
  <a href="#measured-live-silicon-performance">Benchmarks</a> &nbsp;·&nbsp;
  <a href="#key-engineering-highlights">Engineering Highlights</a> &nbsp;·&nbsp;
  <a href="#hardware-evolution--wiring">Hardware &amp; PCB Roadmap</a> &nbsp;·&nbsp;
  <a href="#quick-start">Quick Start</a> &nbsp;·&nbsp;
  <a href="#ui--configuration-overview">UI &amp; Settings</a> &nbsp;·&nbsp;
  <a href="#limitations-security--safety">Limitations &amp; Security</a> &nbsp;·&nbsp;
  <a href="#technical-deep-dive-for-engineers">Deep-Dive</a> &nbsp;·&nbsp;
  <a href="#building--automated-verification">Build &amp; CI</a>
</p>

---

## Why This Exists

Most ESP8266 Wi-Fi-to-serial bridges (raw TCP forwarders, `esp-link`, TCP RFC 2217 servers) stream UART bytes over **TCP**. When a single Wi-Fi frame drops in noisy air, TCP stalls for **`200–300 ms`** (`RTO_MIN`) and freezes every later packet behind it — causing strict ECU tools and microcontroller flashers to time out and disconnect.

This project replaces TCP with a custom **Reliable UDP (`RUDP`)** transport, pairs it with **hardware 802.11 MAC-aware retries** on the ESP8266 and **FTDI-like live framing + reversible Windows Wi-Fi anti-jitter tuning** on the PC, and adds an opt-in **Strict Lossless Mode** for flashing critical targets.

> **New to Wi-Fi modes (`11B`/`11G`/`11N`), channels, `N−1 FEC`, or `ARQ`?** See the plain-English **[Wi-Fi, RF & Protocol Basics Guide](docs/WIFI_AND_RF_BASICS.md)** — every technical term is explained without jargon.

---

## Measured Live-Silicon Performance

**How to read these numbers:** **Median** is a typical packet; **P99 (`1% Worst`)** is the slowest 1 in 100 packets — and **`P99` + `Max`** are what decide whether a strict `50 ms` serial tool stays connected.

<p align="center">
  <img src="docs/images/benchmark_comparison.png" alt="Measured End-to-End Round-Trip Latency at 115200 Baud" width="840">
</p>

Measured end-to-end on a real **ESP-01S** (hardware `UART0` TX↔RX loopback, `115200` baud) paired with an **Intel Dual Band Wireless-AC 8260** Windows 11 laptop:

| Mode | Frame / Run | Packets (0 Lost) | Median (ms) | P95 (ms) | P99 (ms) | P99.9 (ms) | Max (ms) | `≥ 40 ms` | ESP Retries |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **PC Mobile Hotspot (`ESP STA`, `v7.0.4`)**<br>`11G 12M`, Ch 6, Low-Latency ON *(post-Hotspot scan lock + PCF/WFD PM OFF)* | `12 B`, 70 s | **7,928 / 7,928** | **3.16** | **4.91** | 10.48 | **13.70** | **18.92** | **0** *(0 ≥ 25 ms)* | 7 *(0.09%)* |
| **ESP Hotspot (`SoftAP`, `v7.0.0`)**<br>`11G 12M`, Ch 6, Low-Latency ON | `16 B`, 2 min | 7,769 / 7,769 | 3.44 | 5.21 | **7.44** | — | 113.75\* | 6 | 0 |

At **`9600` baud** (`16 B` frames where raw UART wire + idle gap alone takes `17.9 ms`):
- `11G 12M`: Median **`19.61 ms`** (**+1.7 ms** total Wi-Fi + PC overhead), P99 **`23.42 ms`**, `0` ESP retries.
- `11G 6M`: Median **`19.69 ms`**, P99 **`23.71 ms`**, **`−27%`** hardware MAC ACK timeouts (toughest modulation for noisy RF).

*\*Honest benchmark notes: In SoftAP client mode, Intel AC 8260 firmware performs a private ~51.6 s client dwell (~100–115 ms); **PC Mobile Hotspot** (laptop = AP, ESP = STA) eliminates both the client dwell and 60-second Windows scans. The two `115200` rows above were captured on different versions/sizes (`12 B`/`70 s` vs. `16 B`/`2 min`; the 4 B UART wire delta is `0.35 ms`). Matched apples-to-apples `v7.0.6+` bench and hot-engine-hood thermal tests are scheduled next (see [Hardware Roadmap](#hardware-evolution--wiring)).*

---

## Key Engineering Highlights

- **Custom 8-Byte Reliable UDP (`RUDP`) with 4-Tier Loss Recovery ([bridge_engine.py](bridge/bridge_engine.py), [main.cpp](esp_firmware/src/main.cpp)):**
  - **Tier 1 — `N−1 FEC` (`0 ms` backup copy):** Every data packet piggybacks a backup copy of the *previous* packet (`seq − 1`, up to `128 B`). If a single Wi-Fi packet drops, the very next packet heals it in **`0 ms`** with zero retry wait.
  - **Tier 2 — `FLAG_NACK` + Static Reorder Buffers:** Out-of-order packets buffer in an `8`-slot static ESP array (zero heap fragmentation) and emit an immediate `NACK` (`1.5 ms` debounce).
  - **Tier 3 — Millisecond `ARQ` (Automatic Repeat Request):** Outlier-clamped RFC 6298 adaptive timer on PC (`10–28 ms` base, capped at `80 ms`) and hardware-MAC-aware retries on ESP (`4–50 ms` on confirmed MAC drop, `11–70 ms` blind fallback).
  - **Tier 4 — Choice of Failure Behavior:** Normal mode self-heals RF fades `< 350 ms` and skips dead holes `≥ 350 ms` so live telemetry never freezes; opt-in **Strict Lossless Mode (ECU Flashing)** disables gap skipping, tombstoning, and silent auto-reconnect — immediately halting both ends (`PKT_RST | FLAG_STRICT_ABORT`) on any unrecoverable loss or ESP UART RX overflow.
- **Linker-Wrapped ESP8266 `IRAM` 802.11 MAC Hooks ([platformio.ini](esp_firmware/platformio.ini), [main.cpp](esp_firmware/src/main.cpp)):**
  - Wraps Espressif `libpp.a` callbacks (`--wrap=lmacProcessTxSuccess`, `lmacProcessAckTimeout`, `lmacProcessTxError`, `wDev_ProcessCollision`) in `IRAM_ATTR` (fast internal RAM) to observe real hardware 802.11 ACK/retry outcomes, tune `AC_BE` `EDCA` (Wi-Fi channel-access backoff timers), force `6 Mbps` OFDM ACKs, and switch fixed data rates live in RAM without rebooting.
- **FTDI-Grade Virtual COM Emulation & Win32 RF Forensics ([com0com_parser.py](bridge/core/com0com_parser.py), [win32_utils.py](bridge/core/win32_utils.py), [wlan_diag.py](bridge/core/wlan_diag.py)):**
  - Parses `com0com`'s local `IOCTL_SERIAL_LSRMST_INSERT` framing events (live baud `100–2,000,000`, parity, data/stop bits, DSR open/close) even across 1-byte split reads, paired with thread-local `OVERLAPPED` `WriteFile`, `timeBeginPeriod(1)`, and an idle-aware ESP `TSR` (Transmitter Shift Register) drain state machine so slow `100–1200` baud switches never corrupt the final byte or trip the watchdog.
  - Direct `wlanapi.dll` bindings + real-time packet-signature detectors flag **Off-Channel Scans (`SCAN`)**, **NIC RX Freezes (`RX_FRZ`)**, **Power-Save Wakeups (`PM_SLP`)**, **Low ESP RAM / Fragmentation**, and **ESP UART0 RX Overflows (`Serial.hasOverrun()`)** live in the log and graph.
- **Deterministic Native C++ Host Testing & Real Post-Mortem Discipline ([tests/](tests/), [BUG_HISTORY.md](docs/BUG_HISTORY.md)):**
  - Compiles the **actual production `esp_firmware/src/main.cpp`** into a 64-bit Windows DLL via MinGW `g++` against a mock ESP8266 SDK (`tests/mock_sdk/`) to run **74 deterministic & chaos/fuzz end-to-end tests** (covering 65535 sequence wraparound, 120 ms blackouts, mid-OTA TCP drop deadlocks, backpressure, strict abort paths, and 900+ randomized UDP/TCP fuzz inputs) automatically in GitHub Actions CI.

### ESP8266 Firmware Resource Budget (`v7.0.6`, `pio run -t size`)

| Resource | Usage | Total Available | Notes |
| :--- | ---: | ---: | :--- |
| **Flash (`.text` / `firmware.bin`)** | `324,336 B` (`31.7%`) | `1,048,576 B` (`1 MB`) | Fits comfortably in dual-slot wireless OTA (`~499 KB` per slot) |
| **Static DRAM (`.data` + `.bss`)** | `41,024 B` (`50.1%`) | `81,920 B` (`80 KB`) | Includes static `txWindow[16]`, `rxReorderBuf[8]`, `2,048 B` UART TX ring, lwIP pools |
| **Boot-Allocated UART0 RX Ring** | `4,096 B` (`5.0%`) | Allocated once in `setup()` | Zero runtime heap fragmentation; absorbs `~645 ms` @ `115200` baud with `30 ms` blackout coalescing |
| **Runtime Heap + Stack Headroom** | `~36,800 B` | Shared w/ stack, Wi-Fi & OTA | Live `free_heap`, 10 Hz `min_heap`, and `max_free_block` streamed in 24 B `PKT_PONG` (warns `< 12 KB` / `< 6 KB` block) |

---

## Hardware Evolution & Wiring

### Custom Hardware Journey (`Rev 0 → Rev 3` Roadmap)

| Revision | Hardware Design | Result & Lessons Learned |
| :--- | :--- | :--- |
| **Rev 0** | **HC-05 Bluetooth SPP** | Failed badly — Bluetooth SPP latency spikes and buffer jitter repeatedly broke strict automotive ECU timeouts. |
| **Rev 1** | **ESP8266 Dev Board + `7805` Linear Regulator + Level Shifter** | Proved the Wi-Fi bridge concept reliably, but physically bulky and required `≥ 7 V` input due to `7805` dropout/heat. |
| **Rev 2 *(Current Build)*** | **Custom PCB (`ESP-01S`)**: `Buck360` step-down converter, **active MOSFET polarity-agnostic rectifier (`< 0.1 V` forward drop)** for **`4.5–25 V` either polarity**, physical **TX/RX pin-swap button**, and **`BSS138`** MOSFET level shifter | Daily bench & vehicle prototype — plugs safely into 5 V USB, 12 V cars, or 24 V trucks regardless of polarity, swaps TX/RX on the fly for different ECU connectors, and runs all live benchmarks above. |
| **Rev 3 *(In Design — Future Roadmap)*** | **95% SMD 2-Layer PCB (`ESP-12E`)**: **Digital buffer IC** for TX/RX pin-swapping & line-drive current boosting, **RF-grade low-noise 3.3 V regulator**, and much smaller footprint | *Not yet manufactured.* Planned additions to this repo once fabricated: KiCad schematics/renders, PCB bench photos, matched `v7.0.6+` apples-to-apples benchmarks, and **hot engine-hood thermal endurance tests** (70–85 °C crystal drift & RF stability). |

### Wiring & Supported ESP8266 Boards (`UART0` Only)

<p align="center">
  <img src="docs/images/wiring_esp01s.png" alt="ESP-01S UART0 Wiring and Power Reference" width="840">
</p>

- **Verified hardware:** Developed and silicon-tested on **ESP-01S (1 MB flash)**.
- **Other 1 MB+ ESP8266 boards (`ESP-12F`, `ESP-12E`, NodeMCU, Wemos D1 Mini):** Supported (`dout` flash mode).
  - **Dev boards with onboard `A0` divider (NodeMCU / Wemos D1 Mini):** Uncomment `-D DISABLE_ADC_VCC` in [platformio.ini](esp_firmware/platformio.ini) and rebuild so the `A0` resistor divider cannot skew boot-time `VDD33` PA calibration; also isolate the onboard USB-UART chip when wiring `UART0` (`GPIO1`/`GPIO3`) to target hardware.
  - **Legacy 512 KB ESP-01:** Runs over **USB-to-TTL only (no wireless OTA)** if recompiled with `board = esp01`, `board_build.ldscript = eagle.flash.512k.ld`, and `board_build.f_flash = 40000000L`.

### Onboard Status LED Patterns (`ESP-01S` `GPIO2`)

| LED Pattern | Meaning |
| :--- | :--- |
| **Solid ON** | Active UDP bridge session (Port 23) or TCP control client (Port 24) connected |
| **Slow blink (`1.0 s`)** | Idle in SoftAP mode — broadcasting hotspot and ready |
| **Medium blink (`0.5 s`)** | Connected to router / PC Hotspot in Station (`STA`) mode — ready |
| **Fast blink (`150 ms`)** | Station (`STA`) mode searching / associating to target AP |
| **Double-blink** *(2 quick flashes / s)* | Fallback SoftAP active (target AP absent `> 25 s`; probing every `10–20 s` to rejoin) |
| **Rapid blink (`50 ms` / 10 Hz)** | Wireless OTA firmware update in progress |

---

## Quick Start

### Option A — Pre-Built Windows App (Recommended)
1. Download **`Wireless serial bridge v7.exe`** and **`firmware.bin`** from **[Releases](https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/releases)**.
2. Flash `firmware.bin` once via USB-to-TTL (`1 MB+`, `dout`, address `0x00000`), then wire `UART0` (`GPIO1 TX → Target RX`, `GPIO3 RX ← Target TX` via 3.3 V shifter if 5 V, `GND ↔ GND`). All future updates happen wirelessly over Wi-Fi OTA.
3. Double-click **`Wireless serial bridge v7.exe`** *(automatically requests Administrator rights via UAC for `com0com` and Windows Wi-Fi tuning)*:
   - **Plug-and-Play (ESP SoftAP):** Join Windows Wi-Fi **`ESP-01S_Bridge`** (default pass `12345678` — change it in Settings) → optionally enable **Low-Latency Wi-Fi** → click **Connect to COM** *(installs bundled `com0com` and creates a virtual `COM#` port)* → click **START BRIDGE** → open your serial software on `COM#`.
   - **Strict `50 ms` Flashing (PC Mobile Hotspot):** Turn **PC Hotspot ON** + **Low-Latency Wi-Fi ON** *(if already on Wi-Fi, turn Low-Latency ON first to avoid a second Hotspot restart)* → optionally enable **Strict Lossless Mode** → **Connect to COM** → **START BRIDGE** *(auto-discovers the ESP's `192.168.137.x` IP)* → open your flasher on `COM#`.

### Option B — Run from Source
Open **PowerShell as Administrator** *(required for `com0com` and Wi-Fi tuning scripts)*:

```powershell
pip install -r requirements.txt
python bridge/main_gui.py
```

---

## UI & Configuration Overview

<p align="center">
  <img src="docs/images/gui_latency_graph.png" alt="Live 60-Second Latency and Forensic Event Graph" width="660">
</p>

All configuration is grouped into **5 Settings Tabs** plus **Quick Actions ▾** (Live Data Rate, Flush, Reset/Query ESP, Wi-Fi Scan Unlock, and Strict Lossless Mode). Click any tab guide in **[docs/SETTINGS_REFERENCE.md](docs/SETTINGS_REFERENCE.md)** for full-size screenshots and option-by-option details:

| Connection & PC Hotspot | Serial Framing & Strict Mode |
| :---: | :---: |
| <img src="docs/images/gui_settings_connection.png" alt="Connection Tab" width="380"> | <img src="docs/images/gui_settings_framing.png" alt="Serial Framing Tab" width="380"> |
| **ESP Wi-Fi & Live RF Tuning** | **Low-Latency Wi-Fi & OTA** |
| <img src="docs/images/gui_settings_wifi.png" alt="ESP Wi-Fi Tab" width="380"> | <img src="docs/images/gui_settings_lowlat.png" alt="Low-Latency Wi-Fi Tab" width="380"> |

---

## Limitations, Security & Safety

- **Control Lines (`TX`/`RX`/`GND` + `DSR` only):** Hardware **`DTR`**, **`RTS`**, **`CTS`**, and Win32 **`SetCommBreak`** are not forwarded. Flashers needing `DTR`/`RTS` auto-reset require pressing the target's reset/boot button manually; K-line wake-up works via `360 baud 0x00` emulation.
- **350 ms Gap-Skip vs. Strict Lossless Mode:** In Normal mode, gaps `≥ 350 ms` advance past the missing hole (`[WARN]` + `SeqSkips`) so live dashboards do not deadlock. When flashing critical targets, enable **Strict Lossless Mode** so any unrecoverable gap, ESP UART RX overflow, or link drop halts the bridge immediately (`PKT_RST | FLAG_STRICT_ABORT`) with zero silent byte skipping or auto-reconnect.
- **Network Security (WPA2 Isolation):** Ports `23` (data) and `24` (admin/OTA) have no application-layer authentication — change the default `12345678` SoftAP password and use private WPA2 links only (see **[SECURITY.md](SECURITY.md)**).
- **SDK Coupling & Hardware Scope:** Firmware linker wraps pin `platform = espressif8266@4.2.1` in `platformio.ini`. Live silicon benchmarks are verified on **ESP-01S + Intel AC 8260**; Windows tuning supports Intel, Realtek, Qualcomm, MediaTek, and Broadcom adapters with crash-safe backup/restore in `%LOCALAPPDATA%\WirelessSerialBridgeV6\`.

---

## Technical Deep-Dive (For Engineers)

<details>
<summary><strong>1. Reliable UDP Wire Protocol, Reorder Buffers, Backpressure & Strict Mode</strong></summary>

Every Port 23 datagram begins with an **8-byte little-endian header** (`UllHeader` / `struct.Struct('<BBHHBB')`), followed by `[prev_data (0..128 B)][curr_data (0..256 B)]`:

| Byte(s) | Field | Purpose |
| :---: | :--- | :--- |
| `0` | `magic` | Sync constant (`0xA5`) |
| `1` | `pkt_type` | `PKT_SYN`, `PKT_SYN_ACK`, `PKT_DATA`, `PKT_ACK`, `PKT_PING`, `PKT_PONG`, `PKT_UART_SET`, `PKT_UART_ACK`, `PKT_RST` |
| `2–3` | `seq` | 16-bit wrapping sequence number (signed modular `seq_diff`) |
| `4–5` | `ack` | Cumulative sequence number of last in-order packet delivered |
| `6` | `prev_len` | Optional piggybacked length of `seq − 1` (`0..128 B` for Tier 1 `N−1 FEC`) |
| `7` | `flags` | `FLAG_NACK` (`0x01`), `FLAG_STRICT_MODE` (`0x02`), `FLAG_STRICT_ABORT` (`0x04`), `FLAG_FAST_UART` (`0x08`), `FLAG_RETRY_MASK` (`0x70`), `FLAG_DUP_ACK` (`0x80`) |

```mermaid
flowchart LR
    subgraph PC["Windows Bridge Engine"]
        PCTX["PC TX Reader (256 B slices, TX_WINDOW_HIGH=8)"]
        PCRX["PC Reorder Buffer + 350 ms Gap / Strict Abort"]
    end
    subgraph AIR["UDP Port 23 (8 B Header + N-1 FEC)"]
        UP["PC -> ESP: PKT_DATA (seq, prev N-1)"]
        DOWN["ESP -> PC: PKT_DATA (seq, prev N-1)"]
    end
    subgraph ESP["ESP8266 Firmware"]
        ESPRX["ESP 8-Slot Static Reorder Buffer"]
        RING["2,048 B UART TX Ring (Backpressure)"]
        ESPTX["4 KB UART RX + 30 ms Blackout Coalescer + 16-Slot TX Window"]
    end
    PCTX --> UP --> ESPRX --> RING
    ESPRX -. "PKT_ACK / FLAG_NACK / PKT_RST" .-> PCTX
    ESPTX --> DOWN --> PCRX
    PCRX -. "PKT_ACK / FLAG_NACK / PKT_RST" .-> ESPTX
```

- **Zero-Byte Flush Tombstones:** Purging unacked slots zeroes payload length without deleting sequence numbers, avoiding phantom 350 ms holes.
- **Bidirectional Backpressure:** ESP refuses packets when `uartTxSpace() < len` without advancing `rxExpectedSeq`; PC `tx_thread` pauses reading `CNG1` at `TX_WINDOW_HIGH = 8`, naturally blocking the serial app's Win32 `WriteFile` like a physical FTDI adapter.
- **Strict Lossless Mode:** Negotiated on `PKT_SYN` / `PKT_SYN_ACK` (`FLAG_STRICT_MODE`). On any 350 ms gap, gross desync (`> 40`), ESP TX expiry (`≥ 1.0 s`), ESP UART RX overflow (`Serial.hasOverrun()`), PC stale serial write (`> 2.0 s`), or mid-stream link drop, both sides emit `PKT_RST | FLAG_STRICT_ABORT` (with 1-byte reason code) and halt with zero silent reconnect.

</details>

<details>
<summary><strong>2. ESP8266 Firmware: IRAM MAC Hooks, Coalescer, Thermal Calibration & OTA Safety</strong></summary>

- **IRAM MAC Hooks (`libpp.a`):** `--wrap=lmacProcessTxSuccess`, `lmacProcessAckTimeout`, `lmacProcessTxError`, and `wDev_ProcessCollision` execute in `IRAM_ATTR` and feed IRQ-atomic `readEspMacSnapshot()`. Confirmed MAC drops accelerate retries (`4 → 7 → 11 → 18 → 30 → 50 ms`; blind fallback `11 → 11 → 16 → 26 → 42 → 70 ms`), while confirmed clean HW ACKs hold off retry-0 to `16 ms` to prevent duplicate storms.
- **Radio & EDCA Tuning:** `AC_BE` EDCA (`AIFS=1, cwMin=3, cwMax=63`), forced `6 Mbps` OFDM ACKs, `MAC_RETRY = 15`, and live RAM-only Data Rate / TX Power switching within the active PHY mode.
- **4 KB UART RX & Coalescing:** `UART_RX_BUF_SIZE = 4096` + baud-aware single-frame coalescer (`140..2400 µs` idle gap). During sustained stalls (`activeSlots >= 3`), blackout coalescing packs up to `256 B` / `30 ms` per slot and flushes immediately once ACKs drain `activeSlots` to `<= 2`. Non-blocking TSR drain supports `100` to `2,000,000` baud safely without tripping the WDT.
- **Thermal RF & Health Telemetry:** `RF_PRE_INIT()` runs full boot `RF_CAL` + `freq_trace_enable` (`160 MHz` active crystal PLL tracking) + boot `VDD33` PA compensation. `PKT_PONG` (24 B `PONG_FULL_TELEM_STRUCT`) streams live RSSI, noise floor, HW MAC counters, `free_heap`, 10 Hz `min_heap`, `max_free_block`, and `rx_overruns` (`Serial.hasOverrun()`).
- **STA Recovery & OTA Safety:** Temporarily clears fixed-rate locks during association/fallback probes (`8 s` retry, `20–25 s` Fallback SoftAP, `10–20 s` rejoin probe), and `abortOtaIfActive()` unconditionally cleans up interrupted or `> 10 s` stalled OTA sessions so `isOtaMode` can never deadlock Port 23/24/2424.

</details>

<details>
<summary><strong>3. Windows Engine, Win32 I/O, Forensic Detectors & Anti-Jitter Scripts</strong></summary>

- **Virtual COM & Overlapped I/O:** Dual bundled signed `com0com` (`v3.0.0.0` `Ports (COM & LPT)` default + `v2.2.2.0` fallback), `IOCTL_SERIAL_LSRMST_INSERT` parser, `timeBeginPeriod(1)`, `IP_TOS = 0x00` (`AC_BE`), thread-local `OVERLAPPED` `WriteFile` with partial-offset resumption, and native `iphlpapi.dll` `GetAdaptersAddresses` multi-subnet UDP 2424 discovery (`~18 ms`).
- **Forensic WLAN Diagnostics:** Direct `wlanapi.dll` bindings + packet-signature detectors (`SCAN`, `RX_FRZ`, `PM_SLP`, `OS/DISK`), plus `scripts/pc_hotspot_mode.ps1` (offline `*MSLOOP` + local NCSI responder + post-Hotspot `autoconfig=no` lock) and `scripts/wifi_tuning_mode.ps1` (13 multi-vendor adapter/OS controls via single-transaction `INetCfg` COM + crash-safe backup/restore).

</details>

<details>
<summary><strong>4. Network Ports & TCP Port 24 Admin / OTA Command Reference</strong></summary>

| Port | Protocol | Purpose |
| :---: | :---: | :--- |
| **`23`** | UDP | Real-time RUDP data, `PKT_UART_SET`/`ACK`, 24 B `PKT_PING`/`PONG` telemetry, `DUP_ACK` (`0.1 ms` `Δt_esp`), `PKT_RST \| FLAG_STRICT_ABORT` |
| **`24`** | TCP | Out-of-band ASCII admin channel, live RF changes, async Wi-Fi scans, wireless binary OTA |
| **`2424`** | UDP | Broadcast discovery (`DISCOVER_ESP_BRIDGE`) |

**Key TCP Port 24 Commands:** `QUERY`/`STATUS`, `VER`, `PING`, `SCAN_WIFI`, `VCC_MON 0|1`, `FLUSH`, `SET_LIVE_RF <rate> <power>`, `ACK6M 0|1`, `MAC_RETRY <5..20>`, `ESP_TOS <0..255>`, `COALESCE_MODE 0|1`, `AC_TUNE <aifs> <cwMin> <cwMax>`, `SET_PHY`, `SET_WIFI_MODE`, `SET_AP_CFG`, `SET_STA_CFG`, `SAVE_CONFIG`, `RESTART`, `FACTORY_RESET`, `OTA_START <size> [WIPE]`, `OTA_ABORT`.

</details>

---

## Project Evolution (`v1 → v7`)

| Milestone | Key Shift |
| :--- | :--- |
| **Pre-v4 (`esp-link` / HC-05)** | Explored HC-05 Bluetooth SPP and `jeelabs/esp-link`; hit Bluetooth jitter and TCP `200–300 ms` retransmit stalls under strict ECU timeouts. |
| **v4 – v5 (Custom TCP Bridge + GUI)** | Built dedicated Windows virtual COM bridge + ESP firmware (`com0com`, dynamic framing, OTA) — still bounded by TCP head-of-line blocking. |
| **v6 (Custom Reliable UDP `RUDP`)** | Replaced Port 23 TCP with 8-byte RUDP, `N−1 FEC`, `FLAG_NACK`, `com0com` `LSRMST` framing, native C++ mock-SDK test suite, and Low-Latency Wi-Fi Mode. |
| **v7.0.0 – v7.0.8 (MAC Forensics, Strict Mode & Hardware QA)** | Added IRAM `libpp.a` MAC hooks & MAC-aware ARQ, post-Hotspot scan locking (`Max 18.92 ms` across `7,928` frames), mid-OTA deadlock fix, `4 KB` ESP RX + `30 ms` blackout coalescer, live RAM/fragmentation & `Serial.hasOverrun()` alerts, **Strict Lossless Mode** for ECU flashing, randomized chaos/fuzz suite, and 3-round live-hardware QA hardening. |

---

## Building & Automated Verification

Every push to `main` runs the 4-gate verifier automatically in **[GitHub Actions CI](.github/workflows/ci.yml)** (Python AST, PowerShell AST, PlatformIO ESP8266 build + `VERSION` parity, and **74 deterministic & chaos/fuzz Python + native-C++ tests** compiling `esp_firmware/src/main.cpp` via MinGW `g++` against `tests/mock_sdk/`). *Real RF/Wi-Fi latency and 500+ KB live-silicon chaos soaks are verified separately on live ESP-01S hardware.*

```powershell
# Run all 4 pre-ship gates locally (compiles firmware, syncs firmware.bin, runs all 74 tests)
python tools/verify_release.py --sync-fw

# Package standalone Windows executable -> dist\Wireless serial bridge v7.exe
.\build.bat
```

**Prerequisites:** Python 3.10+ (`pip install -r requirements.txt`), [PlatformIO CLI](https://platformio.org/), and MinGW-W64 `g++`.

---

## Repository Layout & Documentation

```text
├── bridge/                  # Windows Python bridge (GUI, RUDP engine, com0com, Win32 I/O, wlanapi)
├── esp_firmware/            # PlatformIO ESP8266 C++ firmware (IRAM MAC hooks, OTA, firmware.bin)
├── drivers/                 # Signed Windows com0com virtual COM drivers (v3.0.0.0 & v2.2.2.0)
├── scripts/                 # Reversible Windows Low-Latency Wi-Fi & offline PC Hotspot scripts
├── tools/                   # 4-gate verifier, SemVer bumper, loopback & timeline forensic CLIs
├── tests/                   # 74 automated & chaos/fuzz tests + MinGW native C++ ESP mock SDK harness
├── docs/                    # Architecture, Settings/RF guides, bug post-mortems & visuals
├── .github/workflows/ci.yml # Automated 4-gate Windows CI workflow
├── build.bat                # One-command firmware build + PyInstaller packager
└── VERSION                  # Single authoritative SemVer string
```

- **[System Architecture & Hard Invariants](docs/ARCHITECTURE.md)** — Wire structs, thread/lock model, and non-negotiable invariants.
- **[Configuration Reference (All 5 Tabs)](docs/SETTINGS_REFERENCE.md)** — Full-size screenshots and option-by-option reference.
- **[Wi-Fi, RF & Protocol Basics](docs/WIFI_AND_RF_BASICS.md)** — Plain-English glossary (`N−1 FEC`, `ARQ`, `P99`, `EDCA`) and complete `11B`/`11G`/`11N` speeds table.
- **[User & Field Tuning Guide](docs/USER_AND_TUNING_GUIDE.md)** — Scenario presets, RF thermal calibration, and crystal drift diagnostics.
- **[Bug History & Post-Mortems](docs/BUG_HISTORY.md)** — Engineering root-cause registry of solved Wi-Fi, Win32, and firmware edge cases.
- **[Changelog](docs/CHANGELOG.txt)** · **[Security Policy](SECURITY.md)** · **[Contributing](CONTRIBUTING.md)** · **[Third-Party Notices](THIRD_PARTY_NOTICES.md)**

---

## License

Licensed under the **GNU General Public License v3.0** — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
