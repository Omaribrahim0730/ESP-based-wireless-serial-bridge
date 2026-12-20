import ctypes
import logging
import os
import re
import subprocess
import sys
import time
import winreg
import log_helpers

logger = logging.getLogger(__name__)

DRIVER_V2 = "v2"
DRIVER_V3 = "v3"
DEFAULT_DRIVER = DRIVER_V3

DRIVER_LABELS = {
    DRIVER_V3: "v3.0.0.0 (Ports Class — Legacy ECU Apps)",
    DRIVER_V2: "v2.2.2.0 (Legacy — Proven)",
}

_DRIVER_FOLDERS = {
    DRIVER_V2: "com0com_v2.2.2.0",
    DRIVER_V3: "com0com_v3.0.0.0",
}


def _resolve_setupc_for_folder(folder_name: str) -> str:
    """Locate setupc.exe inside the bundled or local drivers/ folder, falling back to Program Files."""
    if getattr(sys, "_MEIPASS", None):
        for rel in (os.path.join("drivers", folder_name), folder_name):
            meipass_p = os.path.join(sys._MEIPASS, rel, "setupc.exe")
            if os.path.isfile(meipass_p):
                return meipass_p
    bridge_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(bridge_dir)
    for base in (os.path.join(root_dir, "drivers"), root_dir, bridge_dir):
        local_p = os.path.join(base, folder_name, "setupc.exe")
        if os.path.isfile(local_p):
            return local_p
    return os.path.join(
        os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"),
        "com0com",
        "setupc.exe",
    )


def get_setupc_path(driver_version: str = None) -> str:
    """Return the path to setupc.exe for the given (or currently selected) com0com driver version."""
    key = (driver_version or _selected_driver or DEFAULT_DRIVER).lower()
    if key not in _DRIVER_FOLDERS:
        key = DEFAULT_DRIVER
    return _resolve_setupc_for_folder(_DRIVER_FOLDERS[key])


def get_driver_dir(driver_version: str = None) -> str:
    """Return the directory containing setupc.exe and INF/SYS/CAT files for the chosen driver."""
    return os.path.dirname(get_setupc_path(driver_version))


_selected_driver = DEFAULT_DRIVER
COM0COM_PATH = get_setupc_path(_selected_driver)

# Public error message from last run_setupc invocation
last_error = None


def get_selected_driver() -> str:
    """Return the active com0com driver selection key ('v3' or 'v2')."""
    return _selected_driver


def set_selected_driver(driver_version: str) -> str:
    """Select the active com0com driver version ('v3' or 'v2') and update COM0COM_PATH."""
    global _selected_driver, COM0COM_PATH
    key = str(driver_version or DEFAULT_DRIVER).strip().lower()
    if key not in _DRIVER_FOLDERS:
        key = DEFAULT_DRIVER
    _selected_driver = key
    COM0COM_PATH = get_setupc_path(key)
    return _selected_driver


def _set_error(msg: str):
    """Store an error message in the module-level last_error and log it."""
    global last_error
    last_error = msg
    logger.error(msg, extra={"category": log_helpers.ERR})


def _get_file_version_win32(file_path: str):
    """Read FileVersion (e.g., '3.0.0.0' or '2.2.2.0') via Win32 version.dll without spawning a shell."""
    if not file_path or not os.path.isfile(file_path):
        return None
    try:
        ver_dll = ctypes.windll.version
        dummy = ctypes.c_ulong(0)
        size = ver_dll.GetFileVersionInfoSizeW(file_path, ctypes.byref(dummy))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver_dll.GetFileVersionInfoW(file_path, 0, size, buf):
            return None
        lp_buf = ctypes.c_void_p()
        pu_len = ctypes.c_uint(0)
        if not ver_dll.VerQueryValueW(buf, "\\", ctypes.byref(lp_buf), ctypes.byref(pu_len)):
            return None
        if not lp_buf.value or pu_len.value < 16:
            return None
        # VS_FIXEDFILEINFO: dwSignature(0), dwStrucVersion(4), dwFileVersionMS(8), dwFileVersionLS(12)
        raw = (ctypes.c_uint32 * 4).from_address(lp_buf.value)
        ms, ls = raw[2], raw[3]
        return f"{(ms >> 16) & 0xFFFF}.{ms & 0xFFFF}.{(ls >> 16) & 0xFFFF}.{ls & 0xFFFF}"
    except Exception:
        return None


