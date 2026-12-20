"""Automated Pre-Ship Verification Gate for Wireless Serial Bridge (ULL-RUDP).

Run before building/shipping any release:
    python tools/verify_release.py
    python tools/verify_release.py --skip-pio      # Skip ESP8266 PlatformIO compile
    python tools/verify_release.py --sync-fw       # Also copy freshly built firmware.bin to esp_firmware/

Gates checked:
  1. Python syntax (py_compile) + AST static safety checks (+ ruff if installed)
  2. PowerShell AST syntax checks on all .ps1 scripts (+ PSScriptAnalyzer if installed)
  3. ESP8266 PlatformIO firmware build & VERSION <-> firmware.bin parity
  4. Full Python + native C++ ESP functional unit test suite
"""

import argparse
import ast
import glob
import os
import py_compile
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _py_files():
    patterns = ["bridge/*.py", "bridge/core/*.py", "bridge/gui/*.py", "tools/*.py", "tests/*.py"]
    files = []
    for pat in patterns:
        files.extend(sorted(ROOT.glob(pat)))
    return [p for p in files if p.is_file()]


def _check_python_ast(path: Path) -> list:
    """Zero-dependency static AST scanner for high-impact bugs."""
    issues = []
    rel = path.relative_to(ROOT).as_posix()
    # Skip self-inspection of pattern literals
    if path.name == "verify_release.py":
        return issues

    src = path.read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(src, filename=str(path))

    for node in ast.walk(tree):
        # 1. Catch ctypes.GetLastError() (unsafe without use_last_error=True)
        if isinstance(node, ast.Attribute) and node.attr == "GetLastError":
            issues.append(f"{rel}:{node.lineno}: Use ctypes.get_last_error() with WinDLL(..., use_last_error=True) instead of GetLastError()")

        # 2. Catch global ctypes.windll.kernel32 mutation in core/bridge
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "kernel32"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "windll"
            and rel in ("bridge/core/win32_utils.py", "bridge/bridge_engine.py")
        ):
            issues.append(f"{rel}:{node.lineno}: Use ctypes.WinDLL('kernel32', use_last_error=True) instead of ctypes.windll.kernel32")

        # 3. Catch `except Exception as e:` variable referenced in sibling statements right after the try block
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            for i, stmt in enumerate(body):
                if isinstance(stmt, ast.Try):
                    exc_names = {h.name for h in stmt.handlers if h.name}
                    if not exc_names:
                        continue
                    # Check if any immediately following sibling loads that exception name without reassigning it first
                    for nxt in body[i + 1 : i + 5]:
                        assigned = {
                            t.id for t in ast.walk(nxt)
                            if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)
                        }
                        exc_names -= assigned
                        if not exc_names:
                            break
                        for sub in ast.walk(nxt):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id in exc_names:
                                issues.append(
                                    f"{rel}:{sub.lineno}: Possible UnboundLocalError — exception var '{sub.id}' used outside its except block"
                                )
                                exc_names.discard(sub.id)
    return issues


