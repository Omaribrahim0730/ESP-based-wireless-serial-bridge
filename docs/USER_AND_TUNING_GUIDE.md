# Wireless Serial Bridge — User, Field Tuning & RF Engineering Guide

This guide explains **every configurable option** in the Wireless UART Bridge PC application and ESP-01S firmware, **when to use each option**, **recommended configurations for real-world field scenarios**, **how to read the live telemetry bar**, and the **verified ESP8266 SDK RF calibration internals** behind our thermal/stability design.

> For software architecture, wire structs, and developer invariants, see [`PROJECT_ARCHITECTURE_AND_AI_GUIDE.md`](PROJECT_ARCHITECTURE_AND_AI_GUIDE.md).

---

## 1. Quick-Start Recommended Profiles (By Scenario)

| Scenario | Wi-Fi Topology | Virtual COM Driver | PHY / Data Rate / TX Power | PC Low-Latency Wi-Fi | VCC Check |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Standard Field Tuning (Car, Recommended Default)** | **ESP SoftAP** (`192.168.4.1`, Ch 11 or cleanest 1/6/11) | **v3.0.0.0** (Ports Class) | `11G` / `12 Mbps Fixed` (or `6M` while moving) / `17.0 dBm (68)` | **ON** (all 13 enabled) | **OFF** *(boot PA comp auto-runs)* |
| **Field Tuning — ESP as Client (No Router)** | **PC Mobile Hotspot** (2.4 GHz) + **ESP Station (STA)** | **v3.0.0.0** (Ports Class) | `11G` / `12 Mbps Fixed` (or `11N` / `MCS1`) / `17.0 dBm (68)` | **ON** *(Hotspot-safe auto-protection active)* | **OFF** |
| **Hot Engine Bay (70–85 °C) / Moving / High EMI** | SoftAP or PC Hotspot | **v3.0.0.0** | `11G` / **`6 Mbps Fixed`** (BPSK 1/2) / **`17.0 dBm (68)` or `13.0 dBm (52)`** | **ON** | **OFF** *(enable briefly only to check rail)* |
| **Bench / Workshop with Router** | **ESP Station (STA)** on shop 2.4 GHz router (DHCP or Static IP) | **v3.0.0.0** | `11G` / `12 Mbps Fixed` / `13.0–17.0 dBm` | **OFF** *(or ON if jitter spikes)* | **OFF** |
| **Power-Rail Troubleshooting** | SoftAP or PC Hotspot | **v3.0.0.0** | `11G` / `12 Mbps Fixed` / `17.0–20.5 dBm` | **ON** | **ON** *(checks live `VCC Min` & ripple)* |

---

## 2. Main Window Controls & Quick Actions

| Control | What It Does | When to Use |
| :--- | :--- | :--- |
| **Connect to COM** | Creates/binds the virtual null-modem pair (`CNG1 ⇄ COM#`) or opens your selected physical COM port. | Always click this **before** opening your ECU tuning software (so the `COM#` port exists when the tuning app scans ports). |
| **START BRIDGE** | Starts the ULL-RUDP tunnel (UDP Port 23) to the ESP, syncs `VCC Check`, and forwards serial frames. | Click after `Connect to COM` and once your PC is on the ESP's Wi-Fi network (or PC Hotspot is running). |
| **Quick Actions ▾ → Reset ESP** | Sends `RESTART` over TCP Port 24. Triggers a clean reboot and runs full `RF_PRE_INIT()` ~200 ms RF calibration at the current silicon temperature. | Use if the ESP warmed up from cold to hot in an engine bay and `ESP-ARQ` started climbing, or after a wiring/ECU glitch. |
| **Quick Actions ▾ → Flush Buffers** | Purges PC COM TX/RX buffers, bridge queues, and ESP UART0 FIFOs cleanly using 0-byte sequence tombstones (no sequence break). | Use if an ECU handshake stalled mid-frame or stale bytes are stuck in the serial pipe. |
| **Quick Actions ▾ → Live Data Rate ▸** | Switches the ESP's fixed modulation rate (`6M`, `12M`, `18M`, `AUTO`, etc. for the active PHY) **in real time (< 5 ms, zero reboot, zero Wi-Fi drop)** via `SET_LIVE_RF`. | Use while driving or testing to compare `6 Mbps` vs `12 Mbps` vs `AUTO` on the fly without disconnecting the ECU. (For changing both Data Rate + RF TX Power live, use **Settings → ESP Wi-Fi & RF → Apply Live (No Reboot)**.) |
| **Quick Actions ▾ → Reconnect Wi-Fi** | Temporarily unlocks `autoconfig=yes`, reconnects Windows to your locked ESP SSID, and immediately re-locks `autoconfig=no` (~2 s, **zero adapter restart**, keeps all Low-Latency tweaks active). | Use if your laptop Wi-Fi dropped from the ESP while `Low-Latency Wi-Fi` is ON (also triggers automatically in the background if Wi-Fi drops while the bridge is running). |
| **Quick Actions ▾ → Unlock Wi-Fi Scan (20s)** | Temporarily unlocks Windows Wi-Fi scanning for 20 seconds while keeping all other Low-Latency Wi-Fi driver/power tweaks ON, then auto-relocks as soon as you connect (or when 20 s elapses / you click **Lock Wi-Fi Scan Now**). | Use when `Low-Latency Wi-Fi` is ON and you want the Windows Wi-Fi tray to display nearby networks so you can manually reconnect or switch SSIDs without toggling Low-Latency mode off. |
| **Quick Actions ▾ → Query ESP** | Reads full live ESP status over TCP Port 24 (`VER`, `MAC`, `MODE`, `PHY`, `POWER`, `RATE`, `BAUD`, `VCC`, `VCC_MIN`, `VCC_RIPPLE`, `LOOP_MAX`, `ESP_ARQ`) and updates Settings fields. | Use to verify the ESP's active firmware version, actual RF config, power-rail ripple, and max main-loop execution time (`LOOP_MAX`). |
| **PC Hotspot: OFF / ON** | Starts/stops an **offline-capable 2.4 GHz Windows Mobile Hotspot** on the laptop (uses a temporary `*MSLOOP` loopback adapter + local NCSI responder bound strictly to `10.254.254.1:53/:80` so Windows 10/11 starts the hotspot even with zero internet). | Use when you prefer the **laptop** to act as the Wi-Fi Access Point (better antenna/PA/thermal headroom) and the ESP connects in **Station (STA)** mode. Turning **PC Hotspot OFF** automatically turns **Low-Latency Wi-Fi OFF** as well; closing the app cleanly tears down both. |
| **Low-Latency Wi-Fi: OFF / ON** | Applies your selected Windows Wi-Fi anti-scan, driver, power, and OS tweaks (from Settings Tab 5) after backing up your original settings. | Turn **ON** during live car tuning/flashing to eliminate 100–300 ms Windows background-scan RTT spikes. Turn **OFF** (or close the app) when done to restore normal internet/Wi-Fi behavior. |
| **Settings → Reset All (App & ESP)** | Stops bridge/hotspot/low-latency Wi-Fi, factory-resets ESP EEPROM (`FACTORY_RESET`), and resets all local app settings to defaults. | Use when handing off hardware, recovering from misconfigured Station Wi-Fi credentials, or starting from a known-good baseline. |