def get_installed_driver_version():
    """Return the currently installed Windows com0com.sys FileVersion string, or None if not installed."""
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    drv_path = os.path.join(sys_root, "System32", "drivers", "com0com.sys")
    return _get_file_version_win32(drv_path)


def get_installed_driver_key():
    """Return 'v3', 'v2', or None based on the currently installed System32\\drivers\\com0com.sys."""
    ver = get_installed_driver_version()
    if not ver:
        return None
    if ver.startswith("3."):
        return DRIVER_V3
    if ver.startswith("2."):
        return DRIVER_V2
    return None


def _effective_setupc_for_query(driver_version: str = None) -> tuple:
    """Choose the best (driver_key, setupc_path) for querying/managing already-installed pairs."""
    if driver_version:
        key = driver_version.lower()
        return key, get_setupc_path(key)
    installed = get_installed_driver_key()
    if installed and os.path.isfile(get_setupc_path(installed)):
        return installed, get_setupc_path(installed)
    return _selected_driver, COM0COM_PATH


def run_setupc(args, driver_version: str = None, silent: bool = False):
    """Execute setupc.exe silently and return stdout string."""
    global last_error
    last_error = None
    key, exe_path = _effective_setupc_for_query(driver_version)
    com0com_dir = os.path.dirname(exe_path)

    full_args = list(args)
    if silent and key == DRIVER_V3 and (not full_args or full_args[0] != "--silent"):
        full_args = ["--silent"] + full_args

    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        result = subprocess.run(
            [exe_path] + full_args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            cwd=com0com_dir,
            creationflags=flags,
        )
        return result.stdout
    except subprocess.TimeoutExpired:
        _set_error(f"com0com ({key}) timed out after 30s running: {' '.join(full_args)}")
        return ""
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or str(e)).strip()
        _set_error(f"com0com ({key}) returned error: {detail}")
        return ""
    except FileNotFoundError:
        _set_error(f"setupc.exe not found at {exe_path}")
        return ""
    except OSError as e:
        if getattr(e, "winerror", None) == 740:
            _set_error(f"setupc.exe ({key}) requires Administrator privileges (WinError 740).")
        else:
            _set_error(f"setupc.exe ({key}) could not be executed: {e}")
        return ""


def parse_cng_pair_from_list(output: str):
    """Parse `(pair_id, cnca_params, cncb_params, com_port)` for CNG1 from `setupc list` output.

    Supports both com0com v2 (`PortName=COM15`) and com0com v3 Ports-class (`PortName=COM#,RealPortName=COM3`).
    """
    if not output:
        return None, "", "", None
    idx_match = re.search(r"CNCA(\d+)\s+([^\r\n]*PortName=CNG1(?=,|\s|$)[^\r\n]*)", output, re.IGNORECASE)
    if not idx_match:
        return None, "", "", None
    n = idx_match.group(1)
    cnca_line = idx_match.group(2)

    cncb_match = re.search(rf"CNCB{n}\s+([^\r\n]+)", output, re.IGNORECASE)
    if not cncb_match:
        return None, cnca_line, "", None
    cncb_line = cncb_match.group(1)

    # Prefer RealPortName (v3 Ports class: PortName=COM#,RealPortName=COM3), then PortName=COMx (v2/v3)
    real_m = re.search(r"RealPortName=(COM\d+)", cncb_line, re.IGNORECASE)
    if real_m:
        return n, cnca_line, cncb_line, real_m.group(1).upper()
    port_m = re.search(r"PortName=(COM\d+)", cncb_line, re.IGNORECASE)
    if port_m:
        return n, cnca_line, cncb_line, port_m.group(1).upper()
    return None, cnca_line, cncb_line, None


def get_cng_details(driver_version: str = None):
    """Find the pair ID and app-facing COM port name for an existing CNG1 mapping."""
    output = run_setupc(["list"], driver_version=driver_version)
    n, _, _, port = parse_cng_pair_from_list(output)
    return n, port


def trust_driver_catalog_publisher(driver_dir: str) -> bool:
    """Import the Authenticode signer of com0com.cat into LocalMachine\\TrustedPublisher (silent install helper)."""
    cat_path = os.path.join(driver_dir, "com0com.cat")
    if not os.path.isfile(cat_path):
        return False
    safe_cat = cat_path.replace("'", "''")
    ps_script = (
        f"$sig = Get-AuthenticodeSignature -LiteralPath '{safe_cat}'; "
        "if ($sig -and $sig.SignerCertificate) { "
        "$store = New-Object System.Security.Cryptography.X509Certificates.X509Store('TrustedPublisher','LocalMachine'); "
        "$store.Open('ReadWrite'); $store.Add($sig.SignerCertificate); $store.Close(); exit 0 } exit 1"
    )
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        return res.returncode == 0
    except Exception:
        return False