def gate_python_static() -> tuple:
    t0 = time.perf_counter()
    files = _py_files()
    errors = []
    for p in files:
        try:
            py_compile.compile(str(p), doraise=True)
        except py_compile.PyCompileError as e:
            errors.append(f"Syntax error in {p.name}: {e}")
            continue
        errors.extend(_check_python_ast(p))

    # Optional bonus: run ruff if available on PATH
    ruff_note = ""
    if shutil.which("ruff"):
        proc = subprocess.run(
            ["ruff", "check", "--select", "E9,F821,F823,F831", "."],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            errors.append("ruff fatal errors:\n" + (proc.stdout or proc.stderr).strip())
        else:
            ruff_note = " + ruff"

    dt = time.perf_counter() - t0
    if errors:
        return False, f"{len(errors)} issue(s) across {len(files)} files ({dt:.1f}s)\n  - " + "\n  - ".join(errors)
    return True, f"OK ({len(files)} files compiled + AST scanned{ruff_note}, {dt:.1f}s)"


def gate_powershell_static() -> tuple:
    t0 = time.perf_counter()
    ps_files = sorted((ROOT / "scripts").glob("*.ps1"))
    if not ps_files:
        return True, "OK (no .ps1 files)"

    errors = []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    for ps in ps_files:
        safe = str(ps).replace("'", "''")
        ps_cmd = (
            f"$err = $null; [void][System.Management.Automation.Language.Parser]::ParseFile('{safe}', [ref]$null, [ref]$err); "
            "if ($err -and $err.Count -gt 0) { $err | ForEach-Object { Write-Output ($_.Extent.StartLineNumber.ToString() + ': ' + $_.Message) }; exit 1 } exit 0"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=flags,
        )
        if proc.returncode != 0:
            errors.append(f"{ps.name}: {(proc.stdout or proc.stderr).strip()}")

    dt = time.perf_counter() - t0
    if errors:
        return False, f"PowerShell syntax errors ({dt:.1f}s)\n  - " + "\n  - ".join(errors)
    return True, f"OK ({len(ps_files)} scripts parsed cleanly, {dt:.1f}s)"


def gate_firmware_and_version(skip_pio: bool, sync_fw: bool) -> tuple:
    t0 = time.perf_counter()
    ver_file = ROOT / "VERSION"
    if not ver_file.is_file():
        return False, "Missing root VERSION file"
    ver = ver_file.read_text(encoding="utf-8").strip()

    if not skip_pio:
        pio_exe = shutil.which("pio")
        if not pio_exe:
            cand = Path.home() / ".platformio" / "penv" / "Scripts" / "pio.exe"
            if cand.is_file():
                pio_exe = str(cand)
        if not pio_exe:
            return False, "PlatformIO (pio) not found (pass --skip-pio to skip firmware compile)"
        proc = subprocess.run(
            [pio_exe, "run", "-d", str(ROOT / "esp_firmware")],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-15:])
            return False, f"PlatformIO build failed:\n{tail}"
        built_bin = ROOT / "esp_firmware" / ".pio" / "build" / "esp01_1m" / "firmware.bin"
        if sync_fw and built_bin.is_file():
            shutil.copy2(built_bin, ROOT / "esp_firmware" / "firmware.bin")

    fw_bin = ROOT / "esp_firmware" / "firmware.bin"
    if not fw_bin.is_file():
        return False, "Missing esp_firmware/firmware.bin"
    raw = fw_bin.read_bytes()
    if ver.encode("ascii") not in raw:
        return False, f"esp_firmware/firmware.bin does not contain VERSION '{ver}' — re-run with --sync-fw or build.bat"

    dt = time.perf_counter() - t0
    return True, f"OK (VERSION={ver} verified inside esp_firmware/firmware.bin, {len(raw):,} B, {dt:.1f}s)"


def gate_unit_tests() -> tuple:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    dt = time.perf_counter() - t0
    out_lines = (proc.stderr or proc.stdout or "").splitlines()
    summary = next((ln for ln in reversed(out_lines) if ln.startswith("Ran ")), "")
    if proc.returncode != 0:
        tail = "\n".join(out_lines[-25:])
        return False, f"Tests FAILED ({dt:.1f}s):\n{tail}"
    return True, f"OK ({summary or 'all passed'}, {dt:.1f}s)"


def main():
    ap = argparse.ArgumentParser(description="Pre-ship automated verification gate for Wireless Serial Bridge")
    ap.add_argument("--skip-pio", action="store_true", help="Skip PlatformIO ESP8266 firmware compilation")
    ap.add_argument("--sync-fw", action="store_true", help="Sync compiled firmware.bin to esp_firmware/ after build")
    args = ap.parse_args()

    print("=" * 68)
    print(" Wireless Serial Bridge — Automated Pre-Ship Verification Gate")
    print("=" * 68)

    gates = [
        ("1. Python Syntax & AST Static Checks", lambda: gate_python_static()),
        ("2. PowerShell AST Syntax Checks", lambda: gate_powershell_static()),
        ("3. ESP8266 Firmware & VERSION Parity", lambda: gate_firmware_and_version(args.skip_pio, args.sync_fw)),
        ("4. Full Functional & Native C++ Tests", lambda: gate_unit_tests()),
    ]

    all_ok = True
    for title, fn in gates:
        print(f"\n[{title}]")
        ok, msg = fn()
        tag = "PASS" if ok else "FAIL"
        print(f"  [{tag}] {msg}")
        if not ok:
            all_ok = False

    print("\n" + "=" * 68)
    if all_ok:
        print(" RESULT: ALL GATES PASSED — SAFE TO BUILD & SHIP")
        print("=" * 68)
        sys.exit(0)
    else:
        print(" RESULT: VERIFICATION FAILED — DO NOT SHIP UNTIL FIXED")
        print("=" * 68)
        sys.exit(1)


if __name__ == "__main__":
    main()