---

## 3. Settings Reference (All 5 Tabs)

### Tab 1: Connection

#### COM Port Selection & Virtual Driver
- **Use virtual CNG1 pair (com0com automatic pairing)** *(Recommended — Default)*:
  - Automatically creates and manages a `CNG1 ⇄ COM#` virtual null-modem pair. Your ECU software connects to `COM#`; the bridge attaches to `\\.\CNG1` with RFC 2217 in-band baud/parity/line-state emulation.
- **Use existing physical/virtual COM port**:
  - Use only if you already have a pre-configured third-party virtual COM pair or want to bridge an existing hardware serial port directly.
- **Virtual Driver (`com0com`)**:
  - **`v3.0.0.0 — Ports Class (Legacy App Compatible)`** *(Recommended — Default)*:
    - Installs Microsoft WHQL-signed `com0com.sys` (`v3.0.0.0`) with `comport.inf` (`Class = Ports`) and `PlugInMode=no`.
    - Registers the app-facing `COM#` port under **Device Manager → Ports (COM & LPT)** (and WMI `Win32_SerialPort`), so **old ECU tuning apps** that enumerate `Ports (COM & LPT)` see the port immediately.
  - **`v2.2.2.0 — Legacy Signed (Classic Fallback)`**:
    - Pete Batard's classic signed build (`CNCPorts` Device Manager class).
    - **When to use:** Only switch to `v2.2.2.0` if a locked-down Windows installation (e.g., strict enterprise policy / HVCI) rejects `v3.0.0.0` installation or if a specific machine shows instability with `v3`.
  - **Cleanup com0com Ports:** Removes leftover `CNG1` pairs if a previous crash left orphaned ports behind.

#### ESP Address & Discovery
- **Target IP / Host:** Default `192.168.4.1` (ESP SoftAP IP). Automatically updated when using `Discover ESP` or when the ESP joins your PC Hotspot (`192.168.137.x`) or router.
- **Auto-discover ESP IP on Start & Reconnect** *(Recommended: ON)*:
  - Broadcasts UDP Port 2424 discovery across active subnets so you don't need to look up the ESP's DHCP IP when using **PC Hotspot** or a **shop router**.
  - **When to uncheck:** Only if you have **multiple ESP bridges** on the same router/hotspot and want to pin this PC strictly to one static IP.

#### PC Mobile Hotspot (Offline 2.4 GHz AP for ESP Station)
- **SSID / Password:** Leave blank to reuse Windows' existing Mobile Hotspot credentials, or enter custom credentials (saved in `gui_settings.json`).
- **Copy to ESP STA:** Copies the PC Hotspot SSID/Password straight into **Tab 3 → Station (STA) Parameters** (with DHCP) so you can click **Apply to ESP & Reboot** in one step.
- **When to use PC Hotspot instead of ESP SoftAP:**
  - Use **PC Hotspot + ESP STA** if the ESP runs hot in SoftAP mode (hosting an AP + beaconing consumes extra TX duty on the ESP-01S), if you want `802.11n (MCS1)` support, or if your laptop's Wi-Fi driver has trouble staying connected to a no-internet ESP SoftAP.
  - Use **ESP SoftAP** if you want the simplest zero-Windows-hotspot setup or if your laptop's Wi-Fi card does not support Hosted Network / Wi-Fi Direct AP mode.

---

### Tab 2: Serial Framing

- **Whitelist (Dynamic RFC2217)** *(Recommended — Default)*:
  - Automatically follows whatever baud rate, parity, data bits, and stop bits your ECU software requests via Windows `SetCommState()` — including **mid-session baud rate switching** (common in ECU bootloaders, K-Line fast-init, and flashing protocols).
  - **Allowed Parity / Stop Bits / Data Bits / Min–Max Baud (100 to 2,000,000) / Default Baud (`9600`):** Acts as a safety guard against bogus initial settings from buggy apps (out-of-range requests are clamped/ignored while valid ECU settings pass through immediately).
- **Force Fixed Framing**:
  - Ignores all baud/framing changes requested by the PC software and locks the ESP UART0 strictly to your chosen `Force Baud`, `Parity`, `Data Bits`, and `Stop Bits`.
  - **When to use:** Only when debugging raw serial devices, or when an old program leaves Windows COM defaults (`9600 8N1`) without calling `SetCommState()` while the ECU actually speaks a different fixed baud rate.

