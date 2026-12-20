# Project Bug History & Post-Mortem Registry (`BUG_HISTORY.md`)

> **Purpose of This Document:**  
> This file is the authoritative historical record of every bug, regression, and failed design pattern encountered in the Wireless Serial Bridge project (from v4.0 through v6.3).  
> **Before proposing or implementing any change**, every developer and AI agent MUST check this registry to ensure they do not re-introduce a known bad implementation or break a previously solved edge case.

---

## Quick Lookup: "If You Do X, You Will Cause Bug Y"

| Proposed Implementation / Mistake | Historical Bug ID | Why It Fails / What Breaks |
| :--- | :--- | :--- |
| Using TCP for serial data streaming | **HIST-01** | TCP `RTO_MIN` (200–300 ms) + Head-of-Line blocking causes 300–1200 ms stalls on a single Wi-Fi drop, failing 50–100 ms ECU timeouts. |
| Calling `PurgeComm(PURGE_RXCLEAR)` or `purge_comm_all()` on `CNG1` when the app connects or changes baud | **HIST-02 (A1)** | `CNG1` RX is the bridge's read buffer holding bytes **just written by the tuning app** to `COMx`. Purging `CNG1` RX deletes the app's outbound handshake! |
| Gating `_safe_serial_write()` or `tx_thread` on `DSR == True` | **HIST-03** | Many ECU apps (3-wire UART) open the COM port with `fDtrControl = DTR_CONTROL_DISABLE`. Gating on DSR causes silent 100% data loss. |
| Clearing the entire `_tx_window` on `flush_buffers()` or `on_app_connected()` | **HIST-04 (A2)** | Wipes unacknowledged `PKT_UART_SET` packets in flight, leaving the ESP at the old baud rate while the app transmits at the new baud rate. |
| Deleting unacknowledged `PKT_DATA` slots (`txWindow[i].active = false` or `del _tx_window[seq]`) without resetting `txNextSeq` | **BUG-63-01** | Creates an unrecoverable sequence hole! The receiver waits for the deleted sequence number, stalling the first response of the new session for 30 ms (`desync_gap_timeout_s`). **Always convert purged unacked slots to 0-byte payload tombstones (`len = 0`) instead of deleting the slot.** |
| Starting or advancing the 30 ms sequence hole-skipper timer while the receiver is under local backpressure (`_serial_tx_queue.full()`) | **BUG-63-02** | When the receiver intentionally refuses `seq = N` due to a full local queue, packet `N + 1` enters the reorder buffer. If the 30 ms hole-skipper runs, it skips `seq = N`, permanently corrupting the stream under backpressure! |
| Advancing `rxExpectedSeq = hdr.seq` on Gross Desync or Hole-Skip when `applyInOrderPacket()` returns `false` | **BUG-63-03** | Sends a cumulative `PKT_ACK` for `hdr.seq - 1` (wiping all skipped packets from the sender's window) while failing to apply `hdr.seq` and failing to NACK it. |
| Clearing `_rx_discard_until_seq` based solely on incoming `ack >= S_purge` when `PKT_UART_SET` was skipped or resent at a higher sequence | **BUG-63-04** | If `PKT_UART_SET(S1)` is skipped by the 30 ms hole-skipper and resent at `S2`, ESP's `ack` passes `S1` before the baud change is applied, prematurely disabling the stale-data filter. |
| Blocking ESP8266 `loop()` with long `delayMicroseconds()` at low baud rates (e.g., 300/1200 baud TSR drain) | **HIST-13** | At 300 baud, 12 bit-times is $40,000\ \mu\text{s}$ (40 ms), starving the ESP8266 Wi-Fi stack and delaying UDP ACKs past 7 ms RTO. Must be clamped to $\le 5000\ \mu\text{s}$. |
| Calling `Serial.flush()` then immediately `Serial.updateBaudRate()` without TSR settling delay | **HIST-05 (A3)** | `Serial.flush()` returns when the TX FIFO is empty, while the hardware Transmitter Shift Register (TSR) is still clocking out the final byte's stop bit. Changing `CLKDIV` mid-byte corrupts the last character. |
| Calling synchronous `ser.write()` without overlapped partial-offset tracking | **HIST-06 (A4)** | On write timeout, PySerial aborts without reporting how many bytes were already committed to the driver, causing duplicate or dropped bytes on retry. |
| Refreshing `_last_alive_time` on local serial writes or local TCP control calls | **HIST-09 (B5)** | Masks a dead Wi-Fi link whenever the PC application keeps writing polling frames, preventing the 1.0 s dead-link watchdog from triggering a reconnect. |
| Holding `_ctrl_lock` and skipping the entire `heartbeat_thread` loop | **HIST-10 (B5)** | A 3-second Wi-Fi scan on TCP Port 24 freezes 7 ms Fast-ARQ retransmissions and UDP PINGs on Port 23 for 3 seconds. |
| Setting reorder hole-skipper timeout (`desync_gap_timeout`) to `< 200 ms` (e.g. `30 ms`) | **BUG-63-10** | Real ESP8266 Wi-Fi has ~15 ms average RTT and 50–120 ms periodic blackouts. A 30 ms gap timeout skips sequence holes and permanently drops data during normal 50–120 ms blackouts! Must be $\ge 250\text{ ms}$. |
| Allowing ESP `handleUdpData()` to read `Serial` and overwrite active `txWindow` slots when all 16 slots are unacknowledged | **BUG-63-11** | During a 50–120 ms Wi-Fi blackout, reading `Serial` every 2.4 ms fills all 16 `txWindow` slots in 38 ms and overwrites `seq=1..14`, permanently losing those packets and triggering `GROSS_DESYNC_RECOVERY` on the PC! |
| Using only 4 `RX_REORDER_SLOTS` on ESP without lowest-sequence priority eviction | **BUG-63-12** | Within `TX_WINDOW_HIGH = 8`, if `seq=1` is lost and `seq=5,6,7,8` arrive before `seq=2,3,4`, the 4 slots fill up with `5..8` and drop `2..4` on the floor! |
| Using a flat 7.0 ms ARQ timer on ESP without exponential backoff | **BUG-63-13** | When average Wi-Fi delay is 15 ms, a flat 7 ms RTO causes the ESP to retransmit every packet twice before the normal 15 ms ACK arrives, flooding lwIP during 50–120 ms blackouts. |
| Marking ESP8266 UDP packets with `IP_TOS = 0xB8` (`AC_VO` WMM Voice) | **BUG-69-01** | Disassembly of `lmacInit` proved ESP8266 `AC_VO` caps `cwMax = 7` slots (63 us), causing self-collision storms on busy 2.4 GHz channels (doubling MAC ACK timeouts & tripling P99). Always use `IP_TOS = 0x00` (`AC_BE`) with tuned EDCA `lmacSetAcParam(2, 2, 3, 6, 0)` (`AIFS=2, cwMin=7, cwMax=63`) + `lmacSetRetryLimit(11)` + PHY-safe `wDevForceAck6M(true)` (while keeping `PC IP_TOS = 0xB8`). |
| Raising SoftAP `beacon_interval` from `100 ms` to `250 ms` | **BUG-69-02** | On a 50–60% busy 2.4 GHz channel, dropping 4 consecutive 250 ms beacons hits Intel 8260's ~1 s beacon-loss threshold, triggering ~150–205 ms re-association stalls and `DOT11_STATISTICS` counter resets. Always keep `100 ms` standard IEEE 802.11 beacons. |
| Passing raw `enum support_rate` values to `wifi_set_user_sup_rate(min, max)` | **BUG-69-03** | NONOSDK `enum support_rate` is non-monotonic (`11B`: `0=5M, 1=11M, 2=1M, 3=2M`; `11G`: `4=6M, 5=12M, 6=24M, 7=48M, 8=54M, 9=9M, 10=18M, 11=36M`). Calling `(RATE_11B1M, RATE_11B11M)` fails with `-1`; calling `(RATE_11G6M, RATE_11G9M)` leaks 48M and 54M into SoftAP beacons. |
| Only calling `Stop-Service lfsvc` without setting `StartType=Disabled` | **BUG-69-04** | Windows Trigger-Start automatically restarts `lfsvc` (`Manual`) minutes later, injecting background BSSID geolocation scans right through `autoconfig=no`. Temporarily disable `StartType` during Low-Latency Wi-Fi Mode and restore backed-up `StartType` on `-Disable`. |
| Advancing PC `_rx_expected_seq += 2` on Tier-1 FEC without pruning `< _rx_expected_seq` from `_rx_reorder_buf` | **BUG-69-05** | If `seq` was already cached in `_rx_reorder_buf` from an earlier out-of-order arrival, advancing `_rx_expected_seq` past `seq` leaves a zombie entry behind. 350 ms later `heartbeat_thread`'s `min()` rewinds `_rx_expected_seq` **backwards** (`-N pkts`), re-delivers duplicate serial bytes to the ECU app, and stalls incoming packets for another 350 ms. Always prune `seq_diff(k, _rx_expected_seq) < 0` in `_drain_rx_reorder_buf()` and `heartbeat_thread`, guard `skipped_count > 0`, and reset `_rx_reorder_gap_start` whenever `_rx_reorder_gap_seq != _rx_expected_seq`. |

---

## Part 1: Historical Bugs (v4.0 – v6.2, Resolved)

### HIST-01: TCP `RTO_MIN` (200–300 ms) & Head-of-Line Blocking (v4.0)
- **Symptom:** Random 300–1200 ms communication freezes on 2.4 GHz Wi-Fi; automotive ECU software (AC STAG, KitTap, Lovato) aborted with "ECU Timeout".
- **Bad Implementation:** Tunneling real-time UART traffic over a TCP socket on Port 23.
- **Root Cause:** OS and LwIP TCP stacks enforce `RTO_MIN` of 200–300 ms and block delivery of all subsequent segments until a lost segment is retransmitted.
- **How It Was Fixed:** Replaced TCP Port 23 with custom `ULL-RUDP` on UDP Port 23 featuring 8-byte headers, Tier-1 $N-1$ payload redundancy (0 ms recovery), Tier-2 `FLAG_NACK` (~2–4 ms recovery), and Tier-3 Fast-ARQ (7.0 ms initial RTO). TCP is strictly isolated to Port 24 for admin/OTA commands.

---

### HIST-02 (Bug A1): App Connect Wipes Freshly Written Handshake Bytes (v6.1)
- **Symptom:** Tuning software opened the COM port, immediately wrote a handshake frame, and timed out waiting for a reply because the bridge never transmitted the handshake to the ESP.
- **Bad Implementation:** Calling `purge_comm_all(port_handle)` (`PURGE_RXCLEAR | PURGE_TXCLEAR | PURGE_RXABORT | PURGE_TXABORT`) inside `on_app_connected()` when DSR transitioned $0 \to 1$.
- **Root Cause:** In a `com0com` null-modem pair (`COMx <-> CNG1`), bytes written by the tuning app to `COMx` TX immediately appear in `CNG1` **RX**. Because Windows delivers the in-band DSR $0 \to 1$ notification alongside or slightly after the app's first `WriteFile`, calling `PURGE_RXCLEAR` on `CNG1` destroyed the app's outbound handshake bytes sitting in `CNG1` RX!
- **How It Was Fixed:** Implemented `_purge_app_bound_data()`, which calls `purge_serial_tx()` issuing **only** `PURGE_TXABORT | PURGE_TXCLEAR` on `CNG1` (clearing only stale `ESP -> App` bytes while never touching `App -> Bridge` bytes in `CNG1` RX).

---

### HIST-03: DSR Gating Drops Writes for 3-Wire Applications (v6.1)
- **Symptom:** Applications that open the COM port without asserting DTR (`fDtrControl = DTR_CONTROL_DISABLE`) received zero bytes from the ECU.
- **Bad Implementation:** Checking `if not self.parser._prev_dsr: return` before writing to `CNG1`.
- **Root Cause:** Standard 3-wire UART (`TX`, `RX`, `GND`) does not require DTR/DSR assertion.
- **How It Was Fixed:** Introduced tri-state `self._app_open`:
  - `None` on startup (unknown — deliver all data).
  - `True` when DSR is asserted or when the app writes bytes / changes baud.
  - `False` **only** after a positive DSR $1 \to 0$ disconnect is observed (and automatically flipped back to `True` if new TX bytes or baud events arrive from `CNG1`).

---

### HIST-04 (Bug A2): Buffer Flush Wipes Unacknowledged `PKT_UART_SET` Packets (v6.1)
- **Symptom:** When an app rapidly switched baud rates and flushed buffers, the ESP remained stuck at the previous baud rate.
- **Bad Implementation:** Calling `self._tx_window.clear()` inside `flush_buffers()` and `on_app_connected()`.
- **Root Cause:** Clearing `_tx_window` deleted in-flight `PKT_UART_SET` packets before the ESP acknowledged them.
- **How It Was Fixed:** `on_app_connected()` never clears `_tx_window`, and `flush_buffers()` preserves `PKT_UART_SET` entries.

---

### HIST-05 (Bug A3): Baud-Switch TSR Truncation & Stale ESP RX FIFO Leakage (v6.1)
- **Symptom:**
  1. Final byte of a handshake before a baud switch was corrupted on the UART wire.
  2. When an app closed the port after a late ECU reply at 9600 baud and reopened at 57600 baud, the old 9600-baud bytes sitting in the ESP RX FIFO or in-flight on UDP leaked into the new 57600-baud session.
- **Bad Implementation:**
  1. Calling `Serial.flush()` followed immediately by `Serial.updateBaudRate()` in `main.cpp`.
  2. Never purging the ESP's hardware RX FIFO on baud change, or purging it out-of-sequence.
- **Root Cause:**
  1. `Serial.flush()` only waits for the UART TX FIFO to empty into the Transmitter Shift Register (TSR); the TSR still takes 10–12 bit-times to shift the final character onto the physical wire.
  2. Without an in-sequence RX purge flag on `PKT_UART_SET`, stale bytes read by the ESP before the baud switch were delivered to the new session.
- **How It Was Fixed:**
  1. Added a 12-bit-time + $50\ \mu\text{s}$ TSR settling delay (clamped to $\le 5000\ \mu\text{s}$) after `Serial.flush()` before changing the hardware baud divider.
  2. Extended `PKT_UART_SET` to 8 bytes (`UART_CFG_V2_STRUCT`) with `UART_CTL_PURGE_RX (0x01)` so the ESP purges its hardware RX FIFO in-sequence at the exact instant the baud rate changes.

---

### HIST-06 (Bug A4): Synchronous `ser.write()` Partial-Timeout Byte Duplication/Loss (v6.1)
- **Symptom:** When a tuning application paused reading from `COMx`, `ser.write()` timed out on `CNG1`, either dropping the entire chunk or duplicating partially written bytes on retry.
- **Bad Implementation:** Calling blocking PySerial `ser.write(data)` in `serial_delivery_thread`.
- **Root Cause:** PySerial's `ser.write()` raises `SerialTimeoutException` on timeout without returning the partial byte count transferred before `CancelIo`.
- **How It Was Fixed:** Implemented `write_overlapped()` in `core/win32_utils.py` using a dedicated Win32 `OVERLAPPED` event, `CancelIoEx`, and `GetOverlappedResult` to return the exact byte count `n` committed to the driver, and updated `serial_delivery_thread` to resume from `data[off:]` (`off += n`).

---

### HIST-07 (Bug B1): Two-Way Session Deadlock After ESP Reboot or >1.5s Idle (v6.1)
- **Symptom:** If the ESP8266 rebooted (e.g., vehicle cranking brownout) or timed out its UDP session after 1.5s, packets from the PC were silently ignored by the ESP while the PC waited for a full dead-link timeout.
- **Bad Implementation:** In `main.cpp:handleUdpData()`, silently `continue`ing when `!udpSessionActive && hdr.pkt_type != PKT_SYN`.
- **How It Was Fixed:** ESP emits a rate-limited (1 per 20 ms) `PKT_RST (0x09)` whenever a non-SYN packet arrives while `udpSessionActive == false`. Upon receiving `PKT_RST`, the PC `rx_thread` immediately sets `self._session_down.set()` to trigger a fast `PKT_SYN` re-handshake.

---

### HIST-08 (Bug B2 & B6): Missing Bidirectional Backpressure Overflows Buffers (v6.1)
- **Symptom:** Bulk writes (e.g., 64 KB ECU map flash at 9600 baud) overflowed the ESP's 2048-byte `uartTxRing` or the PC's 1024-item `_serial_tx_queue`, silently dropping ACKed bytes.
- **Bad Implementation:** Accepting and ACKing in-order `PKT_DATA` packets unconditionally even when the destination ring/queue was full.
- **How It Was Fixed:**
  - **ESP side:** `applyInOrderPacket()` checks `uartTxSpace() >= len` (and `uartTxCount == 0` for `PKT_UART_SET`). If full, it returns `false` without advancing `rxExpectedSeq`.
  - **PC TX side:** `tx_thread` pauses reading `CNG1` when `len(_tx_window) >= TX_WINDOW_HIGH (24)`, allowing `com0com` to naturally block the app's `WriteFile`.
  - **PC RX side:** `rx_thread` refuses in-order packets without advancing `_rx_expected_seq` when `_serial_tx_queue.full()` and `_app_open is not False`.

---

### HIST-09 (Bug B4 & B5): Unbounded 7 ms Retransmission Storm & Masked Dead-Link Timer (v6.1)
- **Symptom:** During Wi-Fi interference, the PC retransmitted all unacked packets every 7 ms forever without backoff, saturating the Wi-Fi driver queue; meanwhile, local serial writes refreshed `_last_alive_time`, preventing reconnects.
- **How It Was Fixed:**
  - Added exponential backoff `compute_arq_rto(retries)` (7, 7, 7, 14, 28, 56, 100 ms).
  - Removed `_last_alive_time` updates from local serial/control paths so only actual incoming ESP UDP packets (or active `_ctrl_lock` exclusion) keep the session alive.
  - Decoupled `_ctrl_lock` in `heartbeat_thread` so Fast-ARQ and PINGs continue running during TCP Port 24 operations.

---

### HIST-10 (Bug B7 & B8): ESP PING Buffer Overflow & Unfiltered Foreign UDP Sources (v6.1)
- **Symptom:** Oversized `PKT_PING` frames could overflow `udpTxPacketBuf` on ESP; stray UDP packets from other IPs on Port 23 could corrupt PC sequence tracking.
- **How It Was Fixed:** Clamped `PKT_PING` echo length to 16 bytes and `sendUdpRawHeader` to `sizeof(udpTxPacketBuf)`, and filtered incoming PC UDP datagrams by `addr[0] == self._target_addr[0]`.

---

### HIST-11: Reorder Buffer Leak Across COM Port Sessions & Unclamped Low-Baud TSR Delay (v6.2)
- **Symptom:**
  1. Out-of-order packets sitting in `_rx_reorder_buf` from a closed session were not cleared by `_purge_app_bound_data()`, allowing them to drain into a newly opened session.
  2. Switching from 300 baud to 115200 baud stalled the ESP main loop for $40\text{ ms}$ inside `delayMicroseconds(tsrDrainDelayUs)`.
- **How It Was Fixed:**
  1. Added `self._rx_reorder_buf.clear()` and `self._rx_reorder_gap_start = 0.0` inside `_purge_app_bound_data()` under `_udp_lock`.
  2. Clamped `tsrDrainDelayUs` in `main.cpp:applySerialConfig()` to `5000UL` ($5\text{ ms}$).

---

### HIST-12: `build.bat` Unescaped Parentheses Syntax Crash (v6.3)
- **Symptom:** Running `./build.bat` crashed immediately with `... was unexpected at this time.`.
- **Bad Implementation:** Using round parentheses `(%PIO_CMD%)` and `(pio)` inside `echo` statements nested within `if (...) else (...)` blocks in a Windows batch file.
- **How It Was Fixed:** Replaced parentheses in `echo` messages with square brackets `[%PIO_CMD%]` and `[pio]`.

---

## Part 2: Bugs Discovered & Resolved in v6.3 – v6.4 Audits

### BUG-63-01 [HIGH — Logical]: `purgeUartRxPath()` & `flush_buffers()` Delete Unacked Sequence Numbers From `txWindow`, Creating a 30 ms Stall on the Next Session
- **Locations:**
  - [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L752-L754) (`purgeUartRxPath()`)
  - [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L376-L379) (`flush_buffers()`)
- **Symptom:**
  In Scenario 1 (app opens COM, probes at 9600 baud, closes, reopens at 57600 baud, sends handshake with 100 ms timeout), if an ESP->PC packet (`seq = 5`) from the 9600-baud session was lost in flight right before `PKT_UART_SET(PURGE_RX)` arrived at the ESP:
  1. `purgeUartRxPath()` sets `txWindow[slot_for_5].active = false`, deleting `seq = 5` from the ESP's retransmission window, **while `txNextSeq` stays at `6`**.
  2. When the ECU replies at 57600 baud, the ESP sends the new reply as **`seq = 6`** (with `prev_len = 0` because `lastSentDataValid = false`).
  3. The PC receives `seq = 6` while expecting `seq = 5` (`diff = 1, prev_len = 0`), puts `seq = 6` in `_rx_reorder_buf`, and sends `FLAG_NACK` for `seq = 5`.
  4. Because the ESP deleted `seq = 5` from `txWindow`, it can **never** retransmit `seq = 5`!
  5. The PC holds the new session's first response (`seq = 6`) hostage in `_rx_reorder_buf` for **30 ms** (`desync_gap_timeout_s`) waiting for a deleted packet!
  Same bug happens in reverse when `flush_buffers()` deletes `PKT_DATA` entries from `self._tx_window` on the PC without converting them to 0-byte tombstones.
- **Required Fix (Zero-Byte Tombstone Invariant):**
  Never delete an unacknowledged sequence number while keeping the session alive! When purging `txWindow` (in `purgeUartRxPath()` on ESP and `flush_buffers()` on PC), **keep the slot active (`active = true`) but set its payload to 0 bytes (`len = 0, prev_len = 0` / `payload = b"", prev_data = b""`)**. That way, any NACK or Fast-ARQ retransmission immediately delivers the empty sequence number in 0 ms, advancing `expected_seq` seamlessly with zero stale bytes and zero 30 ms gap stalls.

---

### BUG-63-02 [HIGH — Logical]: Local Queue-Full Backpressure Triggers 30 ms Hole-Skipper and Drops Real Data
- **Locations:**
  - [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L1312-L1361) (`rx_thread`) & [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L1477-L1509) (`heartbeat_thread`)
  - [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1101-L1225) (`handleUdpData`)
- **Symptom:**
  1. On the PC, when `_serial_tx_queue.full()` is true, `rx_thread` refuses `diff == 0` (`seq = 10`) without advancing `_rx_expected_seq`.
  2. Immediately afterward, `seq = 11` (`diff == 1`, `prev_len == 0` or `diff >= 2`) arrives from the ESP. It falls into the `else` branch (line 1355), stores `seq = 11` in `_rx_reorder_buf[11]`, sends `FLAG_NACK`, and **starts `_rx_reorder_gap_start = now_perf`**!
  3. If the app remains paused for 30 ms, `heartbeat_thread` sees `gap_age >= 30ms` and **skips `seq = 10`**, advancing `_rx_expected_seq = 11` and permanently dropping `seq = 10` even though `seq = 10` was never lost on Wi-Fi — it was intentionally held back by backpressure!
  4. On the ESP, similarly, if `rxReorderBuf` has an out-of-order packet and `uartTxSpace()` is full (or `uartTxCount > 0` blocking a `PKT_UART_SET`), the 30 ms gap timer skips `rxExpectedSeq`.
- **Required Fix:**
  - On the PC: when `_serial_tx_queue.full()` and `_app_open is not False`, do **not** store out-of-order packets into `_rx_reorder_buf`, do **not** send `FLAG_NACK`, and pause/reset `_rx_reorder_gap_start = 0.0` while the queue is full.
  - On the ESP: when `uartTxSpace() < curLen` or `uartTxCount > 0` blocks in-order application, do not advance the 30 ms gap-skip timer to skip a packet that cannot be applied due to local backpressure.

---

### BUG-63-03 [HIGH — Logical]: ESP Gross-Desync (`d > 40`) and 30 ms Gap-Skip Send False Cumulative ACK When `applyInOrderPacket()` Returns `false`
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1155-L1167) and [`main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1201-L1210)
- **Symptom:**
  In `handleUdpData()`, when `d > 40`:
  ```cpp
  rxExpectedSeq = hdr.seq;
  if (applyInOrderPacket(hdr.pkt_type, curData, curLen)) {
    rxExpectedSeq++;
    drainRxReorderBuffer();
  }
  sendUdpRawHeader(PKT_ACK, 0, currentAckSeq(), FLAG_NONE);
  ```
  If `applyInOrderPacket()` returns `false` (because `uartTxSpace() < curLen` or `hdr.pkt_type == PKT_UART_SET` while `uartTxCount > 0`), `rxExpectedSeq` is still jumped to `hdr.seq`, all reorder slots are wiped, and the ESP sends a cumulative `PKT_ACK` for `hdr.seq - 1`! This causes the PC to purge `1 .. hdr.seq - 1` from `_tx_window` as "delivered" even though the ESP was full and dropped everything!
- **Required Fix:**
  Never jump `rxExpectedSeq = hdr.seq` on `d > 40` unless `applyInOrderPacket(hdr.pkt_type, curData, curLen)` can actually succeed (`uartTxSpace() >= curLen` for `PKT_DATA`, or `uartTxCount == 0` for `PKT_UART_SET`). Similarly, in the 30 ms reorder gap skipper, only advance `rxExpectedSeq` to `rxReorderBuf[minIdx].seq` if the slot can actually be applied.

---

### BUG-63-04 [HIGH — Logical]: `_rx_discard_until_seq` Prematurely Cleared or Outdated When `PKT_UART_SET` Is Resent by Safety Net
- **Location:** [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L844-L858), [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L1298-L1306), and [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L1458-L1473)
- **Symptom:**
  1. `apply_uart_config()` sends `PKT_UART_SET(purge=True)` at `seq = S1`, setting `_rx_discard_until_seq = S1`.
  2. Suppose `PKT_UART_SET(S1)` is skipped by the ESP's 30 ms gap skipper (so the ESP advances its cumulative `ack >= S1` without ever executing `S1`!).
  3. Now an ESP `PKT_DATA` packet (sampled at the **old** baud rate!) arrives at the PC with `ack >= S1`.
  4. In `rx_thread` (lines 1299–1302), the PC sees `seq_diff(ack, self._rx_discard_until_seq) >= 0`, assumes the ESP has applied the purge, clears `self._rx_discard_until_seq = None`, and **delivers the old-baud data to the app**, even though `self._uart_pending` is still unconfirmed (`PKT_UART_ACK` has not arrived) and the safety net is about to resend `PKT_UART_SET` at `seq = S2`!
- **Required Fix:**
  - While `self._uart_pending` is active and originated from a purge (`purge_pending = True`), if the safety net resends `PKT_UART_SET` at `S2` because `PKT_UART_ACK` was never received, and if `_rx_discard_until_seq` was active, stale data must remain suppressed until either `PKT_UART_ACK` is received or `ack >= S_latest_purge`. Even simpler: if `PKT_UART_ACK` has not been received for the initial `PKT_UART_SET(purge=True)`, the resend should preserve the purge horizon if the original `UART_SET` was never confirmed.

---

### BUG-63-05 [HIGH — Logical]: Whitelist Framing Policy Updates in GUI Are Ignored When Already in `'whitelist'` Mode
- **Location:** [`core/com0com_parser.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/core/com0com_parser.py#L97-L103) (`InBandParser.update_policy`)
- **Symptom:**
  In `InBandParser.update_policy()`:
  ```python
  elif self.com_setting_policy == 'whitelist' and prev_policy != 'whitelist':
  ```
  1. If the bridge is already running in `'whitelist'` mode (which is the default!) and the user changes `Default Baud`, `Min/Max Baud`, or unchecks an allowed `Parity`/`StopBits`/`Bytesize` in Settings, `prev_policy != 'whitelist'` is `False`! The changes never update `current_settings` or push `PKT_UART_SET` to the ESP.
  2. Even when switching from `'force'` to `'whitelist'`, `update_policy()` only checks `default_baud` and never checks whether `current_settings['parity']`, `'bytesize'`, `'stopbits'`, or `'baudrate'` violate the newly configured whitelist!
- **Required Fix:**
  In `update_policy()`, whenever `self.com_setting_policy == 'whitelist'`, validate `current_settings` against the updated `whitelist_settings` (`baud_range`, `default_baud`, `parity`, `bytesize`, `stopbits`). If any active setting is outside the allowed whitelist (or if `default_baud` changed before any app baud event was received), clamp/update `current_settings` to a valid whitelisted value and record the changed fields in `changed` so `apply_uart_config` syncs them to the ESP immediately.

---

### BUG-63-06 [MEDIUM — GUI/Logic]: Settings Window Edits to Baud/Framing Entries & Dropdowns Never Sync to Live Engine
- **Location:** [`gui/settings_window.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/gui/settings_window.py#L85-L92) and [`gui/settings_window.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/gui/settings_window.py#L218-L273)
- **Symptom:**
  1. `force_baud_entry`, `baud_min_entry`, `baud_max_entry`, `whitelist_default_baud_entry`, and the `parity_menu`, `bytesize_menu`, `stopbits_menu` comboboxes have **no event bindings** to `_sync_live_engine_settings()`, and `SettingsWindow.close()` simply calls `self.win.withdraw()` without syncing settings!
  2. Furthermore, `update_view()` unnecessarily calls `entry.delete(0, tk.END); entry.insert(0, val)` on `Entry` widgets that already use `textvariable=...`, which clobbers in-progress typing whenever a user clicks a checkbox.
- **Required Fix:**
  1. Remove the redundant `delete`/`insert` calls in `update_view()` on `Entry` widgets already bound to `StringVar`s (only set default if empty on `close()`).
  2. Bind `<<ComboboxSelected>>` on the framing comboboxes and `<Return>` / `<FocusOut>` on the baud `Entry` widgets (plus call `self.app._sync_live_engine_settings()` inside `SettingsWindow.close()`) so every setting change is reliably applied to the running engine.

---

### BUG-63-07 [MEDIUM — Concurrency/Protocol]: `flush_com_fifo()` Races on Serial Handle and Aborts Active TCP Port 24 Commands
- **Location:** [`main_gui.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/main_gui.py#L1023-L1054) and [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1608-L1626)
- **Symptom:**
  1. `flush_com_fifo()` calls `purge_comm_all`, `reset_input_buffer`, and `reset_output_buffer` without `engine._serial_lock`, then calls `engine.flush_buffers()` (which already calls `purge_comm_all`), and then opens a raw `send_esp_control_command(target_host, "FLUSH")` bypassing `engine.send_control_command()` (`_ctrl_lock`). Because the ESP8266 TCP server only supports one client at a time (`main.cpp:1689`), opening a second TCP connection kills any active `QUERY` or `SCAN_WIFI` command!
  2. On the ESP, the `FLUSH` command calls `purgeUartRxPath()`, which wiped `txWindow[i].active = false` without zero-byte tombstones, creating a sequence gap on the PC.
- **Required Fix:**
  1. In `main_gui.py:flush_com_fifo()`, delegate local buffer flushing to `self.engine.flush_buffers()` and route the TCP `FLUSH` command through `self.engine.send_control_command("FLUSH")` when the engine is active so `_ctrl_lock` serializes TCP Port 24 access.
  2. In `bridge_engine.py:flush_buffers()`, acquire `self._serial_lock` around `purge_comm_all(ser)`.

---

### BUG-63-08 [LOW — Config]: `wifi_tuning_mode.ps1` Standalone Default Path Points to `WirelessSerialBridgeV5` Instead of `V6`
- **Location:** [`wifi_tuning_mode.ps1`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/wifi_tuning_mode.ps1#L48)
- **Symptom:** Running `.\wifi_tuning_mode.ps1 -Status` or `-Disable` from a terminal without `-BackupFile` looks in `%LOCALAPPDATA%\WirelessSerialBridgeV5` while `main_gui.py` stores the backup in `%LOCALAPPDATA%\WirelessSerialBridgeV6`.
- **Required Fix:** Update the default directory in `wifi_tuning_mode.ps1` to `WirelessSerialBridgeV6`.

---

### BUG-63-09 [LOW — Resource Leak]: Unmatched `enable_high_resolution_timer()` (`timeBeginPeriod(1)`) in `heartbeat_thread`
- **Location:** [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L1383)
- **Symptom:** `run_bridge()` already calls `enable_high_resolution_timer()` on start and `disable_high_resolution_timer()` in `finally:`. Calling `enable_high_resolution_timer()` again at the start of `heartbeat_thread()` without a matching `disable_high_resolution_timer()` leaks Windows kernel timer period reference counts across every UDP session reconnect.
- **Required Fix:** Pair `enable_high_resolution_timer()` with `try ... finally: disable_high_resolution_timer()` or manage it exclusively in `run_bridge()`.

---

### BUG-63-10 [CRITICAL — Data Loss]: 30 ms Reorder Hole-Skipper Drops Data During 50–120 ms Wi-Fi Blackouts (Violates `< 200 ms` Zero-Drop Requirement)
- **Location:** [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L160) (`self.desync_gap_timeout_s = 0.030`) and [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1191) (`(nowMs - rxReorderGapStartMs) >= 30`)
- **Symptom:**
  Real-world ESP8266 Wi-Fi has a ~15 ms average delay and 1-in-1,000 packet Wi-Fi blackouts lasting 50–120 ms, and the bridge is required not to drop any data if the delay/blackout is `< 200 ms`. Because both PC and ESP skip sequence holes after just **30 ms**, any out-of-order packet arriving before or during a 50–120 ms blackout causes the receiver to skip the missing sequence numbers at 30 ms and permanently drop the data.
- **Required Fix:**
  Increase the reorder gap skip timeout on both PC (`self.desync_gap_timeout_s`) and ESP (`rxReorderGapStartMs` threshold) to **`250 ms` (`0.250 s` / `250 ms`)** so that any Wi-Fi blackout or delay `< 200 ms` is 100% recovered via Fast-ARQ without ever skipping a sequence hole.

---

### BUG-63-11 [CRITICAL — Data Loss / Slot Bloat]: ESP `txWindow` (16 Slots) Bloats and Overwrites Unacknowledged Packets After 38 ms of Wi-Fi Blackout
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L868-L882) (`allocateTxSlot`) and [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1241-L1274) (`handleUdpData`)
- **Symptom:**
  1. During a 50–120 ms Wi-Fi blackout while the ECU is streaming, `handleUdpData()` continues reading `Serial` every `2.4 ms` and allocating a new `TxSlot` even when all `16` slots in `txWindow` are already active (unacknowledged).
  2. After `16 * 2.4 ms = 38.4 ms` of blackout, all 16 `txWindow` slots are full. On packet 17 (`t = 40.8 ms`), `allocateTxSlot()` **evicts and overwrites `seq = 1`** (and then `seq = 2..14`).
  3. Furthermore, when the blackout ends and `seq = 19` arrives at the PC while the PC still expects `seq = 1`, `diff = 18 > GROSS_DESYNC_DIFF (16)` triggers `GROSS_DESYNC_RECOVERY` on the PC, wiping the reorder buffer and dropping 60% of the stream!
- **Required Fix:**
  1. **Never overwrite active unacknowledged `txWindow` slots:** In `handleUdpData()`, before reading `Serial` to create a new packet, check if `txWindow` has a free slot (after expiring any slot older than `TX_EXPIRE_TIMEOUT_MS = 1000 ms`). If all 16 slots are active, leave incoming bytes buffered inside `Serial`'s 1,024-byte hardware/RAM RX ring buffer until an ACK frees a `txWindow` slot.
  2. **Adaptive Coalescing under unacked load:** When `activeTxWindowCount >= 4` (Wi-Fi RTT is ~15 ms or in a 50–120 ms blackout), coalesce up to `MAX_UDP_PAYLOAD (256 B)` or `12 ms` per slot so `16` slots + `1,024 B` `Serial` buffer span over `250+ ms` and `5,120 bytes` without exhausting `txWindow`.
  3. **Align `GROSS_DESYNC_DIFF` with `TX_WINDOW_MAX`:** Increase `GROSS_DESYNC_DIFF` in `core/protocol.py` from `16` to `40` (matching the ESP's `d > 40` and exceeding `TX_WINDOW_MAX = 32`).

---

### BUG-63-12 [HIGH — Stuck / Data Loss]: ESP `RX_REORDER_SLOTS = 4` Drops Out-of-Order Packets Within `TX_WINDOW_HIGH = 8`
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L71) and [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L973-L1000) (`storeInReorderBuffer`)
- **Symptom:**
  The PC sends up to `TX_WINDOW_HIGH = 8` packets in flight, and `main.cpp:1148` accepts out-of-order packets with `d <= 8`. However, `RX_REORDER_SLOTS` is only `4`, and `storeInReorderBuffer()` simply drops any arriving packet when all 4 slots are active. If `seq = 1` is lost and `seq = 5, 6, 7, 8` arrive before `seq = 2, 3, 4`, slots 0..3 fill with `5..8` and **`seq = 2, 3, 4` are dropped on the floor**, stalling `rxExpectedSeq` at `2` when `seq = 1` arrives!
- **Required Fix:**
  1. Increase `RX_REORDER_SLOTS` from `4` to `8` (matching `d <= 8` and `TX_WINDOW_HIGH = 8`).
  2. In `storeInReorderBuffer()`, if all slots are active, find the slot with the highest sequence number (`maxIdx`); if the incoming packet has a lower sequence number (`seqDiff(seq, rxReorderBuf[maxIdx].seq) < 0`), evict `maxIdx` so packets closest to `rxExpectedSeq` are always preserved.
  3. For `8 < d <= 40` (`main.cpp:1153`), send a rate-limited `PKT_ACK` with `FLAG_NACK` so the PC immediately knows `rxExpectedSeq` is still missing after a burst drop.

---

### BUG-63-13 [HIGH — Congestion / Protocol]: ESP Fast-ARQ Lacks Exponential Backoff and Floods Retransmissions Under 15 ms Delay
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L817) and [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1289-L1301)
- **Symptom:**
  Unlike the PC (`compute_arq_rto` with exponential backoff `7, 7, 7, 14, 28, 56, 100 ms`), the ESP uses a flat `FAST_ARQ_RTO_US = 7000` (7 ms) for all retries and retransmits all 16 active `txWindow` slots in a single `loop()` pass, while `(slot.retries & 0x07)` wraps `8 -> 0` and `uint8_t retries` wraps `255 -> 0`. Under a normal 15 ms Wi-Fi delay or a 50–120 ms blackout, the ESP floods lwIP with duplicate packets every 7 ms.
- **Required Fix:**
  Use matching exponential backoff (`computeEspArqRtoUs(retries)`: `7, 7, 7, 14, 28 ms`) on the ESP, saturate `slot.retries` at `255` (and clamp the 3-bit header flag to `std::min((int)slot.retries, 7)` on both ESP and PC), and retransmit due slots in ascending sequence order (oldest unacknowledged first).

---

### BUG-63-14 [CRITICAL — Stuck / Deadlock]: ESP `rxReorderBuf` Stalls When an Out-of-Order Packet (`PKT_UART_SET` or Large `PKT_DATA`) Is Deferred by `uartTxRing` Backpressure
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1095-L1118) (`handleUdpData`)
- **Symptom:**
  1. If `seq=1` (`PKT_DATA` > 128 B at 9600 baud) is delayed on Wi-Fi while `seq=2` (`PKT_UART_SET` to 57600 baud) and `seq=3` (`PKT_DATA` at 57600 baud) arrive first and are stored in `rxReorderBuf`, when `seq=1` finally arrives it puts 128 B into hardware FIFO and the remaining bytes into `uartTxRing` (`uartTxCount > 0`), advancing `rxExpectedSeq` to `2`.
  2. `drainRxReorderBuffer()` immediately sees `seq=2` (`PKT_UART_SET`) at `d == 0`, which rightly returns `false` while `uartTxCount > 0`.
  3. However, `handleUdpData()` then (a) checked `hasActiveReorderSlots()` instead of `hasMissingSequenceGap()` and emitted a spurious `FLAG_NACK` for `seq=2` even though `seq=2` was already in `rxReorderBuf`, and (b) **never called `drainRxReorderBuffer()` after `serviceUartTxRing()` drained `uartTxRing` (`uartTxCount == 0`)**, leaving `seq=2` and `seq=3` stuck in `rxReorderBuf` until another UDP packet arrived!
- **Required Fix:**
  1. Add `hasMissingSequenceGap()` (true only when `hasActiveReorderSlots()` is true and no active slot has `seq == rxExpectedSeq`).
  2. Call `drainRxReorderBuffer()` immediately after `serviceUartTxRing()` at the top of `handleUdpData()`, and emit `PKT_UART_ACK` / `FLAG_NACK` / arm `ackPending` whenever `rxExpectedSeq` advances.

---

### BUG-63-15 [HIGH — Session Recovery]: First `PKT_RST` at Boot (`millis() < 20 ms`) Suppressed by `static unsigned long lastRstMs = 0`
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L778-L785) (`sendRstTo`)
- **Symptom:**
  `sendRstTo()`, backpressure `PKT_ACK`, and wide `FLAG_NACK` used function-local `static unsigned long last...Ms = 0` rate-limiters without a sentinel boolean. Within the first `20 ms` after ESP boot (`millis() < 20`), `nowMs - 0 < 20` evaluated to `true` and suppressed the first `PKT_RST`.
- **Required Fix:**
  Track explicit `hasSentRst`, `hasSentBpAck`, and `hasSentWideNack` booleans at file scope and reset them in `resetUdpSessionState()`.

---

### BUG-63-16 [MEDIUM — Ordering / Recovery]: `InBandParser` Executes Non-Data Events (`DSR` Drop) Before Flushing Preceding Data, and `DESYNC_GAP_SKIP` Lacks Domino `FLAG_NACK`
- **Location:** [`core/com0com_parser.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/core/com0com_parser.py#L185-L195), [`bridge_engine.py`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/bridge_engine.py#L1486-L1520), and [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp#L1343-L1348)
- **Symptom:**
  1. When a serial read chunk contained `b'FINAL_GOODBYE\xff\x03\x00'` (data immediately followed by DSR drop), `InBandParser.parse_and_forward()` called `self._handle_event()` (`on_app_disconnected()`) before flushing `net_payload` (`b'FINAL_GOODBYE'`).
  2. When a sequence hole exceeded the 250 ms `desync_gap_timeout` while multiple non-contiguous holes existed in the reorder buffer (e.g., `seq=1` and `seq=3` missing, `seq=2` and `seq=4` buffered), skipping `seq=1` and draining `seq=2` sent `FLAG_NONE` instead of `FLAG_NACK` for the remaining gap (`seq=3`), and on PC did not check `_serial_tx_queue.full()` before draining.
- **Required Fix:**
  1. In `InBandParser.parse_and_forward()`, flush `net_payload` before `self._handle_event()` whenever `self.event_type in self.NON_DATA_EVENTS`.
  2. In `bridge_engine.py` and `esp_firmware/src/main.cpp`, check queue capacity before skipping a gap and emit `FLAG_NACK` whenever a sequence gap still remains after draining.

---

## Part 3: Bugs Discovered & Resolved in v6.5.0 Architectural Review

### BUG-65-01 [CRITICAL — Data Loss]: Bulk Serial Writes Bypass `TX_WINDOW_HIGH` and Silently Evict Unacknowledged `_tx_window` Packets
- **Symptom:** Writing a 4 KB ECU calibration block while ESP `uartTxRing` was backpressuring caused `tx_thread` to read all 4,096 bytes in one `ser.read()` and push 16 packets at once, exceeding `TX_WINDOW_MAX (32)` and hitting `del self._tx_window[oldest_k]` — permanently deleting unacknowledged packets.
- **How It Was Fixed:** Removed `del self._tx_window[oldest_k]` in `bridge_engine.py:_queue_and_send_sequenced()`, capped `tx_thread` serial reads to `MAX_UDP_PAYLOAD (256 B)` per loop iteration, and aligned `TX_WINDOW_HIGH = 8` in `core/protocol.py` with ESP `RX_REORDER_SLOTS = 8`.

### BUG-65-02 [CRITICAL — Concurrency / Stream Ordering]: Unsynchronized `_rx_expected_seq` & `_deliver_rx_bytes` Across `rx_thread`, `heartbeat_thread`, and `_purge_app_bound_data`
- **Symptom:** Computing `diff` outside `_udp_lock` and calling `_deliver_rx_bytes()` after releasing `_udp_lock` allowed (1) `heartbeat_thread`'s 250 ms gap-skipper and `rx_thread` to double-advance `_rx_expected_seq` or enqueue chunks in inverted order, and (2) pre-purge chunks to be stamped with a post-purge `_write_gen`.
- **How It Was Fixed:** Moved `diff` computation, stale filtering, `_rx_expected_seq` updates, reorder draining, and `_deliver_rx_bytes()` inside a single atomic `with self._udp_lock:` critical section in both `rx_thread` and `heartbeat_thread`.

### BUG-65-03 [HIGH — Dangerous OTA Behavior]: Unconditional `eraseEEPROM()` on Every OTA Flash & Legacy `v5` Firmware Path Fallback
- **Symptom:** Every OTA update wiped user Station Wi-Fi credentials, static IP, and RF settings back to SoftAP defaults, and `get_embedded_firmware_path()` fell back to an external `esp_serial_bridge_v5` binary path.
- **How It Was Fixed:** Removed the external `v5` fallback, deduplicated `get_embedded_firmware_path()`, and updated `OTA_START <size> [WIPE]` in `main.cpp` and `esp_control.py` to preserve EEPROM settings by default while offering an explicit optional factory-reset checkbox in the GUI.

### BUG-65-04 [HIGH — Real-Time Freeze]: Synchronous `SCAN_WIFI` Blocks ESP8266 `loop()` for ~2.2 Seconds
- **Symptom:** Calling `WiFi.scanNetworks(false, true)` froze `loop()` for >2 seconds during active UDP sessions, overflowing UART RX buffers and expiring `txWindow` slots.
- **How It Was Fixed:** Converted `SCAN_WIFI` in `main.cpp` to non-blocking asynchronous `WiFi.scanNetworks(true, true)` polled in `handleControlClient()` while `handleUdpData()` continues running every loop tick, and converted expired `txWindow` slots into 0-byte tombstones unless all 16 slots are saturated with new UART RX bytes waiting.

### BUG-65-05 [MEDIUM — Network / Control]: Broken Station Static IP Gateway (`0.0.0.0`), 128-Byte Control Line Wrap-Around, & Non-English `netsh` Scraping
- **Symptom:** `SET_STA_CFG` left `sta_gateway = 0.0.0.0` and accepted malformed IPs; `CTRL_LINE_BUF_SIZE = 128` wrapped `ctrlBufIndex = 0` on max-length WPA2 credentials; `wifi_tuning_mode.ps1` never restored `powercfg` PCIe ASPM indices on `-Disable`; and `esp_control.py` / `wifi_tuning_mode.ps1` scraped English-only `netsh` strings.
- **How It Was Fixed:** Added strict IPv4 parsing and automatic `.1` gateway derivation (or `IP/GW` syntax) with `0.0.0.0` STA DNS (preserving SoftAP's `0.0.0.0` gateway + `127.0.0.1` DNS isolation), raised `CTRL_LINE_BUF_SIZE` to `256` with `ERR LINE_TOO_LONG` overflow handling, backed up and restored AC/DC `powercfg` ASPM indices in `wifi_tuning_mode.ps1`, and switched subnet broadcast discovery to locale-independent PowerShell `Get-NetIPAddress` CIDR parsing.

---

### BUG-65-06 [HIGH — RF Thermal Drift / Ineffective Calibration Hook]: Pre-Restart `system_phy_set_powerup_option(3)` Wiped on Reboot & Raw `1/1024 V` VCC Scaling Offset
- **Location:** [`esp_firmware/src/main.cpp`](file:///w:/gas%20tuning%20project/bridge%20software%20devolopment/exe%20file%20-%20v6%20UDP/esp_firmware/src/main.cpp) (`RF_PRE_INIT()`, `sampleVccRail()`, and delayed restart handler)
- **Symptom:**
  1. Calling `system_phy_set_powerup_option(3)` in `loop()` immediately before `ESP.restart()` wrote only to volatile SDK `.bss` RAM (`phy_set_powerup_option`). On reboot, `ESP.restart()` (`system_restart()`) wiped RAM, leaving Arduino core 3.1.2's `phy_init_data[114] = 1` active so the ESP reloaded cached flash `RF_CAL` data from sector `0xFC000` instead of performing a fresh full RF calibration.
  2. High-temperature 26 MHz crystal frequency-offset tracking (`system_phy_freq_trace_enable`) and live `VDD3P3` RF PA gain compensation (`system_phy_set_tpw_via_vdd33`) were not enabled, allowing PA/crystal drift after prolonged heat buildup.
  3. `ESP.getVcc()` returns `1/1024 V` units (~2.4% higher than millivolts).
- **Required Fix:**
  1. Define `RF_MODE(RF_CAL);` and `RF_PRE_INIT()` at global scope in `esp_firmware/src/main.cpp` (invoked by `core_esp8266_phy.cpp:user_rf_pre_init()` on every cold boot and `ESP.restart()`) calling `system_phy_set_powerup_option(3);` and `system_phy_freq_trace_enable(true);`.
  2. Remove the ineffective pre-restart `system_phy_set_powerup_option(3);` call before `ESP.restart()`.
  3. In `sampleVccRail()`, convert raw `1/1024 V` `ESP.getVcc()` values to millivolts via `((uint32_t)raw * 1000UL + 512UL) >> 10` and pass the raw `1/1024 V` reading to `system_phy_set_tpw_via_vdd33(raw)` so RF PA TX power tables track live rail voltage.





