# Configuration Reference — All 5 Settings Tabs & Quick Actions

Every setting in the Windows application is organized into 5 tabs inside **Settings**, plus the **Quick Actions ▾** menu on the main window.

For plain-English explanations of Wi-Fi modes (`11B`/`11G`/`11N`), data rates, channels, and `N−1 FEC` / `ARQ`, see **[Wi-Fi, RF & Protocol Basics](WIFI_AND_RF_BASICS.md)**.

---

## Tab 1 — Connection

<p align="center">
  <img src="images/gui_settings_connection.png" alt="Tab 1 — Connection, com0com Driver, and PC Hotspot" width="600">
</p>

- **COM Port Selection:** Choose **Virtual `CNG1` pair (`com0com` automatic pairing)** *(recommended default — installs the bundled driver and creates a new `COM#` port for your serial app)* or bind directly to an **existing physical/virtual COM port**.
- **Virtual Driver (`com0com`):** Switch between **`v3.0.0.0 (Ports Class)`** *(default — registers under Windows `Ports (COM & LPT)` so older ECU/industrial apps detect it)* and **`v2.2.2.0 (Legacy)`** *(fallback)*, plus **Cleanup com0com Ports** to remove orphaned pairs.
- **ESP Address & Discovery:** Target ESP IP (`192.168.4.1` default), **Auto-discover ESP IP on Start & Reconnect** (UDP Port 2424 broadcast across all local IPv4 subnets), plus **Discover ESP** and **Query ESP** buttons.
- **PC Mobile Hotspot:** Configure SSID/password for an offline 2.4 GHz Windows Mobile Hotspot, **Copy to ESP STA**, and **Start/Stop Hotspot** from either this tab or the main window.

---

## Tab 2 — Serial Framing

<p align="center">
  <img src="images/gui_settings_framing.png" alt="Tab 2 — Serial Framing Policy" width="600">
</p>

