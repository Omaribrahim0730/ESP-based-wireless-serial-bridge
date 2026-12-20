"""ESP Control, Discovery, Wi-Fi Scanning, and TCP Port 24 OTA firmware flasher."""

import os
import re
import sys
import time
import select
import socket
import logging
import ipaddress
from .protocol import CTRL_PORT, DISCOVERY_PORT, BRIDGE_VERSION
from .win32_utils import configure_low_latency_udp_socket

logger = logging.getLogger(__name__)

_broadcast_cache = {'time': 0.0, 'targets': ['255.255.255.255', '192.168.4.255']}


def get_embedded_firmware_path():
    """Locate the bundled firmware.bin within PyInstaller bundle, esp_firmware/, or PlatformIO build."""
    if getattr(sys, 'frozen', False):
        base = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
        for p in (
            os.path.join(base, "firmware.bin"),
            os.path.join(base, "esp_firmware", "firmware.bin"),
        ):
            if os.path.isfile(p):
                return p
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    for candidate in (
        os.path.join(root_dir, "esp_firmware", "firmware.bin"),
        os.path.join(root_dir, "firmware.bin"),
        os.path.join(root_dir, "esp_firmware", ".pio", "build", "esp01_1m", "firmware.bin"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def format_esp_status_report(raw_line: str, app_version: str = BRIDGE_VERSION, default_ip: str = '192.168.4.1'):
    """Parse unified +STATUS or +QUERY string from ESP and format a clean diagnostic report."""
    cfg = {}
    for m in re.finditer(r'([A-Z_]+)=(?:"([^"]*)"|([^,\r\n]+))', raw_line):
        key = m.group(1)
        val = m.group(2) if m.group(2) is not None else m.group(3)
        cfg[key] = val

    esp_ver = cfg.get('VER', 'N/A')
    esp_mac = cfg.get('MAC', 'N/A')
    uptime = cfg.get('UPTIME', 'N/A')
    reset_reason = cfg.get('RESET', 'N/A')
    heap = cfg.get('HEAP', 'N/A')
    proto = cfg.get('PROTO', 'UDP')
    data_conn = f"Active ({proto} Port 23 Session)" if cfg.get('DATA_CONN') == '1' else f"Ready ({proto} Port 23)"
    active_mode = cfg.get('MODE', 'AP')
    active_ip = cfg.get('IP', default_ip)
    rf_ch = cfg.get('CH', cfg.get('AP_CH', '11'))
    rssi = cfg.get('RSSI', '0')
    baud = cfg.get('BAUD', '9600')
    config = cfg.get('CONFIG', '8N1')
    ap_ssid = cfg.get('AP_SSID', 'N/A')
    ap_pass = cfg.get('AP_PASS', 'N/A')
    ap_ch = cfg.get('AP_CH', rf_ch)
    sta_ssid = cfg.get('STA_SSID', '') or '(none)'
    sta_ip = cfg.get('STA_IP', 'DHCP')
    phy = cfg.get('PHY', '11G')
    power = cfg.get('POWER', '82')
    rate = cfg.get('RATE', 'AUTO')
    vcc_now = cfg.get('VCC')
    vcc_boot = cfg.get('VCC_BOOT')
    vcc_min = cfg.get('VCC_MIN')
    vcc_ripple = cfg.get('VCC_RIPPLE')
    vcc_mon = cfg.get('VCC_MON')
    loop_max = cfg.get('LOOP_MAX')
    esp_arq = cfg.get('ESP_ARQ')
    pll_off = cfg.get('PLL_OFF')
    freq_filt = cfg.get('FREQ_FILT')
    freq_raw = cfg.get('FREQ_RAW')
    noise_dbm = cfg.get('NOISE')
    mac_ok = cfg.get('MAC_OK')
    mac_ackto = cfg.get('MAC_ACKTO')
    mac_coll = cfg.get('MAC_COLL')
    mac_err = cfg.get('MAC_ERR')

    try:
        rssi_int = int(rssi)
    except (ValueError, TypeError):
        rssi_int = 0
    if -120 <= rssi_int <= -5:
        rssi_str = f"{rssi_int} dBm" if active_mode == "STA" else f"{rssi_int} dBm (SoftAP RX)"
    else:
        rssi_str = "N/A (SoftAP)" if active_mode != "STA" else "N/A"
    power_line = ""
    if vcc_now or vcc_boot:
        try:
            v_now = int(vcc_now or vcc_boot) / 1000.0
            v_boot = int(vcc_boot or vcc_now) / 1000.0
            v_min = int(vcc_min or vcc_now or vcc_boot) / 1000.0
            v_rip = int(vcc_ripple or 0)
            l_max = f" | Loop Max: {loop_max} us" if loop_max else ""
            e_arq = f" | ESP-ARQ: {esp_arq}" if esp_arq else ""
            if str(vcc_mon).strip() == '0':
                power_line = f"\n  • Power & Loop    : 3.3V Rail: Boot {v_boot:.2f}V (Live Check: Off){l_max}{e_arq}"
            else:
                power_line = f"\n  • Power & Loop    : 3.3V Rail: {v_now:.2f}V (Min: {v_min:.2f}V, Ripple: {v_rip} mV){l_max}{e_arq}"
        except ValueError:
            pass

    rf_diag_line = ""
    rf_parts = []
    try:
        nf_int = int(noise_dbm) if noise_dbm is not None else 0
    except (ValueError, TypeError):
        nf_int = 0
    if -115 <= nf_int <= -40:
        if -120 <= rssi_int <= -5:
            rf_parts.append(f"Noise Floor: {nf_int} dBm (SNR: {rssi_int - nf_int:+d} dB)")
        else:
            rf_parts.append(f"Noise Floor: {nf_int} dBm")
    if mac_ok is not None or mac_ackto is not None:
        rf_parts.append(
            f"HW MAC TX: OK={mac_ok or 0}, AckTO={mac_ackto or 0}, Coll={mac_coll or 0}, Err={mac_err or 0}"
        )
    if rf_parts:
        rf_diag_line = "\n  • ESP RF & HW MAC : " + " | ".join(rf_parts)

    pll_line = ""
    if pll_off is not None and freq_filt is not None:
        try:
            p_khz = int(pll_off)
            f_khz = int(freq_filt)
            r_khz = int(freq_raw) if freq_raw is not None else 0
            p_ppm = p_khz / 2.45
            f_ppm = f_khz / 2.45
            if p_khz < 0:
                pll_state = "Compensating"
            elif f_khz > 40:
                pll_state = "CLAMPED AT 0 - uncompensated +drift!"
            elif f_khz < -40:
                pll_state = "Pending -step"
            else:
                pll_state = "Within +-40 kHz deadband"
            pll_line = (
                f"\n  • RF PLL & Drift  : Applied PLL: {p_khz:+d} kHz ({p_ppm:+.1f} ppm) | "
                f"Filtered Drift: {f_khz:+d} kHz ({f_ppm:+.1f} ppm) | Raw Avg: {r_khz:+d} kHz [{pll_state}]"
            )
        except ValueError:
            pass

    report = (
        f"  • Software Version: Bridge: v{app_version} (ULL-RUDP) | ESP Firmware: v{esp_ver} (MAC: {esp_mac})\n"
        f"  • Operating Mode  : {active_mode} (IP: {active_ip}, RF Channel: {rf_ch}, RSSI: {rssi_str})\n"
        f"  • System Health   : Uptime: {uptime} | Free Heap: {heap} | Last Reset: {reset_reason}{power_line}\n"
        f"  • Serial Tunnel   : {baud} baud, {config} | Transport: {data_conn}\n"
        f"  • RF Settings     : PHY: {phy} | Data Rate: {rate} | TX Power: {power}{rf_diag_line}{pll_line}\n"
        f"  • SoftAP Config   : SSID: \"{ap_ssid}\" | Pass: \"{ap_pass}\" | Channel: {ap_ch}\n"
        f"  • Station Config  : SSID: \"{sta_ssid}\" | IP Config: {sta_ip}"
    )
    return report, cfg


def _recv_line_from_sock(sock, buf, timeout):
    """Read a single newline-terminated ASCII line from a TCP control socket."""
    deadline = time.time() + timeout
    while True:
        idx = buf.find(b'\n')
        if idx >= 0:
            line = bytes(buf[:idx]).decode('utf-8', errors='replace').strip()
            del buf[:idx + 1]
            if line:
                return line
            continue
        remaining = deadline - time.time()
        if remaining <= 0:
            raise socket.timeout("Timed out waiting for response line from ESP")
        sock.settimeout(max(0.01, remaining))
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError("Socket closed by ESP")
        buf.extend(chunk)


def get_broadcast_targets():
    """Retrieve broadcast target addresses for all active local IPv4 interfaces (locale-independent, cached for 10s)."""
    now = time.time()
    if now - _broadcast_cache['time'] < 10.0 and _broadcast_cache['targets']:
        return list(_broadcast_cache['targets'])

    targets = {'255.255.255.255', '192.168.4.255'}
    try:
        import subprocess
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        ps_cmd = (
            "Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
            "ForEach-Object { \"$($_.IPAddress)/$($_.PrefixLength)\" }"
        )
        out = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", ps_cmd],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.5,
            creationflags=flags,
        )
        for line in out.splitlines():
            cidr = line.strip()
            if '/' not in cidr:
                continue
            try:
                iface = ipaddress.IPv4Interface(cidr)
                if not iface.ip.is_loopback and not iface.ip.is_link_local and 8 <= iface.network.prefixlen <= 30:
                    targets.add(str(iface.network.broadcast_address))
            except ValueError:
                continue
    except Exception:
        pass
    res = list(targets)
    _broadcast_cache['time'] = now
    _broadcast_cache['targets'] = res
    return res


def discover_esp(timeout=1.5, stop_on_first=False):
    """Broadcasts a UDP discovery probe on port 2424 to find ESP bridges on any local network interface."""
    found = []
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        configure_low_latency_udp_socket(s)
        s.settimeout(min(0.25, max(0.02, timeout)))
        s.bind(('', 0))

        for target in get_broadcast_targets():
            try:
                s.sendto(b"DISCOVER_ESP_BRIDGE\r\n", (target, DISCOVERY_PORT))
            except Exception:
                pass

        start = time.time()
        while time.time() - start < timeout:
            try:
                data, addr = s.recvfrom(1024)
                msg = data.decode('utf-8', errors='replace').strip()
                if msg.startswith('+ESP_BRIDGE:'):
                    info = {'ip': addr[0], 'raw': msg}
                    for part in msg[len('+ESP_BRIDGE:'):].split(','):
                        if '=' in part:
                            k, v = part.split('=', 1)
                            info[k.lower()] = v
                    if not any(f['ip'] == info['ip'] for f in found):
                        found.append(info)
                        if stop_on_first:
                            break
            except (socket.timeout, TimeoutError):
                continue
    except Exception:
        pass
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    return found


def send_esp_control_command(host, command, timeout=2.5):
    """Send a one-shot ASCII command to ESP TCP Port 24."""
    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        banner = _recv_line_from_sock(s, buf, timeout)
        if command.strip().upper() in ('QUERY', 'STATUS') and banner.startswith('+STATUS:'):
            return banner
        s.sendall(command.encode('utf-8') + b'\r\n')
        reply = _recv_line_from_sock(s, buf, timeout)
        return reply
    except Exception as e:
        return f"ERR {e}"
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass


def scan_esp_networks(host, timeout=8.0):
    """Ask ESP to scan 2.4GHz Wi-Fi networks via TCP Port 24 and return a list of parsed results."""
    networks = []
    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=4.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()
        _recv_line_from_sock(s, buf, 4.0)

        s.sendall(b"SCAN_WIFI\r\n")

        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            try:
                line = _recv_line_from_sock(s, buf, remaining)
            except (socket.timeout, TimeoutError):
                break

            if line.startswith('+NET:'):
                body = line[len('+NET:'):]
                parts = body.split(',', 3)
                net = {'rssi': -100, 'auth': 'UNKNOWN', 'ch': 1, 'ssid': ''}
                for p in parts:
                    if '=' in p:
                        k, v = p.split('=', 1)
                        k = k.strip().lower()
                        if k == 'rssi':
                            try:
                                net['rssi'] = int(v)
                            except ValueError:
                                pass
                        elif k == 'auth':
                            net['auth'] = v.strip()
                        elif k == 'ch':
                            try:
                                net['ch'] = int(v)
                            except ValueError:
                                pass
                        elif k == 'ssid':
                            net['ssid'] = v.strip()
                if net['ssid']:
                    networks.append(net)
            elif line.startswith('OK SCAN') or line.startswith('ERR'):
                break
    except Exception as e:
        logger.debug(f"Scan networks error: {e}")
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass

    networks.sort(key=lambda x: x['rssi'], reverse=True)
    seen_ssids = set()
    deduped = []
    for net in networks:
        if net['ssid'] not in seen_ssids:
            seen_ssids.add(net['ssid'])
            deduped.append(net)
    return deduped


def ota_upload_firmware(host, firmware_data, progress_callback=None, timeout=30.0, wipe_eeprom=False):
    """Upload a raw binary firmware (.bin) to the ESP over TCP Port 24 OTA protocol."""
    if isinstance(firmware_data, (str, os.PathLike)):
        if not os.path.isfile(firmware_data):
            return False, f"Firmware file not found: {firmware_data}"
        with open(firmware_data, "rb") as f:
            data = f.read()
    elif isinstance(firmware_data, (bytes, bytearray)):
        data = bytes(firmware_data)
    else:
        return False, "Invalid firmware data format (expected bytes or filepath)"

    total_size = len(data)
    if total_size < 10000:
        return False, f"Firmware image suspiciously small ({total_size} bytes)"
    if total_size > 500000:
        return False, f"Firmware image exceeds maximum 1MB flash sketch space ({total_size} bytes > 500 KB)"

    s = None
    try:
        s = socket.create_connection((host, CTRL_PORT), timeout=5.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buf = bytearray()

        _recv_line_from_sock(s, buf, 5.0)

        cmd = f"OTA_START {total_size} WIPE\r\n" if wipe_eeprom else f"OTA_START {total_size}\r\n"
        s.sendall(cmd.encode('ascii'))

        reply = _recv_line_from_sock(s, buf, 5.0)
        if not reply.startswith("OK OTA_READY"):
            return False, f"ESP rejected OTA start: {reply}"

        chunk_size = 1024
        sent = 0
        s.settimeout(timeout)
        while sent < total_size:
            chunk = data[sent:sent + chunk_size]
            s.sendall(chunk)
            sent += len(chunk)
            if progress_callback:
                try:
                    progress_callback(sent, total_size)
                except Exception:
                    pass

            time.sleep(0.008)

            r, _, _ = select.select([s], [], [], 0)
            if r:
                early_chunk = s.recv(512)
                if early_chunk:
                    buf.extend(early_chunk)
                    early_text = bytes(buf).decode('ascii', errors='replace').strip()
                    if "ERR" in early_text:
                        return False, f"ESP reported error during flash: {early_text}"

        final_reply = _recv_line_from_sock(s, buf, 12.0)

        if "OK OTA_COMPLETE" in final_reply:
            return True, "Firmware updated successfully! ESP is rebooting into new firmware..."
        else:
            return False, f"OTA verification failed: {final_reply}"

    except ConnectionResetError:
        return False, "Connection reset by ESP. Ensure the serial bridge is stopped and Wi-Fi signal is stable."
    except Exception as e:
        return False, f"OTA upload error: {e}"
    finally:
        if s:
            try:
                s.close()
            except Exception:
                pass

