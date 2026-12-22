# Security Policy

## Trust Model & Deployment Scope

**Wireless Serial Bridge (ESP8266)** is engineered for **dedicated point-to-point bench, lab, and vehicle links** (ESP SoftAP or offline PC Mobile Hotspot).

### Important Network Security Boundaries
- **No Application-Layer Authentication:** Neither **UDP Port 23** (serial data transport) nor **TCP Port 24** (admin commands and wireless OTA firmware updates) requires an application-level token or password.
- **Wi-Fi WPA2 Isolation Is the Security Boundary:** Any host that can reach the ESP8266's IP address on the same network can inject serial traffic or flash firmware over Port 24.
  - **Always change the default SoftAP password (`12345678`)** in **Settings → ESP Wi-Fi & RF** before using the bridge in shared environments.
  - **Do not place the ESP8266 on untrusted or public Wi-Fi networks.** Use dedicated WPA2-protected **ESP SoftAP** or **PC Mobile Hotspot** links.
  - In Station (`STA`) mode, if the target AP disappears (`20 s` at boot / `25 s` at runtime), the ESP opens its **Fallback SoftAP** using the SoftAP SSID and password saved in EEPROM (not a hardcoded factory password, provided you changed the default).
- **Windows Elevation & Reversible OS Tuning:** The Windows application requests Administrator privileges via UAC to manage the signed `com0com` virtual COM driver and reversible Windows Wi-Fi latency settings. Original OS/adapter settings are snapshotted to `%LOCALAPPDATA%\WirelessSerialBridgeV6\` and restored automatically on Disable, normal exit, or next launch after an unexpected crash.

---

## Supported Versions

| Version | Supported |
| :--- | :---: |
| `7.0.x` (latest release) | Yes |
| `< 7.0.0` (historical archive releases) | No |

---

## Reporting a Vulnerability

If you discover a security issue (such as a buffer overflow in ESP8266 packet/TCP command parsing, an unsafe privilege escalation in the PowerShell tuning scripts, or a crash-recovery flaw):

1. **Please do not open a public issue with exploit details before we can patch it.**
2. Open a private security advisory via GitHub's **Security → Advisories → Report a vulnerability** tab on this repository (or contact the maintainer via GitHub profile).
3. Include steps to reproduce, affected version (`VERSION`), and any crash logs or packet captures.

We will acknowledge reports promptly and publish a fix and changelog entry once verified.