- **Whitelist (Dynamic Framing)** *(Default — labeled `Dynamic RFC2217` in the UI)*: Lets your serial software change baud rate, parity, data bits, and stop bits automatically mid-session (via `com0com`'s local `LSRMST` event stream + in-sequence UDP `PKT_UART_SET`) — constrained to your allowed parity (`None`/`Even`/`Odd`), stop bits (`1`/`2`), data bits (`5`–`8`), baud range (`100`–`2,000,000`), and startup default baud (`9600`).
- **Force Fixed Framing:** Locks the ESP UART to one fixed baud rate, parity, data bits, and stop bits regardless of what the PC serial software requests.
- **Strict Lossless Mode (ECU / MCU Flashing):** Opt-in toggle (`FLAG_STRICT_MODE`, persisted in `gui_settings.json`, also available under **Quick Actions ▾**). Disables 350 ms gap skipping, gross desync fast-forward, ESP TX slot eviction/tombstoning, PC stale-serial drops, and silent auto-reconnect. On any unrecoverable loss, mid-stream link drop, or ESP UART0 RX overflow (`Serial.hasOverrun()`), the bridge sends `PKT_RST | FLAG_STRICT_ABORT` and immediately halts with a red `STRICT ABORT` banner so flashing software stops cleanly instead of silently skipping bytes.

---

## Tab 3 — ESP Wi-Fi & RF

<p align="center">
  <img src="images/gui_settings_wifi.png" alt="Tab 3 — ESP Wi-Fi and RF Settings" width="600">
</p>

- **Wi-Fi Operating Mode:** Switch between **SoftAP** (SSID, Password, RF Channel `1–13`) and **Station (`STA`)** (scan nearby SSIDs, password, and `DHCP`, static `IP`, or `IP/GW` with a fixed `255.255.255.0` subnet mask).
- **PHY Mode, Data Rate & RF Power:** Choose `11G` / `11N` / `11B`, exact fixed or `Auto` data rate, and TX Power (`10.0`–`20.5 dBm`).
- **Apply Live (No Reboot):** Applies **Data Rate** and **RF TX Power** live in ESP RAM within the active PHY mode with zero disconnect *(changing PHY mode `11B` ↔ `11G` ↔ `11N` requires **Apply to ESP & Reboot**)*.
- **Apply to ESP & Reboot:** Writes all settings permanently to EEPROM and restarts the ESP (triggering fresh `RF_CAL`).
- **Factory Reset ESP:** Restores default SoftAP settings (`ESP-01S_Bridge`, Channel 11, `11G 12M`, `20.5 dBm`).

---

## Tab 4 — Diagnostics & Firmware

<p align="center">
  <img src="images/gui_settings_ota.png" alt="Tab 4 — Diagnostics and Wireless OTA" width="600">
</p>

- **ESP Power-Rail Diagnostics (`VDD3P3`):** Optional live 3.3 V rail voltage monitoring *(default **OFF** — see [Wi-Fi, RF & Protocol Basics](WIFI_AND_RF_BASICS.md#5-why-periodic-vdd-checks-cause-wi-fi-jitter) for why periodic SAR-ADC reads add RF jitter)*. Enable temporarily only when troubleshooting a suspect 3.3 V regulator.
- **Logging & Diagnostics:** Enable continuous session log files to disk and toggle **Verbose / Debug Logs**.
- **Wireless Firmware Update (OTA):** Flash the bundled firmware (**Use Embedded**) or a custom `.bin` (**Select .bin...**) wirelessly over TCP Port 24 (`~3 s`), with an option to wipe Wi-Fi EEPROM settings after flashing. Interrupted OTA connections or `> 10 s` stalls auto-abort safely without bricking or deadlocking the ESP.

---

## Tab 5 — Low-Latency Wi-Fi

<p align="center">
  <img src="images/gui_settings_lowlat.png" alt="Tab 5 — Low-Latency Wi-Fi Tuning" width="600">
</p>

- **13 Individual Checkboxes** grouped into:
  - **Scan Lock & Background Services:** `autoconfig=no` (including post-Hotspot scan locking), Wi-Fi Direct P2P adapters, `lfsvc`/`wcncsvc`/`ZeroConfigService`.
  - **Wi-Fi Adapter Driver Properties:** Packet Coalescing/RSC + global `PacketCoalescingFilter`, Throughput Booster, MIMO Power Save, Roaming Aggressiveness, 20 MHz Channel Width, 2.4 GHz Band Lock, vendor anti-sleep flags + `CTS-to-self`.
  - **Windows Power Plan & Network Stack:** Max Wireless Power + PCIe ASPM Off + Wi-Fi Direct virtual adapter `PnPCapabilities = 24`, NDIS Network Throttling, OS NCSI/IPv6/NetBIOS chatter.
- **Re-apply Now**, **Restore Defaults**, and **Reset All (App & ESP)** footer controls. Every change is snapshotted to `%LOCALAPPDATA%\WirelessSerialBridgeV6\` and restored automatically on Disable, app exit, or next launch after a crash.

---

## Main Window — Quick Actions ▾ & Live Latency Graph

<p align="center">
  <img src="images/gui_latency_graph.png" alt="Live 60-Second Latency and Jitter Graph" width="660">
</p>

- **Live Latency Graph** *(also opens by clicking the live telemetry bar)*: Real-time 60-second oscilloscope latency & forensic event monitor (`FEC`, `PC_ARQ`, `ESP_ARQ`, `DUP`, `SCAN`, `RX_FRZ`, `PM_SLP`, `OS/DISK`). A flat blue median line staying well below the dashed red **`40 ms`** line means your link has healthy margin for strict serial timeouts.
- **Live Data Rate:** Switches ESP fixed data rate in RAM on the fly without reconnecting.
- **Reconnect Wi-Fi / Unlock Wi-Fi Scan (20s):** Fast Wi-Fi recovery or temporary 20-second network scan window while Low-Latency Mode stays ON.
- **Flush Buffers / Reset ESP / Query ESP:** Clear serial/bridge queues, reboot ESP remotely (triggers fresh thermal `RF_CAL`), or print full live ESP status, free heap (`Free` / `Min` / `MaxBlock`), UART RX overrun count, and crystal drift telemetry.
- **Strict Lossless Mode (ECU Flashing):** Quick toggle mirrored with Settings → Serial Framing.
- **Live Health Alerts on the Status Bar:**
  - `RAM LOW` / `RAM CRIT`: Live ESP free-heap and heap-fragmentation alerts (`< 12 KB` / `< 8 KB` free, `< 6 KB` / `< 4 KB` largest contiguous block).
  - `RX OVR: N`: Flags ESP UART0 RX buffer/FIFO overflows (`Serial.hasOverrun()`) in Normal mode (in Strict Mode, triggers immediate `STRICT ABORT`).