---

### Tab 3: ESP Wi-Fi & RF

#### Wi-Fi Operating Mode
- **SoftAP (ESP Creates Hotspot)** *(Default: `ESP-01S_Bridge`, `192.168.4.1`, Ch 11)*:
  - Best standalone plug-and-play field mode. Advertises `Gateway = 0.0.0.0` and `DNS = 127.0.0.1` so Windows never floods the ESP with internet/DNS probes.
  - **RF Channel (`1–13`):** Stick to non-overlapping channels **`1`, `6`, or `11`**. If `RTT` or `ARQ` is high in a crowded shop/parking lot, pick whichever of `1`, `6`, or `11` has the fewest neighboring networks (use `Scan Networks` in STA mode or a phone Wi-Fi analyzer).
- **Station (STA — ESP Joins Router/Hotspot)**:
  - Connects the ESP to your **PC Mobile Hotspot** or a **2.4 GHz workshop router**.
  - **Static IP:** Leave `DHCP` (recommended with Auto-discover), or enter `IP` (e.g., `192.168.137.50`) or `IP/GW` (e.g., `192.168.1.50/192.168.1.1`) for instant zero-DHCP boot.
  - **Built-in Fail-Safe:** If the configured router/hotspot is unreachable for **20 seconds**, the ESP automatically falls back to SoftAP (`ESP-01S_Bridge`, `192.168.4.1`) so you are never locked out.

#### PHY Mode, Data Rate & RF TX Power
- **PHY Mode:**
  - **`11G` (802.11g — 54 Mbps OFDM)** *(Recommended — Default)*: Best balance of low airtime, strong OFDM multipath immunity around car metal/engine bays, and full compatibility in both SoftAP and STA modes.
  - **`11N` (802.11n — HT20, STA Only):** Slightly higher efficiency on modern routers/PC Hotspots. Not supported by ESP8266 hardware in SoftAP mode (firmware automatically clamps SoftAP `11N → 11G`).
  - **`11B` (802.11b — 11 Mbps CCK/DSSS):** Legacy long-range fallback. Only use for long-distance outdoor links (> 25 m) or extreme RF interference where OFDM fails; airtime per packet is much longer than `11G`.
- **Data Rate:**
  - **`12 Mbps Fixed (QPSK 1/2)`** *(or `MCS1 13 Mbps` in 11N)* *(Recommended — Default)*: Eliminates Wi-Fi rate-adaptation hunting spikes while keeping QPSK 1/2 SNR margin very generous (~6–8 dB easier to demodulate than 54 Mbps 64-QAM).
  - **`6 Mbps Fixed (BPSK 1/2)`** *(or `MCS0 6.5 Mbps` in 11N)*: **Best choice for hot engine bays (70–85 °C), high EMI/ignition noise, or poor SNR.** BPSK 1/2 tolerates far more carrier frequency offset and PA distortion than QPSK/QAM, and 6 Mbps is still > 25× faster than a 115,200 baud ECU link.
  - **`18–54 Mbps Fixed`:** Only for clean, short-range bench links at very high baud rates (500k–2M baud). Avoid `48M`/`54M` (64-QAM) inside a hot car — 64-QAM collapses rapidly under PA compression or thermal crystal drift.
  - **`Auto`:** **Generally avoid for real-time tuning.** Rate-control probing causes periodic latency spikes and sudden rate drops.
- **RF TX Power:**
  - **`20.5 dBm (82)`** *(Default — Max SNR)*: Use when the ESP is mounted behind a metal firewall/hood or > 5–10 m from the laptop.
  - **`17.0 dBm (68)`** *(Recommended for close-range / hot engine bays)*: Reduces ESP8266 PA heat dissipation and current spikes (~30–40% less RF peak stress), improves PA EVM linearity at high temperature, and reduces 3.3 V rail sag — often **lowering** `ESP-ARQ` compared to `20.5 dBm` when sitting inside the cabin.
  - **`13.0 dBm (52)` / `10.0 dBm (40)`**: Ideal for bench testing (< 3 m) or extreme thermal enclosures where keeping the ESP-01S cool and the 3.3 V regulator ripple-free is top priority.

---

### Tab 4: Diagnostics & Firmware

- **ESP Power-Rail Diagnostics (`VCC Check`)**:
  - **OFF (`0 jitter`)** *(Recommended — Default)*: Disables periodic runtime `ESP.getVcc()` SAR-ADC sampling so Wi-Fi RX experiences zero `InterruptLock` micro-jitter. **Boot-time `VDD33` PA calibration (`sampleVccRail(true)`) still runs unconditionally on every cold boot and `ESP.restart()`**, and `Boot VCC` is still reported in `Query ESP`.
  - **ON (`2 Hz idle`)**: Enables periodic idle-gap `VDD3P3` sampling, live `VCC / Min` telemetry in `PKT_PONG`, and runtime `system_phy_set_tpw_via_vdd33()` updates on ≥ 25 mV rail shifts. Turn ON temporarily when diagnosing suspected 3.3 V regulator sag/ripple, then turn back OFF for best driving Wi-Fi performance.
- **Diagnostic File Logging**:
  - Writes timestamped system + traffic logs continuously to disk. Enable when capturing intermittent field dropouts for post-mortem analysis; leave off during routine tuning to avoid unnecessary disk writes.
