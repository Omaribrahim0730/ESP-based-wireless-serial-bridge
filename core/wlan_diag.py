"""Windows Native WLAN Diagnostic Monitor (wlanapi.dll).

Provides sub-millisecond reads of live 802.11 hardware counters (TX frames, MAC/PHY retries,
ACK failures, FCS errors, RSSI, TX/RX PHY link rates) plus real-time Windows kernel Wi-Fi
notifications (ScanComplete, RoamingStart, SignalQualityChange, Disconnected + Reason Code).

Safe on all Windows 10/11 systems: degrades cleanly to no-op if no Wi-Fi adapter is present
or on non-Windows platforms.
"""

import collections
import ctypes
import struct
import sys
import threading
import time

if sys.platform == "win32":
    from ctypes import wintypes
else:
    wintypes = None


# WlanQueryInterface opcodes
_WLAN_INTF_OPCODE_RSSI = 5
_WLAN_INTF_OPCODE_CURRENT_CONNECTION = 7
_WLAN_INTF_OPCODE_STATISTICS = 0x10000101

# WlanRegisterNotification sources
_WLAN_NOTIFICATION_SOURCE_ACM = 0x00000008
_WLAN_NOTIFICATION_SOURCE_MSM = 0x00000010

# ACM notification codes
_ACM_CODES = {
    7: "ScanComplete",
    8: "ScanFail",
    9: "ConnectionStart",
    10: "ConnectionComplete",
    11: "ConnectionAttemptFail",
    20: "Disconnecting",
    21: "Disconnected",
}

# MSM notification codes
_MSM_CODES = {
    1: "Associating",
    2: "Associated",
    3: "Authenticating",
    4: "Connected",
    5: "RoamingStart",
    6: "RoamingEnd",
    7: "RadioStateChange",
    8: "SignalQualityChange",
    9: "Disassociating",
    10: "Disconnected",
    12: "AdapterRemoval",
}

_IFACE_STATE_CONNECTED = 1


if sys.platform == "win32":
    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _WLAN_INTERFACE_INFO(ctypes.Structure):
        _fields_ = [
            ("InterfaceGuid", _GUID),
            ("strInterfaceDescription", ctypes.c_wchar * 256),
            ("isState", wintypes.DWORD),
        ]

    class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
        _fields_ = [
            ("dwNumberOfItems", wintypes.DWORD),
            ("dwIndex", wintypes.DWORD),
            ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1),
        ]

    class _WLAN_NOTIFICATION_DATA(ctypes.Structure):
        _fields_ = [
            ("NotificationSource", wintypes.DWORD),
            ("NotificationCode", wintypes.DWORD),
            ("InterfaceGuid", _GUID),
            ("dwDataSize", wintypes.DWORD),
            ("pData", ctypes.c_void_p),
        ]

    _WLAN_NOTIFY_CB = ctypes.WINFUNCTYPE(
        None,
        ctypes.POINTER(_WLAN_NOTIFICATION_DATA),
        ctypes.c_void_p,
    )

    def _bind_wlanapi():
        """Load wlanapi.dll with explicit 64-bit-safe argtypes and restypes."""
        wlan = ctypes.windll.wlanapi
        wlan.WlanOpenHandle.argtypes = [
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.HANDLE),
        ]
        wlan.WlanOpenHandle.restype = wintypes.DWORD

        wlan.WlanCloseHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        wlan.WlanCloseHandle.restype = wintypes.DWORD

        wlan.WlanEnumInterfaces.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)),
        ]
        wlan.WlanEnumInterfaces.restype = wintypes.DWORD

        wlan.WlanQueryInterface.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        wlan.WlanQueryInterface.restype = wintypes.DWORD

        wlan.WlanFreeMemory.argtypes = [ctypes.c_void_p]
        wlan.WlanFreeMemory.restype = None

        wlan.WlanRegisterNotification.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.BOOL,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
        ]
        wlan.WlanRegisterNotification.restype = wintypes.DWORD

        wlan.WlanReasonCodeToString.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.c_void_p,
        ]
        wlan.WlanReasonCodeToString.restype = wintypes.DWORD
        return wlan


