"""Native C++ ESP8266 Firmware Test Harness (tests/native_esp_harness.py).

Compiles the actual production `esp_firmware/src/main.cpp` into a 64-bit Windows
shared library using MinGW-W64 `g++` and exposes a clean Python wrapper via `ctypes`.
Every call in this harness executes the real C++ code in `esp_firmware/src/main.cpp`.
"""

import os
import shutil
import socket
import struct
import ctypes
import subprocess

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_VERSION_FILE = os.path.join(_PROJECT_ROOT, "VERSION")
_MOCK_SDK_DIR = os.path.join(_TESTS_DIR, "mock_sdk")
_WRAPPER_CPP = os.path.join(_MOCK_SDK_DIR, "esp_native_wrapper.cpp")
_MAIN_CPP = os.path.join(_PROJECT_ROOT, "esp_firmware", "src", "main.cpp")
_BASE_DLL = os.path.join(_MOCK_SDK_DIR, "esp_firmware_native.dll")


def _find_gpp() -> str:
    """Locate MinGW-W64 g++.exe on the system."""
    candidates = [
        shutil.which("g++"),
        r"C:\Program Files\CodeBlocks\MinGW\bin\g++.exe",
        r"C:\MinGW\bin\g++.exe",
        r"C:\msys64\mingw64\bin\g++.exe",
        r"C:\msys64\ucrt64\bin\g++.exe",
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise RuntimeError("Could not find g++.exe to compile esp_firmware/src/main.cpp")


def ensure_native_firmware_dll() -> str:
    """Compile `esp_firmware/src/main.cpp` into `_BASE_DLL` if out-of-date, and return a loadable copy."""
    sources = [
        _VERSION_FILE,
        _MAIN_CPP,
        _WRAPPER_CPP,
        os.path.join(_MOCK_SDK_DIR, "Arduino.h"),
        os.path.join(_MOCK_SDK_DIR, "EEPROM.h"),
        os.path.join(_MOCK_SDK_DIR, "ESP8266WiFi.h"),
        os.path.join(_MOCK_SDK_DIR, "Updater.h"),
        os.path.join(_MOCK_SDK_DIR, "WiFiUdp.h"),
        os.path.join(_MOCK_SDK_DIR, "user_interface.h"),
        os.path.join(_MOCK_SDK_DIR, "lwip", "udp.h"),
    ]
    newest_src = max(os.path.getmtime(p) for p in sources if os.path.exists(p))
    need_build = (not os.path.isfile(_BASE_DLL)) or (os.path.getmtime(_BASE_DLL) < newest_src)

    if need_build:
        fw_ver = "6.5.0"
        if os.path.isfile(_VERSION_FILE):
            with open(_VERSION_FILE, "r", encoding="utf-8") as f:
                fw_ver = f.read().strip() or fw_ver
        gpp = _find_gpp()
        gpp_dir = os.path.dirname(gpp)
        env = os.environ.copy()
        env["PATH"] = gpp_dir + os.pathsep + env.get("PATH", "")
        cmd = [
            gpp,
            "-O2",
            "-shared",
            "-std=c++17",
            f'-DFIRMWARE_VERSION="{fw_ver}"',
            f"-I{_MOCK_SDK_DIR}",
            _WRAPPER_CPP,
            "-o",
            _BASE_DLL,
            "-static-libgcc",
            "-static-libstdc++",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=_PROJECT_ROOT)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to compile esp_firmware/src/main.cpp:\n{res.stderr}")

    return _BASE_DLL


def ip_to_u32_le(ip_str: str) -> int:
    packed = socket.inet_aton(ip_str)
    return struct.unpack("<I", packed)[0]


def u32_le_to_ip(val: int) -> str:
    return socket.inet_ntoa(struct.pack("<I", val & 0xFFFFFFFF))


class NativeEspFirmware:
    """Direct ctypes interface to the compiled `esp_firmware/src/main.cpp` state machine."""

    _dll_instance = None

    @classmethod
    def _get_dll(cls):
        if cls._dll_instance is None:
            dll_path = ensure_native_firmware_dll()
            gpp_dir = os.path.dirname(_find_gpp())
            if hasattr(os, "add_dll_directory") and os.path.isdir(gpp_dir):
                os.add_dll_directory(gpp_dir)
            lib = ctypes.CDLL(dll_path)

            lib.fw_init.argtypes = []
            lib.fw_init.restype = None

            lib.fw_set_time_us.argtypes = [ctypes.c_ulong]
            lib.fw_set_time_us.restype = None

            lib.fw_set_clocks.argtypes = [ctypes.c_ulong, ctypes.c_ulong]
            lib.fw_set_clocks.restype = None

            lib.fw_advance_time_us.argtypes = [ctypes.c_ulong]
            lib.fw_advance_time_us.restype = None

            lib.fw_get_micros.argtypes = []
            lib.fw_get_micros.restype = ctypes.c_ulong

            lib.fw_get_millis.argtypes = []
            lib.fw_get_millis.restype = ctypes.c_ulong

            lib.fw_get_last_delay_us.argtypes = []
            lib.fw_get_last_delay_us.restype = ctypes.c_ulong

            lib.fw_get_total_delay_us.argtypes = []
            lib.fw_get_total_delay_us.restype = ctypes.c_ulong

            lib.fw_step.argtypes = []
            lib.fw_step.restype = None

            lib.fw_push_udp_rx.argtypes = [
                ctypes.c_uint32,
                ctypes.c_uint16,
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_int,
            ]
            lib.fw_push_udp_rx.restype = None

            lib.fw_pop_udp_tx.argtypes = [
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint16),
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_int,
            ]
            lib.fw_pop_udp_tx.restype = ctypes.c_int

            lib.fw_push_uart_rx.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_int]
            lib.fw_push_uart_rx.restype = None

            lib.fw_get_uart_rx_avail.argtypes = []
            lib.fw_get_uart_rx_avail.restype = ctypes.c_int

            lib.fw_pop_uart_wire_tx.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_int]
            lib.fw_pop_uart_wire_tx.restype = ctypes.c_int

            lib.fw_drain_hw_tx_fifo.argtypes = [ctypes.c_int]
            lib.fw_drain_hw_tx_fifo.restype = None

            lib.fw_set_hw_tx_fifo_cap.argtypes = [ctypes.c_int]
            lib.fw_set_hw_tx_fifo_cap.restype = None

            lib.fw_get_uart_tx_ring_count.argtypes = []
            lib.fw_get_uart_tx_ring_count.restype = ctypes.c_int

            lib.fw_get_hw_tx_fifo_count.argtypes = []
            lib.fw_get_hw_tx_fifo_count.restype = ctypes.c_int

            lib.fw_get_uart_tx_space.argtypes = []
            lib.fw_get_uart_tx_space.restype = ctypes.c_int

            lib.fw_get_baud_rate.argtypes = []
            lib.fw_get_baud_rate.restype = ctypes.c_uint32

            lib.fw_get_data_bits.argtypes = []
            lib.fw_get_data_bits.restype = ctypes.c_uint8

            lib.fw_get_parity.argtypes = []
            lib.fw_get_parity.restype = ctypes.c_uint8

            lib.fw_get_stop_bits.argtypes = []
            lib.fw_get_stop_bits.restype = ctypes.c_uint8

            lib.fw_get_tx_next_seq.argtypes = []
            lib.fw_get_tx_next_seq.restype = ctypes.c_uint16

            lib.fw_get_rx_expected_seq.argtypes = []
            lib.fw_get_rx_expected_seq.restype = ctypes.c_uint16

            lib.fw_is_session_active.argtypes = []
            lib.fw_is_session_active.restype = ctypes.c_int

            lib.fw_get_active_tx_window_count.argtypes = []
            lib.fw_get_active_tx_window_count.restype = ctypes.c_int

            lib.fw_send_ctrl_command.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
            lib.fw_send_ctrl_command.restype = None

            lib.fw_set_scan_delay_ticks.argtypes = [ctypes.c_int]
            lib.fw_set_scan_delay_ticks.restype = None

            lib.fw_is_ctrl_scan_pending.argtypes = []
            lib.fw_is_ctrl_scan_pending.restype = ctypes.c_int

            lib.fw_push_ctrl_rx.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_int]
            lib.fw_push_ctrl_rx.restype = None

            lib.fw_pop_ctrl_tx.argtypes = [ctypes.c_char_p, ctypes.c_int]
            lib.fw_pop_ctrl_tx.restype = ctypes.c_int

            lib.fw_get_configured_sta_gw.argtypes = []
            lib.fw_get_configured_sta_gw.restype = ctypes.c_uint32

            lib.fw_get_saved_sta_gw.argtypes = []
            lib.fw_get_saved_sta_gw.restype = ctypes.c_uint32

            lib.fw_reinit_from_eeprom.argtypes = []
            lib.fw_reinit_from_eeprom.restype = None

            lib.fw_get_phy_powerup_option.argtypes = []
            lib.fw_get_phy_powerup_option.restype = ctypes.c_uint8

            lib.fw_get_phy_rfoption.argtypes = []
            lib.fw_get_phy_rfoption.restype = ctypes.c_uint8

            lib.fw_get_phy_freq_trace_enabled.argtypes = []
            lib.fw_get_phy_freq_trace_enabled.restype = ctypes.c_int

            lib.fw_get_phy_tpw_vdd33.argtypes = []
            lib.fw_get_phy_tpw_vdd33.restype = ctypes.c_uint16

            lib.fw_get_phy_max_tpw.argtypes = []
            lib.fw_get_phy_max_tpw.restype = ctypes.c_uint8

            lib.fw_get_phy_tpw_vdd33_calls.argtypes = []
            lib.fw_get_phy_tpw_vdd33_calls.restype = ctypes.c_uint32

            lib.fw_get_fixed_rate_mask.argtypes = []
            lib.fw_get_fixed_rate_mask.restype = ctypes.c_uint8

            lib.fw_get_fixed_rate_val.argtypes = []
            lib.fw_get_fixed_rate_val.restype = ctypes.c_uint8

            lib.fw_get_rate_limit_mode.argtypes = []
            lib.fw_get_rate_limit_mode.restype = ctypes.c_uint8

            lib.fw_get_limit_rate_mask.argtypes = []
            lib.fw_get_limit_rate_mask.restype = ctypes.c_uint8

            lib.fw_get_set_phy_mode_calls.argtypes = []
            lib.fw_get_set_phy_mode_calls.restype = ctypes.c_uint32

            lib.fw_get_adc_mode.argtypes = []
            lib.fw_get_adc_mode.restype = ctypes.c_int

            lib.fw_set_mock_vcc_raw.argtypes = [ctypes.c_uint16]
            lib.fw_set_mock_vcc_raw.restype = None

            lib.fw_set_pll_freq_diag.argtypes = [
                ctypes.c_int16, ctypes.c_int16, ctypes.c_int16, ctypes.c_int16
            ]
            lib.fw_set_pll_freq_diag.restype = None

            lib.fw_set_rf_telemetry.argtypes = [
                ctypes.c_int8, ctypes.c_int16,
                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
            ]
            lib.fw_set_rf_telemetry.restype = None

            lib.fw_get_data_udp_tos.argtypes = []
            lib.fw_get_data_udp_tos.restype = ctypes.c_uint8
            lib.fw_get_sup_rate_min.argtypes = []
            lib.fw_get_sup_rate_min.restype = ctypes.c_uint8
            lib.fw_get_sup_rate_max.argtypes = []
            lib.fw_get_sup_rate_max.restype = ctypes.c_uint8
            lib.fw_get_force_ack6m.argtypes = []
            lib.fw_get_force_ack6m.restype = ctypes.c_int
            lib.fw_get_mac_retry_limit.argtypes = []
            lib.fw_get_mac_retry_limit.restype = ctypes.c_uint8
            lib.fw_get_ac_param_packed.argtypes = []
            lib.fw_get_ac_param_packed.restype = ctypes.c_uint32
            lib.fw_get_softap_beacon_ms.argtypes = []
            lib.fw_get_softap_beacon_ms.restype = ctypes.c_int
            lib.fw_set_fallback_ap.argtypes = [ctypes.c_int]
            lib.fw_set_fallback_ap.restype = None
            lib.fw_is_fallback_ap.argtypes = []
            lib.fw_is_fallback_ap.restype = ctypes.c_int
            lib.fw_set_active_wifi_mode.argtypes = [ctypes.c_uint8]
            lib.fw_set_active_wifi_mode.restype = None
            lib.fw_set_mock_scan_ssid.argtypes = [ctypes.c_char_p]
            lib.fw_set_mock_scan_ssid.restype = None
            lib.fw_get_scan_start_count.argtypes = []
            lib.fw_get_scan_start_count.restype = ctypes.c_int
            lib.fw_get_esp_was_reset.argtypes = []
            lib.fw_get_esp_was_reset.restype = ctypes.c_int
            lib.fw_clear_esp_was_reset.argtypes = []
            lib.fw_clear_esp_was_reset.restype = None
            lib.fw_get_restart_scheduled.argtypes = []
            lib.fw_get_restart_scheduled.restype = ctypes.c_int
            lib.fw_get_restart_delay_ms.argtypes = []
            lib.fw_get_restart_delay_ms.restype = ctypes.c_ulong
            lib.fw_get_hw_phy_mode.argtypes = []
            lib.fw_get_hw_phy_mode.restype = ctypes.c_int

            lib.fw_loop.argtypes = []
            lib.fw_loop.restype = None

            cls._dll_instance = lib
        return cls._dll_instance

    def __init__(self):
        self.lib = self._get_dll()
        self.reset()

    def reset(self):
        self.lib.fw_init()

    def set_time_ms(self, ms: float):
        self.lib.fw_set_time_us(int(ms * 1000.0))

    def set_clocks(self, ms: int, us: int):
        self.lib.fw_set_clocks(int(ms) & 0xFFFFFFFF, int(us) & 0xFFFFFFFF)

    def advance_time_ms(self, delta_ms: float):
        self.lib.fw_advance_time_us(int(delta_ms * 1000.0))

    def advance_time_us(self, delta_us: int):
        self.lib.fw_advance_time_us(int(delta_us))

    @property
    def millis(self) -> int:
        return self.lib.fw_get_millis()

    @property
    def micros(self) -> int:
        return self.lib.fw_get_micros()

    @property
    def last_delay_us(self) -> int:
        return self.lib.fw_get_last_delay_us()

    @property
    def baud_rate(self) -> int:
        return self.lib.fw_get_baud_rate()

    @property
    def data_bits(self) -> int:
        return self.lib.fw_get_data_bits()

    @property
    def parity(self) -> str:
        return chr(self.lib.fw_get_parity())

    @property
    def stop_bits(self) -> int:
        return self.lib.fw_get_stop_bits()

    @property
    def tx_next_seq(self) -> int:
        return self.lib.fw_get_tx_next_seq()

    @property
    def rx_expected_seq(self) -> int:
        return self.lib.fw_get_rx_expected_seq()

    @property
    def session_active(self) -> bool:
        return bool(self.lib.fw_is_session_active())

    @property
    def active_tx_window_count(self) -> int:
        return self.lib.fw_get_active_tx_window_count()

    @property
    def uart_tx_ring_count(self) -> int:
        return self.lib.fw_get_uart_tx_ring_count()

    @property
    def uart_tx_space(self) -> int:
        return self.lib.fw_get_uart_tx_space()

    @property
    def uart_rx_avail(self) -> int:
        return self.lib.fw_get_uart_rx_avail()

    def step(self):
        self.lib.fw_step()

    def push_udp_rx(self, datagram: bytes, ip: str = "127.0.0.1", port: int = 55000):
        buf = (ctypes.c_uint8 * len(datagram)).from_buffer_copy(datagram)
        self.lib.fw_push_udp_rx(ip_to_u32_le(ip), port, buf, len(datagram))

    def pop_udp_tx(self):
        """Pop a single outgoing UDP datagram as `(ip_str, port, bytes)` or `None`."""
        ip_le = ctypes.c_uint32(0)
        port = ctypes.c_uint16(0)
        buf = (ctypes.c_uint8 * 2048)()
        n = self.lib.fw_pop_udp_tx(ctypes.byref(ip_le), ctypes.byref(port), buf, 2048)
        if n < 0:
            return None
        return u32_le_to_ip(ip_le.value), port.value, bytes(buf[:n])

    def pop_all_udp_tx(self):
        pkts = []
        while True:
            item = self.pop_udp_tx()
            if item is None:
                break
            pkts.append(item)
        return pkts

    def push_uart_rx(self, data: bytes):
        """Simulate the physical ECU sending serial bytes into the ESP8266 UART RX pin."""
        if not data:
            return
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        self.lib.fw_push_uart_rx(buf, len(data))

    def pop_uart_wire_tx(self) -> bytes:
        """Read all bytes transmitted by the ESP8266 out of its physical UART TX pin to the ECU."""
        out = bytearray()
        buf = (ctypes.c_uint8 * 4096)()
        while True:
            n = self.lib.fw_pop_uart_wire_tx(buf, 4096)
            if n <= 0:
                break
            out.extend(bytes(buf[:n]))
        return bytes(out)

    def drain_hw_tx_fifo(self, nbytes: int = 128):
        """Simulate physical UART wire shifting `nbytes` out of the 128B hardware TX FIFO."""
        self.lib.fw_drain_hw_tx_fifo(nbytes)

    def set_hw_tx_fifo_cap(self, cap: int):
        self.lib.fw_set_hw_tx_fifo_cap(cap)

    def send_ctrl_command(self, cmd: str) -> str:
        out = ctypes.create_string_buffer(2048)
        self.lib.fw_send_ctrl_command(cmd.encode("ascii"), out, 2048)
        return out.value.decode("ascii", errors="replace")

    def set_scan_delay_ticks(self, ticks: int):
        self.lib.fw_set_scan_delay_ticks(int(ticks))

    @property
    def ctrl_scan_pending(self) -> bool:
        return bool(self.lib.fw_is_ctrl_scan_pending())

    def push_ctrl_rx(self, data: bytes):
        if not data:
            return
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
        self.lib.fw_push_ctrl_rx(buf, len(data))

    def pop_ctrl_tx(self) -> str:
        out = ctypes.create_string_buffer(4096)
        self.lib.fw_pop_ctrl_tx(out, 4096)
        return out.value.decode("ascii", errors="replace")

    @property
    def configured_sta_gw(self) -> str:
        return u32_le_to_ip(self.lib.fw_get_configured_sta_gw())

    @property
    def saved_sta_gw(self) -> str:
        return u32_le_to_ip(self.lib.fw_get_saved_sta_gw())

    def reinit_from_eeprom(self):
        self.lib.fw_reinit_from_eeprom()

    @property
    def phy_powerup_option(self) -> int:
        return int(self.lib.fw_get_phy_powerup_option())

    @property
    def phy_rfoption(self) -> int:
        return int(self.lib.fw_get_phy_rfoption())

    @property
    def phy_freq_trace_enabled(self) -> bool:
        return bool(self.lib.fw_get_phy_freq_trace_enabled())

    @property
    def phy_tpw_vdd33(self) -> int:
        return int(self.lib.fw_get_phy_tpw_vdd33())

    @property
    def phy_max_tpw(self) -> int:
        return int(self.lib.fw_get_phy_max_tpw())

    @property
    def phy_tpw_vdd33_calls(self) -> int:
        return int(self.lib.fw_get_phy_tpw_vdd33_calls())

    @property
    def fixed_rate_mask(self) -> int:
        return int(self.lib.fw_get_fixed_rate_mask())

    @property
    def fixed_rate_val(self) -> int:
        return int(self.lib.fw_get_fixed_rate_val())

    @property
    def rate_limit_mode(self) -> int:
        return int(self.lib.fw_get_rate_limit_mode())

    @property
    def limit_rate_mask(self) -> int:
        return int(self.lib.fw_get_limit_rate_mask())

    @property
    def set_phy_mode_calls(self) -> int:
        return int(self.lib.fw_get_set_phy_mode_calls())

    @property
    def adc_mode(self) -> int:
        return int(self.lib.fw_get_adc_mode())

    def set_mock_vcc_raw(self, raw: int):
        self.lib.fw_set_mock_vcc_raw(int(raw) & 0xFFFF)

    def set_pll_freq_diag(self, pll_off: int, filt: int, sta_raw: int = 0, ap_raw: int = 0):
        self.lib.fw_set_pll_freq_diag(int(pll_off), int(filt), int(sta_raw), int(ap_raw))

    def set_rf_telemetry(self, ap_rssi: int, nf_qdb: int, mac_ok: int = 0, mac_ackto: int = 0, mac_coll: int = 0, mac_err: int = 0):
        self.lib.fw_set_rf_telemetry(
            int(ap_rssi), int(nf_qdb),
            int(mac_ok) & 0xFFFFFFFF, int(mac_ackto) & 0xFFFFFFFF,
            int(mac_coll) & 0xFFFFFFFF, int(mac_err) & 0xFFFFFFFF,
        )

    @property
    def data_udp_tos(self) -> int:
        return int(self.lib.fw_get_data_udp_tos())

    @property
    def sup_rate_range(self):
        return (int(self.lib.fw_get_sup_rate_min()), int(self.lib.fw_get_sup_rate_max()))

    @property
    def force_ack6m(self) -> bool:
        return bool(self.lib.fw_get_force_ack6m())

    @property
    def mac_retry_limit(self) -> int:
        return int(self.lib.fw_get_mac_retry_limit())

    @property
    def ac_param(self):
        p = int(self.lib.fw_get_ac_param_packed())
        return ((p >> 24) & 0xFF, (p >> 16) & 0xFF, (p >> 8) & 0xFF, p & 0xFF)

    @property
    def softap_beacon_ms(self) -> int:
        return int(self.lib.fw_get_softap_beacon_ms())

    def set_fallback_ap(self, enabled: bool):
        self.lib.fw_set_fallback_ap(1 if enabled else 0)

    @property
    def is_fallback_ap(self) -> bool:
        return bool(self.lib.fw_is_fallback_ap())

    def set_active_wifi_mode(self, mode: int):
        self.lib.fw_set_active_wifi_mode(int(mode) & 0xFF)

    def set_mock_scan_ssid(self, ssid: str):
        self.lib.fw_set_mock_scan_ssid(ssid.encode("utf-8"))

    @property
    def scan_start_count(self) -> int:
        return int(self.lib.fw_get_scan_start_count())

    @property
    def esp_was_reset(self) -> bool:
        return bool(self.lib.fw_get_esp_was_reset())

    def clear_esp_was_reset(self):
        self.lib.fw_clear_esp_was_reset()

    @property
    def restart_scheduled(self) -> bool:
        return bool(self.lib.fw_get_restart_scheduled())

    @property
    def restart_delay_ms(self) -> int:
        return int(self.lib.fw_get_restart_delay_ms())

    @property
    def hw_phy_mode(self) -> int:
        return int(self.lib.fw_get_hw_phy_mode())

    def loop_once(self):
        self.lib.fw_loop()
