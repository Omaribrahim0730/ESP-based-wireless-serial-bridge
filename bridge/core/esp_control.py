"""ESP Control, Discovery, Wi-Fi Scanning, and TCP Port 24 OTA firmware flasher."""

import os
import re
import sys
import time
import ctypes
import select
import socket
import logging
import ipaddress
from .protocol import CTRL_PORT, DISCOVERY_PORT, BRIDGE_VERSION
from .win32_utils import configure_low_latency_udp_socket

logger = logging.getLogger(__name__)

_broadcast_cache = {'time': 0.0, 'targets': ['255.255.255.255', '192.168.4.255', '192.168.137.255'], 'ifaces': []}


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
    heap_min = cfg.get('HEAP_MIN')
    heap_blk = cfg.get('HEAP_BLK')
    heap_details = []
    if heap_min:
        heap_details.append(f"Min: {heap_min}")
    if heap_blk:
        heap_details.append(f"MaxBlock: {heap_blk}")
    heap_str = f"{heap} ({', '.join(heap_details)})" if heap_details else heap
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
    rx_ovr = cfg.get('RX_OVR')
    strict_flag = cfg.get('STRICT')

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

    strict_tag = " [STRICT]" if strict_flag == '1' else ""
    ovr_tag = f" | RX Overruns: {rx_ovr}" if (rx_ovr is not None and str(rx_ovr) != '0') else ""
    report = (
        f"  • Software Version: Bridge: v{app_version} (ULL-RUDP) | ESP Firmware: v{esp_ver} (MAC: {esp_mac})\n"
        f"  • Operating Mode  : {active_mode} (IP: {active_ip}, RF Channel: {rf_ch}, RSSI: {rssi_str})\n"
        f"  • System Health   : Uptime: {uptime} | Free Heap: {heap_str} | Last Reset: {reset_reason}{power_line}\n"
        f"  • Serial Tunnel   : {baud} baud, {config} | Transport: {data_conn}{strict_tag}{ovr_tag}\n"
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


def _get_local_ipv4_interfaces_win32():
    """Enumerate active local IPv4 (local_ip, broadcast_ip) pairs via native Win32 GetAdaptersAddresses (< 2 ms)."""
    if sys.platform != 'win32':
        return []

    class _SOCKADDR(ctypes.Structure):
        _fields_ = [("sa_family", ctypes.c_ushort), ("sa_data", ctypes.c_ubyte * 14)]

    class _SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [("lpSockaddr", ctypes.POINTER(_SOCKADDR)), ("iSockaddrLength", ctypes.c_int)]

    class _IP_ADAPTER_UNICAST_ADDRESS_LH(ctypes.Structure):
        pass

    _IP_ADAPTER_UNICAST_ADDRESS_LH._fields_ = [
        ("Length", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("Next", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS_LH)),
        ("Address", _SOCKET_ADDRESS),
        ("PrefixOrigin", ctypes.c_int),
        ("SuffixOrigin", ctypes.c_int),
        ("DadState", ctypes.c_int),
        ("ValidLifetime", ctypes.c_ulong),
        ("PreferredLifetime", ctypes.c_ulong),
        ("LeaseLifetime", ctypes.c_ulong),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class _IP_ADAPTER_ADDRESSES_HEADER(ctypes.Structure):
        pass

    _IP_ADAPTER_ADDRESSES_HEADER._fields_ = [
        ("Length", ctypes.c_ulong),
        ("IfIndex", ctypes.c_ulong),
        ("Next", ctypes.POINTER(_IP_ADAPTER_ADDRESSES_HEADER)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS_LH)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("Mtu", ctypes.c_ulong),
        ("IfType", ctypes.c_ulong),
        ("OperStatus", ctypes.c_int),
    ]

    AF_INET = 2
    GAA_FLAG_SKIP_ANYCAST = 0x0002
    GAA_FLAG_SKIP_MULTICAST = 0x0004
    GAA_FLAG_SKIP_DNS_SERVER = 0x0008
    ERROR_BUFFER_OVERFLOW = 111
    IF_OPER_STATUS_UP = 1

    iphlpapi = ctypes.windll.iphlpapi
    iphlpapi.GetAdaptersAddresses.argtypes = [
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)
    ]
    iphlpapi.GetAdaptersAddresses.restype = ctypes.c_ulong

    flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER
    buf_len = ctypes.c_ulong(16384)
    buf = ctypes.create_string_buffer(buf_len.value)
    ret = iphlpapi.GetAdaptersAddresses(AF_INET, flags, None, buf, ctypes.byref(buf_len))
    if ret == ERROR_BUFFER_OVERFLOW:
        buf = ctypes.create_string_buffer(buf_len.value)
        ret = iphlpapi.GetAdaptersAddresses(AF_INET, flags, None, buf, ctypes.byref(buf_len))
    if ret != 0:
        return []

    pairs = []
    seen = set()
    cur = ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES_HEADER))
    while cur:
        adapter = cur.contents
        if adapter.OperStatus == IF_OPER_STATUS_UP:
            ua = adapter.FirstUnicastAddress
            while ua:
                u = ua.contents
                if u.Address.lpSockaddr:
                    sa = u.Address.lpSockaddr.contents
                    if sa.sa_family == AF_INET:
                        ip_bytes = bytes(sa.sa_data[2:6])
                        ip_str = socket.inet_ntoa(ip_bytes)
                        prefix = int(u.OnLinkPrefixLength)
                        if 8 <= prefix <= 30:
                            try:
                                iface = ipaddress.IPv4Interface(f"{ip_str}/{prefix}")
                                if not iface.ip.is_loopback and not iface.ip.is_link_local:
                                    bcast = str(iface.network.broadcast_address)
                                    key = (ip_str, bcast)
                                    if key not in seen:
                                        seen.add(key)
                                        pairs.append(key)
                            except ValueError:
                                pass
                ua = u.Next
        cur = adapter.Next
    return pairs


