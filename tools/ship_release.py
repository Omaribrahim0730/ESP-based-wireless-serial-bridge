"""One-Command Build, Verify, Commit, Push, Release & Optional OTA Shipper.

Eliminates repetitive manual release steps by automating:
  1. SemVer version bump (`tools/bump_version.py`)
  2. Promoting `[Unreleased ...]` in `docs/CHANGELOG.txt` -> `[vX.Y.Z] - YYYY-MM-DD`
  3. Running all 4 pre-ship gates (`python tools/verify_release.py --sync-fw`)
  4. Auto-syncing exact test count across `README.md`, `CONTRIBUTING.md`, `.github/workflows/ci.yml`
  5. Packaging standalone Windows executable (`cmd /c build.bat --no-pause`)
  6. Staging clean repo files (never `dist/`, `build/`, or logs), committing & pushing `origin main`
  7. Publishing GitHub Release `vX.Y.Z` with `.exe` + `firmware.bin` + changelog notes
  8. Optional: watching GitHub Actions CI (`--watch-ci`) & OTA-flashing live ESP (`--ota`)

Usage:
    python tools/ship_release.py --patch --dry-run
    python tools/ship_release.py --patch --watch-ci
    python tools/ship_release.py --set 7.0.8 --ota --watch-ci
    python tools/ship_release.py --no-bump --no-release --no-push   # local build+verify only
"""

import argparse
import datetime
import os
import re
import socket
import subprocess
import sys
import tempfile
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import bump_version

CHANGELOG_PATH = os.path.join(ROOT_DIR, "docs", "CHANGELOG.txt")
README_PATH = os.path.join(ROOT_DIR, "README.md")
CONTRIBUTING_PATH = os.path.join(ROOT_DIR, "CONTRIBUTING.md")
CI_WORKFLOW_PATH = os.path.join(ROOT_DIR, ".github", "workflows", "ci.yml")
EXE_PATH = os.path.join(ROOT_DIR, "dist", "Wireless serial bridge v7.exe")
FW_BIN_PATH = os.path.join(ROOT_DIR, "esp_firmware", "firmware.bin")

UNRELEASED_HEADER_RE = re.compile(
    r"^\[Unreleased[^\]]*\](?:\s*-\s*\d{4}-\d{2}-\d{2})?\s*$",
    re.MULTILINE,
)
VERSION_HEADER_RE = re.compile(
    r"^\[v(\d+\.\d+\.\d+)\](?:\s*-\s*\d{4}-\d{2}-\d{2})?\s*$",
    re.MULTILINE,
)
TEST_COUNT_OUT_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+")


def run_cmd(cmd, cwd=ROOT_DIR, check=True, capture=False, shell=False):
    pretty = cmd if isinstance(cmd, str) else " ".join(cmd)
    print(f"  $ {pretty}")
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        shell=shell,
        text=True,
        capture_output=capture,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        if capture:
            if proc.stdout:
                print(proc.stdout)
            if proc.stderr:
                print(proc.stderr, file=sys.stderr)
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {pretty}")
    return proc


def compute_next_version(args) -> tuple[str, str]:
    old_ver = bump_version.read_version()
    if args.no_bump:
        return old_ver, old_ver
    if args.set_ver:
        new_ver = args.set_ver.strip()
        if not bump_version.SEMVER_RE.match(new_ver):
            raise ValueError(f"Invalid SemVer '{new_ver}'")
        return old_ver, new_ver
    m = bump_version.SEMVER_RE.match(old_ver)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if args.major:
        return old_ver, f"{major + 1}.0.0"
    if args.minor:
        return old_ver, f"{major}.{minor + 1}.0"
    return old_ver, f"{major}.{minor}.{patch + 1}"


