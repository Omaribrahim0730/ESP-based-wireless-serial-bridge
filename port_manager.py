import subprocess
import re
import os
import time

COM0COM_PATH = os.path.join(os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"), "com0com", "setupc.exe")

def run_setupc(args):
    """Executes setupc.exe and returns the output string."""
    # 1. Identify the folder where setupc.exe lives
    com0com_dir = os.path.dirname(COM0COM_PATH)
    
    try:
        # 2. Add 'cwd=com0com_dir' so the utility can find its .inf file
        result = subprocess.run(
            [COM0COM_PATH] + args, 
            capture_output=True, 
            text=True, 
            check=True, 
            cwd=com0com_dir  # <--- THIS IS THE MAGIC LINE
        )
        return result.stdout
    except subprocess.CalledProcessError as e:
        print(f"DEBUG: com0com returned error: {e.stderr}")
        return ""
    except FileNotFoundError:
        print(f"DEBUG: setupc.exe not found at {COM0COM_PATH}")
        return ""

def get_cng_details():
    """Step 1 & 2: Finds pair ID and RealPortName for CNG1."""
    output = run_setupc(["list"])
    # Look for pair index (n) where PortName=CNG1
    idx_match = re.search(r"CNCA(\d+).+PortName=CNG1", output, re.IGNORECASE)
    if idx_match:
        n = idx_match.group(1)
        # Find CNCB[n] and extract RealPortName
        port_match = re.search(rf"CNCB{n}.+RealPortName=(COM\d+)", output, re.IGNORECASE)
        if port_match:
            return n, port_match.group(1)
    return None, None

def ensure_cng_port():
    n, port = get_cng_details()
    if n and port:
        return n, port
    
    # install the ports
    run_setupc(["install", "PortName=CNG1,HiddenMode=yes", "PortName=COM#"])
    
    # ADD THIS: Give Windows 2 seconds to register the new hardware
    time.sleep(2) 
    
    return get_cng_details()

def remove_cng_port(n):
    """Step 10: Removes pair by identifier."""
    if n: run_setupc(["remove", str(n)])