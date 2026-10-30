import subprocess
import re
import os
import sys
import time
import logging
import log_helpers
import winreg

logger = logging.getLogger(__name__)

# Resolve setupc.exe path for both development and PyInstaller onefile bundles.
if getattr(sys, '_MEIPASS', None):
    COM0COM_PATH = os.path.join(sys._MEIPASS, 'com0com', 'setupc.exe')
else:
    COM0COM_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'com0com', 'setupc.exe')

# Fallback to Program Files location when the local com0com folder is not present.
if not os.path.isfile(COM0COM_PATH):
    COM0COM_PATH = os.path.join(
        os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"),
        "com0com", "setupc.exe"
    )

# Public error message from last run_setupc invocation
last_error = None


def _set_error(msg):
    """Store an error message in the module-level last_error and log it."""
    global last_error
    last_error = msg
    logger.error(msg, extra={"category": log_helpers.ERR})


def run_setupc(args):
    """Execute setupc.exe silently and return the output string."""
    com0com_dir = os.path.dirname(COM0COM_PATH)

    try:
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        result = subprocess.run(
            [COM0COM_PATH] + args,
            capture_output=True,
            text=True,
            check=True,
            cwd=com0com_dir,
            creationflags=flags
        )
        return result.stdout
    except subprocess.CalledProcessError as e:
        _set_error(f"com0com returned error: {e.stderr}")
        return ""
    except FileNotFoundError:
        _set_error(f"setupc.exe not found at {COM0COM_PATH}")
        return ""
    except OSError as e:
        _set_error(f"setupc.exe could not be executed: {e}")
        return ""


def get_cng_details():
    """Find the pair ID and RealPortName for an existing CNG1 mapping."""
    output = run_setupc(["list"])
    idx_match = re.search(r"CNCA(\d+).+PortName=CNG1", output, re.IGNORECASE)
    if idx_match:
        n = idx_match.group(1)
        port_match = re.search(rf"CNCB{n}.+PortName=(COM\d+)", output, re.IGNORECASE)
        if port_match:
            return n, port_match.group(1)
    return None, None


def ensure_cng_port():
    """Ensure a CNG1 <-> real COM pair exists.
    Returns a tuple (n, port, created_now).
    """
    output = run_setupc(["list"])
    idx_match = re.search(r"CNCA(\d+)(.+PortName=CNG1.*)", output, re.IGNORECASE)
    if idx_match:
        n = idx_match.group(1)
        cnca_line = idx_match.group(2)
        port_match = re.search(rf"CNCB{n}(.+PortName=(COM\d+).*)", output, re.IGNORECASE)
        if port_match:
            cncb_line = port_match.group(1)
            port = port_match.group(2)
            if "EMUOVERRUN=YES" in cnca_line.upper():
                run_setupc(["change", f"CNCA{n}", "EmuOverrun=no"])
            if "EMUOVERRUN=YES" in cncb_line.upper():
                run_setupc(["change", f"CNCB{n}", "EmuOverrun=no"])
            return n, port, False

    next_com = get_next_available_com()
    run_setupc([
        "install",
        "PortName=CNG1,HiddenMode=yes,EmuOverrun=no",
        f"PortName={next_com},PlugInMode=yes,EmuOverrun=no"
    ])

    time.sleep(1)

    n2, port2 = get_cng_details()
    if n2 and port2:
        return n2, port2, True
    return None, None, False


def remove_cng_port(n):
    """Remove a com0com pair by its identifier."""
    if n:
        run_setupc(["remove", str(n)])


def cleanup_virtual_ports():
    """Clean stale com0com virtual ports by listing entries and removing each CNCA pair."""
    for attempt in range(10):
        output = run_setupc(["list"])
        if not output or not output.strip():
            logger.info("Virtual port cleanup finished: com0com list returned no entries.")
            return True

        match = re.search(r"CNCA(\d+)", output, re.IGNORECASE)
        if not match:
            logger.info("Virtual port cleanup finished: no CNCA entries were found in com0com list output.")
            return True

        pair_id = match.group(1)
        logger.info(f"Virtual port cleanup attempt {attempt + 1}/10: removing CNCA{pair_id}")
        run_setupc(["remove", pair_id])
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