def promote_changelog(new_ver: str, dry_run: bool = False) -> str:
    """Promote [Unreleased ...] header to [vX.Y.Z] - YYYY-MM-DD and return section body."""
    with open(CHANGELOG_PATH, "r", encoding="utf-8") as f:
        text = f.read()

    today = datetime.date.today().isoformat()
    target_hdr = f"[v{new_ver}] - {today}"
    already_re = re.compile(rf"^\[v{re.escape(new_ver)}\](?:\s*-\s*\d{{4}}-\d{{2}}-\d{{2}})?\s*$", re.MULTILINE)

    if already_re.search(text):
        updated = text
        action = f"already has [v{new_ver}]"
    elif UNRELEASED_HEADER_RE.search(text):
        # Promote first [Unreleased ...] header and coalesce any consecutive [Unreleased ...] blocks above the next [vX.Y.Z]
        m_first = UNRELEASED_HEADER_RE.search(text)
        m_next_ver = VERSION_HEADER_RE.search(text, m_first.end())
        top_slice = text[m_first.end():m_next_ver.start()] if m_next_ver else text[m_first.end():]
        top_slice_clean = re.sub(r"\n*\[Unreleased[^\]]*\](?:\s*-\s*\d{4}-\d{2}-\d{2})?\s*\n", "\n", top_slice)
        tail = text[m_next_ver.start():] if m_next_ver else ""
        updated = text[:m_first.start()] + target_hdr + top_slice_clean + tail
        action = f"promoted [Unreleased ...] -> {target_hdr}"
    else:
        raise RuntimeError(
            f"docs/CHANGELOG.txt has neither [Unreleased ...] nor [v{new_ver}]. "
            "Add your changelog entry before shipping!"
        )

    print(f"  [CHANGELOG] {action}")
    if not dry_run and updated != text:
        with open(CHANGELOG_PATH, "w", encoding="utf-8", newline="\n") as f:
            f.write(updated)

    # Extract section body for release notes
    m_start = re.search(rf"^\[v{re.escape(new_ver)}\][^\n]*\n", updated, re.MULTILINE)
    if not m_start:
        return f"Release v{new_ver}."
    rest = updated[m_start.end():]
    m_next = re.search(r"^\[(?:v\d+\.\d+\.\d+|Unreleased[^\]]*)\]", rest, re.MULTILINE)
    body = rest[:m_next.start()].strip() if m_next else rest.strip()
    return body


def sync_test_counts_and_version_refs(test_count: int, new_ver: str, dry_run: bool = False) -> list[str]:
    """Keep test-count badges/docs and README v7 timeline synchronized automatically."""
    changed_files = []

    replacements = {
        README_PATH: [
            (r"(Tests-)\d+(%20Native%20C%2B%2B%20%26%20Python)", rf"\g<1>{test_count}\g<2>"),
            (r'(alt=")\d+( Native C\+\+ and Python Tests")', rf"\g<1>{test_count}\g<2>"),
            (r"(run \*\*)\d+( deterministic[^*]*\*\*)", rf"\g<1>{test_count}\g<2>"),
            (r"(and \*\*)\d+( deterministic[^*]*\*\*)", rf"\g<1>{test_count}\g<2>"),
            (r"(runs all )\d+( tests\))", rf"\g<1>{test_count}\g<2>"),
            (r"(├── tests/\s+# )\d+( automated)", rf"\g<1>{test_count}\g<2>"),
            (r"(\|\s*\*\*v7\.0\.0\s*–\s*v)7\.\d+\.\d+", rf"\g<1>{new_ver}"),
        ],
        CONTRIBUTING_PATH: [
            (r"(All \*\*)\d+(\*\* automated Python)", rf"\g<1>{test_count}\g<2>"),
        ],
        CI_WORKFLOW_PATH: [
            (r"(ESP8266 Firmware \+ )\d+( Native C\+\+/Python Tests)", rf"\g<1>{test_count}\g<2>"),
        ],
    }

    for path, rules in replacements.items():
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            orig = f.read()
        cur = orig
        for pat, repl in rules:
            cur = re.sub(pat, repl, cur)
        if cur != orig:
            rel = os.path.relpath(path, ROOT_DIR)
            changed_files.append(rel)
            print(f"  [SYNC] Updated {rel} (test_count={test_count}, ver={new_ver})")
            if not dry_run:
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(cur)
    return changed_files