def _remove_com0com_pnp_devices(only_legacy_v2: bool = False):
    """Remove present/phantom com0com PnP devices via pnputil so DriverStore INF deletion succeeds."""
    ps_filter = (
        "$_.InstanceId -match '^ROOT\\\\CNCPORTS|^COM0COM\\\\PORT'"
        if only_legacy_v2
        else "$_.InstanceId -match '^ROOT\\\\CNCPORTS|^ROOT\\\\COM0COM|^COM0COM\\\\PORT'"
    )
    ps_cmd = (
        f"Get-PnpDevice -ErrorAction SilentlyContinue | Where-Object {{ {ps_filter} }} | "
        "ForEach-Object { pnputil /remove-device $_.InstanceId /subtree | Out-Null }"
    )
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=flags,
        )
    except Exception as e:
        logger.debug(f"PnP device cleanup warning: {e}")


def _parse_com0com_oem_infs(pnputil_output: str, only_legacy_v2: bool = False):
    """Return list of `oemXX.inf` names belonging to com0com (or only legacy v2.x when only_legacy_v2=True)."""
    infs = []
    if not pnputil_output:
        return infs
    blocks = re.split(r"\r?\n\s*\r?\n", pnputil_output)
    for blk in blocks:
        low = blk.lower()
        is_com0com = any(k in low for k in ("com0com.inf", "comport.inf", "cncport.inf", "vyacheslav frolov"))
        if not is_com0com:
            continue
        if only_legacy_v2:
            # v2.2.2.0 INF has DriverVer 12/05/2007 2.0.0.0, Class CNCPorts, Signer Akeo Consulting, Original com0com.inf
            is_v2 = (
                "akeo consulting" in low
                or "12/05/2007" in low
                or ("com0com.inf" in low and "2.0.0.0" in low)
                or ("com0com.inf" in low and "2.2.2.0" in low)
            )
            if not is_v2:
                continue
        m = re.search(r"(oem\d+\.inf)", blk, re.IGNORECASE)
        if m:
            infs.append(m.group(1))
    return infs


