# Plain-English Guide: Protocol Terms, Wi-Fi Modes & RF Tuning

You do **not** need a networking or RF background to use this bridge — the defaults work out of the box. This guide explains every technical term used in the app and README so you know what each mechanism does and when to adjust it.

---

## 1. Quick Glossary (No-Jargon Definitions)

| Term | Plain-English Meaning | Why It Matters Here |
| :--- | :--- | :--- |
| **`N−1 FEC`** *(Forward Error Correction)* | **A 0 ms backup copy of the previous packet.** Whenever packet `#N` is sent, it carries a small backup copy of packet `#N−1` (`≤ 128 B`) inside the same datagram. | If packet `#10` gets lost in noisy Wi-Fi air, the receiver does not wait for a retry — as soon as packet `#11` arrives, it pulls `#10`'s bytes straight out of `#11`'s backup field and heals the loss in **`0 ms`**. |
| **`ARQ`** *(Automatic Repeat Request)* | **Automatic retry when a packet is still missing.** If two packets in a row are lost (or a reply is the last packet in a burst), the sender resends the missing packet after a short timer (`4–16 ms` first retry). | Recovers multi-packet drops in milliseconds instead of TCP's `200–300 ms` freeze. |
| **`P99` (`1% Worst`)** | **The 99th-percentile latency** — 99 out of 100 packets are faster than this number, and only 1 in 100 is slower. | Average latency hides spikes. A bridge with `3 ms` average and `250 ms` P99 will still break a `50 ms` ECU flasher; **`P99` and `Max`** are what actually decide stability. |
| **`SoftAP` vs. `STA`** | **`SoftAP` (Access Point):** The ESP8266 broadcasts its own Wi-Fi network (`ESP-01S_Bridge`) and your laptop joins it.<br>**`STA` (Station):** The ESP8266 joins an existing network — either your laptop's **PC Mobile Hotspot** or a shop router. | SoftAP is easiest plug-and-play. **PC Hotspot (`ESP STA`)** avoids private ~100 ms client-mode dwells on some Intel Wi-Fi cards (like AC 8260). |
| **`PHY` Mode (`11B`/`11G`/`11N`)** | The radio signaling standard used on 2.4 GHz Wi-Fi (modulation type and available speeds). | Determines how resistant each radio packet is to engine-bay EMI and wall reflections. |
| **`EDCA`** *(Enhanced Distributed Channel Access)* | Wi-Fi's traffic-priority timer rules (`AIFS`, `cwMin`, `cwMax`) that decide how long a radio waits before transmitting on a shared channel. | Tuning `AC_BE` EDCA lowers ESP airtime wait time on dedicated point-to-point links. |
| **`IRAM` MAC Hooks** | Placing tiny C++ interrupt callbacks in the ESP8266's fast internal RAM (`IRAM`) to observe the Wi-Fi hardware's real 802.11 ACK/retry results. | Lets the ESP detect a dropped packet at the radio hardware layer and retry in `4 ms` instead of guessing blindly. |
| **`LSRMST` / `RFC 2217`** | The signaling mechanism `com0com` uses to notify the bridge whenever your PC software changes baud rate, parity, data bits, stop bits, or opens/closes the port. | Makes the wireless virtual `COM#` port behave like a physical USB-FTDI cable (auto-switching from `100` to `2,000,000` baud mid-session). |
| **`TSR`** *(Transmitter Shift Register)* | The final hardware register inside the ESP8266 UART that clocks individual bits onto the `TX` wire after the software FIFO empties. | Waiting the exact remaining TSR bit-time before changing baud rate prevents corrupting the last byte of a handshake. |

---

## 2. TCP vs. UDP — Why Standard Wi-Fi Serial Bridges Freeze

When data travels over Wi-Fi, two standard transport protocols exist:
- **TCP** (used by web browsers and most generic ESP serial bridges) guarantees delivery, but when one Wi-Fi packet gets lost in noisy air, TCP waits **`200–300 ms`** before retrying — and stalls every later packet behind it until that retry finishes. Strict ECU tools and microcontroller flashers give up after `50–100 ms` and disconnect.
- **UDP** transmits datagrams immediately with zero waiting — fast, but raw UDP has no built-in retry or ordering.

**How this bridge gets the best of both:** It runs on **UDP Port 23** for immediate transmission, then adds a custom lightweight reliability layer (**Reliable UDP**):
1. **0 ms backup copy (`N−1 FEC`):** Packet `#N` carries a backup copy of `#N−1` (`≤ 128 B`). Single drops heal immediately when `#N` arrives.
2. **Millisecond retries (`ARQ` + `NACK`):** Missing packets trigger an immediate `NACK` and retransmit on a `4–16 ms` first-retry schedule (backing off up to `50–80 ms` across consecutive drops) instead of waiting `200+ ms`.
3. **Choice of failure behavior:** Normal mode heals RF fades under `350 ms` and skips dead holes after `350 ms` so live dashboards never freeze; **Strict Lossless Mode** never skips a single byte and immediately halts the bridge if an unrecoverable loss occurs during ECU/MCU flashing.