def parse_wlan_statistics_bytes(raw: bytes) -> dict:
    """Parse Microsoft WLAN_STATISTICS binary buffer into aggregate 802.11 hardware counters.

    Verified layout on Windows 10/11 (944 bytes for 5 PHYs):
      - Header: 3 x uint64 (24 B)
      - MacUcastCounters (WLAN_MAC_FRAME_STATISTICS): 12 x uint64 (96 B) at offset 24
          [0]=ullTransmittedFrameCount, [1]=ullReceivedFrameCount
      - MacMcastCounters: 12 x uint64 (96 B) at offset 120
      - dwNumberOfPhys: uint32 at offset 216 (+4B pad)
      - PhyCounters[n] (WLAN_PHY_FRAME_STATISTICS): 18 x uint64 (144 B each) starting at offset 224
          [0]=Tx, [2]=Failed, [3]=Retry, [4]=MultiRetry, [9]=ACKFailure, [17]=FCSError
    """
    out = {
        "mac_tx": 0,
        "mac_rx": 0,
        "mac_tx_fail": 0,
        "mac_retry": 0,
        "phy_tx": 0,
        "phy_fail": 0,
        "phy_retry": 0,
        "phy_multi_retry": 0,
        "phy_ack_fail": 0,
        "phy_fcs_err": 0,
    }
    if not raw or len(raw) < 224:
        return out
    mac_u = struct.unpack_from("<12Q", raw, 24)
    out["mac_tx"] = mac_u[0]
    out["mac_rx"] = mac_u[1]

    n_phys = struct.unpack_from("<I", raw, 216)[0]
    for p in range(min(n_phys, 8)):
        off = 224 + p * 144
        if off + 144 > len(raw):
            break
        phy = struct.unpack_from("<18Q", raw, off)
        out["phy_tx"] += phy[0]
        out["phy_fail"] += phy[2]
        out["phy_retry"] += phy[3]
        out["phy_multi_retry"] += phy[4]
        out["phy_ack_fail"] += phy[9]
        out["phy_fcs_err"] += phy[17]
    return out


def parse_wlan_connection_attrs_bytes(raw: bytes) -> dict:
    """Parse Microsoft WLAN_CONNECTION_ATTRIBUTES binary buffer (604 bytes).

    Offsets (standard x64/x86 packing):
      +0   isState (u32)
      +4   wlanConnectionMode (u32)
      +8   strProfileName (wchar[256] = 512 B)
      +520 wlanAssociationAttributes:
           +520 uSSIDLength (u32)
           +524 ucSSID (u8[32])
           +556 dot11BssType (u32)
           +560 dot11Bssid (u8[6] + 2B pad)
           +568 dot11PhyType (u32)
           +572 uDot11PhyIndex (u32)
           +576 wlanSignalQuality (u32, 0..100%)
           +580 ulRxRate (u32, kbps)
           +584 ulTxRate (u32, kbps)
    """
    out = {
        "connected": False,
        "ssid": "",
        "signal_pct": 0,
        "rx_rate_mbps": 0.0,
        "tx_rate_mbps": 0.0,
    }
    if not raw or len(raw) < 588:
        return out
    is_state = struct.unpack_from("<I", raw, 0)[0]
    ssid_len = struct.unpack_from("<I", raw, 520)[0]
    ssid = ""
    if 0 < ssid_len <= 32:
        ssid = raw[524 : 524 + ssid_len].decode("utf-8", errors="replace").strip("\x00")
    sig_pct, rx_kbps, tx_kbps = struct.unpack_from("<III", raw, 576)
    out["connected"] = (is_state == _IFACE_STATE_CONNECTED)
    out["ssid"] = ssid
    out["signal_pct"] = int(sig_pct)
    out["rx_rate_mbps"] = rx_kbps / 1000.0
    out["tx_rate_mbps"] = tx_kbps / 1000.0
    return out


