# Contributing to Wireless Serial Bridge (ESP8266)

Contributions, bug reports, hardware test reports (especially on non-ESP-01S boards and diverse Windows Wi-Fi NICs), and PRs are welcome!

---

## Before You Change Code

1. Read **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** (especially **Section 5: Hard Architectural Invariants**).
2. Check **[docs/BUG_HISTORY.md](docs/BUG_HISTORY.md)** so your change does not re-introduce a solved timing, backpressure, or RF regression.
3. Log every code, firmware, script, or config change in **[docs/CHANGELOG.txt](docs/CHANGELOG.txt)** (newest entry at the top).

---

## Local Development & Verification

### Prerequisites
- Windows 10/11 (64-bit) — run PowerShell as **Administrator** when testing `com0com` or Wi-Fi tuning scripts.
- Python 3.10+ (`pip install -r requirements.txt`)
- [PlatformIO CLI](https://platformio.org/) (uses pinned `espressif8266@4.2.1` in `esp_firmware/platformio.ini`)
- MinGW-W64 `g++` (compiles the real `esp_firmware/src/main.cpp` into a native DLL for deterministic host unit testing)

### Running All 4 Pre-Ship Verification Gates
Every pull request must pass all 4 gates cleanly:

```powershell
python tools/verify_release.py --sync-fw
```

This runs:
1. Python syntax & AST static checks across `bridge/`, `tools/`, and `tests/`.
2. PowerShell AST syntax checks across `scripts/`.
3. Real PlatformIO ESP8266 firmware compilation + `VERSION` parity check.
4. All **74** automated Python + native C++ firmware & chaos/fuzz tests (`tests/test_ultimate_bridge_suite.py`, `tests/test_chaos_fuzz.py`).

### Testing Rules
- **Functional verification over source-text matching:** Add tests that execute `BridgeEngine` and/or the compiled `NativeEspFirmware` DLL rather than grepping source files.
- **Never weaken existing assertions** to make a test pass — investigate and fix the underlying root cause.
- **Honest engineering tone:** Document trade-offs, hardware limits, and exact measured parameters clearly without exaggeration.

### One-Command Release Ship (Maintainers)
To bump `VERSION`, promote `docs/CHANGELOG.txt`, run all 4 gates, sync test badges, build `dist\Wireless serial bridge v7.exe`, commit, push `main`, publish the GitHub Release, and optionally watch CI / OTA-flash a live ESP:

```powershell
# Preview everything without modifying files or pushing
python tools/ship_release.py --patch --dry-run

# Full automated release (+ live ESP OTA + GitHub Actions CI watch)
python tools/ship_release.py --patch --ota --watch-ci
```

---

## Pull Request Checklist
- [ ] `python tools/verify_release.py --sync-fw` passes all 4 gates (`0` failures).
- [ ] New behavior or bug fix has a corresponding functional/regression test in `tests/test_ultimate_bridge_suite.py`.
- [ ] `docs/CHANGELOG.txt` updated with a brief entry.
- [ ] No untracked logs, scratch files, or `dist/` artifacts committed.