def _has_v3_comport_inf_in_store() -> bool:
    """Return True if com0com v3's Ports-class comport.inf is already staged in Windows DriverStore."""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        enum_res = subprocess.run(
            ["pnputil", "/enum-drivers"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=flags,
        )
        return "comport.inf" in (enum_res.stdout or "").lower()
    except Exception:
        return False


def _remove_cached_com0com_oem_infs(only_legacy_v2: bool = False):
    """Remove cached com0com/comport/cncport OEM INF packages via pnputil.

    CRITICAL: Legacy v2.2.2.0 `com0com.inf` matches HardwareID `com0com\\port` (Rank 0x00FF0000),
    which outranks v3.0.0.0's `comport.inf` (`com0com\\comport`, Rank 0x00FF0001). Any leftover v2
    OEM INF in the Driver Store will hijack v3's `COM#` port back into `CNCPorts` and prevent
    `MsPorts.dll` from assigning `RealPortName=COMx`.
    """
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        enum_res = subprocess.run(
            ["pnputil", "/enum-drivers"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=flags,
        )
        infs = _parse_com0com_oem_infs(enum_res.stdout or "", only_legacy_v2=only_legacy_v2)
        if not infs:
            return
        _remove_com0com_pnp_devices(only_legacy_v2=only_legacy_v2)
        for oem_name in infs:
            subprocess.run(
                ["pnputil", "/delete-driver", oem_name, "/uninstall", "/force"],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=flags,
            )
    except Exception as e:
        logger.debug(f"OEM INF cleanup warning: {e}")


def switch_driver(target_version: str):
    """Switch the installed Windows com0com driver cleanly to 'v3' (Ports Class) or 'v2' (Legacy 2.2.2.0).

    Returns `(success: bool, message: str)`.
    """
    target = str(target_version or DEFAULT_DRIVER).strip().lower()
    if target not in _DRIVER_FOLDERS:
        return False, f"Unknown driver version '{target_version}'."

    target_exe = get_setupc_path(target)
    if not os.path.isfile(target_exe):
        return False, f"Bundled setupc.exe for com0com {target} not found at {target_exe}."

    installed_before = get_installed_driver_key()
    # 1. Remove any active pairs using whichever setupc matches the installed driver
    if installed_before:
        cleanup_virtual_ports(driver_version=installed_before)
    else:
        cleanup_virtual_ports()

    # 2. Run v3's silent uninstall (cleanly removes BOTH ROOT\COM0COM and legacy ROOT\CNCPORTS + OEM INFs)
    #    and sweep any remaining PnP devices / cached OEM INFs via pnputil.
    if os.path.isfile(get_setupc_path(DRIVER_V3)):
        run_setupc(["uninstall"], driver_version=DRIVER_V3, silent=True)
    _remove_com0com_pnp_devices(only_legacy_v2=False)
    _remove_cached_com0com_oem_infs(only_legacy_v2=False)
    time.sleep(0.6)

    # 3. Activate new driver selection and preinstall its signed package
    set_selected_driver(target)
    target_dir = get_driver_dir(target)
    trust_driver_catalog_publisher(target_dir)
    if target == DRIVER_V3:
        run_setupc(["--wait", "10", "preinstall"], driver_version=DRIVER_V3, silent=True)
        if last_error:
            return False, (
                f"Failed to preinstall com0com v3.0.0.0: {last_error}\n"
                "You can switch back to com0com v2.2.2.0 (Legacy — Proven) at any time."
            )
        # Double-check that legacy v2 INF is completely gone from DriverStore
        _remove_cached_com0com_oem_infs(only_legacy_v2=True)

    return True, f"Switched virtual COM driver to {DRIVER_LABELS[target]}."


def ensure_cng_port(driver_version: str = None):
    """Ensure a CNG1 <-> real COM pair exists.

    Returns a tuple `(pair_id, port, created_now)`.
    """
    installed = get_installed_driver_key()
    target_key = (driver_version or _selected_driver or DEFAULT_DRIVER).lower()
    active_key = installed if (installed and not driver_version) else target_key

    output = run_setupc(["list"], driver_version=active_key)
    n, cnca_line, cncb_line, port = parse_cng_pair_from_list(output)
    if n and port:
        if "EMUOVERRUN=YES" in cnca_line.upper():
            run_setupc(["change", f"CNCA{n}", "EmuOverrun=no"], driver_version=active_key, silent=True)
        if "EMUOVERRUN=YES" in cncb_line.upper():
            run_setupc(["change", f"CNCB{n}", "EmuOverrun=no"], driver_version=active_key, silent=True)
        return n, port, False

    if active_key == DRIVER_V3:
        # Remove any stale v2.2.2.0 OEM INF from DriverStore so it cannot hijack CNCB0 (com0com\comport)
        # back into CNCPorts class and block Windows MsPorts.dll from assigning RealPortName=COMx.
        _remove_cached_com0com_oem_infs(only_legacy_v2=True)
        trust_driver_catalog_publisher(get_driver_dir(DRIVER_V3))
        if not _has_v3_comport_inf_in_store():
            run_setupc(["--wait", "10", "preinstall"], driver_version=DRIVER_V3, silent=True)

        # Clean up any partial broken CNG1 pair lacking a RealPortName before installing fresh
        if output and re.search(r"CNCA\d+[^\r\n]*PortName=CNG1(?=,|\s|$)", output, re.IGNORECASE):
            m_stale = re.search(r"CNCA(\d+)[^\r\n]*PortName=CNG1(?=,|\s|$)", output, re.IGNORECASE)
            if m_stale:
                run_setupc(["remove", m_stale.group(1)], driver_version=DRIVER_V3, silent=True)
                time.sleep(0.4)

        # v3 PortName=COM# registers the app-facing virtual COM port under Windows "Ports (COM & LPT)" class
        # with PlugInMode=no so legacy ECU apps see the COM port immediately after Connect to COM.
        run_setupc(
            [
                "--wait", "10",
                "install",
                "PortName=CNG1,HiddenMode=yes,EmuOverrun=no",
                "PortName=COM#,PlugInMode=no,EmuOverrun=no",
            ],
            driver_version=DRIVER_V3,
            silent=True,
        )
    else:
        next_com = get_next_available_com()
        run_setupc(
            [
                "install",
                "PortName=CNG1,HiddenMode=yes,EmuOverrun=no",
                f"PortName={next_com},PlugInMode=no,EmuOverrun=no",
            ],
            driver_version=DRIVER_V2,
            silent=True,
        )

    if last_error:
        return None, None, False

    # Poll for up to 6 s so Windows Ports class installer (MsPorts.dll) finishes assigning RealPortName=COMx
    n2, port2 = None, None
    for _ in range(12):
        time.sleep(0.5)
        n2, port2 = get_cng_details(driver_version=active_key)
        if n2 and port2:
            break

    if n2 and port2:
        if active_key == DRIVER_V3:
            run_setupc(["updatefnames"], driver_version=DRIVER_V3, silent=True)
        return n2, port2, True

    if active_key == DRIVER_V3 and not last_error:
        _set_error(
            "com0com v3.0.0.0 created the device but Windows did not assign a Ports-class COM number. "
            "Try clicking 'Switch Driver' for v3.0.0.0 again, or switch to 'v2.2.2.0 (Legacy — Proven)' in Settings -> Connection."
        )
    return None, None, False


def remove_cng_port(n, driver_version: str = None):
    """Remove a com0com pair by its identifier."""
    if n:
        run_setupc(["remove", str(n)], driver_version=driver_version, silent=True)


def list_com0com_pairs(driver_version: str = None):
    """Return a list of `(pair_id, summary)` tuples for all installed com0com CNCA/CNCB pairs."""
    output = run_setupc(["list"], driver_version=driver_version)
    if not output or not output.strip():
        return []

    cnca_map = {}
    cncb_map = {}
    for line in output.splitlines():
        m_a = re.search(r"CNCA(\d+)\s*(.*)", line.strip(), re.IGNORECASE)
        if m_a:
            pid = m_a.group(1)
            params = m_a.group(2)
            r_m = re.search(r"RealPortName=([^,\s]+)", params, re.IGNORECASE)
            p_m = re.search(r"PortName=([^,\s]+)", params, re.IGNORECASE)
            cnca_map[pid] = r_m.group(1) if r_m else (p_m.group(1) if p_m else f"CNCA{pid}")
            continue
        m_b = re.search(r"CNCB(\d+)\s*(.*)", line.strip(), re.IGNORECASE)
        if m_b:
            pid = m_b.group(1)
            params = m_b.group(2)
            r_m = re.search(r"RealPortName=([^,\s]+)", params, re.IGNORECASE)
            p_m = re.search(r"PortName=([^,\s]+)", params, re.IGNORECASE)
            cncb_map[pid] = r_m.group(1) if r_m else (p_m.group(1) if p_m else f"CNCB{pid}")

    pairs = []
    for pid in sorted(cnca_map.keys(), key=lambda x: int(x) if x.isdigit() else x):
        a_name = cnca_map[pid]
        b_name = cncb_map.get(pid, f"CNCB{pid}")
        pairs.append((pid, f"Pair #{pid}: CNCA{pid} ({a_name}) ⇄ CNCB{pid} ({b_name})"))
    return pairs


def cleanup_virtual_ports(driver_version: str = None):
    """Clean stale com0com virtual ports by listing entries and removing each CNCA pair."""
    for attempt in range(10):
        output = run_setupc(["list"], driver_version=driver_version)
        if last_error:
            return False
        if not output or not output.strip():
            logger.info("Virtual port cleanup finished: com0com list returned no entries.")
            return True

        match = re.search(r"CNCA(\d+)", output, re.IGNORECASE)
        if not match:
            logger.info("Virtual port cleanup finished: no CNCA entries were found in com0com list output.")
            return True

        pair_id = match.group(1)
        logger.info(f"Virtual port cleanup attempt {attempt + 1}/10: removing CNCA{pair_id}")
        run_setupc(["remove", pair_id], driver_version=driver_version, silent=True)
        if last_error:
            return False
        time.sleep(0.2)

    logger.warning("Virtual port cleanup reached 10 attempts without a clean com0com list state.")
    return False


def get_next_available_com():
    """Reads the Windows Registry to find all used COM ports and returns the lowest available one."""
    used_ports = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            i = 0
            while True:
                try:
                    _, port_name, _ = winreg.EnumValue(key, i)
                    used_ports.add(port_name.upper())
                    i += 1
                except OSError:
                    break
    except FileNotFoundError:
        pass

    for i in range(1, 256):
        candidate = f"COM{i}"
        if candidate not in used_ports:
            return candidate

    raise Exception("No available COM ports found.")