def classify_dup_forensic(delta_esp_ms: float, wlan_delta: dict = None) -> tuple:
    """Return `(verdict_code, explanation)` proving outbound vs return delay and driver vs airtime."""
    wd = wlan_delta or {}
    d_retry = int(wd.get("d_retry", 0))
    d_ack_fail = int(wd.get("d_ack_fail", 0))
    d_fcs = int(wd.get("d_fcs_err", 0))
    d_tx_fail = int(wd.get("d_tx_fail", 0))
    had_rf_stress = (d_retry > 0 or d_ack_fail > 0 or d_fcs > 0 or d_tx_fail > 0)

    if delta_esp_ms is not None and delta_esp_ms < 3.5:
        if had_rf_stress:
            return (
                "AIRTIME_CCA_OR_RF_RETRIES",
                f"Outbound PC->ESP stalled (orig+retry arrived {delta_esp_ms:.1f}ms apart at ESP) with "
                f"802.11 hardware stress (dRetry={d_retry}, dAckFail={d_ack_fail}, dFCS={d_fcs})",
            )
        if not wd or wd.get("stats_supported") is False:
            return (
                "OUTBOUND_PC_TX_STALL",
                f"Outbound PC->ESP stalled (orig+retry burst {delta_esp_ms:.1f}ms apart at ESP; "
                f"802.11 hardware retry counters unavailable on this Wi-Fi driver)",
            )
        return (
            "PC_DRIVER_TX_FREEZE",
            f"Laptop Wi-Fi held packet before transmitting (orig+retry burst {delta_esp_ms:.1f}ms apart at ESP "
            f"with dRetry=0, dAckFail=0)",
        )
    if delta_esp_ms is not None and delta_esp_ms >= 7.0:
        return (
            "ESP_TO_PC_RETURN_DELAY",
            f"Laptop sent original on time (retry reached ESP {delta_esp_ms:.1f}ms later); "
            f"delay happened on ESP->PC return ACK path",
        )
    if had_rf_stress:
        return (
            "AIRTIME_CCA_OR_RF_RETRIES",
            f"802.11 hardware retries/errors detected (dRetry={d_retry}, dAckFail={d_ack_fail}, dFCS={d_fcs})",
        )
    return (
        "WIFI_JITTER",
        f"Transient Wi-Fi delay (delta_esp={delta_esp_ms:.1f}ms)" if delta_esp_ms is not None else "Transient Wi-Fi delay",
    )


