"""BridgeEngine: High-performance ULL-RUDP serial-to-ESP bridge coordinator."""

import sys
import time
import threading
import queue
import collections
import logging
import serial
import socket
import ctypes
from ctypes import wintypes
import log_helpers
from log_helpers import format_hex_snippet

# Import core protocol & OS helpers
from core.protocol import (
    BRIDGE_VERSION,
    ESP_HOST,
    DATA_PORT,
    COM_PORT,
    RECONNECT_DELAY,
    ULL_MAGIC,
    PKT_SYN,
    PKT_SYN_ACK,
    PKT_DATA,
    PKT_ACK,
    PKT_PING,
    PKT_PONG,
    PKT_UART_SET,
    PKT_UART_ACK,
    PKT_RST,
    FLAG_NONE,
    FLAG_NACK,
    FLAG_STRICT_MODE,
    FLAG_STRICT_ABORT,
    FLAG_FAST_UART,
    FLAG_RETRY_MASK,
    FLAG_DUP_ACK,
    STRICT_ABORT_RX_GAP,
    STRICT_ABORT_GROSS_DESYNC,
    STRICT_ABORT_TX_EXPIRE,
    STRICT_ABORT_UART_OVERRUN,
    STRICT_ABORT_SERIAL_DROP,
    STRICT_ABORT_LINK_DEAD,
    STRICT_ABORT_REASONS,
    ULL_HEADER_STRUCT,
    UART_CFG_STRUCT,
    UART_CFG_V2_STRUCT,
    UART_CTL_PURGE_RX,
    PING_PAYLOAD_STRUCT,
    PONG_TELEM_STRUCT,
    PONG_RF_TELEM_STRUCT,
    PONG_HEALTH_TELEM_STRUCT,
    PONG_FULL_TELEM_STRUCT,
    DUP_ACK_TELEM_STRUCT,
    MAX_UDP_PAYLOAD,
    MAX_REDUNDANT_LEN,
    TX_WINDOW_HIGH,
    ARQ_RTO_MAX_S,
    NACK_MIN_INTERVAL_S,
    KEEPALIVE_IDLE_S,
    LINK_DEAD_TIMEOUT,
    RTT_SPIKE_LOG_MS,
    ESP_BAUD_MIN,
    ESP_BAUD_MAX,
    ESP_BYTESIZES,
    ESP_PARITIES,
    ESP_STOPBITS,
    seq_diff,
    compute_arq_rto,
)

import config
from config import (
    SERIAL_DELIVERY_QUEUE_MAXSIZE,
    DESYNC_GAP_TIMEOUT_S_DEFAULT,
    DESYNC_GAP_MIN_MS,
    DESYNC_GAP_MAX_MS,
    GROSS_DESYNC_DIFF,
    HEARTBEAT_STEP_S,
    PING_FORCE_INTERVAL_S,
    PING_TELEM_REFRESH_S,
    ESP_HEAP_WARN_BYTES,
    ESP_HEAP_CRIT_BYTES,
    ESP_HEAP_RECOVER_BYTES,
    ESP_HEAP_BLK_WARN_BYTES,
    ESP_HEAP_BLK_CRIT_BYTES,
    ESP_HEAP_BLK_RECOVER_BYTES,
    SERIAL_PORT_TIMEOUT_S,
    SERIAL_READ_TIMEOUT_MS,
    SERIAL_WRITE_TIMEOUT_MS,
    SERIAL_WRITE_MULTIPLIER_MS,
    SERIAL_WRITE_MAX_TIMEOUT_MS,
    SERIAL_STALL_LOG_INTERVAL_S,
    SERIAL_WRITE_STALE_S,
    PYTHON_SWITCH_INTERVAL_S,
    SYN_RETRY_INTERVAL_S,
    SYN_MAX_RETRIES,
    UART_SET_RESEND_DELAY_S,
    UART_SET_MAX_RESENDS,
    IOCTL_SERIAL_LSRMST_INSERT,
)

from core.win32_utils import (
    OVERLAPPED,
    set_process_high_priority,
    set_thread_high_priority,
    protect_process_from_paging,
    release_execution_state,
    enable_high_resolution_timer,
    disable_high_resolution_timer,
    configure_port_timeouts,
    purge_serial_tx,
    purge_comm_all,
    write_overlapped,
    _discard_thread_overlapped_event,
    configure_low_latency_udp_socket,
    _kernel32,
)
from core.wlan_diag import WlanDiagnosticMonitor, classify_dup_forensic

from core.com0com_parser import InBandParser

from core.esp_control import (
    format_esp_status_report,
    discover_esp,
    send_esp_control_command,
    scan_esp_networks,
)

logger = logging.getLogger(__name__)