def build_release_notes(new_ver: str, test_count: int, changelog_body: str) -> str:
    fw_size = os.path.getsize(FW_BIN_PATH) if os.path.isfile(FW_BIN_PATH) else 0
    return (
        f"## Wireless Serial Bridge v{new_ver}\n\n"
        f"### Changes\n\n"
        f"{changelog_body}\n\n"
        f"### Verification\n"
        f"- **All 4 Pre-Ship Gates Passed:** **{test_count}/{test_count}** automated Python & MinGW native-C++ tests pass (`VERSION={new_ver}` verified in both `.exe` and `firmware.bin`, `{fw_size:,} B`).\n\n"
        f"### Assets\n"
        f"- **`Wireless serial bridge v7.exe`** — Standalone Windows x64 application (bundles signed `com0com` drivers & embedded `v{new_ver}` ESP8266 OTA firmware).\n"
        f"- **`firmware.bin`** — Pre-compiled ESP8266 `esp01_1m` binary (`v{new_ver}`) for USB flashing or OTA update.\n"
    )


def get_clean_files_to_stage() -> list[str]:
    """Return tracked modified files plus safe new source/test/tool/doc files (never dist/build/logs)."""
    proc = run_cmd(["git", "status", "--porcelain"], capture=True)
    to_stage = []
    allowed_untracked_prefixes = (
        "bridge/", "esp_firmware/", "scripts/", "tools/", "tests/", "docs/", ".github/",
    )
    blocked_suffixes = (".log", ".tmp", ".bak", ".pyc", ".exe", ".dll", ".o")
    for raw in proc.stdout.splitlines():
        if len(raw) < 4:
            continue
        code = raw[:2]
        path = raw[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip().strip('"')
        norm = path.replace("\\", "/")
        if code != "??":
            to_stage.append(path)
        else:
            if norm.startswith(allowed_untracked_prefixes) and not norm.lower().endswith(blocked_suffixes):
                to_stage.append(path)
            else:
                print(f"  [SKIP UNTRACKED] {path}")
    return to_stage


def ota_flash_live_esp(esp_host: str, expected_ver: str) -> None:
    print(f"\n[OTA] Probing live ESP at {esp_host}:24...")
    try:
        s = socket.create_connection((esp_host, 24), timeout=2.5)
        s.close()
    except Exception as e:
        print(f"  [OTA SKIP] ESP at {esp_host}:24 unreachable ({e})")
        return

    bridge_dir = os.path.join(ROOT_DIR, "bridge")
    if bridge_dir not in sys.path:
        sys.path.insert(0, bridge_dir)
    from core.esp_control import ota_upload_firmware

    ok, msg = ota_upload_firmware(esp_host, FW_BIN_PATH)
    print(f"  [OTA] Result: ok={ok}, msg={msg}")
    if not ok:
        raise RuntimeError(f"ESP OTA flash failed: {msg}")

    time.sleep(6.0)
    subprocess.run(
        ["netsh", "wlan", "connect", "name=ESP-01S_Bridge", "interface=Wi-Fi"],
        capture_output=True,
    )
    time.sleep(4.0)
    for _ in range(5):
        try:
            s = socket.create_connection((esp_host, 24), timeout=3.0)
            s.settimeout(2.0)
            banner = s.recv(2048).decode("utf-8", "replace").strip()
            s.close()
            print(f"  [OTA] Post-reboot +STATUS: {banner}")
            if f'VER="{expected_ver}"' in banner:
                print(f"  [OTA] Verified live ESP running VER=\"{expected_ver}\"!")
            return
        except Exception:
            time.sleep(2.0)
    print("  [OTA WARN] ESP rebooted; reconnect Wi-Fi manually to inspect +STATUS.")


def watch_github_ci() -> None:
    print("\n[CI] Waiting 4s for GitHub Actions workflow run on main...")
    time.sleep(4.0)
    proc = run_cmd(
        ["gh", "run", "list", "--branch", "main", "--limit", "1", "--json", "databaseId", "-q", ".[0].databaseId"],
        capture=True,
    )
    run_id = proc.stdout.strip()
    if not run_id:
        print("  [CI WARN] Could not determine latest CI run ID.")
        return
    print(f"  [CI] Watching run {run_id}...")
    run_cmd(["gh", "run", "watch", run_id, "--exit-status"])
    info = run_cmd(
        ["gh", "run", "view", run_id, "--json", "status,conclusion,url"],
        capture=True,
    )
    print(f"  [CI] {info.stdout.strip()}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Automated build, 4-gate verify, commit, push & GitHub release.")
    ver_group = parser.add_mutually_exclusive_group()
    ver_group.add_argument("--patch", action="store_true", help="Bump PATCH version (default)")
    ver_group.add_argument("--minor", action="store_true", help="Bump MINOR version")
    ver_group.add_argument("--major", action="store_true", help="Bump MAJOR version")
    ver_group.add_argument("--set", dest="set_ver", metavar="X.Y.Z", help="Set explicit SemVer version")
    ver_group.add_argument("--no-bump", action="store_true", help="Keep current VERSION unchanged")

    parser.add_argument("-m", "--message", default="", help="Custom git commit summary (prefixed with vX.Y.Z:)")
    parser.add_argument("--notes-file", default="", help="Custom Markdown file for GitHub Release notes")
    parser.add_argument("--no-build", action="store_true", help="Skip PyInstaller .exe build")
    parser.add_argument("--no-push", action="store_true", help="Commit locally but do not git push or release")
    parser.add_argument("--no-release", action="store_true", help="Push commit but do not create GitHub Release")
    parser.add_argument("--watch-ci", action="store_true", help="Watch GitHub Actions CI run until completion")
    parser.add_argument("--ota", action="store_true", help="OTA-flash live ESP if reachable on --esp-host")
    parser.add_argument("--esp-host", default="192.168.4.1", help="ESP IP for optional --ota (default 192.168.4.1)")
    parser.add_argument("--dry-run", action="store_true", help="Preview every step without modifying files or pushing")
    args = parser.parse_args(argv)

    # Check branch
    branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture=True).stdout.strip()
    if branch != "main" and not args.no_push and not args.dry_run:
        raise RuntimeError(f"Refusing to push/release from branch '{branch}' (expected 'main').")

    old_ver, new_ver = compute_next_version(args)
    print("====================================================================")
    print(f" Wireless Serial Bridge — Automated Ship Pipeline (v{old_ver} -> v{new_ver})")
    if args.dry_run:
        print(" MODE: DRY-RUN (no files modified, no build, no push/release)")
    print("====================================================================")

    # 1. Changelog check / promotion
    print("\n[1/7] Checking & promoting docs/CHANGELOG.txt...")
    changelog_body = promote_changelog(new_ver, dry_run=args.dry_run)

    # 2. Version bump
    print("\n[2/7] Updating VERSION & esp_firmware fallback macro...")
    if args.no_bump:
        print(f"  Keeping VERSION={new_ver}")
    elif args.dry_run:
        print(f"  Would bump VERSION: {old_ver} -> {new_ver}")
    else:
        bump_version.write_version(new_ver)
        print(f"  Version updated: {old_ver} -> {new_ver}")

    # 3. 4-Gate Pre-Ship Verification + Firmware Sync
    print("\n[3/7] Running 4-gate verify_release.py --sync-fw...")
    if args.dry_run:
        print("  Would run: python tools/verify_release.py --sync-fw")
        test_count = 74
    else:
        proc = run_cmd([sys.executable, os.path.join("tools", "verify_release.py"), "--sync-fw"], capture=True)
        print(proc.stdout)
        m = TEST_COUNT_OUT_RE.search(proc.stdout)
        if not m:
            raise RuntimeError("Could not parse test count from verify_release.py output!")
        test_count = int(m.group(1))
        print(f"  Parsed verified test count: {test_count}")

    # 4. Sync test-count badges & README/CONTRIBUTING/CI references
    print("\n[4/7] Synchronizing test-count badges & docs...")
    sync_test_counts_and_version_refs(test_count, new_ver, dry_run=args.dry_run)

    # 5. Build standalone Windows .exe
    print("\n[5/7] Building standalone Windows executable...")
    if args.no_build:
        print("  Skipped (--no-build)")
    elif args.dry_run:
        print("  Would run: cmd /c build.bat --no-pause")
    else:
        run_cmd(["cmd", "/c", "build.bat", "--no-pause"])
        if not os.path.isfile(EXE_PATH) or not os.path.isfile(FW_BIN_PATH):
            raise RuntimeError("Build artifacts missing after build.bat!")
        print(f"  Built: {EXE_PATH} ({os.path.getsize(EXE_PATH):,} B)")
        print(f"  Synced: {FW_BIN_PATH} ({os.path.getsize(FW_BIN_PATH):,} B)")

    # 6. Git stage, commit & push
    print("\n[6/7] Staging, committing & pushing to origin/main...")
    to_stage = get_clean_files_to_stage()
    commit_msg = (
        f"v{new_ver}: {args.message.strip()}"
        if args.message.strip()
        else f"v{new_ver}: automated verified release ({test_count} tests)"
    )
    if args.dry_run:
        print(f"  Would stage ({len(to_stage)} files): {to_stage}")
        print(f"  Would commit: {commit_msg!r}")
        if not args.no_push:
            print("  Would push: git push origin main")
    else:
        if not to_stage:
            print("  Working tree clean — nothing new to commit.")
        else:
            run_cmd(["git", "add", "--"] + to_stage)
            run_cmd(["git", "commit", "-m", commit_msg])
        if not args.no_push:
            run_cmd(["git", "push", "origin", "main"])

    # 7. Publish GitHub Release
    print("\n[7/7] Publishing GitHub Release...")
    if args.no_push or args.no_release:
        print("  Skipped (--no-push or --no-release)")
    else:
        notes_text = build_release_notes(new_ver, test_count, changelog_body)
        if args.dry_run:
            print(f"  Would run: gh release create v{new_ver} \"{EXE_PATH}\" \"{FW_BIN_PATH}\" --title \"Wireless Serial Bridge v{new_ver}\" --notes-file <auto>")
            print("\n--- Auto-Generated Release Notes Preview ---")
            print(notes_text[:1200] + ("..." if len(notes_text) > 1200 else ""))
            print("--- End Preview ---")
        else:
            tmp_notes = None
            try:
                notes_file = args.notes_file
                if not notes_file:
                    fd, tmp_notes = tempfile.mkstemp(prefix=f"release_notes_v{new_ver}_", suffix=".md")
                    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as nf:
                        nf.write(notes_text)
                    notes_file = tmp_notes
                run_cmd([
                    "gh", "release", "create", f"v{new_ver}",
                    EXE_PATH, FW_BIN_PATH,
                    "--title", f"Wireless Serial Bridge v{new_ver}",
                    "--notes-file", notes_file,
                ])
                view = run_cmd(["gh", "release", "view", f"v{new_ver}", "--json", "tagName,url"], capture=True)
                print(f"  Published: {view.stdout.strip()}")
            finally:
                if tmp_notes and os.path.isfile(tmp_notes):
                    os.remove(tmp_notes)

    if args.ota and not args.dry_run:
        ota_flash_live_esp(args.esp_host, new_ver)

    if args.watch_ci and not args.dry_run and not args.no_push:
        watch_github_ci()

    print("\n====================================================================")
    print(f" SHIP PIPELINE COMPLETE [v{new_ver}]")
    print("====================================================================")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\n[ERROR] Ship pipeline aborted: {exc}", file=sys.stderr)
        sys.exit(1)