def _get_local_ipv4_interfaces():
    """Return cached active local IPv4 (local_ip, broadcast_ip) pairs (2 s TTL)."""
    now = time.time()
    if now - _broadcast_cache['time'] < 2.0 and _broadcast_cache.get('ifaces'):
        return list(_broadcast_cache['ifaces'])

    pairs = []
    try:
        pairs = _get_local_ipv4_interfaces_win32()
    except Exception:
        pairs = []

    if pairs:
        targets = {'255.255.255.255', '192.168.4.255', '192.168.137.255'}
        for _, bcast in pairs:
            targets.add(bcast)
        _broadcast_cache['time'] = now
        _broadcast_cache['ifaces'] = pairs
        _broadcast_cache['targets'] = list(targets)
    return list(pairs)


def get_broadcast_targets():
    """Retrieve broadcast target addresses for all active local IPv4 interfaces (< 2 ms via Win32 API)."""
    now = time.time()
    if now - _broadcast_cache['time'] < 2.0 and _broadcast_cache.get('targets'):
        return list(_broadcast_cache['targets'])

    pairs = _get_local_ipv4_interfaces()
    targets = {'255.255.255.255', '192.168.4.255', '192.168.137.255'}
    for _, bcast in pairs:
        targets.add(bcast)
    res = list(targets)
    if pairs:
        _broadcast_cache['time'] = now
        _broadcast_cache['targets'] = res
    return res


def discover_esp(timeout=1.5, stop_on_first=False):
    """Broadcasts UDP discovery probes on port 2424 across every active local IPv4 interface."""
    found = []
    sockets = []
    sock_targets = {}
    probe = b"DISCOVER_ESP_BRIDGE\r\n"

    def _open_udp(bind_ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        configure_low_latency_udp_socket(s)
        s.setblocking(False)
        s.bind((bind_ip, 0))
        return s

    try:
        pairs = _get_local_ipv4_interfaces()
        # Open one socket per active local IPv4 interface so multi-homed Windows laptops
        # (Ethernet + VMware + PC Mobile Hotspot 192.168.137.1 + SoftAP 192.168.4.x) always
        # transmit broadcasts out EVERY interface rather than only the default-gateway NIC.
        for local_ip, bcast_ip in pairs:
            try:
                s = _open_udp(local_ip)
                dests = [bcast_ip, '255.255.255.255']
                if local_ip.startswith('192.168.4.'):
                    dests.append('192.168.4.1')
                sockets.append(s)
                sock_targets[s] = dests
            except Exception:
                pass

        # Always keep one wildcard fallback socket for default routing / non-Windows hosts
        try:
            s_any = _open_udp('')
            sockets.append(s_any)
            sock_targets[s_any] = get_broadcast_targets()
        except Exception:
            pass

        if not sockets:
            return found

        def _send_burst():
            for s in sockets:
                for target in sock_targets.get(s, ()):
                    try:
                        s.sendto(probe, (target, DISCOVERY_PORT))
                    except Exception:
                        pass

        # Send initial burst immediately; send a 2nd burst at +160 ms because 802.11 broadcast
        # frames have zero hardware MAC retries and can collide on busy 2.4 GHz channels.
        start = time.monotonic()
        deadline = start + max(0.05, float(timeout))
        reprobe_at = start + 0.16
        reprobed = False
        _send_burst()

        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if not reprobed and now >= reprobe_at:
                reprobed = True
                _send_burst()
            wait_s = min(0.08, deadline - now)
            if not reprobed:
                wait_s = min(wait_s, max(0.005, reprobe_at - now))
            try:
                readable, _, _ = select.select(sockets, [], [], max(0.005, wait_s))
            except Exception:
                break
            for s in readable:
                while True:
                    try:
                        data, addr = s.recvfrom(1024)
                    except (BlockingIOError, socket.timeout, TimeoutError, ConnectionResetError, OSError):
                        break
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
                                return found
    except Exception:
        pass
    finally:
        for s in sockets:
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