class WlanDiagnosticMonitor:
    """Real-time Windows wlanapi.dll statistics & kernel event monitor."""

    def __init__(self, on_event=None):
        self._on_event = on_event
        self._lock = threading.Lock()
        self._wlan = None
        self._handle = None
        self._iface_guid = None
        self._iface_desc = ""
        self._cb_ref = None
        self._last_stats = None
        self._cached_snap = None
        self._poll_stop = threading.Event()
        self._poll_thread = None
        self._recent_events = collections.deque(maxlen=24)
        self._started = False

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        with self._lock:
            if self._started:
                return True
            wlan = None
            h = None
            cb_registered = False
            try:
                wlan = _bind_wlanapi()
                h_out = wintypes.HANDLE()
                neg = wintypes.DWORD()
                if wlan.WlanOpenHandle(2, None, ctypes.byref(neg), ctypes.byref(h_out)) != 0:
                    return False
                h = h_out

                p_list = ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)()
                if wlan.WlanEnumInterfaces(h, None, ctypes.byref(p_list)) != 0 or not p_list:
                    wlan.WlanCloseHandle(h, None)
                    h = None
                    return False

                try:
                    num = int(p_list.contents.dwNumberOfItems)
                    if num <= 0:
                        wlan.WlanCloseHandle(h, None)
                        h = None
                        return False
                    # Prefer connected interface if multiple exist
                    base_addr = ctypes.addressof(p_list.contents.InterfaceInfo)
                    chosen = None
                    for i in range(num):
                        item = _WLAN_INTERFACE_INFO.from_address(
                            base_addr + i * ctypes.sizeof(_WLAN_INTERFACE_INFO)
                        )
                        if chosen is None or item.isState == _IFACE_STATE_CONNECTED:
                            chosen = item
                            if item.isState == _IFACE_STATE_CONNECTED:
                                break
                    guid = _GUID()
                    ctypes.memmove(ctypes.byref(guid), ctypes.byref(chosen.InterfaceGuid), ctypes.sizeof(_GUID))
                    self._iface_guid = guid
                    self._iface_desc = chosen.strInterfaceDescription
                finally:
                    wlan.WlanFreeMemory(p_list)

                self._wlan = wlan
                self._handle = h
                self._started = True

                # Register kernel ACM + MSM notifications (non-fatal if restricted)
                try:
                    cb = _WLAN_NOTIFY_CB(self._handle_notification)
                    prev_src = wintypes.DWORD()
                    rc_reg = wlan.WlanRegisterNotification(
                        h,
                        _WLAN_NOTIFICATION_SOURCE_ACM | _WLAN_NOTIFICATION_SOURCE_MSM,
                        True,
                        ctypes.cast(cb, ctypes.c_void_p),
                        None,
                        None,
                        ctypes.byref(prev_src),
                    )
                    if rc_reg == 0:
                        self._cb_ref = cb
                        cb_registered = True
                    else:
                        self._cb_ref = None
                except Exception:
                    self._cb_ref = None

                # Capture initial baseline counters & start non-blocking 2s cache poller
                snap = self._query_snapshot_locked()
                self._last_stats = snap
                self._cached_snap = snap
                self._poll_stop.clear()
                t = threading.Thread(target=self._poll_loop, name="WlanDiagPoll", daemon=True)
                self._poll_thread = t
                t.start()
                return True
            except Exception:
                cb_ref = self._cb_ref
                self._handle = None
                self._wlan = None
                self._cb_ref = None
                self._started = False
                if wlan and h:
                    if cb_registered:
                        try:
                            prev_src = wintypes.DWORD()
                            wlan.WlanRegisterNotification(h, 0, True, None, None, None, ctypes.byref(prev_src))
                        except Exception:
                            pass
                    try:
                        wlan.WlanCloseHandle(h, None)
                    except Exception:
                        pass
                _ = cb_ref
                return False

    def _poll_loop(self):
        """Background 2s poller so GUI get_telemetry() never blocks on WlanSvc ioctls."""
        while not self._poll_stop.wait(2.0):
            try:
                snap = self.query_snapshot()
                if snap is not None:
                    self._cached_snap = snap
            except Exception:
                pass

    def get_cached_snapshot(self):
        """Lock-free O(1) read of the latest cached WLAN snapshot for the GUI thread."""
        return self._cached_snap

    def stop(self):
        self._poll_stop.set()
        with self._lock:
            if not self._started:
                return
            self._started = False
            wlan = self._wlan
            h = self._handle
            cb_ref = self._cb_ref  # Keep callback alive in local ref until WlanCloseHandle completes!
            poll_t = self._poll_thread
            self._wlan = None
            self._handle = None
            self._cb_ref = None
            self._poll_thread = None

        # Unregister & close handle OUTSIDE self._lock to avoid deadlock with WLAN callback thread
        if wlan and h:
            try:
                prev_src = wintypes.DWORD()
                wlan.WlanRegisterNotification(h, 0, True, None, None, None, ctypes.byref(prev_src))
            except Exception:
                pass
            try:
                wlan.WlanCloseHandle(h, None)
            except Exception:
                pass
        if poll_t and poll_t.is_alive() and poll_t is not threading.current_thread():
            poll_t.join(timeout=0.5)
        _ = cb_ref

    def _decode_reason_code(self, reason_code: int) -> str:
        if not reason_code:
            return "Normal"
        try:
            wlan = self._wlan
            if wlan:
                buf = ctypes.create_unicode_buffer(256)
                if wlan.WlanReasonCodeToString(int(reason_code), len(buf), buf, None) == 0:
                    txt = buf.value.strip()
                    if txt:
                        return f"{txt} (0x{reason_code:X})"
        except Exception:
            pass
        return f"0x{reason_code:X}"

    def _handle_notification(self, p_data, _ctx):
        try:
            if not p_data:
                return
            nd = p_data.contents
            src = int(nd.NotificationSource)
            code = int(nd.NotificationCode)
            ev_name = None
            detail = ""

            if src == _WLAN_NOTIFICATION_SOURCE_ACM and code in _ACM_CODES:
                ev_name = f"WLAN_ACM_{_ACM_CODES[code]}"
                # WLAN_CONNECTION_NOTIFICATION_DATA: wlanReasonCode (DWORD) is at offset 560 (4+512+36+4+4)
                if code in (11, 21) and nd.pData and nd.dwDataSize >= 564:
                    raw = ctypes.string_at(nd.pData, min(int(nd.dwDataSize), 580))
                    reason = struct.unpack_from("<I", raw, 560)[0]
                    detail = f"Reason: {self._decode_reason_code(reason)}"
            elif src == _WLAN_NOTIFICATION_SOURCE_MSM and code in _MSM_CODES:
                ev_name = f"WLAN_MSM_{_MSM_CODES[code]}"
                if code == 8 and nd.pData and nd.dwDataSize >= 4:
                    sig = ctypes.c_uint32.from_address(nd.pData).value
                    detail = f"Signal={sig}%"
                # WLAN_MSM_NOTIFICATION_DATA: wlanReasonCode (DWORD) is at offset 576 (total struct 580 B)
                elif code in (9, 10) and nd.pData and nd.dwDataSize >= 580:
                    raw = ctypes.string_at(nd.pData, min(int(nd.dwDataSize), 588))
                    reason = struct.unpack_from("<I", raw, 576)[0]
                    detail = f"Reason: {self._decode_reason_code(reason)}"

            if ev_name:
                ts = time.monotonic()
                self._recent_events.append((ts, ev_name, detail))
                if self._on_event:
                    self._on_event(ev_name, detail)
        except Exception:
            pass

    def _query_snapshot_locked(self):
        if not self._started or not self._wlan or not self._handle or not self._iface_guid:
            return None
        wlan = self._wlan
        h = self._handle
        guid = self._iface_guid

        snap = {
            "t": time.monotonic(),
            "iface": self._iface_desc,
            "connected": False,
            "ssid": "",
            "rssi_dbm": None,
            "signal_pct": 0,
            "tx_rate_mbps": 0.0,
            "rx_rate_mbps": 0.0,
            "mac_tx": 0,
            "mac_rx": 0,
            "mac_tx_fail": 0,
            "mac_retry": 0,
            "phy_tx": 0,
            "phy_fail": 0,
            "phy_retry": 0,
            "phy_multi_retry": 0,
            "phy_ack_fail": 0,
            "phy_fcs_err": 0,
            "stats_supported": False,
        }

        # 1. Current connection (SSID, signal%, Tx/Rx PHY rate)
        sz = wintypes.DWORD(0)
        ptr = ctypes.c_void_p()
        if wlan.WlanQueryInterface(h, ctypes.byref(guid), _WLAN_INTF_OPCODE_CURRENT_CONNECTION, None, ctypes.byref(sz), ctypes.byref(ptr), None) == 0 and ptr:
            try:
                raw = ctypes.string_at(ptr.value, sz.value)
                snap.update(parse_wlan_connection_attrs_bytes(raw))
            finally:
                wlan.WlanFreeMemory(ptr)

        # 2. Live RSSI (dBm)
        sz = wintypes.DWORD(0)
        ptr = ctypes.c_void_p()
        if wlan.WlanQueryInterface(h, ctypes.byref(guid), _WLAN_INTF_OPCODE_RSSI, None, ctypes.byref(sz), ctypes.byref(ptr), None) == 0 and ptr:
            try:
                if sz.value >= 4:
                    rssi_val = int(ctypes.c_long.from_address(ptr.value).value)
                    # Some drivers report signed dBm (-100..-10); ignore bogus positive values unless negative
                    if -120 <= rssi_val <= -5:
                        snap["rssi_dbm"] = rssi_val
                    elif snap["signal_pct"] > 0:
                        snap["rssi_dbm"] = int(-100 + (snap["signal_pct"] / 2.0))
            finally:
                wlan.WlanFreeMemory(ptr)
        elif snap["signal_pct"] > 0:
            snap["rssi_dbm"] = int(-100 + (snap["signal_pct"] / 2.0))

        # 3. Hardware 802.11 MAC/PHY statistics
        sz = wintypes.DWORD(0)
        ptr = ctypes.c_void_p()
        if wlan.WlanQueryInterface(h, ctypes.byref(guid), _WLAN_INTF_OPCODE_STATISTICS, None, ctypes.byref(sz), ctypes.byref(ptr), None) == 0 and ptr:
            try:
                raw = ctypes.string_at(ptr.value, sz.value)
                parsed_st = parse_wlan_statistics_bytes(raw)
                snap.update(parsed_st)
                snap["stats_supported"] = bool(
                    (parsed_st["mac_tx"] + parsed_st["phy_tx"] + parsed_st["mac_rx"]) > 0
                )
            finally:
                wlan.WlanFreeMemory(ptr)

        return snap

    def query_snapshot(self):
        with self._lock:
            return self._query_snapshot_locked()

    def snapshot_delta(self):
        """Return live WLAN snapshot plus deltas since the previous snapshot_delta() call."""
        with self._lock:
            cur = self._query_snapshot_locked()
            if not cur:
                return None
            prev = self._last_stats
            self._last_stats = cur
            if not prev:
                return {
                    "connected": cur["connected"],
                    "ssid": cur["ssid"],
                    "rssi_dbm": cur["rssi_dbm"],
                    "signal_pct": cur["signal_pct"],
                    "tx_rate_mbps": cur["tx_rate_mbps"],
                    "rx_rate_mbps": cur["rx_rate_mbps"],
                    "d_tx": 0,
                    "d_retry": 0,
                    "d_ack_fail": 0,
                    "d_tx_fail": 0,
                    "d_fcs_err": 0,
                    "stats_supported": bool(cur.get("stats_supported", False)),
                }
            d_phy_tx = max(0, cur["phy_tx"] - prev["phy_tx"])
            d_mac_tx = max(0, cur["mac_tx"] - prev["mac_tx"])
            d_phy_retry = max(0, (cur["phy_retry"] + cur["phy_multi_retry"]) - (prev["phy_retry"] + prev["phy_multi_retry"]))
            d_phy_fail = max(0, cur["phy_fail"] - prev["phy_fail"])
            return {
                "connected": cur["connected"],
                "ssid": cur["ssid"],
                "rssi_dbm": cur["rssi_dbm"],
                "signal_pct": cur["signal_pct"],
                "tx_rate_mbps": cur["tx_rate_mbps"],
                "rx_rate_mbps": cur["rx_rate_mbps"],
                "d_tx": d_phy_tx or d_mac_tx,
                "d_retry": d_phy_retry,
                "d_ack_fail": max(0, cur["phy_ack_fail"] - prev["phy_ack_fail"]),
                "d_tx_fail": d_phy_fail,
                "d_fcs_err": max(0, cur["phy_fcs_err"] - prev["phy_fcs_err"]),
                "stats_supported": bool(cur.get("stats_supported", False)),
            }

    def get_recent_events(self, max_age_s: float = 15.0):
        now = time.monotonic()
        return [(now - ts, name, det) for ts, name, det in list(self._recent_events) if (now - ts) <= max_age_s]