- **Wireless Firmware Update (OTA)**:
  - **Use Embedded** flashes the exact `firmware.bin` bundled inside the `.exe` (always matched to the app's `VERSION`).
  - **Reset Wi-Fi settings to factory defaults after OTA** *(Default: OFF)*: By default, OTA **preserves** your saved EEPROM Wi-Fi/RF configuration. Check this box only if you want the ESP to return to factory SoftAP (`ESP-01S_Bridge`, `192.168.4.1`) after flashing.

---

### Tab 5: Low-Latency Wi-Fi (13 Individual Options)

When **Low-Latency Wi-Fi** is enabled, the app snapshots your current Windows Wi-Fi/power/registry settings and applies only the checked switches below. Turning it **OFF** restores the exact backup snapshot.

**Status Badges Explained:**
- `Applied` (green): Changed successfully on this PC.
- `Already set` (teal): Already in the optimal low-latency state.
- `Protected (Hotspot)` (teal): Intentionally left running because **PC Mobile Hotspot** requires it (`wlan_autoconfig_lock`, `wifi_direct`, or `NCSI active probing`).
- `Not supported` (amber): Your specific Wi-Fi adapter driver does not expose this property (safe to ignore).
- `Skipped (OFF)` (gray): Unchecked by you.

#### Group 1 — Scan Lock & Background Services
| Option | What It Does | When to Uncheck |
| :--- | :--- | :--- |
| **Lock WLAN AutoConfig background roaming scans (`autoconfig=no`)** | Stops Windows from pulling the Wi-Fi radio off-channel every ~60 s to scan for other SSIDs (biggest single cause of 150–300 ms spikes). | Uncheck if you frequently switch SSIDs while Low-Latency mode is active. *(Auto-protected when PC Hotspot is ON.)* |
| **Disable Microsoft Wi-Fi Direct virtual adapters (P2P scans)** | Stops hidden Wi-Fi Direct / Miracast P2P discovery scans. | Uncheck if you use Miracast/wireless display. *(Auto-protected when PC Hotspot is ON.)* |
| **Stop Geolocation (`lfsvc`), Connect Now (`wcncsvc`) & Intel PROSet (`ZeroConfigService`) scan services** | Stops and temporarily sets `StartType = Disabled` on Windows Location, WCN, and Intel PROSet private-scan services (preventing Windows Trigger-Start from silently restarting `lfsvc` mid-drive), then restores original `StartType` & running state when turned OFF. | Uncheck only if another app on the laptop requires Windows Geolocation while tuning. |

#### Group 2 — Wi-Fi Adapter Driver Properties
| Option | What It Does | When to Uncheck |
| :--- | :--- | :--- |
| **Disable Packet Coalescing & Receive Segment Coalescing (RSC)** | Delivers every UDP datagram immediately to the app instead of batching packets in the NIC driver. | Rarely needs disabling; uncheck only if a quirky driver fails `Set-NetAdapterAdvancedProperty`. |
| **Disable Throughput Booster / Frame Aggregation** | Reduces NIC TX buffering delay for tiny 10–60 byte ECU frames. | Uncheck if transferring large files over Wi-Fi concurrently. |
| **Disable MIMO Power Save (`No SMPS`)** | Keeps all RX chains awake continuously to avoid wakeup latency. | Uncheck on very old laptops if battery drain is a concern. |
| **Set Roaming Aggressiveness to Lowest** | Stops the NIC from hunting for stronger BSSIDs when signal dips slightly inside a car. | Uncheck if walking between multiple shop APs on the same SSID. |
| **Lock 2.4 GHz Channel Width to 20 MHz** | Stops 20/40 MHz OBSS coexistence scans and interference; ESP8266 only uses 20 MHz anyway. | Almost never needs disabling for ESP8266 links. |
| **Lock Dual-Band adapter to 2.4 GHz mode (`WirelessMode` / `Band`)** | Prevents the laptop from scanning 5 GHz / 6 GHz channels (cutting scan latency dramatically). | **Uncheck** if your workshop router is 5 GHz-only (dual-band bridged) or if an older Intel/Realtek/MediaTek driver drops connection when `WirelessMode` is changed. |
| **Apply vendor uCode anti-sleep & anti-scan registry flags** | Sets vendor-specific NIC registry overrides to suppress firmware power-save naps and background scans. | **First switch to uncheck** if a particular laptop Wi-Fi card becomes unstable, fails to reconnect after adapter restart, or shows degraded signal in Low-Latency mode. |

#### Group 3 — Windows Power Plan & Network Stack
| Option | What It Does | When to Uncheck |
| :--- | :--- | :--- |
| **Max Wireless Power Plan, PCIe ASPM Off & block device sleep** | Prevents Windows from putting the Wi-Fi card or PCIe bus into low-power `D2/L1` sleep between ECU polls. | Uncheck only if running long bench sessions on a weak laptop battery. |
| **Disable NDIS Multimedia Network Throttling (`MMCSS`)** | Removes Windows' 10-packets/ms non-multimedia throttle cap. | Safe on all Windows 10/11 systems; rarely needs unchecking. |
| **Silence OS chatter (NCSI probing, IPv6/LLTD/Responder & NetBIOS)** | Stops Windows background multicast/IPv6/NetBIOS chatter on the Wi-Fi link. *(NCSI active probing is automatically preserved while PC Hotspot is active.)* | Uncheck if you need Windows File Sharing (SMB/NetBIOS) or IPv6 on the same adapter while tuning. |

> **Tip:** After checking/unchecking options while Low-Latency Wi-Fi is already ON, click **Re-apply Now** to cleanly roll back and re-apply your updated selection.

---

## 4. Reading the Live Telemetry Bar & Field Troubleshooting

When the bridge is active, the top status bar displays (click the bar anytime to open the **Live Latency Graph**):

```text
UDP Active | RTT:  2.4 ms (1% Worst:  9.8, Avg:  3.1) | FEC: 2 | PC-ARQ: 0 | ESP-ARQ: 4 | Dup: 0 | VCC: Off
```

| Metric | Meaning | Healthy Target |
| :--- | :--- | :--- |
| **RTT (`1% Worst`, `Avg`)** | True end-to-end delivery latency over the **rolling last 60 seconds** — combines both idle `PING/PONG` **and** active `DATA → ACK` deliveries (including retried `PC-ARQ` packets). **`1% Worst` (P99)** is the 99th-percentile tail latency that actually causes ECU disconnects. Color: **Green** `Avg < 20 ms & 1% Worst < 40 ms`, **Amber** `Avg < 40 ms & 1% Worst < 80 ms`, **Red** otherwise. | Avg `< 10 ms`, `1% Worst < 35 ms` |
| **Live Latency Graph** | Open from **Quick Actions → Live Latency Graph** or by clicking the top telemetry bar. Plots the rolling 60-second delivery latency curve, dashed `1% Worst (P99)` and `40 ms warn` lines, live Wi-Fi RSSI / link rate, and forensic markers (`PC-ARQ`, `Dup`, `ESP-ARQ`, `FEC`, `WLAN/Drop`). Uses 0% CPU when closed. | Smooth blue line below `40 ms warn`, few/no red dots |
| **`[FORENSIC]` Drive Logger** | Automatically logs direction & Windows `wlanapi.dll` 802.11 MAC/PHY verdicts to the System Log whenever a duplicate ACK (`Δt_esp` echoed by ESP), latency spike (`≥ 40 ms`), UDP drop, or Windows kernel Wi-Fi event (`ScanComplete`, `RoamingStart`, `Disconnected`) occurs:<br>• **`PC_DRIVER_TX_FREEZE`** (`Δt_esp < 3.5 ms`, `dRetry = 0`): Laptop Wi-Fi driver/OS stalled TX queue before transmitting.<br>• **`AIRTIME_CCA_OR_RF_RETRIES`** (`Δt_esp < 3.5 ms`, `dRetry > 0` or `dAckFail > 0`): Laptop adapter fought 2.4 GHz airtime congestion or RF collisions.<br>• **`ESP_TO_PC_RETURN_DELAY`** (`Δt_esp ≥ 7.0 ms`): Original packet arrived on time; return ESP → PC ACK was delayed/lost. | Zero `[FORENSIC]` lines during steady driving |
| **Quick Actions ▾** | Organized into 3 groups:<br>1. **Live Monitoring & RF:** `Live Latency Graph`, `Live Data Rate ▸` (instant zero-reboot rate switch).<br>2. **Low-Latency Wi-Fi Recovery:** `Reconnect Wi-Fi`, `Unlock Wi-Fi Scan (20s)` (active when Low-Latency Wi-Fi is ON and Hotspot is OFF).<br>3. **ESP & Serial Actions:** `Flush Buffers`, `Reset ESP`, `Query ESP`. | — |
| **FEC** | Tier-1 **0 ms** recoveries where a dropped packet was healed instantly by the piggybacked `N-1` payload in the next packet. | Small numbers are normal & healthy (means Tier-1 saved you from a retry). |
| **PC-ARQ** | Packets **PC → ESP** that required a Tier-3 Adaptive Fast-ARQ retransmission (`16–28 ms` Jacobson/Karels dynamic base, capped at `80 ms`). | Near `0` (occasional single-digit counts over long sessions are fine). |
| **ESP-ARQ** | Packets **ESP → PC** that required a Tier-3 Hardware-MAC-Aware Fast-ARQ retransmission on the ESP (`4 ms` fast recovery if HW MAC drops the frame; `16 ms` holdoff when peer already 802.11 hardware-ACKed). | Near `0` (should roughly match `PC-ARQ`; massive asymmetry points to ESP TX). |
| **Dup** | Duplicate ACKs / packets that arrived **after** a retry had already been sent (indicates the original packet wasn't lost — it was just delayed past the 12 ms RTO). | Near `0`. |
| **VCC (`Min`)** | Live ESP8266 `VDD3P3` supply rail voltage and lowest dip recorded since boot (sampled during idle gaps when `VCC Check` is ON). | `3.15–3.45 V` with `Now − Min < 0.15 V` (never `< 3.05 V`). |

### Field Troubleshooting Matrix

| Symptom in Telemetry | Most Likely Root Cause | Recommended Action |
| :--- | :--- | :--- |
| **`ESP-ARQ` huge (hundreds/thousands), `PC-ARQ` small** | ESP-01S TX degradation: high silicon temperature (70–85 °C), PA compression at `20.5 dBm`, or 3.3 V rail noise/sag during TX bursts. | 1. Ensure ESP runs **v6.7.0+** (`RF_PRE_INIT` full cal + `freq_trace_enable` + live `VDD33` PA comp).<br>2. Drop **RF TX Power** to `17.0 dBm (68)` or `13.0 dBm (52)`.<br>3. Switch **Data Rate** to `6 Mbps Fixed`.<br>4. Add/check a `470 µF` bulk cap + `100 nF` ceramic cap right at ESP `VCC/GND` and verify linear regulator heat. |
| **`PC-ARQ` and `Dup` climbing together, `Max RTT` spiking 100–300 ms** | Packets are being **delayed** (not lost) — classic Windows Wi-Fi background scanning or power-save nap. | Enable **Low-Latency Wi-Fi**. If already ON, verify `wlan_autoconfig_lock` and `power_plan_aspm` show `Applied` (and try switching Wi-Fi channel to `1`, `6`, or `11`). |
| **`VCC Min` drops `< 3.05 V` or `VCC_RIPPLE > 150 mV` in `Query ESP`** | Under-powered 3.3 V regulator, thin/long power wires, or missing bulk decoupling capacitor on the ESP-01S. | Improve 3.3 V regulator current capacity (≥ 500 mA peak), shorten wires, add `470 µF` low-ESR electrolytic + `100 nF` ceramic across `VCC–GND`, and optionally lower RF TX power to `17.0 dBm`. |
| **Performance degrades after 5–10 minutes of heat, even with `v6.5` restart** | Stale cold-boot `RF_CAL` reused from flash (`phy_init_data[114]=1`) + uncompensated crystal drift. | Update ESP firmware to the latest bundled build via OTA (**Settings → Diagnostics & Firmware → Use Embedded**). If mounted in an extreme heat soak, click **Quick Actions → Reset ESP** once warmed up (runs fresh 200 ms `RF_CAL` at hot temperature) and use `17.0 dBm` + `6M`/`12M`. |
| **ECU app does not list the virtual `COM#` port** | Legacy app only scans `Device Manager → Ports (COM & LPT)` (`Win32_SerialPort`), while `com0com v2.2.2.0` hides ports under `CNCPorts`. | In **Settings → Connection**, select **`v3.0.0.0 — Ports Class`**, click **Switch Driver**, then click **Connect to COM** before launching the ECU app. |
| **PC Hotspot fails when offline ("No internet")** | Windows 10/11 `icssvc` requires an adapter with `NCSI InternetAccess` capability. | Handled automatically since **v6.8.0+** via `*MSLOOP` (`10.254.254.1`) + local `OfflineNcsiResponder`. Ensure no third-party firewall blocks local loopback traffic on `10.254.254.1:53` / `:80`. |

---

## 5. ESP8266 RF Calibration, 85 °C Thermal Behavior & SDK Internals

> **Verified directly from Arduino-ESP8266 `core_esp8266_phy.cpp` and disassembly of the compiled `NONOSDK22x_190703` `libphy.a` / `libmain.a` inside `firmware.elf`.**  
> This section documents why our firmware uses `RF_MODE(RF_CAL)` + `system_phy_set_powerup_option(3)` + `system_phy_freq_trace_enable(true)` — and why we **intentionally do NOT** force `phy_init_data[112] = 1` (168 MHz BBPLL).

### 5.1 Arduino-ESP8266 `phy_init_data` Defaults (Why v6.5 Degraded Under Heat)
In `core_esp8266_phy.cpp` (default `phy_init_data` table):
- **`phy_init_data[112]` (`freq_correct_en`) = `0` (OFF by default):** No crystal frequency-offset measurement or carrier compensation runs at all.
- **`phy_init_data[113]` (`force_freq_offset`) = `0`:** No fixed frequency offset applied (units: 8 kHz signed).
- **`phy_init_data[114]` (`rf_cal_use_flash`) = `1` (Partial TX-power cal only, ~20 ms):** On every boot and `ESP.restart()`, the SDK skips full RF calibration and reuses the **cold-boot calibration sector cached in flash (`0xFC000`)**.

At **85 °C** (hot engine bay + ESP-01S self-heating at `20.5 dBm`), three things happen simultaneously if defaults are left untouched:
1. **PA gain & bias shift** with temperature and VDD3P3 voltage (causing TX EVM distortion and asymmetric `ESP-ARQ` surges while RX stays mostly intact).
2. **TX/RX IQ mismatch & DC-offset drift** away from the cold-boot flash calibration.
3. **26 MHz crystal frequency drift** shifts the 2.4 GHz RF carrier (`~2.45 GHz × ppm`, e.g., `±20 ppm ≈ ±49 kHz`, approaching the 802.11g/n tolerance limits at higher modulations).

In `v6.5`, calling `system_phy_set_powerup_option(3)` right before `ESP.restart()` had **zero effect** because the SDK stores that option in **volatile `.bss` RAM**, which is wiped immediately on reboot before `register_chipv6_phy()` executes.

### 5.2 Exact `phy_init_data[112]` (`freq_correct_en`) Bitfield & SDK Clamping
From `core_esp8266_phy.cpp:268-277`:

| Byte `112` Value | Bitfield Meaning | Drift Direction Corrected | BBPLL / CPU / APB Clock |
| :---: | :--- | :--- | :--- |
| **`0`** *(SDK Default)* | `bit0 = 0`: Disabled | None | **160 MHz** (exact UART0 baud) |
| **`1`** | `bit0 = 1, bit1 = 0`: Auto-measure & correct | **Both `+` and `-`** | **168 MHz (+5% overclock!)** |
| **`3`** | `bit0 = 1, bit1 = 1`: Auto-measure & correct | **`+` direction ONLY (not `-`)** | **160 MHz** (exact UART0 baud) |
| **`5`** | `bit0 = 1, bit1 = 0, bit2 = 1`: Force offset from byte `113` | Forced `+` or `-` | **168 MHz (+5%)** |
| **`7`** | `bit0 = 1, bit1 = 1, bit2 = 1`: Force offset from byte `113` | Forced `+` only | **160 MHz** |

#### Crucial SDK Finding in `NONOSDK22x_190703` (`flash_data_check`, `0x4023dea4`–`0x4023e123`)
Disassembly of `firmware.elf` proves that `libphy.a` actively **overrides `phy_init_data[112]` at boot** based on the `freq_trace_enable` flag set by `system_phy_freq_trace_enable(bool)`:
- When `freq_trace_enable == 0` (`false`, default):
  - `flash_data_check` (`0x4023e103`–`0x4023e120`) **overwrites byte `112` values `{0, 1, 3}` back to `0` (OFF)** and sets runtime active tracking `[a0+95] = 0`.
- When `system_phy_freq_trace_enable(true)` (`freq_trace_enable == 1`) is called in `RF_PRE_INIT()`:
  - `flash_data_check` (`0x4023dea4`–`0x4023deec`) **automatically overwrites byte `112` values `{0, 1, 3}` to `3`** (160 MHz BBPLL, `+` direction compensation) **AND enables active runtime tracking (`[a0+95] = 1`)**.

### 5.3 Why We Do NOT Use `byte 112 = 1` (168 MHz BBPLL) with UART Baud Scaling
It is tempting to think: *"Why not set `phy_init_data[112] = 1` so both `+` and `-` crystal drift are compensated, and just scale the UART0 divider by `21/20` (`84 MHz / 80 MHz`)?"*

Disassembly of `libphy.a` reveals **three hard reasons why `byte 112 = 1` is unsafe for an automotive UART bridge**:
1. **Dynamic Runtime BBPLL Switching (`change_bbpll160` at `0x40234358`):**
   `libphy.a` does **not** keep the BBPLL permanently locked at 168 MHz — it dynamically switches between **160 MHz** and **168 MHz** across RF/PHY/sleep state transitions (`change_bbpll160`, `change_bbpll160_sleep`). Any static `21/20` UART0 baud compensation would suddenly go **−5.0% off** whenever `libphy.a` drops BBPLL back to 160 MHz — exceeding the ±2–3% UART framing limit and silently corrupting ECU frames.
2. **SDK Actively Clamps `byte 112 = 1`:**
   With standard `system_phy_freq_trace_enable(false)` it gets clamped to `0`; with `system_phy_freq_trace_enable(true)` it gets clamped to `3`. Bypassing that clamp requires both a custom `phy_init_data` table **and** writing an undocumented internal state (`freq_trace_enable = 2`, bypassing `bnei a0, 1` at `0x4023dea4`).
3. **+5% Thermal Overclock at the 85 °C Ceiling:**
   168 MHz BBPLL overclocks the **CPU (168 MHz)**, **APB bus (84 MHz)**, and **SPI Flash (42 MHz)** by +5% right at the 85 °C operating limit of typical ESP-01S flash chips (and shifts `millis()`/`micros()` timing by +5%), increasing crash risk during hot engine-bay operation.

### 5.4 What `v6.7.0+` Does Instead (Safe, Verified Production Design)
In [`esp_firmware/src/main.cpp`](../esp_firmware/src/main.cpp):
1. **`ADC_MODE(ADC_VCC);` + `RF_MODE(RF_CAL);`** at global scope.
2. **`RF_PRE_INIT()`** runs before `register_chipv6_phy()` on **every cold boot and every `ESP.restart()`**:
   - `system_phy_set_powerup_option(3);` — Forces full ~200 ms RF calibration (VDD33, TX PA power control, TX/RX IQ mismatch, DC offset, baseband filters) at the current silicon temperature instead of reusing stale cold-boot flash calibration.
   - `system_phy_freq_trace_enable(true);` — Automatically configures `phy_init_data[112] = 3` + active runtime tracking (`[a0+95] = 1`) while guaranteeing **160 MHz BBPLL** and **exact UART0 baud clocks**.
3. **Live `VDD33` PA Compensation (`sampleVccRail()`):**
   - During idle gaps (max 2 Hz, when `VCC Check` is ON), passes raw `1/1024 V` `ESP.getVcc()` into `system_phy_set_tpw_via_vdd33(raw)` (on boot or whenever supply rail shifts ≥ 25 mV), immediately followed by `system_phy_set_max_tpw(bridgeCfg.tx_power)` so user TX-power caps are always honored.
4. **Recommended Field Mitigation for Extreme Heat (70–85 °C):**
   - Lower **RF TX Power** from `20.5 dBm (82)` to **`17.0 dBm (68)`** or **`13.0 dBm (52)`** (dramatically reduces PA self-heating and EVM distortion).
   - Use **`11G` at `6 Mbps Fixed`** (BPSK 1/2) or **`12 Mbps Fixed`** (QPSK 1/2) instead of high-order QAM (`36–54M`) or `AUTO`.
   - Keep **3.3 V supply ripple < 150 mV** (`470 µF` + `100 nF` right at ESP-01S `VCC/GND`).

### 5.5 Measuring Live PLL Compensation & Crystal Drift (`Quick Actions → Query ESP`)
To verify on your real ESP-01S whether the 26 MHz crystal drifts in the compensated direction or gets clamped at `0` at 85 °C, click **Quick Actions → Query ESP** (cold vs. after 10 minutes of heat). The report displays:

```text
• RF PLL & Drift  : Applied PLL: -40 kHz (-16.3 ppm) | Filtered Drift: -46 kHz (-18.8 ppm) | Raw Avg: -44 kHz [Compensating]
```

| Field | Underlying SDK Symbol | Plain-English Meaning |
| :--- | :--- | :--- |
| **`Applied PLL`** (`PLL_OFF`) | `phy_freq_offset` | Exact frequency shift (kHz & ppm) the SDK is currently applying to the RF synthesizer. Moves in **`40 kHz` (`~16.3 ppm`)** steps within **`-300 .. 0 kHz`** (`160 MHz` mode). `0` means no PLL step is active. |
| **`Filtered Drift`** (`FREQ_FILT`) | `TestStaFreqCalValFilter` | Smoothed (IIR-filtered) frequency offset measured from incoming Wi-Fi packets — **unclamped**, so it shows **both `+` and `-` drift** even when the PLL is clamped at `0`. This is the number the SDK compares against `±40 kHz` to decide when to step the PLL. |
| **`Raw Avg`** (`FREQ_RAW`) | `avg_freqoffset_sta_freqcal` (STA) / `AvgFreqOffsetInOneChk` (SoftAP) | Latest unsmoothed packet-window average straight from the hardware Wi-Fi baseband frequency-offset detector (`phy_get_bb_freqoffset`). |
| **Status Tag** | Derived from `PLL_OFF` & `FREQ_FILT` | - **`[Within +-40 kHz deadband]`**: Crystal is within ±16 ppm; no PLL step needed.<br>- **`[Compensating]`**: Crystal drifted in the compensated direction and the PLL stepped `-40..-300 kHz` to correct it.<br>- **`[CLAMPED AT 0 - uncompensated +drift!]`**: `Filtered Drift > +40 kHz` while `Applied PLL = 0` — proves the crystal drifted in the direction blocked by the 160 MHz BBPLL limit (mitigate with `17.0/13.0 dBm` + `6M` BPSK or better cooling). |

---

## 6. Live-Silicon Latency Optimization Guide (Intel Dual Band Wireless-AC 8260 + Windows 11)

Benchmarked head-to-head on an ESP-01S (GPIO1↔GPIO3 hardware loopback) paired with an **Intel AC 8260** Windows 11 laptop with **Low-Latency Wi-Fi Mode ON** (including the `lfsvc` Trigger-Start `Disabled` lock):

### 6.1 Recommended Profiles
| Goal | Mode | Channel | PHY / Rate | TX Power | Measured Bench Performance (16 B round-trip, measured on `v7.0.0`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Lowest Overall Latency (SoftAP, Live Tuning / Config)** | **ESP SoftAP** | **Cleanest of `1 / 6 / 11`** *(Ch 6 won on bench)* | **`11G` + `12M` Fixed** *(or **`6M`** for stronger under-hood driving margin)* | **`68` (`17.0 dBm`)** | **115200 baud (2 min, 7,769 pkts):** `med = 3.44 ms`, `P95 = 5.21 ms`, **`P99 = 7.44 ms`**, `P99.5 = 8.66 ms`, **`ESP-ARQ = 0`**, `PC-ARQ = 27`<br>**9600 baud (60 s, 1,967 pkts):** `med = 19.61 ms` (`+1.7 ms` over 17.9 ms UART wire), `P99 = 23.42 ms`, **`ESP-ARQ = 0`** *(and `6M`: `P99 = 23.71 ms` with `−27%` `MAC_ACKTO`)* |
| **Strict 50 ms ECU Flashing & Zero 100 ms Intel Stalls** | **PC Mobile Hotspot** *(Intel 8260 = AP, ESP = STA)* | **Ch 6** *(connect to Ch 6 SoftAP first, then start Hotspot before rebooting ESP to STA)* | **`11N` + `MCS0` Fixed** *(best under-hood RF margin)* or **`MCS1`** | **`68` (`17.0 dBm`)** | **115200 baud (2 min, 7,773 pkts, even on congested Ch 11):** `L=0`, `med = 3.84 ms`, `P99 = 15.65 ms`, **`max = 36.45 ms`**, **`0` packets ≥ 40 ms**, **`0` packets ≥ 80 ms**, **`ESP-ARQ = 0`**, **zero 51.6 s Intel client dwells** |

### 6.2 Key Bench Findings & Pitfalls to Avoid
- **Intel AC 8260 51.6-Second Client-Mode Dwell (Why Hotspot Wins for Strict 50 ms ECU Flashing):** In SoftAP mode (Intel = client), Intel's closed-source `.ucode` firmware runs an internal ~51.6 s (`500` beacons) off-channel dwell (`~99–128 ms`), sending `PM=1` to the ESP SoftAP even with Windows background scanning disabled. **PC Mobile Hotspot (AP mode)** eliminates this dwell 100% (`max = 36.45 ms`, `0` spikes ≥ 40 ms across 7,773 packets in 2 minutes).
- **Forcing Windows Mobile Hotspot onto Channel 6:** Windows' Hotspot API only selects the band (`2.4 GHz`), defaulting to Ch 11 when Wi-Fi is disconnected. Because Intel AC 8260 has a single radio tuner, starting **PC Mobile Hotspot** *while still connected to your Ch 6 SoftAP* physically forces Hotspot onto **Ch 6**, where it stays after the ESP reboots into STA mode.
- **Avoid Channel 13 on Intel AC 8260:** Intel Location Aware Regulatory (LAR) treats Ch 12–13 as passive/restricted on Windows, causing severe TX stalls and dropped frames (`33–38` drops, `max = 245 ms`). Stick to the cleanest non-overlapping channel in **`1 / 6 / 11`** (use **Settings → Scan Networks** to check channel utilization).
- **Avoid `AUTO` Rate in Both SoftAP and STA (`11N`):** Fixed **`11G 12M`** (or **`6M`** for +3 dB under-hood margin) in SoftAP and fixed **`11N MCS0` / `MCS1`** in Hotspot STA eliminate rate-control hunting and cut hardware ACK timeouts dramatically.
- **Keep TX Power at `68` (`17.0 dBm`):** Lowering ESP TX power to `20–48` (`5–12 dBm`) increased 9600-baud `≥40 ms` spikes up to 6× without reducing median latency.
- **Intel `Mixed Mode Protection = CTS-to-self Enabled` (`CtsToItself = 1`, auto-applied by `scripts/wifi_tuning_mode.ps1`):** Proven in a 4-leg interleaved ABBA (`5,841` vs `5,840` pkts) to cut P99 by `−11%`, P99.5 by `−13%`, `≥20 ms` spikes by `−50%`, `MAC_ACKTO` by `−24%`, and `ESP-ARQ` to `0`.
- **ESP `MAC_RETRY = 15` + Multi-Retry MAC-Aware ARQ (`4 → 8 → 14 → 22 → 36 → 60 ms`) + Outlier-Clamped PC ARQ:** Uses the exact 4-bit ceiling of `rcReachRetryLimit()` (`15`), recovers multi-packet RF drops nearly 2× faster, prevents single `≥60 ms` dwells from poisoning PC ARQ to `28 ms`, and uses a `350 ms` reorder gap timeout to ride through 250–350 ms under-hood fades without `SeqSkips`.
- **Tighter UART RX Coalescer (`idleGapUs = 1.125 × char + 50 µs`, clamped `140..2400 µs`):** Shaves `0.10–0.22 ms` off every returning ECU reply (`~146 µs` at 115200 8N1, `~1221 µs` at 9600 8N1) with zero mid-frame packet splitting.

