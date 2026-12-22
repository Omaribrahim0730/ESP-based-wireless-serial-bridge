# Wireless Serial Bridge (ESP8266)

**Latency-prioritized ESP8266 wireless serial (COM) bridge for Windows** — a general-purpose wireless replacement for USB-to-UART / FTDI adapters, built for serial tools that enforce strict response timeouts (microcontroller flashing, embedded debugging, industrial PLCs, CNC/telemetry, and automotive ECU tuning from `100` to `2,000,000` baud).

```mermaid
flowchart LR
    A["Serial App (Virtual COM#)"] <--> B["Windows Bridge App"]
    B <--> C["2.4 GHz Wi-Fi (Reliable UDP)"]
    C <--> D["ESP8266 Module"]
    D <--> E["Target UART Hardware"]
```

<p align="center">
  <img src="docs/images/gui_main.png" alt="Wireless Serial Bridge Main Window" width="760">
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> &nbsp;·&nbsp;
  <a href="#how-it-works">How It Works</a> &nbsp;·&nbsp;
  <a href="#configuration-reference-all-5-settings-tabs--quick-actions">Settings Reference</a> &nbsp;·&nbsp;
  <a href="#measured-live-silicon-performance">Benchmarks</a> &nbsp;·&nbsp;
  <a href="#limitations-security--safety">Limitations &amp; Security</a> &nbsp;·&nbsp;
  <a href="#quick-troubleshooting">Troubleshooting</a> &nbsp;·&nbsp;
  <a href="#technical-deep-dive-for-engineers--contributors">Technical Deep-Dive</a> &nbsp;·&nbsp;
  <a href="#building--automated-verification">Build &amp; Test</a>
</p>

## How This Differs From Other Wi-Fi Serial Bridges
Most ESP8266 Wi-Fi-to-serial projects (transparent TCP bridges, ESP-Link, raw-socket forwarders) treat UART data like a bulk TCP byte stream. That works for interactive terminals, but breaks strict request-response protocols:

- **Reliable UDP instead of TCP:** Standard TCP bridges stall for `200–300 ms` whenever a single Wi-Fi packet glitches (waiting on TCP's retransmission timer and blocking all later packets behind it). This bridge runs a custom **Reliable UDP (`RUDP`)** transport that heals single drops in **`0 ms`** (via N−1 FEC) or **`4–16 ms`** on first retry (backing off up to `50–80 ms` across consecutive multi-packet drops) — keeping typical and tail latency well below strict `50–100 ms` serial timeouts, with zero lost or reordered bytes across RF fades under `350 ms`.
- **FTDI-like live framing without TCP stalls:** Raw TCP bridges require manually fixing one static baud rate, while TCP-based RFC 2217 bridges (`ser2net`, ESP-Link RFC 2217) still suffer TCP head-of-line stalls. Here, the bundled `com0com` virtual COM driver forwards live baud-rate, parity, data-bit, stop-bit, and DSR open/close events locally via `IOCTL_SERIAL_LSRMST_INSERT`, and the bridge synchronizes them in-sequence over UDP (`PKT_UART_SET`) automatically.
- **Built for offline & noisy RF environments:** Works with zero router or internet (connect directly to the ESP8266 hotspot, or launch the built-in offline **PC Mobile Hotspot**), lets you lock fixed low-jitter Wi-Fi modulation rates live in RAM without rebooting, and includes a reversible **Low-Latency Wi-Fi Mode** (with crash-recovery backup) that pauses Windows background scans and adapter power saving.

---

## Hardware & Requirements

### Supported ESP8266 Hardware
- **Verified hardware:** Developed and silicon-tested on **ESP-01S (1 MB flash)**.
- **Other ESP8266 boards (`1 MB+` flash):** Other 1 MB+ modules and boards (`ESP-12F`, NodeMCU, Wemos D1 Mini, etc.) should work with the same firmware (`dout` flash mode). Two hardware notes to keep in mind:
  - **ADC / `A0` (`TOUT`) pin caveat on dev boards:** The pre-built `esp01_1m` binary enables `ADC_MODE(ADC_VCC)` and runs a boot-time `VDD33` rail check to compensate the RF PA TX-power table (`system_phy_set_tpw_via_vdd33()`), which expects `TOUT`/`A0` to be **floating** (true on bare `ESP-01S` / `ESP-12F`). On dev boards with an onboard `A0 → GND` voltage divider (such as NodeMCU or Wemos D1 Mini), that divider loads `TOUT` and can skew the boot `VDD33` reading and PA calibration — uncomment `-D DISABLE_ADC_VCC` in `esp_firmware/platformio.ini` and rebuild if using a board with a wired `A0` divider.
  - **Legacy 512 KB ESP-01 modules:** The pre-built `esp01_1m` `firmware.bin` and **wireless OTA require `≥ 1 MB` flash** (OTA needs two ~322 KB slots). A legacy 512 KB ESP-01 can still run the firmware over **USB-to-TTL only (no OTA)** if recompiled with `board = esp01`, `board_build.ldscript = eagle.flash.512k.ld` (`487 KB` sketch space), and `board_build.f_flash = 40000000L` *(note: legacy blue-PCB ESP-01 wires its blue LED to GPIO1/TX instead of GPIO2 and requires external pull-ups on `EN`/`GPIO0`/`GPIO2`)*.

### Bare Modules vs. Development Boards & UART Pinout
- **UART Pinout (`UART0` only):** The ESP8266 has two hardware UARTs (`UART0` and TX-only `UART1` on `GPIO2`). This firmware uses **`UART0` (`Serial`)** exclusively (`UART1` is unused):
  - **`GPIO1` (`TXD0` / `TX`)** → Target `RX`
  - **`GPIO3` (`RXD0` / `RX`)** → Target `TX`
  - **`GND`** → Target `GND`
- **Bare modules (`ESP-01S`, `ESP-12F`):** Do **not** include a voltage regulator or USB port. Supply clean **3.3 V** from an external regulator *(never power directly from 5 V)*, tie `EN`/`CH_PD` to `3.3 V` for normal boot (pull `GPIO0` to `GND` only during initial serial flashing), and use a USB-to-TTL adapter **once** for the first flash *(all later updates happen wirelessly over Wi-Fi via OTA)*.
- **Development boards (`NodeMCU`, `Wemos D1 Mini`):** Include an onboard **3.3 V regulator** and **USB-to-serial chip** for initial flashing — no separate USB-to-TTL flasher needed. Because the onboard USB chip is wired to `UART0` (`GPIO1`/`GPIO3`), power the board without USB data fighting `UART0` (or isolate the onboard USB-UART bridge) when connecting to target hardware.
- **UART Logic Levels (All ESP8266 Boards):** ESP8266 `GPIO1`/`GPIO3` pins are **3.3 V logic**. If your target ECU, PLC, or microcontroller uses **5 V TTL UART**, place a 3.3 V level shifter (or simple voltage divider) on the line feeding ESP `RX` (`GPIO3`).

### Onboard Status LED Patterns (`ESP-01S` `GPIO2`)
| LED Pattern | Meaning |
| :--- | :--- |
| **Solid ON** | Active UDP bridge session (Port 23) or TCP control client (Port 24) connected |
| **Slow blink (`1.0 s`)** | Idle in SoftAP mode — broadcasting hotspot and ready |
| **Medium blink (`0.5 s`)** | Connected to router / PC Hotspot in Station (`STA`) mode — ready |
| **Fast blink (`150 ms`)** | Station (`STA`) mode searching / associating to target AP |
| **Double-blink** *(2 quick flashes / sec)* | Fallback SoftAP active (target AP absent `> 25 s`; probing every `10–20 s` to rejoin) |
| **Rapid blink (`50 ms` / 10 Hz)** | Wireless OTA firmware update in progress |

### PC Requirements
- Windows 10 or Windows 11 (64-bit) with Administrator privileges (needed by the virtual COM driver and Windows Wi-Fi tuning).

---

## Quick Start

### Option A — Pre-Built Windows App (Recommended)
1. Download **`Wireless serial bridge v7.exe`** and **`firmware.bin`** from the **[Releases](https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/releases)** page.
2. Flash `firmware.bin` to your ESP8266 (`1 MB+` flash, `dout`, address `0x00000`) using esptool or PlatformIO, then wire ESP **`UART0`** to your target serial device (**`GPIO1 / TX → Target RX`**, **`GPIO3 / RX → Target TX`**, **`GND → Target GND`**).
3. Double-click **`Wireless serial bridge v7.exe`** *(it automatically requests Administrator rights via Windows UAC)*:
   - **Recommended Startup Order (ESP SoftAP):** Connect Windows Wi-Fi to **`ESP-01S_Bridge`** (default password `12345678` — change it in Settings) → turn **Low-Latency Wi-Fi ON** *(optional, ~6.5 s)* → click **Connect to COM** → click **START BRIDGE** → open your serial app on the assigned `COM#` port.
   - **Recommended Startup Order (PC Mobile Hotspot — best for strict `50 ms` flashing):** If laptop Wi-Fi is currently disconnected, turn **PC Hotspot ON** first, then **Low-Latency Wi-Fi ON** *(if already connected to any Wi-Fi, turning **Low-Latency Wi-Fi ON** first and **PC Hotspot ON** second avoids a second Hotspot restart and saves ~20 s)* → click **Connect to COM** → click **START BRIDGE** *(auto-discovery catches the ESP's `192.168.137.x` IP automatically)* → open your serial app on `COM#`.
   - On first run, **Connect to COM** installs the bundled `com0com` virtual serial driver and **creates and assigns a new virtual `COM#` port** (the exact number varies by PC and is shown in the top status bar). Always click **Connect to COM** and **START BRIDGE** *before* opening your serial software.

> **Safe, reversible & crash-resilient:** The virtual COM driver (`com0com`) is bundled and managed automatically. **Low-Latency Wi-Fi Mode** and **PC Hotspot** snapshot all original Windows settings to `%LOCALAPPDATA%\WirelessSerialBridgeV6\` before changing anything, restore them automatically on Disable or app exit, and detect/recover any stranded state automatically on next launch if Windows crashes or loses power.

### Option B — Run from Source
Open **PowerShell as Administrator** *(required — `com0com` driver/port management and Windows Wi-Fi tuning will fail without elevation)*:

```powershell
pip install -r requirements.txt
python bridge/main_gui.py
```

---

## How It Works

You do **not** need a networking or RF background to use this bridge — the defaults are ready out of the box. This short guide explains the concepts behind the settings so you know what to adjust if you ever encounter interference or strict timeouts.

### 1. TCP vs. UDP — Why normal Wi-Fi serial bridges freeze
When data travels over Wi-Fi, two standard transport protocols exist:
- **TCP** (used by web browsers and most basic ESP serial bridges) guarantees delivery, but when one Wi-Fi packet gets lost in noisy air, TCP waits **`200–300 ms`** before retrying — and freezes every packet behind it until that retry finishes. Strict ECU tools and microcontroller flashers give up after `50–100 ms` and disconnect.
- **UDP** sends packets immediately with zero waiting — fast, but raw UDP does not resend lost packets on its own.

**How this bridge solves both:** It runs on **UDP** for immediate transmission, then adds its own lightweight reliability layer (**Reliable UDP**):
1. **0 ms backup copy (`N−1 FEC`):** Every packet carries a backup copy of the previous packet (`≤ 128 B`). If a single Wi-Fi packet is lost, the very next packet heals it in **0 ms** with zero retry wait.
2. **Millisecond retries (`ARQ`):** If a packet is still missing, the PC or ESP resends it on a `4–16 ms` first-retry schedule (backing off up to `50–80 ms` on repeated consecutive drops) instead of waiting `200+ ms`, delivering bytes strictly in order across RF fades under `350 ms`.

### 2. 2.4 GHz Wi-Fi Modes (`11B` / `11G` / `11N`) & All Supported Speeds
The ESP8266 operates on the **2.4 GHz** band, which has **3 common Wi-Fi modes**: **`802.11b` (`11B`)**, **`802.11g` (`11G`)**, and **`802.11n` (`11N`)**. *(Newer 5 GHz / 6 GHz modes such as `802.11a`, `11ac`, and `11ax` do not exist on ESP8266 hardware.)*

**Why slower fixed speeds often give lower latency than `Auto`:**
- Even at `115200` baud, a serial link only uses **~0.1 Mbps**. A `6 Mbps` or `12 Mbps` Wi-Fi link is already **50–100× faster** than the serial cable.
- On **`Auto`** speed, Wi-Fi tries to climb up to `54–72 Mbps` using delicate high-order modulation (`64-QAM`) that fails easily in noisy garages, labs, or near motors/ignition systems — causing retries and sudden latency spikes.
- Locking a **fixed low-to-medium speed** uses tougher modulation (`BPSK` / `QPSK`) that succeeds on the first try.

| Wi-Fi Mode | ESP Support | Supported Data Rates in App | Modulation Family | When to Use |
| :--- | :---: | :--- | :--- | :--- |
| **`11G`** *(Default)* | SoftAP & Station | `Auto (1–54M)`, **`6M`**, `9M`, **`12M` [Rec]**, `18M`, `24M`, `36M`, `48M`, `54M` | OFDM (`BPSK` → `64-QAM`) | **`12M` is the best default** for low jitter. Drop to **`6M`** for hot/noisy/weak-signal links (`< -65 dBm`). Higher fixed speeds (`18M–54M`) are only useful at very close, clean-RF range. |
| **`11N`** | Station (`STA`) Only | `Auto (MCS0–MCS7)`, **`MCS0` (6.5M)**, **`MCS1` (13M) [Rec]**, `MCS2` (19.5M), `MCS3` (26M), `MCS4` (39M), `MCS5` (52M), `MCS6` (58.5M), `MCS7` (65M), `MCS7S` (72.2M Short-GI) | HT20 OFDM (`BPSK` → `64-QAM`) | Great when the ESP joins your **PC Mobile Hotspot** or shop router. Use **`MCS0`** (toughest) or **`MCS1`** (low jitter). |
| **`11B`** | SoftAP & Station | `Auto (1–11M)`, `1M`, `2M`, `5.5M`, **`11M` [Rec]** | DSSS / CCK | Older long-range mode (takes more airtime per packet). Only use if `11G 6M` cannot reach the distance you need. |

*(TX Power sets radio output strength: `20.5 dBm` = maximum range, `17.0 dBm` = cooler ESP chip & cleaner signal at close range, `13.0` / `10.0 dBm` = bench testing.)*

### 3. Wi-Fi Channels (`1, 6, 11`) & `SoftAP` vs. `PC Hotspot`
- **Wi-Fi Channels** are like highway lanes on the 2.4 GHz band. Channels **`1`**, **`6`**, and **`11`** are the three channels that do not overlap each other. If nearby routers crowd Channel 11, switching the ESP to Channel 6 or 1 moves your link to a quieter lane.
- **ESP Hotspot (`SoftAP`):** The ESP8266 creates its own Wi-Fi network (`ESP-01S_Bridge`) and your laptop joins it. **Easiest plug-and-play setup.**
- **PC Hotspot (`ESP Station`):** Your laptop creates a 2.4 GHz hotspot (using the built-in **PC Hotspot** button, even with zero internet) and the ESP connects to your laptop. Some laptop Wi-Fi cards (such as Intel AC 8260) run a brief ~100 ms private dwell once a minute when acting as a Wi-Fi *client*, but never do so when acting as the *hotspot* — making **PC Hotspot** ideal for strict `50 ms` flashing.

### 4. Virtual COM Ports (`com0com`) & Low-Latency Wi-Fi Mode
- **Virtual COM Port:** Serial programs look for a standard Windows `COM#` port. The bundled `com0com` driver creates a paired virtual port (`COM# ⇄ Bridge`) and forwards live baud-rate, framing, and DSR connect/disconnect changes so your software behaves identically to a physical USB-FTDI cable.
- **Low-Latency Wi-Fi Mode:** Windows periodically pauses your Wi-Fi adapter for `100–300 ms` to scan for nearby networks and run background location/power-save tasks. Turning **Low-Latency Wi-Fi: ON** temporarily pauses those background tasks for your session and restores every original Windows setting when turned off or closed.

---

## Configuration Reference (All 5 Settings Tabs & Quick Actions)

Every setting is organized into 5 tabs inside **Settings** plus a **Quick Actions ▾** menu on the main window:

### Tab 1 — Connection

<p align="center">
  <img src="docs/images/gui_settings_connection.png" alt="Tab 1 — Connection, com0com Driver, and PC Hotspot" width="600">
</p>

- **COM Port Selection:** Choose **Virtual `CNG1` pair (`com0com` automatic pairing)** *(recommended default — creates a new `COM#` port for your serial software)* or bind directly to an **existing physical/virtual COM port**.
- **Virtual Driver (`com0com`):** Switch between **`v3.0.0.0 (Ports Class)`** *(default — registers under Windows `Ports (COM & LPT)` so older ECU/industrial apps detect it)* and **`v2.2.2.0 (Legacy)`** *(fallback)*, plus **Cleanup com0com Ports** to remove orphaned pairs.
- **ESP Address & Discovery:** Target ESP IP (`192.168.4.1` default), **Auto-discover ESP IP on Start & Reconnect** (UDP Port 2424 broadcast), plus **Discover ESP** and **Query ESP** buttons.
- **PC Mobile Hotspot:** Configure SSID/password for an offline 2.4 GHz Windows Mobile Hotspot, **Copy to ESP STA**, and **Start/Stop Hotspot** from either this tab or the main window.

### Tab 2 — Serial Framing

<p align="center">
  <img src="docs/images/gui_settings_framing.png" alt="Tab 2 — Serial Framing Policy" width="600">
</p>

- **Whitelist (Dynamic Framing)** *(Default — labeled `Dynamic RFC2217` in the UI)*: Lets your serial software change baud rate, parity, data bits, and stop bits automatically mid-session (via `com0com`'s local `LSRMST` stream + UDP `PKT_UART_SET`) — constrained to your allowed parity (`None`/`Even`/`Odd`), stop bits (`1`/`2`), data bits (`5`–`8`), baud range (`100`–`2,000,000`), and startup default baud (`9600`).
- **Force Fixed Framing:** Locks the ESP UART to one fixed baud rate, parity, data bits, and stop bits regardless of what the PC serial software requests.
- **Strict Lossless Mode (ECU / MCU Flashing):** Opt-in toggle (`FLAG_STRICT_MODE`, saved in `gui_settings.json`) that disables 350 ms gap skipping, gross desync fast-forward, ESP TX slot eviction/tombstoning, PC stale-serial drops, and silent auto-reconnect. On any unrecoverable loss, mid-stream link drop, or ESP UART0 RX overflow (`Serial.hasOverrun()`), the bridge sends `PKT_RST | FLAG_STRICT_ABORT` and immediately halts with a red `STRICT ABORT` banner so flashing software stops cleanly instead of silently skipping bytes.

### Tab 3 — ESP Wi-Fi & RF

<p align="center">
  <img src="docs/images/gui_settings_wifi.png" alt="Tab 3 — ESP Wi-Fi and RF Settings" width="600">
</p>

- **Wi-Fi Operating Mode:** Switch between **SoftAP** (SSID, Password, RF Channel `1–13`) and **Station (`STA`)** (scan nearby SSIDs, password, and `DHCP`, static `IP`, or `IP/GW` with a fixed `255.255.255.0` subnet mask).
- **PHY Mode, Data Rate & RF Power:** Choose `11G` / `11N` / `11B`, exact fixed or `Auto` data rate, and TX Power (`10.0`–`20.5 dBm`).
- **Apply Live (No Reboot):** Applies **Data Rate** and **RF TX Power** live in ESP RAM within the active PHY mode with zero disconnect *(changing PHY mode `11B` ↔ `11G` ↔ `11N` requires **Apply to ESP & Reboot**)*. **Apply to ESP & Reboot** writes all settings permanently to EEPROM. **Factory Reset ESP** restores default SoftAP settings.

### Tab 4 — Diagnostics & Firmware

<p align="center">
  <img src="docs/images/gui_settings_ota.png" alt="Tab 4 — Diagnostics and Wireless OTA" width="600">
</p>

- **ESP Power-Rail Diagnostics (`VDD3P3`):** Optional live 3.3 V rail voltage monitoring *(default **OFF**)*:
  - **Why periodic `VDD` checks cause Wi-Fi jitter:** The ESP8266 has only one internal SAR ADC (`TOUT`), and the **Wi-Fi PHY shares that same analog front-end**. Every `ESP.getVcc()` (`readvdd33()`) call temporarily switches the RF/ADC mux away from normal radio operation for `~1–2 ms` to sample the supply rail. Polling every `500 ms` risks deafening the receiver right when an incoming PC → ESP packet arrives (causing a missed 802.11 hardware ACK and a retry spike), and any `≥ 25 mV` shift rewrites the PA TX-power table mid-session. Leave this **OFF** during normal operation and enable it only when diagnosing a suspect 3.3 V regulator *(on boards with a floating `A0`, boot-time PA calibration still runs once at startup unless built with `-D DISABLE_ADC_VCC`)*.
- **Logging & Diagnostics:** Enable continuous session log files to disk and toggle **Verbose / Debug Logs**.
- **Wireless Firmware Update (OTA):** Flash the bundled firmware (**Use Embedded**) or a custom `.bin` (**Select .bin...**) wirelessly over TCP Port 24 (`~3 s`), with an option to factory-reset Wi-Fi settings after flashing.

### Tab 5 — Low-Latency Wi-Fi

<p align="center">
  <img src="docs/images/gui_settings_lowlat.png" alt="Tab 5 — Low-Latency Wi-Fi Tuning" width="600">
</p>

- **13 Individual Checkboxes** grouped into **Scan Lock & Background Services** (`autoconfig=no` including post-Hotspot scan locking, Wi-Fi Direct P2P adapters, `lfsvc`/`wcncsvc`/`ZeroConfigService`), **Wi-Fi Adapter Driver Properties** (Packet Coalescing/RSC + global `PacketCoalescingFilter`, Throughput Booster, MIMO Power Save, Roaming Aggressiveness, 20 MHz Width, 2.4 GHz Lock, vendor anti-sleep flags + `CTS-to-self`), and **Windows Power Plan & Network Stack** (Max Wireless Power + PCIe ASPM Off + WFD virtual adapter `PnPCapabilities = 24`, NDIS Network Throttling, OS NCSI/IPv6/NetBIOS chatter).
- **Re-apply Now**, **Restore Defaults**, and **Reset All (App & ESP)** footer control; when **PC Hotspot** is active, Wi-Fi Direct virtual adapters stay protected while `autoconfig=no` is automatically applied *after* Hotspot startup to eliminate 60-second background scans.

### Main Window — Quick Actions ▾ & Live Latency Graph

<p align="center">
  <img src="docs/images/gui_latency_graph.png" alt="Live 60-Second Latency and Jitter Graph" width="660">
</p>

- **Live Latency Graph** *(also opens by clicking the live telemetry bar)*: Real-time 60-second oscilloscope latency & event monitor. A flat blue median line staying well below the dashed red **`40 ms`** line means your link has healthy margin for strict serial timeouts.
- **Live Data Rate:** Switches ESP fixed data rate in RAM on the fly without reconnecting.
- **Reconnect Wi-Fi / Unlock Wi-Fi Scan (20s):** Fast Wi-Fi recovery or temporary 20-second network scan window while Low-Latency Mode stays ON.
- **Flush Buffers / Reset ESP / Query ESP:** Clear serial/bridge queues, reboot ESP remotely (triggers fresh thermal `RF_CAL`), or print full live ESP status & crystal drift telemetry.
- **Strict Lossless Mode & Live Health Alerts:** Toggle **Strict Lossless Mode** directly from Quick Actions as well as Settings → Serial Framing. The status bar and log continuously surface live ESP free-RAM/fragmentation warnings (`RAM LOW` at `< 12 KB` free / `< 6 KB` max contiguous block, `RAM CRIT` at `< 8 KB` free / `< 4 KB` max block) and ESP UART0 RX overflow alerts (`Serial.hasOverrun()` → `RxOvr` counter in Normal mode, immediate `STRICT ABORT` in Strict Mode).

---

## Measured Live-Silicon Performance

**How to read these numbers:** **Median** is a typical packet; **P99 (`1% Worst`)** is the slowest 1 in 100 packets — and **P99 + Max** are what actually decide whether a strict `50 ms` serial tool stays connected.

Measured end-to-end on a real **ESP-01S** (hardware UART0 TX↔RX loopback, `115200` baud) paired with an **Intel Dual Band Wireless-AC 8260** Windows 11 laptop:

| Mode | Frame / Run | Packets (0 Lost) | Median (ms) | P95 (ms) | P99 (ms) | P99.9 (ms) | Max (ms) | `≥ 40 ms` | ESP Retries |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **PC Mobile Hotspot (`ESP STA`, `v7.0.4`)**<br>`11G 12M`, Ch 6, Low-Latency ON *(post-Hotspot scan lock + PCF/WFD PM OFF)* | `12 B`, 70 s | **7,928 / 7,928** | **3.16** | **4.91** | 10.48 | **13.70** | **18.92** | **0** *(0 ≥ 25 ms)* | 7 *(0.09%)* |
| **ESP Hotspot (`SoftAP`, `v7.0.0`)**<br>`11G 12M`, Ch 6, Low-Latency ON | `16 B`, 2 min | 7,769 / 7,769 | 3.44 | 5.21 | **7.44** | — | 113.75\* | 6 | 0 |

*\*Benchmark notes:*
- *In SoftAP client mode, Intel AC 8260 firmware performs a private ~51.6 s client dwell (~100–115 ms). Using **PC Mobile Hotspot** (laptop = AP, ESP = STA) with `v7.0.4+` Low-Latency Wi-Fi Mode eliminates both the client dwell and 60-second Windows background scans (`max 18.92 ms`, `P99.9 13.70 ms`, zero `≥ 25 ms` spikes across `7,928` frames) — recommended for strict 50 ms flashing or continuous streaming.*
- *Note that the two rows above were captured on different firmware releases and frame sizes (`12 B` / `70 s` on `v7.0.4` vs. `16 B` / `2 min` on `v7.0.0`); the `4 B` UART wire delta accounts for `0.35 ms` at `115200` baud. Live silicon benchmarks cover `9600` and `115200` baud; while the UART framing engine supports `100` to `2,000,000` baud for bursty traffic, sustained throughput at very high baud rates is bounded by 2.4 GHz Wi-Fi airtime.*

At **9600 baud** (`16 B` frames where raw UART wire + idle gap alone takes `17.9 ms`):
- `11G 12M`: Median `19.61 ms` (**+1.7 ms** total Wi-Fi + PC overhead), P99 `23.42 ms`, `ESP Retries = 0`.
- `11G 6M`: Median `19.69 ms`, P99 `23.71 ms`, `ESP Retries = 0`, **`−27%` ESP hardware MAC ACK timeouts** (best for noisy RF environments).

---

## Limitations, Security & Safety

Read these engineering boundaries before deploying on critical hardware or shared networks:

- **Control Lines Not Forwarded (`TX`/`RX`/`GND` + `DSR` Only):** Hardware **`DTR`**, **`RTS`**, **`CTS`** flow control, and Win32 **`SetCommBreak`** are **not** forwarded. Microcontroller flashers that rely on `DTR`/`RTS` auto-reset require pressing the target's reset/boot button manually, and K-line wake-up works via `360 baud 0x00` emulation (not hardware BREAK).
- **350 ms Gap-Skip Behavior & Strict Lossless Mode (Loss Recovery Boundary):** All RF fades under `350 ms` recover in-order with zero dropped bytes. In Normal mode, if a sequence gap persists **`≥ 350 ms`**, the reorder buffer advances past the missing hole so live streams do not permanently deadlock, logging `[WARN] Reorder gap timeout` and incrementing `SeqSkips` in the session health scorecard. It does **not** synthesize a Win32 serial framing error on the virtual `COM#` port — ECU/MCU flashers rely on their own frame checksums/CRCs to detect and retry or abort. When flashing critical targets, enable **Strict Lossless Mode (ECU / MCU Flashing)** to disable 350 ms gap skipping, gross desync fast-forward, ESP TX tombstoning, PC stale-serial drops, and silent auto-reconnect — immediately aborting and halting the bridge (`PKT_RST | FLAG_STRICT_ABORT`) on any unrecoverable loss, link drop, or ESP UART0 RX overflow.
- **No Application-Layer Authentication (Use Private WPA2 Links):** Neither UDP Port 23 (data) nor TCP Port 24 (admin commands & wireless OTA) requires an app-level password or token. Security relies on **Wi-Fi WPA2 isolation**: change the default `12345678` SoftAP password in **Settings → ESP Wi-Fi & RF**, and avoid exposing the ESP on untrusted shared LANs. *(In `STA` mode, if the target AP is absent for `20 s` at boot or `25 s` at runtime, Fallback SoftAP broadcasts using your **saved custom SoftAP SSID/password** from EEPROM — only `12345678` if you left the default unchanged.)*
- **Aggressive Point-to-Point Wi-Fi Tuning:** ESP8266 `AC_BE` EDCA (`AIFS=1, cwMin=3`) grabs airtime more aggressively than standard Wi-Fi defaults — intentional for dedicated point-to-point bench/vehicle links, not polite for shared office Wi-Fi.
- **SDK Coupling & Hardware Coverage:** The firmware wraps internal Espressif `libpp.a` symbols (`lmacProcess*` / `wDev_ProcessCollision`), so `esp_firmware/platformio.ini` pins `platform = espressif8266@4.2.1` for reproducible builds. Live silicon latency benchmarks are verified on **ESP-01S + Intel AC 8260**; Windows tuning includes multi-vendor driver registry keys (`Intel`, `Realtek`, `Qualcomm`, `MediaTek`, `Broadcom`) for other laptops.
- **3.3 V UART & Admin Privileges:** ESP8266 `RX` (`GPIO3`) is **3.3 V** — use a level shifter for `5 V` serial targets. Windows requires Administrator rights for `com0com`, `netsh`, adapter/power tuning, and the temporary `*MSLOOP` loopback adapter used by offline PC Hotspot; every change is snapshotted to `%LOCALAPPDATA%\WirelessSerialBridgeV6\` and restored on Disable, exit, or next launch after a crash.

---

## Quick Troubleshooting

- **Serial app does not list the virtual `COM#` port:** Click **Connect to COM** *before* opening your serial app, and ensure **Settings → Connection → Virtual Driver** is set to **`v3.0.0.0 (Ports Class)`** (some legacy tools only scan Windows `Ports (COM & LPT)`).
- **Windows Wi-Fi network list looks empty while Low-Latency Mode is ON:** This is expected because background scanning is paused (`autoconfig=no`). Click **Quick Actions → Unlock Wi-Fi Scan (20s)** to pick a network without disabling Low-Latency Mode.
- **Entered the wrong router SSID/password in Station (`STA`) mode:** Wait **20 seconds** at boot (or **25 seconds** after a runtime disconnect) — the ESP automatically opens its saved Fallback SoftAP (double-blinking LED) and probes every `10–20 s` to rejoin when the AP returns.
- **Seeing a periodic ~100 ms spike roughly once a minute in SoftAP mode:** Switch to **PC Hotspot** (`ESP STA`) + **Low-Latency Wi-Fi** to eliminate both Intel client firmware dwells and 60-second Windows scans.
- **Seeing `[WARN] Wi-Fi RX freeze detected` in the log:** Your laptop's NIC/NDIS stack or combo-chip **2.4 GHz Bluetooth** briefly held return packets in a batch — ensure Low-Latency Wi-Fi is ON (`PacketCoalescingFilter=Disabled`), disable unused Npcap/VMware filters on the Wi-Fi Direct adapter if installed, or turn laptop Bluetooth OFF during strict flashing.

---

## Technical Deep-Dive (For Engineers & Contributors)

<details>
<summary><strong>1. Reliable UDP Wire Protocol, Reorder Buffers, Loss Recovery & Backpressure</strong></summary>

Every data-plane datagram on **UDP Port 23** begins with an **8-byte little-endian header** (`UllHeader` / `struct.Struct('<BBHHBB')`), followed immediately by `[prev_data (prev_len B)][curr_data (remaining UDP bytes, 0..256 B)]`:

| Byte(s) | Field | Purpose |
| :---: | :--- | :--- |
| `0` | `magic` | Frame sync constant (`0xA5` / `ULL_MAGIC`) |
| `1` | `pkt_type` | Opcode (`PKT_SYN`, `PKT_SYN_ACK`, `PKT_DATA`, `PKT_ACK`, `PKT_PING`, `PKT_PONG`, `PKT_UART_SET`, `PKT_UART_ACK`, `PKT_RST`) |
| `2–3` | `seq` | 16-bit wrapping sequence number (compared via signed modular `seq_diff`) |
| `4–5` | `ack` | Cumulative sequence number of the last in-order packet delivered |
| `6` | `prev_len` | Optional piggybacked length of `seq - 1` (`0..128` bytes for Tier 1 `N−1 FEC`) |
| `7` | `flags` | Bitmask: `FLAG_NACK` (`0x01`), `FLAG_FAST_UART` (`0x08`), `FLAG_RETRY_MASK` (`0x70`), `FLAG_DUP_ACK` (`0x80`) |

*`curr_len` is implicit from `udp_len - 8 - prev_len` (`0..256 B`; `0 B` carries a valid sequence tombstone on buffer flushes).*

```mermaid
flowchart LR
    subgraph PC["Windows Bridge Engine"]
        PCTX["PC TX Reader (256 B slices, TX_WINDOW_HIGH=8)"]
        PCRX["PC Reorder Buffer + 350 ms Gap Timer"]
    end
    subgraph AIR["UDP Port 23 (8 B Header + N-1 FEC)"]
        UP["PC -> ESP: PKT_DATA (seq, prev N-1)"]
        DOWN["ESP -> PC: PKT_DATA (seq, prev N-1)"]
    end
    subgraph ESP["ESP8266 Firmware"]
        ESPRX["ESP 8-Slot Reorder Buffer"]
        RING["2,048 B UART TX Ring (Backpressure)"]
        ESPTX["UART Coalescer + 16-Slot TX Window"]
    end
    PCTX --> UP --> ESPRX --> RING
    ESPRX -. "PKT_ACK / FLAG_NACK" .-> PCTX
    ESPTX --> DOWN --> PCRX
    PCRX -. "PKT_ACK / FLAG_NACK" .-> ESPTX
```

- **4-Tier Loss Recovery:**
  - **Tier 1 (`0 ms` N−1 FEC):** Piggybacks `seq - 1` (`≤ 128 B`) onto `seq`. A single dropped UDP datagram heals immediately on the next packet arrival with zero ARQ delay.
  - **Tier 2 (`FLAG_NACK` & Reorder Buffers):** Out-of-order arrivals buffer into the **ESP 8-slot fixed reorder buffer** (`RX_REORDER_SLOTS = 8`, static RAM, zero heap fragmentation) or the **PC reorder dictionary** (`_rx_reorder_buf`), immediately triggering a `FLAG_NACK` (`1.5 ms` debounce) requesting `ack + 1`. Stale keys `< expected_seq` are pruned atomically on every drain and FEC jump so `expected_seq` can never rewind.
  - **Tier 3 (Fast-ARQ):** Millisecond retransmission timers on both ends (adaptive RFC 6298 on PC, IRAM MAC-aware on ESP).
  - **Tier 4 (`350 ms` Gap-Skipper & Gross-Desync):** Holes persisting `≥ 350 ms` (`DESYNC_GAP_TIMEOUT_MS = 350`) advance cleanly to the lowest buffered sequence so prolonged fades don't permanently deadlock the stream.
- **0-Byte Flush Tombstones & Backpressure:**
  - When a serial purge or baud switch flushes buffered bytes, a 0-byte sequence tombstone advances the sequence stream cleanly without leaving phantom holes.
  - **ESP → PC Backpressure:** Before accepting a packet into UART TX, ESP checks `uartTxSpace()` against its **2,048 B TX ring**; if full, it drops the packet without advancing `rxExpectedSeq`, causing PC window backpressure naturally.
  - **PC → App Backpressure:** PC `tx_thread` reads `CNG1` in `256 B` (`MAX_UDP_PAYLOAD`) slices and pauses reads whenever `len(_tx_window) >= TX_WINDOW_HIGH (8)`, blocking the serial app's Win32 `WriteFile` just like a physical FTDI adapter.

</details>

<details>
<summary><strong>2. ESP8266 Firmware: IRAM MAC Hooks, Radio Tuning & Thermal Stability</strong></summary>

- **Linker-Wrapped IRAM 802.11 MAC Hooks (`platformio.ini` + `esp_firmware/src/main.cpp`):**
  - Wraps Espressif `libpp.a` symbols (`-Wl,--wrap=lmacProcessTxSuccess`, `--wrap=lmacProcessAckTimeout`, `--wrap=lmacProcessTxError`, `--wrap=wDev_ProcessCollision`) in `IRAM_ATTR` to read real hardware 802.11 MAC ACK/timeout counters in real time.
  - **Multi-Retry MAC-Aware Fast-ARQ:** Reads `espMacTxSuccess`/`espMacAckTimeouts`/`espMacTxErrors` via IRQ-atomic `readEspMacSnapshot()`. When hardware MAC confirms an unrecovered RF drop (`espMacTxErrors` increments, or `dAckTo ≥ MAC_RETRY (15)` without being masked by concurrent `PKT_PONG`/`PKT_ACK` traffic), ESP accelerates retransmission across retries `0..5` (`4 → 7 → 11 → 18 → 30 → 50 ms`; blind fallback `11 → 11 → 16 → 26 → 42 → 70 ms`). When `espMacTxSuccess` confirms a clean hardware ACK (`dOk > 0 && dAckTo < 4`), retry-0 holds off to `16 ms` to avoid duplicate-packet storms.
- **802.11 Medium Access & PHY Tuning:**
  - Tunes `AC_BE` EDCA (`AIFS=1, cwMin=3, cwMax=63`), forces `6 Mbps` OFDM hardware ACKs, and sets the hardware retry ceiling to `MAC_RETRY = 15` (exact 4-bit ceiling of `rcReachRetryLimit()`).
  - Supports live RAM-only **Data Rate** and **RF TX Power** switching within the active PHY mode without resetting Wi-Fi or dropping UDP Port 23 *(switching the PHY standard `11B` ↔ `11G` ↔ `11N` resets the MAC and uses EEPROM + reboot)*.
- **UART Framing, 4 KB RX Buffer, 30 ms Blackout Coalescing & Low-Baud Safety:**
  - Enlarged `UART_RX_BUF_SIZE = 4096` (4 KB UART0 RX ring buffer allocated once in `setup()` with zero runtime fragmentation) extends continuous 115200-baud blackout survival past the 350 ms gap-skip window.
  - Baud-aware single-frame UART coalescer (`140..2400 µs` idle gap) packs contiguous request/response bytes into a single UDP frame without adding artificial delay; during sustained outages (`activeSlots >= 3`), blackout coalescing extends per-slot packing to `30 ms` (`BLACKOUT_COALESCE_US = 30000UL`) and immediately resumes low-latency flushing on the first tick once ACKs drain `activeSlots` back to `<= 2`.
  - Polls `Serial.hasOverrun()` in `loop()`, reporting cumulative `rx_overruns` in the 24-byte `PKT_PONG` (`PONG_FULL_TELEM_STRUCT`) and `+STATUS` (`RX_OVR`), alongside live heap/fragmentation telemetry (`free_heap`, 10 Hz `min_heap`, `max_free_block`) that drives PC-side warnings at `< 12 KB` / `< 8 KB` free and `< 6 KB` / `< 4 KB` max contiguous block.
  - Non-blocking TSR drain safely supports `100` to `2,000,000` baud (including slow KWP2000 300/360 baud init sequences) without tripping the ESP8266 watchdog.
- **Thermal RF Calibration, STA Recovery & OTA Deadlock Safety:**
  - `RF_PRE_INIT()` runs full boot `RF_CAL` (`system_phy_set_powerup_option(3)`) + `freq_trace_enable` for 160 MHz active crystal PLL drift tracking (`phy_freq_offset` telemetry in `+QUERY`) + boot-time `VDD33` PA compensation (disable via `-D DISABLE_ADC_VCC` on boards with an `A0` divider).
  - SoftAP advertises `Gateway = 0.0.0.0` and `DNS = 127.0.0.1` so Windows never floods the ESP with NCSI or DNS probe traffic.
  - **Autonomous STA Recovery:** Temporarily clears fixed-rate locks (`clearFixedRateForAssoc()`) before `WiFi.begin()` and fallback scans so Probe/Auth/EAPOL handshakes never stall; retries every `8 s`, enters Fallback SoftAP after `25 s` runtime disconnect (`20 s` boot), and probes every `10–20 s` to rejoin automatically while calling `rebindNetworkServers()`.
  - **Mid-OTA Deadlock Guard (`v7.0.5`):** `abortOtaIfActive()` unconditionally aborts interrupted OTA sessions on TCP disconnect, `> 10 s` stall timeout, or STA→Fallback AP transition so `isOtaMode` can never deadlock Port 23/24/2424.
  - PlatformIO builds pin `platform = espressif8266@4.2.1` to guarantee binary compatibility with the `libpp.a` linker wraps.

</details>

<details>
<summary><strong>3. Windows Bridge Engine, Virtual COM, Forensic Detectors & Anti-Jitter Scripts</strong></summary>

- **Virtual COM & Local `LSRMST` Framing Control (`bridge/core/com0com_parser.py` & `bridge/port_manager.py`):**
  - Opens `\\.\CNG1` with `IOCTL_SERIAL_LSRMST_INSERT` enabled so `com0com` injects baud-rate, line-control (data bits/parity/stop bits), and DSR open/close transitions directly into the byte stream — parsed cleanly even across 1-byte split read boundaries.
  - Dual bundled signed drivers: **`com0com` v3.0.0.0** (`Ports (COM & LPT)` class) and **`com0com` v2.2.2.0** (`CNCPORTS` legacy fallback).
- **Win32 Low-Latency I/O, Native Auto-Discovery & Outlier-Clamped RFC 6298 PC ARQ (`bridge/core/win32_utils.py`, `bridge/core/esp_control.py`, `bridge/bridge_engine.py`):**
  - Uses `timeBeginPeriod(1)` 1 ms multimedia timer, `1 ms` heartbeat loop, `IP_TOS = 0x00` (`AC_BE`, matching ESP8266), and reusable thread-local `OVERLAPPED` `WriteFile` (`write_overlapped`) with exact partial-offset resumption and generational queue invalidation (`_write_gen`) on TX-only app purges.
  - Native Win32 `iphlpapi.dll` `GetAdaptersAddresses` discovery (`~18 ms`, zero PowerShell) binds one UDP socket per active IPv4 subnet so multi-NIC / Hotspot auto-discovery (`192.168.137.255`) succeeds reliably.
  - Adaptive PC ARQ implements RFC 6298 Jacobson/Karels (`10–28 ms` base, `1.0×..3.0×` progression capped at `80 ms`), excluding isolated `≥ 60 ms` NIC dwell outliers and clamping per-sample error to `±8 ms` so a single dwell never inflates subsequent RTOs.
  - Deduplicated handshake retry logging prints 1 initial `[ERR]` + 1 concise `[WARN]` summary every `30 s` while retrying continuously in the background (~2 s probe cycle).
- **Forensic WLAN Diagnostics, Live Anomaly Detectors & Anti-Jitter Scripts (`bridge/core/wlan_diag.py`, `scripts/*.ps1`):**
  - Direct `wlanapi.dll` bindings read live 802.11 RSSI, TX/RX PHY rates, hardware retry/ACK-fail/FCS counters, and kernel `WLAN_ACM` / `WLAN_MSM` events; `PING_TELEM_REFRESH_S = 1.0` keeps ESP RF/MAC/VCC counters live even during continuous traffic.
  - Real-time packet-signature detectors warn automatically (and plot vertical markers on the live latency graph + end-of-session health scorecard) on **Off-Channel Wi-Fi Scan Bursts (`SCAN`)**, **Laptop NIC/NDIS RX Freezes (`RX_FRZ`)**, **Power-Save / PM Sleep Wakeups (`PM_SLP`)**, and **PC OS/Disk Thread Stalls (`OS/DISK`)**.
  - `scripts/pc_hotspot_mode.ps1` starts a 2.4 GHz Windows Mobile Hotspot completely offline via a temporary `*MSLOOP` adapter (`10.254.254.1`) + local `OfflineNcsiResponder`, cooperates with Low-Latency Wi-Fi Mode to lock `autoconfig=no` post-Hotspot, and disables Wi-Fi Direct virtual adapter sleep (`PnPCapabilities = 24`).
  - `scripts/wifi_tuning_mode.ps1` snapshots and toggles 13 multi-vendor adapter/OS properties (using single-transaction `INetCfg` COM protocol bindings, direct registry writes, global `PacketCoalescingFilter`, WFD virtual adapter power-save, and `CTS-to-self`) with full restore on `-Disable`, app exit, or crash recovery on next launch.

</details>

<details>
<summary><strong>4. Network Ports & TCP Port 24 Admin / OTA Command Reference</strong></summary>

| Port | Protocol | Purpose |
| :---: | :---: | :--- |
| **`23`** | UDP | Real-time ULL-RUDP data, in-sequence `PKT_UART_SET`/`ACK`, `PKT_PING`/`PONG` (24 B `PONG_FULL_TELEM_STRUCT`: RF/MAC/VCC/RAM/`rx_overruns` telemetry, backwards-compatible with 8 B/16 B/22 B), `DUP_ACK` (`0.1 ms` `Δt_esp`), `PKT_RST \| FLAG_STRICT_ABORT` |
| **`24`** | TCP | Out-of-band ASCII admin channel, live RF changes, async Wi-Fi scans, and wireless binary OTA flashing |
| **`2424`** | UDP | Broadcast device discovery (`DISCOVER_ESP_BRIDGE` → `+ESP_BRIDGE:IP=...,MAC=...,VER=...,MODE=...,PHY=...,POWER=...,PROTO=UDP`) |

**Key TCP Port 24 Commands** *(newline-terminated ASCII; returns `+STATUS:...`, `OK ...`, or `ERR ...`)*:
- **Status & Diagnostics:** `QUERY` / `STATUS`, `VER`, `PING`, `SCAN_WIFI`, `VCC_MON 0|1`, `FLUSH`
- **Live RF & MAC Tuning (RAM, zero disconnect):** `SET_LIVE_RF <rate> <power>`, `ACK6M 0|1`, `MAC_RETRY <5..20>`, `ESP_TOS <0..255>`, `COALESCE_MODE 0|1`, `AC_TUNE <aifs> <cwMin> <cwMax>`
- **Persistent Config & Reboot:** `SET_PHY <11B|11G|11N> <power> [rate]`, `SET_WIFI_MODE <AP|STA>`, `SET_AP_CFG "<ssid>" "<pass>" <ch>`, `SET_STA_CFG "<ssid>" "<pass>" [DHCP|ip[/gw]]`, `SAVE_CONFIG`, `RESTART`, `FACTORY_RESET`, `ERASE_EEPROM`
- **Wireless OTA:** `OTA_START <size_bytes> [WIPE]` → streams raw binary → `OK OTA_COMPLETE` + auto-reboot (`OTA_ABORT` cancels; disconnects or `> 10 s` stalls auto-abort safely)

</details>

---

## Building & Automated Verification

The repository includes a 4-gate automated verifier (Python AST checks, PowerShell AST checks, PlatformIO ESP8266 build + `VERSION` parity, and **57 automated Python + native-C++ tests** compiling the real `esp_firmware/src/main.cpp` via MinGW `g++` against a mock SDK in `tests/mock_sdk/`). *Note: the automated tests verify protocol state machines, ARQ, reorder buffers, strict lossless abort, OTA recovery, and parsers deterministically; real RF/Wi-Fi latency is verified separately on live ESP-01S hardware.*

```powershell
# Run all 4 pre-ship gates (compiles firmware, syncs esp_firmware/firmware.bin, runs all 57 tests)
python tools/verify_release.py --sync-fw

# Package standalone Windows executable -> dist\Wireless serial bridge v7.exe
# (pauses on completion so you can read the build log; pass --no-pause for CLI/CI)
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
├── tests/                                   # 57 automated tests + native C++ ESP mock SDK harness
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
