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
  <a href="#quick-troubleshooting">Troubleshooting</a> &nbsp;·&nbsp;
  <a href="#technical-deep-dive-for-engineers--contributors">Technical Deep-Dive</a> &nbsp;·&nbsp;
  <a href="#building--automated-verification">Build &amp; Test</a>
</p>

## How This Differs From Other Wi-Fi Serial Bridges
Most ESP8266 Wi-Fi-to-serial projects (transparent TCP bridges, ESP-Link, Telnet/raw-socket forwarders) treat UART data like a bulk TCP byte stream. That works for interactive terminals, but breaks strict request-response protocols:

- **Reliable UDP instead of TCP:** Standard TCP bridges freeze for `200–300 ms` whenever a single Wi-Fi packet glitches (waiting on TCP's retransmission timer and blocking all later packets behind it). This bridge runs a custom **Reliable UDP (`RUDP`)** transport that recovers dropped packets in `0–16 ms` without losing or reordering bytes — keeping latency safely below strict `50–100 ms` serial timeouts.
- **FTDI-like dynamic framing (not a fixed baud rate):** Many Wi-Fi bridges require manually configuring one static baud rate. Here, the bundled `com0com` virtual COM driver forwards live baud-rate, parity, data-bit, stop-bit, and DSR connect/disconnect events from your serial software to the ESP8266 automatically — just like a physical USB-FTDI cable.
- **Built for offline & noisy RF environments:** Works with zero router or internet (connect directly to the ESP8266 hotspot, or launch the built-in offline **PC Mobile Hotspot**), lets you lock fixed low-jitter Wi-Fi modulation rates live without rebooting, and includes a reversible **Low-Latency Wi-Fi Mode** that pauses Windows background Wi-Fi scanning.

---

## Hardware & Requirements

### Supported ESP8266 Hardware
- **Verified hardware:** Developed and silicon-tested on **ESP-01S (1 MB flash)**.
- **Other ESP8266 boards (1 MB+ flash):** Other 1 MB+ modules and boards (`ESP-12F`, NodeMCU, Wemos D1 Mini, etc.) should work with the same firmware (`dout` flash mode). Two hardware notes to keep in mind:
  - **ADC / `A0` (`TOUT`) pin caveat on dev boards:** The pre-built `esp01_1m` binary enables `ADC_MODE(ADC_VCC)` and runs a boot-time `VDD33` rail check to compensate the RF PA TX-power table (`system_phy_set_tpw_via_vdd33()`), which expects `TOUT`/`A0` to be **floating** (true on bare `ESP-01S` / `ESP-12F`). On dev boards with an onboard `A0 → GND` voltage divider (such as NodeMCU or Wemos D1 Mini), that divider loads `TOUT` and can skew the boot `VDD33` reading and PA calibration — uncomment `-D DISABLE_ADC_VCC` in `esp_firmware/platformio.ini` and rebuild if using a board with a wired `A0` divider.
  - **Legacy 512 KB ESP-01 modules are NOT supported** — the compiled firmware (`~314 KB`, `esp01_1m` layout) requires at least **1 MB flash** to fit the binary and the OTA update slot.

### Bare Modules vs. Development Boards & UART Pinout
- **UART Pinout (`UART0` only):** The ESP8266 has two hardware UARTs (`UART0` and TX-only `UART1` on `GPIO2`). This firmware uses **`UART0` (`Serial`)** exclusively (`UART1` is unused):
  - **`GPIO1` (`TXD0` / `TX`)** → Target `RX`
  - **`GPIO3` (`RXD0` / `RX`)** → Target `TX`
  - **`GND`** → Target `GND`
- **Bare modules (`ESP-01S`, `ESP-12F`):** Do **not** include a voltage regulator or USB port. Supply clean **3.3 V** from an external regulator *(never power directly from 5 V)*, tie `EN`/`CH_PD` to `3.3 V` for normal boot (pull `GPIO0` to `GND` only during initial serial flashing), and use a USB-to-TTL adapter **once** for the first flash *(all later updates happen wirelessly over Wi-Fi via OTA)*.
- **Development boards (`NodeMCU`, `Wemos D1 Mini`):** Include an onboard **3.3 V regulator** and **USB-to-serial chip** for initial flashing — no separate USB-to-TTL flasher needed. Because the onboard USB chip is wired to `UART0` (`GPIO1`/`GPIO3`), power the board without USB data fighting `UART0` (or isolate the onboard USB-UART bridge) when connecting to target hardware.
- **UART Logic Levels (All ESP8266 Boards):** ESP8266 `GPIO1`/`GPIO3` pins are **3.3 V logic**. If your target ECU, PLC, or microcontroller uses **5 V TTL UART**, place a 3.3 V level shifter (or simple voltage divider) on the line feeding ESP `RX` (`GPIO3`).

### PC Requirements
- Windows 10 or Windows 11 (64-bit) with Administrator privileges (needed by the virtual COM driver and Windows Wi-Fi tuning).

---

## Quick Start

### Option A — Pre-Built Windows App (Recommended)
1. Download **`Wireless serial bridge v7.exe`** and **`firmware.bin`** from the **[Releases](https://github.com/Omaribrahim0730/ESP-based-wireless-serial-bridge/releases)** page.
2. Flash `firmware.bin` to your ESP8266 (`1 MB+` flash, `dout`, address `0x00000`) using esptool or PlatformIO, then wire ESP **`UART0`** to your target serial device (**`GPIO1 / TX → Target RX`**, **`GPIO3 / RX → Target TX`**, **`GND → Target GND`**).
3. Double-click **`Wireless serial bridge v7.exe`** *(it automatically requests Administrator rights via Windows UAC)*:
   - Connect your laptop Wi-Fi to **`ESP-01S_Bridge`** (default password `12345678`), or click **PC Hotspot** for strict flashing sessions.
   - Click **Connect to COM** — on first run, this installs the bundled `com0com` virtual serial driver and **creates and assigns a new virtual `COM#` port** (the exact number varies by PC and is shown in the top status bar).
   - Click **START BRIDGE**, then open your serial software on that assigned `COM#` port.

> **Safe & reversible:** The virtual COM driver (`com0com`) is bundled and managed automatically, and **Low-Latency Wi-Fi Mode** saves a full backup of your original Windows Wi-Fi settings before changing anything, then restores them when turned off or when the app closes.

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
2. **Millisecond retries (`ARQ`):** If a packet is still missing, the PC or ESP resends it in **`4–16 ms`** instead of waiting `200+ ms`, delivering every byte strictly in order with zero corruption.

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

- **Whitelist (`Dynamic RFC2217`)** *(Default)*: Lets your serial software change baud rate, parity, data bits, and stop bits automatically mid-session — constrained to your allowed parity (`None`/`Even`/`Odd`), stop bits (`1`/`2`), data bits (`5`–`8`), baud range (`100`–`2,000,000`), and startup default baud (`9600`).
- **Force Fixed Framing:** Locks the ESP UART to one fixed baud rate, parity, data bits, and stop bits regardless of what the PC serial software requests.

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

- **13 Individual Checkboxes** grouped into **Scan Lock & Background Services** (`autoconfig=no`, Wi-Fi Direct P2P adapters, `lfsvc`/`wcncsvc`/`ZeroConfigService`), **Wi-Fi Adapter Driver Properties** (Packet Coalescing/RSC, Throughput Booster, MIMO Power Save, Roaming Aggressiveness, 20 MHz Width, 2.4 GHz Lock, vendor anti-sleep flags + `CTS-to-self`), and **Windows Power Plan & Network Stack** (Max Wireless Power + PCIe ASPM Off, NDIS Network Throttling, OS NCSI/IPv6/NetBIOS chatter).
- **Re-apply Now**, **Restore Defaults**, and **Reset All (App & ESP)** footer control; Hotspot-conflicting items auto-protect when **PC Hotspot** is active.

### Main Window — Quick Actions ▾ & Live Latency Graph

<p align="center">
  <img src="docs/images/gui_latency_graph.png" alt="Live 60-Second Latency and Jitter Graph" width="660">
</p>

- **Live Latency Graph** *(also opens by clicking the live telemetry bar)*: Real-time 60-second oscilloscope latency & event monitor. A flat blue median line staying well below the dashed red **`40 ms`** line means your link has healthy margin for strict serial timeouts.
- **Live Data Rate:** Switches ESP fixed data rate in RAM on the fly without reconnecting.
- **Reconnect Wi-Fi / Unlock Wi-Fi Scan (20s):** Fast Wi-Fi recovery or temporary 20-second network scan window while Low-Latency Mode stays ON.
- **Flush Buffers / Reset ESP / Query ESP:** Clear serial/bridge queues, reboot ESP remotely (triggers fresh thermal `RF_CAL`), or print full live ESP status & crystal drift telemetry.

---

## Measured Live-Silicon Performance

**How to read these numbers:** **Median** is a typical packet; **P99 (`1% Worst`)** is the slowest 1 in 100 packets — and **P99 + Max** are what actually decide whether a strict `50 ms` serial tool stays connected.

Measured end-to-end on a real **ESP-01S** (hardware UART0 TX↔RX loopback, `115200` baud) paired with an **Intel Dual Band Wireless-AC 8260** Windows 11 laptop:

| Mode | Frame / Run | Packets (0 Lost) | Median (ms) | P95 (ms) | P99 (ms) | P99.9 (ms) | Max (ms) | `≥ 40 ms` | ESP Retries |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **PC Mobile Hotspot (`ESP STA`, `v7.0.4`)**<br>`11G 12M`, Ch 6, Low-Latency ON *(post-Hotspot scan lock + PCF/WFD PM OFF)* | `12 B`, 70 s | **7,928 / 7,928** | **3.16** | **4.91** | 10.48 | **13.70** | **18.92** | **0** *(0 ≥ 25 ms)* | 7 *(0.09%)* |
| **ESP Hotspot (`SoftAP`, `v7.0.0`)**<br>`11G 12M`, Ch 6, Low-Latency ON | `16 B`, 2 min | 7,769 / 7,769 | 3.44 | 5.21 | **7.44** | — | 113.75\* | 6 | 0 |

*\*In SoftAP client mode, Intel AC 8260 firmware performs a private ~51.6 s client dwell (~100–115 ms). Using **PC Mobile Hotspot** (laptop = AP, ESP = STA) with `v7.0.4` Low-Latency Wi-Fi Mode eliminates both the client dwell and 60-second Windows background scans (`max 18.92 ms`, `P99.9 13.70 ms`, zero `≥ 25 ms` spikes across 7,928 frames) — recommended for strict 50 ms flashing or continuous streaming.*

At **9600 baud** (`16 B` frames where raw UART wire + idle gap alone takes `17.9 ms`):
- `11G 12M`: Median `19.61 ms` (**+1.7 ms** total Wi-Fi + PC overhead), P99 `23.42 ms`, `ESP Retries = 0`.
- `11G 6M`: Median `19.69 ms`, P99 `23.71 ms`, `ESP Retries = 0`, **`−27%` ESP hardware MAC ACK timeouts** (best for noisy RF environments).

---

## Quick Troubleshooting

- **Serial app does not list the virtual `COM#` port:** Click **Connect to COM** *before* opening your serial app, and ensure **Settings → Connection → Virtual Driver** is set to **`v3.0.0.0 (Ports Class)`** (some legacy tools only scan Windows `Ports (COM & LPT)`).
- **Windows Wi-Fi network list looks empty while Low-Latency Mode is ON:** This is expected because background scanning is paused (`autoconfig=no`). Click **Quick Actions → Unlock Wi-Fi Scan (20s)** to pick a network without disabling Low-Latency Mode.
- **Entered the wrong router SSID/password in Station (`STA`) mode:** Wait **20 seconds** — if the ESP cannot associate, it automatically falls back to its default SoftAP (`ESP-01S_Bridge`, `192.168.4.1`).
- **Seeing a periodic ~100 ms spike roughly once a minute in SoftAP mode:** Switch to **PC Hotspot** (`ESP STA`) to eliminate laptop client-mode firmware dwells, or switch SoftAP to a quieter channel (`1`, `6`, `11`) and `11G 6M`.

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
- **UART Framing, Coalescer & Low-Baud Safety:**
  - Baud-aware single-frame UART coalescer (`140..2400 µs` idle gap) packs contiguous request/response bytes into a single UDP frame without adding artificial delay.
  - Non-blocking TSR drain safely supports `100` to `2,000,000` baud (including slow KWP2000 300/360 baud init sequences) without tripping the ESP8266 watchdog.
- **Thermal RF Calibration & Crystal Drift:**
  - `RF_PRE_INIT()` runs full boot `RF_CAL` (`system_phy_set_powerup_option(3)`) + `freq_trace_enable` for 160 MHz active crystal PLL drift tracking (`phy_freq_offset` telemetry in `+QUERY`) + boot-time `VDD33` PA compensation.
  - SoftAP advertises `Gateway = 0.0.0.0` and `DNS = 127.0.0.1` so Windows never floods the ESP with NCSI or DNS probe traffic.

</details>

<details>
<summary><strong>3. Windows Bridge Engine, Virtual COM & Anti-Jitter Architecture</strong></summary>

- **Virtual COM & RFC 2217 In-Band Control (`bridge/core/com0com_parser.py` & `bridge/port_manager.py`):**
  - Opens `\\.\CNG1` with `IOCTL_SERIAL_LSRMST_INSERT` enabled so `com0com` injects baud-rate, line-control (data bits/parity/stop bits), and DSR open/close transitions directly into the byte stream — parsed cleanly even across 1-byte split read boundaries.
  - Dual bundled signed drivers: **`com0com` v3.0.0.0** (`Ports (COM & LPT)` class) and **`com0com` v2.2.2.0** (`CNCPORTS` legacy fallback).
- **Win32 Low-Latency I/O & Outlier-Clamped RFC 6298 PC ARQ (`bridge/core/win32_utils.py` & `bridge/bridge_engine.py`):**
  - Uses `timeBeginPeriod(1)` 1 ms multimedia timer, `1 ms` heartbeat loop, and reusable thread-local `OVERLAPPED` `WriteFile` (`write_overlapped`) with exact partial-offset resumption and generational queue invalidation (`_write_gen`) on TX-only app purges.
  - Adaptive PC ARQ implements RFC 6298 Jacobson/Karels (`10–28 ms` base, `1.0×..3.0×` progression capped at `80 ms`), excluding isolated `≥ 60 ms` NIC dwell outliers and clamping per-sample error to `±8 ms` so a single Intel dwell never inflates subsequent RTOs. UDP data sockets explicitly use `IP_TOS = 0x00` (`AC_BE`) to match the ESP8266.
- **Forensic WLAN Diagnostics & Windows Anti-Jitter Scripts (`bridge/core/wlan_diag.py`, `scripts/*.ps1`):**
  - Direct `wlanapi.dll` bindings read live 802.11 RSSI, TX/RX PHY rates, hardware retry/ACK-fail/FCS counters, and kernel `WLAN_ACM` / `WLAN_MSM` events; packet-signature detectors also warn automatically on off-channel Wi-Fi scan bursts (`SCAN`), laptop NIC/NDIS RX freezes (`RX_FRZ`), and power-save sleep wakeups (`PM_SLP`), with live 1 Hz RF/MAC telemetry refresh even under continuous traffic.
  - `scripts/pc_hotspot_mode.ps1` starts a 2.4 GHz Windows Mobile Hotspot completely offline via a temporary `*MSLOOP` adapter (`10.254.254.1`) + local `OfflineNcsiResponder`, and cooperates with Low-Latency Wi-Fi Mode to lock `autoconfig=no` post-Hotspot and disable Wi-Fi Direct virtual adapter power-save (`PnPCapabilities = 24`).
  - `scripts/wifi_tuning_mode.ps1` snapshots and toggles 13 multi-vendor adapter/OS properties (including single-transaction `INetCfg` bindings, global `PacketCoalescingFilter`, WFD virtual adapter power-save, and `CTS-to-self` mixed-mode protection) with full restore on `-Disable` or exit.

</details>

---

## Building & Automated Verification

The repository includes a 4-gate automated verifier (Python AST checks, PowerShell AST checks, PlatformIO ESP8266 build + `VERSION` parity, and **54 native-C++ + Python functional tests** compiling the real `esp_firmware/src/main.cpp` via MinGW `g++`):

```powershell
# Run all 4 pre-ship gates (compiles firmware, syncs esp_firmware/firmware.bin, runs all 54 tests)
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
├── tests/                                   # 54 automated tests + native C++ ESP mock SDK harness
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