class BridgeEngine:
    """High-performance ULL-RUDP bridge between a COM port and the ESP-01S.

    - UDP Port 23: Real-time ULL-RUDP data, in-sequence baud sync (PKT_UART_SET),
      piggybacked N-1 loss recovery, 12ms Fast-ARQ, and 100ms keep-alive (PKT_PING/PONG).
    - TCP Port 24: Out-of-band admin queries, Wi-Fi scans, and 300 KB OTA flashing.
    """

    compute_arq_rto = staticmethod(compute_arq_rto)

    def __init__(self, log_callback=None, serial_port=COM_PORT, use_com0com=True,
                 com_setting_policy='force', parity_policy='N', bytesize_policy=8,
                 stopbits_policy=1, baud_range=(ESP_BAUD_MIN, ESP_BAUD_MAX), force_settings=None,
                 whitelist_settings=None, logger=None, esp_host=None,
                 auto_discover=True, on_esp_discovered=None, on_esp_status=None,
                 on_telemetry=None, **kwargs):
        _ = log_callback  # Retained for positional signature compatibility
        self.serial_port = serial_port
        self.use_com0com = use_com0com
        self.com_setting_policy = com_setting_policy
        self.parity_policy = parity_policy
        self.bytesize_policy = bytesize_policy
        self.stopbits_policy = stopbits_policy
        self.baud_range = baud_range
        self.force_settings = force_settings or {}
        self.whitelist_settings = whitelist_settings or {}
        self.logger = logger or logging.getLogger('tuning_bridge')
        self.esp_host = esp_host or ESP_HOST
        self.auto_discover = auto_discover
        self.on_esp_discovered = on_esp_discovered
        self.on_esp_status = on_esp_status or kwargs.get('on_esp_status')
        self.on_session_connected = kwargs.get('on_session_connected')
        self.on_telemetry = on_telemetry

        self.shutdown_event = threading.Event()
        self.ser = None
        self.parser = None

        # Thread synchronization
        self._stop_lock = threading.Lock()
        self._serial_lock = threading.Lock()
        self._udp_lock = threading.Lock()
        self._ctrl_lock = threading.Lock()
        self._parser_lock = threading.Lock()
        self._is_stopped = False
        self._main_thread_ref = None
        self._tx_thread_ref = None
        self._rx_thread_ref = None
        self._hb_thread_ref = None
        self._serial_delivery_thread_ref = None
        self._serial_stop_event = threading.Event()

        # Active UDP socket & session state
        self.sock = None
        self._target_addr = (self.esp_host, DATA_PORT)
        self._session_down = threading.Event()
        self._session_stop = threading.Event()
        self._connected = threading.Event()
        self._fast_reconnect = False
        self._last_drop_log = 0.0
        self._initial_status_fetched = False
        self._ser_tx_stalled = False
        self._last_ser_stall_log = 0.0

        # Asynchronous Serial Delivery Queue (M2 / Requirement R2)
        self._serial_tx_queue = queue.Queue(maxsize=SERIAL_DELIVERY_QUEUE_MAXSIZE)

        # ULL-RUDP Sequence & Sliding Window State
        self._tx_next_seq = 1
        self._rx_expected_seq = 1
        self._tx_window = {}
        self._rx_reorder_buf = {}
        self._desync_gap_timeout_s = DESYNC_GAP_TIMEOUT_S_DEFAULT
        self._rx_reorder_gap_start = 0.0
        self._rx_reorder_gap_seq = 1
        self._last_sent_data_seq = None
        self._last_sent_data_payload = b""

        # Confirmed settings cache
        self._confirmed_settings = None

        # Liveness & Telemetry trackers
        self._telem_lock = threading.Lock()
        self._rtt_window = collections.deque(maxlen=1500)   # (t_mono, rtt_ms, had_retry) bounded rolling 60s
        self._graph_events = collections.deque(maxlen=300)  # (t_mono, rtt_ms, tag) rolling 60s
        self._telem_cache_t = 0.0
        self._telem_cache_n = -1
        self._telem_cache_stats = None
        self._last_telem_cb_t = 0.0
        self._last_traffic_time = 0.0
        self._last_alive_time = 0.0
        self._ping_send_times = {}
        self.last_rtt_ms = 0.0
        self.avg_rtt_ms = 0.0
        self.max_rtt_ms = 0.0
        self.adaptive_arq_enabled = bool(kwargs.get('adaptive_arq_enabled', True))
        self._srtt_s = 0.004
        self._rttvar_s = 0.0015
        self._adaptive_base_rto_s = 0.012
        self.arq_retries = 0
        self.esp_arq_retries = 0
        self.dup_acks = 0
        self.fec_recoveries = 0
        self.tx_packets_total = 0
        self.rx_packets_total = 0
        self.esp_vcc_mv = 0
        self.esp_vcc_min_mv = 0
        self.esp_free_heap = 0
        self.esp_min_heap = 0
        self.esp_max_free_block = 0
        self.esp_rx_overruns = 0
        self._esp_rx_overruns_last_raw = None
        self.strict_mode = bool(kwargs.get('strict_mode', False))
        self.strict_mode_confirmed = False
        self.strict_aborted = False
        self.strict_abort_reason = None
        self.on_strict_abort = kwargs.get('on_strict_abort')
        self._strict_abort_lock = threading.Lock()
        self.esp_rssi_dbm = None
        self.esp_noise_dbm = None
        self.esp_mac_tx_ok = 0
        self.esp_mac_ack_to = 0
        self.esp_mac_coll = 0
        self._esp_mac_last_raw = None
        self._vcc_sag_warned = False
        self._heap_warn_level = 0
        self._heap_min_warned = False
        self.last_dup_esp_delta_ms = None
        self._last_forensic_log_t = 0.0
        self._session_connected_mono = 0.0
        self._recent_dup_times = collections.deque(maxlen=12)
        self.log_hex_traffic = bool(kwargs.get('log_hex_traffic', True))
        self.verbose_logging = bool(kwargs.get('verbose_logging', False))
        # Independent non-blocking raw hex + UART framing disk recorder (decoupled from GUI Pause)
        self._data_capture = kwargs.get('data_capture')
        self._last_wlan_poll_t = 0.0
        self._cached_wlan_snap = None
        self._enable_wlan_diag = bool(kwargs.get('enable_wlan_diag', "unittest" not in sys.modules))
        self._wlan_diag = WlanDiagnosticMonitor(on_event=self._on_wlan_kernel_event) if self._enable_wlan_diag else None

        # Session Health Scorecard (surfaces silent micro-anomalies at stop & in telemetry)
        self._session_start_mono = 0.0
        self.health_seq_skips = 0
        self.health_serial_drops = 0
        self.health_os_stalls = 0
        self.health_session_drops = 0
        self.health_io_errors = 0
        self.health_scan_bursts = 0
        self.health_rx_freezes = 0
        self.health_pm_stalls = 0
        self.health_low_ram_alerts = 0
        self.health_rx_overruns = 0
        self.health_strict_aborts = 0

        # Real-time RF/NIC Anomaly Detectors (off-channel scan, RX freeze, power-save wakeup)
        self._last_tx_data_perf = 0.0
        self._last_big_stall = None
        self._recent_outbound_stalls = collections.deque(maxlen=12)
        self._last_scan_warn_t = 0.0
        self._last_rx_freeze_warn_t = 0.0
        self._last_pm_warn_t = 0.0

        # App session state & write generation
        self._app_open = None            # None=unknown (deliver), True=open, False=closed (discard ESP->PC)
        self._write_gen = 0              # incremented on every purge; invalidates queued/in-flight serial chunks
        self._rx_discard_until_seq = None   # PC->ESP seq of last UART_SET(PURGE_RX); older ack data is stale
        self._uart_pending = None        # dict(seq, settings, t_cum_acked, resends) for in-flight UART_SET
        self._last_ack_progress = 0.0    # perf_counter() of last cumulative peer ack advance

        # Microsecond Packet Timeline & Flight Recorder
        self.on_timeline_event = kwargs.get('on_timeline_event')
        self._flight_recorder = collections.deque(maxlen=2048)
        self._last_ser_rx_perf = 0.0

    @property
    def desync_gap_timeout_s(self) -> float:
        """Sequence desynchronization gap recovery timeout in seconds (default: 0.250s)."""
        return self._desync_gap_timeout_s

    @desync_gap_timeout_s.setter
    def desync_gap_timeout_s(self, value: float):
        try:
            val = float(value)
            min_s = DESYNC_GAP_MIN_MS / 1000.0
            max_s = DESYNC_GAP_MAX_MS / 1000.0
            self._desync_gap_timeout_s = max(min_s, min(max_s, val))
        except (ValueError, TypeError):
            self._desync_gap_timeout_s = DESYNC_GAP_TIMEOUT_S_DEFAULT

    def _record_timeline(self, event_type: str, t_perf: float = None, **fields):
        """Record a microsecond-timestamped packet lifecycle event into the ring buffer."""
        rec = {'t': time.perf_counter() if t_perf is None else t_perf, 'event': event_type}
        rec.update(fields)
        self._flight_recorder.append(rec)
        cb = self.on_timeline_event
        if cb is not None:
            try:
                cb(rec)
            except Exception:
                pass
        return rec

    def get_timeline_events(self, since_t: float = 0.0) -> list:
        """Return recorded timeline events with perf_counter >= since_t."""
        snap = list(self._flight_recorder)
        if since_t <= 0.0:
            return snap
        return [e for e in snap if e['t'] >= since_t]

    @property
    def running(self) -> bool:
        """Return True while the bridge supervisor is active (started and not stopped)."""
        return bool(
            (self._main_thread_ref is not None)
            and (not self._is_stopped)
            and (not self.shutdown_event.is_set())
        )

    def start(self):
        """Start the bridge in a background supervisor thread."""
        with self._stop_lock:
            if self._main_thread_ref and self._main_thread_ref.is_alive():
                return
            self.shutdown_event.clear()
            self._serial_stop_event.clear()
            self._is_stopped = False
            self._session_start_mono = time.monotonic()
            self.health_seq_skips = 0
            self.health_serial_drops = 0
            self.health_os_stalls = 0
            self.health_session_drops = 0
            self.health_io_errors = 0
            self.health_scan_bursts = 0
            self.health_rx_freezes = 0
            self.health_pm_stalls = 0
            self.health_low_ram_alerts = 0
            self.health_rx_overruns = 0
            self.health_strict_aborts = 0
            self._last_tx_data_perf = 0.0
            self._last_big_stall = None
            self._recent_outbound_stalls.clear()
            self._last_scan_warn_t = 0.0
            self._last_rx_freeze_warn_t = 0.0
            self._last_pm_warn_t = 0.0
            self.esp_free_heap = 0
            self.esp_min_heap = 0
            self.esp_max_free_block = 0
            self.esp_rx_overruns = 0
            self._esp_rx_overruns_last_raw = None
            self.strict_mode_confirmed = False
            self.strict_aborted = False
            self.strict_abort_reason = None
            self._heap_warn_level = 0
            self._heap_min_warned = False
            self.esp_rssi_dbm = None
            self.esp_noise_dbm = None
            self.esp_mac_tx_ok = 0
            self.esp_mac_ack_to = 0
            self.esp_mac_coll = 0
            self._esp_mac_last_raw = None
            self._srtt_s = 0.004
            self._rttvar_s = 0.0015
            self._adaptive_base_rto_s = 0.012
            self._drain_serial_queue_locked()
            t = threading.Thread(target=self.run_bridge, name="BridgeMain", daemon=True)
            self._main_thread_ref = t
            t.start()

    def close(self):
        """Cleanly close all bridge threads, serial port, and UDP sessions."""
        self.stop()

    def stop(self):
        """Signal shutdown and close serial + socket connections cleanly and idempotently."""
        with self._stop_lock:
            if self._is_stopped:
                return
            self._is_stopped = True
            self.logger.debug("Stopping Bridge", extra={"category": log_helpers.SYS})

            self.shutdown_event.set()
            self._session_down.set()
            self._serial_stop_event.set()
            dt = self._serial_delivery_thread_ref
            tx = self._tx_thread_ref
            rx = self._rx_thread_ref
            hb = self._hb_thread_ref
            main_t = self._main_thread_ref
            self._serial_delivery_thread_ref = None

        self._close_esp()
        if self._wlan_diag is not None:
            try:
                self._wlan_diag.stop()
            except Exception:
                pass

        cur = threading.current_thread()
        # Cancel any pending overlapped serial write BEFORE joining delivery thread and closing handle
        self._purge_serial_tx()
        if dt and dt.is_alive() and cur != dt:
            try:
                self._serial_tx_queue.put_nowait(None)
            except Exception:
                pass
            dt.join(timeout=1.0)

        if tx and tx.is_alive() and cur != tx:
            if self.ser and hasattr(self.ser, 'cancel_read'):
                try:
                    self.ser.cancel_read()
                except Exception:
                    pass
            tx.join(timeout=0.5)

        for worker in (rx, hb, main_t):
            if worker and worker.is_alive() and cur != worker:
                worker.join(timeout=0.5)

        self._close_serial()
        self._log_session_health_scorecard()

    def _log_session_health_scorecard(self):
        """Log a concise end-of-session health summary so silent micro-bugs never go unnoticed."""
        if self._session_start_mono <= 0.0:
            return
        dur_s = max(0, int(time.monotonic() - self._session_start_mono))
        self._session_start_mono = 0.0
        mins, secs = divmod(dur_s, 60)
        t = self.get_telemetry()
        total_anomalies = (
            self.health_seq_skips
            + self.health_serial_drops
            + self.health_os_stalls
            + self.health_session_drops
            + self.health_io_errors
            + self.health_scan_bursts
            + self.health_rx_freezes
            + self.health_pm_stalls
            + self.health_low_ram_alerts
            + self.health_rx_overruns
            + self.health_strict_aborts
        )
        metrics = (
            f"1%Worst={t['p99_rtt_ms']:.1f}ms, PC-ARQ={t['arq_retries']}, "
            f"ESP-ARQ={t['esp_arq_retries']}, FEC={t['fec_recoveries']}, Dup={t['dup_acks']}"
        )
        if total_anomalies == 0:
            self.logger.info(
                f"Session ({mins}m {secs:02d}s): OK | {metrics}",
                extra={"category": log_helpers.SYS},
            )
        else:
            parts = []
            if self.health_seq_skips:
                parts.append(f"SeqSkips={self.health_seq_skips}")
            if self.health_serial_drops:
                parts.append(f"SerialDrops={self.health_serial_drops}")
            if self.health_os_stalls:
                parts.append(f"OSStalls={self.health_os_stalls}")
            if self.health_session_drops:
                parts.append(f"Drops={self.health_session_drops}")
            if self.health_io_errors:
                parts.append(f"IOErr={self.health_io_errors}")
            if self.health_scan_bursts:
                parts.append(f"ScanBursts={self.health_scan_bursts}")
            if self.health_rx_freezes:
                parts.append(f"RxFreezes={self.health_rx_freezes}")
            if self.health_pm_stalls:
                parts.append(f"PmStalls={self.health_pm_stalls}")
            if self.health_low_ram_alerts:
                parts.append(f"LowRAM={self.health_low_ram_alerts}")
            if self.health_rx_overruns:
                parts.append(f"RxOvr={self.health_rx_overruns}")
            if self.health_strict_aborts:
                parts.append(f"StrictAborts={self.health_strict_aborts}")
            self.logger.warning(
                f"Session ({mins}m {secs:02d}s): {total_anomalies} issues ({', '.join(parts)}) | {metrics}",
                extra={"category": log_helpers.WARN},
            )

    def gui_log(self, message):
        self.logger.info(message)

    def _purge_serial_tx(self):
        """Purge unread CNG1 TX (which is COM1 RX) when the application changes baud rate."""
        ser = self.ser
        handle = getattr(ser, '_port_handle', None) if ser and ser.is_open else None
        purge_serial_tx(handle)

    def _clear_serial_tx_stall(self):
        """Reset stall flag."""
        self._ser_tx_stalled = False

    def _drain_serial_queue_locked(self):
        """Drain self._serial_tx_queue under lock."""
        q = getattr(self, '_serial_tx_queue', None)
        if q is not None:
            while True:
                try:
                    q.get_nowait()
                except Exception:
                    break

    def _purge_app_bound_state_locked(self):
        """Purge software app-bound queues/reorder buffers. Caller MUST hold self._udp_lock."""
        self._write_gen += 1
        self._drain_serial_queue_locked()
        self._clear_serial_tx_stall()
        if hasattr(self, '_rx_reorder_buf'):
            self._rx_reorder_buf.clear()
        self._rx_reorder_gap_start = 0.0
        self._rx_reorder_gap_seq = self._rx_expected_seq

    def _purge_app_bound_data(self):
        """FTDI-like purge of everything headed to the app. Never touches CNG1's RX (that is app->bridge data)."""
        with self._udp_lock:
            self._purge_app_bound_state_locked()
        self._purge_serial_tx()

    def on_app_connected(self):
        self._app_open = True
        self._purge_app_bound_data()
        try:
            self._send_uart_set_purge()
        except OSError:
            if not self.shutdown_event.is_set():
                self._session_down.set()
        self.logger.debug("Application connected to virtual port (stale ESP/in-flight data purged)",
                          extra={"category": log_helpers.PORT_CFG})

    def on_app_disconnected(self):
        self._app_open = False
        self._purge_app_bound_data()
        if self._connected.is_set() and self.verbose_logging:
            self.logger.debug("Tuning app closed virtual COM port", extra={"category": log_helpers.PORT_CFG})

    def _is_forensic_quiet_period(self) -> bool:
        """Suppress noisy RF/WLAN alerts during initial 3s connect warmup or active TCP control/Wi-Fi setup."""
        if not self._connected.is_set() or self.shutdown_event.is_set():
            return True
        if self._ctrl_lock.locked():
            return True
        if self._session_connected_mono > 0.0 and (time.monotonic() - self._session_connected_mono) < 3.0:
            return True
        return False

    def _on_wlan_kernel_event(self, ev_name: str, detail: str):
        """Callback invoked by WlanDiagnosticMonitor on real-time Windows ACM/MSM kernel Wi-Fi events."""
        important = (
            "ScanComplete", "ScanFail", "RoamingStart", "Disconnected",
            "Disassociating", "RadioStateChange", "AdapterRemoval",
        )
        if not any(k in ev_name for k in important):
            return
        if self._is_forensic_quiet_period():
            self.logger.debug(f"Wi-Fi event during setup: {ev_name}", extra={"category": log_helpers.SYS})
            return
        note = f" ({detail})" if detail else ""
        if "Scan" in ev_name:
            self.health_scan_bursts += 1
            self._record_graph_event(max(self.last_rtt_ms, 30.0), "SCAN")
            self.logger.warning(
                f"Wi-Fi event: {ev_name}{note} — background scan (may cause 30–120 ms spikes; "
                f"enable Low-Latency Wi-Fi Mode)",
                extra={"category": log_helpers.WARN},
            )
        elif any(k in ev_name for k in ("Disconnected", "Disassociating", "Roaming")):
            self._record_graph_event(max(self.last_rtt_ms, 5.0), "WLAN")
            self.logger.warning(f"Wi-Fi event: {ev_name}{note}", extra={"category": log_helpers.WARN})
        else:
            self._record_graph_event(max(self.last_rtt_ms, 5.0), "WLAN")
            self.logger.debug(f"Wi-Fi event: {ev_name}{note}", extra={"category": log_helpers.SYS})

    def _inspect_rx_anomaly(self, now_perf: float, pkt_type: int, ack: int, esp_dup_delta_ms=None):
        """Detect off-channel Wi-Fi scan bursts, laptop NIC/NDIS RX freezes, and PM sleep wakeups."""
        st = self._last_big_stall
        if st is None:
            return
        age_s = now_perf - st['rx_burst_start']
        if age_s > 0.025:
            self._last_big_stall = None
            return

        # Count back-to-back queued ESP->PC packets dumped inside a <=3.5ms burst
        if age_s <= 0.0035:
            st['rx_burst_count'] += 1
            st['rx_burst_span_ms'] = age_s * 1000.0

        if esp_dup_delta_ms is not None:
            if esp_dup_delta_ms > st['max_dup_delta_ms']:
                st['max_dup_delta_ms'] = esp_dup_delta_ms
            if esp_dup_delta_ms < st['min_dup_delta_ms']:
                st['min_dup_delta_ms'] = esp_dup_delta_ms

            # Case 1: Outbound TX stall (all queued PC retries arrived at ESP in <=3.0ms)
            if esp_dup_delta_ms <= 3.0 and not st['outbound_classified']:
                st['outbound_classified'] = True
                now_m = time.monotonic()
                self._recent_outbound_stalls.append((now_m, st['total_ack_ms']))
                recent_stalls = [s for s in self._recent_outbound_stalls if (now_m - s[0]) <= 2.0]
                if len(recent_stalls) >= 3:
                    self.health_scan_bursts += 1
                    self._record_graph_event(st['total_ack_ms'], "SCAN")
                    if not self._is_forensic_quiet_period() and (now_m - self._last_scan_warn_t) >= 15.0:
                        self._last_scan_warn_t = now_m
                        avg_dwell = sum(s[1] for s in recent_stalls) / len(recent_stalls)
                        self.logger.warning(
                            f"Off-channel Wi-Fi scan burst detected ({len(recent_stalls)} dwells in 2s, "
                            f"~{avg_dwell:.0f}ms) — background scanner pulling radio off channel "
                            f"(enable Low-Latency Wi-Fi Mode)",
                            extra={"category": log_helpers.WARN},
                        )
                elif st['total_ack_ms'] >= 35.0 and st['idle_before_ms'] >= 50.0:
                    self.health_pm_stalls += 1
                    self._record_graph_event(st['total_ack_ms'], "PM_SLP")
                    if not self._is_forensic_quiet_period() and (now_m - self._last_pm_warn_t) >= 15.0:
                        self._last_pm_warn_t = now_m
                        self.logger.warning(
                            f"Wi-Fi power-save / PM wakeup stall ({st['total_ack_ms']:.0f}ms after "
                            f"{st['idle_before_ms']:.0f}ms idle) — NIC or adapter entered sleep "
                            f"(check Low-Latency Wi-Fi Mode / Power Management)",
                            extra={"category": log_helpers.WARN},
                        )

        # Case 2: Laptop NIC/NDIS RX freeze (>=30ms hold where PC->ESP arrived on time
        #         [max_dup_delta_ms >= 8.0ms] and >=4 queued return packets dumped in <=3.5ms)
        if (
            not st['rx_freeze_warned']
            and not st['outbound_classified']
            and st['total_ack_ms'] >= 30.0
            and st['max_dup_delta_ms'] >= 8.0
            and st['rx_burst_count'] >= 4
        ):
            st['rx_freeze_warned'] = True
            self.health_rx_freezes += 1
            self._record_graph_event(st['total_ack_ms'], "RX_FRZ")
            now_m = time.monotonic()
            if not self._is_forensic_quiet_period() and (now_m - self._last_rx_freeze_warn_t) >= 10.0:
                self._last_rx_freeze_warn_t = now_m
                self.logger.warning(
                    f"Wi-Fi RX freeze detected ({st['total_ack_ms']:.0f}ms hold, "
                    f"{st['rx_burst_count']} packets dumped in {st['rx_burst_span_ms']:.1f}ms) — "
                    f"laptop NIC/NDIS RX stall or Bluetooth 2.4GHz coexistence "
                    f"(check Packet Coalescing, Npcap/VMware filters, or turn Bluetooth OFF)",
                    extra={"category": log_helpers.WARN},
                )

    def _record_graph_event(self, rtt_ms: float, tag: str):
        now_m = time.monotonic()
        cutoff = now_m - 60.0
        with self._telem_lock:
            self._graph_events.append((now_m, float(rtt_ms), tag))
            while self._graph_events and self._graph_events[0][0] < cutoff:
                self._graph_events.popleft()

    def _format_wlan_delta_str(self, wd: dict) -> str:
        esp_parts = []
        if self.esp_rssi_dbm is not None:
            esp_parts.append(f"ESP={self.esp_rssi_dbm}dBm")
        if self.esp_noise_dbm is not None:
            esp_parts.append(f"NF={self.esp_noise_dbm}dBm")
        if self._esp_mac_last_raw is not None:
            esp_parts.append(f"espAckTO={self.esp_mac_ack_to}")
        esp_suffix = (" | " + " ".join(esp_parts)) if esp_parts else ""
        if not wd:
            return f"WLAN: N/A{esp_suffix}"
        rssi = f"{wd['rssi_dbm']} dBm" if wd.get('rssi_dbm') is not None else f"{wd.get('signal_pct', 0)}%"
        txr = wd.get('tx_rate_mbps', 0.0)
        rxr = wd.get('rx_rate_mbps', 0.0)
        if wd.get('stats_supported') is False:
            return f"RSSI={rssi}, {txr:.0f}/{rxr:.0f}M{esp_suffix}"
        return (
            f"RSSI={rssi}, {txr:.0f}/{rxr:.0f}M, "
            f"ret={wd.get('d_retry', 0)}, ackF={wd.get('d_ack_fail', 0)}, fcs={wd.get('d_fcs_err', 0)}{esp_suffix}"
        )

    def _log_forensic_dup(self, delta_esp_ms: float):
        """Log DUP_ACK forensics only on retry bursts (>=4 DUPs in 5s) or when verbose mode is enabled."""
        if self._is_forensic_quiet_period():
            return
        now_m = time.monotonic()
        self._recent_dup_times.append(now_m)
        recent_count = sum(1 for t in self._recent_dup_times if (now_m - t) <= 5.0)
        is_burst = recent_count >= 4
        if not is_burst and not self.verbose_logging:
            return
        cooldown = 5.0 if is_burst else 2.0
        if (now_m - self._last_forensic_log_t) < cooldown:
            return
        self._last_forensic_log_t = now_m

        def _emit():
            try:
                wd = self._wlan_diag.snapshot_delta() if self._wlan_diag else None
                verdict, detail = classify_dup_forensic(delta_esp_ms, wd)
                wlan_txt = self._format_wlan_delta_str(wd)
                if is_burst:
                    self.logger.warning(
                        f"Wi-Fi retry burst ({recent_count} dups/5s) — {verdict} | {wlan_txt}",
                        extra={"category": log_helpers.WARN},
                    )
                else:
                    self.logger.debug(
                        f"[DUP] {verdict}: {detail} | {wlan_txt}",
                        extra={"category": log_helpers.SYS},
                    )
            except Exception:
                pass

        threading.Thread(target=_emit, name="ForensicLog", daemon=True).start()

    def _log_forensic_summary(self, trigger: str, rtt_ms: float = None, extra_note: str = ""):
        """Log a concise single-line diagnostic warning on real latency spikes or drops."""
        if trigger == "RTT_SPIKE" and self._is_forensic_quiet_period():
            return
        now_m = time.monotonic()
        if trigger == "RTT_SPIKE" and (now_m - self._last_forensic_log_t) < 4.0:
            return
        self._last_forensic_log_t = now_m
        t_snap = self.get_telemetry()

        def _emit():
            try:
                wd = self._wlan_diag.snapshot_delta() if self._wlan_diag else None
                wlan_txt = self._format_wlan_delta_str(wd)
                if trigger == "RTT_SPIKE" and rtt_ms is not None:
                    self.logger.warning(
                        f"Wi-Fi latency spike: {rtt_ms:.0f} ms (1%Worst {t_snap['p99_rtt_ms']:.1f}ms) | {wlan_txt}",
                        extra={"category": log_helpers.WARN},
                    )
                else:
                    note_part = f" ({extra_note})" if extra_note else ""
                    self.logger.warning(
                        f"{trigger}{note_part} | 1%Worst={t_snap['p99_rtt_ms']:.1f}ms, PC-ARQ={t_snap['arq_retries']}, "
                        f"ESP-ARQ={t_snap['esp_arq_retries']}, Dup={t_snap['dup_acks']} | {wlan_txt}",
                        extra={"category": log_helpers.WARN},
                    )
            except Exception:
                pass

        threading.Thread(target=_emit, name="ForensicLog", daemon=True).start()

    def clear_telemetry_history(self):
        """Clear the rolling 60s latency samples and graph event markers."""
        with self._telem_lock:
            self._rtt_window.clear()
            self._graph_events.clear()
            self._telem_cache_t = 0.0
            self._telem_cache_n = -1
            self._telem_cache_stats = None

    def get_telemetry_graph_snapshot(self, window_s: float = 60.0):
        """Return `(now_mono, samples, events, telemetry)` for the live 60s Tkinter canvas graph."""
        now_m = time.monotonic()
        cutoff = now_m - float(window_s)
        with self._telem_lock:
            while self._rtt_window and self._rtt_window[0][0] < (now_m - 60.0):
                self._rtt_window.popleft()
            while self._graph_events and self._graph_events[0][0] < (now_m - 60.0):
                self._graph_events.popleft()
            samples = [s for s in self._rtt_window if s[0] >= cutoff]
            events = [e for e in self._graph_events if e[0] >= cutoff]
        return now_m, samples, events, self.get_telemetry()

    def flush_buffers(self):
        """Purge software queues, reorder buffers, sliding window DATA entries, and app-bound buffers.

        Thread-safe: Clears _rx_reorder_buf, resets _rx_reorder_gap_start = 0.0, converts ONLY
        PKT_DATA entries in _tx_window into 0-byte tombstones (PRESERVES PKT_UART_SET entries!),
        and resets _last_sent_data_seq and _last_sent_data_payload under _udp_lock. Calls
        _purge_app_bound_data(), sends purge UART_SET to ESP if connected, and calls purge_comm_all
        as an explicit user action.
        """
        with self._udp_lock:
            self._rx_reorder_buf.clear()
            self._rx_reorder_gap_start = 0.0
            self._rx_reorder_gap_seq = self._rx_expected_seq
            for entry in self._tx_window.values():
                if entry.get('pkt_type') == PKT_DATA:
                    entry['payload'] = b""
                    entry['prev_data'] = b""
                else:
                    entry['prev_data'] = b""
            self._last_sent_data_seq = None
            self._last_sent_data_payload = b""

        self._purge_app_bound_data()
        try:
            self._send_uart_set_purge()
        except OSError:
            if not self.shutdown_event.is_set():
                self._session_down.set()

        with self._serial_lock:
            ser = self.ser
            if ser and getattr(ser, 'is_open', False):
                try:
                    # Explicit user button action: clears hardware buffers
                    purge_comm_all(ser)
                except Exception as e:
                    self.logger.debug(f"flush_buffers purge_comm_all failed: {e}")

        self.logger.info("Buffers flushed (RX reorder, TX window DATA, serial queue, and COM hardware purged)",
                         extra={"category": log_helpers.SYS})

    def on_app_baud_probe(self, new_baud):
        """Keep serial buffers intact during tuning software baud probing."""
        self._clear_serial_tx_stall()

    def get_telemetry(self):
        """Return a snapshot dictionary of live ULL-RUDP performance metrics (with cached O(1) rolling 60s P99)."""
        now_m = time.monotonic()
        cutoff = now_m - 60.0
        with self._telem_lock:
            while self._rtt_window and self._rtt_window[0][0] < cutoff:
                self._rtt_window.popleft()
            cur_n = len(self._rtt_window)
            # Reuse cached sorted stats for 0.35s under sustained load (always recompute for small/new windows)
            use_cache = (
                self._telem_cache_stats is not None
                and cur_n > 120
                and (now_m - self._telem_cache_t) < 0.35
                and abs(cur_n - self._telem_cache_n) < 40
            )
            if use_cache:
                p99_ms, max_60s_ms, avg_60s_ms, sample_cnt = self._telem_cache_stats
            else:
                vals = [x[1] for x in self._rtt_window]
                sample_cnt = len(vals)
                if vals:
                    sorted_vals = sorted(vals)
                    p99_idx = min(sample_cnt - 1, max(0, int(0.99 * (sample_cnt - 1) + 0.999999)))
                    p99_ms = sorted_vals[p99_idx]
                    max_60s_ms = sorted_vals[-1]
                    avg_60s_ms = sum(vals) / sample_cnt
                else:
                    p99_ms = self.last_rtt_ms
                    max_60s_ms = self.last_rtt_ms
                    avg_60s_ms = self.avg_rtt_ms
                self._telem_cache_t = now_m
                self._telem_cache_n = sample_cnt
                self._telem_cache_stats = (p99_ms, max_60s_ms, avg_60s_ms, sample_cnt)

        wlan_rssi = None
        wlan_tx_mbps = 0.0
        if self._wlan_diag is not None:
            snap = self._wlan_diag.get_cached_snapshot()
            if snap:
                wlan_rssi = snap.get("rssi_dbm")
                wlan_tx_mbps = snap.get("tx_rate_mbps", 0.0)

        return {
            'connected': self._connected.is_set(),
            'last_rtt_ms': self.last_rtt_ms,
            'avg_rtt_ms': self.avg_rtt_ms,
            'max_rtt_ms': self.max_rtt_ms,
            'p99_rtt_ms': p99_ms,
            'max_60s_rtt_ms': max_60s_ms,
            'avg_60s_rtt_ms': avg_60s_ms,
            'samples_60s': sample_cnt,
            'arq_retries': self.arq_retries,
            'esp_arq_retries': self.esp_arq_retries,
            'dup_acks': self.dup_acks,
            'fec_recoveries': self.fec_recoveries,
            'tx_packets': self.tx_packets_total,
            'rx_packets': self.rx_packets_total,
            'esp_vcc_mv': self.esp_vcc_mv,
            'esp_vcc_min_mv': self.esp_vcc_min_mv,
            'esp_free_heap': self.esp_free_heap,
            'esp_min_heap': self.esp_min_heap,
            'esp_max_free_block': self.esp_max_free_block,
            'esp_rx_overruns': self.esp_rx_overruns,
            'strict_mode': self.strict_mode,
            'strict_mode_confirmed': self.strict_mode_confirmed,
            'strict_aborted': self.strict_aborted,
            'strict_abort_reason': self.strict_abort_reason,
            'esp_rssi_dbm': self.esp_rssi_dbm,
            'esp_noise_dbm': self.esp_noise_dbm,
            'esp_mac_tx_ok': self.esp_mac_tx_ok,
            'esp_mac_ack_to': self.esp_mac_ack_to,
            'esp_mac_coll': self.esp_mac_coll,
            'last_dup_esp_delta_ms': self.last_dup_esp_delta_ms,
            'wlan_rssi_dbm': wlan_rssi,
            'wlan_tx_mbps': wlan_tx_mbps,
            'health': {
                'seq_skips': self.health_seq_skips,
                'serial_drops': self.health_serial_drops,
                'os_stalls': self.health_os_stalls,
                'session_drops': self.health_session_drops,
                'io_errors': self.health_io_errors,
                'scan_bursts': self.health_scan_bursts,
                'rx_freezes': self.health_rx_freezes,
                'pm_stalls': self.health_pm_stalls,
                'low_ram_alerts': self.health_low_ram_alerts,
                'rx_overruns': self.health_rx_overruns,
                'strict_aborts': self.health_strict_aborts,
            },
        }

    def run_bridge(self):
        """Open the COM port once, then keep a ULL-RUDP ESP session alive until shutdown."""
        try:
            enable_high_resolution_timer()
            if "unittest" not in sys.modules:
                protect_process_from_paging()
            if set_process_high_priority():
                self.logger.debug("Process priority elevated to HIGH (1ms timer active)",
                                  extra={"category": log_helpers.SYS})
            if self._wlan_diag is not None:
                self._wlan_diag.start()
            sys.setswitchinterval(PYTHON_SWITCH_INTERVAL_S)
            self.logger.debug(f"Initializing ULL-RUDP Bridge v{BRIDGE_VERSION}...", extra={"category": log_helpers.SYS})
            self._open_serial()
            self.parser = self._create_parser()

            if self.use_com0com:
                self._setup_com0com(self.parser)

            t_tx = threading.Thread(target=self.tx_thread, args=(self.parser,), name="TxThread", daemon=True)
            self._tx_thread_ref = t_tx
            t_tx.start()

            self._supervise_esp_sessions()
        except Exception as e:
            if not self.shutdown_event.is_set():
                self.health_io_errors += 1
                self.logger.error(f"Main Loop Crash: {e}", extra={"category": log_helpers.ERR})
        finally:
            self.stop()
            if "unittest" not in sys.modules:
                release_execution_state()
            disable_high_resolution_timer()

    def _supervise_esp_sessions(self):
        """Establish ULL-RUDP session with the ESP, monitor it, and re-handshake on any drop."""
        handshake_fail_count = 0
        handshake_fail_start_m = 0.0
        handshake_last_log_m = 0.0
        handshake_last_err = ""

        while not self.shutdown_event.is_set():
            if self.ser and getattr(self.ser, 'is_open', False):
                if self._tx_thread_ref is None or not self._tx_thread_ref.is_alive():
                    t_tx = threading.Thread(target=self.tx_thread, args=(self.parser,), name="TxThread", daemon=True)
                    self._tx_thread_ref = t_tx
                    t_tx.start()

            self._session_down.clear()
            self._fast_reconnect = False
            session_stop = threading.Event()
            self._session_stop = session_stop
            self._confirmed_settings = None
            try:
                self._connect_esp()
            except Exception as e:
                self._close_esp()
                if self.shutdown_event.is_set():
                    break
                err_str = str(e)
                now_m = time.monotonic()
                handshake_fail_count += 1
                if handshake_fail_count == 1 or err_str != handshake_last_err:
                    if handshake_fail_count == 1:
                        handshake_fail_start_m = now_m
                    handshake_last_log_m = now_m
                    handshake_last_err = err_str
                    cycle_s = (SYN_MAX_RETRIES * SYN_RETRY_INTERVAL_S) + RECONNECT_DELAY
                    self.logger.error(
                        f"ESP UDP handshake failed: {err_str} — retrying in background every ~{cycle_s:.0f}s",
                        extra={"category": log_helpers.ERR},
                    )
                elif (now_m - handshake_last_log_m) >= 30.0:
                    handshake_last_log_m = now_m
                    elapsed_s = max(1, int(now_m - handshake_fail_start_m))
                    self.logger.warning(
                        f"Still waiting for ESP at {self.esp_host}:{DATA_PORT} "
                        f"({handshake_fail_count} retries, {elapsed_s}s elapsed)...",
                        extra={"category": log_helpers.WARN},
                    )
                elif self.verbose_logging:
                    self.logger.debug(
                        f"ESP UDP handshake retry #{handshake_fail_count} failed: {err_str}",
                        extra={"category": log_helpers.SYS},
                    )
                self.shutdown_event.wait(RECONNECT_DELAY)
                continue

            handshake_fail_count = 0
            handshake_fail_start_m = 0.0
            handshake_last_log_m = 0.0
            handshake_last_err = ""

            session_sock = self.sock
            self.logger.debug(f"Bridge is now ACTIVE (ULL-RUDP Port {DATA_PORT} <-> {self.esp_host}).",
                              extra={"category": log_helpers.SYS})
            if self.ser and getattr(self.ser, 'is_open', False):
                if self._tx_thread_ref is None or not self._tx_thread_ref.is_alive():
                    t_tx = threading.Thread(target=self.tx_thread, args=(self.parser,), name="TxThread", daemon=True)
                    self._tx_thread_ref = t_tx
                    t_tx.start()

            rx = threading.Thread(
                target=self.rx_thread,
                args=(session_sock, session_stop),
                name="RxThread",
                daemon=True
            )
            hb = threading.Thread(
                target=self.heartbeat_thread,
                args=(session_sock, session_stop),
                name="HeartbeatThread",
                daemon=True
            )
            self._rx_thread_ref = rx
            self._hb_thread_ref = hb
            rx.start()
            hb.start()

            if self.on_session_connected:
                threading.Thread(target=self._invoke_session_connected_async, daemon=True).start()

            if not self._initial_status_fetched:
                self._initial_status_fetched = True
                threading.Thread(target=self._fetch_boot_status_async, daemon=True).start()

            while not self.shutdown_event.is_set() and not self._session_down.is_set() and not session_stop.is_set():
                self._session_down.wait(0.25)

            session_stop.set()
            self._close_esp()
            rx.join(timeout=0.5)
            hb.join(timeout=0.5)
            if not self.shutdown_event.is_set():
                if self.strict_mode:
                    self._trigger_strict_abort(
                        STRICT_ABORT_LINK_DEAD,
                        "UDP session interrupted mid-stream",
                        send_rst=False,
                    )
                    break
                if self._fast_reconnect:
                    self.logger.info("Re-handshaking immediately after ESP PKT_RST...",
                                     extra={"category": log_helpers.SYS})
                else:
                    self.health_session_drops += 1
                    self._record_graph_event(max(self.last_rtt_ms, 50.0), "DROP")
                    if self._enable_wlan_diag:
                        self._log_forensic_summary("UDP_SESSION_DROPPED", extra_note=">1.0s silence or socket error")
                    self.logger.warning(f"UDP session to ESP interrupted. Re-synchronizing in {RECONNECT_DELAY:.1f}s",
                                        extra={"category": log_helpers.WARN})
                    self.shutdown_event.wait(RECONNECT_DELAY)

    def _invoke_session_connected_async(self):
        """Notify session-connect listeners (e.g., to sync persistent ESP runtime flags)."""
        try:
            if self.on_session_connected:
                self.on_session_connected()
        except Exception as e:
            self.logger.debug(f"on_session_connected callback error: {e}")

    def _fetch_boot_status_async(self):
        """Fetch +STATUS over TCP Port 24 once after startup and log a concise 1-line summary."""
        try:
            status = self.get_status()
            if status and (status.startswith('+STATUS') or status.startswith('+QUERY')):
                report, cfg = format_esp_status_report(status, app_version=BRIDGE_VERSION, default_ip=self.esp_host)
                try:
                    e_rssi = int(cfg.get('RSSI') or '0')
                except (ValueError, TypeError):
                    e_rssi = 0
                try:
                    e_nf = int(cfg.get('NOISE') or '0')
                except (ValueError, TypeError):
                    e_nf = 0
                if -120 <= e_rssi <= -5:
                    self.esp_rssi_dbm = e_rssi
                if -115 <= e_nf <= -40:
                    self.esp_noise_dbm = e_nf
                if self.verbose_logging:
                    self.logger.info(report, extra={"category": log_helpers.SYS})
                else:
                    ver = cfg.get('VER', '?')
                    mode = cfg.get('MODE', '?')
                    ch = cfg.get('CH') or cfg.get('AP_CH') or '?'
                    phy = cfg.get('PHY', '?')
                    rate = cfg.get('RATE', '?')
                    pwr = cfg.get('POWER', '?')
                    try:
                        vcc_mv = int(cfg.get('VCC') or cfg.get('VCC_BOOT') or '0')
                    except (ValueError, TypeError):
                        vcc_mv = 0
                    vcc_str = f" | VCC {vcc_mv / 1000.0:.2f}V" if vcc_mv > 0 else ""
                    rf_str = ""
                    if -120 <= e_rssi <= -5:
                        rf_str += f" | ESP RX {e_rssi}dBm"
                    if -115 <= e_nf <= -40:
                        rf_str += f" NF {e_nf}dBm"
                    self.logger.info(
                        f"ESP Ready: v{ver} | {mode} Ch{ch} | {phy} {rate} Pwr {pwr}{vcc_str}{rf_str}",
                        extra={"category": log_helpers.SYS},
                    )
                if self.on_esp_status:
                    try:
                        self.on_esp_status(cfg)
                    except Exception:
                        pass
        except Exception:
            pass

    def _open_serial(self):
        """Open the serial port with immediate-return COMMTIMEOUTS and set DTR/RTS."""
        with self._serial_lock:
            self.ser = serial.Serial(self.serial_port, timeout=SERIAL_PORT_TIMEOUT_S)
            self.ser.dtr = True
            self.ser.rts = True
            configure_port_timeouts(
                self.ser._port_handle,
                SERIAL_READ_TIMEOUT_MS,
                SERIAL_WRITE_TIMEOUT_MS,
                SERIAL_WRITE_MULTIPLIER_MS,
            )

            self._serial_stop_event.clear()
            if self._serial_delivery_thread_ref is None or not self._serial_delivery_thread_ref.is_alive():
                t_del = threading.Thread(
                    target=self.serial_delivery_thread,
                    name="SerialDeliveryThread",
                    daemon=True
                )
                self._serial_delivery_thread_ref = t_del
                t_del.start()

    def _create_parser(self):
        return InBandParser(
            self,
            self.gui_log,
            com_setting_policy=self.com_setting_policy,
            parity_policy=self.parity_policy,
            bytesize_policy=self.bytesize_policy,
            stopbits_policy=self.stopbits_policy,
            baud_range=self.baud_range,
            force_settings=self.force_settings,
            whitelist_settings=self.whitelist_settings,
            logger=self.logger
        )

    def _setup_com0com(self, parser):
        """Send com0com IOCTLs to enable in-band event insertion."""
        handle = self.ser._port_handle

        def send_ioctl(payload):
            input_buf = (ctypes.c_byte * len(payload))(*payload)
            output_buf = (ctypes.c_byte * 64)()
            ret = wintypes.DWORD(0)
            ov = OVERLAPPED()
            ov.hEvent = _kernel32.CreateEventA(None, True, False, None)
            if not ov.hEvent:
                return b""
            try:
                res = _kernel32.DeviceIoControl(
                    handle, IOCTL_SERIAL_LSRMST_INSERT,
                    ctypes.byref(input_buf), ctypes.sizeof(input_buf),
                    ctypes.byref(output_buf), ctypes.sizeof(output_buf),
                    ctypes.byref(ret), ctypes.byref(ov)
                )
                if not res and ctypes.get_last_error() == 997:
                    wait_res = _kernel32.WaitForSingleObject(ov.hEvent, 1000)
                    if wait_res == 0:  # WAIT_OBJECT_0
                        _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(ret), False)
                    else:
                        # Cancel pending IRP and wait for completion before freeing stack buffers
                        _kernel32.CancelIoEx(handle, ctypes.byref(ov))
                        _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(ret), True)
                return bytes(output_buf)[:ret.value]
            finally:
                if ov.hEvent:
                    _kernel32.CloseHandle(ov.hEvent)

        self.logger.debug("Setting up com0com IOCTLs", extra={"category": log_helpers.SYS})
        initial_state = send_ioctl(b'\xffc0c\x00\x02\x07\x00\x03')
        parser.parse_and_forward(initial_state, suppress_setting_send=True, forward_data=False)

    def _reset_ull_state(self):
        """Reset ULL-RUDP sequence counters, sliding window, and reorder buffers."""
        with self._udp_lock:
            self._tx_next_seq = 1
            self._rx_expected_seq = 1
            self._tx_window.clear()
            self._rx_reorder_buf.clear()
            self._rx_reorder_gap_start = 0.0
            self._rx_reorder_gap_seq = 1
            self._last_sent_data_seq = None
            self._last_sent_data_payload = b""
            self._ping_send_times.clear()
            self._rx_discard_until_seq = None
            self._uart_pending = None
            self._last_ack_progress = 0.0
            self._srtt_s = 0.004
            self._rttvar_s = 0.0015
            self._adaptive_base_rto_s = 0.012

    @staticmethod
    def _pack_uart_cfg(settings: dict) -> bytes:
        baud = int(settings.get('baudrate', 9600))
        bits = int(settings.get('bytesize', 8))
        parity = str(settings.get('parity', 'N')).upper()[0].encode('ascii')[0]
        stops = int(settings.get('stopbits', 1))
        return UART_CFG_STRUCT.pack(baud, bits, parity, stops)

    @staticmethod
    def _unpack_uart_cfg(payload: bytes):
        """Parse a 7-byte UART_CFG_STRUCT payload from PKT_SYN_ACK; returns normalized dict or None."""
        if not payload or len(payload) < UART_CFG_STRUCT.size:
            return None
        baud, bits, parity_b, stops = UART_CFG_STRUCT.unpack_from(payload, 0)
        try:
            parity = chr(parity_b).upper()
        except ValueError:
            return None
        if not (ESP_BAUD_MIN <= baud <= ESP_BAUD_MAX
                and bits in ESP_BYTESIZES
                and parity in ESP_PARITIES
                and stops in ESP_STOPBITS):
            return None
        return {
            'baudrate': int(baud),
            'bytesize': int(bits),
            'parity': parity,
            'stopbits': int(stops),
        }

    def _connect_esp(self):
        """Establish the ULL-RUDP session via PKT_SYN -> PKT_SYN_ACK with initial UART config.

        Tries a direct PKT_SYN to `self.esp_host` first (~4ms when IP is unchanged), and runs
        broadcast auto-discovery (`stop_on_first=True`) only if the first SYN attempt times out.
        """
        self._target_addr = (self.esp_host, DATA_PORT)
        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        configure_low_latency_udp_socket(udp_sock)
        udp_sock.bind(('', 0))
        self.sock = udp_sock

        self._reset_ull_state()
        self.strict_mode_confirmed = False
        syn_flags = FLAG_STRICT_MODE if self.strict_mode else FLAG_NONE

        # Perform fast PKT_SYN -> PKT_SYN_ACK handshake (up to SYN_MAX_RETRIES x SYN_RETRY_INTERVAL_S)
        t0 = time.perf_counter()
        handshake_ok = False
        syn_ack_flags = FLAG_NONE
        syn_ack_cfg = None
        sent_settings = None
        discovery_attempted = False
        for attempt in range(SYN_MAX_RETRIES):
            if self.shutdown_event.is_set():
                raise ConnectionError("Shutdown requested during handshake")
            with self._parser_lock:
                sent_settings = dict(self.parser.current_settings)
            cfg_payload = self._pack_uart_cfg(sent_settings)
            syn_pkt = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_SYN, 0, 0, 0, syn_flags) + cfg_payload
            udp_sock.sendto(syn_pkt, self._target_addr)
            deadline = time.perf_counter() + SYN_RETRY_INTERVAL_S
            while not self.shutdown_event.is_set():
                rem = deadline - time.perf_counter()
                if rem <= 0.0:
                    break
                udp_sock.settimeout(max(0.002, rem))
                try:
                    data, addr = udp_sock.recvfrom(1024)
                    if addr[0] != self._target_addr[0]:
                        continue
                    if len(data) >= ULL_HEADER_STRUCT.size:
                        magic, pkt_type, seq, ack, prev_len, flags = ULL_HEADER_STRUCT.unpack_from(data, 0)
                        if magic == ULL_MAGIC and pkt_type == PKT_SYN_ACK:
                            body_off = ULL_HEADER_STRUCT.size + prev_len
                            if body_off <= len(data):
                                syn_ack_cfg = self._unpack_uart_cfg(data[body_off:])
                            handshake_ok = True
                            syn_ack_flags = flags
                            break
                except (socket.timeout, TimeoutError):
                    break
                except ConnectionResetError:
                    continue
            if handshake_ok:
                break
            if self.auto_discover and (not discovery_attempted or attempt == SYN_MAX_RETRIES - 2):
                discovery_attempted = True
                try:
                    bridges = discover_esp(timeout=0.55, stop_on_first=True)
                    if bridges:
                        found_ip = bridges[0].get('ip')
                        if found_ip:
                            if found_ip != self.esp_host:
                                self.logger.info(
                                    f"Auto-discovered ESP at {found_ip} (updating from {self.esp_host})",
                                    extra={"category": log_helpers.SYS}
                                )
                                self.esp_host = found_ip
                                self._target_addr = (self.esp_host, DATA_PORT)
                            if self.on_esp_discovered:
                                try:
                                    self.on_esp_discovered(found_ip)
                                except Exception:
                                    pass
                except Exception as e:
                    self.logger.debug(f"Auto-discovery probe error: {e}")

        if not handshake_ok:
            raise TimeoutError(f"No ULL-RUDP SYN_ACK from ESP at {self.esp_host}:{DATA_PORT}")

        handshake_ms = (time.perf_counter() - t0) * 1000.0
        confirmed_cfg = syn_ack_cfg if syn_ack_cfg is not None else dict(sent_settings)
        with self._udp_lock:
            self._confirmed_settings = dict(confirmed_cfg)
        self.strict_mode_confirmed = bool(self.strict_mode and (syn_ack_flags & FLAG_STRICT_MODE))
        s = confirmed_cfg
        fmt_str = f"{s['baudrate']} {s['bytesize']}{s['parity']}{int(s['stopbits'])}"
        strict_tag = " [STRICT LOSSLESS]" if self.strict_mode else ""
        self.logger.info(
            f"Connected: ESP {self.esp_host} ({fmt_str}, {handshake_ms:.1f}ms){strict_tag}",
            extra={"category": log_helpers.SYS}
        )
        if self.strict_mode and not self.strict_mode_confirmed:
            self.logger.warning(
                "ESP firmware did not confirm Strict Mode (older firmware) — OTA update ESP to enforce ESP-side lossless abort",
                extra={"category": log_helpers.WARN},
            )
        self.logger.info(f"UART {fmt_str}", extra={"category": log_helpers.DATA_UART})
        cap = self._data_capture
        if cap is not None:
            cap.record_uart(confirmed_cfg, reason="initial", purge=False)

        udp_sock.settimeout(0.25)
        now = time.time()
        now_perf = time.perf_counter()
        self._session_connected_mono = time.monotonic()
        self._esp_mac_last_raw = None
        self._esp_rx_overruns_last_raw = None
        self._last_alive_time = now
        self._last_traffic_time = now
        with self._udp_lock:
            self._last_ack_progress = now_perf
        self._connected.set()

        # Reconcile if COM settings changed in flight during SYN -> SYN_ACK RTT (BUG-R2-02)
        with self._parser_lock:
            latest_settings = dict(self.parser.current_settings)
        if (int(latest_settings.get('baudrate', -1)) != int(confirmed_cfg['baudrate'])
                or int(latest_settings.get('bytesize', -1)) != int(confirmed_cfg['bytesize'])
                or str(latest_settings.get('parity', '')).upper() != str(confirmed_cfg['parity']).upper()
                or int(latest_settings.get('stopbits', -1)) != int(confirmed_cfg['stopbits'])):
            self.apply_uart_config(latest_settings)

    def is_connected(self):
        return self._connected.is_set()

    def _trigger_strict_abort(self, reason_code: int, detail: str, send_rst: bool = True):
        """Immediately halt the bridge session in Strict Mode to prevent silent byte loss.

        Caller MUST NOT hold `self._udp_lock` (non-reentrant Lock).
        """
        with self._strict_abort_lock:
            if self.strict_aborted:
                return
            self.strict_aborted = True
            self.strict_abort_reason = detail
            self.health_strict_aborts += 1

        cap = self._data_capture
        if cap is not None:
            cap.record_integrity_warning("STRICT_ABORT", f"{detail} — session halted to prevent silent corruption")

        with self._udp_lock:
            if send_rst:
                reason_byte = bytes([reason_code & 0xFF])
                try:
                    self._send_raw_ull_packet(PKT_RST, seq=0, flags=FLAG_STRICT_ABORT, payload=reason_byte)
                    self._send_raw_ull_packet(PKT_RST, seq=0, flags=FLAG_STRICT_ABORT, payload=reason_byte)
                except Exception:
                    pass
            self._rx_reorder_buf.clear()
            self._rx_reorder_gap_start = 0.0
            self._rx_reorder_gap_seq = self._rx_expected_seq
        self._drain_serial_queue_locked()
        self._connected.clear()
        self._session_down.set()
        self.shutdown_event.set()
        self._serial_stop_event.set()

        self.logger.error(
            f"STRICT MODE ABORT ({detail}) — bridge halted (no silent reconnect) to prevent byte loss!",
            extra={"category": log_helpers.ERR},
        )
        self._record_timeline('STRICT_ABORT', reason_code=reason_code, detail=detail)

        cb = self.on_strict_abort
        if cb is not None:
            try:
                cb(detail)
            except Exception:
                pass

    def _current_ack_seq(self) -> int:
        return (self._rx_expected_seq - 1) & 0xFFFF

    def _send_raw_ull_packet(self, pkt_type: int, seq: int = 0, flags: int = FLAG_NONE,
                             prev_data: bytes = b"", payload: bytes = b""):
        """Assemble and transmit a single ULL-RUDP datagram."""
        sock = self.sock
        if sock is None:
            return False
        ack = self._current_ack_seq()
        prev_len = len(prev_data)
        hdr = ULL_HEADER_STRUCT.pack(ULL_MAGIC, pkt_type, seq & 0xFFFF, ack, prev_len, flags)
        pkt = hdr + prev_data + payload if (prev_data or payload) else hdr
        sock.sendto(pkt, self._target_addr)
        self.tx_packets_total += 1
        return True

    def _queue_and_send_sequenced_locked(self, pkt_type: int, payload: bytes):
        """Caller MUST hold self._udp_lock."""
        seq = self._tx_next_seq
        self._tx_next_seq = (seq + 1) & 0xFFFF

        prev_seq = (seq - 1) & 0xFFFF
        prev_data = b""
        if (pkt_type == PKT_DATA
                and self._last_sent_data_seq == prev_seq
                and prev_seq in self._tx_window
                and 0 < len(self._last_sent_data_payload) <= MAX_REDUNDANT_LEN):
            prev_data = self._last_sent_data_payload

        now_perf = time.perf_counter()
        now_wall = time.time()

        was_empty = (len(self._tx_window) == 0)
        idle_before_ms = 0.0
        if pkt_type == PKT_DATA:
            if self._last_tx_data_perf > 0.0:
                idle_before_ms = (now_perf - self._last_tx_data_perf) * 1000.0
            self._last_tx_data_perf = now_perf

        # Sequence Continuity Invariant: NEVER delete unacknowledged sequence numbers from _tx_window.
        self._tx_window[seq] = {
            'pkt_type': pkt_type,
            'seq': seq,
            'payload': payload,
            'prev_data': prev_data,
            'sent_time': now_perf,
            'first_sent_perf': now_perf,
            'idle_before_ms': idle_before_ms,
            'retries': 0,
        }

        if was_empty:
            self._last_ack_progress = now_perf

        if pkt_type == PKT_DATA and len(payload) <= MAX_REDUNDANT_LEN:
            self._last_sent_data_seq = seq
            self._last_sent_data_payload = payload
        else:
            self._last_sent_data_seq = None
            self._last_sent_data_payload = b""

        self._last_traffic_time = now_wall
        self._send_raw_ull_packet(pkt_type, seq=seq, flags=FLAG_NONE,
                                  prev_data=prev_data, payload=payload)
        t_after_send = time.perf_counter()
        ser_to_udp_ms = (
            (t_after_send - self._last_ser_rx_perf) * 1000.0
            if self._last_ser_rx_perf > 0.0 else 0.0
        )
        self._record_timeline(
            'UDP_TX',
            t_perf=t_after_send,
            pkt_type=pkt_type,
            seq=seq,
            nbytes=len(payload),
            prev_len=len(prev_data),
            ser_to_udp_ms=ser_to_udp_ms,
        )
        return seq

    def _queue_and_send_sequenced(self, pkt_type: int, payload: bytes):
        """Assign the next 16-bit sequence number, attach N-1 redundancy if eligible,
        record in the Fast-ARQ sliding window, and transmit immediately.
        """
        with self._udp_lock:
            return self._queue_and_send_sequenced_locked(pkt_type, payload)

    def _update_rtt_sample(self, rtt_ms: float, had_retry: bool = False):
        """Update moving average, all-time max, and rolling 60s P99/graph window from ACK or PONG."""
        if rtt_ms <= 0.0 or rtt_ms > 2000.0:
            return
        now_m = time.monotonic()
        cutoff = now_m - 60.0
        with self._telem_lock:
            self._rtt_window.append((now_m, float(rtt_ms), bool(had_retry)))
            while self._rtt_window and self._rtt_window[0][0] < cutoff:
                self._rtt_window.popleft()
        self.last_rtt_ms = rtt_ms
        if self.avg_rtt_ms == 0.0:
            self.avg_rtt_ms = rtt_ms
        else:
            self.avg_rtt_ms = (0.85 * self.avg_rtt_ms) + (0.15 * rtt_ms)
        if not had_retry and rtt_ms < 60.0:
            # RFC 6298 Jacobson/Karels EWMA for adaptive PC ARQ floor [10..28 ms]:
            # Ignore isolated >=60ms RF/NIC dwell outliers and clamp single-sample err
            # to +-8ms so one post-dwell tail never slams the next 15 packets to 28ms,
            # while sustained congestion (Ch 11) still adapts smoothly to 20..28ms.
            sample_s = rtt_ms / 1000.0
            raw_err = sample_s - self._srtt_s
            err = max(-0.008, min(0.008, raw_err))
            self._srtt_s = max(0.001, self._srtt_s + 0.125 * err)
            self._rttvar_s = max(0.001, self._rttvar_s + 0.25 * (abs(err) - self._rttvar_s))
            self._adaptive_base_rto_s = max(0.012, min(0.028, self._srtt_s + 4.5 * self._rttvar_s))
        if rtt_ms > self.max_rtt_ms:
            self.max_rtt_ms = rtt_ms
        if self.on_telemetry and (now_m - self._last_telem_cb_t) >= 0.25:
            self._last_telem_cb_t = now_m
            try:
                self.on_telemetry(self.get_telemetry())
            except Exception:
                pass

    def _compute_live_arq_rto(self, retries: int) -> float:
        """Return live ARQ timeout: adaptive [12..28 ms] base or static 12 ms.

        Retry #1 and Retry #2 both use 1.0x base (e.g. 12 ms -> 24 ms -> 40.8 ms cumulative)
        so a 12 ms floor avoids spurious duplicates during 802.11 MAC retries while still
        adapting smoothly up to 28 ms under 2.4 GHz congestion.
        """
        if not self.adaptive_arq_enabled:
            return compute_arq_rto(retries)
        mults = (1.0, 1.0, 1.4, 2.0, 3.0)
        base = self._adaptive_base_rto_s
        if retries <= 0:
            return min(base, ARQ_RTO_MAX_S)
        if retries < len(mults):
            return min(round(base * mults[retries], 6), ARQ_RTO_MAX_S)
        return ARQ_RTO_MAX_S

    def _process_incoming_ack(self, peer_ack: int, flags: int):
        """Remove acknowledged packets from the TX sliding window and handle FLAG_NACK."""
        now_perf = time.perf_counter()
        rtt_sample = None
        rtt_had_retry = False

        with self._udp_lock:
            if flags & FLAG_DUP_ACK:
                self.dup_acks += 1
            if self._tx_window:
                acked_keys = [
                    k for k in self._tx_window
                    if seq_diff(k, peer_ack) <= 0
                ]
                if acked_keys:
                    self._last_ack_progress = now_perf
                for k in acked_keys:
                    entry = self._tx_window.pop(k)
                    total_ack_ms = (now_perf - entry.get('first_sent_perf', entry['sent_time'])) * 1000.0
                    last_try_ms = (now_perf - entry['sent_time']) * 1000.0
                    self._record_timeline(
                        'UDP_ACKED',
                        t_perf=now_perf,
                        seq=k,
                        total_ack_ms=total_ack_ms,
                        last_try_ms=last_try_ms,
                        pc_retries=entry['retries'],
                        dup_ack=bool(flags & FLAG_DUP_ACK),
                        nack=bool(flags & FLAG_NACK),
                    )
                    # Always record true delivery latency (including retried DATA stalls!)
                    if entry['retries'] > 0:
                        if rtt_sample is None or total_ack_ms > rtt_sample:
                            rtt_sample = total_ack_ms
                            rtt_had_retry = True
                        if entry['retries'] >= 2 and total_ack_ms >= 25.0:
                            self._last_big_stall = {
                                'seq': k,
                                't_perf': now_perf,
                                'total_ack_ms': total_ack_ms,
                                'pc_retries': entry['retries'],
                                'idle_before_ms': float(entry.get('idle_before_ms', 0.0)),
                                'rx_burst_count': 0,
                                'rx_burst_start': now_perf,
                                'rx_burst_span_ms': 0.0,
                                'max_dup_delta_ms': 0.0,
                                'min_dup_delta_ms': 9999.0,
                                'outbound_classified': False,
                                'rx_freeze_warned': False,
                            }
                    elif k == peer_ack and rtt_sample is None:
                        rtt_sample = total_ack_ms

            if flags & FLAG_NACK:
                missing_seq = (peer_ack + 1) & 0xFFFF
                entry = self._tx_window.get(missing_seq)
                if entry and (now_perf - entry['sent_time']) >= NACK_MIN_INTERVAL_S:
                    entry['retries'] += 1
                    entry['sent_time'] = now_perf
                    self.arq_retries += 1
                    retry_flags = min(entry['retries'], 7) << 4
                    self._send_raw_ull_packet(
                        entry['pkt_type'],
                        seq=entry['seq'],
                        flags=retry_flags,
                        prev_data=entry['prev_data'],
                        payload=entry['payload'],
                    )
                    age_ms = (now_perf - entry.get('first_sent_perf', now_perf)) * 1000.0
                    self._record_timeline(
                        'UDP_RETRY',
                        t_perf=now_perf,
                        seq=entry['seq'],
                        retry=entry['retries'],
                        reason='NACK',
                        age_ms=age_ms,
                    )

            if self._uart_pending and self._uart_pending['t_cum_acked'] is None:
                if seq_diff(peer_ack, self._uart_pending['seq']) >= 0:
                    self._uart_pending['t_cum_acked'] = now_perf
            if (self._rx_discard_until_seq is not None
                    and self._uart_pending is None
                    and seq_diff(peer_ack, self._rx_discard_until_seq) >= 64):
                self._rx_discard_until_seq = None

        if rtt_sample is not None:
            self._update_rtt_sample(rtt_sample, had_retry=rtt_had_retry)
            if rtt_had_retry:
                self._record_graph_event(rtt_sample, "PC_ARQ")
            if rtt_sample >= RTT_SPIKE_LOG_MS and self._enable_wlan_diag:
                self._log_forensic_summary("RTT_SPIKE", rtt_ms=rtt_sample)

    def _send_uart_set_locked(self, settings: dict, purge: bool, resends: int = 0) -> int:
        """Atomically update _rx_discard_until_seq/_uart_pending and send PKT_UART_SET under _udp_lock."""
        ctl = UART_CTL_PURGE_RX if purge else 0
        baud = int(settings.get('baudrate', 9600))
        bits = int(settings.get('bytesize', 8))
        parity = str(settings.get('parity', 'N')).upper()[0].encode('ascii')[0]
        stops = int(settings.get('stopbits', 1))
        cfg = UART_CFG_V2_STRUCT.pack(baud, bits, parity, stops, ctl)
        next_seq = self._tx_next_seq
        prev_pending = self._uart_pending
        # Advance the stale-RX discard horizon only if:
        #   - purge=True (explicit new baud/framing/purge barrier), OR
        #   - a previous purge barrier (_rx_discard_until_seq is not None) has NOT yet been
        #     cleared by post-purge PKT_DATA (and in Strict Mode, has not yet been cumulatively
        #     ACKed — Strict Mode never gap-skips PKT_UART_SET, so cumulative ACK proves ESP
        #     already applied & purged).
        # Never re-arm _rx_discard_until_seq once it has been cleared to None (BUG-R1-02).
        carry_purge_horizon = (
            self._rx_discard_until_seq is not None
            and not (self.strict_mode and prev_pending is not None and prev_pending.get('t_cum_acked') is not None)
        )
        if purge or carry_purge_horizon:
            self._rx_discard_until_seq = next_seq
        self._uart_pending = {
            'seq': next_seq,
            'settings': {
                'baudrate': baud,
                'bytesize': bits,
                'parity': chr(parity),
                'stopbits': stops,
            },
            't_cum_acked': None,
            'resends': resends,
            'purge_active': bool(self._rx_discard_until_seq is not None),
        }
        return self._queue_and_send_sequenced_locked(PKT_UART_SET, cfg)

    def _send_uart_set(self, settings: dict, purge: bool, resends: int = 0) -> int:
        """Send PKT_UART_SET with 8-byte payload (including purge bit) and track pending ACK."""
        with self._udp_lock:
            return self._send_uart_set_locked(settings, purge=purge, resends=resends)

    def _send_uart_set_purge(self):
        """Send PKT_UART_SET with PURGE_RX for current parser settings."""
        if not self._connected.is_set() or not self.parser or not hasattr(self.parser, 'current_settings'):
            return None
        return self._send_uart_set(self.parser.current_settings, purge=True)

    def apply_uart_config(self, settings, changed_fields=None):
        """Queue an atomic in-sequence PKT_UART_SET packet over UDP Port 23."""
        if not self._connected.is_set():
            return

        baud = int(settings['baudrate'])
        bits = int(settings['bytesize'])
        parity = str(settings['parity']).upper()
        stops = int(settings['stopbits'])

        if not (ESP_BAUD_MIN <= baud <= ESP_BAUD_MAX and bits in ESP_BYTESIZES
                and parity in ESP_PARITIES and stops in ESP_STOPBITS):
            self.logger.warning(f"Unsupported UART config {baud},{bits},{parity},{stops}",
                                extra={"category": log_helpers.WARN})
            return

        norm_settings = {
            'baudrate': baud,
            'bytesize': bits,
            'parity': parity,
            'stopbits': stops,
        }
        new_fmt = f"{baud} {bits}{parity}{stops}"
        prev_fmt = None
        try:
            with self._udp_lock:
                if not self._connected.is_set():
                    return
                effective = (
                    self._uart_pending['settings']
                    if self._uart_pending is not None
                    else self._confirmed_settings
                )
                if effective is not None:
                    if (int(effective.get('baudrate', -1)) == baud
                            and int(effective.get('bytesize', -1)) == bits
                            and str(effective.get('parity', '')).upper() == parity
                            and int(effective.get('stopbits', -1)) == stops):
                        return
                    prev_fmt = (
                        f"{int(effective.get('baudrate', 0))} "
                        f"{int(effective.get('bytesize', 8))}"
                        f"{str(effective.get('parity', 'N')).upper()}"
                        f"{int(effective.get('stopbits', 1))}"
                    )
                self._purge_app_bound_state_locked()
                self._send_uart_set_locked(norm_settings, purge=True)
            self._purge_serial_tx()
            sys_msg = f"UART: {prev_fmt} → {new_fmt}" if prev_fmt else f"UART: {new_fmt}"
            self.logger.info(sys_msg, extra={"category": log_helpers.PORT_CFG})
            self.logger.info(f"UART {new_fmt}", extra={"category": log_helpers.DATA_UART})
            cap = self._data_capture
            if cap is not None:
                cap.record_uart(norm_settings, reason="change", purge=True)
        except Exception as e:
            self.logger.error(f"UART config sync error: {e}", extra={"category": log_helpers.ERR})
            self._session_down.set()

    def update_settings(self, com_setting_policy=None, force_settings=None, whitelist_settings=None,
                        parity_policy=None, bytesize_policy=None, stopbits_policy=None, baud_range=None):
        """Update runtime policy and push to ESP if needed without requiring a bridge restart."""
        if com_setting_policy is not None:
            self.com_setting_policy = com_setting_policy
        if force_settings is not None:
            self.force_settings = force_settings
        if whitelist_settings is not None:
            self.whitelist_settings = whitelist_settings
        if parity_policy is not None:
            self.parity_policy = parity_policy
        if bytesize_policy is not None:
            self.bytesize_policy = bytesize_policy
        if stopbits_policy is not None:
            self.stopbits_policy = stopbits_policy
        if baud_range is not None:
            self.baud_range = baud_range

        if self.parser:
            with self._parser_lock:
                changed = self.parser.update_policy(
                    com_setting_policy=self.com_setting_policy,
                    force_settings=self.force_settings,
                    whitelist_settings=self.whitelist_settings,
                    parity_policy=self.parity_policy,
                    bytesize_policy=self.bytesize_policy,
                    stopbits_policy=self.stopbits_policy,
                    baud_range=self.baud_range,
                )
                cur_cfg = dict(self.parser.current_settings)
            if changed:
                self.logger.info(f"Runtime settings updated ({self.com_setting_policy} mode): {changed}",
                                 extra={"category": log_helpers.PORT_CFG})
                self.apply_uart_config(cur_cfg, changed)

    def get_status(self):
        """Query the raw +STATUS line from ESP TCP Port 24."""
        try:
            reply = self.send_control_command('QUERY', expect_prefix=('+STATUS', '+QUERY'), timeout=2.5)
            return reply
        except Exception:
            return None

    def send_control_command(self, command, expect_prefix=None, timeout=2.5):
        """Execute an out-of-band ASCII control command over TCP Port 24."""
        with self._ctrl_lock:
            reply = send_esp_control_command(self.esp_host, command, timeout=timeout)
            now = time.time()
            self._last_alive_time = now
            if expect_prefix:
                prefixes = (
                    tuple(str(p).upper() for p in expect_prefix)
                    if isinstance(expect_prefix, (tuple, list))
                    else (str(expect_prefix).upper(),)
                )
                if not reply.upper().startswith(prefixes) and not reply.upper().startswith('ERR'):
                    raise RuntimeError(f"Unexpected response to '{command}': {reply}")
            return reply

    def scan_networks(self, timeout=8.0):
        """Scan 2.4GHz Wi-Fi networks via TCP Port 24 while pausing dead-link timer."""
        with self._ctrl_lock:
            nets = scan_esp_networks(self.esp_host, timeout=timeout)
            self._last_alive_time = time.time()
            return nets

    def restart_esp(self):
        """Ask the ESP to reboot; the supervisor will re-establish UDP automatically."""
        try:
            reply = self.send_control_command('RESTART', expect_prefix='OK RESTARTING', timeout=2.5)
            self._session_down.set()
            return reply
        except Exception as e:
            self.logger.error(f"Restart request failed: {e}", extra={"category": log_helpers.ERR})
            return None

    def get_active_uart_settings(self):
        """Return a snapshot dict of the currently active UART framing settings, if known."""
        with self._udp_lock:
            if self._uart_pending is not None and isinstance(self._uart_pending.get('settings'), dict):
                return dict(self._uart_pending['settings'])
            if isinstance(self._confirmed_settings, dict):
                return dict(self._confirmed_settings)
        return None

    def set_data_capture(self, recorder):
        """Attach or detach an independent DataCaptureRecorder live without interrupting traffic."""
        self._data_capture = recorder
        if recorder is not None:
            cfg = self.get_active_uart_settings()
            if cfg is not None:
                recorder.record_uart(cfg, reason="active", purge=False)

    def send_data(self, payload: bytes):
        """Send raw serial bytes to the ESP via ULL-RUDP. Returns True on success."""
        if self._app_open is False and payload:
            self.on_app_connected()
        if self.sock is None or not self._connected.is_set():
            now = time.time()
            if now - self._last_drop_log > 5.0:
                self._last_drop_log = now
                self.logger.warning("ESP not connected; dropping serial data",
                                    extra={"category": log_helpers.WARN})
            return False
        try:
            n = len(payload)
            for offset in range(0, n, MAX_UDP_PAYLOAD):
                chunk = payload[offset:offset + MAX_UDP_PAYLOAD]
                self._queue_and_send_sequenced(PKT_DATA, chunk)

            cap = self._data_capture
            if cap is not None:
                cap.record_tx(payload)
            if self.log_hex_traffic and self.logger.isEnabledFor(logging.DEBUG):
                preview = format_hex_snippet(payload)
                self.logger.debug(f"{len(payload):>3d} B | {preview}",
                                  extra={"category": log_helpers.COM2ESP, "raw_bytes": payload})
            return True
        except Exception as e:
            if not self.shutdown_event.is_set():
                self.logger.error(f"UDP Send Error: {e}", extra={"category": log_helpers.ERR})
            self._session_down.set()
            return False

    @staticmethod
    def _safe_serial_read(ser, size):
        """Read from serial port, cleanly absorbing benign Windows/com0com zero-error timeouts."""
        try:
            return ser.read(size)
        except serial.SerialException as e:
            err_str = str(e)
            if ("The operation completed successfully" in err_str or
                "None, 0" in err_str or
                "ERROR_SUCCESS" in err_str):
                return b""
            raise

    def _safe_serial_write(self, ser, data: bytes) -> int:
        """Write bytes to the serial port safely using overlapped I/O with cancellation on timeout."""
        if not ser or not data:
            return 0

        timeout_ms = min(
            SERIAL_WRITE_MAX_TIMEOUT_MS,
            SERIAL_WRITE_TIMEOUT_MS + SERIAL_WRITE_MULTIPLIER_MS * len(data),
        )
        port_handle = getattr(ser, '_port_handle', None)

        if port_handle is not None:
            try:
                return write_overlapped(port_handle, data, timeout_ms)
            except Exception as e:
                self.logger.warning(f"Unexpected error in write_overlapped: {e}",
                                    extra={"category": log_helpers.WARN})
                return 0
        elif hasattr(ser, 'write'):
            try:
                written = ser.write(data)
                return written if written is not None else len(data)
            except (serial.SerialTimeoutException, serial.SerialException) as e:
                err_str = str(e)
                if "995" in err_str or "ERROR_OPERATION_ABORTED" in err_str:
                    return len(data)
                return 0
            except Exception as e:
                if getattr(e, 'winerror', None) == 995 or '995' in str(e):
                    return len(data)
                self.logger.warning(f"Unexpected fallback serial write error: {e}",
                                    extra={"category": log_helpers.WARN})
                return 0

        return 0

    def serial_delivery_thread(self):
        """Worker thread executing non-blocking serial writes to the COM port with stall recovery."""
        self.logger.debug("Serial delivery thread started (Priority: HIGHEST)", extra={"category": log_helpers.SYS})
        set_thread_high_priority()
        try:
            while not self.shutdown_event.is_set() and not self._serial_stop_event.is_set():
                try:
                    item = self._serial_tx_queue.get(timeout=0.05)
                except queue.Empty:
                    continue

                if item is None or self.shutdown_event.is_set() or self._serial_stop_event.is_set():
                    break

                if isinstance(item, tuple) and len(item) == 3:
                    gen, t_enq, data = item
                else:
                    gen, t_enq, data = self._write_gen, time.perf_counter(), item

                if not data:
                    continue

                ser = self.ser
                if not ser or not getattr(ser, 'is_open', False):
                    continue

                off = 0
                while off < len(data):
                    if (gen != self._write_gen
                            or self._app_open is False
                            or self.shutdown_event.is_set()
                            or self._serial_stop_event.is_set()):
                        break

                    if (time.perf_counter() - t_enq) > SERIAL_WRITE_STALE_S:
                        self.health_serial_drops += 1
                        if self.strict_mode:
                            self._trigger_strict_abort(
                                STRICT_ABORT_SERIAL_DROP,
                                f"PC serial delivery stalled > {SERIAL_WRITE_STALE_S:.1f}s (refusing to discard bytes)",
                                send_rst=True,
                            )
                            break
                        now = time.time()
                        if not self._ser_tx_stalled or (now - self._last_ser_stall_log) >= SERIAL_STALL_LOG_INTERVAL_S:
                            self._last_ser_stall_log = now
                            self._ser_tx_stalled = True
                            self.logger.warning(
                                f"Stale ESP->app data discarded (> {SERIAL_WRITE_STALE_S}s); application not reading",
                                extra={"category": log_helpers.WARN}
                            )
                        break

                    t_w0 = time.perf_counter()
                    n = self._safe_serial_write(ser, data[off:])
                    t_w1 = time.perf_counter()

                    if n == 0:
                        self._ser_tx_stalled = True
                        time.sleep(0.001)
                        continue

                    self._record_timeline('SER_TX', t_perf=t_w1, nbytes=n, write_ms=(t_w1 - t_w0) * 1000.0)
                    off += n
                    if self._ser_tx_stalled:
                        self._clear_serial_tx_stall()
        finally:
            _discard_thread_overlapped_event()
            self.logger.debug("Serial delivery thread exited", extra={"category": log_helpers.SYS})

    def tx_thread(self, parser):
        """Read from serial port, parse in-band events, forward clean bytes to ESP via ULL-RUDP."""
        self.logger.debug("TX thread started (Priority: HIGHEST)", extra={"category": log_helpers.SYS})
        set_thread_high_priority()

        while not self.shutdown_event.is_set():
            try:
                ser = self.ser
                if not ser or not ser.is_open:
                    break

                while (len(self._tx_window) >= TX_WINDOW_HIGH
                       and not self.shutdown_event.is_set()
                       and self._connected.is_set()):
                    time.sleep(0.001)

                if self.shutdown_event.is_set():
                    break

                waiting = ser.in_waiting
                read_len = min(waiting, MAX_UDP_PAYLOAD) if waiting > 0 else 1
                data = self._safe_serial_read(ser, read_len)
                if not data:
                    continue

                if self._ser_tx_stalled:
                    self._clear_serial_tx_stall()

                t_ser_rx = time.perf_counter()
                self._last_ser_rx_perf = t_ser_rx
                self._last_traffic_time = time.time()

                if len(data) < MAX_UDP_PAYLOAD:
                    try:
                        more = ser.in_waiting
                        if more > 0:
                            data += self._safe_serial_read(ser, min(more, MAX_UDP_PAYLOAD - len(data)))
                    except Exception:
                        pass

                self._record_timeline('SER_RX', t_perf=t_ser_rx, nbytes=len(data))

                if self.use_com0com and parser:
                    with self._parser_lock:
                        parser.parse_and_forward(data)
                else:
                    self.send_data(data)
            except serial.SerialException as e:
                if self.shutdown_event.is_set():
                    break
                err_str = str(e)
                if "ERROR_OPERATION_ABORTED" in err_str or "995" in err_str:
                    if self.shutdown_event.is_set():
                        break
                    continue

                self.logger.error(f"TX serial read error: {e}", extra={"category": log_helpers.ERR})
                self._session_down.set()
                break
            except Exception as e:
                if self.shutdown_event.is_set():
                    break
                self.health_io_errors += 1
                self.logger.error(f"TX thread error: {e}", extra={"category": log_helpers.ERR})
                self._session_down.set()
                break

        self.logger.debug("TX thread exited", extra={"category": log_helpers.SYS})

    def _deliver_rx_bytes(self, chunk: bytes) -> bool:
        """Enqueue ordered UART bytes from ESP for asynchronous delivery to COM port."""
        if not chunk:
            return False
        if self._app_open is False:
            if self.verbose_logging and self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(f"Discarding {len(chunk)} B ESP->PC (app observed closed)",
                                  extra={"category": log_helpers.SYS})
            return False
        cap = self._data_capture
        if cap is not None:
            cap.record_rx(chunk)
        if self.log_hex_traffic and self.logger.isEnabledFor(logging.DEBUG):
            preview = format_hex_snippet(chunk)
            self.logger.debug(f"{len(chunk):>3d} B | {preview}",
                              extra={"category": log_helpers.ESP2COM, "raw_bytes": chunk})
        try:
            self._serial_tx_queue.put_nowait((self._write_gen, time.perf_counter(), chunk))
            return True
        except queue.Full:
            self.health_serial_drops += 1
            if cap is not None:
                cap.record_integrity_warning(
                    "SERIAL_DROP",
                    f"PC serial delivery queue full ({SERIAL_DELIVERY_QUEUE_MAXSIZE}); dropped {len(chunk)} B — RX DATA LOST",
                )
            now = time.time()
            if not self._ser_tx_stalled or (now - self._last_ser_stall_log) >= SERIAL_STALL_LOG_INTERVAL_S:
                self._last_ser_stall_log = now
                self.logger.warning(
                    f"Serial delivery queue full ({SERIAL_DELIVERY_QUEUE_MAXSIZE}); dropping {len(chunk)} B",
                    extra={"category": log_helpers.WARN}
                )
            self._ser_tx_stalled = True
            return False

    def _drain_rx_reorder_buf(self, out_buf: bytearray):
        """Prune stale already-delivered entries (< _rx_expected_seq) and drain contiguous packets."""
        stale_keys = [k for k in self._rx_reorder_buf if seq_diff(k, self._rx_expected_seq) < 0]
        for k in stale_keys:
            del self._rx_reorder_buf[k]
        while self._rx_expected_seq in self._rx_reorder_buf:
            payload = self._rx_reorder_buf.pop(self._rx_expected_seq)
            out_buf.extend(payload)
            self._rx_expected_seq = (self._rx_expected_seq + 1) & 0xFFFF
        if not self._rx_reorder_buf:
            self._rx_reorder_gap_start = 0.0
            self._rx_reorder_gap_seq = self._rx_expected_seq
        elif self._rx_reorder_gap_seq != self._rx_expected_seq:
            self._rx_reorder_gap_start = time.perf_counter()
            self._rx_reorder_gap_seq = self._rx_expected_seq

    def rx_thread(self, session_sock=None, session_stop=None):
        """Receive ULL-RUDP datagrams from ESP Port 23, process ACKs/PONGs, and deliver ordered UART bytes."""
        self.logger.debug("RX thread started (Priority: HIGHEST)", extra={"category": log_helpers.SYS})
        set_thread_high_priority()
        sock = session_sock or self.sock
        stop_ev = session_stop or self._session_stop
        hdr_size = ULL_HEADER_STRUCT.size

        while (not self.shutdown_event.is_set()
               and not self._session_down.is_set()
               and not stop_ev.is_set()
               and self.sock is sock
               and sock is not None):
            try:
                datagram, addr = sock.recvfrom(2048)
                if addr[0] != self._target_addr[0]:
                    continue
                if len(datagram) < hdr_size:
                    continue

                magic, pkt_type, seq, ack, prev_len, flags = ULL_HEADER_STRUCT.unpack_from(datagram, 0)
                if magic != ULL_MAGIC:
                    continue

                if pkt_type == PKT_RST:
                    if flags & FLAG_STRICT_ABORT:
                        body_off = hdr_size + prev_len
                        reason_code = datagram[body_off] if len(datagram) > body_off else STRICT_ABORT_LINK_DEAD
                        reason_txt = STRICT_ABORT_REASONS.get(reason_code, f"ESP strict abort code {reason_code}")
                        self._trigger_strict_abort(reason_code, f"ESP reported: {reason_txt}", send_rst=False)
                        break
                    if self.strict_mode:
                        self._trigger_strict_abort(
                            STRICT_ABORT_LINK_DEAD,
                            "ESP reset or lost UDP session mid-stream",
                            send_rst=False,
                        )
                        break
                    self.logger.warning(
                        "ESP reports no session (restart/timeout); re-handshaking",
                        extra={"category": log_helpers.WARN}
                    )
                    self._fast_reconnect = True
                    self._session_down.set()
                    continue

                now = time.time()
                now_perf_rx = time.perf_counter()
                self._last_alive_time = now
                self._last_traffic_time = now
                self.rx_packets_total += 1

                self._process_incoming_ack(ack, flags)

                body_len = len(datagram) - hdr_size
                if prev_len > body_len:
                    continue

                if pkt_type in (PKT_ACK, PKT_UART_ACK, PKT_SYN_ACK):
                    esp_dup_delta_ms = None
                    if pkt_type == PKT_ACK and (flags & FLAG_DUP_ACK):
                        cur_len = body_len - prev_len
                        if cur_len >= DUP_ACK_TELEM_STRUCT.size:
                            (dt_0p1ms,) = DUP_ACK_TELEM_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                            esp_dup_delta_ms = dt_0p1ms / 10.0
                            self.last_dup_esp_delta_ms = esp_dup_delta_ms
                        self._record_graph_event(max(self.last_rtt_ms, 12.0), "DUP")
                        if esp_dup_delta_ms is not None:
                            self._log_forensic_dup(esp_dup_delta_ms)
                    self._inspect_rx_anomaly(now_perf_rx, pkt_type, ack, esp_dup_delta_ms=esp_dup_delta_ms)
                    if pkt_type == PKT_UART_ACK:
                        with self._udp_lock:
                            if self._uart_pending and seq_diff(ack, self._uart_pending['seq']) >= 0:
                                self._confirmed_settings = dict(self._uart_pending['settings'])
                                self._uart_pending = None
                    self._record_timeline(
                        'UDP_RX_ACK',
                        pkt_type=pkt_type,
                        ack=ack,
                        dup_ack=bool(flags & FLAG_DUP_ACK),
                        nack=bool(flags & FLAG_NACK),
                        esp_dup_delta_ms=esp_dup_delta_ms,
                    )
                    continue

                if pkt_type == PKT_PONG:
                    cur_len = body_len - prev_len
                    if cur_len >= PING_PAYLOAD_STRUCT.size:
                        if cur_len >= PONG_TELEM_STRUCT.size:
                            heap_now = 0
                            heap_min = 0
                            heap_max_blk = 0
                            rx_ovr_raw = None
                            if cur_len >= PONG_RF_TELEM_STRUCT.size:
                                if cur_len >= PONG_FULL_TELEM_STRUCT.size:
                                    (
                                        token, vcc_now, vcc_min,
                                        esp_rssi, esp_noise,
                                        mac_ackto16, mac_coll16, mac_txok16,
                                        heap_now, heap_min, heap_max_blk,
                                        rx_ovr_raw,
                                    ) = PONG_FULL_TELEM_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                                elif cur_len >= PONG_HEALTH_TELEM_STRUCT.size:
                                    (
                                        token, vcc_now, vcc_min,
                                        esp_rssi, esp_noise,
                                        mac_ackto16, mac_coll16, mac_txok16,
                                        heap_now, heap_min, heap_max_blk,
                                    ) = PONG_HEALTH_TELEM_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                                else:
                                    (
                                        token, vcc_now, vcc_min,
                                        esp_rssi, esp_noise,
                                        mac_ackto16, mac_coll16, mac_txok16,
                                    ) = PONG_RF_TELEM_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                                if -120 <= esp_rssi <= -5:
                                    self.esp_rssi_dbm = int(esp_rssi)
                                elif esp_rssi == 0:
                                    self.esp_rssi_dbm = None
                                if -115 <= esp_noise <= -40:
                                    self.esp_noise_dbm = int(esp_noise)
                                elif esp_noise == 0:
                                    self.esp_noise_dbm = None
                                if self._esp_mac_last_raw is None:
                                    self._esp_mac_last_raw = (mac_ackto16, mac_coll16, mac_txok16)
                                else:
                                    prev_at, prev_co, prev_ok = self._esp_mac_last_raw
                                    self.esp_mac_ack_to += (mac_ackto16 - prev_at) & 0xFFFF
                                    self.esp_mac_coll += (mac_coll16 - prev_co) & 0xFFFF
                                    self.esp_mac_tx_ok += (mac_txok16 - prev_ok) & 0xFFFF
                                    self._esp_mac_last_raw = (mac_ackto16, mac_coll16, mac_txok16)
                            else:
                                token, vcc_now, vcc_min = PONG_TELEM_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                            if rx_ovr_raw is not None:
                                if self._esp_rx_overruns_last_raw is None:
                                    self._esp_rx_overruns_last_raw = rx_ovr_raw
                                    if rx_ovr_raw > 0:
                                        self.esp_rx_overruns += rx_ovr_raw
                                        self.health_rx_overruns += rx_ovr_raw
                                        cap = self._data_capture
                                        if cap is not None:
                                            cap.record_integrity_warning(
                                                "ESP_RX_OVERRUN",
                                                f"ESP UART0 RX buffer overflow ({rx_ovr_raw} event(s)) — RX DATA MAY BE LOST/CORRUPTED",
                                            )
                                        self.logger.error(
                                            f"ESP UART0 RX buffer overflow detected ({rx_ovr_raw} overrun event(s)) — bytes lost on ESP RX!",
                                            extra={"category": log_helpers.ERR},
                                        )
                                        if self.strict_mode:
                                            self._trigger_strict_abort(
                                                STRICT_ABORT_UART_OVERRUN,
                                                f"ESP UART0 RX buffer overflow ({rx_ovr_raw} event(s))",
                                                send_rst=True,
                                            )
                                            break
                                else:
                                    delta_ovr = (rx_ovr_raw - self._esp_rx_overruns_last_raw) & 0xFFFF
                                    self._esp_rx_overruns_last_raw = rx_ovr_raw
                                    if delta_ovr > 0:
                                        self.esp_rx_overruns += delta_ovr
                                        self.health_rx_overruns += delta_ovr
                                        cap = self._data_capture
                                        if cap is not None:
                                            cap.record_integrity_warning(
                                                "ESP_RX_OVERRUN",
                                                f"+{delta_ovr} ESP UART0 RX buffer overrun (total={self.esp_rx_overruns}) — RX DATA MAY BE LOST/CORRUPTED",
                                            )
                                        self.logger.error(
                                            f"ESP UART0 RX buffer overflow! +{delta_ovr} overrun event(s) (total={self.esp_rx_overruns}) — target streamed faster than Wi-Fi drained",
                                            extra={"category": log_helpers.ERR},
                                        )
                                        if self.strict_mode:
                                            self._trigger_strict_abort(
                                                STRICT_ABORT_UART_OVERRUN,
                                                f"ESP UART0 RX buffer overflow (+{delta_ovr} event(s))",
                                                send_rst=True,
                                            )
                                            break
                            if heap_now > 0:
                                self.esp_free_heap = int(heap_now)
                                self.esp_min_heap = int(heap_min) if heap_min > 0 else int(heap_now)
                                self.esp_max_free_block = int(heap_max_blk)
                                is_crit = (
                                    self.esp_free_heap < ESP_HEAP_CRIT_BYTES
                                    or (0 < self.esp_max_free_block < ESP_HEAP_BLK_CRIT_BYTES)
                                )
                                is_warn = (
                                    self.esp_free_heap < ESP_HEAP_WARN_BYTES
                                    or (0 < self.esp_max_free_block < ESP_HEAP_BLK_WARN_BYTES)
                                )
                                is_recovered = (
                                    self.esp_free_heap >= ESP_HEAP_RECOVER_BYTES
                                    and (self.esp_max_free_block == 0 or self.esp_max_free_block >= ESP_HEAP_BLK_RECOVER_BYTES)
                                )
                                if is_crit and self._heap_warn_level < 2:
                                    self._heap_warn_level = 2
                                    self._heap_min_warned = True
                                    self.health_low_ram_alerts += 1
                                    self.logger.error(
                                        f"ESP critically low RAM! Free={self.esp_free_heap / 1024.0:.1f} KB, "
                                        f"Min={self.esp_min_heap / 1024.0:.1f} KB, "
                                        f"MaxBlock={self.esp_max_free_block / 1024.0:.1f} KB (OOM/OTA failure risk)",
                                        extra={"category": log_helpers.ERR},
                                    )
                                elif is_warn and self._heap_warn_level == 0:
                                    self._heap_warn_level = 1
                                    self._heap_min_warned = True
                                    self.health_low_ram_alerts += 1
                                    self.logger.warning(
                                        f"ESP low free RAM detected! Free={self.esp_free_heap / 1024.0:.1f} KB, "
                                        f"Min={self.esp_min_heap / 1024.0:.1f} KB, "
                                        f"MaxBlock={self.esp_max_free_block / 1024.0:.1f} KB",
                                        extra={"category": log_helpers.WARN},
                                    )
                                elif is_recovered and self._heap_warn_level > 0:
                                    self._heap_warn_level = 0
                                    self.logger.info(
                                        f"ESP free RAM recovered: Free={self.esp_free_heap / 1024.0:.1f} KB, "
                                        f"MaxBlock={self.esp_max_free_block / 1024.0:.1f} KB",
                                        extra={"category": log_helpers.SYS},
                                    )
                                elif (
                                    0 < self.esp_min_heap < ESP_HEAP_WARN_BYTES
                                    and not self._heap_min_warned
                                    and self._heap_warn_level == 0
                                ):
                                    self._heap_min_warned = True
                                    self.health_low_ram_alerts += 1
                                    self.logger.warning(
                                        f"ESP transient low RAM dip recorded! Min={self.esp_min_heap / 1024.0:.1f} KB "
                                        f"(Now={self.esp_free_heap / 1024.0:.1f} KB, "
                                        f"MaxBlock={self.esp_max_free_block / 1024.0:.1f} KB)",
                                        extra={"category": log_helpers.WARN},
                                    )
                            if vcc_now == 0:
                                self.esp_vcc_mv = 0
                                self.esp_vcc_min_mv = 0
                            elif 1500 <= vcc_now <= 4500:
                                self.esp_vcc_mv = vcc_now
                                self.esp_vcc_min_mv = vcc_min if (1500 <= vcc_min <= 4500) else vcc_now
                                if self.esp_vcc_min_mv < 3050 and not self._vcc_sag_warned:
                                    self._vcc_sag_warned = True
                                    self.logger.warning(
                                        f"ESP 3.3V power rail sag detected! Now={self.esp_vcc_mv} mV, "
                                        f"Min={self.esp_vcc_min_mv} mV (check regulator & 470uF bulk cap)",
                                        extra={"category": log_helpers.WARN},
                                    )
                        else:
                            (token,) = PING_PAYLOAD_STRUCT.unpack_from(datagram, hdr_size + prev_len)
                        t0 = self._ping_send_times.pop(token, None)
                        if t0 is not None:
                            rtt_ms = (time.perf_counter() - t0) * 1000.0
                            self._record_timeline('UDP_RX_PONG', token=token, rtt_ms=rtt_ms, ack=ack)
                            self._update_rtt_sample(rtt_ms)
                            if rtt_ms >= max(RTT_SPIKE_LOG_MS, 50.0):
                                if self._enable_wlan_diag:
                                    self._log_forensic_summary("RTT_SPIKE", rtt_ms=rtt_ms, extra_note="keep-alive")
                                elif not self._is_forensic_quiet_period():
                                    self.logger.warning(f"Wi-Fi latency spike: {rtt_ms:.0f} ms",
                                                        extra={"category": log_helpers.WARN})
                    continue

                if pkt_type == PKT_DATA:
                    self._inspect_rx_anomaly(now_perf_rx, pkt_type, ack)
                    cur_offset = hdr_size + prev_len
                    cur_data = datagram[cur_offset:]
                    prev_data = datagram[hdr_size:cur_offset] if prev_len > 0 else b""
                    esp_retries = (flags & FLAG_RETRY_MASK) >> 4
                    esp_fast_uart = bool(flags & FLAG_FAST_UART)
                    gross_desync_info = None

                    with self._udp_lock:
                        diff = seq_diff(seq, self._rx_expected_seq)
                        stale = (
                            self._rx_discard_until_seq is not None
                            and seq_diff(ack, self._rx_discard_until_seq) < 0
                        )
                        if not stale and self._rx_discard_until_seq is not None:
                            self._rx_discard_until_seq = None
                            if self._uart_pending is not None:
                                self._uart_pending['purge_active'] = False

                        if stale:
                            cur_data = b""
                            prev_data = b""

                        if diff < 0:
                            if esp_retries > 0:
                                self.esp_arq_retries += 1
                                self._record_graph_event(max(self.last_rtt_ms, 12.0), "ESP_ARQ")
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_DUP_ACK)
                        elif self._serial_tx_queue.full() and self._app_open is not False and (cur_data or prev_data):
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_NONE)
                        elif diff == 0:
                            if esp_retries > 0:
                                self.esp_arq_retries += esp_retries
                                self._record_graph_event(max(self.last_rtt_ms, 12.0), "ESP_ARQ")
                            to_deliver = bytearray(cur_data)
                            self._rx_expected_seq = (self._rx_expected_seq + 1) & 0xFFFF
                            self._drain_rx_reorder_buf(to_deliver)
                            ack_flags = FLAG_NACK if self._rx_reorder_buf else FLAG_NONE
                            self._send_raw_ull_packet(PKT_ACK, flags=ack_flags)
                            if to_deliver:
                                self._deliver_rx_bytes(bytes(to_deliver))
                        elif diff == 1 and prev_len > 0:
                            if esp_retries > 0:
                                self.esp_arq_retries += esp_retries
                                self._record_graph_event(max(self.last_rtt_ms, 12.0), "ESP_ARQ")
                            self.fec_recoveries += 1
                            self._record_graph_event(max(self.last_rtt_ms, 4.0), "FEC")
                            to_deliver = bytearray(prev_data)
                            to_deliver.extend(cur_data)
                            self._rx_reorder_buf.pop(seq, None)
                            self._rx_expected_seq = (self._rx_expected_seq + 2) & 0xFFFF
                            self._drain_rx_reorder_buf(to_deliver)
                            ack_flags = FLAG_NACK if self._rx_reorder_buf else FLAG_NONE
                            self._send_raw_ull_packet(PKT_ACK, flags=ack_flags)
                            if to_deliver:
                                self._deliver_rx_bytes(bytes(to_deliver))
                        elif diff > GROSS_DESYNC_DIFF:
                            if self.strict_mode:
                                gross_desync_info = (self._rx_expected_seq, (seq + 1) & 0xFFFF)
                            else:
                                if esp_retries > 0:
                                    self.esp_arq_retries += esp_retries
                                old_expected = self._rx_expected_seq
                                new_expected = (seq + 1) & 0xFFFF
                                self._rx_reorder_buf.clear()
                                self._rx_reorder_gap_start = 0.0
                                self._rx_expected_seq = new_expected
                                self._rx_reorder_gap_seq = new_expected
                                self._send_raw_ull_packet(PKT_ACK, flags=FLAG_NONE)
                                if cur_data:
                                    self._deliver_rx_bytes(cur_data)
                                gross_desync_info = (old_expected, new_expected)
                        else:
                            if esp_retries > 0:
                                if seq not in self._rx_reorder_buf:
                                    self.esp_arq_retries += esp_retries
                                else:
                                    self.esp_arq_retries += 1
                            self._rx_reorder_buf[seq] = cur_data
                            if self._rx_reorder_gap_start == 0.0 or self._rx_reorder_gap_seq != self._rx_expected_seq:
                                self._rx_reorder_gap_start = time.perf_counter()
                                self._rx_reorder_gap_seq = self._rx_expected_seq
                            self._send_raw_ull_packet(PKT_ACK, flags=FLAG_NACK)

                    self._record_timeline(
                        'UDP_RX_DATA',
                        seq=seq,
                        ack=ack,
                        nbytes=len(cur_data),
                        prev_len=prev_len,
                        esp_retries=esp_retries,
                        esp_fast_uart=esp_fast_uart,
                        diff=diff,
                    )
                    if gross_desync_info is not None:
                        old_exp, new_exp = gross_desync_info
                        if self.strict_mode:
                            self._trigger_strict_abort(
                                STRICT_ABORT_GROSS_DESYNC,
                                f"Gross RX sequence desync (seq={seq}, expected={old_exp}, diff={diff} > {GROSS_DESYNC_DIFF})",
                                send_rst=True,
                            )
                            break
                        self.health_seq_skips += 1
                        cap = self._data_capture
                        if cap is not None:
                            cap.record_integrity_warning(
                                "GAP_SKIP",
                                f"Gross RX sequence desync (seq={seq}, expected={old_exp}, diff={diff}) — RX DATA MAY BE MISSING/CORRUPTED",
                            )
                        self.logger.warning(
                            f"Gross sequence desynchronization: seq={seq}, expected={old_exp}, "
                            f"diff={diff} > {GROSS_DESYNC_DIFF}; resetting reorder buffer and fast-forwarding to {new_exp}",
                            extra={"category": log_helpers.WARN}
                        )
                        self._record_timeline(
                            'GROSS_DESYNC_RECOVERY',
                            t_perf=time.perf_counter(),
                            old_expected=old_exp,
                            new_expected=new_exp,
                            seq=seq,
                            diff=diff,
                        )

            except (socket.timeout, TimeoutError):
                continue
            except ConnectionResetError:
                continue
            except Exception as e:
                if (self.shutdown_event.is_set()
                        or self._session_down.is_set()
                        or stop_ev.is_set()
                        or self.sock is not sock):
                    break
                self.logger.error(f"UDP RX error: {e}", extra={"category": log_helpers.ERR})
                break

        stop_ev.set()
        if self.sock is sock:
            self._session_down.set()
        self.logger.debug("RX thread exited", extra={"category": log_helpers.SYS})

    def heartbeat_thread(self, session_sock=None, session_stop=None):
        """High-resolution 12ms Fast-ARQ retransmission loop + 100ms UDP keep-alive + 1.0s dead-link monitor."""
        enable_high_resolution_timer()
        try:
            set_thread_high_priority()
            sock = session_sock or self.sock
            stop_ev = session_stop or self._session_stop
            self._last_alive_time = time.time()
            last_ping_sent = time.time()
            ping_seq_counter = 1
            last_stall_warn_t = 0.0
            in_unittest = "unittest" in sys.modules

            while True:
                t_before_wait = time.perf_counter()
                if self.shutdown_event.wait(HEARTBEAT_STEP_S):
                    break
                now_perf = time.perf_counter()
                overshoot_ms = (now_perf - t_before_wait - HEARTBEAT_STEP_S) * 1000.0
                if not in_unittest and overshoot_ms >= 35.0 and (now_perf - last_stall_warn_t) >= 2.0:
                    last_stall_warn_t = now_perf
                    self.health_os_stalls += 1
                    self._record_graph_event(max(self.last_rtt_ms, overshoot_ms), "STALL")
                    self.logger.warning(
                        f"[FORENSIC] PC_OS_OR_DISK_STALL: Bridge thread frozen for {overshoot_ms:.1f}ms "
                        f"(Windows OS / slow HDD / page-fault stall on laptop)",
                        extra={"category": log_helpers.WARN},
                    )
                if (self._session_down.is_set()
                        or self.shutdown_event.is_set()
                        or stop_ev.is_set()
                        or self.sock is not sock):
                    break

                now_wall = time.time()

                ctrl_busy = self._ctrl_lock.locked()
                if ctrl_busy:
                    self._last_alive_time = now_wall
                else:
                    if (now_wall - self._last_alive_time) >= LINK_DEAD_TIMEOUT:
                        if not self.shutdown_event.is_set() and not stop_ev.is_set() and self.sock is sock:
                            if self.strict_mode:
                                self._trigger_strict_abort(
                                    STRICT_ABORT_LINK_DEAD,
                                    f"No UDP response from ESP for {LINK_DEAD_TIMEOUT:.1f}s",
                                    send_rst=True,
                                )
                            else:
                                self.logger.error(
                                    f"No UDP response from ESP for {LINK_DEAD_TIMEOUT:.1f}s; triggering fast re-sync",
                                    extra={"category": log_helpers.ERR}
                                )
                                self._session_down.set()
                        stop_ev.set()
                        break

                tx_stall_abort = None
                with self._udp_lock:
                    if self._tx_window:
                        baud = self._confirmed_settings.get('baudrate', 9600) if self._confirmed_settings else 9600
                        unacked_payload_bytes = sum(len(e['payload']) for e in self._tx_window.values())
                        # Include ESP's already-ACKed TX ring + HW FIFO drain budget (2,176 B)
                        # and worst-case 12-bit serial framing (e.g. 8E2/8O2) so low-baud drains
                        # before PKT_UART_SET / next PKT_DATA never falsely trip the watchdog (BUG-R2-01).
                        total_drain_bytes = unacked_payload_bytes + config.ESP_UART_TX_BUFFER_BYTES
                        stall_limit = config.STALL_WATCHDOG_BASE_S + (total_drain_bytes * 12.0 / max(ESP_BAUD_MIN, baud))
                        if (now_perf - self._last_ack_progress) > stall_limit:
                            if self.strict_mode:
                                tx_stall_abort = (
                                    f"TX window stall watchdog expired "
                                    f"({now_perf - self._last_ack_progress:.2f}s > {stall_limit:.2f}s)"
                                )
                            else:
                                self.logger.error(
                                    f"TX window stall watchdog expired ({now_perf - self._last_ack_progress:.2f}s > {stall_limit:.2f}s); resetting session",
                                    extra={"category": log_helpers.ERR}
                                )
                                self._session_down.set()
                                stop_ev.set()
                                break

                        if tx_stall_abort is None:
                            for seq, entry in list(self._tx_window.items()):
                                r = entry['retries']
                                rto = self._compute_live_arq_rto(r)
                                if (now_perf - entry['sent_time']) >= rto:
                                    entry['retries'] += 1
                                    entry['sent_time'] = now_perf
                                    self.arq_retries += 1
                                    try:
                                        retry_flags = min(entry['retries'], 7) << 4
                                        self._send_raw_ull_packet(
                                            entry['pkt_type'],
                                            seq=entry['seq'],
                                            flags=retry_flags,
                                            prev_data=entry['prev_data'],
                                            payload=entry['payload'],
                                        )
                                        age_ms = (now_perf - entry.get('first_sent_perf', now_perf)) * 1000.0
                                        self._record_timeline(
                                            'UDP_RETRY',
                                            t_perf=now_perf,
                                            seq=entry['seq'],
                                            retry=entry['retries'],
                                            reason=f'RTO_{int(rto*1000)}MS',
                                            age_ms=age_ms,
                                        )
                                    except Exception:
                                        pass

                if tx_stall_abort is not None:
                    self._trigger_strict_abort(
                        STRICT_ABORT_LINK_DEAD,
                        tx_stall_abort,
                        send_rst=True,
                    )
                    stop_ev.set()
                    break

                # UART_SET resend safety net (P6.4) — atomic check+send under _udp_lock
                uart_resend_attempt = None
                with self._udp_lock:
                    if self._uart_pending and self._uart_pending['t_cum_acked'] is not None:
                        if ((now_perf - self._uart_pending['t_cum_acked']) >= UART_SET_RESEND_DELAY_S
                                and self._uart_pending['resends'] < UART_SET_MAX_RESENDS):
                            next_resends = self._uart_pending['resends'] + 1
                            settings_to_resend = dict(self._uart_pending['settings'])
                            try:
                                self._send_uart_set_locked(settings_to_resend, purge=False, resends=next_resends)
                                uart_resend_attempt = next_resends
                            except OSError:
                                if not self.shutdown_event.is_set():
                                    self._session_down.set()
                                stop_ev.set()
                                break

                if uart_resend_attempt is not None:
                    self.logger.warning(
                        f"Resending PKT_UART_SET without purge (attempt {uart_resend_attempt} of {UART_SET_MAX_RESENDS})",
                        extra={"category": log_helpers.WARN}
                    )

                # Reorder buffer aging and sequence hole skipping (atomic delivery under _udp_lock)
                gap_skip_log = None
                strict_gap_abort = None
                with self._udp_lock:
                    if self._rx_reorder_buf:
                        stale_keys = [k for k in self._rx_reorder_buf if seq_diff(k, self._rx_expected_seq) < 0]
                        for k in stale_keys:
                            del self._rx_reorder_buf[k]
                        if not self._rx_reorder_buf:
                            self._rx_reorder_gap_start = 0.0
                            self._rx_reorder_gap_seq = self._rx_expected_seq
                    if (self._rx_reorder_buf
                            and self._rx_reorder_gap_start > 0.0
                            and not (self._serial_tx_queue.full() and self._app_open is not False)):
                        gap_age = now_perf - self._rx_reorder_gap_start
                        if gap_age >= self.desync_gap_timeout_s:
                            old_expected = self._rx_expected_seq
                            lowest_seq = min(
                                self._rx_reorder_buf.keys(),
                                key=lambda s: seq_diff(s, self._rx_expected_seq)
                            )
                            skipped_count = seq_diff(lowest_seq, old_expected)
                            if skipped_count > 0:
                                if self.strict_mode:
                                    strict_gap_abort = (old_expected, lowest_seq, skipped_count, gap_age)
                                else:
                                    self._rx_expected_seq = lowest_seq
                                    drain_buf = bytearray()
                                    self._drain_rx_reorder_buf(drain_buf)
                                    if self._rx_reorder_buf:
                                        self._rx_reorder_gap_start = now_perf
                                        self._rx_reorder_gap_seq = self._rx_expected_seq
                                        skip_flags = FLAG_NACK
                                    else:
                                        self._rx_reorder_gap_start = 0.0
                                        self._rx_reorder_gap_seq = self._rx_expected_seq
                                        skip_flags = FLAG_NONE
                                    try:
                                        self._send_raw_ull_packet(PKT_ACK, flags=skip_flags)
                                    except OSError:
                                        if not self.shutdown_event.is_set():
                                            self._session_down.set()
                                        stop_ev.set()
                                        break
                                    if drain_buf:
                                        self._deliver_rx_bytes(bytes(drain_buf))
                                    gap_skip_log = (old_expected, lowest_seq, skipped_count, gap_age)

                if strict_gap_abort is not None:
                    old_exp, low_seq, skipped_cnt, g_age = strict_gap_abort
                    self._trigger_strict_abort(
                        STRICT_ABORT_RX_GAP,
                        f"RX reorder gap timeout ({g_age * 1000.0:.1f}ms >= {self.desync_gap_timeout_s * 1000.0:.1f}ms; "
                        f"missing seq [{old_exp}..{(low_seq - 1) & 0xFFFF}], {skipped_cnt} pkts)",
                        send_rst=True,
                    )
                    stop_ev.set()
                    break

                if gap_skip_log is not None:
                    self.health_seq_skips += 1
                    old_exp, low_seq, skipped_cnt, g_age = gap_skip_log
                    cap = self._data_capture
                    if cap is not None:
                        cap.record_integrity_warning(
                            "GAP_SKIP",
                            f"Reorder gap timeout ({g_age * 1000.0:.1f}ms): skipped {skipped_cnt} packet(s) [seq {old_exp}..{(low_seq - 1) & 0xFFFF}] — RX DATA MISSING/CORRUPTED",
                        )
                    self.logger.warning(
                        f"Reorder gap timeout ({g_age * 1000.0:.1f}ms >= {self.desync_gap_timeout_s * 1000.0:.1f}ms): "
                        f"skipping seq hole [{old_exp}..{(low_seq - 1) & 0xFFFF}] ({skipped_cnt} pkts), "
                        f"advancing expected seq to {low_seq}",
                        extra={"category": log_helpers.WARN}
                    )
                    self._record_timeline(
                        'DESYNC_GAP_SKIP',
                        t_perf=now_perf,
                        old_expected=old_exp,
                        new_expected=low_seq,
                        skipped=skipped_cnt,
                        gap_age_ms=g_age * 1000.0,
                    )

                idle_time = now_wall - self._last_traffic_time
                since_alive = now_wall - self._last_alive_time
                since_ping = now_wall - last_ping_sent
                if (
                    idle_time >= KEEPALIVE_IDLE_S
                    or since_alive >= PING_FORCE_INTERVAL_S
                    or since_ping >= PING_TELEM_REFRESH_S
                ) and (since_ping >= KEEPALIVE_IDLE_S):
                    last_ping_sent = now_wall
                    token = ping_seq_counter & 0xFFFFFFFF
                    ping_seq_counter += 1
                    if len(self._ping_send_times) > 32:
                        self._ping_send_times.clear()
                    self._ping_send_times[token] = now_perf
                    ping_payload = PING_PAYLOAD_STRUCT.pack(token)
                    with self._udp_lock:
                        try:
                            self._send_raw_ull_packet(PKT_PING, seq=0, flags=FLAG_NONE, payload=ping_payload)
                            self._record_timeline('UDP_TX_PING', t_perf=now_perf, token=token)
                        except Exception:
                            pass
        except Exception as e:
            if not self.shutdown_event.is_set() and not self._session_down.is_set():
                self.health_io_errors += 1
                self.logger.error(f"Heartbeat thread error: {e}", extra={"category": log_helpers.ERR})
                self._session_down.set()
            try:
                (session_stop or self._session_stop).set()
            except Exception:
                pass
        finally:
            disable_high_resolution_timer()

    def _close_esp(self):
        """Close the UDP socket cleanly."""
        self._connected.clear()
        self._session_stop.set()
        sock = self.sock
        self.sock = None
        if sock:
            try:
                sock.close()
            except Exception:
                pass

    def _close_serial(self):
        """Close the serial port safely and stop delivery thread."""
        self._serial_stop_event.set()
        self._purge_serial_tx()
        dt = self._serial_delivery_thread_ref
        if dt and dt.is_alive() and threading.current_thread() != dt:
            try:
                self._serial_tx_queue.put_nowait(None)
            except Exception:
                pass
            dt.join(timeout=1.0)
        self._serial_delivery_thread_ref = None

        with self._serial_lock:
            ser = self.ser
            self.ser = None
            if ser:
                try:
                    if ser.is_open:
                        ser.close()
                except Exception as e:
                    self.logger.debug(f"Bridge stop serial cleanup error: {e}")

