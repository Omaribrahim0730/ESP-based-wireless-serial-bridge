# Third-Party Notices & Attributions

This project (`Wireless Serial Bridge`) is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [`LICENSE`](LICENSE).

It bundles or depends on the following third-party open-source components, each governed by its respective license:

---

## 1. com0com — Null-Modem Emulator (`drivers/com0com_v2.2.2.0/` and `drivers/com0com_v3.0.0.0/`)
- **Author:** Vyacheslav Frolov (and signed Windows driver packaging by Pete Batard / community maintainers)
- **License:** GNU General Public License v2.0 (GPL-2.0)
- **Included Versions:**
  - `drivers/com0com_v2.2.2.0/` — v2.2.2.0 (Legacy `CNCPORTS` class signed driver + `setupc.exe`)
  - `drivers/com0com_v3.0.0.0/` — v3.0.0.0 (Windows `Ports (COM & LPT)` class signed driver + `setupc.exe`)
- **Upstream Source Code:**
  - https://sourceforge.net/projects/com0com/
  - https://github.com/Rupan/com0com
  - https://github.com/pbatard/com0com

The bundled `com0com` drivers and `setupc.exe` utilities are invoked as separate external OS components / subprocesses to create virtual serial port pairs (`CNG1 <-> COMx`). Full upstream source code is available from the official repositories linked above.

---

## 2. pySerial
- **License:** BSD-3-Clause
- **Upstream:** https://github.com/pyserial/pyserial

---

## 3. Arduino Core for ESP8266 & Espressif NONOSDK (Firmware Build Dependency)
- **License:** LGPL-2.1 (Arduino Core) / Espressif MIT & SDK license
- **Upstream:** https://github.com/esp8266/Arduino
