"""Single-Source Version Manager for Wireless UART Bridge.

Reads and updates the root `VERSION` file (SemVer `MAJOR.MINOR.PATCH`) and keeps
the C++ fallback macro in `esp_firmware/src/main.cpp` synchronized.

Usage:
    python tools/bump_version.py              # Increment patch version (e.g. 6.5.0 -> 6.5.1)
    python tools/bump_version.py --patch      # Increment patch version
    python tools/bump_version.py --minor      # Increment minor version (e.g. 6.5.1 -> 6.6.0)
    python tools/bump_version.py --major      # Increment major version (e.g. 6.6.0 -> 7.0.0)
    python tools/bump_version.py --set 6.5.0  # Set explicit SemVer version
    python tools/bump_version.py --show       # Print current version without modifying
"""

import argparse
import os
import re
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_FILE = os.path.join(ROOT_DIR, "VERSION")
MAIN_CPP_FILE = os.path.join(ROOT_DIR, "esp_firmware", "src", "main.cpp")
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def read_version() -> str:
    if not os.path.isfile(VERSION_FILE):
        raise FileNotFoundError(f"VERSION file not found at {VERSION_FILE}")
    with open(VERSION_FILE, "r", encoding="utf-8") as f:
        ver = f.read().strip()
    if not SEMVER_RE.match(ver):
        raise ValueError(f"Invalid SemVer '{ver}' in {VERSION_FILE} (expected MAJOR.MINOR.PATCH)")
    return ver


def sync_cpp_fallback(version: str) -> None:
    if not os.path.isfile(MAIN_CPP_FILE):
        return
    with open(MAIN_CPP_FILE, "r", encoding="utf-8") as f:
        src = f.read()
    updated = re.sub(
        r'(#define\s+FIRMWARE_VERSION\s+)"[^"]*"',
        rf'\1"{version}"',
        src,
        count=1,
    )
    if updated != src:
        with open(MAIN_CPP_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(updated)


def write_version(version: str) -> str:
    if not SEMVER_RE.match(version):
        raise ValueError(f"Invalid SemVer '{version}' (expected MAJOR.MINOR.PATCH)")
    with open(VERSION_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{version}\n")
    sync_cpp_fallback(version)
    return version


def bump(part: str = "patch") -> tuple[str, str]:
    old_ver = read_version()
    m = SEMVER_RE.match(old_ver)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if part == "major":
        major += 1
        minor = 0
        patch = 0
    elif part == "minor":
        minor += 1
        patch = 0
    else:
        patch += 1
    new_ver = f"{major}.{minor}.{patch}"
    write_version(new_ver)
    return old_ver, new_ver


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Manage Wireless UART Bridge SemVer version.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--patch", action="store_true", help="Increment PATCH version (default)")
    group.add_argument("--minor", action="store_true", help="Increment MINOR version and reset PATCH to 0")
    group.add_argument("--major", action="store_true", help="Increment MAJOR version and reset MINOR.PATCH to 0.0")
    group.add_argument("--set", metavar="X.Y.Z", dest="set_ver", help="Set an explicit MAJOR.MINOR.PATCH version")
    group.add_argument("--show", action="store_true", help="Print current version without changing it")
    args = parser.parse_args(argv)

    if args.show:
        print(read_version())
        return 0

    if args.set_ver:
        old_ver = read_version() if os.path.isfile(VERSION_FILE) else "(none)"
        new_ver = write_version(args.set_ver.strip())
        print(f"Version set: {old_ver} -> {new_ver}")
        return 0

    part = "major" if args.major else ("minor" if args.minor else "patch")
    old_ver, new_ver = bump(part)
    print(f"Version bumped ({part}): {old_ver} -> {new_ver}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