---

## 3. 2.4 GHz Wi-Fi Modes (`11B` / `11G` / `11N`) & Supported Speeds

The ESP8266 operates only on the **2.4 GHz** band, which has **3 common Wi-Fi modes**: **`802.11b` (`11B`)**, **`802.11g` (`11G`)**, and **`802.11n` (`11N`)**. *(5 GHz / 6 GHz modes such as `802.11a`, `11ac`, and `11ax` do not exist on ESP8266 hardware.)*

**Why slower fixed speeds often give lower latency than `Auto`:**
- Even at `115200` baud, a serial cable only uses **~0.1 Mbps**. A `6 Mbps` or `12 Mbps` Wi-Fi link is already **50–100× faster** than UART.
- On **`Auto`** speed, Wi-Fi tries to climb up to `54–72 Mbps` using delicate high-order modulation (`64-QAM`) that fails easily in noisy garages or near ignition coils — causing retries and sudden latency spikes.
- Locking a **fixed low-to-medium speed** uses tougher modulation (`BPSK` / `QPSK`) that succeeds on the first try.

| Wi-Fi Mode | ESP Support | Supported Data Rates in App | Modulation Family | When to Use |
| :--- | :---: | :--- | :--- | :--- |
| **`11G`** *(Default)* | SoftAP & Station | `Auto (1–54M)`, **`6M`**, `9M`, **`12M` [Rec]**, `18M`, `24M`, `36M`, `48M`, `54M` | OFDM (`BPSK` → `64-QAM`) | **`12M` is the best default** for low jitter. Drop to **`6M`** for hot/noisy/weak-signal links (`< -65 dBm`). Higher fixed speeds (`18M–54M`) are only useful at very close, clean-RF range. |
| **`11N`** | Station (`STA`) Only | `Auto (MCS0–MCS7)`, **`MCS0` (6.5M)**, **`MCS1` (13M) [Rec]**, `MCS2` (19.5M), `MCS3` (26M), `MCS4` (39M), `MCS5` (52M), `MCS6` (58.5M), `MCS7` (65M), `MCS7S` (72.2M Short-GI) | HT20 OFDM (`BPSK` → `64-QAM`) | Great when the ESP joins your **PC Mobile Hotspot** or shop router. Use **`MCS0`** (toughest) or **`MCS1`** (low jitter). |
| **`11B`** | SoftAP & Station | `Auto (1–11M)`, `1M`, `2M`, `5.5M`, **`11M` [Rec]** | DSSS / CCK | Older long-range mode (takes more airtime per packet). Only use if `11G 6M` cannot reach the distance you need. |

*(TX Power sets radio output strength: `20.5 dBm` = maximum range, `17.0 dBm` = cooler ESP chip & cleaner signal at close range, `13.0` / `10.0 dBm` = bench testing.)*

---

## 4. Wi-Fi Channels (`1, 6, 11`), `SoftAP` vs. `PC Hotspot` & Low-Latency Wi-Fi Mode

- **Wi-Fi Channels (`1`, `6`, `11`):** Think of channels as lanes on the 2.4 GHz band. Channels `1`, `6`, and `11` are the three channels that do not overlap each other. If nearby routers crowd Channel 11, switching to Channel 6 or 1 moves your link to a quieter lane.
- **ESP SoftAP vs. PC Hotspot:**
  - **ESP SoftAP:** Easiest plug-and-play (connect Windows Wi-Fi to `ESP-01S_Bridge`).
  - **PC Mobile Hotspot (`ESP STA`):** Your laptop acts as the 2.4 GHz AP (works completely offline using a temporary loopback adapter). Recommended for strict `50 ms` flashing because some laptop Wi-Fi cards (like Intel AC 8260) run a private ~100 ms dwell once a minute in client mode, but never do so in AP/Hotspot mode.
- **Low-Latency Wi-Fi Mode:** Windows periodically pauses your Wi-Fi adapter for `100–300 ms` to scan for nearby networks and run background location/power-save tasks. Turning **Low-Latency Wi-Fi: ON** temporarily pauses those background tasks for your session and restores every original Windows setting automatically on Disable, exit, or crash recovery.

---

## 5. Why Periodic `VDD` Checks Cause Wi-Fi Jitter

The ESP8266 has only one internal SAR ADC (`TOUT`), and the **Wi-Fi PHY shares that same analog front-end**. Every `ESP.getVcc()` (`readvdd33()`) call temporarily switches the RF/ADC mux away from normal radio operation for `~1–2 ms` to sample the 3.3 V supply rail.

Polling every `500 ms` risks deafening the receiver right when an incoming PC → ESP packet arrives (causing a missed 802.11 hardware ACK and a retry spike), and any `≥ 25 mV` shift rewrites the PA TX-power table mid-session. Leave **ESP Power-Rail Diagnostics** **OFF** during normal operation and enable it only when diagnosing a suspect 3.3 V regulator *(on bare modules with a floating `A0`, boot-time PA calibration still runs once at startup unless built with `-D DISABLE_ADC_VCC`)*.
