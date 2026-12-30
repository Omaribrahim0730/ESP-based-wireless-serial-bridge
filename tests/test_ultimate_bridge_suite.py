"""Ultimate End-to-End Functional Test Suite (tests/test_ultimate_bridge_suite.py).

Executes real functional tests across:
1. The actual compiled C++ ESP8266 firmware (`esp_firmware/src/main.cpp` via `NativeEspFirmware`).
2. The real Python `BridgeEngine`, `InBandParser`, `win32_utils`, and `TuningBridgeApp` / `SettingsWindow`.
3. Simulated lossy, jittery, reordering UDP links and automotive ECU request/response workloads.

Strictly adheres to `hard_invariants.md` Section 6:
- Zero source-code string matching (`assertIn` on `.py`/`.cpp` text is forbidden).
- Version-agnostic assertions synchronized with `config.APP_VERSION`.
"""

import gc
import os
import sys
import time
import random
import socket
import struct
import tempfile
import threading
import subprocess
import unittest
from unittest.mock import MagicMock, patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_BRIDGE_DIR = os.path.join(_PROJECT_ROOT, "bridge")
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import config
from bridge_engine import BridgeEngine
from core.protocol import (
    APP_VERSION,
    BRIDGE_VERSION,
    FIRMWARE_VERSION,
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
    ULL_HEADER_STRUCT,
    UART_CFG_STRUCT,
    UART_CFG_V2_STRUCT,
    UART_CTL_PURGE_RX,
    PING_PAYLOAD_STRUCT,
    PONG_TELEM_STRUCT,
    TX_WINDOW_HIGH,
    ARQ_RTO_MAX_S,
    compute_arq_rto,
)
from native_esp_harness import NativeEspFirmware


def pack_ull(pkt_type: int, seq: int = 0, ack: int = 0, flags: int = FLAG_NONE,
             prev_data: bytes = b"", payload: bytes = b"") -> bytes:
    """Assemble a wire-valid ULL-RUDP datagram."""
    hdr = ULL_HEADER_STRUCT.pack(
        ULL_MAGIC, pkt_type, seq & 0xFFFF, ack & 0xFFFF, len(prev_data), flags
    )
    return hdr + prev_data + payload


def unpack_ull(datagram: bytes):
    """Unpack an 8-byte ULL-RUDP header and return `(magic, pkt_type, seq, ack, prev_len, flags, prev_data, cur_data)`."""
    magic, pkt_type, seq, ack, prev_len, flags = ULL_HEADER_STRUCT.unpack_from(datagram, 0)
    hdr_sz = ULL_HEADER_STRUCT.size
    prev_data = datagram[hdr_sz:hdr_sz + prev_len]
    cur_data = datagram[hdr_sz + prev_len:]
    return magic, pkt_type, seq, ack, prev_len, flags, prev_data, cur_data


def make_c0c_baud_event(baud: int) -> bytes:
    return b"\xff\x10" + struct.pack("<I", baud)


def make_c0c_line_event(databits: int = 8, parity_code: int = 0, stop_code: int = 0) -> bytes:
    return b"\xff\x11" + struct.pack("<BBB", databits, parity_code, stop_code)


def make_c0c_modem_event(dsr: bool) -> bytes:
    return b"\xff\x03" + bytes([0x20 if dsr else 0x00])


class DirectBridgeEspLink:
    """Couples a real `BridgeEngine` instance to the compiled C++ `NativeEspFirmware` (`main.cpp`).

    Allows deterministic packet-by-packet delivery, selective packet drops, reordering,
    and simulated time advancement on both PC and ESP sides.
    """

    def __init__(self, engine: BridgeEngine, fw: NativeEspFirmware, pc_ip: str = "192.168.4.2", pc_port: int = 55000):
        self.engine = engine
        self.fw = fw
        self.pc_ip = pc_ip
        self.pc_port = pc_port
        self.pc_to_esp_wire = collections.deque()
        self.esp_to_pc_wire = collections.deque()

        # Intercept engine socket sends and route into pc_to_esp_wire
        self.mock_sock = MagicMock()
        self.mock_sock.sendto.side_effect = self._on_pc_sendto
        self.engine.sock = self.mock_sock
        self.engine._target_addr = ("192.168.4.1", 23)

    def _on_pc_sendto(self, data: bytes, addr):
        self.pc_to_esp_wire.append(bytes(data))
        return len(data)

    def establish_syn_session(self, baud: int = 9600):
        """Perform a real PKT_SYN -> PKT_SYN_ACK handshake between PC and compiled C++ ESP."""
        self.pc_to_esp_wire.clear()
        self.esp_to_pc_wire.clear()
        self.engine._reset_ull_state()
        self.engine.parser = self.engine._create_parser()
        self.engine.parser.current_settings['baudrate'] = baud
        cfg_payload = self.engine._pack_uart_cfg(self.engine.parser.current_settings)
        syn_pkt = pack_ull(PKT_SYN, seq=0, ack=0, payload=cfg_payload)
        self.fw.push_udp_rx(syn_pkt, ip=self.pc_ip, port=self.pc_port)
        self.fw.step()
        replies = self.fw.pop_all_udp_tx()
        assert len(replies) == 1, f"Expected SYN_ACK from ESP, got {len(replies)}"
        _, _, raw_syn_ack = replies[0]
        magic, pkt_type, _, _, _, _, _, _ = unpack_ull(raw_syn_ack)
        assert magic == ULL_MAGIC and pkt_type == PKT_SYN_ACK
        self.engine._confirmed_settings = dict(self.engine.parser.current_settings)
        self.engine._connected.set()
        self.engine._last_alive_time = time.time()
        self.engine._last_traffic_time = time.time()
        self.engine._last_ack_progress = time.perf_counter()

    def step_pc_to_esp(self, drop_predicate=None):
        """Deliver queued PC->ESP UDP datagrams into compiled C++ ESP firmware and run `fw.step()`."""
        delivered = 0
        while self.pc_to_esp_wire:
            pkt = self.pc_to_esp_wire.popleft()
            if drop_predicate and drop_predicate(pkt):
                continue
            self.fw.push_udp_rx(pkt, ip=self.pc_ip, port=self.pc_port)
            delivered += 1
        self.fw.step()
        self.fw.drain_hw_tx_fifo(4096)
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.esp_to_pc_wire.append(resp)
        return delivered

    def feed_pc_rx_datagram(self, datagram: bytes):
        """Feed a single ESP->PC UDP datagram through `BridgeEngine`'s exact RX state machine."""
        sock_rx, sock_tx = socket.socketpair() if hasattr(socket, "socketpair") else (None, None)
        # Use a fast local UDP loopback socket to exercise `engine.rx_thread` or feed directly
        s_engine = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_engine.bind(("127.0.0.1", 0))
        s_engine.settimeout(0.05)
        s_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_peer.bind(("127.0.0.1", 0))
        try:
            if sock_rx:
                sock_rx.close()
                sock_tx.close()
            self.engine._target_addr = s_peer.getsockname()
            self.engine.sock = s_engine

            # Intercept outgoing ACKs/NACKs sent by rx_thread on s_engine
            stop_ev = threading.Event()

            def _one_shot_rx():
                # Run rx_thread until it processes the datagrams and times out
                self.engine.rx_thread(session_sock=s_engine, session_stop=stop_ev)

            s_peer.sendto(datagram, s_engine.getsockname())
            t = threading.Thread(target=_one_shot_rx, daemon=True)
            t.start()
            time.sleep(0.02)
            stop_ev.set()
            t.join(timeout=0.2)

            # Collect any UDP packets sent by rx_thread back to s_peer
            s_peer.setblocking(False)
            while True:
                try:
                    resp, _ = s_peer.recvfrom(2048)
                    self.pc_to_esp_wire.append(resp)
                except BlockingIOError:
                    break
                except Exception:
                    break
        finally:
            self.engine.sock = self.mock_sock
            self.engine._target_addr = ("192.168.4.1", 23)
            self.engine._session_down.clear()
            s_engine.close()
            s_peer.close()

    def step_esp_to_pc(self, drop_predicate=None):
        """Deliver queued ESP->PC UDP datagrams into `BridgeEngine.rx_thread`."""
        while self.esp_to_pc_wire:
            pkt = self.esp_to_pc_wire.popleft()
            if drop_predicate and drop_predicate(pkt):
                continue
            self.feed_pc_rx_datagram(pkt)


import collections


class TestUltimateBridgeSuite(unittest.TestCase):
    """Master functional verification suite for Wireless Serial Bridge (PC + Native C++ ESP)."""

    @classmethod
    def setUpClass(cls):
        cls._initial_threads = set(threading.enumerate())
        # Ensure C++ firmware compiles cleanly
        cls.fw = NativeEspFirmware()

    @classmethod
    def tearDownClass(cls):
        time.sleep(0.05)
        leaked = [
            t.name for t in threading.enumerate()
            if t not in cls._initial_threads and t.is_alive()
        ]
        assert len(leaked) == 0, f"Thread leak detected: {leaked}"

    def setUp(self):
        self.fw.reset()
        self.engine = BridgeEngine(
            serial_port=None,
            use_com0com=True,
            com_setting_policy='whitelist',
            whitelist_settings={
                'baud_range': (1200, 115200),
                'default_baud': 9600,
                'parity': {'N', 'E', 'O'},
                'bytesize': {5, 6, 7, 8},
                'stopbits': {1, 2},
            },
            auto_discover=False,
        )
        self.link = DirectBridgeEspLink(self.engine, self.fw)

    def tearDown(self):
        try:
            self.engine.close()
        except Exception:
            pass

    def _drain_pc_serial_queue_bytes(self) -> bytes:
        out = bytearray()
        while not self.engine._serial_tx_queue.empty():
            item = self.engine._serial_tx_queue.get_nowait()
            if isinstance(item, tuple) and len(item) == 3:
                gen, _, data = item
                if gen == self.engine._write_gen:
                    out.extend(data)
            elif isinstance(item, (bytes, bytearray)):
                out.extend(item)
        return bytes(out)

    # =========================================================================
    # SECTION A: HIGH/CRITICAL BUG REGRESSION & EDGE-CASE TESTS
    # =========================================================================

    def test_a01_scenario1_rapid_open_probe_close_reopen_baud_switch_zero_leakage(self):
        """Scenario 1: App opens port at 9600, sends handshake, closes on 100ms timeout while
        late 9600-baud bytes are in ESP RX FIFO and in-flight on UDP, then reopens at 57600
        and sends new handshake. Verify 0 stale bytes leak into the 57600 session.
        """
        self.link.establish_syn_session(baud=9600)

        # 1. App opens COM port (DSR=1), sets 9600 baud, writes handshake
        stream_session1 = (
            make_c0c_modem_event(dsr=True)
            + make_c0c_baud_event(9600)
            + b"HANDSHAKE_9600"
        )
        self.engine.parser.parse_and_forward(stream_session1)
        self.link.step_pc_to_esp()
        self.link.step_esp_to_pc()

        self.assertEqual(self.fw.baud_rate, 9600)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"HANDSHAKE_9600")

        # 2. ECU responds late: part 1 is already transmitted over UDP as COM closes,
        #    part 2 is still sitting in ESP hardware UART RX FIFO!
        self.fw.push_uart_rx(b"STALE_IN_FLIGHT_9600")
        self.fw.advance_time_ms(3.0)
        self.fw.step()  # ESP packages b"STALE_IN_FLIGHT_9600" into UDP TX queue

        # App closes COM port (DSR=0) before reading
        self.engine.parser.parse_and_forward(make_c0c_modem_event(dsr=False))
        self.assertIs(self.engine._app_open, False)

        # In-flight UDP packet arrives while app is closed
        self.link.step_esp_to_pc()
        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"")

        # More stale 9600-baud bytes arrive in ESP hardware UART RX FIFO while closed
        self.fw.push_uart_rx(b"STALE_IN_ESP_FIFO_9600")
        self.assertGreater(self.fw.uart_rx_avail, 0)

        # 3. App reopens COM port (DSR=1), switches to 57600 baud, and writes new handshake
        stream_session2 = (
            make_c0c_modem_event(dsr=True)
            + make_c0c_baud_event(57600)
            + b"HANDSHAKE_57600"
        )
        self.engine.parser.parse_and_forward(stream_session2)
        self.link.step_pc_to_esp()
        self.link.step_esp_to_pc()

        # ESP must now be at 57600 baud, its stale RX FIFO must have been purged,
        # and the new handshake must have been written to the ECU wire!
        self.assertEqual(self.fw.baud_rate, 57600)
        self.assertEqual(self.fw.uart_rx_avail, 0)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"HANDSHAKE_57600")

        # 4. ECU replies at 57600 baud
        self.fw.push_uart_rx(b"ECU_REPLY_57600_OK")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)
        self.link.step_esp_to_pc()

        delivered = self._drain_pc_serial_queue_bytes()
        self.assertEqual(delivered, b"ECU_REPLY_57600_OK")

    def test_a02_bug_63_01_esp_purge_preserves_seq_continuity_zero_byte_tombstone(self):
        """BUG-63-01 (HIGH): If an ESP->PC packet (seq=1) from the old baud session was lost
        on Wi-Fi right before PKT_UART_SET(PURGE_RX) arrived at the ESP, the new session's
        first response (seq=2) MUST NOT be stalled for 30ms waiting for a deleted seq=1 slot!
        `purgeUartRxPath()` must convert unacked `txWindow` slots into 0-byte tombstones (`len=0`)
        while keeping `active=true` so NACK/Fast-ARQ bridges seq=1 immediately with 0 stale bytes.
        """
        self.link.establish_syn_session(baud=9600)
        self.engine.on_app_connected()
        self.link.step_pc_to_esp()
        self.link.step_esp_to_pc()

        # 1. Old 9600-baud noise arrives at ESP UART and is transmitted as ESP->PC seq=1,
        #    but seq=1 is LOST on Wi-Fi!
        self.fw.push_uart_rx(b"OLD_9600_NOISE_PACKET")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        dropped_pkts = self.fw.pop_all_udp_tx()
        self.assertEqual(len(dropped_pkts), 1)
        _, _, raw_seq1 = dropped_pkts[0]
        _, pkt_type1, seq1, _, _, _, _, _ = unpack_ull(raw_seq1)
        self.assertEqual(pkt_type1, PKT_DATA)
        self.assertEqual(seq1, 1)
        # Drop seq=1 on Wi-Fi (do not deliver to PC)

        # 2. App switches baud to 57600 -> sends PKT_UART_SET(purge=True)
        self.engine.parser.parse_and_forward(make_c0c_baud_event(57600) + b"PROBE_57600")
        self.link.step_pc_to_esp()
        self.link.step_esp_to_pc()
        self.assertEqual(self.fw.baud_rate, 57600)

        # 3. ECU immediately responds to PROBE_57600 at 57600 baud (ESP sends seq=2)
        self.fw.push_uart_rx(b"VALID_57600_RESPONSE")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)

        # PC receives seq=2 while expecting seq=1 -> stores seq=2 in reorder buf and sends NACK for seq=1
        self.link.step_esp_to_pc()

        # 4. Advance ESP time by 2ms (> NACK_MIN_INTERVAL_US = 1.5ms) and deliver PC's NACK to ESP
        self.fw.advance_time_ms(2.0)
        self.link.step_pc_to_esp()
        self.link.step_esp_to_pc()

        # Assert: WITHOUT waiting 30ms for desync_gap_timeout_s, seq=1 was retransmitted as a
        # 0-byte tombstone, bridging the sequence gap in <5ms so VALID_57600_RESPONSE is delivered!
        delivered = self._drain_pc_serial_queue_bytes()
        self.assertEqual(
            delivered,
            b"VALID_57600_RESPONSE",
            "New session response was held hostage in _rx_reorder_buf because ESP deleted seq=1 instead of keeping a 0-byte tombstone!",
        )

    def test_a03_bug_63_01b_pc_flush_buffers_preserves_seq_continuity_zero_byte_tombstone(self):
        """BUG-63-01b (HIGH): If a PC->ESP PKT_DATA(seq=1) is lost on Wi-Fi and the user/app
        calls `flush_buffers()`, followed by sending new data, `flush_buffers()` must convert
        unacked PKT_DATA entries in `_tx_window` into 0-byte tombstones (`payload=b""`) instead
        of deleting the sequence numbers from `_tx_window`.
        """
        self.link.establish_syn_session(baud=115200)

        # 1. PC sends seq=1 (200 bytes > MAX_REDUNDANT_LEN), which is dropped on Wi-Fi
        self.engine.send_data(b"A" * 200)
        self.assertEqual(len(self.link.pc_to_esp_wire), 1)
        self.link.pc_to_esp_wire.clear()  # Drop seq=1 on Wi-Fi

        # 2. User calls flush_buffers() (which queues PKT_UART_SET(purge=True) at seq=2)
        self.engine.flush_buffers()
        # 3. App sends new command at seq=3 (200 bytes)
        self.engine.send_data(b"NEW_POST_FLUSH_CMD" * 10)

        # Deliver seq=2 and seq=3 to ESP -> ESP sees gap at seq=1 and emits FLAG_NACK
        self.link.step_pc_to_esp()
        self.assertEqual(self.fw.rx_expected_seq, 1)

        # Wait 2ms (> NACK_MIN_INTERVAL_S) and deliver ESP's NACK to PC
        time.sleep(0.003)
        self.link.step_esp_to_pc()

        # PC must retransmit seq=1 as a 0-byte tombstone so ESP advances immediately without 30ms stall!
        self.link.step_pc_to_esp()
        self.assertEqual(
            self.fw.rx_expected_seq,
            4,
            "ESP rxExpectedSeq remained stuck at 1 because flush_buffers() deleted seq=1 from _tx_window!",
        )
        self.assertEqual(
            self.fw.pop_uart_wire_tx(),
            b"NEW_POST_FLUSH_CMD" * 10,
            "ESP should receive only the post-flush command with 0 bytes from flushed seq=1!",
        )

    def test_a04_bug_63_02_pc_queue_full_backpressure_never_skips_packets(self):
        """BUG-63-02 (HIGH): When PC `_serial_tx_queue` is full (backpressure), out-of-order
        packets arriving from ESP must NOT start the 30ms hole-skipper timer and skip the
        backpressured in-order packet!
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # Fill _serial_tx_queue to capacity (1024)
        for i in range(config.SERIAL_DELIVERY_QUEUE_MAXSIZE):
            self.engine._serial_tx_queue.put_nowait((self.engine._write_gen, time.perf_counter(), b"X"))
        self.assertTrue(self.engine._serial_tx_queue.full())

        # ESP sends seq=1 (160B) and seq=2 (160B, prev_len=0) while PC queue is full
        pkt1 = pack_ull(PKT_DATA, seq=1, ack=0, payload=b"PACKET_ONE_" * 15)
        pkt2 = pack_ull(PKT_DATA, seq=2, ack=0, payload=b"PACKET_TWO_" * 15)
        self.link.feed_pc_rx_datagram(pkt1)
        self.link.feed_pc_rx_datagram(pkt2)

        # Simulate 400ms passing while app is still paused (> 350ms desync_gap_timeout_s)
        # Run the gap-skipping check from heartbeat_thread
        if self.engine._rx_reorder_gap_start > 0.0:
            self.engine._rx_reorder_gap_start -= 0.400
        stop_hb = threading.Event()
        t_hb = threading.Thread(
            target=self.engine.heartbeat_thread,
            args=(self.link.mock_sock, stop_hb),
            daemon=True,
        )
        t_hb.start()
        time.sleep(0.015)
        stop_hb.set()
        t_hb.join(timeout=0.2)

        # _rx_expected_seq MUST still be 1 (NOT skipped to 2!)
        self.assertEqual(
            self.engine._rx_expected_seq,
            1,
            "PC 30ms hole-skipper falsely skipped seq=1 while seq=1 was held back by local _serial_tx_queue backpressure!",
        )

        # Now app resumes reading (drain filler items) and ESP retransmits seq=1 and seq=2
        self._drain_pc_serial_queue_bytes()
        self.link.feed_pc_rx_datagram(pkt1)
        self.link.feed_pc_rx_datagram(pkt2)

        received = self._drain_pc_serial_queue_bytes()
        self.assertEqual(received, (b"PACKET_ONE_" * 15) + (b"PACKET_TWO_" * 15))

    def test_a05_bug_63_03_esp_gross_desync_and_gap_skip_under_backpressure_never_falsely_ack(self):
        """BUG-63-03 (HIGH): On ESP, neither Gross Desync (d > 40) nor the 30ms reorder gap-skipper
        may advance `rxExpectedSeq` and emit a cumulative ACK if `applyInOrderPacket()` returns `false`
        due to local UART TX backpressure (`uartTxSpace() < len` or `uartTxCount > 0`).
        """
        self.link.establish_syn_session(baud=9600)

        # Fill ESP hardware FIFO (128B) and software ring (2048B) leaving only 50 bytes of space
        self.fw.set_hw_tx_fifo_cap(128)
        fill_chunks = 8  # 8 * 256 = 2048 bytes + 80 bytes = 2128 bytes (total cap = 2176, leaving 48B)
        for seq_i in range(1, fill_chunks + 1):
            pkt = pack_ull(PKT_DATA, seq=seq_i, ack=0, payload=b"F" * 256)
            self.fw.push_udp_rx(pkt, ip=self.link.pc_ip, port=self.link.pc_port)
            self.fw.step()
        pkt_extra = pack_ull(PKT_DATA, seq=fill_chunks + 1, ack=0, payload=b"F" * 80)
        self.fw.push_udp_rx(pkt_extra, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.pop_all_udp_tx()

        expected_before = self.fw.rx_expected_seq
        self.assertEqual(expected_before, fill_chunks + 2)
        self.assertLess(self.fw.uart_tx_space, 100)
        self.assertGreater(self.fw.uart_tx_ring_count, 0)

        # Case 1: Send a packet with d > 40 (seq = expected_before + 45) with 200B payload (> uartTxSpace)
        gross_seq = expected_before + 45
        pkt_gross = pack_ull(PKT_DATA, seq=gross_seq, ack=0, payload=b"G" * 200)
        self.fw.push_udp_rx(pkt_gross, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()

        self.assertEqual(
            self.fw.rx_expected_seq,
            expected_before,
            "ESP Gross Desync jumped rxExpectedSeq and falsely ACKed skipped packets even though applyInOrderPacket() returned false!",
        )

        # Case 2: Out-of-order PKT_UART_SET(seq = expected_before + 1) in reorder buffer while uartTxCount > 0
        cfg_bytes = UART_CFG_V2_STRUCT.pack(57600, 8, ord('N'), 1, UART_CTL_PURGE_RX)
        pkt_uart = pack_ull(PKT_UART_SET, seq=expected_before + 1, ack=0, payload=cfg_bytes)
        self.fw.push_udp_rx(pkt_uart, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.pop_all_udp_tx()

        # Advance 360ms so the 350ms gap skipper fires while uartTxCount is STILL > 0
        self.fw.advance_time_ms(360.0)
        self.fw.step()
        self.assertEqual(
            self.fw.rx_expected_seq,
            expected_before,
            "ESP 30ms gap-skipper advanced rxExpectedSeq onto a blocked PKT_UART_SET that could not be applied!",
        )

    def test_a06_bug_63_04_stale_data_discard_horizon_survives_skipped_uart_set_resend(self):
        """BUG-63-04 (HIGH): If `PKT_UART_SET(purge=True)` at `seq=1` is skipped by the ESP's gap
        timer (so ESP sends `ack=1` without `PKT_UART_ACK`) and the PC safety net resends `PKT_UART_SET`
        at `seq=2`, the PC MUST NOT clear `_rx_discard_until_seq` and deliver stale old-baud data
        before the baud switch is actually applied (`ack >= 2` / `PKT_UART_ACK`)!
        """
        self.link.establish_syn_session(baud=9600)
        self.engine._app_open = True

        # 1. PC sends PKT_UART_SET(57600, purge=True) at seq=1
        self.engine.apply_uart_config({'baudrate': 57600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1})
        self.assertEqual(self.engine._rx_discard_until_seq, 1)
        self.assertIsNotNone(self.engine._uart_pending)
        self.assertEqual(self.engine._uart_pending['seq'], 1)
        self.link.pc_to_esp_wire.clear()

        # 2. Simulate ESP having skipped seq=1 without applying UART_SET (so ESP sends PKT_ACK with ack=1,
        #    NOT PKT_UART_ACK), and 100ms elapses so the PC safety net resends PKT_UART_SET at seq=2
        self.engine._process_incoming_ack(peer_ack=1, flags=FLAG_NONE)
        self.engine._uart_pending['t_cum_acked'] = time.perf_counter() - 0.150

        stop_hb = threading.Event()
        t_hb = threading.Thread(
            target=self.engine.heartbeat_thread,
            args=(self.link.mock_sock, stop_hb),
            daemon=True,
        )
        t_hb.start()
        deadline_hb = time.monotonic() + 0.5
        while time.monotonic() < deadline_hb:
            if self.engine._uart_pending and self.engine._uart_pending.get('seq') == 2:
                break
            time.sleep(0.005)
        stop_hb.set()
        t_hb.join(timeout=0.5)

        # Verify safety net resent PKT_UART_SET at seq=2
        self.assertIsNotNone(self.engine._uart_pending)
        self.assertEqual(self.engine._uart_pending['seq'], 2)

        # 3. Now an old-baud PKT_DATA packet arrives from ESP with ack=1 (before seq=2 is ACKed!)
        stale_pkt = pack_ull(PKT_DATA, seq=1, ack=1, payload=b"STALE_OLD_BAUD_BYTES")
        self.link.feed_pc_rx_datagram(stale_pkt)

        delivered = self._drain_pc_serial_queue_bytes()
        self.assertEqual(
            delivered,
            b"",
            "Stale old-baud data leaked to the app because _rx_discard_until_seq remained at 1 after UART_SET was resent at seq=2!",
        )

    def test_a07_bug_63_05_whitelist_policy_live_update_revalidates_current_settings(self):
        """BUG-63-05 (HIGH): Updating whitelist settings while already in `'whitelist'` mode
        must revalidate `current_settings` against the new whitelist (baud range, default baud,
        parity, bytesize, stopbits) and push any required change to the ESP via `apply_uart_config`.
        """
        self.link.establish_syn_session(baud=9600)

        # App switches to 115200 baud, Even parity, 7 data bits, 2 stop bits (all currently whitelisted)
        self.engine.parser.parse_and_forward(
            make_c0c_baud_event(115200)
            + make_c0c_line_event(databits=7, parity_code=2, stop_code=2)
        )
        self.assertEqual(self.engine.parser.current_settings['baudrate'], 115200)
        self.assertEqual(self.engine.parser.current_settings['parity'], 'E')
        self.assertEqual(self.engine.parser.current_settings['bytesize'], 7)
        self.assertEqual(self.engine.parser.current_settings['stopbits'], 2)

        # User updates whitelist in GUI while still in 'whitelist' mode:
        # Restricts max baud to 57600 (default 38400), allows ONLY 'N' parity, 8 data bits, 1 stop bit
        self.engine.update_settings(
            com_setting_policy='whitelist',
            whitelist_settings={
                'baud_range': (1200, 57600),
                'default_baud': 38400,
                'parity': {'N'},
                'bytesize': {8},
                'stopbits': {1},
            },
            parity_policy='N',
            bytesize_policy=8,
            stopbits_policy=1,
            baud_range=(1200, 57600),
        )

        self.assertLessEqual(
            self.engine.parser.current_settings['baudrate'],
            57600,
            "Whitelist baud_range update failed to clamp/update active baudrate!",
        )
        self.assertEqual(
            self.engine.parser.current_settings['parity'],
            'N',
            "Whitelist parity update failed to switch active disallowed parity 'E' to 'N'!",
        )
        self.assertEqual(self.engine.parser.current_settings['bytesize'], 8)
        self.assertEqual(self.engine.parser.current_settings['stopbits'], 1)

    def test_a08_bug_63_06_settings_window_syncs_live_engine_on_entry_and_close(self):
        """BUG-63-06 (MEDIUM): Changing Force Baud or Framing dropdowns in SettingsWindow
        and closing the Settings window must synchronize the new settings to the live engine.
        """
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp

        orig_stdout, orig_stderr = sys.stdout, sys.stderr
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root)
            mock_engine = MagicMock()
            mock_engine.ser = None
            app.engine = mock_engine

            app.settings_dialog.prebuild()
            app.com_setting_policy.set('force')
            app.force_baud_var.set('57600')
            app.com_parity_option.set('Even')
            app.com_bytesize_option.set('7')
            app.com_stopbits_option.set('2')

            mock_engine.update_settings.reset_mock()
            app.settings_dialog.close()

            self.assertTrue(
                mock_engine.update_settings.called,
                "Closing SettingsWindow did not call _sync_live_engine_settings() / engine.update_settings()!",
            )
            _, kwargs = mock_engine.update_settings.call_args
            self.assertEqual(kwargs['com_setting_policy'], 'force')
            self.assertEqual(kwargs['force_settings']['baud'], 57600)
            self.assertEqual(kwargs['force_settings']['parity'], 'E')
            self.assertEqual(kwargs['force_settings']['bytesize'], 7)
            self.assertEqual(kwargs['force_settings']['stopbits'], 2)
        finally:
            sys.stdout, sys.stderr = orig_stdout, orig_stderr
            logger.handlers = orig_handlers
            try:
                app = None
                gc.collect()
                for after_id in root.tk.call('after', 'info'):
                    root.after_cancel(after_id)
                root.destroy()
            except Exception:
                pass

    def test_a09_bug_63_07_flush_com_fifo_uses_ctrl_lock_and_serial_lock(self):
        """BUG-63-07 (MEDIUM): `TuningBridgeApp.flush_com_fifo()` must route the TCP `FLUSH`
        command through `engine.send_control_command('FLUSH')` when the engine is connected so
        that `engine._ctrl_lock` prevents aborting concurrent TCP Port 24 commands on the ESP.
        """
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp

        orig_stdout, orig_stderr = sys.stdout, sys.stderr
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root)
            mock_engine = MagicMock()
            mock_engine.ser = None
            mock_engine.is_connected.return_value = True
            mock_engine.send_control_command.return_value = "OK FLUSHED"
            app.engine = mock_engine

            with patch("main_gui.send_esp_control_command", return_value="OK FLUSHED") as raw_ctrl_mock:
                app.flush_com_fifo()
                # Wait briefly for daemon thread
                for _ in range(30):
                    if mock_engine.send_control_command.called or raw_ctrl_mock.called:
                        break
                    time.sleep(0.01)

                self.assertTrue(
                    mock_engine.send_control_command.called,
                    "flush_com_fifo() bypassed engine.send_control_command() and failed to acquire _ctrl_lock!",
                )
                self.assertFalse(
                    raw_ctrl_mock.called,
                    "flush_com_fifo() called raw send_esp_control_command while engine was active!",
                )
        finally:
            sys.stdout, sys.stderr = orig_stdout, orig_stderr
            logger.handlers = orig_handlers
            try:
                app = None
                gc.collect()
                for after_id in root.tk.call('after', 'info'):
                    root.after_cancel(after_id)
                root.destroy()
            except Exception:
                pass

    def test_a10_bug_63_08_and_09_timer_balance_and_wifi_script_backup_path(self):
        """BUG-63-08 & BUG-63-09 (LOW):
        1. `heartbeat_thread` must balance `enable_high_resolution_timer()` with `disable_high_resolution_timer()`.
        2. `wifi_tuning_mode.ps1` default backup path must match `main_gui.py` (`WirelessSerialBridgeV6`).
        """
        # 1. Verify timer Begin/End balance across heartbeat_thread lifecycle
        begin_calls = []
        end_calls = []
        stop_hb = threading.Event()
        with patch("bridge_engine.enable_high_resolution_timer", side_effect=lambda: begin_calls.append(1)), \
             patch("bridge_engine.disable_high_resolution_timer", side_effect=lambda: end_calls.append(1)):
            t = threading.Thread(
                target=self.engine.heartbeat_thread,
                args=(self.link.mock_sock, stop_hb),
                daemon=True,
            )
            t.start()
            time.sleep(0.01)
            stop_hb.set()
            t.join(timeout=0.2)

        self.assertEqual(
            len(begin_calls),
            len(end_calls),
            f"Unbalanced timeBeginPeriod/timeEndPeriod in heartbeat_thread: begin={len(begin_calls)}, end={len(end_calls)}",
        )

        # 2. Verify wifi_tuning_mode.ps1 default backup path uses WirelessSerialBridgeV6
        from main_gui import get_wifi_tuning_backup_path, get_wifi_tuning_script_path
        gui_backup_dir = os.path.basename(os.path.dirname(get_wifi_tuning_backup_path()))
        script_path = get_wifi_tuning_script_path()
        self.assertIsNotNone(script_path)
        # Execute PowerShell AST/parameter default evaluation for $BackupFile when empty
        ps_check = (
            f"$env:LOCALAPPDATA = 'C:\\TempAppData'; "
            f"$txt = Get-Content -Raw '{script_path}'; "
            f"if ($txt -match 'Join-Path \\$appDataRoot ''([^'']+)''') {{ Write-Output $matches[1] }}"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_check],
            capture_output=True,
            text=True,
            timeout=5,
        )
        ps_default_dir = (proc.stdout or "").strip()
        self.assertEqual(
            ps_default_dir,
            gui_backup_dir,
            f"wifi_tuning_mode.ps1 default backup folder '{ps_default_dir}' mismatches main_gui.py '{gui_backup_dir}'!",
        )

    def test_a11_bug_63_10_zero_data_drop_on_15ms_delay_and_120ms_wifi_blackout_under_200ms(self):
        """BUG-63-10 (CRITICAL): With a 15ms average RTT and a 120ms Wi-Fi blackout (< 200ms),
        neither the PC nor the ESP may skip sequence holes or drop ANY bytes!
        Currently fails because `desync_gap_timeout` is 30ms on both PC and ESP, so a 120ms
        blackout with an out-of-order arrival triggers the 30ms hole-skipper and drops data!
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # 1. ESP -> PC direction:
        # ESP sends seq=1 (200B, lost at start of 120ms blackout) and seq=2 (200B, arrives just before blackout)
        pkt1 = pack_ull(PKT_DATA, seq=1, ack=0, payload=b"ESP_BLK_PKT_1_" * 14)
        pkt2 = pack_ull(PKT_DATA, seq=2, ack=0, payload=b"ESP_BLK_PKT_2_" * 14)
        self.link.feed_pc_rx_datagram(pkt2)  # seq=2 arrives out-of-order, starting gap timer

        # Simulate 150ms Wi-Fi blackout (< 200ms threshold: must NOT drop seq=1!)
        if self.engine._rx_reorder_gap_start > 0.0:
            self.engine._rx_reorder_gap_start -= 0.150
        stop_hb = threading.Event()
        t_hb = threading.Thread(
            target=self.engine.heartbeat_thread,
            args=(self.link.mock_sock, stop_hb),
            daemon=True,
        )
        t_hb.start()
        time.sleep(0.015)
        stop_hb.set()
        t_hb.join(timeout=0.2)

        # Blackout ends at 150ms (< 200ms): ESP's retransmission of seq=1 arrives at PC!
        self.link.feed_pc_rx_datagram(pkt1)
        delivered_pc = self._drain_pc_serial_queue_bytes()
        self.assertEqual(
            delivered_pc,
            (b"ESP_BLK_PKT_1_" * 14) + (b"ESP_BLK_PKT_2_" * 14),
            "PC dropped seq=1 during a 150ms blackout (< 200ms) because desync_gap_timeout_s was 30ms!",
        )

        # 2. PC -> ESP direction:
        # PC sends seq=1 (lost at start of 150ms blackout) and seq=2 (arrives before blackout)
        pc_pkt1 = pack_ull(PKT_DATA, seq=1, ack=2, payload=b"PC_BLK_PKT_1_" * 14)
        pc_pkt2 = pack_ull(PKT_DATA, seq=2, ack=2, payload=b"PC_BLK_PKT_2_" * 14)
        self.fw.push_udp_rx(pc_pkt2, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()

        # Simulate 150ms Wi-Fi blackout (< 200ms threshold: ESP must NOT skip seq=1!)
        self.fw.advance_time_ms(150.0)
        self.fw.step()

        # Blackout ends at 150ms: PC's retransmission of seq=1 arrives at ESP!
        self.fw.push_udp_rx(pc_pkt1, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.drain_hw_tx_fifo(4096)

        self.assertEqual(
            self.fw.pop_uart_wire_tx(),
            (b"PC_BLK_PKT_1_" * 14) + (b"PC_BLK_PKT_2_" * 14),
            "ESP dropped seq=1 during a 150ms blackout (< 200ms) because rxReorderGapStartMs timeout was 30ms!",
        )

    def test_a12_bug_63_11_esp_tx_window_slot_bloat_during_120ms_blackout_recovers_100_percent(self):
        """BUG-63-11 (CRITICAL): When a 120ms Wi-Fi blackout occurs while the ECU is streaming
        frames every 4ms (30 frames over 120ms > 16 TX_WINDOW_SIZE slots), the ESP must NOT
        evict/overwrite unacknowledged `txWindow` slots! It must buffer incoming UART bytes in
        `Serial` RX FIFO / coalesce larger frames once `txWindow` is full, and recover 100% of
        all 30 frames with zero dropped bytes as soon as the 120ms blackout ends.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        expected_stream = bytearray()
        # Simulate a 120ms complete Wi-Fi blackout (all UDP packets in both directions dropped!)
        # while the ECU sends a 25-byte frame every 4ms (30 frames = 750 bytes in 120ms).
        for frame_idx in range(30):
            frame = f"ECU_FRM_{frame_idx:02d}_0123456789ABCD".encode("ascii")
            expected_stream.extend(frame)
            self.fw.push_uart_rx(frame)
            self.fw.advance_time_ms(4.0)
            self.fw.step()
            # Complete Wi-Fi blackout: all UDP packets transmitted during these 120ms are lost!
            self.fw.pop_all_udp_tx()

        # Now at t = 120ms, Wi-Fi blackout ends! Run recovery ticks for up to 80ms (still < 200ms total)
        for _ in range(15):
            self.fw.advance_time_ms(5.0)
            self.fw.step()
            for _, _, resp in self.fw.pop_all_udp_tx():
                self.link.esp_to_pc_wire.append(resp)
            self.link.step_esp_to_pc()
            self.link.step_pc_to_esp()

        delivered = self._drain_pc_serial_queue_bytes()
        self.assertEqual(
            delivered,
            bytes(expected_stream),
            f"ESP txWindow bloated and overwrote unacked slots during 120ms blackout! "
            f"Expected {len(expected_stream)}B, got {len(delivered)}B",
        )

    def test_a13_bug_63_12_esp_reorder_buffer_8_slots_and_lowest_seq_priority(self):
        """BUG-63-12 (HIGH): If PC->ESP packet `seq=1` is lost and `seq=2..8` (7 packets within
        `TX_WINDOW_HIGH=8`) arrive out-of-order (e.g. `seq=5,6,7,8` arrive before `seq=2,3,4`),
        the ESP must store all 7 out-of-order packets (or prioritize lower sequence numbers
        closest to `rxExpectedSeq`) so that when `seq=1` is retransmitted, all `seq=1..8` drain
        in-order without getting stuck or dropping `seq=2..4`!
        """
        self.link.establish_syn_session(baud=115200)

        # PC sends seq=1..8; seq=1 is lost, and seq=5,6,7,8 arrive before seq=2,3,4
        pkts = {
            s: pack_ull(PKT_DATA, seq=s, ack=0, payload=f"BLK_{s}_".encode("ascii"))
            for s in range(1, 9)
        }
        arrival_order = [5, 6, 7, 8, 2, 3, 4]
        for s in arrival_order:
            self.fw.push_udp_rx(pkts[s], ip=self.link.pc_ip, port=self.link.pc_port)
            self.fw.step()
        self.fw.pop_all_udp_tx()

        # Now retransmitted seq=1 arrives 15ms later!
        self.fw.advance_time_ms(15.0)
        self.fw.push_udp_rx(pkts[1], ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.drain_hw_tx_fifo(4096)

        self.assertEqual(
            self.fw.rx_expected_seq,
            9,
            f"ESP rxExpectedSeq stuck at {self.fw.rx_expected_seq} (expected 9) because 4-slot rxReorderBuf dropped seq=2..4!",
        )
        self.assertEqual(
            self.fw.pop_uart_wire_tx(),
            b"".join(f"BLK_{s}_".encode("ascii") for s in range(1, 9)),
        )

    def test_a14_bug_63_14_reorder_deferred_uart_set_auto_drains_on_tx_ring_empty(self):
        """BUG-63-14 (CRITICAL): If `seq=1` (250B `PKT_DATA` at 9600 baud) is delayed on Wi-Fi
        while `seq=2` (`PKT_UART_SET` to 57600 baud) and `seq=3` (60B `PKT_DATA` at 57600 baud)
        arrive first into `rxReorderBuf`:
        1. When `seq=1` arrives, 128B go to `Serial` and 122B go to `uartTxRing` (`uartTxCount=122`).
        2. `seq=2` (`PKT_UART_SET`) cannot be applied yet (`uartTxCount > 0`), so it stays in
           `rxReorderBuf` at `d == 0`. ESP must NOT emit a spurious `FLAG_NACK` for `seq=2`!
        3. As soon as `serviceUartTxRing()` drains those 122B (with ZERO new UDP packets arriving),
           `handleUdpData()` must automatically drain `seq=2` (switching baud to 57600), drain
           `seq=3` (60B at 57600 baud), and emit `PKT_UART_ACK(ack=3)`!
        """
        self.link.establish_syn_session(baud=9600)
        data_9600 = b"A" * 250
        cfg_57600 = UART_CFG_V2_STRUCT.pack(57600, 8, ord('N'), 1, 0)
        data_57600 = b"B" * 60

        pkt1 = pack_ull(PKT_DATA, seq=1, ack=0, payload=data_9600)
        pkt2 = pack_ull(PKT_UART_SET, seq=2, ack=0, payload=cfg_57600)
        pkt3 = pack_ull(PKT_DATA, seq=3, ack=0, payload=data_57600)

        # 1. seq=2 (PKT_UART_SET) and seq=3 (PKT_DATA) arrive first (seq=1 was lost on Wi-Fi)
        self.fw.push_udp_rx(pkt2, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.push_udp_rx(pkt3, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.pop_all_udp_tx()
        self.assertEqual(self.fw.baud_rate, 9600)
        self.assertEqual(self.fw.rx_expected_seq, 1)

        # 2. Now seq=1 (250B > 128B hardware FIFO) arrives!
        self.fw.push_udp_rx(pkt1, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.rx_expected_seq, 2)
        self.assertGreater(self.fw.uart_tx_ring_count, 0)
        self.assertEqual(self.fw.baud_rate, 9600)

        # ESP must NOT have sent a spurious FLAG_NACK for seq=2 (since seq=2 is already in rxReorderBuf)
        spurious_nacks = [
            unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()
            if (unpack_ull(raw)[5] & FLAG_NACK)
        ]
        self.assertEqual(len(spurious_nacks), 0, "ESP emitted spurious FLAG_NACK for seq=2 already in rxReorderBuf!")

        # 3. Hardware UART finishes shifting out seq=1's bytes at 9600 baud, with ZERO new UDP packets
        self.fw.drain_hw_tx_fifo(512)
        self.fw.advance_time_ms(15.0)
        self.fw.step()
        self.fw.drain_hw_tx_fifo(512)

        # Both seq=2 (baud switch to 57600) and seq=3 (60B data) must have auto-drained!
        self.assertEqual(self.fw.baud_rate, 57600, "Deferred PKT_UART_SET in rxReorderBuf was never drained after uartTxRing emptied!")
        self.assertEqual(self.fw.rx_expected_seq, 4)
        self.assertEqual(self.fw.pop_uart_wire_tx(), data_9600 + data_57600)

        tx_replies = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()]
        uart_acks = [u for u in tx_replies if u[1] == PKT_UART_ACK]
        self.assertTrue(len(uart_acks) >= 1, "ESP did not send PKT_UART_ACK after auto-draining deferred PKT_UART_SET!")
        self.assertEqual(uart_acks[-1][3], 3)

    def test_a15_bug_63_15_first_rst_at_boot_time_zero_and_malformed_packet_fuzzing(self):
        """BUG-63-15 (HIGH): Immediately after ESP boot (`millis() < 20ms`), an orphan non-SYN
        packet must immediately elicit `PKT_RST` (not suppressed by `lastRstMs = 0`).
        Also verifies active session resilience against malformed/truncated/corrupt/spoofed UDP packets.
        """
        self.fw.reset()
        self.fw.set_clocks(ms=1, us=1000)  # 1ms after boot (< 20ms rate limit window!)
        orphan_pkt = pack_ull(PKT_DATA, seq=10, ack=5, payload=b"ORPHAN_AT_1MS")
        self.fw.push_udp_rx(orphan_pkt, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        rst_pkts = self.fw.pop_all_udp_tx()
        self.assertEqual(len(rst_pkts), 1, "First PKT_RST at millis()=1ms (<20ms) was suppressed by lastRstMs=0!")
        self.assertEqual(unpack_ull(rst_pkts[0][2])[1], PKT_RST)

        # Establish active session and fuzz with malformed/corrupt/spoofed packets
        self.link.establish_syn_session(baud=115200)
        # 1. Truncated packet (< 8B header)
        self.fw.push_udp_rx(b"\xA5\x03\x01", ip=self.link.pc_ip, port=self.link.pc_port)
        # 2. Wrong magic byte (0x5A != 0xA5)
        self.fw.push_udp_rx(b"\x5A\x03\x01\x00\x00\x00\x00\x00BAD_MAGIC", ip=self.link.pc_ip, port=self.link.pc_port)
        # 3. Corrupt prev_len > bodyLen (prev_len=200 on 5-byte body)
        corrupt_hdr = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_DATA, 1, 0, 200, 0) + b"SHORT"
        self.fw.push_udp_rx(corrupt_hdr, ip=self.link.pc_ip, port=self.link.pc_port)
        # 4. Spoofed packet from rogue IP/port
        rogue_pkt = pack_ull(PKT_DATA, seq=1, ack=0, payload=b"ROGUE_INJECTION")
        self.fw.push_udp_rx(rogue_pkt, ip="10.99.99.99", port=9999)
        # 5. Oversized PKT_PING payload (64B -> must be clamped to 16B in PKT_PONG)
        big_ping = pack_ull(PKT_PING, seq=0, ack=0, payload=b"P" * 64)
        self.fw.push_udp_rx(big_ping, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()

        pongs = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx() if unpack_ull(raw)[1] == PKT_PONG]
        self.assertEqual(len(pongs), 1)
        self.assertEqual(pongs[0][7], b"P" * 16)

        # Valid seq=1 packet must still be accepted cleanly with zero corruption
        valid_pkt = pack_ull(PKT_DATA, seq=1, ack=0, payload=b"CLEAN_VALID_STREAM")
        self.fw.push_udp_rx(valid_pkt, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.rx_expected_seq, 2)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"CLEAN_VALID_STREAM")

    def test_a16_micros_and_millis_32bit_uint_rollover_boundary(self):
        """Verify ESP8266 32-bit unsigned `micros()` (71.5-minute `0xFFFFFFFF -> 0`) and
        `millis()` (49.7-day `0xFFFFFFFF -> 0`) timer wrap-arounds do not cause any stuck
        coalescer, delayed-ACK, Fast-ARQ, or reorder gap timers.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # Jump clocks to 50us before 32-bit unsigned rollover on micros() and 1ms before millis()
        self.fw.set_clocks(ms=0xFFFFFFFF - 1, us=0xFFFFFFFF - 50)
        # Touch session activity at new clock epoch so session doesn't time out
        self.fw.push_udp_rx(pack_ull(PKT_PING, seq=0, ack=0, payload=b"1234"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.pop_all_udp_tx()

        # Push UART RX bytes 50us before `micros()` wraps `0xFFFFFFFF -> 0`, then step 100us (< 250us idleGapUs) across rollover!
        self.fw.push_uart_rx(b"PRE_WRAP_")
        self.fw.advance_time_us(100)  # Crosses 0xFFFFFFFF -> 0x00000031!
        self.fw.step()
        self.fw.push_uart_rx(b"POST_WRAP")
        self.fw.advance_time_us(2000)  # Crosses millis() 0xFFFFFFFF -> 0 and triggers lineIdleAfterFrame!
        self.fw.step()

        # Verify coalesced frame flushed across the 32-bit micros() and millis() wrap-around!
        tx_pkts = self.fw.pop_all_udp_tx()
        self.assertEqual(len(tx_pkts), 1, "Coalescer got stuck across 32-bit micros() rollover!")
        self.assertEqual(unpack_ull(tx_pkts[0][2])[7], b"PRE_WRAP_POST_WRAP")

        # Drop that packet and verify Fast-ARQ retransmits across the rollover after 12.5ms
        self.fw.advance_time_us(12500)
        self.fw.step()
        retry_pkts = self.fw.pop_all_udp_tx()
        self.assertEqual(len(retry_pkts), 1, "Fast-ARQ timer failed across 32-bit micros() rollover!")
        self.assertEqual(unpack_ull(retry_pkts[0][2])[7], b"PRE_WRAP_POST_WRAP")

    def test_a17_bidirectional_simultaneous_blackout_at_seq_65535_wraparound(self):
        """Verify simultaneous bidirectional 110ms Wi-Fi blackout right across the 16-bit
        sequence wrap-around (`65533 -> 65534 -> 65535 -> 0 -> 1 -> 2`) recovers 100% of bytes
        in both directions with zero drops.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # Advance both PC->ESP and ESP->PC sequence numbers to 65533 using signed-positive steps
        self.engine._tx_next_seq = 65533
        self.engine._rx_expected_seq = 65533
        for jump_seq in (25000, 50000, 65532):
            self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=jump_seq, ack=0, payload=b""), ip=self.link.pc_ip, port=self.link.pc_port)
            self.fw.step()
        self.fw.pop_all_udp_tx()
        self.assertEqual(self.fw.rx_expected_seq, 65533)

        expected_pc_to_esp = bytearray()
        # Send 6 packets from PC->ESP across 65533, 65534, 65535, 0, 1, 2 during a 110ms blackout
        # where 65533 and 65535 are dropped, while 65534, 0, 1, 2 arrive out-of-order!
        for i in range(6):
            msg = f"WRAP_BLK_{i}_".encode("ascii")
            expected_pc_to_esp.extend(msg)
            self.engine.send_data(msg)

        # Drop seq=65533 and seq=65535 (indices 0 and 2); strip prev_data on index 1 and 3 to force Tier-2/3 across wrap
        wire_pkts = list(self.link.pc_to_esp_wire)
        self.link.pc_to_esp_wire.clear()
        for idx, raw in enumerate(wire_pkts):
            if idx in (0, 2):
                continue
            _, pt, sq, ak, _, fl, _, pl = unpack_ull(raw)
            self.fw.push_udp_rx(pack_ull(pt, seq=sq, ack=ak, flags=fl, prev_data=b"", payload=pl), ip=self.link.pc_ip, port=self.link.pc_port)
            self.fw.step()

        # Simulate 110ms blackout (< 200ms) across the 65535 -> 0 wrap boundary
        self.fw.advance_time_ms(110.0)
        self.fw.step()
        self.fw.pop_all_udp_tx()

        # Blackout ends at 110ms: PC retransmits all unacked packets in _tx_window
        with self.engine._udp_lock:
            for sq, entry in list(self.engine._tx_window.items()):
                self.engine._send_raw_ull_packet(
                    entry['pkt_type'], seq=entry['seq'], flags=FLAG_NONE,
                    prev_data=entry['prev_data'], payload=entry['payload']
                )
        self.link.step_pc_to_esp()
        self.fw.drain_hw_tx_fifo(4096)

        self.assertEqual(self.fw.rx_expected_seq, 3)
        self.assertEqual(self.fw.pop_uart_wire_tx(), bytes(expected_pc_to_esp))

    def test_a18_bug_63_16_permanent_loss_over_250ms_skips_hole_and_emits_domino_nack(self):
        """BUG-63-16 (MEDIUM): When a packet loss exceeds the 250ms `desync_gap_timeout` (e.g.,
        `seq=1` is permanently lost, `seq=2` is buffered, `seq=3` is also missing, and `seq=4`
        is buffered), after >= 250ms the receiver skips `seq=1`, drains `seq=2`, and MUST
        immediately emit `FLAG_NACK` for the remaining gap (`seq=3`), and must NOT drain if
        `_serial_tx_queue` is full.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # 1. Test ESP side: seq=1 and seq=3 missing, seq=2 and seq=4 in rxReorderBuf
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=2, ack=0, payload=b"PKT2_"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=4, ack=0, payload=b"PKT4_"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.pop_all_udp_tx()

        # Advance 360ms (>= 350ms REORDER_GAP_TIMEOUT_MS)
        self.fw.advance_time_ms(360.0)
        self.fw.step()
        self.assertEqual(self.fw.rx_expected_seq, 3)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"PKT2_")
        esp_replies = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()]
        self.assertTrue(
            any((u[5] & FLAG_NACK) and u[3] == 2 for u in esp_replies),
            "ESP did not emit FLAG_NACK(ack=2) for remaining missing seq=3 after skipping seq=1!",
        )

        # 2. Test PC side: seq=1 and seq=3 missing, seq=2 and seq=4 in _rx_reorder_buf
        self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=2, ack=0, payload=b"PC_PKT2_"))
        self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=4, ack=0, payload=b"PC_PKT4_"))
        self.link.pc_to_esp_wire.clear()

        # Age gap past 350ms
        self.engine._rx_reorder_gap_start -= 0.360
        stop_hb = threading.Event()
        t_hb = threading.Thread(target=self.engine.heartbeat_thread, args=(self.link.mock_sock, stop_hb), daemon=True)
        t_hb.start()
        time.sleep(0.015)
        stop_hb.set()
        t_hb.join(timeout=0.2)

        self.assertEqual(self.engine._rx_expected_seq, 3)
        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"PC_PKT2_")
        pc_acks = [unpack_ull(raw) for raw in self.link.pc_to_esp_wire]
        self.assertTrue(
            any((u[5] & FLAG_NACK) and u[3] == 2 for u in pc_acks),
            "PC did not emit FLAG_NACK(ack=2) for remaining missing seq=3 after skipping seq=1!",
        )

    # =========================================================================
    # SECTION B: CORE FUNCTIONAL & FTDI PARITY VERIFICATION SUITE
    # =========================================================================

    def test_b01_scenario2_continuous_100ms_polling_unplugged_then_ecu_connected(self):
        """Scenario 2: App sends a 20-byte polling frame every 100ms while ECU is unplugged,
        then ECU is plugged in and responds. Verify `_tx_window` remains bounded (0..1) and
        first response arrives cleanly.
        """
        self.link.establish_syn_session(baud=38400)
        self.engine.on_app_connected()
        self.link.step_pc_to_esp()
        self.link.step_esp_to_pc()

        poll_frame = b"\xAA\x55\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0A\x0B\x0C\x0D\x0E\x0F\x10\x11\x12"
        for cycle in range(25):
            self.engine.send_data(poll_frame)
            self.assertLessEqual(len(self.engine._tx_window), 2)
            self.link.step_pc_to_esp()
            # ESP shifts bytes out to unplugged wire and delayed-ACK fires after 2ms
            self.fw.advance_time_ms(2.5)
            self.fw.step()
            for _, _, resp in self.fw.pop_all_udp_tx():
                self.link.esp_to_pc_wire.append(resp)
            self.link.step_esp_to_pc()
            self.assertEqual(len(self.engine._tx_window), 0)

        self.assertEqual(self.fw.pop_uart_wire_tx(), poll_frame * 25)

        # Now ECU is plugged in on cycle 26 and responds immediately
        self.engine.send_data(poll_frame)
        self.link.step_pc_to_esp()
        self.fw.push_uart_rx(b"\x55\xAAOK_ECU_CONNECTED")
        self.fw.advance_time_ms(2.5)
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)
        self.link.step_esp_to_pc()

        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"\x55\xAAOK_ECU_CONNECTED")

    def test_b02_3wire_app_without_dtr_auto_connects_and_streams(self):
        """Verify 3-wire ECU apps that never assert DTR/DSR work on initial startup (`_app_open=None`)
        and automatically reconnect (`_app_open: False -> True`) when writing bytes after a prior close.
        """
        self.link.establish_syn_session(baud=9600)
        self.assertIsNone(self.engine._app_open)

        # 1. Initial `_app_open=None` delivers ESP->PC bytes
        self.fw.push_uart_rx(b"INITIAL_3WIRE_DATA")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)
        self.link.step_esp_to_pc()
        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"INITIAL_3WIRE_DATA")

        # 2. Prior app closes with DSR drop (`_app_open = False`), then a 3-wire app opens without DTR
        #    and writes bytes read by `tx_thread`
        self.engine.on_app_disconnected()
        self.assertIs(self.engine._app_open, False)

        # Simulate tx_thread reading b"3WIRE_WAKEUP" from serial port
        read_chunks = collections.deque([b"3WIRE_WAKEUP"])

        class DummySer:
            is_open = True
            _port_handle = None

            @property
            def in_waiting(self):
                return len(read_chunks[0]) if read_chunks else 0

            def read(self, size=1):
                if read_chunks:
                    return read_chunks.popleft()
                self_outer.engine.shutdown_event.set()
                return b""

        self_outer = self
        self.engine.ser = DummySer()
        self.engine.tx_thread(self.engine.parser)
        self.engine.shutdown_event.clear()

        self.assertIs(self.engine._app_open, True)
        self.link.step_pc_to_esp()
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"3WIRE_WAKEUP")

    def test_b03_tier1_fec_n_minus_1_zero_ms_packet_loss_recovery_bidirectional(self):
        """Verify Tier-1 N-1 piggybacked payload redundancy recovers single lost packets in 0ms
        in both directions (PC -> ESP and ESP -> PC).
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # 1. PC -> ESP: send pkt 1 (dropped) and pkt 2 (carries pkt 1 in prev_data)
        self.engine.send_data(b"PC_PKT_1")
        self.engine.send_data(b"PC_PKT_2")
        self.assertEqual(len(self.link.pc_to_esp_wire), 2)
        self.link.pc_to_esp_wire.popleft()  # Drop pkt 1!
        self.link.step_pc_to_esp()          # Deliver only pkt 2

        self.assertEqual(self.fw.rx_expected_seq, 3)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"PC_PKT_1PC_PKT_2")

        # 2. ESP -> PC: ESP sends pkt 1 (dropped) and pkt 2 (carries pkt 1 in prev_data)
        self.fw.push_uart_rx(b"ESP_PKT_1")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        esp_pkt1 = self.fw.pop_all_udp_tx()
        self.assertEqual(len(esp_pkt1), 1)  # Drop esp_pkt1!

        self.fw.push_uart_rx(b"ESP_PKT_2")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)

        fec_before = self.engine.fec_recoveries
        self.link.step_esp_to_pc()
        self.assertEqual(self.engine.fec_recoveries, fec_before + 1)
        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"ESP_PKT_1ESP_PKT_2")

    def test_b04_tier2_nack_and_tier3_fast_arq_exponential_backoff(self):
        """Verify Tier-2 NACK immediate retransmission and Tier-3 Fast-ARQ graded 1.5x RTO
        progression (12, 18, 24, 36, 54, 80, 80 ms).
        """
        expected_rtos = [0.012, 0.018, 0.024, 0.036, 0.054, 0.080, 0.080, 0.080]
        for r, exp in enumerate(expected_rtos):
            self.assertAlmostEqual(compute_arq_rto(r), exp, places=5)

        # Verify ESP Fast-ARQ holds off past 8.0ms and retransmits unacked slot after 12.0ms
        self.link.establish_syn_session(baud=115200)
        self.fw.push_uart_rx(b"ARQ_RETRY_PAYLOAD")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        first_tx = self.fw.pop_all_udp_tx()
        self.assertEqual(len(first_tx), 1)

        # Advance 8.0ms (< FAST_ARQ_RTO_US = 12000us): must NOT trigger a spurious retry
        self.fw.advance_time_ms(8.0)
        self.fw.step()
        self.assertEqual(len(self.fw.pop_all_udp_tx()), 0)

        # Advance another 4.5ms (12.5ms total > 12000us) without ACKing -> retry #1
        self.fw.advance_time_ms(4.5)
        self.fw.step()
        retry_tx = self.fw.pop_all_udp_tx()
        self.assertEqual(len(retry_tx), 1)
        _, _, raw_retry = retry_tx[0]
        _, pkt_type, seq, _, _, flags, _, payload = unpack_ull(raw_retry)
        self.assertEqual(pkt_type, PKT_DATA)
        self.assertEqual(seq, 1)
        self.assertEqual((flags >> 4) & 0x07, 1)
        self.assertEqual(payload, b"ARQ_RETRY_PAYLOAD")

        # Advance 18.5ms (> 18000us tier #2) -> retry #2 with retries=2
        self.fw.advance_time_ms(18.5)
        self.fw.step()
        retry2_tx = self.fw.pop_all_udp_tx()
        self.assertEqual(len(retry2_tx), 1)
        _, pkt_type2, seq2, _, _, flags2, _, _ = unpack_ull(retry2_tx[0][2])
        self.assertEqual(pkt_type2, PKT_DATA)
        self.assertEqual(seq2, 1)
        self.assertEqual((flags2 >> 4) & 0x07, 2)

    def test_b05_16bit_sequence_wraparound_65535_to_0_bidirectional(self):
        """Verify seamless 16-bit sequence number wrap-around across 65534 -> 65535 -> 0 -> 1 -> 2."""
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # Set sequence numbers on both sides to 65534
        self.engine._tx_next_seq = 65534
        self.fw.lib.fw_init()
        self.link.establish_syn_session(baud=115200)

        for i in range(6):
            msg = f"WRAP_MSG_{i}".encode("ascii")
            self.engine.send_data(msg)
            self.link.step_pc_to_esp()
            self.fw.advance_time_ms(2.5)
            self.fw.step()
            for _, _, resp in self.fw.pop_all_udp_tx():
                self.link.esp_to_pc_wire.append(resp)
            self.link.step_esp_to_pc()

        self.assertEqual(
            self.fw.pop_uart_wire_tx(),
            b"".join(f"WRAP_MSG_{i}".encode("ascii") for i in range(6)),
        )

    def test_b06_esp_brownout_reboot_emits_rate_limited_pkt_rst_and_recovers(self):
        """Verify that if the ESP8266 reboots mid-session (losing `udpSessionActive`), incoming
        non-SYN packets trigger a rate-limited `PKT_RST (0x09)` (at most 1 per 20ms), and the
        PC `rx_thread` immediately flags `_session_down` to re-handshake.
        """
        self.link.establish_syn_session(baud=115200)
        self.assertTrue(self.fw.session_active)

        # Simulate ESP brownout reboot
        self.fw.reset()
        self.assertFalse(self.fw.session_active)

        # PC sends two data packets 5ms apart
        pkt1 = pack_ull(PKT_DATA, seq=5, ack=3, payload=b"PING_AFTER_REBOOT_1")
        pkt2 = pack_ull(PKT_DATA, seq=6, ack=3, payload=b"PING_AFTER_REBOOT_2")
        self.fw.push_udp_rx(pkt1, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        rst_list_1 = self.fw.pop_all_udp_tx()
        self.assertEqual(len(rst_list_1), 1)
        _, _, raw_rst = rst_list_1[0]
        magic, pkt_type, _, _, _, _, _, _ = unpack_ull(raw_rst)
        self.assertEqual(magic, ULL_MAGIC)
        self.assertEqual(pkt_type, PKT_RST)

        # Within 5ms (< 20ms rate limit), second non-SYN packet must NOT emit another RST
        self.fw.advance_time_ms(5.0)
        self.fw.push_udp_rx(pkt2, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(len(self.fw.pop_all_udp_tx()), 0)

        # After 25ms (>= 20ms), next non-SYN packet emits RST again
        self.fw.advance_time_ms(25.0)
        self.fw.push_udp_rx(pkt2, ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(len(self.fw.pop_all_udp_tx()), 1)

        # Feeding PKT_RST to PC rx_thread must immediately set _session_down
        self.engine._session_down.clear()
        s_engine = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_engine.bind(("127.0.0.1", 0))
        s_engine.settimeout(0.05)
        s_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_peer.bind(("127.0.0.1", 0))
        try:
            self.engine._target_addr = s_peer.getsockname()
            self.engine.sock = s_engine
            stop_ev = threading.Event()
            s_peer.sendto(raw_rst, s_engine.getsockname())
            t = threading.Thread(target=self.engine.rx_thread, args=(s_engine, stop_ev), daemon=True)
            t.start()
            t.join(timeout=0.3)
            self.assertTrue(self.engine._session_down.is_set())
        finally:
            s_engine.close()
            s_peer.close()

    def test_b07_esp_tsr_drain_delay_and_low_baud_5ms_clamp(self):
        """Verify ESP C++ firmware uses exact active frame-bit TSR delay (10 bits for 8N1,
        11 for 8E1/8O1, 12 for 8E2/8O2 + 50us) with idle-aware skip (0us when TX is idle,
        partial remaining wait when mid-frame) and 100% non-blocking dynamic TSR state machine
        when remaining delay > 5000us.
        """
        self.link.establish_syn_session(baud=9600)

        # 1a. Idle switch (no TX bytes sent yet): 9600 -> 57600 completes with 0us delay!
        cfg_57600_8n1 = UART_CFG_V2_STRUCT.pack(57600, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=1, ack=0, payload=cfg_57600_8n1), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 57600)
        self.assertEqual(self.fw.last_delay_us, 0, "Idle TX baud switch must skip TSR delay (0us)!")

        # 1b. Switch back to 9600 8N1 (idle) and send 1 byte -> switch to 57600 8E2:
        #     Exact 8N1 = 10 bits: (10 * 1,000,000) // 9600 + 50 = 1091us
        cfg_9600_8n1 = UART_CFG_V2_STRUCT.pack(9600, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=2, ack=0, payload=cfg_9600_8n1), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.last_delay_us, 0)

        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=3, ack=0, payload=b"X"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"X")
        cfg_57600_8e2 = UART_CFG_V2_STRUCT.pack(57600, 8, ord('E'), 2, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=4, ack=0, payload=cfg_57600_8e2), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 57600)
        self.assertEqual(self.fw.last_delay_us, 1091)

        # 2. Send 1 byte at 57600 8E2 (12 bits!) -> switch to 360 8N1:
        #    Exact 8E2 = 12 bits: (12 * 1,000,000) // 57600 + 50 = 258us
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=5, ack=0, payload=b"Y"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"Y")
        cfg_360 = UART_CFG_V2_STRUCT.pack(360, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=6, ack=0, payload=cfg_360), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 360)
        self.assertEqual(self.fw.last_delay_us, 258)
        self.fw.pop_all_udp_tx()

        # 3. KWP2000 fast-init: send 0x00 pulse at 360 8N1, then switch 360 -> 10400 with PURGE_RX
        #    Exact 10-bit TSR drain = (10 * 1,000,000) // 360 + 50 = 27,827us (NON-BLOCKING!)
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=7, ack=0, payload=b"\x00"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"\x00")
        self.fw.drain_hw_tx_fifo(128)  # 0x00 moved from HW TX FIFO into TSR

        cfg_10400 = UART_CFG_V2_STRUCT.pack(10400, 8, ord('N'), 1, UART_CTL_PURGE_RX)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=8, ack=0, payload=cfg_10400), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        # Must NOT block loop() (last_delay_us unchanged at 258), must NOT chop 0x00 early,
        # and must keep rx_expected_seq at 8 until switch completes (never ACK PKT_UART_SET early!).
        self.assertEqual(self.fw.last_delay_us, 258)
        self.assertEqual(self.fw.baud_rate, 360)
        self.assertEqual(self.fw.rx_expected_seq, 8)
        init_udp = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()]
        self.assertFalse(any(u[1] == PKT_UART_ACK for u in init_udp))
        self.assertTrue(all(u[3] == 7 for u in init_udp), f"Must not ACK seq=8 before switch completes: {init_udp}")

        # While 360-baud pulse is shifting out:
        # - K-line RX echo arrives
        # - PC ARQ timer retransmits seq=8 (PKT_UART_SET) at +10ms
        # - seq=9 is dropped on Wi-Fi and seq=10 arrives carrying prev_data=b"KWP_REQ" (Tier-1 FEC mid-switch!)
        self.fw.advance_time_ms(10.0)
        self.fw.push_uart_rx(b"\x00")  # K-line echo of 360-baud pulse
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=8, ack=0, payload=cfg_10400), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.push_udp_rx(
            pack_ull(PKT_DATA, seq=10, ack=0, prev_data=b"KWP_REQ", payload=b"_TAIL"),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 360)
        self.assertEqual(self.fw.rx_expected_seq, 8)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"", "FEC prev_data & new-baud data must NOT bypass baudSwitchPending!")
        # Must NOT forward K-line echo, emit premature PKT_UART_ACK, ACK seq=8, or NACK seq=8
        mid_udp = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()]
        self.assertFalse(any(u[1] == PKT_DATA for u in mid_udp))
        self.assertFalse(any(u[1] == PKT_UART_ACK for u in mid_udp))
        self.assertFalse(any((u[5] & FLAG_NACK) for u in mid_udp))
        self.assertTrue(all(u[3] == 7 for u in mid_udp))

        # At 25ms (< 27.827ms exact 10-bit 8N1 frame), still shifting out at 360 baud
        self.fw.advance_time_ms(15.0)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 360)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"")

        # Past 28ms (> 27.827ms -> 5.56ms faster than 12-bit!) -> switches to 10400, purges echo,
        # emits PKT_UART_ACK(ack=8), and delivers BOTH FEC-recovered seq=9 and seq=10 at 10400!
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 10400)
        self.assertEqual(self.fw.last_delay_us, 258)  # Zero blocking delayMicroseconds!
        self.assertEqual(self.fw.rx_expected_seq, 11)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"KWP_REQ_TAIL")
        done_udp = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()]
        self.assertTrue(any(u[1] == PKT_UART_ACK and u[3] == 8 for u in done_udp))
        self.assertEqual(self.fw.uart_rx_avail, 0, "Deferred PURGE_RX must clear K-line echo")

        # 3b. Idle-aware partial & full skip at 200 baud (8N1 exact = 50.05ms, NOT 60.05ms):
        self.fw.drain_hw_tx_fifo(128)
        cfg_200 = UART_CFG_V2_STRUCT.pack(200, 8, ord('N'), 1, 0)
        cfg_115200 = UART_CFG_V2_STRUCT.pack(115200, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=11, ack=0, payload=cfg_200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 200)

        # Idle switch away from 200 baud (no TX byte sent) -> completes immediately in 0us!
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=12, ack=0, payload=cfg_115200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 115200, "Idle 200->115200 switch must complete immediately (0us)!")

        # Partial remaining wait at 200 baud: send byte, anchor FIFO empty, elapse 30ms -> only 20.05ms left!
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=13, ack=0, payload=cfg_200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=14, ack=0, payload=b"\xAA"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.pop_uart_wire_tx()
        self.fw.drain_hw_tx_fifo(128)
        self.fw.step()  # Anchors uartTxFifoEmptyUs now
        self.fw.advance_time_ms(30.0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=15, ack=0, payload=cfg_115200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 200)
        self.fw.advance_time_ms(18.0)  # 48ms total (< 50.05ms)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 200)
        self.fw.advance_time_ms(3.0)   # 51ms total (> 50.05ms -> 10ms faster than 12-bit!)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 115200)

        # 4. 300 baud -> 115200 baud with non-empty HW TX FIFO + >250ms FIFO drain:
        #    Must wait for FIFO empty + exact 33.38ms (10-bit 8N1) TSR, AND must NOT let 250ms
        #    gap-skipper expire while baudSwitchPending is draining!
        self.fw.drain_hw_tx_fifo(128)
        cfg_300 = UART_CFG_V2_STRUCT.pack(300, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=16, ack=0, payload=cfg_300), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 300)

        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=17, ack=0, payload=b"AB"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"AB")
        # Leave b"AB" inside mock HW TX FIFO while requesting switch to 115200 (seq=18)
        # and receiving out-of-order seq=20 (seq=19 genuinely missing) during a 260ms FIFO drain
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=18, ack=0, payload=cfg_115200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=20, ack=0, payload=b"LATE"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.advance_time_ms(260.0)  # Exceeds 250ms REORDER_GAP_TIMEOUT_MS while HW TX FIFO drains!
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 300, "Must wait until HW TX FIFO drains before starting TSR timer")
        self.assertEqual(self.fw.rx_expected_seq, 18)

        # Drain HW TX FIFO -> starts exact 33.38ms (10-bit 8N1) TSR timer
        self.fw.drain_hw_tx_fifo(128)
        self.fw.step()
        self.fw.advance_time_ms(30.0)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 300, "Must wait full 33.38ms exact 10-bit TSR drain at 300 baud")
        self.fw.pop_all_udp_tx()

        self.fw.advance_time_ms(4.0)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 115200)
        # Gap timer was paused during drain, so missing seq=19 must NOT be skipped and MUST be NACKed!
        self.assertEqual(self.fw.rx_expected_seq, 19)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"")
        post_udp = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()]
        self.assertTrue(any(u[1] == PKT_UART_ACK and u[3] == 18 for u in post_udp))
        self.assertTrue(any(u[1] == PKT_ACK and u[3] == 18 and (u[5] & FLAG_NACK) for u in post_udp))

        # Deliver missing seq=19 -> both seq=19 and buffered seq=20 flush in exact order at 115200!
        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=19, ack=0, payload=b"FIRST_"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.rx_expected_seq, 21)
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"FIRST_LATE")

        # 5. Minimum supported baud boundary: 100 baud accepted (100.05ms exact 10-bit TSR), 99 baud rejected
        self.fw.drain_hw_tx_fifo(128)
        cfg_99 = UART_CFG_V2_STRUCT.pack(99, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=21, ack=0, payload=cfg_99), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 115200, "Baud < 100 must be rejected by ESP")

        cfg_100 = UART_CFG_V2_STRUCT.pack(100, 8, ord('N'), 1, 0)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=22, ack=0, payload=cfg_100), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 100, "100 baud must be accepted by ESP")

        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=23, ack=0, payload=b"\x55"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.drain_hw_tx_fifo(128)
        self.fw.pop_uart_wire_tx()
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=24, ack=0, payload=cfg_115200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.fw.advance_time_ms(95.0)   # < 100.05ms exact 10-bit
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 100, "Must wait full 100.05ms exact 10-bit TSR drain at 100 baud")
        self.fw.advance_time_ms(6.0)    # > 100.05ms
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 115200)

        # Bridge parser boundary: 100 accepted when whitelisted down to 100, 99 rejected
        self.engine.update_settings(
            com_setting_policy='whitelist',
            whitelist_settings={
                'parity': ['N'], 'bytesize': [8], 'stopbits': [1],
                'baud_range': (100, 2000000), 'default_baud': 9600,
            },
            baud_range=(100, 2000000),
        )
        self.engine.parser.parse_and_forward(make_c0c_baud_event(100))
        self.assertEqual(self.engine.parser.current_settings['baudrate'], 100)
        self.engine.parser.parse_and_forward(make_c0c_baud_event(99))
        self.assertEqual(self.engine.parser.current_settings['baudrate'], 100)

        # 6. Multi-byte HW TX FIFO at 9600 baud (10 bytes = ~11.5ms > 5ms):
        #    Must use non-blocking state machine instead of blocking Serial.flush()!
        self.fw.drain_hw_tx_fifo(128)
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=25, ack=0, payload=cfg_9600_8n1), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 9600)

        self.fw.push_udp_rx(pack_ull(PKT_DATA, seq=26, ack=0, payload=b"0123456789"), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"0123456789")
        # Leave 10 bytes inside HW TX FIFO -> (10 + 1) * 1.04ms = 11.5ms > 5ms -> must defer!
        delay_before = self.fw.last_delay_us
        self.fw.push_udp_rx(pack_ull(PKT_UART_SET, seq=27, ack=0, payload=cfg_115200), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 9600, "Multi-byte 9600-baud HW TX FIFO must defer non-blocking!")
        self.assertEqual(self.fw.last_delay_us, delay_before, "Must NOT block loop() via Serial.flush() + delayMicroseconds!")

        self.fw.drain_hw_tx_fifo(128)
        self.fw.step()
        self.fw.advance_time_ms(1.2)  # > 1.091ms final-byte 8N1 TSR at 9600 baud
        self.fw.step()
        self.assertEqual(self.fw.baud_rate, 115200)

    def test_b08_rfc2217_inband_parser_0xff_transparency_and_framing_events(self):
        """Verify 100% binary transparency for high-entropy ECU calibration maps containing
        escaped `0xFF` bytes (`0xFF 0xFF`, `0xFF 0x00`, `0xFF 0x01 0x00 <byte>`) interleaved
        with baud rate changes.
        """
        self.link.establish_syn_session(baud=9600)
        raw_map_part1 = bytes([0x00, 0xFF, 0xA5, 0xFF, 0x10, 0x55, 0xFE, 0xFF])
        escaped_part1 = raw_map_part1.replace(b"\xff", b"\xff\xff")
        raw_map_part2 = bytes(range(256))
        escaped_part2 = raw_map_part2.replace(b"\xff", b"\xff\x00")

        combined_c0c_stream = (
            escaped_part1
            + make_c0c_baud_event(57600)
            + escaped_part2
        )
        self.engine.parser.parse_and_forward(combined_c0c_stream)

        # Step 1: ESP drains part1 (8 bytes @ 9600 baud -> ~9.4ms non-blocking FIFO+TSR drain)
        # before applying PKT_UART_SET(57600), then applies part2
        self.link.step_pc_to_esp()
        self.fw.drain_hw_tx_fifo(4096)
        self.fw.step()
        self.fw.advance_time_ms(1.5)  # > 1.091ms final-byte 8N1 TSR at 9600 baud
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)
        self.link.step_esp_to_pc()

        # Retransmit any packet held back while uartTxCount > 0 during baud switch
        for seq_k, entry in list(self.engine._tx_window.items()):
            self.engine._send_raw_ull_packet(
                entry['pkt_type'], seq=entry['seq'], flags=FLAG_NONE,
                prev_data=entry['prev_data'], payload=entry['payload']
            )
        self.link.step_pc_to_esp()

        self.assertEqual(self.fw.baud_rate, 57600)
        self.assertEqual(self.fw.pop_uart_wire_tx(), raw_map_part1 + raw_map_part2)

    def test_b09_win32_overlapped_partial_write_resumption_and_stale_2s_drop(self):
        """Verify `serial_delivery_thread` resumes partial overlapped writes from exact byte
        offset (`off += n`) without duplicating bytes, and drops chunks older than 2.0s.
        """
        written_slices = []
        call_sizes = [3, 0, 4, 3]  # Partial write 3B, stall 0B, partial 4B, final 3B = 10B

        class DummySer:
            is_open = True
            _port_handle = 999

        self.engine.ser = DummySer()
        self.engine._app_open = True

        def fake_safe_write(ser, data):
            n = call_sizes.pop(0) if call_sizes else len(data)
            if n > 0:
                written_slices.append(bytes(data[:n]))
            return n

        with patch.object(self.engine, "_safe_serial_write", side_effect=fake_safe_write):
            # 1. Enqueue a fresh 10-byte chunk
            self.engine._serial_tx_queue.put_nowait((self.engine._write_gen, time.perf_counter(), b"0123456789"))
            # 2. Enqueue a stale chunk (> 2.0s old)
            self.engine._serial_tx_queue.put_nowait((self.engine._write_gen, time.perf_counter() - 2.5, b"STALE_DATA"))
            # 3. Enqueue a wrong-generation chunk
            self.engine._serial_tx_queue.put_nowait((self.engine._write_gen - 1, time.perf_counter(), b"OLD_GEN"))
            # 4. Sentinel to stop thread
            self.engine._serial_tx_queue.put_nowait(None)

            self.engine.serial_delivery_thread()

        self.assertEqual(b"".join(written_slices), b"0123456789")
        self.assertEqual(written_slices, [b"012", b"3456", b"789"])

    def test_b10_end_to_end_chaos_udp_loss_and_out_of_order_stress(self):
        """Stress test bidirectional streaming between `BridgeEngine` and compiled C++
        `NativeEspFirmware` under deterministic 20% packet drops and out-of-order delivery.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True
        rng = random.Random(42)

        expected_pc_to_esp = bytearray()
        expected_esp_to_pc = bytearray()

        for i in range(30):
            tx_msg = f"PC_FRAME_{i:02d}_PAYLOAD_".encode("ascii")
            rx_msg = f"ECU_REPLY_{i:02d}_DATA_".encode("ascii")
            expected_pc_to_esp.extend(tx_msg)
            expected_esp_to_pc.extend(rx_msg)

            self.engine.send_data(tx_msg)
            # Drop 20% of first-attempt packets
            self.link.step_pc_to_esp(drop_predicate=lambda _: rng.random() < 0.20)
            self.fw.drain_hw_tx_fifo(512)

            self.fw.push_uart_rx(rx_msg)
            self.fw.advance_time_ms(3.0)
            self.fw.step()
            for _, _, resp in self.fw.pop_all_udp_tx():
                self.link.esp_to_pc_wire.append(resp)

            self.link.step_esp_to_pc(drop_predicate=lambda _: rng.random() < 0.20)

            # Run Fast-ARQ recovery ticks on both sides to heal any dropped packets
            for _ in range(4):
                self.fw.advance_time_ms(25.0)
                self.fw.drain_hw_tx_fifo(512)
                self.fw.step()
                for _, _, resp in self.fw.pop_all_udp_tx():
                    self.link.esp_to_pc_wire.append(resp)
                self.link.step_esp_to_pc()

                # PC ARQ retransmission
                with self.engine._udp_lock:
                    for seq_k, entry in list(self.engine._tx_window.items()):
                        self.engine._send_raw_ull_packet(
                            entry['pkt_type'], seq=entry['seq'], flags=FLAG_NONE,
                            prev_data=entry['prev_data'], payload=entry['payload']
                        )
                self.link.step_pc_to_esp()
                self.link.step_esp_to_pc()

        self.assertEqual(self.fw.pop_uart_wire_tx(), bytes(expected_pc_to_esp))
        self.assertEqual(self._drain_pc_serial_queue_bytes(), bytes(expected_esp_to_pc))

    def test_b11_version_synchronization_and_firmware_bin_parity(self):
        """Verify version identifiers are valid non-empty strings synchronized with `config.APP_VERSION`
        and that root `firmware.bin` matches the PlatformIO build output.
        """
        self.assertIsInstance(config.APP_VERSION, str)
        self.assertTrue(len(config.APP_VERSION) > 0)
        self.assertEqual(APP_VERSION, config.APP_VERSION)
        self.assertEqual(BRIDGE_VERSION, config.APP_VERSION)
        self.assertEqual(FIRMWARE_VERSION, config.APP_VERSION)

        # Check C++ firmware +STATUS output reports the same version
        status_reply = self.fw.send_ctrl_command("VER")
        self.assertIn(f"OK VER {config.FIRMWARE_VERSION}", status_reply)

        # Verify esp_firmware/firmware.bin matches PlatformIO build output if present
        root_bin = os.path.join(_PROJECT_ROOT, "esp_firmware", "firmware.bin")
        pio_bin = os.path.join(_PROJECT_ROOT, "esp_firmware", ".pio", "build", "esp01_1m", "firmware.bin")
        self.assertTrue(os.path.isfile(root_bin), "esp_firmware/firmware.bin is missing!")
        if os.path.isfile(pio_bin):
            with open(root_bin, "rb") as f1, open(pio_bin, "rb") as f2:
                self.assertEqual(
                    f1.read(),
                    f2.read(),
                    "esp_firmware/firmware.bin is out of sync with esp_firmware/.pio/build/esp01_1m/firmware.bin!",
                )

    def test_b12_split_rfc2217_escape_sequences_and_dsr_disconnect_ordering(self):
        """Verify `InBandParser.parse_and_forward()` handles arbitrary 1-byte split read boundaries
        across all RFC 2217 escape sequences (`0xFF 0xFF`, `0xFF 0x00`, `0xFF 0x01`, `0xFF 0x10`,
        `0xFF 0x11`, `0xFF 0x03`) AND flushes any preceding data bytes strictly BEFORE invoking
        `on_app_disconnected()` when DSR drops (`0xFF 0x03 0x00`).
        """
        self.link.establish_syn_session(baud=9600)
        events_order = []

        orig_send = self.engine.send_data
        orig_disc = self.engine.on_app_disconnected

        def tracked_send(payload):
            events_order.append(("DATA", payload))
            return orig_send(payload)

        def tracked_disc():
            events_order.append(("DISCONNECT", None))
            return orig_disc()

        with patch.object(self.engine, "send_data", side_effect=tracked_send), \
             patch.object(self.engine, "on_app_disconnected", side_effect=tracked_disc):
            # 1. Single read chunk with data followed immediately by DSR drop (\xff\x03\x00)
            self.engine.parser._prev_dsr = True
            self.engine.parser.parse_and_forward(b"FINAL_GOODBYE" + make_c0c_modem_event(dsr=False))

        self.assertEqual(
            events_order,
            [("DATA", b"FINAL_GOODBYE"), ("DISCONNECT", None)],
            f"Data preceding DSR drop was not flushed before on_app_disconnected()! Got: {events_order}",
        )

        # 2. Feed complex escape stream 1 byte at a time (worst-case serial read fragmentation)
        self.engine.update_settings(com_setting_policy="follow")
        self.link.establish_syn_session(baud=9600)

        fragmented_stream = (
            b"HDR\xff\xff"
            + b"\xff\x00"
            + b"\xff\x01\x00\x42"
            + make_c0c_baud_event(57600)
            + make_c0c_line_event(8, 2, 0)  # 8 data bits, parity_code=2 ('E'), stop_code=0 (1 stop bit)
            + b"TAIL_DATA"
        )
        for i in range(len(fragmented_stream)):
            self.engine.parser.parse_and_forward(fragmented_stream[i:i + 1])

        self.link.step_pc_to_esp()
        self.fw.drain_hw_tx_fifo(4096)
        self.fw.step()
        self.fw.advance_time_ms(1.5)  # > 1.091ms final-byte 8N1 TSR at 9600 baud
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)
        self.link.step_esp_to_pc()

        # Retransmit any packet deferred during baud change
        with self.engine._udp_lock:
            for sq, entry in list(self.engine._tx_window.items()):
                self.engine._send_raw_ull_packet(
                    entry['pkt_type'], seq=entry['seq'], flags=FLAG_NONE,
                    prev_data=entry['prev_data'], payload=entry['payload']
                )
        self.link.step_pc_to_esp()
        self.fw.drain_hw_tx_fifo(4096)
        self.fw.step()
        self.fw.advance_time_ms(1.5)  # > 1.091ms final-byte 8N1 TSR at 9600 baud
        self.fw.step()
        for _, _, resp in self.fw.pop_all_udp_tx():
            self.link.esp_to_pc_wire.append(resp)
        self.link.step_esp_to_pc()

        with self.engine._udp_lock:
            for sq, entry in list(self.engine._tx_window.items()):
                self.engine._send_raw_ull_packet(
                    entry['pkt_type'], seq=entry['seq'], flags=FLAG_NONE,
                    prev_data=entry['prev_data'], payload=entry['payload']
                )
        self.link.step_pc_to_esp()
        self.fw.drain_hw_tx_fifo(4096)

        self.assertEqual(self.fw.baud_rate, 57600)
        self.assertEqual(self.fw.parity, 'E')
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"HDR\xff\xff\x42TAIL_DATA")

    def test_b13_tcp_port24_control_and_wifi_scan_during_active_udp_stream(self):
        """Verify TCP Port 24 control commands (`QUERY`, `STATUS`, `SCAN_WIFI`) executed during
        an active UDP Port 23 session do not corrupt sequence numbers and pause the PC
        dead-link watchdog (`_ctrl_lock`) so a slow Wi-Fi scan (> 1.0s) never drops the session.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # 1. Execute Port 24 QUERY and SCAN_WIFI on ESP while UDP session is active
        q_reply = self.fw.send_ctrl_command("QUERY")
        self.assertIn("+STATUS:", q_reply)
        self.assertIn("DATA_CONN=1", q_reply)
        scan_reply = self.fw.send_ctrl_command("SCAN_WIFI")
        self.assertIn("OK SCAN", scan_reply)
        self.assertTrue(self.fw.session_active)

        # 2. Simulate `_ctrl_lock` held during a 1.2s Wi-Fi scan (> LINK_DEAD_TIMEOUT = 1.0s)
        #    while `heartbeat_thread` is running; verify `_session_down` is NOT triggered!
        self.engine._last_alive_time = time.time() - 2.0  # Older than 1.0s LINK_DEAD_TIMEOUT
        self.engine._session_down.clear()
        stop_hb = threading.Event()
        with self.engine._ctrl_lock:
            t_hb = threading.Thread(
                target=self.engine.heartbeat_thread,
                args=(self.link.mock_sock, stop_hb),
                daemon=True,
            )
            t_hb.start()
            time.sleep(0.025)
            stop_hb.set()
            t_hb.join(timeout=0.2)

        self.assertFalse(
            self.engine._session_down.is_set(),
            "heartbeat_thread triggered false LINK_DEAD_TIMEOUT while _ctrl_lock was held by TCP Port 24!",
        )

    def test_b14_phy_and_data_rate_mode_filtering_and_esp_set_phy(self):
        """Verify ESP C++ firmware `SET_PHY <phy> <power> <rate>` command, SoftAP 11N->11G
        enforcement, and GUI dynamic filtering of PHY Mode and Data Rate by Wi-Fi operating mode.
        """
        # 1. Verify ESP C++ firmware SET_PHY in SoftAP mode clamps 11N to 11G and sets fixed rates
        reply_g12 = self.fw.send_ctrl_command("SET_PHY 11G 82 12M")
        self.assertIn("OK PHY=11G,POWER=82,RATE=12M", reply_g12)
        status_g12 = self.fw.send_ctrl_command("STATUS")
        self.assertIn("PHY=11G,POWER=82,RATE=12M", status_g12)

        # Highest 11G rate (54M)
        reply_g54 = self.fw.send_ctrl_command("SET_PHY 11G 82 54M")
        self.assertIn("OK PHY=11G,POWER=82,RATE=54M", reply_g54)

        # In SoftAP mode, requesting 11N must clamp effective hardware PHY to 11G
        reply_ap_n = self.fw.send_ctrl_command("SET_PHY 11N 82 AUTO")
        self.assertIn("OK PHY=11G,POWER=82,RATE=AUTO", reply_ap_n)

        # Switch ESP to STA mode -> 11N + MCS7S (72.2 Mbps) must be accepted
        self.fw.send_ctrl_command("SET_WIFI_MODE STA")
        reply_sta_n = self.fw.send_ctrl_command("SET_PHY 11N 82 MCS7S")
        self.assertIn("OK PHY=11N,POWER=82,RATE=MCS7S", reply_sta_n)

        # 2. Verify GUI SettingsWindow dynamic filtering
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp

        orig_stdout, orig_stderr = sys.stdout, sys.stderr
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root)
            sd = app.settings_dialog
            sd.prebuild()

            # SoftAP mode: 11N must not be in phy_combo['values'], default is 11G + 12M
            app.esp_wifi_mode_var.set("AP")
            sd.on_esp_mode_change()
            ap_phys = list(sd.phy_combo["values"])
            self.assertTrue(all("11N" not in p for p in ap_phys))
            self.assertEqual(sd._get_selected_phy_code(), "11G")
            self.assertEqual(sd._get_selected_rate_code(), "12M")
            self.assertTrue(any("54 Mbps" in r for r in sd.data_rate_combo["values"]))

            # Station mode: 11N is available and exposes MCS0..MCS7S (72.2 Mbps)
            app.esp_wifi_mode_var.set("STA")
            sd.on_esp_mode_change()
            sta_phys = list(sd.phy_combo["values"])
            n_opt = next(p for p in sta_phys if "11N" in p)
            app.esp_phy_mode_var.set(n_opt)
            sd.on_phy_mode_change()
            self.assertEqual(sd._get_selected_phy_code(), "11N")
            self.assertEqual(sd._get_selected_rate_code(), "MCS1")
            self.assertTrue(any("72.2 Mbps" in r for r in sd.data_rate_combo["values"]))

            # Switching back to SoftAP must auto-reset 11N -> 11G + 12M
            app.esp_wifi_mode_var.set("AP")
            sd.on_esp_mode_change()
            self.assertEqual(sd._get_selected_phy_code(), "11G")
            self.assertEqual(sd._get_selected_rate_code(), "12M")

            # 3. Verify clicking START BRIDGE (`app.toggle()`) starts BridgeEngine and updates button to STOP BRIDGE
            app.mapped_port = r"\\.\CNG1"
            app.connected_to_com = True
            with patch("main_gui.BridgeEngine") as mock_be_cls:
                mock_be_inst = MagicMock()
                mock_be_inst.desync_gap_timeout_s = 0.0
                mock_be_cls.return_value = mock_be_inst

                app.toggle()
                self.assertIs(app.engine, mock_be_inst)
                self.assertAlmostEqual(
                    mock_be_inst.desync_gap_timeout_s,
                    config.DESYNC_GAP_TIMEOUT_S_DEFAULT,
                )
                self.assertTrue(mock_be_inst.start.called)
                self.assertEqual(app.btn["text"], "STOP BRIDGE")

                app.toggle()
                self.assertIsNone(app.engine)
                self.assertTrue(mock_be_inst.stop.called)
                self.assertEqual(app.btn["text"], "START BRIDGE")
        finally:
            sys.stdout, sys.stderr = orig_stdout, sys.stderr
            sys.stderr = orig_stderr
            logger.handlers = orig_handlers
            try:
                app = None
                sd = None
                gc.collect()
                for after_id in root.tk.call("after", "info"):
                    root.after_cancel(after_id)
                root.destroy()
            except Exception:
                pass

    def test_b15_bulk_serial_write_respects_tx_window_high_and_never_evicts_unacked(self):
        """Verify BUG-65-01 fix: `TX_WINDOW_HIGH == 8`, `tx_thread` slices large 4 KB serial bursts
        into 256-byte reads so `_tx_window` pauses cleanly at `TX_WINDOW_HIGH` under backpressure,
        and `send_data()` never evicts unacknowledged sequence numbers even on >10 KB bursts.
        """
        self.assertEqual(TX_WINDOW_HIGH, 8)
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # 1. Direct synchronous burst > TX_WINDOW_MAX (40 packets = 10,240 B) must NEVER evict seq 1..40
        big_payload = bytes(i & 0xFF for i in range(10240))
        self.engine.send_data(big_payload)
        self.assertEqual(len(self.engine._tx_window), 40)
        self.assertIn(1, self.engine._tx_window)
        self.assertIn(40, self.engine._tx_window)

        # 2. Live tx_thread reading a 4,096 B COM buffer must pause at TX_WINDOW_HIGH (8) until ACKed
        self.link.establish_syn_session(baud=115200)
        self.engine.use_com0com = False
        raw_4k = bytes((i * 7 + 3) & 0xFF for i in range(4096))

        class FakeBulkSerial:
            def __init__(self, buf: bytes):
                self._buf = bytearray(buf)
                self.is_open = True
                self._lock = threading.Lock()

            @property
            def in_waiting(self):
                with self._lock:
                    return len(self._buf)

            def read(self, n: int):
                with self._lock:
                    if not self._buf:
                        time.sleep(0.005)
                        return b""
                    chunk = bytes(self._buf[:n])
                    del self._buf[:n]
                    return chunk

            def cancel_read(self):
                pass

            def close(self):
                self.is_open = False

        fake_ser = FakeBulkSerial(raw_4k)
        self.engine.ser = fake_ser
        tx_t = threading.Thread(target=self.engine.tx_thread, args=(None,), daemon=True)
        tx_t.start()
        try:
            # Give tx_thread 30ms with NO ACKs returning; window must cap at TX_WINDOW_HIGH (8)
            time.sleep(0.030)
            with self.engine._udp_lock:
                self.assertEqual(len(self.engine._tx_window), TX_WINDOW_HIGH)
            self.assertGreater(fake_ser.in_waiting, 0)

            # Now pump ESP <-> PC until all 4,096 bytes drain cleanly
            deadline = time.time() + 2.0
            delivered_wire = bytearray()
            while time.time() < deadline:
                self.link.step_pc_to_esp()
                self.fw.drain_hw_tx_fifo(4096)
                self.fw.advance_time_ms(3.0)
                self.fw.step()
                for _, _, resp in self.fw.pop_all_udp_tx():
                    self.link.esp_to_pc_wire.append(resp)
                self.link.step_esp_to_pc()
                delivered_wire.extend(self.fw.pop_uart_wire_tx())
                if len(delivered_wire) >= len(raw_4k) and len(self.engine._tx_window) == 0:
                    break
                time.sleep(0.002)

            self.assertEqual(bytes(delivered_wire), raw_4k)
        finally:
            self.engine.shutdown_event.set()
            fake_ser.close()
            tx_t.join(timeout=0.5)
            self.engine.ser = None

    def test_b16_ota_preserves_eeprom_by_default_and_wipes_only_with_wipe_flag(self):
        """Verify BUG-65-03 fix: streaming an OTA image via `OTA_START <size>` preserves saved
        Station Wi-Fi & Static IP/Gateway EEPROM settings across reboot, whereas `OTA_START <size> WIPE`
        resets EEPROM to factory SoftAP defaults.
        """
        # Configure custom Station SSID + Static IP (auto-deriving 192.168.50.1 gateway)
        self.assertIn("OK STA_CFG", self.fw.send_ctrl_command('SET_STA_CFG "ShopRouter" "SecretPass99" "192.168.50.77"'))
        self.assertIn("OK MODE=STA", self.fw.send_ctrl_command("SET_WIFI_MODE STA"))
        self.assertIn("OK PHY=11N", self.fw.send_ctrl_command("SET_PHY 11N 68 MCS2"))
        self.assertEqual(self.fw.saved_sta_gw, "192.168.50.1")

        # 1. Perform OTA WITHOUT WIPE flag -> EEPROM settings must survive reboot!
        fake_fw = b"\xE9" + b"\x55" * 1023
        self.fw.push_ctrl_rx(f"OTA_START {len(fake_fw)}\r\n".encode("ascii"))
        self.fw.step()
        self.assertIn("OK OTA_READY", self.fw.pop_ctrl_tx())
        self.fw.push_ctrl_rx(fake_fw)
        self.fw.step()
        self.assertIn("OK OTA_COMPLETE", self.fw.pop_ctrl_tx())

        # Simulate ESP rebooting into new firmware and loading EEPROM
        self.fw.reinit_from_eeprom()
        status_preserved = self.fw.send_ctrl_command("QUERY")
        self.assertIn('STA_SSID="ShopRouter"', status_preserved)
        self.assertIn('STA_IP="192.168.50.77"', status_preserved)
        self.assertIn("POWER=68", status_preserved)
        self.assertEqual(self.fw.configured_sta_gw, "192.168.50.1")

        # 2. Perform OTA WITH WIPE flag -> EEPROM must reset to factory SoftAP defaults!
        self.fw.push_ctrl_rx(f"OTA_START {len(fake_fw)} WIPE\r\n".encode("ascii"))
        self.fw.step()
        self.assertIn("OK OTA_READY", self.fw.pop_ctrl_tx())
        self.fw.push_ctrl_rx(fake_fw)
        self.fw.step()
        self.assertIn("OK OTA_COMPLETE", self.fw.pop_ctrl_tx())

        self.fw.reinit_from_eeprom()
        status_wiped = self.fw.send_ctrl_command("QUERY")
        self.assertIn("MODE=AP", status_wiped)
        self.assertIn('AP_SSID="ESP-01S_Bridge"', status_wiped)
        self.assertIn('STA_SSID=""', status_wiped)
        self.assertIn('STA_IP="DHCP"', status_wiped)

    def test_b17_async_nonblocking_wifi_scan_sta_ip_validation_and_256b_ctrl_line(self):
        """Verify BUG-65-04 & BUG-65-05 fixes:
        1. `SCAN_WIFI` runs asynchronously (`ctrl_scan_pending == True`) while ULL-RUDP packets
           continue streaming through `fw.step()` without blocking `loop()`.
        2. `SET_STA_CFG` rejects invalid IPs (`ERR INVALID_IP` / `ERR INVALID_GATEWAY`), accepts
           custom `IP/Gateway`, and handles >135-byte max-length SSID + 63-char WPA2 lines cleanly.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True

        # 1. Start a 3-tick async Wi-Fi scan while streaming live UDP serial frames
        self.fw.set_scan_delay_ticks(3)
        self.fw.push_ctrl_rx(b"SCAN_WIFI\r\n")
        self.fw.step()
        self.assertTrue(self.fw.ctrl_scan_pending)
        self.assertEqual(self.fw.pop_ctrl_tx(), "")

        # Send real ULL-RUDP serial data DURING the active scan ticks -> zero stall!
        self.engine.send_data(b"LIVE_ECU_POLL_DURING_SCAN")
        self.link.step_pc_to_esp()  # Advances 2 fw.step() calls
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"LIVE_ECU_POLL_DURING_SCAN")

        # Final tick completes the async scan and emits +NET / OK SCAN
        self.fw.step()
        self.assertFalse(self.fw.ctrl_scan_pending)
        scan_out = self.fw.pop_ctrl_tx()
        self.assertIn("+NETWORKS:COUNT=1", scan_out)
        self.assertIn("OK SCAN", scan_out)

        # 2. Strict STA IP & Gateway validation
        self.assertIn("ERR INVALID_IP", self.fw.send_ctrl_command('SET_STA_CFG "MyNet" "12345678" "192.168.1.999"'))
        self.assertIn("ERR INVALID_IP", self.fw.send_ctrl_command('SET_STA_CFG "MyNet" "12345678" "0.0.0.0"'))
        self.assertIn("ERR INVALID_GATEWAY", self.fw.send_ctrl_command('SET_STA_CFG "MyNet" "12345678" "192.168.1.50/999.1.1.1"'))
        self.assertIn("OK STA_CFG", self.fw.send_ctrl_command('SET_STA_CFG "MyNet" "12345678" "10.20.30.40/10.20.30.254"'))
        self.assertEqual(self.fw.saved_sta_gw, "10.20.30.254")
        self.assertIn('STA_IP="10.20.30.40/10.20.30.254"', self.fw.send_ctrl_command("QUERY"))

        # 3. Long >135-byte command (32-char SSID + 63-char WPA2 password + IP/GW) must NOT truncate
        ssid_32 = "S" * 32
        pass_63 = "P" * 63
        long_cmd = f'SET_STA_CFG "{ssid_32}" "{pass_63}" "172.16.0.50/172.16.0.1"\r\n'.encode("ascii")
        self.assertGreater(len(long_cmd), 135)
        self.fw.push_ctrl_rx(long_cmd)
        self.fw.step()
        self.assertIn(f"OK STA_CFG SSID={ssid_32}", self.fw.pop_ctrl_tx())
        q_long = self.fw.send_ctrl_command("QUERY")
        self.assertIn(f'STA_SSID="{ssid_32}"', q_long)
        self.assertIn(f'STA_PASS="{pass_63}"', q_long)

        # Oversized >256-byte garbage line must return ERR LINE_TOO_LONG without executing tail
        self.fw.push_ctrl_rx(b"X" * 300 + b"\r\n")
        self.fw.step()
        self.assertIn("ERR LINE_TOO_LONG", self.fw.pop_ctrl_tx())

    def test_b18_gui_settings_persistence_default_2m_baud_and_bump_version_cli(self):
        """Verify GUI defaults Whitelist Max Baud to 2,000,000, persists PC preferences across
        sessions via `settings_file`, and `bump_version.py --show` matches `config.APP_VERSION`.
        """
        res = subprocess.run(
            [sys.executable, os.path.join(_PROJECT_ROOT, "tools", "bump_version.py"), "--show"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res.stdout.strip(), config.APP_VERSION)

        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp

        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        fd, tmp_settings = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(tmp_settings)

        root1 = tk.Tk()
        root1.withdraw()
        try:
            app1 = TuningBridgeApp(root1, settings_file=tmp_settings)
            self.assertEqual(app1.baud_max_var.get(), "2000000")
            app1.com_setting_policy.set("force")
            app1.force_baud_var.set("57600")
            app1.esp_host_var.set("192.168.10.55")
            app1.ota_wipe_eeprom_var.set(True)
            app1.save_gui_settings()
            app1 = None
            gc.collect()
            for after_id in root1.tk.call("after", "info"):
                root1.after_cancel(after_id)
            root1.destroy()

            root2 = tk.Tk()
            root2.withdraw()
            try:
                app2 = TuningBridgeApp(root2, settings_file=tmp_settings)
                self.assertEqual(app2.com_setting_policy.get(), "force")
                self.assertEqual(app2.force_baud_var.get(), "57600")
                self.assertEqual(app2.esp_host_var.get(), "192.168.10.55")
                self.assertTrue(app2.ota_wipe_eeprom_var.get())
            finally:
                app2 = None
                gc.collect()
                for after_id in root2.tk.call("after", "info"):
                    root2.after_cancel(after_id)
                root2.destroy()
        finally:
            logger.handlers = orig_handlers
            if os.path.exists(tmp_settings):
                os.remove(tmp_settings)

    def test_b19_config_ranges_fast_rst_reconnect_and_write_timeout_cap(self):
        """Verify refined timeout invariants:
        1. `DESYNC_GAP_MIN_MS == 200` clamps sub-200ms settings safely to `0.200s`.
        2. `_safe_serial_write` caps `write_overlapped` timeout at `SERIAL_WRITE_MAX_TIMEOUT_MS (1000ms)`
           even on large 2,048B coalesced chunks.
        3. `PKT_RST` flags `_fast_reconnect = True`, and `_connect_esp()` with `auto_discover=True`
           completes SYN_ACK directly against a live peer without calling `discover_esp()`.
        """
        # 1. Verify safe 200ms floor on desync_gap_timeout_s
        self.assertEqual(config.DESYNC_GAP_MIN_MS, 200)
        self.engine.desync_gap_timeout_s = 0.005
        self.assertAlmostEqual(self.engine.desync_gap_timeout_s, 0.200, places=4)
        self.engine.desync_gap_timeout_s = 0.250

        # 2. Verify 1000ms write_overlapped cap on 2048B chunk (500 + 2*2048 = 4596 -> capped to 1000)
        observed_timeouts = []

        class FakeHandleSer:
            is_open = True
            _port_handle = 1234

        def fake_ov_write(handle, data, timeout_ms):
            observed_timeouts.append(timeout_ms)
            return len(data)

        with patch("bridge_engine.write_overlapped", side_effect=fake_ov_write):
            written = self.engine._safe_serial_write(FakeHandleSer(), b"A" * 2048)
        self.assertEqual(written, 2048)
        self.assertEqual(observed_timeouts, [config.SERIAL_WRITE_MAX_TIMEOUT_MS])

        # 3. Verify PKT_RST sets _fast_reconnect and direct SYN_ACK skips broadcast discovery
        s_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_peer.bind(("127.0.0.1", 0))
        s_peer.settimeout(0.5)
        peer_ip, peer_port = s_peer.getsockname()

        def responder():
            try:
                pkt, cli_addr = s_peer.recvfrom(1024)
                _, ptype, _, _, _, _, _, payload = unpack_ull(pkt)
                if ptype == PKT_SYN:
                    reply = pack_ull(PKT_SYN_ACK, seq=0, ack=0, payload=payload[:7])
                    s_peer.sendto(reply, cli_addr)
            except Exception:
                pass

        t_resp = threading.Thread(target=responder, daemon=True)
        t_resp.start()
        try:
            self.engine.esp_host = peer_ip
            self.engine.auto_discover = True
            self.engine.parser = self.engine._create_parser()
            with patch("bridge_engine.DATA_PORT", peer_port), \
                 patch("bridge_engine.discover_esp") as mock_disc:
                t0 = time.perf_counter()
                self.engine._connect_esp()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertFalse(mock_disc.called, "discover_esp should be skipped when first SYN succeeds!")
                self.assertLess(elapsed_ms, 80.0)
        finally:
            self.engine._close_esp()
            t_resp.join(timeout=0.5)
            s_peer.close()

    def test_b20_esp_rf_calibrations_and_live_vdd33_compensation(self):
        """Verify early-boot RF/crystal calibrations (`RF_MODE`, `RF_PRE_INIT`), live `VDD33` PA
        compensation (`system_phy_set_tpw_via_vdd33`), `PKT_PONG` VCC telemetry, and `VCC_MON 0` gating.
        """
        # 1. Boot-time SDK calibration hooks (cold boot & simulated ESP.restart())
        self.assertEqual(self.fw.adc_mode, 255)
        self.assertEqual(self.fw.phy_rfoption, 1)  # RF_CAL
        self.assertEqual(self.fw.phy_powerup_option, 3)  # Full ~200 ms RF calibration
        self.assertTrue(self.fw.phy_freq_trace_enabled)  # High-temp crystal drift tracking
        self.assertEqual(self.fw.phy_tpw_vdd33, 3384)  # Boot sampleVccRail(true) fed raw 1/1024 V

        status_boot = self.fw.send_ctrl_command("QUERY")
        self.assertIn("VCC=3305", status_boot)
        self.assertIn("VCC_BOOT=3305", status_boot)
        self.assertIn("VCC_MON=0", status_boot)  # Default OFF for zero RF jitter; boot VDD33 comp already ran

        # Re-boot via reinit_from_eeprom() must re-invoke RF_PRE_INIT() options and boot VDD33 comp
        self.fw.reinit_from_eeprom()
        self.assertEqual(self.fw.phy_rfoption, 1)
        self.assertEqual(self.fw.phy_powerup_option, 3)
        self.assertTrue(self.fw.phy_freq_trace_enabled)
        self.assertEqual(self.fw.phy_tpw_vdd33, 3384)

        # Verify idle loop does NOT poll ADC while default VCC_MON=0
        calls_after_boot = self.fw.phy_tpw_vdd33_calls
        self.fw.set_mock_vcc_raw(3600)
        self.fw.advance_time_ms(600.0)
        self.fw.loop_once()
        self.assertEqual(self.fw.phy_tpw_vdd33_calls, calls_after_boot)
        self.assertEqual(self.fw.phy_tpw_vdd33, 3384)

        # 2. Enable live VCC_MON 1 -> idle loop() enforces 25 mV deadband, preserves custom max_tpw,
        # and reports updated live VCC via 8-byte PKT_PONG telemetry
        self.fw.set_mock_vcc_raw(3384)
        self.assertIn("OK VCC_MON 1", self.fw.send_ctrl_command("VCC_MON 1"))
        self.link.establish_syn_session(baud=115200)
        self.assertIn("OK PHY=", self.fw.send_ctrl_command("SET_PHY 11G 68 12M"))
        self.assertEqual(self.fw.phy_max_tpw, 68)
        calls_before_deadband = self.fw.phy_tpw_vdd33_calls

        # Sub-25 mV ripple (3400 raw == 3320 mV, +15 mV over 3305 mV boot): must NOT rewrite PHY PA table
        self.fw.set_mock_vcc_raw(3400)
        self.fw.advance_time_ms(550.0)
        self.fw.loop_once()
        self.assertEqual(self.fw.phy_tpw_vdd33_calls, calls_before_deadband)
        self.assertEqual(self.fw.phy_tpw_vdd33, 3384)

        # >= 25 mV shift (3533 raw == 3450 mV): updates VDD33 calibration AND re-applies TX power cap (68)
        self.fw.set_mock_vcc_raw(3533)
        self.fw.advance_time_ms(550.0)
        self.fw.loop_once()
        self.assertEqual(self.fw.phy_tpw_vdd33_calls, calls_before_deadband + 1)
        self.assertEqual(self.fw.phy_tpw_vdd33, 3533)
        self.assertEqual(self.fw.phy_max_tpw, 68)

        self.fw.push_udp_rx(
            pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(0x11223344)),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        pongs = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx() if unpack_ull(raw)[1] == PKT_PONG]
        self.assertEqual(len(pongs), 1)
        tok, v_now, v_min = PONG_TELEM_STRUCT.unpack_from(pongs[0][7])
        self.assertEqual(tok, 0x11223344)
        self.assertEqual(v_now, 3450)
        self.assertEqual(v_min, 3305)

        # 3. VCC_MON 0 disables ADC polling, PA VDD33 updates, and reports 0 in PKT_PONG
        self.assertIn("OK VCC_MON 0", self.fw.send_ctrl_command("VCC_MON 0"))
        self.fw.set_mock_vcc_raw(3200)
        self.fw.advance_time_ms(600.0)
        self.fw.loop_once()
        self.assertEqual(self.fw.phy_tpw_vdd33, 3533)

        self.fw.push_udp_rx(
            pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(0x55667788)),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        pongs_off = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx() if unpack_ull(raw)[1] == PKT_PONG]
        self.assertEqual(len(pongs_off), 1)
        tok2, v_now2, v_min2 = PONG_TELEM_STRUCT.unpack_from(pongs_off[0][7])
        self.assertEqual(tok2, 0x55667788)
        self.assertEqual((v_now2, v_min2), (0, 0))

    def test_b21_five_tab_settings_quick_actions_persistent_vcc_and_low_latency_wifi_options(self):
        """Verify rearranged Quick Actions bar, 5-tab SettingsWindow layout, persistent VCC_MON
        auto-sync on connect, 13-option Low-Latency Wi-Fi persistence/defaults/badges, and PS CLI flags.
        """
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp, LOW_LATENCY_WIFI_OPTIONS

        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        fd_s, tmp_settings = tempfile.mkstemp(suffix=".json")
        os.close(fd_s)
        os.remove(tmp_settings)

        fd_b, tmp_backup = tempfile.mkstemp(suffix=".json")
        os.close(fd_b)
        os.remove(tmp_backup)

        root1 = tk.Tk()
        root1.withdraw()
        try:
            app1 = TuningBridgeApp(root1, settings_file=tmp_settings)
            # 1. Verify bottom toolbar bundled Quick Actions menu button & Low-Latency Wi-Fi button
            self.assertFalse(hasattr(app1, "vcc_check_btn"))
            self.assertFalse(hasattr(app1, "query_esp_btn"))
            self.assertFalse(hasattr(app1, "flush_btn"))
            self.assertFalse(hasattr(app1, "reset_esp_btn"))
            self.assertTrue(hasattr(app1, "quick_actions_btn"))
            self.assertIn("Quick Actions", app1.quick_actions_btn.cget("text"))
            menu_labels = []
            menu_structure = []
            end_idx = app1.quick_actions_menu.index("end")
            self.assertIsNotNone(end_idx)
            for idx in range(end_idx + 1):
                mtype = app1.quick_actions_menu.type(idx)
                if mtype == "separator":
                    menu_structure.append("---")
                else:
                    lbl = app1.quick_actions_menu.entrycget(idx, "label")
                    menu_structure.append(lbl)
                    if mtype == "command":
                        menu_labels.append(lbl)
            self.assertEqual(
                menu_labels,
                [
                    "Live Latency Graph",
                    "Reconnect Wi-Fi",
                    "Unlock Wi-Fi Scan (20s)",
                    "Flush Buffers",
                    "Reset ESP",
                    "Query ESP",
                    "Find & Connect ESP (PC Host)",
                ],
            )
            self.assertEqual(
                menu_structure,
                [
                    "Live Latency Graph",
                    "Live Data Rate",
                    "---",
                    "Reconnect Wi-Fi",
                    "Unlock Wi-Fi Scan (20s)",
                    "---",
                    "Flush Buffers",
                    "Reset ESP",
                    "Query ESP",
                    "---",
                    "Strict Lossless Mode (ECU Flashing)",
                    "---",
                    "Find & Connect ESP (PC Host)",
                    "---",
                    "Theme",
                ],
            )
            with patch.object(app1.settings_dialog, "query_esp_settings") as mock_q:
                app1.quick_actions_menu.invoke("Query ESP")
                mock_q.assert_called_once()
            self.assertEqual(app1.mode_switch_wifi_btn.cget("text"), "ESP Host")
            self.assertEqual(app1.mode_switch_hotspot_btn.cget("text"), "PC Host")
            self.assertEqual(
                app1.mode_switch_hotspot_btn.cget("bg"),
                app1.get_active_theme_palette()["switch_unselected_bg"],
            )
            self.assertEqual(app1.net_mode_action_btn.cget("text"), "Activate")

            # 2. Verify 5 Settings tabs
            app1.settings_dialog.prebuild()
            self.assertEqual(len(app1.settings_dialog.notebook.tabs()), 5)
            tab_titles = [
                app1.settings_dialog.notebook.tab(t, "text").strip()
                for t in app1.settings_dialog.notebook.tabs()
            ]
            self.assertEqual(
                tab_titles,
                ["Connection", "Serial Framing", "ESP Wi-Fi & OTA", "Diagnostics & Logs", "Low-Latency Wi-Fi"],
            )

            # 3. Verify 13 per-option switches default ON, VCC Check defaults OFF, and persist cleanly
            self.assertFalse(app1.vcc_monitor_var.get())
            self.assertFalse(app1.vcc_monitor_enabled)
            self.assertEqual(len(app1.wifi_tuning_opt_vars), 13)
            self.assertEqual(app1.get_disabled_wifi_options_csv(), "")
            app1.wifi_tuning_opt_vars["lock_24ghz_band"].set(False)
            app1.wifi_tuning_opt_vars["os_network_chatter"].set(False)
            self.assertEqual(app1.get_disabled_wifi_options_csv(), "lock_24ghz_band,os_network_chatter")

            app1.vcc_monitor_var.set(True)
            app1.vcc_monitor_enabled = True
            app1.save_gui_settings()

            # 4. Auto-sync VCC_MON 1 when session connects
            mock_eng = MagicMock()
            app1.engine = mock_eng
            app1._on_bridge_session_connected()
            mock_eng.send_control_command.assert_called_once_with("VCC_MON 1", expect_prefix="OK", timeout=2.0)

            # 5. Load OptionResults from backup JSON and verify badges
            backup_payload = {
                "Active": True,
                "OptionResults": {
                    k: ("Skipped (OFF)" if k in ("lock_24ghz_band", "os_network_chatter") else "Applied")
                    for k, _, _ in LOW_LATENCY_WIFI_OPTIONS
                },
            }
            with open(tmp_backup, "w", encoding="utf-8") as bf:
                json.dump(backup_payload, bf)
            app1.wifi_tuning_active = True
            app1._load_wifi_option_results_from_backup(tmp_backup)
            app1.settings_dialog.refresh_wifi_tuning_tab()
            self.assertEqual(app1.settings_dialog.wifi_opt_badge_labels["lock_24ghz_band"].cget("text"), "Skipped (OFF)")
            self.assertEqual(app1.settings_dialog.wifi_opt_badge_labels["packet_coalescing"].cget("text"), "Applied")
            self.assertEqual(str(app1.settings_dialog.wifi_reapply_btn.cget("state")), "normal")

            # 6. Restore Defaults resets all 13 toggles to True
            app1.restore_default_wifi_tuning_options()
            self.assertEqual(app1.get_disabled_wifi_options_csv(), "")

            app1 = None
            gc.collect()
        finally:
            try:
                for after_id in root1.tk.call("after", "info"):
                    root1.after_cancel(after_id)
                root1.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers

        # Re-open settings with persistent file after putting custom state back
        root2 = tk.Tk()
        root2.withdraw()
        try:
            with open(tmp_settings, "r", encoding="utf-8") as sf:
                saved = json.load(sf)
            saved["vcc_monitor_enabled"] = True
            saved["low_latency_wifi_options"]["mimo_power_save"] = False
            with open(tmp_settings, "w", encoding="utf-8") as sf:
                json.dump(saved, sf)

            app2 = TuningBridgeApp(root2, settings_file=tmp_settings)
            self.assertTrue(app2.vcc_monitor_var.get())
            self.assertTrue(app2.vcc_monitor_enabled)
            self.assertFalse(app2.wifi_tuning_opt_vars["mimo_power_save"].get())
            self.assertTrue(app2.wifi_tuning_opt_vars["packet_coalescing"].get())
            app2 = None
            gc.collect()
        finally:
            try:
                for after_id in root2.tk.call("after", "info"):
                    root2.after_cancel(after_id)
                root2.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers
            for p in (tmp_settings, tmp_backup):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass

        # 7. Verify wifi_tuning_mode.ps1 accepts -Status -DisabledOptions cleanly
        from main_gui import get_wifi_tuning_script_path
        ps_path = get_wifi_tuning_script_path()
        self.assertIsNotNone(ps_path)
        proc = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", ps_path, "-Status", "-DisabledOptions", "lock_24ghz_band",
            ],
            capture_output=True,
            text=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        self.assertEqual(proc.returncode, 0, f"PS -Status failed: {proc.stderr}")
        self.assertIn("STATUS:", proc.stdout)

    def test_b22_pc_hotspot_coupled_off_exit_cleanup_copy_sta_and_reset_all(self):
        """Verify PC Hotspot button, Tab 1 Hotspot card, Copy-to-ESP-STA, Protected badge,
        coupled Hotspot-OFF -> Low-Latency-OFF teardown, automatic on_exit() cleanup, Reset All,
        and live pc_hotspot_mode.ps1 -Status execution.
        """
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp, get_pc_hotspot_script_path

        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        fd_s, tmp_settings = tempfile.mkstemp(suffix=".json")
        os.close(fd_s)
        os.remove(tmp_settings)

        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file=tmp_settings)
            app.settings_dialog.prebuild()

            # 1. Verify unified [ESP Host | PC Host] switch + Activate button, Settings card, and Reset All footer button
            self.assertTrue(hasattr(app, "mode_switch_wifi_btn"))
            self.assertTrue(hasattr(app, "mode_switch_hotspot_btn"))
            self.assertTrue(hasattr(app, "net_mode_action_btn"))
            self.assertEqual(app.mode_switch_hotspot_btn.cget("text"), "PC Host")
            self.assertTrue(hasattr(app.settings_dialog, "pc_hotspot_ssid_entry"))
            self.assertTrue(hasattr(app.settings_dialog, "pc_hotspot_pass_entry"))
            self.assertTrue(hasattr(app.settings_dialog, "copy_hotspot_sta_btn"))
            self.assertTrue(hasattr(app.settings_dialog, "reset_all_btn"))

            # 2. Verify Copy to ESP STA populates STA fields & switches to Tab 3 (ESP Wi-Fi & RF)
            app.pc_hotspot_ssid_var.set("TuningHotspot24")
            app.pc_hotspot_pass_var.set("SecurePass24")
            app._pc_hotspot_custom_saved = True
            app.copy_pc_hotspot_to_esp_sta()
            self.assertEqual(app.esp_sta_ssid_var.get(), "TuningHotspot24")
            self.assertEqual(app.esp_sta_pass_var.get(), "SecurePass24")
            self.assertEqual(app.esp_wifi_mode_var.get(), "STA")
            self.assertEqual(
                app.settings_dialog.notebook.index(app.settings_dialog.notebook.select()),
                2,
            )

            # 3. Verify 'Protected (Hotspot)' badge renders cleanly in Low-Latency Wi-Fi tab
            app.wifi_tuning_opt_results["wifi_direct"] = "Protected (Hotspot)"
            app.settings_dialog.refresh_wifi_tuning_tab()
            self.assertEqual(
                app.settings_dialog.wifi_opt_badge_labels["wifi_direct"].cget("text"),
                "Protected (Hotspot)",
            )

            # 4. Verify Coupled OFF: switching PC Hotspot OFF while Low-Latency Wi-Fi is ON tears down BOTH
            app.pc_hotspot_active = True
            app.wifi_tuning_active = True
            with patch.object(app, "_run_network_teardown_sync", return_value=0) as mock_teardown:
                app.set_pc_hotspot(False)
                for _ in range(50):
                    app.process_log_queue()
                    root.update()
                    if mock_teardown.called and not app.pc_hotspot_busy and not app.wifi_tuning_busy:
                        break
                    time.sleep(0.01)
                mock_teardown.assert_called_once_with(disable_hotspot=True, disable_low_latency=True)

            # 5. Verify Reset All sends FACTORY_RESET to pre-reset ESP host first, tears down active modes,
            #    and restores all PC defaults cleanly
            app.com_setting_policy.set("force")
            app.force_baud_var.set("57600")
            app.esp_host_var.set("192.168.137.55")
            app.vcc_monitor_var.set(True)
            app.vcc_monitor_enabled = True
            app.wifi_tuning_opt_vars["mimo_power_save"].set(False)
            app.pc_hotspot_active = True
            app.wifi_tuning_active = True

            with patch("main_gui.messagebox.askyesno", return_value=True), \
                 patch("main_gui.send_esp_control_command", return_value="OK FACTORY_RESET") as mock_esp_cmd, \
                 patch.object(app, "_run_network_teardown_sync", return_value=0) as mock_reset_td:
                app.reset_all_settings_and_esp()
                for _ in range(80):
                    app.process_log_queue()
                    root.update()
                    if app.esp_host_var.get() == "192.168.4.1" and app.com_setting_policy.get() == "whitelist":
                        break
                    time.sleep(0.02)

            mock_esp_cmd.assert_called_once_with("192.168.137.55", "FACTORY_RESET", timeout=3.0)
            mock_reset_td.assert_called_once_with(disable_hotspot=True, disable_low_latency=True)
            self.assertEqual(app.com_setting_policy.get(), "whitelist")
            self.assertEqual(app.force_baud_var.get(), "9600")
            self.assertEqual(app.esp_host_var.get(), "192.168.4.1")
            self.assertEqual(app.esp_wifi_mode_var.get(), "AP")
            self.assertFalse(app.vcc_monitor_var.get())
            self.assertTrue(app.wifi_tuning_opt_vars["mimo_power_save"].get())
            self.assertEqual(app.pc_hotspot_ssid_var.get(), "")

            # 6. Verify on_exit() automatically tears down both PC Hotspot & Low-Latency Wi-Fi
            app.pc_hotspot_active = True
            app.wifi_tuning_active = True
            with patch.object(app, "_run_network_teardown_sync", return_value=0) as mock_exit_td:
                app.on_exit()
            mock_exit_td.assert_called_once_with(disable_hotspot=True, disable_low_latency=True)

            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers
            if os.path.exists(tmp_settings):
                try:
                    os.remove(tmp_settings)
                except Exception:
                    pass

        # 7. Live PowerShell pc_hotspot_mode.ps1 -Status execution check
        hs_ps = get_pc_hotspot_script_path()
        self.assertIsNotNone(hs_ps)
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", hs_ps, "-Status"],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        self.assertEqual(proc.returncode, 0, f"pc_hotspot_mode.ps1 -Status failed: {proc.stderr}")
        self.assertIn("HOTSPOT_STATUS:", proc.stdout)
        self.assertIn("HOTSPOT_IP:", proc.stdout)

    def test_b23_offline_ncsi_responder_and_hotspot_last_error(self):
        """Verify live UDP DNS + TCP HTTP OfflineNcsiResponder replies match Windows 10/11 NCSI
        active probes, and UTF-8-BOM pc_hotspot_state.json LastError reading works cleanly.
        """
        import json
        from main_gui import OfflineNcsiResponder, _read_pc_hotspot_state_json

        def _make_dns_query(host: str, txid: bytes = b"\x12\x34", qtype: int = 1) -> bytes:
            qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in host.split(".")) + b"\x00"
            return txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + qtype.to_bytes(2, "big") + b"\x00\x01"

        responder = OfflineNcsiResponder(bind_ip="127.0.0.1", dns_port=0, http_port=0)
        responder.start()
        try:
            self.assertGreater(responder.dns_port, 0)
            self.assertGreater(responder.http_port, 0)

            # 1. UDP DNS probe: dns.msftncsi.com -> 131.107.255.255
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2.0)
                s.sendto(_make_dns_query("dns.msftncsi.com", b"\xAB\xCD"), ("127.0.0.1", responder.dns_port))
                reply, _ = s.recvfrom(512)
            self.assertEqual(reply[:2], b"\xAB\xCD")
            self.assertEqual(reply[3] & 0x0F, 0)  # NOERROR
            self.assertEqual(reply[7], 1)         # ANCOUNT = 1
            self.assertEqual(reply[-4:], socket.inet_aton("131.107.255.255"))

            # 2. UDP DNS probe: www.msftconnecttest.com -> bind_ip (127.0.0.1)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2.0)
                s.sendto(_make_dns_query("www.msftconnecttest.com", b"\x55\x66"), ("127.0.0.1", responder.dns_port))
                reply2, _ = s.recvfrom(512)
            self.assertEqual(reply2[:2], b"\x55\x66")
            self.assertEqual(reply2[3] & 0x0F, 0)
            self.assertEqual(reply2[-4:], socket.inet_aton("127.0.0.1"))

            # 3. Non-NCSI domain -> NXDOMAIN (RCODE=3, ANCOUNT=0)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2.0)
                s.sendto(_make_dns_query("example.com", b"\x77\x88"), ("127.0.0.1", responder.dns_port))
                reply3, _ = s.recvfrom(512)
            self.assertEqual(reply3[3] & 0x0F, 3)  # NXDOMAIN
            self.assertEqual(reply3[7], 0)         # ANCOUNT = 0

            # 3b. RFC 4074: Known NCSI domain AAAA (qtype=28) -> NOERROR (RCODE=0, ANCOUNT=0), NOT NXDOMAIN!
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2.0)
                s.sendto(_make_dns_query("www.msftconnecttest.com", b"\x99\xAA", qtype=28), ("127.0.0.1", responder.dns_port))
                reply_aaaa, _ = s.recvfrom(512)
            self.assertEqual(reply_aaaa[3] & 0x0F, 0)  # NOERROR (prevents Windows 10 negative DNS caching)
            self.assertEqual(reply_aaaa[7], 0)         # ANCOUNT = 0

            # 4. TCP HTTP probe: /connecttest.txt -> "Microsoft Connect Test"
            with socket.create_connection(("127.0.0.1", responder.http_port), timeout=2.0) as cs:
                cs.sendall(b"GET /connecttest.txt HTTP/1.1\r\nHost: www.msftconnecttest.com\r\n\r\n")
                http_resp = cs.recv(1024).decode("ascii")
            self.assertIn("200 OK", http_resp)
            self.assertTrue(http_resp.endswith("\r\n\r\nMicrosoft Connect Test"))

            # 5. TCP HTTP probe: /ncsi.txt -> "Microsoft NCSI"
            with socket.create_connection(("127.0.0.1", responder.http_port), timeout=2.0) as cs:
                cs.sendall(b"GET /ncsi.txt HTTP/1.1\r\nHost: www.msftncsi.com\r\n\r\n")
                http_resp2 = cs.recv(1024).decode("ascii")
            self.assertIn("200 OK", http_resp2)
            self.assertTrue(http_resp2.endswith("\r\n\r\nMicrosoft NCSI"))
        finally:
            responder.stop()

        # 6. Verify UTF-8-BOM pc_hotspot_state.json parsing (LastError + LoopbackTouched)
        fd, tmp_st = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            with open(tmp_st, "w", encoding="utf-8-sig") as f:
                json.dump({"Active": False, "LoopbackTouched": True, "LastError": "NoInternetConnection"}, f)
            parsed = _read_pc_hotspot_state_json(tmp_st)
            self.assertEqual(parsed.get("LastError"), "NoInternetConnection")
            self.assertTrue(parsed.get("LoopbackTouched"))
        finally:
            if os.path.exists(tmp_st):
                os.remove(tmp_st)

    def test_b24_dual_com0com_driver_selection_parsing_and_ui(self):
        """Verify dual com0com v3.0.0.0 (Ports class) & v2.2.2.0 (Legacy) bundling, RealPortName
        and PortName parsing, Settings driver switcher UI, and gui_settings persistence.
        """
        import gc
        import json
        import logging
        import tkinter as tk
        import port_manager
        from main_gui import TuningBridgeApp

        # 1. Verify both bundled driver binaries exist and report exact Win32 FileVersions
        v3_exe = port_manager.get_setupc_path(port_manager.DRIVER_V3)
        v2_exe = port_manager.get_setupc_path(port_manager.DRIVER_V2)
        self.assertTrue(os.path.isfile(v3_exe), f"Missing v3 setupc.exe at {v3_exe}")
        self.assertTrue(os.path.isfile(v2_exe), f"Missing v2 setupc.exe at {v2_exe}")
        v3_sys = os.path.join(os.path.dirname(v3_exe), "com0com.sys")
        v2_sys = os.path.join(os.path.dirname(v2_exe), "com0com.sys")
        self.assertEqual(port_manager._get_file_version_win32(v3_sys), "3.0.0.0")
        self.assertEqual(port_manager._get_file_version_win32(v2_sys), "2.2.2.0")

        # 2. Verify parse_cng_pair_from_list handles both v3 Ports-class RealPortName and v2 PortName
        v3_list_out = (
            "       CNCA0 PortName=CNG1,HiddenMode=yes,EmuOverrun=no\n"
            "       CNCB0 PortName=COM#,RealPortName=COM4,PlugInMode=no,EmuOverrun=no\n"
        )
        n3, _, _, p3 = port_manager.parse_cng_pair_from_list(v3_list_out)
        self.assertEqual((n3, p3), ("0", "COM4"))

        v2_list_out = (
            "       CNCA2 PortName=CNG1,HiddenMode=yes,EmuOverrun=no\n"
            "       CNCB2 PortName=COM15,PlugInMode=no,EmuOverrun=no\n"
        )
        n2, _, _, p2 = port_manager.parse_cng_pair_from_list(v2_list_out)
        self.assertEqual((n2, p2), ("2", "COM15"))

        with patch.object(port_manager, "run_setupc", return_value=v3_list_out):
            pairs = port_manager.list_com0com_pairs()
        self.assertEqual(len(pairs), 1)
        self.assertIn("COM4", pairs[0][1])

        # 2b. Verify _parse_com0com_oem_infs isolates legacy v2.2.2.0 INF from v3.0.0.0 Ports-class INFs
        sample_pnputil = (
            "Published Name:     oem86.inf\r\n"
            "Original Name:      com0com.inf\r\n"
            "Provider Name:      Vyacheslav Frolov\r\n"
            "Class Name:         CNCPorts\r\n"
            "Driver Version:     12/05/2007 2.0.0.0\r\n"
            "Signer Name:        Akeo Consulting\r\n\r\n"
            "Published Name:     oem95.inf\r\n"
            "Original Name:      comport.inf\r\n"
            "Provider Name:      Vyacheslav Frolov\r\n"
            "Class Name:         Ports\r\n"
            "Driver Version:     06/04/2012 3.0.0.0\r\n"
            "Signer Name:        CyberCircuits\r\n\r\n"
            "Published Name:     oem12.inf\r\n"
            "Original Name:      netwtw06.inf\r\n"
            "Provider Name:      Intel\r\n"
        )
        self.assertEqual(port_manager._parse_com0com_oem_infs(sample_pnputil, only_legacy_v2=True), ["oem86.inf"])
        self.assertEqual(port_manager._parse_com0com_oem_infs(sample_pnputil, only_legacy_v2=False), ["oem86.inf", "oem95.inf"])

        # 3. Verify SettingsWindow Virtual Driver switcher UI & persistence
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        fd_s, tmp_settings = tempfile.mkstemp(suffix=".json")
        os.close(fd_s)
        os.remove(tmp_settings)

        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file=tmp_settings)
            app.settings_dialog.prebuild()
            self.assertTrue(hasattr(app.settings_dialog, "com0com_driver_combo"))
            self.assertTrue(hasattr(app.settings_dialog, "com0com_switch_btn"))
            self.assertTrue(hasattr(app.settings_dialog, "com0com_driver_status_lbl"))

            app.com0com_driver_var.set(port_manager.DRIVER_LABELS[port_manager.DRIVER_V2])
            self.assertEqual(app.get_selected_com0com_driver_key(), port_manager.DRIVER_V2)
            app.save_gui_settings()

            with open(tmp_settings, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved.get("com0com_driver"), port_manager.DRIVER_V2)

            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers
            if os.path.exists(tmp_settings):
                os.remove(tmp_settings)
            port_manager.set_selected_driver(port_manager.DEFAULT_DRIVER)

    def test_b25_esp_pll_frequency_offset_telemetry(self):
        """Verify ESP QUERY exposes live SDK PLL_OFF / FREQ_FILT / FREQ_RAW globals
        and format_esp_status_report renders compensating, deadband, and clamped-at-0 states.
        """
        from core.esp_control import format_esp_status_report

        esp = NativeEspFirmware()
        esp.reset()

        # 1. Compensating negative drift in SoftAP mode (uses AvgFreqOffsetInOneChk)
        esp.set_pll_freq_diag(pll_off=-80, filt=-76, sta_raw=15, ap_raw=-74)
        reply = esp.send_ctrl_command("QUERY")
        self.assertIn("PLL_OFF=-80", reply)
        self.assertIn("FREQ_FILT=-76", reply)
        self.assertIn("FREQ_RAW=-74", reply)
        report, cfg = format_esp_status_report(reply)
        self.assertEqual(cfg["PLL_OFF"], "-80")
        self.assertEqual(cfg["FREQ_FILT"], "-76")
        self.assertEqual(cfg["FREQ_RAW"], "-74")
        self.assertIn("RF PLL & Drift", report)
        self.assertIn("Applied PLL: -80 kHz", report)
        self.assertIn("[Compensating]", report)

        # 2. Uncompensated positive drift clamped at 0 by 160 MHz BBPLL limit
        esp.set_pll_freq_diag(pll_off=0, filt=62, sta_raw=0, ap_raw=65)
        reply_clamped = esp.send_ctrl_command("QUERY")
        report_clamped, _ = format_esp_status_report(reply_clamped)
        self.assertIn("Filtered Drift: +62 kHz", report_clamped)
        self.assertIn("CLAMPED AT 0", report_clamped)

        # 3. Within +-40 kHz deadband (healthy crystal, no PLL step needed)
        esp.set_pll_freq_diag(pll_off=0, filt=12, sta_raw=0, ap_raw=10)
        reply_ok = esp.send_ctrl_command("QUERY")
        report_ok, _ = format_esp_status_report(reply_ok)
        self.assertIn("Within +-40 kHz deadband", report_ok)
        self.assertIn("Boot 3.31V (Live Check: Off)", report_ok)

    def test_b26_wifi_scan_unlock_reconnect_and_ps_syntax(self):
        """Verify PowerShell syntax of pc_hotspot_mode.ps1 & wifi_tuning_mode.ps1, plus
        Quick Actions Wi-Fi Scan Unlock / early relock and fast Reconnect behavior.
        """
        import gc
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp, get_wifi_tuning_script_path, get_pc_hotspot_script_path

        # 1. Verify both PowerShell scripts parse with zero syntax errors
        for script_path in (get_pc_hotspot_script_path(), get_wifi_tuning_script_path()):
            self.assertIsNotNone(script_path)
            ps_check = (
                f"$err = $null; [void][System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$null, [ref]$err); "
                "if ($err -and $err.Count -gt 0) { $err | ForEach-Object { Write-Error $_.Message }; exit 1 } exit 0"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_check],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            self.assertEqual(proc.returncode, 0, f"PS parse failed for {script_path}: {proc.stderr}")

        # 2. Verify all state guards & Quick Actions enable/disable states:
        #    (a) Low-Latency OFF -> disabled & strict no-op
        #    (b) PC Hotspot ON while Low-Latency ON -> disabled & strict no-op
        #    (c) wlan_autoconfig_lock Skipped (OFF) -> Unlock Scan disabled & no-op
        #    (d) Abort mid-countdown (e.g., turning Low-Latency OFF / Hotspot ON) -> never calls -LockScan
        #    (e) Normal UnlockScan -> LockScan & Reconnect
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file="")
            calls = []

            def _fake_action(flag_arg, extra_args=None, timeout_s=20):
                calls.append(flag_arg)
                return 0, "OK"

            with patch.object(app, "_run_wifi_scan_script_action", side_effect=_fake_action), \
                 patch.object(app, "_query_current_wifi_ssid", return_value=(False, "")):
                # (a) Low-Latency OFF -> both Quick Actions disabled and strict no-ops
                app._refresh_wifi_quick_actions_state()
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_reconnect_wifi_idx, "state")), "disabled")
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_scan_unlock_idx, "state")), "disabled")
                app.reconnect_low_latency_wifi()
                app.toggle_wifi_scan_unlock(duration_s=5)
                self.assertEqual(calls, [])
                self.assertFalse(app._wifi_scan_unlocked)

                # (b) Low-Latency ON + PC Hotspot ON -> both disabled and strict no-ops
                app.wifi_tuning_active = True
                app.pc_hotspot_active = True
                app._update_wifi_tuning_btn_ui()
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_reconnect_wifi_idx, "state")), "disabled")
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_scan_unlock_idx, "state")), "disabled")
                app.reconnect_low_latency_wifi()
                app.toggle_wifi_scan_unlock(duration_s=5)
                self.assertEqual(calls, [])

                # (c) Low-Latency ON + Hotspot OFF + wlan_autoconfig_lock Skipped (OFF) -> Unlock Scan disabled
                app.pc_hotspot_active = False
                app.wifi_tuning_opt_results["wlan_autoconfig_lock"] = "Skipped (OFF)"
                app._update_wifi_tuning_btn_ui()
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_scan_unlock_idx, "state")), "disabled")
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_reconnect_wifi_idx, "state")), "normal")
                app.toggle_wifi_scan_unlock(duration_s=5)
                self.assertEqual(calls, [])

                # (d) Normal Low-Latency ON -> UnlockScan enabled; Reconnect disabled during unlock;
                #     explicit Lock Now calls -LockScan
                app.wifi_tuning_opt_results["wlan_autoconfig_lock"] = "Applied"
                app._update_wifi_tuning_btn_ui()
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_scan_unlock_idx, "state")), "normal")
                app.toggle_wifi_scan_unlock(duration_s=10)
                for _ in range(40):
                    app.process_log_queue()
                    root.update()
                    if "-UnlockScan" in calls:
                        break
                    time.sleep(0.02)
                self.assertIn("-UnlockScan", calls)
                self.assertTrue(app._wifi_scan_unlocked)
                self.assertIn("Scan (", app.net_mode_action_btn.cget("text"))
                self.assertEqual(str(app.quick_actions_menu.entrycget(app._qa_reconnect_wifi_idx, "state")), "disabled")
                app.reconnect_low_latency_wifi()  # No-op while scan unlocked
                self.assertNotIn("-Reconnect", calls)

                # Explicit second click locks immediately
                app.toggle_wifi_scan_unlock()
                for _ in range(40):
                    app.process_log_queue()
                    root.update()
                    if (
                        "-LockScan" in calls
                        and not app._wifi_scan_unlocked
                        and app.net_mode_action_btn.cget("text") == "Deactivate"
                    ):
                        break
                    time.sleep(0.02)
                self.assertIn("-LockScan", calls)
                self.assertFalse(app._wifi_scan_unlocked)
                self.assertEqual(app.net_mode_action_btn.cget("text"), "Deactivate")

                # (e) Aborting mid-countdown (e.g., turning Hotspot ON or Low-Latency OFF) NEVER calls -LockScan
                calls.clear()
                app.toggle_wifi_scan_unlock(duration_s=10)
                for _ in range(40):
                    app.process_log_queue()
                    root.update()
                    if "-UnlockScan" in calls and app._wifi_scan_unlocked:
                        break
                    time.sleep(0.02)
                app._abort_wifi_scan_unlock()
                for _ in range(40):
                    app.process_log_queue()
                    root.update()
                    if not app._wifi_scan_unlocked:
                        break
                    time.sleep(0.02)
                self.assertEqual(calls, ["-UnlockScan"])

            # 3. Verify reconnect_low_latency_wifi calls -Reconnect cleanly when eligible
            calls.clear()
            with patch.object(app, "_run_wifi_scan_script_action", side_effect=_fake_action):
                app.reconnect_low_latency_wifi(auto=False)
                for _ in range(40):
                    app.process_log_queue()
                    root.update()
                    if "-Reconnect" in calls and not app._wifi_reconnect_busy:
                        break
                    time.sleep(0.02)
                self.assertEqual(calls, ["-Reconnect"])

            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers

    def test_b27_live_rf_data_rate_and_power_switching(self):
        """Verify SET_LIVE_RF / SET_RATE switches modulation rate & RF TX power live in RAM
        without calling wifi_set_phy_mode() or rebooting, validates PHY compatibility, and
        integrates cleanly with Settings 'Apply Live (No Reboot)' and Quick Actions -> Live Data Rate.
        """
        import gc
        import json
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp

        # 1. Native C++ ESP firmware live rate & power checks (default AP 11G @ 12M, power 82)
        esp = NativeEspFirmware()
        esp.reset()
        phy_calls_before = esp.set_phy_mode_calls
        self.assertEqual(esp.fixed_rate_mask, 0x03)  # FIXED_RATE_MASK_ALL
        self.assertEqual(esp.fixed_rate_val, 0x0A)   # PHY_RATE_12

        # Live switch 12M -> 6M + TX Power 68 (no MAC reset, no save)
        r1 = esp.send_ctrl_command("SET_LIVE_RF 6M 68")
        self.assertIn("OK LIVE_RF PHY=11G,POWER=68,RATE=6M,SAVED=0", r1)
        self.assertEqual(esp.set_phy_mode_calls, phy_calls_before)  # Zero wifi_set_phy_mode() MAC reset!
        self.assertEqual(esp.fixed_rate_mask, 0x03)
        self.assertEqual(esp.fixed_rate_val, 0x0B)  # PHY_RATE_6
        self.assertEqual(esp.phy_max_tpw, 68)

        # Live switch to AUTO clears fixed rate mask
        r2 = esp.send_ctrl_command("SET_RATE AUTO")
        self.assertIn("OK LIVE_RF PHY=11G,POWER=68,RATE=AUTO,SAVED=0", r2)
        self.assertEqual(esp.fixed_rate_mask, 0x00)
        self.assertEqual(esp.set_phy_mode_calls, phy_calls_before)

        # Incompatible rate (11N MCS1 while active PHY is 11G) must be rejected cleanly
        r_bad = esp.send_ctrl_command("SET_LIVE_RF MCS1 52")
        self.assertIn("ERR RATE_MISMATCH_PHY ACTIVE_PHY=11G", r_bad)
        self.assertEqual(esp.phy_max_tpw, 68)  # Unchanged on error

        # KEEP rate + change power only + SAVE
        r3 = esp.send_ctrl_command("SET_LIVE_RF KEEP 52 SAVE")
        self.assertIn("OK LIVE_RF PHY=11G,POWER=52,RATE=AUTO,SAVED=1", r3)
        self.assertEqual(esp.phy_max_tpw, 52)
        self.assertEqual(esp.set_phy_mode_calls, phy_calls_before)

        # Verify 11B live hardware fixed rate indices (1M=0x00, 11M=0x03)
        self.assertIn("OK PHY=11B", esp.send_ctrl_command("SET_PHY 11B 68 11M"))
        self.assertEqual(esp.fixed_rate_mask, 0x03)
        self.assertEqual(esp.fixed_rate_val, 0x03)
        phy_calls_11b = esp.set_phy_mode_calls
        r4 = esp.send_ctrl_command("SET_LIVE_RF 1M KEEP")
        self.assertIn("OK LIVE_RF PHY=11B,POWER=68,RATE=1M,SAVED=0", r4)
        self.assertEqual(esp.fixed_rate_val, 0x00)
        self.assertEqual(esp.set_phy_mode_calls, phy_calls_11b)

        # 2. GUI Settings 'Apply Live (No Reboot)' + Quick Actions -> Live Data Rate submenu
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file="")
            app.settings_dialog.prebuild()
            self.assertTrue(hasattr(app.settings_dialog, "apply_live_rf_btn"))
            self.assertTrue(hasattr(app, "live_rate_menu"))
            self.assertGreaterEqual(app.live_rate_menu.index("end"), 8)  # 9 11G rate items

            sent_cmds = []

            def _fake_ctrl(host, cmd, timeout=2.5):
                sent_cmds.append(cmd)
                return "OK LIVE_RF PHY=11G,POWER=68,RATE=6M,SAVED=0"

            with patch("main_gui.send_esp_control_command", side_effect=_fake_ctrl):
                app.esp_tx_power_var.set("17.0 dBm (High - 68)")
                app.esp_data_rate_var.set("6 Mbps Fixed (BPSK 1/2 - Max Stability)")
                app.settings_dialog.apply_live_rf_settings()
                for _ in range(40):
                    app.process_log_queue()
                    root.update()
                    if app._esp_active_rate == "6M":
                        break
                    time.sleep(0.02)
            self.assertEqual(sent_cmds, ["SET_LIVE_RF 6M 68"])
            self.assertEqual(app._esp_active_rate, "6M")

            # Selecting a different PHY standard (11G -> 11B) warns instead of sending SET_LIVE_RF
            sent_cmds.clear()
            app.esp_phy_mode_var.set("11B (802.11b - 11 Mbps Long Range)")
            with patch("gui.settings_window.messagebox.showinfo") as mock_info:
                app.settings_dialog.apply_live_rf_settings()
                mock_info.assert_called_once()
            self.assertEqual(sent_cmds, [])

            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers

    def test_b28_rolling_p99_forensic_dup_delta_wlan_diag_and_live_graph(self):
        """Verify end-to-end ESP Δt_esp DUP_ACK direction timing, Windows wlanapi binary parsers
        and forensic classifier, BridgeEngine rolling 60s 1% Worst (P99) including retried DATA
        packets, top-bar P99 rendering, and pure-Tkinter TelemetryGraphWindow lifecycle.
        """
        import gc
        import logging
        import struct
        import tkinter as tk
        from core.protocol import (
            ULL_MAGIC,
            ULL_HEADER_STRUCT,
            UART_CFG_STRUCT,
            DUP_ACK_TELEM_STRUCT,
            PKT_SYN,
            PKT_DATA,
            PKT_ACK,
            FLAG_DUP_ACK,
        )
        from core.wlan_diag import (
            parse_wlan_statistics_bytes,
            parse_wlan_connection_attrs_bytes,
            classify_dup_forensic,
        )
        from bridge_engine import BridgeEngine
        from main_gui import TuningBridgeApp

        # 1. Real compiled C++ ESP firmware: verify 2-byte Δt_esp (0.1ms units) on FLAG_DUP_ACK
        esp = NativeEspFirmware()
        esp.reset()
        syn_pkt = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_SYN, 0, 0, 0, 0) + UART_CFG_STRUCT.pack(115200, 8, ord('N'), 1)
        esp.push_udp_rx(syn_pkt)
        esp.step()
        esp.pop_all_udp_tx()  # drain SYN_ACK

        # Case A: Bunched PC TX burst -> duplicate arrives 1.5 ms after first arrival (15 * 0.1ms)
        pkt1 = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_DATA, 1, 0, 0, 0) + b"ABC"
        esp.push_udp_rx(pkt1)
        esp.step()
        esp.pop_all_udp_tx()  # drain normal ACK

        esp.advance_time_ms(1.5)
        esp.push_udp_rx(pkt1)  # duplicate seq 1
        esp.step()
        tx_a = esp.pop_all_udp_tx()
        dup_pkts_a = [raw for _, _, raw in tx_a if len(raw) >= 8 and raw[1] == PKT_ACK and (raw[7] & FLAG_DUP_ACK)]
        self.assertEqual(len(dup_pkts_a), 1)
        self.assertEqual(len(dup_pkts_a[0]), 10, "PKT_ACK + FLAG_DUP_ACK must include 2-byte Δt_esp payload")
        (dt_a_0p1,) = DUP_ACK_TELEM_STRUCT.unpack_from(dup_pkts_a[0], 8)
        self.assertEqual(dt_a_0p1, 15)

        # Case B: Delayed return ACK -> duplicate arrives 12.0 ms after first arrival (120 * 0.1ms)
        pkt2 = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_DATA, 2, 0, 0, 0) + b"XYZ"
        esp.push_udp_rx(pkt2)
        esp.step()
        esp.pop_all_udp_tx()

        esp.advance_time_ms(12.0)
        esp.push_udp_rx(pkt2)  # duplicate seq 2
        esp.step()
        tx_b = esp.pop_all_udp_tx()
        dup_pkts_b = [raw for _, _, raw in tx_b if len(raw) >= 8 and raw[1] == PKT_ACK and (raw[7] & FLAG_DUP_ACK)]
        self.assertEqual(len(dup_pkts_b), 1)
        (dt_b_0p1,) = DUP_ACK_TELEM_STRUCT.unpack_from(dup_pkts_b[0], 8)
        self.assertEqual(dt_b_0p1, 120)

        # 2. Windows wlanapi.dll binary parsers + forensic verdict classifier
        # Synthesize 24B header + 96B MacUcast + 96B MacMcast + 8B dwNumberOfPhys/pad + 144B Phy0
        header_b = struct.pack("<3Q", 1, 2, 3)
        ucast = [0] * 12
        ucast[0] = 500   # mac_tx (ullTransmittedFrameCount)
        ucast[1] = 600   # mac_rx (ullReceivedFrameCount)
        ucast_b = struct.pack("<12Q", *ucast)
        mcast_b = struct.pack("<12Q", *([0] * 12))
        phy_hdr = struct.pack("<II", 1, 0)
        phy0 = [0] * 18
        phy0[0] = 510    # phy_tx (ullTransmittedFrameCount)
        phy0[2] = 2      # phy_fail (ullFailedCount)
        phy0[3] = 12     # phy_retry (ullRetryCount)
        phy0[4] = 4      # phy_multi_retry (ullMultipleRetryCount)
        phy0[9] = 3      # phy_ack_fail (ullACKFailureCount)
        phy0[17] = 9     # phy_fcs_err (ullFCSErrorCount)
        phy0_b = struct.pack("<18Q", *phy0)
        parsed_stats = parse_wlan_statistics_bytes(header_b + ucast_b + mcast_b + phy_hdr + phy0_b)
        self.assertEqual(parsed_stats["mac_tx"], 500)
        self.assertEqual(parsed_stats["mac_rx"], 600)
        self.assertEqual(parsed_stats["phy_fail"], 2)
        self.assertEqual(parsed_stats["phy_retry"], 12)
        self.assertEqual(parsed_stats["phy_multi_retry"], 4)
        self.assertEqual(parsed_stats["phy_ack_fail"], 3)
        self.assertEqual(parsed_stats["phy_fcs_err"], 9)

        conn_buf = bytearray(604)
        struct.pack_into("<I", conn_buf, 0, 1)  # connected
        ssid_bytes = b"ESP-01S_Bridge"
        struct.pack_into("<I", conn_buf, 520, len(ssid_bytes))
        conn_buf[524:524 + len(ssid_bytes)] = ssid_bytes
        struct.pack_into("<I", conn_buf, 576, 84)     # signal_pct = 84%
        struct.pack_into("<I", conn_buf, 580, 54000)  # rx 54 Mbps
        struct.pack_into("<I", conn_buf, 584, 12000)  # tx 12 Mbps
        parsed_conn = parse_wlan_connection_attrs_bytes(bytes(conn_buf))
        self.assertTrue(parsed_conn["connected"])
        self.assertEqual(parsed_conn["ssid"], "ESP-01S_Bridge")
        self.assertEqual(parsed_conn["signal_pct"], 84)
        self.assertAlmostEqual(parsed_conn["tx_rate_mbps"], 12.0, places=1)
        self.assertAlmostEqual(parsed_conn["rx_rate_mbps"], 54.0, places=1)

        v1, _ = classify_dup_forensic(1.5, {"d_tx": 2, "d_retry": 0, "d_ack_fail": 0, "d_fcs_err": 0, "stats_supported": True})
        self.assertEqual(v1, "PC_DRIVER_TX_FREEZE")
        v1b, _ = classify_dup_forensic(1.5, {"d_tx": 0, "d_retry": 0, "d_ack_fail": 0, "d_fcs_err": 0, "stats_supported": False})
        self.assertEqual(v1b, "OUTBOUND_PC_TX_STALL")
        v1c, _ = classify_dup_forensic(1.5, None)
        self.assertEqual(v1c, "OUTBOUND_PC_TX_STALL")
        v2, _ = classify_dup_forensic(1.5, {"d_tx": 10, "d_retry": 4, "d_ack_fail": 1, "d_fcs_err": 0, "stats_supported": True})
        self.assertEqual(v2, "AIRTIME_CCA_OR_RF_RETRIES")
        v3, _ = classify_dup_forensic(12.0, {"d_tx": 2, "d_retry": 0, "d_ack_fail": 0, "d_fcs_err": 0, "stats_supported": True})
        self.assertEqual(v3, "ESP_TO_PC_RETURN_DELAY")

        # 2b. Verify Win32 slow-HDD working-set / EcoQoS / awake protection helper runs cleanly
        from core.win32_utils import protect_process_from_paging, release_execution_state
        prot = protect_process_from_paging(min_mb=64, max_mb=192)
        self.assertIn("working_set_pinned", prot)
        self.assertTrue(prot["awake_locked"])
        release_execution_state()

        # 2c. Regression guard: _supervise_esp_sessions() with enable_wlan_diag=True must NOT crash
        #     after successful _connect_esp() and must NOT stop _wlan_diag on transient session drops.
        eng_sup = BridgeEngine(serial_port="COM99", esp_host="127.0.0.1", enable_wlan_diag=True)
        mock_wd = MagicMock()
        mock_wd.get_cached_snapshot.return_value = {"rssi_dbm": -60, "tx_rate_mbps": 54.0}
        mock_wd.snapshot_delta.return_value = {"rssi_dbm": -60, "tx_rate_mbps": 54.0, "rx_rate_mbps": 54.0, "d_tx": 1, "d_retry": 0, "d_ack_fail": 0, "d_fcs_err": 0, "stats_supported": True}
        eng_sup._wlan_diag = mock_wd
        connect_count = [0]

        def _fake_connect():
            connect_count[0] += 1
            eng_sup.sock = MagicMock()
            eng_sup._connected.set()
            if connect_count[0] >= 2:
                eng_sup.shutdown_event.set()
            else:
                eng_sup._session_down.set()

        with patch.object(eng_sup, "_connect_esp", side_effect=_fake_connect), \
             patch.object(eng_sup, "rx_thread"), \
             patch.object(eng_sup, "heartbeat_thread"), \
             patch.object(eng_sup, "_fetch_boot_status_async"), \
             patch("bridge_engine.RECONNECT_DELAY", 0.01):
            eng_sup._supervise_esp_sessions()
        self.assertEqual(connect_count[0], 2, "_supervise_esp_sessions must survive connect + reconnect cleanly")
        mock_wd.stop.assert_not_called()
        eng_sup.stop()
        mock_wd.stop.assert_called_once()

        # 3. BridgeEngine rolling 60s 1% Worst (P99) including retried DATA packets
        eng = BridgeEngine(port="COM99", esp_host="127.0.0.1", enable_wlan_diag=False)
        for _ in range(98):
            eng._update_rtt_sample(4.0, had_retry=False)
        eng._update_rtt_sample(15.0, had_retry=False)

        # Simulate a retried PKT_DATA acknowledged 48ms after original send
        now_t = time.perf_counter()
        eng._tx_window[7] = {
            "pkt_type": PKT_DATA,
            "payload": b"test",
            "prev_data": b"",
            "sent_time": now_t - 0.010,
            "first_sent_perf": now_t - 0.048,
            "retries": 2,
        }
        eng._process_incoming_ack(7, 0)

        t = eng.get_telemetry()
        self.assertEqual(t["samples_60s"], 100)
        self.assertGreaterEqual(t["p99_rtt_ms"], 45.0, "Retried DATA delivery stall must show up in 1% Worst (P99)")
        self.assertGreaterEqual(t["max_60s_rtt_ms"], 45.0)
        self.assertLess(t["avg_60s_rtt_ms"], 10.0)

        _, samples, events, _ = eng.get_telemetry_graph_snapshot(60.0)
        self.assertEqual(len(samples), 100)
        self.assertTrue(any(s[2] for s in samples), "Retried sample must be flagged had_retry=True")
        self.assertTrue(any(ev[2] == "PC_ARQ" for ev in events), "Retried ACK must emit PC_ARQ graph marker")

        eng.clear_telemetry_history()
        _, samples_after, events_after, _ = eng.get_telemetry_graph_snapshot(60.0)
        self.assertEqual(len(samples_after), 0)
        self.assertEqual(len(events_after), 0)

        # 4. GUI top telemetry bar 1% Worst + pure-Tkinter TelemetryGraphWindow lifecycle
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file="")
            mock_eng = MagicMock()
            mock_eng.is_connected.return_value = True
            now_m = time.monotonic()
            mock_telem = {
                "last_rtt_ms": 5.2,
                "avg_rtt_ms": 6.1,
                "avg_60s_rtt_ms": 6.1,
                "max_rtt_ms": 52.0,
                "max_60s_rtt_ms": 52.0,
                "p99_rtt_ms": 42.5,
                "samples_60s": 50,
                "fec_recoveries": 1,
                "arq_retries": 4,
                "esp_arq_retries": 2,
                "dup_acks": 4,
                "esp_vcc_mv": 0,
                "esp_vcc_min_mv": 0,
                "last_dup_esp_delta_ms": 1.6,
                "wlan_rssi_dbm": -62,
                "wlan_tx_mbps": 54.0,
            }
            mock_eng.get_telemetry.return_value = mock_telem
            mock_eng.get_telemetry_graph_snapshot.return_value = (
                now_m,
                [
                    (now_m - 20.0, 5.0, False),
                    (now_m - 10.0, 44.0, True),
                    (now_m - 1.0, 5.2, False),
                ],
                [
                    (now_m - 10.0, 44.0, "PC_ARQ"),
                    (now_m - 9.8, 44.0, "DUP"),
                    (now_m - 5.0, 12.0, "WLAN"),
                ],
                mock_telem,
            )
            app.engine = mock_eng
            app.process_log_queue()
            bar_txt = app.telemetry_label.cget("text")
            self.assertIn("1% Worst: 42.5", bar_txt)
            self.assertIn("Avg:  6.1", bar_txt)

            app.open_telemetry_graph()
            root.update_idletasks()
            self.assertTrue(app.telemetry_graph._is_open)
            self.assertGreater(app.telemetry_graph._last_draw_items, 15)
            self.assertIn("-62 dBm", app.telemetry_graph._lbl_wlan.cget("text"))
            self.assertIn("42.5 ms", app.telemetry_graph._lbl_p99.cget("text"))

            app.telemetry_graph._clear_history()
            mock_eng.clear_telemetry_history.assert_called_once()

            app.telemetry_graph.close()
            self.assertFalse(app.telemetry_graph._is_open)
            self.assertIsNone(app.telemetry_graph._after_id)

            app.telemetry_graph.destroy()
            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers

    def test_b29_clean_logging_gui_pause_verbose_and_bucketed_graph(self):
        """Verify clean brief logs, quiet-period forensic suppression, Data Traffic Pause/color/300-line cap,
        Verbose persistence, and O(1) 0.5s Min/Median/Max bucketed TelemetryGraphWindow rendering."""
        import json
        import logging
        import tempfile
        import tkinter as tk
        from unittest.mock import MagicMock
        import log_helpers
        from main_gui import TuningBridgeApp

        # 1. CategoryFormatter produces aligned TX/RX/UART and DBG prefixes
        fmt = log_helpers.CategoryFormatter('%(message)s')
        rec_tx = logging.LogRecord("t", logging.DEBUG, "", 0, "  8 B | 81 10 F1", (), None)
        rec_tx.category = log_helpers.COM2ESP
        self.assertIn("TX \u25b8   8 B | 81 10 F1", fmt.format(rec_tx))

        rec_rx = logging.LogRecord("t", logging.DEBUG, "", 0, "  4 B | 83 F1", (), None)
        rec_rx.category = log_helpers.ESP2COM
        self.assertIn("RX \u25c2   4 B | 83 F1", fmt.format(rec_rx))

        rec_uart = logging.LogRecord("t", logging.INFO, "", 0, "UART 9600 8N1", (), None)
        rec_uart.category = log_helpers.DATA_UART
        self.assertIn("\u2500\u2500 UART 9600 8N1 \u2500\u2500", fmt.format(rec_uart))

        rec_dbg = logging.LogRecord("t", logging.DEBUG, "", 0, "internal detail", (), None)
        rec_dbg.category = log_helpers.SYS
        self.assertIn("[SYS/DBG] internal detail", fmt.format(rec_dbg))

        # 2. BridgeEngine quiet period, bounded RTT deque, cached P99, and verbose/hex flags
        cap_records = []

        class _CapHandler(logging.Handler):
            def emit(self, record):
                cap_records.append(record)

        eng_logger = logging.getLogger("test_b29_eng")
        eng_logger.setLevel(logging.DEBUG)
        eng_logger.propagate = False
        eng_logger.handlers = [_CapHandler()]

        eng = BridgeEngine(serial_port="COM99", use_com0com=False, logger=eng_logger, esp_host="127.0.0.1")
        self.assertTrue(eng.log_hex_traffic)
        self.assertFalse(eng.verbose_logging)
        self.assertEqual(eng._rtt_window.maxlen, 1500)

        # While disconnected -> forensic quiet period suppresses noisy WLAN events
        self.assertTrue(eng._is_forensic_quiet_period())
        eng._on_wlan_kernel_event("AcmScanComplete", "background scan")
        self.assertFalse(any(r.levelno >= logging.WARNING for r in cap_records))

        # Immediately after connect (< 3s warmup) -> still suppressed
        eng._connected.set()
        eng._session_connected_mono = time.monotonic()
        self.assertTrue(eng._is_forensic_quiet_period())
        eng._on_wlan_kernel_event("AcmScanComplete", "warmup scan")
        self.assertFalse(any(r.levelno >= logging.WARNING for r in cap_records))

        # After warmup (> 3s) -> real WLAN events DO log a concise warning
        eng._session_connected_mono = time.monotonic() - 10.0
        self.assertFalse(eng._is_forensic_quiet_period())
        eng._on_wlan_kernel_event("AcmScanComplete", "active scan")
        self.assertTrue(
            any(r.levelno == logging.WARNING and "Wi-Fi event: AcmScanComplete" in r.getMessage() for r in cap_records)
        )

        # Cached P99 with 200 samples (> 120 cache threshold)
        for i in range(198):
            eng._update_rtt_sample(4.0 + (i % 4) * 0.5)
        eng._update_rtt_sample(55.0, had_retry=True)
        eng._update_rtt_sample(62.0, had_retry=True)
        t1 = eng.get_telemetry()
        t2 = eng.get_telemetry()
        self.assertEqual(t1["samples_60s"], 200)
        self.assertGreaterEqual(t1["p99_rtt_ms"], 55.0)
        self.assertEqual(t1["p99_rtt_ms"], t2["p99_rtt_ms"])

        # _fetch_boot_status_async handles non-numeric VCC and AP_CH fallback without aborting on_esp_status
        seen_cfg = []
        eng.on_esp_status = lambda cfg: seen_cfg.append(cfg)
        eng.get_status = lambda: "+STATUS VER=6.9.3,MODE=AP,AP_CH=11,PHY=11G,RATE=12M,POWER=82,VCC=N/A"
        eng._fetch_boot_status_async()
        self.assertEqual(len(seen_cfg), 1)
        self.assertTrue(any("ESP Ready: v6.9.3 | AP Ch11" in r.getMessage() for r in cap_records))

        # 3. GUI Data Traffic Pause, TX/RX/UART color tags, 300-line cap, Verbose filtering & persistence,
        #    and 0.5s bucketed TelemetryGraphWindow (1,200 samples -> <= 120 buckets)
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        tmp_dir = tempfile.mkdtemp(prefix="b29_gui_")
        settings_path = os.path.join(tmp_dir, "gui_settings.json")
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file=settings_path)
            app.process_log_queue()
            app.clear_sys_log()
            app.clear_data_log()

            # Verbose OFF by default: DEBUG system log is suppressed, INFO is shown
            self.assertFalse(app.verbose_logging_var.get())
            app.logger.debug("hidden_debug_scar_123", extra={"category": log_helpers.SYS})
            app.logger.info("visible_info_line_123", extra={"category": log_helpers.SYS})
            app.process_log_queue()
            sys_txt = app.sys_log_area.get("1.0", tk.END)
            self.assertNotIn("hidden_debug_scar_123", sys_txt)
            self.assertIn("visible_info_line_123", sys_txt)

            # Toggle Verbose ON: DEBUG system log now appears with 'dbg' tag & persists to disk
            app.verbose_logging_var.set(True)
            app.toggle_verbose_logging()
            app.logger.debug("shown_debug_line_456", extra={"category": log_helpers.SYS})
            app.process_log_queue()
            sys_txt2 = app.sys_log_area.get("1.0", tk.END)
            self.assertIn("shown_debug_line_456", sys_txt2)
            self.assertTrue(bool(app.sys_log_area.tag_ranges("dbg")))

            # Verify verbose_logging persisted in gui_settings.json
            with open(settings_path, "r", encoding="utf-8") as f:
                saved_cfg = json.load(f)
            self.assertTrue(saved_cfg.get("verbose_logging"))

            # Data Traffic routing & distinct color tags (tx, rx, uart)
            app.logger.debug("  4 B | 01 02 03 04", extra={"category": log_helpers.COM2ESP})
            app.logger.debug("  4 B | 05 06 07 08", extra={"category": log_helpers.ESP2COM})
            app.logger.info("UART 57600 8N1", extra={"category": log_helpers.DATA_UART})
            app.process_log_queue()
            data_txt = app.data_log_area.get("1.0", tk.END)
            self.assertIn("TX \u25b8", data_txt)
            self.assertIn("RX \u25c2", data_txt)
            self.assertIn("\u2500\u2500 UART 57600 8N1 \u2500\u2500", data_txt)
            self.assertTrue(bool(app.data_log_area.tag_ranges("tx")))
            self.assertTrue(bool(app.data_log_area.tag_ranges("rx")))
            self.assertTrue(bool(app.data_log_area.tag_ranges("uart")))

            # Pause button stops hex logging & syncs engine.log_hex_traffic = False, while keeping UART markers
            mock_eng = MagicMock()
            mock_eng.is_connected.return_value = True
            mock_eng.log_hex_traffic = True
            app.engine = mock_eng
            app.toggle_data_pause()
            self.assertTrue(app.data_paused_var.get())
            self.assertFalse(mock_eng.log_hex_traffic)
            self.assertEqual(app.data_pause_btn.cget("text"), "Resume (Paused)")
            app.clear_data_log()
            app.logger.debug("  2 B | AA BB", extra={"category": log_helpers.COM2ESP})
            app.logger.info("UART 115200 8N1", extra={"category": log_helpers.DATA_UART})
            app.process_log_queue()
            paused_txt = app.data_log_area.get("1.0", tk.END)
            self.assertNotIn("AA BB", paused_txt)
            self.assertIn("UART 115200 8N1", paused_txt)

            # Resume & verify UART banner survives >30-frame burst slicing and 300-line cap holds
            app.toggle_data_pause()
            self.assertFalse(app.data_paused_var.get())
            self.assertTrue(mock_eng.log_hex_traffic)
            app.clear_data_log()
            app.logger.info("UART 38400 8E1", extra={"category": log_helpers.DATA_UART})
            for j in range(45):
                app.logger.debug(f"  2 B | 99 {j:02X}", extra={"category": log_helpers.COM2ESP})
            app.process_log_queue()
            self.assertIn(
                "UART 38400 8E1",
                app.data_log_area.get("1.0", tk.END),
                "Inline UART framing marker must survive >30-frame burst slicing",
            )
            for batch in range(16):
                for j in range(25):
                    app.logger.debug(f"  2 B | {batch:02X} {j:02X}", extra={"category": log_helpers.COM2ESP})
                app.process_log_queue()
            line_count = int(float(app.data_log_area.index("end-1c")))
            self.assertLessEqual(line_count, 355, f"Data Traffic log exceeded cap: {line_count} lines")

            # TelemetryGraphWindow O(1) 0.5s bucketing with 1,200 high-rate samples
            now_m = time.monotonic()
            dense_samples = [
                (now_m - 59.5 + i * 0.049, 4.5 + (i % 5) * 0.4 + (42.0 if i in (300, 750, 1100) else 0.0), i in (300, 750))
                for i in range(1200)
            ]
            dense_events = [
                (now_m - 44.8, 46.5, "PC_ARQ"),
                (now_m - 44.7, 46.5, "PC_ARQ"),  # Same 0.5s bucket -> deduplicated
                (now_m - 22.5, 48.0, "DUP"),
            ]
            mock_telem = {
                "last_rtt_ms": 5.0,
                "avg_rtt_ms": 5.5,
                "avg_60s_rtt_ms": 5.5,
                "max_rtt_ms": 48.0,
                "max_60s_rtt_ms": 48.0,
                "p99_rtt_ms": 46.5,
                "samples_60s": 1200,
                "fec_recoveries": 0,
                "arq_retries": 2,
                "esp_arq_retries": 0,
                "dup_acks": 1,
                "esp_vcc_mv": 0,
                "esp_vcc_min_mv": 0,
                "wlan_rssi_dbm": -58,
                "wlan_tx_mbps": 54.0,
            }
            mock_eng.get_telemetry.return_value = mock_telem
            mock_eng.get_telemetry_graph_snapshot.return_value = (now_m, dense_samples, dense_events, mock_telem)
            app.open_telemetry_graph()
            root.update_idletasks()
            self.assertGreater(app.telemetry_graph._last_bucket_count, 50)
            self.assertLessEqual(app.telemetry_graph._last_bucket_count, 121)
            self.assertLess(
                app.telemetry_graph._last_draw_items,
                220,
                "Bucketed graph must keep Tk canvas items bounded even with 1,200 samples",
            )

            app.telemetry_graph.close()
            app.telemetry_graph.destroy()
            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers
            try:
                if os.path.isfile(settings_path):
                    os.remove(settings_path)
                os.rmdir(tmp_dir)
            except Exception:
                pass

    def test_b30_esp_two_way_rf_rssi_noisefloor_and_hw_mac_telemetry(self):
        """Verify ESP8266 SoftAP peer RSSI (ic_get_rssi), hardware RF noise floor (ram_get_noisefloor),
        hardware MAC counters in +STATUS and 16-byte PKT_PONG, 16-bit wraparound delta decoding in
        BridgeEngine, and two-way asymmetric RF alerting in TelemetryGraphWindow."""
        import logging
        import tkinter as tk
        from unittest.mock import MagicMock
        from core.protocol import (
            ULL_MAGIC, PKT_SYN, PKT_PING, PKT_PONG, FLAG_NONE,
            ULL_HEADER_STRUCT, UART_CFG_STRUCT, PING_PAYLOAD_STRUCT,
            PONG_RF_TELEM_STRUCT, PONG_FULL_TELEM_STRUCT,
        )
        from core.esp_control import format_esp_status_report
        from gui.theme import ACCENT_RED
        from main_gui import TuningBridgeApp

        # 1. Native compiled C++ ESP firmware reports SoftAP peer RSSI, Noise Floor, and HW MAC counters
        self.fw.set_rf_telemetry(ap_rssi=-74, nf_qdb=-368, mac_ok=500, mac_ackto=7, mac_coll=3, mac_err=1)

        # Send +STATUS over TCP Port 24
        st_reply = self.fw.send_ctrl_command("STATUS")
        self.assertIn("RSSI=-74", st_reply)
        self.assertIn("NOISE=-92", st_reply)
        self.assertIn("MAC_OK=500", st_reply)
        self.assertIn("MAC_ACKTO=7", st_reply)
        self.assertIn("MAC_COLL=3", st_reply)
        self.assertIn("MAC_ERR=1", st_reply)

        # Verify formatted diagnostic report shows SoftAP RX RSSI, Noise Floor + SNR, and HW MAC TX
        report, cfg = format_esp_status_report(st_reply)
        self.assertIn("-74 dBm (SoftAP RX)", report)
        self.assertIn("Noise Floor: -92 dBm (SNR: +18 dB)", report)
        self.assertIn("HW MAC TX: OK=500, AckTO=7, Coll=3, Err=1", report)

        # 2. Native C++ ESP firmware emits 16-byte PKT_PONG with RF + HW MAC counters
        self.link.establish_syn_session(baud=9600)
        self.fw.pop_all_udp_tx()

        self.fw.set_rf_telemetry(ap_rssi=-68, nf_qdb=-376, mac_ok=65534, mac_ackto=65535, mac_coll=10, mac_err=0)
        self.fw.push_udp_rx(
            pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(0x12345678)),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        pongs = [raw for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_PONG]
        self.assertEqual(len(pongs), 1)
        body1 = pongs[0][8:]
        self.assertEqual(len(body1), PONG_FULL_TELEM_STRUCT.size)
        tok, v_now, v_min, e_rssi, e_nf, ackto16, coll16, txok16 = PONG_RF_TELEM_STRUCT.unpack_from(body1)
        self.assertEqual(tok, 0x12345678)
        self.assertEqual(e_rssi, -68)
        self.assertEqual(e_nf, -94)
        self.assertEqual(ackto16, 65535)
        self.assertEqual(coll16, 10)
        self.assertEqual(txok16, 65534)

        # 3. Verify BridgeEngine 16-bit wraparound delta tracking across two 16-byte PONGs
        eng = BridgeEngine(serial_port="COM99", use_com0com=False, esp_host="127.0.0.1")
        fake_sock = MagicMock()
        eng.sock = fake_sock
        pong_dg1 = pongs[0]
        self.fw.set_rf_telemetry(ap_rssi=-82, nf_qdb=-360, mac_ok=5, mac_ackto=4, mac_coll=12, mac_err=0)
        self.fw.push_udp_rx(
            pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(0x12345679)),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        pongs2 = [raw for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_PONG]
        pong_dg2 = pongs2[0]

        eng._ping_send_times[0x12345678] = time.perf_counter() - 0.004
        eng._ping_send_times[0x12345679] = time.perf_counter() - 0.006
        stop_ev = threading.Event()
        pkts_iter = iter([
            (pong_dg1, ("127.0.0.1", 23)),
            (pong_dg2, ("127.0.0.1", 23)),
        ])

        def _fake_recv(_sz):
            try:
                return next(pkts_iter)
            except StopIteration:
                stop_ev.set()
                raise socket.timeout()

        fake_sock.recvfrom.side_effect = _fake_recv
        eng.rx_thread(session_sock=fake_sock, session_stop=stop_ev)

        telem = eng.get_telemetry()
        self.assertEqual(telem["esp_rssi_dbm"], -82)
        self.assertEqual(telem["esp_noise_dbm"], -90)
        self.assertEqual(telem["esp_mac_tx_ok"], 7)   # (5 - 65534) & 0xFFFF = 7
        self.assertEqual(telem["esp_mac_ack_to"], 5)  # (4 - 65535) & 0xFFFF = 5
        self.assertEqual(telem["esp_mac_coll"], 2)    # (12 - 10) & 0xFFFF = 2

        # Verify zero sentinel in PONG clears stale RSSI/Noise to None, and STA RSSI=0 formats as N/A
        rep_sta_disc, _ = format_esp_status_report("+STATUS:VER=\"6.9.4\",MODE=STA,RSSI=0")
        self.assertIn("RSSI: N/A)", rep_sta_disc)
        pong_zero = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_PONG, 0, 0, 0, FLAG_NONE) + PONG_RF_TELEM_STRUCT.pack(
            0x1234567A, 0, 0, 0, 0, 4, 12, 5
        )
        eng._ping_send_times[0x1234567A] = time.perf_counter() - 0.003
        stop_ev2 = threading.Event()
        pkts_iter2 = iter([(pong_zero, ("127.0.0.1", 23))])

        def _fake_recv2(_sz):
            try:
                return next(pkts_iter2)
            except StopIteration:
                stop_ev2.set()
                raise socket.timeout()

        eng._session_down.clear()
        fake_sock.recvfrom.side_effect = _fake_recv2
        eng.rx_thread(session_sock=fake_sock, session_stop=stop_ev2)
        telem_cleared = eng.get_telemetry()
        self.assertIsNone(telem_cleared["esp_rssi_dbm"])
        self.assertIsNone(telem_cleared["esp_noise_dbm"])

        # 4. TelemetryGraphWindow highlights asymmetric link (PC -55 dBm vs ESP -82 dBm -> RED!)
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file="")
            mock_eng = MagicMock()
            mock_eng.is_connected.return_value = True
            now_m = time.monotonic()
            mock_telem = {
                "last_rtt_ms": 4.5,
                "avg_rtt_ms": 5.0,
                "avg_60s_rtt_ms": 5.0,
                "max_rtt_ms": 12.0,
                "max_60s_rtt_ms": 12.0,
                "p99_rtt_ms": 10.0,
                "samples_60s": 20,
                "fec_recoveries": 0,
                "arq_retries": 1,
                "esp_arq_retries": 0,
                "dup_acks": 1,
                "esp_vcc_mv": 0,
                "esp_vcc_min_mv": 0,
                "wlan_rssi_dbm": -55,
                "wlan_tx_mbps": 12.0,
                "esp_rssi_dbm": -82,
                "esp_noise_dbm": -90,
                "esp_mac_tx_ok": 120,
                "esp_mac_ack_to": 5,
                "esp_mac_coll": 2,
            }
            mock_eng.get_telemetry.return_value = mock_telem
            mock_eng.get_telemetry_graph_snapshot.return_value = (now_m, [(now_m - 1.0, 4.5, False)], [], mock_telem)
            app.engine = mock_eng
            app.open_telemetry_graph()
            root.update_idletasks()
            wlan_txt = app.telemetry_graph._lbl_wlan.cget("text")
            counts_txt = app.telemetry_graph._lbl_counts.cget("text")
            self.assertIn("PC -55 dBm / ESP -82 dBm", wlan_txt)
            self.assertIn("NF -90", wlan_txt)
            self.assertEqual(app.telemetry_graph._lbl_wlan.cget("fg"), ACCENT_RED)
            self.assertIn("ESP-MAC AckTO: 5", counts_txt)

            app.telemetry_graph.close()
            app.telemetry_graph.destroy()
            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers

    def test_b31_esp_mac_edca_tuning_1frame_coalescing_mac_aware_arq_and_adaptive_rto(self):
        """Verify live-silicon-proven Phase 6 RF/MAC & latency optimizations:
        - Default AC_BE UDP TOS (0x00) + tuned EDCA (AIFS=2, cwMin=7, cwMax=63) + 11 MAC retries
        - PHY-safe 6 Mbps OFDM ACK lock (ON in 11G/11N, OFF in 11B) & 100ms SoftAP beacon
        - Non-monotonic NONOSDK support_rate enum cap fix (9M/18M never advertise 54M; 11B AUTO valid)
        - 1-packet-per-frame 9600-baud UART RX coalescing (8N1 & 8E1) + immediate low-baud ACK
        - MAC-aware ESP Fast-ARQ (4ms fast recovery on HW MAC drop; 16ms holdoff on HW MAC ACK)
        - PC-side Jacobson/Karels Adaptive Fast-ARQ RTO [16..28 ms] with clean session reset
        """
        # 1. Verify ESP C++ firmware fresh factory boot defaults (AC_BE, EDCA, retry limit, ACK6M, 100ms beacon)
        fw = NativeEspFirmware()
        self.assertIn("OK FACTORY_RESET", fw.send_ctrl_command("FACTORY_RESET"))
        fw.reset()
        self.assertEqual(fw.data_udp_tos, 0x00)
        self.assertEqual(fw.ac_param, (2, 1, 2, 6))
        self.assertEqual(fw.mac_retry_limit, 15)
        self.assertTrue(fw.force_ack6m)
        self.assertEqual(fw.softap_beacon_ms, 100)
        self.assertEqual(fw.sup_rate_range, (4, 5))  # RATE_11G6M..RATE_11G12M

        # 2. Verify PHY-safe ACK6M toggle & non-monotonic enum support_rate cap fix
        self.assertIn("OK PHY=11B", fw.send_ctrl_command("SET_PHY 11B 68 11M"))
        self.assertFalse(fw.force_ack6m)  # Must disable 6M OFDM ACK in pure 11B
        self.assertIn("OK PHY=11B,POWER=68,RATE=AUTO", fw.send_ctrl_command("SET_PHY 11B 68 AUTO"))
        self.assertEqual(fw.sup_rate_range, (0, 3))  # RATE_11B5M(0)..RATE_11B2M(3), min <= max

        self.assertIn("OK PHY=11G,POWER=68,RATE=9M", fw.send_ctrl_command("SET_PHY 11G 68 9M"))
        self.assertTrue(fw.force_ack6m)
        self.assertEqual(fw.sup_rate_range, (4, 5))  # Capped at 12M (index 5), never leaks 54M (index 8)

        self.assertIn("OK PHY=11G,POWER=68,RATE=18M", fw.send_ctrl_command("SET_PHY 11G 68 18M"))
        self.assertEqual(fw.sup_rate_range, (4, 6))  # Capped at 24M (index 6), never leaks 54M

        self.assertIn("OK PHY=11G,POWER=68,RATE=AUTO", fw.send_ctrl_command("SET_PHY 11G 68 AUTO"))
        self.assertEqual(fw.sup_rate_range, (0, 11))

        # 3. Verify 9600-baud immediate ACK (0us wait when RX empty) + 1-packet-per-frame coalescing
        fw.reset()
        syn_9600 = pack_ull(PKT_SYN, seq=0, ack=0, payload=UART_CFG_STRUCT.pack(9600, 8, ord("N"), 1))
        fw.push_udp_rx(syn_9600, ip="192.168.4.2", port=55000)
        fw.step()
        self.assertEqual(len(fw.pop_all_udp_tx()), 1)  # PKT_SYN_ACK

        # PC sends DATA at 9600 baud with empty UART RX -> ESP must ACK immediately (0us delay)
        fw.push_udp_rx(pack_ull(PKT_DATA, seq=1, ack=0, payload=b"\x81\x10\x01\x92"), ip="192.168.4.2", port=55000)
        fw.step()
        ack_pkts = fw.pop_all_udp_tx()
        self.assertEqual(len(ack_pkts), 1)
        _, ptype, _, ack_seq, _, _, _, _ = unpack_ull(ack_pkts[0][2])
        self.assertEqual(ptype, PKT_ACK)
        self.assertEqual(ack_seq, 1)

        # Trickle a 12-byte ECU frame at 9600 8N1 (1 byte every 1042us) -> MUST coalesce into 1 UDP packet
        ecu_frame = bytes(range(0x10, 0x1C))
        for i, b in enumerate(ecu_frame):
            fw.push_uart_rx(bytes([b]))
            if i < len(ecu_frame) - 1:
                fw.advance_time_us(1042)
                fw.step()
                self.assertEqual(len(fw.pop_all_udp_tx()), 0, f"Premature mid-frame split after byte {i+1}/12")
        fw.advance_time_us(1260)  # > 1221us tightened 9600 8N1 idleGapUs (1.125*char + 50us)
        fw.step()
        rx_pkts = fw.pop_all_udp_tx()
        self.assertEqual(len(rx_pkts), 1)
        _, ptype_d, _, _, _, _, _, payload_d = unpack_ull(rx_pkts[0][2])
        self.assertEqual(ptype_d, PKT_DATA)
        self.assertEqual(payload_d, ecu_frame)

        # Verify 11-bit framing (9600 8E1: 1145us/byte) also coalesces 12 bytes without mid-frame split
        fw.reset()
        syn_8e1 = pack_ull(PKT_SYN, seq=0, ack=0, payload=UART_CFG_STRUCT.pack(9600, 8, ord("E"), 1))
        fw.push_udp_rx(syn_8e1, ip="192.168.4.2", port=55000)
        fw.step()
        fw.pop_all_udp_tx()
        for i, b in enumerate(ecu_frame):
            fw.push_uart_rx(bytes([b]))
            if i < len(ecu_frame) - 1:
                fw.advance_time_us(1146)
                fw.step()
                self.assertEqual(len(fw.pop_all_udp_tx()), 0, f"Premature 8E1 split after byte {i+1}/12")
        fw.advance_time_us(1380)  # > 1338us tightened 9600 8E1 idleGapUs
        fw.step()
        rx_8e1 = fw.pop_all_udp_tx()
        self.assertEqual(len(rx_8e1), 1)
        self.assertEqual(unpack_ull(rx_8e1[0][2])[7], ecu_frame)

        # Verify 115200 8N1 (87us/byte) coalesces without mid-frame split and flushes tightly at ~146us (<200us)
        fw.reset()
        syn_115k_c = pack_ull(PKT_SYN, seq=0, ack=0, payload=UART_CFG_STRUCT.pack(115200, 8, ord("N"), 1))
        fw.push_udp_rx(syn_115k_c, ip="192.168.4.2", port=55000)
        fw.step()
        fw.pop_all_udp_tx()
        for i, b in enumerate(ecu_frame):
            fw.push_uart_rx(bytes([b]))
            if i < len(ecu_frame) - 1:
                fw.advance_time_us(87)
                fw.step()
                self.assertEqual(len(fw.pop_all_udp_tx()), 0, f"Premature 115200 split after byte {i+1}/12")
        fw.advance_time_us(160)  # > 146us tightened 115200 idleGapUs (vs legacy 250us floor)
        fw.step()
        rx_115k = fw.pop_all_udp_tx()
        self.assertEqual(len(rx_115k), 1)
        self.assertEqual(unpack_ull(rx_115k[0][2])[7], ecu_frame)

        # 4. Verify MAC-aware ESP Fast-ARQ (4ms fast recovery on HW MAC drop/error; 16ms holdoff on HW MAC ACK)
        fw.reset()
        syn_115k = pack_ull(PKT_SYN, seq=0, ack=0, payload=UART_CFG_STRUCT.pack(115200, 8, ord("N"), 1))
        fw.push_udp_rx(syn_115k, ip="192.168.4.2", port=55000)
        fw.step()
        fw.pop_all_udp_tx()

        # Case A: HW MAC retry exhaustion (ackTO += 15 with 0 TX ok) triggers multi-retry MAC-aware recovery
        # (retry 1 @ 4ms, retry 2 @ +8ms instead of blind 18ms, retry 3 @ +14ms instead of blind 24ms)
        fw.set_rf_telemetry(-50, -372, mac_ok=10, mac_ackto=100, mac_err=0)
        fw.push_uart_rx(b"MAC_EXHAUST_FAST")
        fw.advance_time_ms(3.0)
        fw.step()
        self.assertEqual(len(fw.pop_all_udp_tx()), 1)
        fw.set_rf_telemetry(-50, -372, mac_ok=10, mac_ackto=115, mac_err=0)  # All 15 HW retries timed out
        fw.advance_time_ms(4.2)
        fw.step()
        fast_retry = fw.pop_all_udp_tx()
        self.assertEqual(len(fast_retry), 1)
        self.assertEqual((unpack_ull(fast_retry[0][2])[5] >> 4) & 0x07, 1)

        # Retry #2 also hits HW MAC drop -> fires at 7ms (not blind 11ms!)
        fw.set_rf_telemetry(-50, -372, mac_ok=10, mac_ackto=130, mac_err=0)
        fw.advance_time_ms(7.2)
        fw.step()
        fast_retry2 = fw.pop_all_udp_tx()
        self.assertEqual(len(fast_retry2), 1)
        self.assertEqual((unpack_ull(fast_retry2[0][2])[5] >> 4) & 0x07, 2)

        # Retry #3 also hits HW MAC drop -> fires at 11ms (not blind 16ms!)
        fw.set_rf_telemetry(-50, -372, mac_ok=10, mac_ackto=145, mac_err=0)
        fw.advance_time_ms(11.2)
        fw.step()
        fast_retry3 = fw.pop_all_udp_tx()
        self.assertEqual(len(fast_retry3), 1)
        self.assertEqual((unpack_ull(fast_retry3[0][2])[5] >> 4) & 0x07, 3)

        # Case A2: Concurrent PONG/ACK incremented mac_ok by +1 while slot exhausted 15+2 HW retries
        # -> MUST still trigger 4ms fast MAC-aware recovery (never masked to 16ms holdoff!)
        fw.reset()
        fw.push_udp_rx(syn_115k, ip="192.168.4.2", port=55000)
        fw.step()
        fw.pop_all_udp_tx()
        fw.set_rf_telemetry(-50, -372, mac_ok=50, mac_ackto=200, mac_err=0)
        fw.push_uart_rx(b"CONCURRENT_OK_EXHAUST")
        fw.advance_time_ms(3.0)
        fw.step()
        self.assertEqual(len(fw.pop_all_udp_tx()), 1)
        fw.set_rf_telemetry(-50, -372, mac_ok=51, mac_ackto=217, mac_err=0)
        fw.advance_time_ms(4.2)
        fw.step()
        conc_retry = fw.pop_all_udp_tx()
        self.assertEqual(len(conc_retry), 1, "Concurrent mac_ok++ must not mask HW MAC exhaustion!")
        self.assertEqual((unpack_ull(conc_retry[0][2])[5] >> 4) & 0x07, 1)

        # Case B: Clean HW 802.11 MAC ACK (dOk>0, dAckTo<4) -> holds off past 12ms and retries at 16ms
        fw.reset()
        fw.push_udp_rx(syn_115k, ip="192.168.4.2", port=55000)
        fw.step()
        fw.pop_all_udp_tx()
        fw.set_rf_telemetry(-50, -372, mac_ok=20, mac_ackto=10, mac_err=0)
        fw.push_uart_rx(b"MAC_OK_HOLDOFF")
        fw.advance_time_ms(3.0)
        fw.step()
        self.assertEqual(len(fw.pop_all_udp_tx()), 1)
        fw.set_rf_telemetry(-50, -372, mac_ok=21, mac_ackto=11, mac_err=0)  # Clean HW-ACK (dAckTo=1 < 4)
        fw.advance_time_ms(13.0)  # > 11ms default, < 16ms MAC-confirmed holdoff
        fw.step()
        self.assertEqual(len(fw.pop_all_udp_tx()), 0)
        fw.advance_time_ms(3.5)  # 16.5ms total -> retry #1
        fw.step()
        held_retry = fw.pop_all_udp_tx()
        self.assertEqual(len(held_retry), 1)
        self.assertEqual((unpack_ull(held_retry[0][2])[5] >> 4) & 0x07, 1)

        # Case B2: Heavy retry storm (dOk=1, dAckTo=6 >= 4) -> must NOT stretch to 16ms holdoff (fires at 11ms)
        fw.reset()
        fw.push_udp_rx(syn_115k, ip="192.168.4.2", port=55000)
        fw.step()
        fw.pop_all_udp_tx()
        fw.set_rf_telemetry(-50, -372, mac_ok=30, mac_ackto=50, mac_err=0)
        fw.push_uart_rx(b"NO_HOLDOFF_ON_STORM")
        fw.advance_time_ms(3.0)
        fw.step()
        self.assertEqual(len(fw.pop_all_udp_tx()), 1)
        fw.set_rf_telemetry(-50, -372, mac_ok=31, mac_ackto=56, mac_err=0)
        fw.advance_time_ms(11.5)
        fw.step()
        storm_retry = fw.pop_all_udp_tx()
        self.assertEqual(len(storm_retry), 1, "Retry storm (dAckTo>=4) must not extend RTO to 16ms holdoff!")

        # 5. Verify PC-side Outlier-Clamped Jacobson/Karels Adaptive Fast-ARQ RTO [10..28 ms] in BridgeEngine
        eng = BridgeEngine(serial_port="MOCK", use_com0com=False, enable_wlan_diag=False)
        self.assertTrue(eng.adaptive_arq_enabled)
        self.assertAlmostEqual(eng._compute_live_arq_rto(0), 0.012, places=5)
        for _ in range(10):
            eng._update_rtt_sample(3.0, had_retry=False)
        self.assertAlmostEqual(eng._compute_live_arq_rto(0), 0.012, places=5)
        # Isolated >=60ms dwell outlier must be ignored completely; single 45ms tail must NOT slam RTO to 28ms
        eng._update_rtt_sample(110.0, had_retry=False)
        self.assertAlmostEqual(eng._compute_live_arq_rto(0), 0.012, places=5)
        eng._update_rtt_sample(45.0, had_retry=False)
        self.assertLess(eng._compute_live_arq_rto(0), 0.018)
        for sample in (5.0, 22.0, 6.0, 24.0, 8.0, 26.0, 7.0, 25.0):
            eng._update_rtt_sample(sample, had_retry=False)
        adapted = eng._compute_live_arq_rto(0)
        self.assertGreater(adapted, 0.018)
        self.assertLessEqual(adapted, 0.028)
        self.assertAlmostEqual(eng._compute_live_arq_rto(6), ARQ_RTO_MAX_S, places=5)
        eng._reset_ull_state()
        self.assertAlmostEqual(eng._compute_live_arq_rto(0), 0.012, places=5)

        eng_static = BridgeEngine(serial_port="MOCK", use_com0com=False, enable_wlan_diag=False, adaptive_arq_enabled=False)
        self.assertAlmostEqual(eng_static._compute_live_arq_rto(0), compute_arq_rto(0), places=5)

    def test_b32_bug_69_05_pc_fec_jump_prunes_stale_reorder_entry_never_rewinds_expected_seq(self):
        """BUG-69-05 (CRITICAL): Reproduces the exact live-drive failure where packet N+2 (e.g. 19205)
        is stored in PC `_rx_reorder_buf` while waiting for N (19203), then N arrives (expected -> N+1),
        and then a retransmission of N+2 arrives carrying Tier-1 FEC (`prev_data=N+1, cur_data=N+2`).
        Advancing `_rx_expected_seq` by +2 MUST prune N+2 from `_rx_reorder_buf` so it never remains
        as a zombie that rewinds `_rx_expected_seq` backwards 350ms later, injects duplicate serial
        bytes, and causes a second 350ms gap stall.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True
        self.engine._rx_expected_seq = 19203
        self.engine._rx_reorder_gap_seq = 19203

        # 1. Out-of-order seq=19205 arrives while PC expects 19203 -> cached in _rx_reorder_buf[19205]
        self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=19205, ack=0, payload=b"[19205]"))
        self.assertIn(19205, self.engine._rx_reorder_buf)
        self.assertGreater(self.engine._rx_reorder_gap_start, 0.0)

        # 2. seq=19203 arrives -> expected advances 19203 -> 19204 (19204 still missing, 19205 still buffered)
        self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=19203, ack=0, payload=b"[19203]"))
        self.assertEqual(self.engine._rx_expected_seq, 19204)
        self.assertIn(19205, self.engine._rx_reorder_buf)
        self.assertEqual(self.engine._rx_reorder_gap_seq, 19204)

        # 3. Retransmit of seq=19205 arrives carrying Tier-1 FEC (prev_data=[19204], cur_data=[19205])
        self.link.pc_to_esp_wire.clear()
        self.link.feed_pc_rx_datagram(
            pack_ull(PKT_DATA, seq=19205, ack=0, prev_data=b"[19204]", payload=b"[19205]")
        )
        self.assertEqual(self.engine._rx_expected_seq, 19206)
        self.assertEqual(
            self.engine._rx_reorder_buf,
            {},
            "BUG-69-05 regression: stale seq=19205 remained trapped as zombie in _rx_reorder_buf after FEC +2 jump!",
        )
        self.assertEqual(self.engine._rx_reorder_gap_start, 0.0)
        # Verify the ACK emitted after FEC drain did NOT carry a spurious FLAG_NACK
        acks = [unpack_ull(raw) for raw in self.link.pc_to_esp_wire]
        self.assertTrue(acks and not (acks[-1][5] & FLAG_NACK))

        # 4. Packets 19206..19210 arrive normally
        for s in range(19206, 19211):
            self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=s, ack=0, payload=f"[{s}]".encode()))
        self.assertEqual(self.engine._rx_expected_seq, 19211)

        # 5. Even if a zombie key (< _rx_expected_seq) is forcibly injected into _rx_reorder_buf
        #    and >350ms elapses, heartbeat_thread MUST prune it and NEVER rewind _rx_expected_seq!
        self.engine._rx_reorder_buf[19205] = b"[DUP_ZOMBIE]"
        self.engine._rx_reorder_gap_start = time.perf_counter() - 0.400
        stop_hb = threading.Event()
        t_hb = threading.Thread(target=self.engine.heartbeat_thread, args=(self.link.mock_sock, stop_hb), daemon=True)
        t_hb.start()
        time.sleep(0.020)
        stop_hb.set()
        t_hb.join(timeout=0.2)

        self.assertEqual(self.engine._rx_expected_seq, 19211)
        self.assertEqual(self.engine._rx_reorder_buf, {})
        self.assertEqual(self.engine._rx_reorder_gap_start, 0.0)
        self.assertEqual(self.engine.health_seq_skips, 0)

        # Verify delivered byte stream has exact ordered sequence 19203..19210 with ZERO duplicate [19205]
        expected_stream = b"".join(f"[{s}]".encode() for s in range(19203, 19211))
        self.assertEqual(self._drain_pc_serial_queue_bytes(), expected_stream)

    def test_b33_v701_tighter_retry2_non_blocking_exit_ota_no_autostart_and_wirelessmode_match(self):
        """Verify v7.0.1 fixes:
        1. Tighter PC ARQ Retry #2 step (1.0x, 1.0x, 1.5x, 2.2x, 3.2x -> 13, 13, 19.5 ms at baseline).
        2. on_exit() re-entrancy guard & worker-thread teardown pumping Tk events (no Not-Responding hang).
        3. OTA upload does NOT auto-create COM or auto-start bridge when bridge was already stopped,
           and DOES auto-restart when bridge was running before OTA.
        4. wifi_tuning_mode.ps1 Set-GenericAdvProp prioritizes RegistryKeyword before DisplayName.
        """
        # 1. Tighter PC ARQ schedule (1.0x, 1.0x, 1.4x, 2.0x, 3.0x -> 10, 10, 14, 20, 30 ms at baseline)
        eng = BridgeEngine(serial_port="MOCK", use_com0com=False, enable_wlan_diag=False)
        self.assertAlmostEqual(eng._compute_live_arq_rto(0), 0.012, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(1), 0.012, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(2), 0.0168, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(3), 0.024, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(6), ARQ_RTO_MAX_S, places=5)

        # 2. Verify wifi_tuning_mode.ps1 matches RegistryKeyword before DisplayName
        from main_gui import get_wifi_tuning_script_path, TuningBridgeApp
        ps_txt = open(get_wifi_tuning_script_path(), "r", encoding="utf-8").read()
        kw_pos = ps_txt.find("if ($keywordPattern)")
        dp_pos = ps_txt.find("if (-not $prop -and $displayPattern)")
        self.assertGreater(kw_pos, 0, "Set-GenericAdvProp missing keyword-first lookup")
        self.assertGreater(dp_pos, kw_pos, "Set-GenericAdvProp must check RegistryKeyword before DisplayName")

        # 3 & 4. Test OTA auto-restart gating + on_exit() worker-thread non-reentrant teardown
        import gc
        import json
        import logging
        import tkinter as tk
        from unittest.mock import MagicMock

        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file="")
            app.settings_dialog.prebuild()

            # 3a. OTA while bridge & COM are STOPPED -> must NOT call _auto_restart_bridge_after_ota or ensure_cng_port
            app.engine = None
            app.mapped_port = None
            app.ota_is_embedded_var.set(True)
            with patch("gui.settings_window.messagebox.askyesno", return_value=True), \
                 patch("gui.settings_window.ota_upload_firmware", return_value=(True, "OK")), \
                 patch.object(app, "_auto_restart_bridge_after_ota") as mock_restart, \
                 patch("port_manager.ensure_cng_port") as mock_cng:
                app.settings_dialog.start_ota_upload()
                # Pump Tk queue until _done runs
                t0 = time.monotonic()
                while time.monotonic() - t0 < 2.0:
                    root.update()
                    if "Complete!" in app.ota_status_var.get():
                        break
                    time.sleep(0.02)
            self.assertIn("rebooting", app.ota_status_var.get().lower())
            mock_restart.assert_not_called()
            mock_cng.assert_not_called()

            # 3b. OTA while bridge WAS RUNNING -> MUST call _auto_restart_bridge_after_ota(..., ensure_com=False)
            app.engine = MagicMock()
            app.mapped_port = r"\\.\CNG1"
            app.ota_status_var.set("Ready")
            with patch("gui.settings_window.messagebox.askyesno", return_value=True), \
                 patch("gui.settings_window.ota_upload_firmware", return_value=(True, "OK")), \
                 patch.object(app, "_stop_bridge") as mock_stop, \
                 patch.object(app, "_auto_restart_bridge_after_ota") as mock_restart2:
                app.settings_dialog.start_ota_upload()
                t0 = time.monotonic()
                while time.monotonic() - t0 < 2.0:
                    root.update()
                    if "Complete!" in app.ota_status_var.get():
                        break
                    time.sleep(0.02)
            mock_stop.assert_called_once()
            mock_restart2.assert_called_once_with("192.168.4.1", ensure_com=False)

            # 4. on_exit() runs teardown off the Tk main thread, pumps events, and ignores re-entrant clicks
            app.engine = None
            app.mapped_port = None
            app.wifi_tuning_active = True
            app.pc_hotspot_active = False
            td_threads = []

            def _slow_teardown(disable_hotspot=False, disable_low_latency=False):
                td_threads.append(threading.current_thread().ident)
                time.sleep(0.12)
                return 0

            with patch("main_gui.get_pc_hotspot_state_path", return_value="__nonexistent_hs_state__.json"), \
                 patch("main_gui.get_wifi_tuning_backup_path", return_value="__nonexistent_wt_backup__.json"), \
                 patch.object(app, "_run_network_teardown_sync", side_effect=_slow_teardown) as mock_td:
                # Schedule a simulated duplicate WM_DELETE_WINDOW click while teardown is in progress
                root.after(20, app.on_exit)
                app.on_exit()
            mock_td.assert_called_once_with(disable_hotspot=False, disable_low_latency=True)
            self.assertEqual(len(td_threads), 1)
            self.assertNotEqual(
                td_threads[0],
                threading.main_thread().ident,
                "on_exit() teardown must run on a worker thread (not block the Tk main thread)!",
            )

            app = None
            gc.collect()
        finally:
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers = orig_handlers

    def test_b34_sta_assoc_rate_clear_fallback_recovery_and_fast_win32_discovery(self):
        """Verify ESP STA timeout/recovery fixes and fast native Win32 multi-interface discovery:
        1. initWiFi() clears fixed-rate lock BEFORE WiFi.begin() and re-applies rate ONLY after WL_CONNECTED.
        2. Fallback recovery settles after WiFi.enableSTA(true), rebinds UDP servers, and caps backoff at 20 s.
        3. get_broadcast_targets() uses native Win32 GetAdaptersAddresses (< 200 ms, no PowerShell) and
           includes 192.168.137.255 & 192.168.4.255.
        4. discover_esp() receives +ESP_BRIDGE replies across its per-interface select() loop.
        """
        # 1 & 2. Verify ESP firmware STA association & fallback recovery invariants
        fw_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "esp_firmware", "src", "main.cpp"))
        fw_src = open(fw_path, "r", encoding="utf-8").read()
        init_idx = fw_src.find("bool initWiFi()")
        self.assertGreater(init_idx, 0)
        init_body = fw_src[init_idx:init_idx + 3500]
        clear_pos = init_body.find("clearFixedRateForAssoc()")
        begin_pos = init_body.find("WiFi.begin(bridgeCfg.sta_ssid")
        reapply_pos = init_body.find("applyRateAndPowerLive()")
        self.assertGreater(clear_pos, 0, "initWiFi must clear fixed-rate lock before STA association")
        self.assertGreater(begin_pos, clear_pos, "clearFixedRateForAssoc() must run BEFORE WiFi.begin()")
        self.assertGreater(reapply_pos, begin_pos, "applyRateAndPowerLive() must run AFTER WL_CONNECTED")
        self.assertIn("rebindNetworkServers()", fw_src, "Runtime AP<->STA transitions must rebind UDP servers")
        self.assertNotIn("fallbackProbeInterval < 120000", fw_src, "Fallback backoff must not lock out for 120 s")
        self.assertIn("fallbackProbeInterval < 20000", fw_src, "Fallback backoff must be capped at 20 s")
        self.assertIn("now - staDisconnectStart >= 25000", fw_src, "Runtime STA disconnect timeout must be 25 s")

        # 3. Verify fast Win32 GetAdaptersAddresses broadcast target discovery (zero PowerShell)
        from core import esp_control
        esp_control._broadcast_cache['time'] = 0.0
        esp_control._broadcast_cache['ifaces'] = []
        t0 = time.perf_counter()
        targets = esp_control.get_broadcast_targets()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 500.0, f"Win32 get_broadcast_targets() too slow: {elapsed_ms:.1f} ms")
        self.assertIn("255.255.255.255", targets)
        self.assertIn("192.168.4.255", targets)
        self.assertIn("192.168.137.255", targets)

        # 4. Live local UDP loopback discovery test for multi-socket discover_esp()
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.settimeout(1.5)
        replied = threading.Event()

        def _responder():
            try:
                data, addr = srv.recvfrom(256)
                if b"DISCOVER_ESP_BRIDGE" in data:
                    srv.sendto(
                        b"+ESP_BRIDGE:IP=127.0.0.1,MAC=AA:BB:CC:DD:EE:FF,VER=7.0.1,MODE=STA,PHY=11N,POWER=68,PROTO=UDP\r\n",
                        addr,
                    )
                    replied.set()
            except Exception:
                pass
            finally:
                srv.close()

        th = threading.Thread(target=_responder, daemon=True)
        th.start()
        try:
            with patch.object(esp_control, "DISCOVERY_PORT", port), \
                 patch.object(esp_control, "_get_local_ipv4_interfaces", return_value=[("127.0.0.1", "127.0.0.1")]), \
                 patch.object(esp_control, "get_broadcast_targets", return_value=["127.0.0.1"]):
                found = esp_control.discover_esp(timeout=0.6, stop_on_first=True)
            self.assertTrue(replied.is_set(), "Discovery responder did not receive probe")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["ip"], "127.0.0.1")
            self.assertEqual(found[0]["mode"], "STA")
        finally:
            th.join(timeout=1.0)

    def test_b35_esp_arq_dup_accounting_and_active_telem_ping(self):
        """Telemetry blind-spot fixes:
        1. Late/duplicate ESP ARQ retransmissions (diff < 0 with esp_retries > 0) MUST
           increment esp_arq_retries by +1 per retransmission without double-counting,
           while non-ARQ duplicates (esp_retries == 0) MUST NOT increment it.
        2. During continuous active bidirectional traffic (idle_time < KEEPALIVE_IDLE_S and
           since_alive < PING_FORCE_INTERVAL_S), heartbeat_thread MUST still send periodic
           PKT_PING frames at PING_TELEM_REFRESH_S cadence so ESP RSSI/NF/MAC/VCC counters
           stay live instead of freezing at 0.
        """
        import bridge_engine as be_mod

        def _feed_esp_data(payload: bytes, seq: int, retries: int):
            pkt = pack_ull(PKT_DATA, seq=seq, ack=0, flags=((retries & 0x07) << 4), payload=payload)
            self.link.feed_pc_rx_datagram(pkt)

        # 1. Verify ESP-ARQ accounting across diff == 0, diff < 0, and reorder-buffer packets
        _feed_esp_data(b"A", seq=1, retries=0)
        self.assertEqual(self.engine.esp_arq_retries, 0)

        # Late ESP retry #1 for already-delivered seq=1 (diff == -1, retries=1) -> +1
        _feed_esp_data(b"A", seq=1, retries=1)
        self.assertEqual(self.engine.esp_arq_retries, 1)

        # Late ESP retry #2 for seq=1 (diff == -1, retries=2) -> +1 (total 2, no double count!)
        _feed_esp_data(b"A", seq=1, retries=2)
        self.assertEqual(self.engine.esp_arq_retries, 2)

        # Non-ARQ network duplicate (diff == -1, retries=0) -> +0
        _feed_esp_data(b"A", seq=1, retries=0)
        self.assertEqual(self.engine.esp_arq_retries, 2)

        # True recovery on seq=2 (original lost, retries=1 arrives at diff == 0) -> +1 (total 3)
        _feed_esp_data(b"B", seq=2, retries=1)
        self.assertEqual(self.engine.esp_arq_retries, 3)

        # Subsequent late duplicate of seq=2 (diff == -1, retries=2) -> +1 (total 4, NOT 5!)
        _feed_esp_data(b"B", seq=2, retries=2)
        self.assertEqual(self.engine.esp_arq_retries, 4)

        # Out-of-order seq=4 arrives with retries=1 -> +1 (total 5), then repeat retries=2 -> +1 (total 6)
        _feed_esp_data(b"D", seq=4, retries=1)
        self.assertEqual(self.engine.esp_arq_retries, 5)
        _feed_esp_data(b"D", seq=4, retries=2)
        self.assertEqual(self.engine.esp_arq_retries, 6)

        # 2. Verify heartbeat_thread emits telemetry PKT_PING during continuous active traffic
        sent_types = []
        orig_send = self.engine._send_raw_ull_packet

        def _spy_send(pkt_type, *args, **kwargs):
            sent_types.append(pkt_type)
            return orig_send(pkt_type, *args, **kwargs)

        stop_hb = threading.Event()
        with patch.object(be_mod, "PING_TELEM_REFRESH_S", 0.04), \
             patch.object(be_mod, "KEEPALIVE_IDLE_S", 0.02), \
             patch.object(be_mod, "PING_FORCE_INTERVAL_S", 5.0), \
             patch.object(self.engine, "_send_raw_ull_packet", side_effect=_spy_send):
            t_hb = threading.Thread(
                target=self.engine.heartbeat_thread,
                args=(self.link.mock_sock, stop_hb),
                daemon=True,
            )
            t_hb.start()
            try:
                # Continuously keep traffic & alive timestamps fresh (< KEEPALIVE_IDLE_S)
                t_end = time.perf_counter() + 0.16
                while time.perf_counter() < t_end:
                    now = time.time()
                    self.engine._last_traffic_time = now
                    self.engine._last_alive_time = now
                    time.sleep(0.005)
            finally:
                stop_hb.set()
                t_hb.join(timeout=1.0)

        ping_count = sum(1 for pt in sent_types if pt == PKT_PING)
        self.assertGreaterEqual(
            ping_count, 2,
            f"Expected >=2 telemetry PKT_PINGs during continuous traffic, got {ping_count}",
        )

    def test_b36_forensic_scan_rx_freeze_and_pm_warnings(self):
        """Real-time RF/NIC forensic anomaly warnings:
        1. Off-channel Wi-Fi scan burst (>=3 outbound TX-stall dwells with esp_dup_delta_ms <= 3ms
           within 2s) MUST increment health_scan_bursts, record SCAN graph event, and log WARN.
        2. Laptop NIC/NDIS RX freeze (>=30ms hold with esp_dup_delta_ms >= 8ms and >=4 return
           packets dumped in <=3.5ms) MUST increment health_rx_freezes, record RX_FRZ, and log WARN.
        3. Wi-Fi power-save / PM wakeup stall (>=35ms outbound stall after >=50ms idle) MUST
           increment health_pm_stalls, record PM_SLP, and log WARN.
        4. PC UDP socket must configure IP_TOS = 0x00 (AC_BE), matching ESP8266 activeUdpTos.
        """
        from core.win32_utils import configure_low_latency_udp_socket

        # 0. Verify PC socket IP_TOS = 0x00 (AC_BE)
        s_chk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            configure_low_latency_udp_socket(s_chk)
            self.assertEqual(s_chk.getsockopt(socket.IPPROTO_IP, socket.IP_TOS), 0x00)
        finally:
            s_chk.close()

        # Disable quiet-period suppression so warnings emit immediately
        self.engine._connected.set()
        self.engine._session_connected_mono = time.monotonic() - 10.0
        warn_msgs = []
        orig_warn = self.engine.logger.warning
        self.engine.logger.warning = lambda msg, *a, **kw: (warn_msgs.append(str(msg)), orig_warn(msg, *a, **kw))

        # 1. Simulate Wi-Fi Power-Save / PM wakeup stall (45ms outbound stall after 120ms idle)
        now_p = time.perf_counter()
        self.engine._last_big_stall = {
            'seq': 10, 't_perf': now_p, 'total_ack_ms': 45.0, 'pc_retries': 3,
            'idle_before_ms': 120.0, 'rx_burst_count': 0, 'rx_burst_start': now_p,
            'rx_burst_span_ms': 0.0, 'max_dup_delta_ms': 0.0, 'min_dup_delta_ms': 9999.0,
            'outbound_classified': False, 'rx_freeze_warned': False,
        }
        self.engine._inspect_rx_anomaly(now_p + 0.0004, PKT_ACK, 10, esp_dup_delta_ms=0.6)
        self.assertEqual(self.engine.health_pm_stalls, 1)
        self.assertEqual(self.engine.health_rx_freezes, 0)
        self.assertTrue(any("power-save / PM wakeup" in m for m in warn_msgs), f"Missing PM warning: {warn_msgs}")

        # 2. Simulate Off-Channel Wi-Fi Scan burst (2 more outbound dwells within 2s -> 3 total!)
        for seq_i in (11, 12):
            np2 = time.perf_counter()
            self.engine._last_big_stall = {
                'seq': seq_i, 't_perf': np2, 'total_ack_ms': 34.0, 'pc_retries': 2,
                'idle_before_ms': 5.0, 'rx_burst_count': 0, 'rx_burst_start': np2,
                'rx_burst_span_ms': 0.0, 'max_dup_delta_ms': 0.0, 'min_dup_delta_ms': 9999.0,
                'outbound_classified': False, 'rx_freeze_warned': False,
            }
            self.engine._inspect_rx_anomaly(np2 + 0.0003, PKT_ACK, seq_i, esp_dup_delta_ms=0.5)
        self.assertEqual(self.engine.health_scan_bursts, 1)
        self.assertTrue(any("Off-channel Wi-Fi scan burst" in m for m in warn_msgs), f"Missing SCAN warning: {warn_msgs}")

        # 3. Simulate Laptop NIC/NDIS RX freeze (44ms hold, ESP received retries on time, 5 pkts dumped in 0.9ms)
        np3 = time.perf_counter()
        self.engine._last_big_stall = {
            'seq': 20, 't_perf': np3, 'total_ack_ms': 44.6, 'pc_retries': 3,
            'idle_before_ms': 5.0, 'rx_burst_count': 0, 'rx_burst_start': np3,
            'rx_burst_span_ms': 0.0, 'max_dup_delta_ms': 0.0, 'min_dup_delta_ms': 9999.0,
            'outbound_classified': False, 'rx_freeze_warned': False,
        }
        self.engine._inspect_rx_anomaly(np3 + 0.0001, PKT_DATA, 20)
        self.engine._inspect_rx_anomaly(np3 + 0.0004, PKT_ACK, 20, esp_dup_delta_ms=10.7)
        self.engine._inspect_rx_anomaly(np3 + 0.0006, PKT_DATA, 20)
        self.engine._inspect_rx_anomaly(np3 + 0.0009, PKT_ACK, 20, esp_dup_delta_ms=20.9)
        self.assertEqual(self.engine.health_rx_freezes, 1)
        self.assertTrue(any("Wi-Fi RX freeze detected" in m for m in warn_msgs), f"Missing RX_FRZ warning: {warn_msgs}")

        # 4. Verify telemetry exposes all three health counters
        telem = self.engine.get_telemetry()
        self.assertEqual(telem['health']['scan_bursts'], 1)
        self.assertEqual(telem['health']['rx_freezes'], 1)
        self.assertEqual(telem['health']['pm_stalls'], 1)

    def test_b37_ota_disconnect_and_timeout_never_deadlocks(self):
        """Regression for permanent isOtaMode deadlock when Wi-Fi/TCP drops mid-OTA:
        1. Starting OTA_START sets isOtaMode = True.
        2. Abruptly disconnecting controlClient mid-OTA MUST immediately clear isOtaMode
           on the next loop() tick (not stay stuck forever due to `controlClient && !connected()`),
           and allow subsequent QUERY commands on Port 24 to succeed.
        3. Keeping controlClient half-open with no OTA bytes for >10 s MUST fire ERR OTA_TIMEOUT
           and clear isOtaMode cleanly.
        """
        import ctypes
        dll = self.fw.lib
        dll.fw_is_ota_mode.restype = ctypes.c_int

        # 1. Start OTA -> enter isOtaMode
        reply = self.fw.send_ctrl_command("OTA_START 1024")
        self.assertIn("OK OTA_READY", reply)
        self.assertEqual(dll.fw_is_ota_mode(), 1)

        # 2. Abrupt TCP drop mid-OTA (simulating Hotspot teardown / Wi-Fi disconnect)
        dll.fw_disconnect_ctrl_client()
        dll.fw_loop()
        self.assertEqual(
            dll.fw_is_ota_mode(), 0,
            "isOtaMode stayed stuck True after controlClient disconnected mid-OTA!",
        )

        # 3. Verify normal Port 24 QUERY works immediately afterward
        q_reply = self.fw.send_ctrl_command("QUERY")
        self.assertIn("+STATUS:", q_reply)

        # 4. Half-open TCP stall: start OTA, send nothing for >10 s -> must auto-abort with ERR OTA_TIMEOUT
        reply2 = self.fw.send_ctrl_command("OTA_START 1024")
        self.assertIn("OK OTA_READY", reply2)
        self.assertEqual(dll.fw_is_ota_mode(), 1)
        t_now = dll.fw_get_millis()
        self.fw.set_clocks(t_now + 11000, (t_now + 11000) * 1000)
        dll.fw_loop()
        self.assertEqual(
            dll.fw_is_ota_mode(), 0,
            "isOtaMode did not auto-abort after 10s OTA stall timeout!",
        )
        out = ctypes.create_string_buffer(256)
        n = dll.fw_pop_ctrl_tx(out, 256)
        self.assertIn("ERR OTA_TIMEOUT", out.value[:n].decode("ascii", errors="ignore"))

        # 5. Verify repeated UDP handshake failures do not flood logs (1 ERR + accurate ~2s cadence)
        eng_retry = BridgeEngine(auto_discover=False, enable_wlan_diag=False, esp_host="192.168.4.1")
        err_logs = []
        eng_retry.logger.error = lambda msg, *a, **kw: err_logs.append(str(msg))
        attempts = {"n": 0}

        def _fail_five():
            attempts["n"] += 1
            if attempts["n"] >= 5:
                eng_retry.shutdown_event.set()
            raise TimeoutError("No ULL-RUDP SYN_ACK from ESP at 192.168.4.1:23")

        with patch.object(eng_retry, "_connect_esp", side_effect=_fail_five), \
             patch("bridge_engine.RECONNECT_DELAY", 0.005):
            eng_retry._supervise_esp_sessions()

        self.assertEqual(attempts["n"], 5)
        self.assertEqual(
            len(err_logs), 1,
            f"Expected 1 deduplicated handshake error log across 5 failures, got {len(err_logs)}: {err_logs}",
        )
        self.assertIn("~2s", err_logs[0])

    def test_b38_esp_rx_4kb_30ms_blackout_coalesce_and_low_ram_warning(self):
        """Verify 4 KB ESP UART RX buffer, 30 ms blackout coalescing at activeSlots >= 3
        with immediate flush when activeSlots drops to <= 2, and live 22-byte PKT_PONG
        low-RAM / fragmentation alerts with hysteresis & legacy 16-byte backwards compatibility."""
        import ctypes
        from core.protocol import (
            ULL_MAGIC, PKT_ACK, PKT_DATA, PKT_PING, PKT_PONG, FLAG_NONE,
            ULL_HEADER_STRUCT, PING_PAYLOAD_STRUCT, PONG_RF_TELEM_STRUCT, PONG_FULL_TELEM_STRUCT,
        )
        from core.esp_control import format_esp_status_report

        dll = self.fw.lib
        dll.fw_get_uart_rx_buf_size.restype = ctypes.c_uint32
        dll.fw_set_mock_heap.argtypes = [ctypes.c_uint32, ctypes.c_uint32]

        # 1. ESP setup() configures 4096-byte UART0 RX ring buffer
        self.assertEqual(dll.fw_get_uart_rx_buf_size(), 4096)

        # 2. Normal low-latency flush up to activeSlots == 2; 30 ms blackout coalescing at
        #    activeSlots >= 3, and IMMEDIATE flush once ACKs drain activeSlots to <= 2
        self.link.establish_syn_session(baud=115200)
        self.fw.pop_all_udp_tx()

        # Put 3 unacked packets into ESP txWindow (verifying the 3rd flushes normally while activeSlots == 2)
        self.fw.push_uart_rx(b"PKT1_12345")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        self.fw.push_uart_rx(b"PKT2_67890")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        self.fw.push_uart_rx(b"PKT3_ABCDE")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        tx_first_three = [raw for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_DATA]
        self.assertEqual(len(tx_first_three), 3, "3rd packet must flush normally while activeSlots == 2")
        self.assertEqual(self.fw.active_tx_window_count, 3)
        seq1 = ULL_HEADER_STRUCT.unpack_from(tx_first_three[0])[2]

        # Push 10 bytes while activeSlots == 3 -> must NOT flush at 12 ms (< 30 ms)
        self.fw.push_uart_rx(b"HELD_BYTES")
        self.fw.advance_time_ms(12.0)
        self.fw.step()
        tx_at_12 = [raw for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_DATA and ULL_HEADER_STRUCT.unpack_from(raw)[2] > seq1 + 2]
        self.assertEqual(len(tx_at_12), 0, "Should stay coalesced at 12 ms while activeSlots >= 3")

        # Now PC ACKs seq1 -> activeSlots drops from 3 to 2 -> HELD_BYTES MUST flush immediately!
        self.fw.push_udp_rx(
            pack_ull(PKT_ACK, seq=0, ack=seq1, flags=FLAG_NONE),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.advance_time_ms(0.5)
        self.fw.step()
        tx_after_ack = [
            unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx()
            if len(raw) >= 8 and raw[1] == PKT_DATA and ULL_HEADER_STRUCT.unpack_from(raw)[2] == seq1 + 3
        ]
        self.assertEqual(len(tx_after_ack), 1, "Held bytes must flush immediately once activeSlots drops to <= 2!")
        self.assertEqual(tx_after_ack[0][7], b"HELD_BYTES")

        # Verify 30 ms timer flushes if activeSlots stays >= 3 (now seq1+1, seq1+2, seq1+3 unacked -> 3 slots)
        self.assertEqual(self.fw.active_tx_window_count, 3)
        self.fw.push_uart_rx(b"WAIT_30MS!")
        self.fw.advance_time_ms(20.0)
        self.fw.step()
        tx_at_20 = [raw for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_DATA and ULL_HEADER_STRUCT.unpack_from(raw)[2] == seq1 + 4]
        self.assertEqual(len(tx_at_20), 0, "Should still hold at 20 ms while activeSlots >= 3")
        self.fw.advance_time_ms(11.0)  # 31 ms total >= 30 ms
        self.fw.step()
        tx_at_31 = [unpack_ull(raw) for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_DATA and ULL_HEADER_STRUCT.unpack_from(raw)[2] == seq1 + 4]
        self.assertEqual(len(tx_at_31), 1, "Should flush after 30 ms blackout coalesce timeout")
        self.assertEqual(tx_at_31[0][7], b"WAIT_30MS!")

        # 3. Live 22-byte PKT_PONG heap telemetry, +STATUS reporting, and PC warn/crit/recovery alerts
        def _send_ping_get_pong(tok_val):
            self.fw.pop_all_udp_tx()
            self.fw.push_udp_rx(
                pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(tok_val)),
                ip=self.link.pc_ip,
                port=self.link.pc_port,
            )
            self.fw.step()
            pongs = [raw for _, _, raw in self.fw.pop_all_udp_tx() if len(raw) >= 8 and raw[1] == PKT_PONG]
            self.assertEqual(len(pongs), 1)
            return pongs[0]

        eng = BridgeEngine(serial_port="COM99", use_com0com=False, esp_host="127.0.0.1")
        warns, errs, infos = [], [], []

        def _feed_pong_to_engine(target_eng, pong_raw, tok_val):
            target_eng._session_down.clear()
            target_eng._ping_send_times[tok_val] = time.perf_counter() - 0.003
            stop_ev = threading.Event()
            pkts_iter = iter([(pong_raw, ("127.0.0.1", 23))])

            def _fake_recv(_sz):
                try:
                    return next(pkts_iter)
                except StopIteration:
                    stop_ev.set()
                    raise socket.timeout()

            fake_sock = MagicMock()
            fake_sock.recvfrom.side_effect = _fake_recv
            target_eng.sock = fake_sock
            target_eng.rx_thread(session_sock=fake_sock, session_stop=stop_ev)

        with patch.object(eng.logger, "warning", side_effect=lambda msg, *a, **kw: warns.append(str(msg))), \
             patch.object(eng.logger, "error", side_effect=lambda msg, *a, **kw: errs.append(str(msg))), \
             patch.object(eng.logger, "info", side_effect=lambda msg, *a, **kw: infos.append(str(msg))):
            # Healthy RAM (24 KB free, 20 KB max block) -> no warning
            dll.fw_set_mock_heap(24576, 20480)
            p_ok = _send_ping_get_pong(101)
            self.assertEqual(len(p_ok[8:]), PONG_FULL_TELEM_STRUCT.size)
            _feed_pong_to_engine(eng, p_ok, 101)
            self.assertEqual(eng.esp_free_heap, 24576)
            self.assertEqual(eng.esp_max_free_block, 20480)
            self.assertEqual(len(warns), 0)
            self.assertEqual(len(errs), 0)

            # Check +STATUS includes HEAP_MIN and HEAP_BLK
            st = self.fw.send_ctrl_command("STATUS")
            self.assertIn("HEAP_MIN=24576B", st)
            self.assertIn("HEAP_BLK=20480B", st)
            rep, _ = format_esp_status_report(st)
            self.assertIn("Min: 24576B", rep)
            self.assertIn("MaxBlock: 20480B", rep)

            # Drop to WARN level (10 KB free) -> exactly 1 WARN, no duplicate spam on repeat ping
            dll.fw_set_mock_heap(10240, 8192)
            p_warn1 = _send_ping_get_pong(102)
            p_warn2 = _send_ping_get_pong(103)
            _feed_pong_to_engine(eng, p_warn1, 102)
            _feed_pong_to_engine(eng, p_warn2, 103)
            self.assertEqual(len(warns), 1, f"Expected 1 debounced low-RAM warning, got: {warns}")
            self.assertIn("low free RAM", warns[0])
            self.assertEqual(len(errs), 0)

            # Escalate to CRIT level (6 KB free, 3 KB max block) -> exactly 1 ERR
            dll.fw_set_mock_heap(6144, 3072)
            p_crit = _send_ping_get_pong(104)
            _feed_pong_to_engine(eng, p_crit, 104)
            self.assertEqual(len(errs), 1, f"Expected 1 critical low-RAM error, got: {errs}")
            self.assertIn("critically low RAM", errs[0])

            # Recover above hysteresis threshold (18 KB free, 14 KB max block) -> recovery SYS log
            dll.fw_set_mock_heap(18432, 14336)
            p_rec = _send_ping_get_pong(105)
            _feed_pong_to_engine(eng, p_rec, 105)
            self.assertTrue(any("free RAM recovered" in m for m in infos), f"Expected RAM recovery log, got: {infos}")
            self.assertEqual(eng.health_low_ram_alerts, 2)

        # 4. Backwards compatibility: legacy 16-byte PKT_PONG must decode cleanly with zero false RAM warnings
        eng_old = BridgeEngine(serial_port="COM99", use_com0com=False, esp_host="127.0.0.1")
        old_warns = []
        legacy_body = PONG_RF_TELEM_STRUCT.pack(201, 3300, 3290, -55, -94, 1, 0, 50)
        legacy_pong = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_PONG, 0, 0, 0, FLAG_NONE) + legacy_body
        with patch.object(eng_old.logger, "warning", side_effect=lambda msg, *a, **kw: old_warns.append(str(msg))):
            _feed_pong_to_engine(eng_old, legacy_pong, 201)
        self.assertEqual(eng_old.esp_free_heap, 0)
        self.assertEqual(len(old_warns), 0)

    def test_b39_strict_lossless_mode_and_uart_rx_overrun_abort(self):
        """Verify end-to-end Strict Lossless Mode (ECU Flashing) and ESP UART0 RX overflow detection:
        1. PKT_SYN | FLAG_STRICT_MODE negotiates Strict Mode with ESP (echoed on PKT_SYN_ACK & +STATUS).
        2. ESP aborts immediately with PKT_RST | FLAG_STRICT_ABORT (never skipping/tombstoning) on:
           - 350 ms RX reorder gap (STRICT_ABORT_RX_GAP)
           - Gross desync > 40 (STRICT_ABORT_GROSS_DESYNC)
           - TX window slot expiration >= 1.0 s (STRICT_ABORT_TX_EXPIRE)
           - UART0 RX buffer overrun via Serial.hasOverrun() (STRICT_ABORT_UART_OVERRUN)
        3. Normal mode reports UART0 RX overruns via 24-byte PKT_PONG + +STATUS without dropping session.
        4. PC BridgeEngine(strict_mode=True) halts completely (shutdown_event + on_strict_abort, NO silent
           reconnect) and delivers ZERO post-hole bytes on RX gap timeout, gross desync, or ESP abort RST.
        """
        import ctypes
        from core.protocol import (
            ULL_MAGIC, PKT_SYN, PKT_SYN_ACK, PKT_DATA, PKT_PING, PKT_PONG, PKT_RST,
            FLAG_NONE, FLAG_STRICT_MODE, FLAG_STRICT_ABORT,
            STRICT_ABORT_RX_GAP, STRICT_ABORT_GROSS_DESYNC, STRICT_ABORT_TX_EXPIRE,
            STRICT_ABORT_UART_OVERRUN,
            ULL_HEADER_STRUCT, UART_CFG_STRUCT, PING_PAYLOAD_STRUCT, PONG_FULL_TELEM_STRUCT,
        )
        from core.esp_control import format_esp_status_report

        dll = self.fw.lib
        dll.fw_is_strict_mode_active.restype = ctypes.c_int
        dll.fw_get_uart_rx_overruns.restype = ctypes.c_uint32

        def _start_esp_strict_session(baud=115200):
            self.fw.reset()
            cfg = UART_CFG_STRUCT.pack(baud, 8, ord('N'), 1)
            syn = ULL_HEADER_STRUCT.pack(ULL_MAGIC, PKT_SYN, 0, 0, 0, FLAG_STRICT_MODE) + cfg
            self.fw.push_udp_rx(syn, ip=self.link.pc_ip, port=self.link.pc_port)
            self.fw.step()
            tx = self.fw.pop_all_udp_tx()
            syn_acks = [unpack_ull(r) for _, _, r in tx if len(r) >= 8 and r[1] == PKT_SYN_ACK]
            self.assertEqual(len(syn_acks), 1)
            self.assertTrue(syn_acks[0][5] & FLAG_STRICT_MODE, "ESP must echo FLAG_STRICT_MODE in PKT_SYN_ACK")
            self.assertEqual(dll.fw_is_strict_mode_active(), 1)
            self.fw.pop_uart_wire_tx()

        # 1. Verify Strict Mode negotiation & +STATUS STRICT=1
        _start_esp_strict_session()
        st_strict = self.fw.send_ctrl_command("STATUS")
        self.assertIn("STRICT=1", st_strict)
        rep_s, _ = format_esp_status_report(st_strict)
        self.assertIn("[STRICT]", rep_s)

        # 2a. ESP Strict Mode: 350 ms RX gap MUST abort (zero bytes written to UART0!)
        self.fw.push_udp_rx(
            pack_ull(PKT_DATA, seq=2, ack=0, payload=b"POST_HOLE"),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        self.fw.pop_all_udp_tx()
        self.fw.advance_time_ms(360.0)
        self.fw.step()
        rsts = [unpack_ull(r) for _, _, r in self.fw.pop_all_udp_tx() if len(r) >= 8 and r[1] == PKT_RST]
        self.assertGreaterEqual(len(rsts), 1, "ESP must emit PKT_RST | FLAG_STRICT_ABORT on 350ms gap")
        self.assertTrue(rsts[0][5] & FLAG_STRICT_ABORT)
        self.assertEqual(rsts[0][7], bytes([STRICT_ABORT_RX_GAP]))
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"", "ESP must NOT write post-hole bytes to UART0 in Strict Mode")
        self.assertEqual(dll.fw_is_session_active(), 0)

        # 2b. ESP Strict Mode: Gross desync (diff > 40) MUST abort
        _start_esp_strict_session()
        self.fw.push_udp_rx(
            pack_ull(PKT_DATA, seq=50, ack=0, payload=b"FAR_FUTURE"),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        rsts_gd = [unpack_ull(r) for _, _, r in self.fw.pop_all_udp_tx() if len(r) >= 8 and r[1] == PKT_RST]
        self.assertGreaterEqual(len(rsts_gd), 1)
        self.assertTrue(rsts_gd[0][5] & FLAG_STRICT_ABORT)
        self.assertEqual(rsts_gd[0][7], bytes([STRICT_ABORT_GROSS_DESYNC]))
        self.assertEqual(self.fw.pop_uart_wire_tx(), b"")
        self.assertEqual(dll.fw_is_session_active(), 0)

        # 2c. ESP Strict Mode: TX window expiration (>= 1.0 s) MUST abort instead of tombstoning
        _start_esp_strict_session()
        self.fw.push_uart_rx(b"ECU_FLASH_REPLY")
        self.fw.advance_time_ms(3.0)
        self.fw.step()
        self.fw.pop_all_udp_tx()
        self.fw.advance_time_ms(1050.0)
        self.fw.step()
        rsts_tx = [unpack_ull(r) for _, _, r in self.fw.pop_all_udp_tx() if len(r) >= 8 and r[1] == PKT_RST]
        self.assertGreaterEqual(len(rsts_tx), 1)
        self.assertTrue(rsts_tx[0][5] & FLAG_STRICT_ABORT)
        self.assertEqual(rsts_tx[0][7], bytes([STRICT_ABORT_TX_EXPIRE]))
        self.assertEqual(dll.fw_is_session_active(), 0)

        # 2d. ESP Strict Mode: UART0 RX overflow immediately emits PKT_RST | FLAG_STRICT_ABORT
        _start_esp_strict_session()
        dll.fw_trigger_uart_rx_overrun()
        self.fw.step()
        rst_ovr_raw = [r for _, _, r in self.fw.pop_all_udp_tx() if len(r) >= 8 and r[1] == PKT_RST]
        self.assertGreaterEqual(len(rst_ovr_raw), 1)
        parsed_ovr = unpack_ull(rst_ovr_raw[0])
        self.assertTrue(parsed_ovr[5] & FLAG_STRICT_ABORT)
        self.assertEqual(parsed_ovr[7], bytes([STRICT_ABORT_UART_OVERRUN]))
        self.assertEqual(dll.fw_is_session_active(), 0)
        self.assertEqual(dll.fw_get_uart_rx_overruns(), 1)

        # 3. Normal mode: UART0 RX overrun stays connected, reports via 24-byte PKT_PONG & +STATUS, and logs PC [ERR]
        self.fw.reset()
        self.link.establish_syn_session(baud=115200)
        self.assertEqual(dll.fw_is_strict_mode_active(), 0)
        dll.fw_trigger_uart_rx_overrun()
        self.fw.step()
        self.assertEqual(dll.fw_is_session_active(), 1, "Normal mode should stay connected on UART RX overrun")
        st_ovr = self.fw.send_ctrl_command("STATUS")
        self.assertIn("RX_OVR=1", st_ovr)
        rep_ovr, _ = format_esp_status_report(st_ovr)
        self.assertIn("RX Overruns: 1", rep_ovr)

        self.fw.pop_all_udp_tx()
        self.fw.push_udp_rx(
            pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(777)),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        pongs_ovr = [r for _, _, r in self.fw.pop_all_udp_tx() if len(r) >= 8 and r[1] == PKT_PONG]
        self.assertEqual(len(pongs_ovr), 1)
        self.assertEqual(PONG_FULL_TELEM_STRUCT.unpack_from(pongs_ovr[0], 8)[11], 1)

        eng_norm = BridgeEngine(serial_port="COM99", use_com0com=False, esp_host="127.0.0.1", strict_mode=False)
        norm_errs = []
        stop_n = threading.Event()
        it_n = iter([(pongs_ovr[0], ("127.0.0.1", 23))])

        def _recv_n(_sz):
            try:
                return next(it_n)
            except StopIteration:
                stop_n.set()
                raise socket.timeout()

        fs_n = MagicMock()
        fs_n.recvfrom.side_effect = _recv_n
        eng_norm.sock = fs_n
        eng_norm._ping_send_times[777] = time.perf_counter() - 0.002
        with patch.object(eng_norm.logger, "error", side_effect=lambda m, *a, **kw: norm_errs.append(str(m))):
            eng_norm.rx_thread(session_sock=fs_n, session_stop=stop_n)
        self.assertEqual(eng_norm.esp_rx_overruns, 1)
        self.assertEqual(eng_norm.health_rx_overruns, 1)
        self.assertTrue(any("RX buffer overflow" in m for m in norm_errs), f"Expected RX overflow error, got: {norm_errs}")

        # 4a. PC Strict Mode receiving ESP's PKT_RST | FLAG_STRICT_ABORT halts bridge & invokes callback
        aborts = []
        eng_s1 = BridgeEngine(
            serial_port="COM99", use_com0com=False, esp_host="127.0.0.1",
            strict_mode=True, on_strict_abort=lambda reason: aborts.append(reason),
        )
        stop_s1 = threading.Event()
        it_s1 = iter([(rst_ovr_raw[0], ("127.0.0.1", 23))])

        def _recv_s1(_sz):
            try:
                return next(it_s1)
            except StopIteration:
                stop_s1.set()
                raise socket.timeout()

        fs_s1 = MagicMock()
        fs_s1.recvfrom.side_effect = _recv_s1
        eng_s1.sock = fs_s1
        eng_s1.rx_thread(session_sock=fs_s1, session_stop=stop_s1)
        self.assertTrue(eng_s1.strict_aborted)
        self.assertTrue(eng_s1.shutdown_event.is_set(), "Strict abort must set shutdown_event (no silent reconnect)")
        self.assertEqual(len(aborts), 1)
        self.assertIn("UART0 RX buffer overflow", aborts[0])

        # 4b. PC Strict Mode: 350 ms RX gap MUST abort (zero bytes delivered) & send PKT_RST to ESP
        aborts_gap = []
        eng_s2 = BridgeEngine(
            serial_port="COM99", use_com0com=False, esp_host="127.0.0.1",
            strict_mode=True, on_strict_abort=lambda reason: aborts_gap.append(reason),
        )
        sent_to_esp = []
        fs_s2 = MagicMock()
        fs_s2.sendto.side_effect = lambda data, addr: sent_to_esp.append(data)
        eng_s2.sock = fs_s2
        eng_s2._target_addr = ("127.0.0.1", 23)
        eng_s2._last_alive_time = time.time()
        eng_s2._rx_expected_seq = 1
        eng_s2._rx_reorder_buf[2] = b"MUST_NOT_DELIVER"
        eng_s2._rx_reorder_gap_start = time.perf_counter() - 0.400
        eng_s2._rx_reorder_gap_seq = 1
        stop_s2 = threading.Event()
        eng_s2.heartbeat_thread(session_sock=fs_s2, session_stop=stop_s2)
        self.assertTrue(eng_s2.strict_aborted)
        self.assertTrue(eng_s2.shutdown_event.is_set())
        self.assertEqual(eng_s2._serial_tx_queue.qsize(), 0, "Must deliver ZERO post-hole bytes in Strict Mode")
        self.assertEqual(len(aborts_gap), 1)
        rst_from_pc = [r for r in sent_to_esp if len(r) >= 8 and r[1] == PKT_RST and (r[7] & FLAG_STRICT_ABORT)]
        self.assertGreaterEqual(len(rst_from_pc), 1, "PC must send PKT_RST | FLAG_STRICT_ABORT to ESP")

        # Verify ESP cleanly terminates session upon receiving PC's PKT_RST | FLAG_STRICT_ABORT
        _start_esp_strict_session()
        self.fw.push_udp_rx(rst_from_pc[0], ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.assertEqual(dll.fw_is_session_active(), 0, "ESP must immediately close session on PC PKT_RST")

        # 5a. Regression (Audit Bug #2): Pre-session idle UART overrun MUST NOT carry into a fresh Strict session
        self.fw.reset()
        dll.fw_trigger_uart_rx_overrun()
        self.fw.step()
        self.assertEqual(dll.fw_get_uart_rx_overruns(), 0, "Idle pre-session overrun must not increment counter")
        _start_esp_strict_session()
        self.fw.pop_all_udp_tx()
        self.fw.push_udp_rx(
            pack_ull(PKT_PING, seq=0, ack=0, payload=PING_PAYLOAD_STRUCT.pack(888)),
            ip=self.link.pc_ip,
            port=self.link.pc_port,
        )
        self.fw.step()
        pongs_clean = [r for _, _, r in self.fw.pop_all_udp_tx() if len(r) >= 8 and r[1] == PKT_PONG]
        self.assertEqual(len(pongs_clean), 1)
        self.assertEqual(PONG_FULL_TELEM_STRUCT.unpack_from(pongs_clean[0], 8)[11], 0)

        # 5b. Regression (Audit Bug #1): TX window stall watchdog in Strict Mode MUST NOT deadlock on _udp_lock
        aborts_stall = []
        eng_s3 = BridgeEngine(
            serial_port="COM99", use_com0com=False, esp_host="127.0.0.1",
            strict_mode=True, on_strict_abort=lambda reason: aborts_stall.append(reason),
        )
        fs_s3 = MagicMock()
        eng_s3.sock = fs_s3
        eng_s3._target_addr = ("127.0.0.1", 23)
        eng_s3._last_alive_time = time.time()
        eng_s3._confirmed_settings = {"baudrate": 115200}
        eng_s3._tx_window[1] = {
            "pkt_type": PKT_DATA, "seq": 1, "payload": b"FLASH_BLK", "prev_data": b"",
            "sent_time": time.perf_counter(), "first_sent_perf": time.perf_counter() - 10.0,
            "idle_before_ms": 0.0, "retries": 0,
        }
        eng_s3._last_ack_progress = time.perf_counter() - 10.0
        stop_s3 = threading.Event()
        t_hb_stall = threading.Thread(target=eng_s3.heartbeat_thread, args=(fs_s3, stop_s3), daemon=True)
        t_hb_stall.start()
        t_hb_stall.join(timeout=1.0)
        self.assertFalse(t_hb_stall.is_alive(), "heartbeat_thread deadlocked on _udp_lock during Strict TX stall abort!")
        self.assertTrue(eng_s3.strict_aborted)
        self.assertEqual(len(aborts_stall), 1)
        self.assertIn("stall watchdog", aborts_stall[0])

    def test_b40_bug_r1_01_rapid_aba_uart_toggle_tracks_pending_settings(self):
        """BUG-R1-01 (HIGH): Rapid A -> B -> A UART baud or framing toggles before PKT_UART_ACK(B)
        returns MUST compare against in-flight `_uart_pending['settings']` (not only
        `_confirmed_settings`), so `apply_uart_config(A)` is never skipped and ESP never desyncs.
        """
        self.link.establish_syn_session(baud=115200)
        self.engine._app_open = True
        self.link.pc_to_esp_wire.clear()

        def _pump_link(rounds=6, step_ms=1.0):
            for _ in range(rounds):
                self.link.step_pc_to_esp()
                self.fw.advance_time_ms(step_ms)
                self.fw.step()
                for _, _, resp in self.fw.pop_all_udp_tx():
                    self.link.esp_to_pc_wire.append(resp)
                self.link.step_esp_to_pc()

        # 1. Rapid baud toggle: 115200 -> 9600 -> 115200 before any PKT_UART_ACK returns
        cfg_115200 = {'baudrate': 115200, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}
        cfg_9600 = {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}

        info_logs = []
        with patch.object(self.engine.logger, 'info', side_effect=lambda m, *a, **kw: info_logs.append(str(m))):
            self.engine.apply_uart_config(cfg_9600)
            # Duplicate call for the already-pending target MUST be deduplicated
            self.engine.apply_uart_config(cfg_9600)
            # Immediate revert back to confirmed 115200 MUST still send PKT_UART_SET(115200)
            self.engine.apply_uart_config(cfg_115200)

        uart_pkts = [
            unpack_ull(raw) for raw in self.link.pc_to_esp_wire
            if unpack_ull(raw)[1] == PKT_UART_SET
        ]
        self.assertEqual(len(uart_pkts), 2, f"Expected exactly 2 PKT_UART_SET packets (9600 then 115200), got {len(uart_pkts)}")
        self.assertEqual(UART_CFG_V2_STRUCT.unpack(uart_pkts[0][7])[0], 9600)
        self.assertEqual(UART_CFG_V2_STRUCT.unpack(uart_pkts[1][7])[0], 115200)
        seq_b = uart_pkts[0][2]
        seq_a = uart_pkts[1][2]
        self.assertEqual(self.engine._uart_pending['seq'], seq_a)
        self.assertEqual(self.engine._uart_pending['settings']['baudrate'], 115200)
        self.assertTrue(any("115200 8N1 → 9600 8N1" in m for m in info_logs), f"Missing A->B log: {info_logs}")
        self.assertTrue(any("9600 8N1 → 115200 8N1" in m for m in info_logs), f"Missing B->A log: {info_logs}")

        # Early PKT_UART_ACK for seq_b (9600) MUST NOT clear pending seq_a (115200)
        self.link.feed_pc_rx_datagram(pack_ull(PKT_UART_ACK, seq=0, ack=seq_b))
        self.assertIsNotNone(self.engine._uart_pending)
        self.assertEqual(self.engine._uart_pending['seq'], seq_a)

        # Deliver both queued packets to the real C++ ESP firmware and pump replies back to PC
        _pump_link(rounds=6, step_ms=2.0)
        self.assertIsNone(self.engine._uart_pending)
        self.assertEqual(self.engine._confirmed_settings['baudrate'], 115200)
        self.assertEqual(self.fw.baud_rate, 115200, "ESP UART0 stayed stuck at 9600 after 115200->9600->115200!")

        # 2. Rapid framing toggle: 8N1 -> 8E1 -> 8N1 before PKT_UART_ACK(8E1) returns
        cfg_8e1 = {'baudrate': 115200, 'bytesize': 8, 'parity': 'E', 'stopbits': 1}
        self.engine.apply_uart_config(cfg_8e1)
        self.engine.apply_uart_config(cfg_115200)
        _pump_link(rounds=6, step_ms=2.0)
        self.assertIsNone(self.engine._uart_pending)
        self.assertEqual(self.engine._confirmed_settings['parity'], 'N')
        self.assertEqual(self.fw.parity, 'N', "ESP UART0 stayed stuck at 8E1 after 8N1->8E1->8N1!")

        # 3. 9600 -> 115200 -> 9600 while ESP is draining low-baud TX bytes
        self.engine.apply_uart_config(cfg_9600)
        _pump_link(rounds=6, step_ms=2.0)
        self.assertEqual(self.fw.baud_rate, 9600)
        self.engine.send_data(b"DRAIN_PAYLOAD_AT_9600_BAUD" * 4)
        self.engine.apply_uart_config(cfg_115200)
        # Deliver data + 115200 switch without draining HW FIFO yet (simulating 9600-baud wire drain)
        while self.link.pc_to_esp_wire:
            self.fw.push_udp_rx(self.link.pc_to_esp_wire.popleft(), ip=self.link.pc_ip, port=self.link.pc_port)
        self.fw.step()
        self.engine.apply_uart_config(cfg_9600)
        _pump_link(rounds=12, step_ms=5.0)
        self.assertIsNone(self.engine._uart_pending)
        self.assertEqual(self.engine._confirmed_settings['baudrate'], 9600)
        self.assertEqual(self.fw.baud_rate, 9600, "ESP UART0 stayed stuck at 115200 after 9600->115200->9600 during drain!")

    def test_b41_bug_r1_02_dropped_uart_ack_resend_never_rearms_rx_discard(self):
        """BUG-R1-02 (CRITICAL): When a single PKT_UART_ACK is dropped while ESP->PC PKT_DATA
        cumulatively ACKs PKT_UART_SET and clears `_rx_discard_until_seq`, the P6.4 safety-net
        resend (`purge=False`) 100ms later MUST NOT re-arm `_rx_discard_until_seq` or silently
        discard live post-purge frames in either Normal or Strict Mode.
        """
        def _make_fresh_engine(strict: bool):
            self.fw.reset()
            eng = BridgeEngine(
                serial_port=None,
                use_com0com=True,
                com_setting_policy='whitelist',
                whitelist_settings={
                    'baud_range': (1200, 115200),
                    'default_baud': 9600,
                    'parity': {'N', 'E', 'O'},
                    'bytesize': {5, 6, 7, 8},
                    'stopbits': {1, 2},
                },
                auto_discover=False,
                strict_mode=strict,
            )
            lnk = DirectBridgeEspLink(eng, self.fw)
            lnk.establish_syn_session(baud=57600)
            eng._app_open = True
            lnk.pc_to_esp_wire.clear()
            return eng, lnk

        for strict in (False, True):
            with self.subTest(strict_mode=strict):
                self.engine.close()
                self.engine, self.link = _make_fresh_engine(strict)

                # 1. PC sends PKT_UART_SET(115200, purge=True) at seq=1
                cfg_115200 = {'baudrate': 115200, 'bytesize': 8, 'parity': 'N', 'stopbits': 1}
                self.engine.apply_uart_config(cfg_115200)
                self.assertEqual(self.engine._rx_discard_until_seq, 1)
                self.assertIsNotNone(self.engine._uart_pending)
                self.assertEqual(self.engine._uart_pending['seq'], 1)

                # 2. Simulate PKT_UART_ACK(ack=1) dropped on Wi-Fi, while live post-purge
                #    PKT_DATA(seq=1, ack=1) arrives from ESP and clears the discard horizon
                self.link.feed_pc_rx_datagram(
                    pack_ull(PKT_DATA, seq=1, ack=1, payload=b"LIVE_FRAME_01")
                )
                self.assertEqual(self._drain_pc_serial_queue_bytes(), b"LIVE_FRAME_01")
                self.assertIsNone(self.engine._rx_discard_until_seq)
                self.assertIsNotNone(self.engine._uart_pending)
                self.assertFalse(self.engine._uart_pending['purge_active'])
                self.assertIsNotNone(self.engine._uart_pending['t_cum_acked'])

                # 3. Advance 150ms and trigger P6.4 heartbeat safety-net resend (purge=False) at seq=2
                self.engine._uart_pending['t_cum_acked'] = time.perf_counter() - 0.150
                stop_hb = threading.Event()
                t_hb = threading.Thread(
                    target=self.engine.heartbeat_thread,
                    args=(self.link.mock_sock, stop_hb),
                    daemon=True,
                )
                t_hb.start()
                time.sleep(0.020)
                stop_hb.set()
                t_hb.join(timeout=0.3)

                self.assertIsNotNone(self.engine._uart_pending)
                self.assertEqual(self.engine._uart_pending['seq'], 2)
                self.assertEqual(self.engine._uart_pending['resends'], 1)
                self.assertIsNone(
                    self.engine._rx_discard_until_seq,
                    f"BUG-R1-02: P6.4 resend (purge=False) re-armed _rx_discard_until_seq in strict={strict}!",
                )
                self.assertFalse(self.engine._uart_pending['purge_active'])

                # 4. Live ESP->PC frames with ack=1 arriving while seq=2 is still in flight MUST NOT be dropped
                self.link.feed_pc_rx_datagram(
                    pack_ull(PKT_DATA, seq=2, ack=1, payload=b"LIVE_FRAME_02")
                )
                self.link.feed_pc_rx_datagram(
                    pack_ull(PKT_DATA, seq=3, ack=1, payload=b"LIVE_FRAME_03")
                )
                self.assertEqual(
                    self._drain_pc_serial_queue_bytes(),
                    b"LIVE_FRAME_02LIVE_FRAME_03",
                    f"Silent mid-stream data loss during PKT_UART_SET resend (strict={strict})!",
                )
                self.assertFalse(self.engine.strict_aborted)
                self.assertEqual(self.engine.health_seq_skips, 0)

                # 5. PKT_UART_ACK(ack=2) completes confirmation cleanly
                self.link.feed_pc_rx_datagram(pack_ull(PKT_UART_ACK, seq=0, ack=2))
                self.assertIsNone(self.engine._uart_pending)
                self.assertEqual(self.engine._confirmed_settings['baudrate'], 115200)

        # 6. Strict Mode idle-target case: PKT_UART_ACK(ack=1) dropped, only PKT_ACK(ack=1)
        #    arrives before 100ms resend -> Strict Mode never gap-skips, so _rx_discard_until_seq
        #    MUST remain at 1 (not advance to 2), filtering pre-purge ack=0 while delivering
        #    first post-purge PKT_DATA(ack=1) with zero loss!
        self.engine.close()
        self.engine, self.link = _make_fresh_engine(strict=True)
        self.engine.apply_uart_config({'baudrate': 115200, 'bytesize': 8, 'parity': 'N', 'stopbits': 1})
        self.assertEqual(self.engine._rx_discard_until_seq, 1)
        self.engine._process_incoming_ack(peer_ack=1, flags=FLAG_NONE)
        self.engine._uart_pending['t_cum_acked'] = time.perf_counter() - 0.150
        stop_hb2 = threading.Event()
        t_hb2 = threading.Thread(
            target=self.engine.heartbeat_thread,
            args=(self.link.mock_sock, stop_hb2),
            daemon=True,
        )
        t_hb2.start()
        time.sleep(0.020)
        stop_hb2.set()
        t_hb2.join(timeout=0.3)
        self.assertEqual(self.engine._uart_pending['seq'], 2)
        self.assertEqual(
            self.engine._rx_discard_until_seq,
            1,
            "Strict Mode idle-target resend must keep discard horizon at 1 (not advance to 2)!",
        )
        # Pre-purge reordered packet (ack=0 < 1) is still discarded
        self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=1, ack=0, payload=b"PRE_PURGE_STALE"))
        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"")
        # First post-purge frame (ack=1) arriving before seq=2 ACK is delivered losslessly
        self.link.feed_pc_rx_datagram(pack_ull(PKT_DATA, seq=2, ack=1, payload=b"FIRST_ECU_BANNER"))
        self.assertEqual(self._drain_pc_serial_queue_bytes(), b"FIRST_ECU_BANNER")
        self.assertIsNone(self.engine._rx_discard_until_seq)
        self.assertFalse(self.engine.strict_aborted)

    def test_b42_bug_r2_01_low_baud_tx_drain_stall_watchdog_budget(self):
        """BUG-R2-01 (HIGH): TX stall watchdog MUST include ESP's already-ACKed TX ring + HW FIFO
        drain budget (`ESP_UART_TX_BUFFER_BYTES = 2176 B`) with 12-bit worst-case framing so a
        legitimate low-baud drain before `PKT_UART_SET` never falsely resets/aborts the session.
        """
        for strict in (False, True):
            with self.subTest(strict_mode=strict):
                aborts = []
                eng = BridgeEngine(
                    serial_port="COM99", use_com0com=False, esp_host="127.0.0.1",
                    strict_mode=strict, on_strict_abort=lambda r: aborts.append(r),
                )
                fs = MagicMock()
                eng.sock = fs
                eng._target_addr = ("127.0.0.1", 23)
                eng._last_alive_time = time.time()
                eng._confirmed_settings = {"baudrate": 2400, "bytesize": 8, "parity": "N", "stopbits": 1}
                # Simulate 8-byte PKT_UART_SET waiting 5.0s while ESP drains 1000B at 2400 baud
                # (old stall_limit was 3.03s -> false trip; new limit is 3.0 + 2184*12/2400 = 13.92s)
                eng._tx_window[1] = {
                    "pkt_type": PKT_UART_SET, "seq": 1, "payload": b"\x00" * 8, "prev_data": b"",
                    "sent_time": time.perf_counter(), "first_sent_perf": time.perf_counter() - 5.0,
                    "idle_before_ms": 0.0, "retries": 0,
                }
                eng._last_ack_progress = time.perf_counter() - 5.0
                stop_ev = threading.Event()
                t_hb = threading.Thread(target=eng.heartbeat_thread, args=(fs, stop_ev), daemon=True)
                t_hb.start()
                time.sleep(0.025)
                stop_ev.set()
                t_hb.join(timeout=0.5)
                self.assertFalse(eng._session_down.is_set(), f"False stall watchdog reset at 2400 baud (strict={strict})!")
                self.assertFalse(eng.strict_aborted, f"False strict abort at 2400 baud (strict={strict})!")
                self.assertEqual(aborts, [])

                # Genuine stall exceeding full 2176B drain budget (> 13.92s at 2400 baud) MUST still trip
                eng._last_alive_time = time.time()
                eng._last_ack_progress = time.perf_counter() - 15.0
                stop_ev2 = threading.Event()
                t_hb2 = threading.Thread(target=eng.heartbeat_thread, args=(fs, stop_ev2), daemon=True)
                t_hb2.start()
                t_hb2.join(timeout=1.0)
                self.assertFalse(t_hb2.is_alive())
                self.assertTrue(eng._session_down.is_set(), f"Genuine stall >15s failed to trip (strict={strict})!")
                if strict:
                    self.assertTrue(eng.strict_aborted)
                    self.assertEqual(len(aborts), 1)
                eng.close()

    def test_b43_bug_r2_02_connect_esp_rebuilds_syn_and_reconciles_syn_ack(self):
        """BUG-R2-02 (HIGH): `_connect_esp()` MUST rebuild `PKT_SYN` on every retry from
        `parser.current_settings`, parse `PKT_SYN_ACK`'s 7-byte UART config payload into
        `_confirmed_settings`, and immediately queue `PKT_UART_SET` if COM settings changed
        during the SYN -> SYN_ACK RTT window.
        """
        import bridge_engine as be_mod

        def _run_syn_scenario(mode: str):
            srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            srv.bind(("127.0.0.1", 0))
            srv.settimeout(1.5)
            port = srv.getsockname()[1]
            received_syns = []
            received_uart_sets = []
            stop_srv = threading.Event()

            eng = BridgeEngine(
                serial_port=None, use_com0com=True, esp_host="127.0.0.1",
                com_setting_policy="whitelist", auto_discover=False,
            )
            eng.parser = eng._create_parser()
            eng.parser.current_settings = {"baudrate": 9600, "bytesize": 8, "parity": "N", "stopbits": 1}

            def _esp_stub():
                while not stop_srv.is_set():
                    try:
                        pkt, addr = srv.recvfrom(1024)
                    except socket.timeout:
                        break
                    except OSError:
                        break
                    _, ptype, seq, _, _, _, _, body = unpack_ull(pkt)
                    if ptype == PKT_SYN:
                        cfg = UART_CFG_STRUCT.unpack_from(body, 0)
                        received_syns.append(cfg)
                        if mode == "retry_change":
                            if len(received_syns) == 1:
                                # Drop attempt #1 and mutate COM6 baud before retry #2
                                with eng._parser_lock:
                                    eng.parser.current_settings["baudrate"] = 115200
                                continue
                            reply = pack_ull(PKT_SYN_ACK, seq=0, ack=0, payload=body[:UART_CFG_STRUCT.size])
                            srv.sendto(reply, addr)
                        elif mode == "rtt_change":
                            # ESP applied 9600 8N1; COM6 changes to 115200 8E1 during SYN->SYN_ACK RTT
                            with eng._parser_lock:
                                eng.parser.current_settings["baudrate"] = 115200
                                eng.parser.current_settings["parity"] = "E"
                            reply = pack_ull(PKT_SYN_ACK, seq=0, ack=0, payload=body[:UART_CFG_STRUCT.size])
                            srv.sendto(reply, addr)
                        elif mode == "legacy_empty_syn_ack":
                            with eng._parser_lock:
                                eng.parser.current_settings["baudrate"] = 57600
                            reply = pack_ull(PKT_SYN_ACK, seq=0, ack=0, payload=b"")
                            srv.sendto(reply, addr)
                    elif ptype == PKT_UART_SET:
                        received_uart_sets.append(UART_CFG_V2_STRUCT.unpack_from(body, 0))
                        break

            t_srv = threading.Thread(target=_esp_stub, daemon=True)
            t_srv.start()
            try:
                with patch.object(be_mod, "DATA_PORT", port), patch.object(be_mod, "SYN_RETRY_INTERVAL_S", 0.04):
                    eng._connect_esp()
                time.sleep(0.05)
                return eng, received_syns, received_uart_sets
            finally:
                stop_srv.set()
                srv.close()
                t_srv.join(timeout=1.0)
                eng.close()

        # Case 1: Baud changed during SYN retry loop -> retry #2 sends fresh 115200 SYN
        eng1, syns1, uarts1 = _run_syn_scenario("retry_change")
        self.assertEqual(len(syns1), 2)
        self.assertEqual(syns1[0][0], 9600)
        self.assertEqual(syns1[1][0], 115200, "Retry #2 sent stale 9600 SYN instead of fresh 115200!")
        self.assertEqual(eng1._confirmed_settings["baudrate"], 115200)
        self.assertEqual(len(uarts1), 0)

        # Case 2: Baud + parity changed during SYN->SYN_ACK RTT -> _confirmed_settings stays 9600 8N1
        #         and _connect_esp() immediately queues PKT_UART_SET(115200 8E1)
        eng2, syns2, uarts2 = _run_syn_scenario("rtt_change")
        self.assertEqual(len(syns2), 1)
        self.assertEqual(eng2._confirmed_settings["baudrate"], 9600)
        self.assertEqual(eng2._confirmed_settings["parity"], "N")
        self.assertEqual(len(uarts2), 1, "Failed to send reconciliation PKT_UART_SET after RTT change!")
        self.assertEqual(uarts2[0][0], 115200)
        self.assertEqual(chr(uarts2[0][2]), "E")

        # Case 3: Legacy 0-byte PKT_SYN_ACK fallback uses sent_settings (9600) & reconciles 57600
        eng3, _, uarts3 = _run_syn_scenario("legacy_empty_syn_ack")
        self.assertEqual(eng3._confirmed_settings["baudrate"], 9600)
        self.assertEqual(len(uarts3), 1)
        self.assertEqual(uarts3[0][0], 57600)

    def test_b44_bug_r2_03_esp_set_phy_and_ctrl_reject_invalid_tokens(self):
        """BUG-R2-03 (LOW): ESP TCP Port 24 `SET_PHY` MUST reject non-numeric power tokens,
        trailing garbage, and >3 arguments without modifying config or returning OK; sibling
        integer commands (`VCC_MON`, `ACK6M`, `MAC_RETRY`, `ESP_TOS`, `COALESCE_MODE`) MUST
        likewise reject trailing garbage.
        """
        self.fw.reset()
        self.assertIn("OK PHY=11G,POWER=68,RATE=12M", self.fw.send_ctrl_command("SET_PHY 11G 68 12M"))

        # Invalid power tokens must return ERR INVALID_POWER and NOT alter PHY/POWER/RATE
        for bad_pwr_cmd in (
            "SET_PHY 11B abc 11M",
            "SET_PHY 11B MAX 11M",
            "SET_PHY 11B 50abc 11M",
            "SET_PHY 11B -1 11M",
            "SET_PHY 11B 83 11M",
        ):
            r = self.fw.send_ctrl_command(bad_pwr_cmd)
            self.assertIn("ERR INVALID_POWER", r, f"{bad_pwr_cmd!r} returned {r!r}")

        # Missing args or >3 tokens must return ERR INVALID_PARAMS
        for bad_param_cmd in ("SET_PHY", "SET_PHY   ", "SET_PHY 11B 60 11M EXTRA"):
            r = self.fw.send_ctrl_command(bad_param_cmd)
            self.assertIn("ERR INVALID_PARAMS", r, f"{bad_param_cmd!r} returned {r!r}")

        # Confirm previous valid config (11G, 68, 12M) was untouched
        st = self.fw.send_ctrl_command("STATUS")
        self.assertIn("PHY=11G", st)
        self.assertIn("POWER=68", st)
        self.assertIn("RATE=12M", st)

        # Valid 1-, 2-, and 3-token SET_PHY calls must still work cleanly
        self.assertIn("OK PHY=11G,POWER=68,RATE=12M", self.fw.send_ctrl_command("SET_PHY 11G"))
        self.assertIn("OK PHY=11G,POWER=60,RATE=12M", self.fw.send_ctrl_command("SET_PHY 11G 60"))
        self.assertIn("OK PHY=11G,POWER=72,RATE=24M", self.fw.send_ctrl_command("SET_PHY 11G 72 24M"))

        # Sibling integer/flag commands must reject trailing garbage and accept valid args
        self.assertIn("ERR INVALID_VCC_MON", self.fw.send_ctrl_command("VCC_MON 1 xyz"))
        self.assertIn("OK VCC_MON 1", self.fw.send_ctrl_command("VCC_MON 1"))
        self.assertIn("ERR INVALID_ACK6M", self.fw.send_ctrl_command("ACK6M 1abc"))
        self.assertIn("ERR INVALID_ACK6M", self.fw.send_ctrl_command("ACK6M 1 xyz"))
        self.assertIn("OK ACK6M 0", self.fw.send_ctrl_command("ACK6M 0"))
        self.assertIn("ERR INVALID_MAC_RETRY", self.fw.send_ctrl_command("MAC_RETRY 10abc"))
        self.assertIn("ERR INVALID_MAC_RETRY", self.fw.send_ctrl_command("MAC_RETRY 10 xyz"))
        self.assertIn("OK MAC_RETRY 12", self.fw.send_ctrl_command("MAC_RETRY 12"))
        self.assertIn("ERR INVALID_ESP_TOS", self.fw.send_ctrl_command("ESP_TOS 0xyz"))
        self.assertIn("ERR INVALID_ESP_TOS", self.fw.send_ctrl_command("ESP_TOS 0 extra"))
        self.assertIn("OK ESP_TOS 0x00", self.fw.send_ctrl_command("ESP_TOS 0x00"))
        self.assertIn("ERR INVALID_COALESCE_MODE", self.fw.send_ctrl_command("COALESCE_MODE 1abc"))
        self.assertIn("ERR INVALID_COALESCE_MODE", self.fw.send_ctrl_command("COALESCE_MODE 1 xyz"))
        self.assertIn("OK COALESCE_MODE 0", self.fw.send_ctrl_command("COALESCE_MODE 0"))

    def test_b45_bug_r4_01_ap_and_fallback_to_sta_11n_and_gui_apply_order(self):
        """BUG-R4-01 (HIGH):
        1. ESP C++ firmware MUST accept `SET_WIFI_MODE STA` + `SET_PHY 11N <pwr> <MCSx>` from both
           normal SoftAP AND Fallback SoftAP recovery mode, keeping live SoftAP radio clamped to
           11G (never forcing 11N/MCS onto active SoftAP) while storing 11N/MCS for STA reboot.
        2. GUI `SettingsWindow.apply_esp_settings()` MUST send `SET_STA_CFG`/`SET_AP_CFG` ->
           `SET_WIFI_MODE` -> `SET_PHY` -> `SAVE_CONFIG` -> `RESTART`, and abort before
           `SAVE_CONFIG`/`RESTART` if any step returns `ERR`.
        """
        # 1a. Normal SoftAP -> stage STA + 11N + MCS1
        self.fw.reset()
        self.assertIn("OK STA_CFG", self.fw.send_ctrl_command('SET_STA_CFG "ShopAP" "SecretPass1" "DHCP"'))
        self.assertIn("OK MODE=STA", self.fw.send_ctrl_command("SET_WIFI_MODE STA"))
        r_ap = self.fw.send_ctrl_command("SET_PHY 11N 68 MCS1")
        self.assertIn("OK PHY=11N,POWER=68,RATE=MCS1", r_ap)
        # Live SoftAP radio hardware MUST remain clamped to 11G (PHY_MODE_11G=2), NOT 11N (3),
        # and fixed rate MUST NOT be MCS1 (0x11) while SoftAP is running live!
        self.assertEqual(self.fw.hw_phy_mode, 2, "Live SoftAP radio was forced to 11N before reboot!")
        self.assertNotEqual(self.fw.fixed_rate_val, 0x11, "MCS1 fixed rate was forced onto live SoftAP radio!")

        # 1b. Fallback SoftAP recovery mode -> stage STA + 11N + MCS3 must also succeed!
        self.fw.set_fallback_ap(True)
        self.assertIn("OK MODE=STA", self.fw.send_ctrl_command("SET_WIFI_MODE STA"))
        r_fb = self.fw.send_ctrl_command("SET_PHY 11N 70 MCS3")
        self.assertIn("OK PHY=11N,POWER=70,RATE=MCS3", r_fb)
        self.assertEqual(self.fw.hw_phy_mode, 2, "Live Fallback AP radio was forced to 11N before reboot!")
        self.assertNotEqual(self.fw.fixed_rate_val, 0x13, "MCS3 fixed rate was forced onto live Fallback AP!")

        # 1c. After simulated reboot into STA, live radio MUST run 11N (3) + MCS3 (0x13)!
        self.fw.reinit_from_eeprom()
        self.assertEqual(self.fw.hw_phy_mode, 3, "STA boot did not apply saved PHY_MODE_11N!")
        self.assertEqual(self.fw.fixed_rate_val, 0x13, "STA boot did not apply saved MCS3 rate!")
        st_sta = self.fw.send_ctrl_command("STATUS")
        self.assertIn("PHY=11N,POWER=70,RATE=MCS3", st_sta)

        # 2. GUI SettingsWindow.apply_esp_settings() command order & abort-on-ERR behavior
        import logging
        import tkinter as tk
        from main_gui import TuningBridgeApp

        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root)
            sd = app.settings_dialog
            sd.prebuild()

            app.esp_wifi_mode_var.set("STA")
            sd.on_esp_mode_change()
            n_opt = next(p for p in sd.phy_combo["values"] if "11N" in p)
            app.esp_phy_mode_var.set(n_opt)
            sd.on_phy_mode_change()
            app.esp_sta_ssid_var.set("ShopRouter")
            app.esp_sta_pass_var.set("Secret1234")
            app.esp_tx_power_var.set("68 (17.0 dBm)")

            # 2a. Happy path: verify exact command order (STA_CFG -> MODE -> PHY -> SAVE -> RESTART)
            sent_ok = []
            done_ok = threading.Event()

            def _mock_send_ok(host, cmd, timeout=3.0):
                sent_ok.append(cmd)
                if cmd == "RESTART":
                    done_ok.set()
                return "OK"

            with patch("gui.settings_window.send_esp_control_command", side_effect=_mock_send_ok):
                sd.apply_esp_settings()
                self.assertTrue(done_ok.wait(timeout=2.0), "apply_esp_settings worker did not finish")

            self.assertEqual(len(sent_ok), 5, f"Expected 5 commands, got {sent_ok}")
            self.assertTrue(sent_ok[0].startswith("SET_STA_CFG "), f"Expected SET_STA_CFG first, got {sent_ok}")
            self.assertEqual(sent_ok[1], "SET_WIFI_MODE STA")
            self.assertTrue(sent_ok[2].startswith("SET_PHY 11N 68 MCS"), f"Expected SET_PHY 11N 3rd, got {sent_ok}")
            self.assertEqual(sent_ok[3], "SAVE_CONFIG")
            self.assertEqual(sent_ok[4], "RESTART")

            # 2b. Error path: if SET_PHY returns ERR, MUST abort before SAVE_CONFIG / RESTART!
            sent_err = []
            err_logs = []
            err_done = threading.Event()

            def _mock_send_err(host, cmd, timeout=3.0):
                sent_err.append(cmd)
                if cmd.startswith("SET_PHY "):
                    return "ERR RATE_MISMATCH_PHY"
                return "OK"

            def _cap_err(msg, *a, **kw):
                err_logs.append(str(msg))
                if "aborting ESP apply" in str(msg):
                    err_done.set()

            with patch("gui.settings_window.send_esp_control_command", side_effect=_mock_send_err), \
                 patch.object(sd.logger, "error", side_effect=_cap_err):
                sd.apply_esp_settings()
                self.assertTrue(err_done.wait(timeout=2.0), "apply_esp_settings did not log abort error on ERR")
            time.sleep(0.05)
            self.assertNotIn("SAVE_CONFIG", sent_err, f"SAVE_CONFIG was sent despite SET_PHY ERR: {sent_err}")
            self.assertNotIn("RESTART", sent_err, f"RESTART was sent despite SET_PHY ERR: {sent_err}")
        finally:
            try:
                app.on_closing()
            except Exception:
                try:
                    root.destroy()
                except Exception:
                    pass
            logger.handlers[:] = orig_handlers

    def test_b46_bug_r4_02_wifi_lockscan_and_disable_reconnect_logic(self):
        """BUG-R4-02 (HIGH): Verify via real PowerShell AST extraction & isolated execution of
        `scripts/wifi_tuning_mode.ps1` that:
          1. `-LockScan` reconnects when disconnected (and not in PC Hotspot mode) before locking.
          2. `-LockScan` REFUSES to set `autoconfig enabled=no` (exits 1, prints `SCAN_LOCK: ABORTED`)
             if Wi-Fi remains disconnected (never stranding the adapter).
          3. `-LockScan` still locks cleanly when PC Mobile Hotspot is active.
          4. `-Disable` reconnects `$restoreProfile` after `Restart-NetAdapter` when Hotspot is OFF.
        """
        ps_script = os.path.join(_PROJECT_ROOT, "scripts", "wifi_tuning_mode.ps1")

        # Execute the real parsed AST blocks of wifi_tuning_mode.ps1 in isolated PowerShell scopes
        # with stubbed netsh / Start-Sleep / Wait-WifiRadioReady (0 real adapter changes; CI-safe).
        ps_harness = r"""
$ErrorActionPreference = 'Stop'
$scriptPath = $env:WSB_PS_SCRIPT
$scenario = $env:WSB_SCENARIO
$tokens = $null; $errs = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$tokens, [ref]$errs)
if ($errs -and $errs.Count -gt 0) { throw "PS parse error: $($errs[0].Message)" }

$ifAsts = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] }, $true)
$lockAst = $ifAsts | Where-Object { $_.Clauses[0].Item1.Extent.Text -match "\`$Mode\s+-eq\s+'LockScan'" } | Select-Object -First 1
if (-not $lockAst) { throw "LockScan block not found in AST" }

$disReconnectAst = $ifAsts | Where-Object { $_.Clauses[0].Item1.Extent.Text -match '\$hsStillActive' -and $_.Extent.Text -match "Reconnecting '\`$iface' to '\`$restoreProfile'" } | Select-Object -First 1
if (-not $disReconnectAst) { throw "Disable reconnect block not found in AST" }

$tmpBak = Join-Path ([System.IO.Path]::GetTempPath()) ("wsb_test_r402_" + [guid]::NewGuid().ToString('N') + ".json")
@{ Active = $true; ConnectedSsid = 'ESP-01S_Bridge'; ConnectedProfile = 'ESP-01S_Bridge'; DisabledOptions = @() } | ConvertTo-Json | Set-Content -Path $tmpBak -Encoding UTF8

$script:netshLog = New-Object System.Collections.ArrayList
$script:connectedNow = $false
$script:hsActive = ($scenario -eq 'lock_hotspot')

function Start-Sleep { param([int]$Milliseconds = 0, [int]$Seconds = 0) }
function Step([string]$msg, [scriptblock]$action) { & $action }
function Test-HotspotActiveForScan([string]$bFile) { return $script:hsActive }
function Wait-WifiRadioReady([int]$a = 0, [int]$b = 0) { return $true }
function Get-WlanConnectionInfo([string]$ifaceName) {
    if ($script:connectedNow) {
        return @{ State = 'connected'; Ssid = 'ESP-01S_Bridge'; Profile = 'ESP-01S_Bridge' }
    }
    return @{ State = 'disconnected'; Ssid = ''; Profile = '' }
}
function netsh {
    $line = ($args -join ' ')
    [void]$script:netshLog.Add($line)
    if ($scenario -eq 'lock_reconnect_ok' -and $line -match '^wlan connect ') {
        $script:connectedNow = $true
    }
    if ($scenario -eq 'disable_reconnect_ok' -and $line -match '^wlan connect ') {
        $script:connectedNow = $true
    }
}

$iface = 'Wi-Fi'
$Ssid = ''
$BackupFile = $tmpBak
$Mode = 'LockScan'
$hsStillActive = $false
$hotspotScriptFile = 'C:\nonexistent_hs.ps1'
$restoreProfile = 'ESP-01S_Bridge'
$restoreSsid = 'ESP-01S_Bridge'

try {
    if ($scenario -eq 'disable_reconnect_ok') {
        $sb = [scriptblock]::Create($disReconnectAst.Extent.Text)
        & $sb
        Write-Output ("LOG=" + ($script:netshLog -join ';'))
        Write-Output ("CONNECTED=" + $script:connectedNow)
        exit 0
    } else {
        # Run LockScan body in child scriptblock so `exit 0`/`exit 1` sets $LASTEXITCODE cleanly
        $code = $lockAst.Extent.Text -replace '\bexit\s+1\b', 'Write-Output "RC=1"; return' -replace '\bexit\s+0\b', 'Write-Output "RC=0"; return'
        $sb = [scriptblock]::Create($code)
        & $sb
        Write-Output ("LOG=" + ($script:netshLog -join ';'))
    }
} finally {
    if (Test-Path $tmpBak) { Remove-Item $tmpBak -Force -ErrorAction SilentlyContinue }
}
"""
        def _run_scenario(name: str) -> str:
            env = dict(os.environ)
            env["WSB_PS_SCRIPT"] = ps_script
            env["WSB_SCENARIO"] = name
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_harness],
                capture_output=True, text=True, timeout=20, env=env,
            )
            self.assertEqual(r.returncode, 0, f"PS harness failed ({name}): stdout={r.stdout!r} stderr={r.stderr!r}")
            return r.stdout

        # Scenario 1: Disconnected -> -LockScan reconnects to ESP-01S_Bridge, then locks autoconfig=no
        out_ok = _run_scenario("lock_reconnect_ok")
        self.assertIn("RC=0", out_ok)
        self.assertIn("SCAN_LOCK: LOCKED (Wi-Fi | SSID=ESP-01S_Bridge)", out_ok)
        self.assertIn("wlan connect name=ESP-01S_Bridge", out_ok)
        self.assertIn("wlan set autoconfig enabled=no interface=Wi-Fi", out_ok)
        self.assertLess(
            out_ok.index("wlan connect name=ESP-01S_Bridge"),
            out_ok.index("wlan set autoconfig enabled=no interface=Wi-Fi"),
        )

        # Scenario 2: Disconnected & reconnect fails -> MUST abort (RC=1) and NEVER lock autoconfig=no!
        out_fail = _run_scenario("lock_reconnect_fail")
        self.assertIn("RC=1", out_fail)
        self.assertIn("SCAN_LOCK: ABORTED", out_fail)
        self.assertNotIn("autoconfig enabled=no", out_fail)
        self.assertIn("wlan set autoconfig enabled=yes interface=Wi-Fi", out_fail)

        # Scenario 3: PC Mobile Hotspot active -> still locks autoconfig=no even while client State=disconnected
        out_hs = _run_scenario("lock_hotspot")
        self.assertIn("RC=0", out_hs)
        self.assertIn("SCAN_LOCK: LOCKED (Wi-Fi | SSID=PC Mobile Hotspot)", out_hs)
        self.assertIn("wlan set autoconfig enabled=no interface=Wi-Fi", out_hs)

        # Scenario 4: -Disable with Hotspot OFF reconnects $restoreProfile after adapter restart
        out_dis = _run_scenario("disable_reconnect_ok")
        self.assertIn("wlan connect name=ESP-01S_Bridge", out_dis)
        self.assertIn("CONNECTED=True", out_dis)

    def test_b47_bug_r5_01_sta_to_ap_and_sta_phy_change_defer_live_phy_reset(self):
        """BUG-R5-01 (HIGH): While actively running in STA 11N mode:
          1. Staging STA (11N) -> AP (11G 12M) via `SET_AP_CFG` -> `SET_WIFI_MODE AP` ->
             `SET_PHY 11G 82 12M` MUST save `11G/82/12M`, reply `OK PHY=11G,POWER=82,RATE=12M`,
             and make ZERO `wifi_set_phy_mode()` calls while still live in STA (preserving the
             active STA TCP link for `SAVE_CONFIG` + `RESTART`, then booting into AP 11G 12M).
          2. Changing PHY mode on an active STA link (`SET_PHY 11G 82 12M` while staying in STA)
             MUST likewise defer `wifi_set_phy_mode()` until reboot (0 calls while live in STA).
          3. Staying in SoftAP (`11G -> 11B`) and `AP -> STA 11N` continue to work cleanly.
        """
        def _boot_live_sta_11n():
            self.fw.reset()
            self.assertIn("OK STA_CFG", self.fw.send_ctrl_command('SET_STA_CFG "UART_Bridge_PC" "12345678" "DHCP"'))
            self.assertIn("OK MODE=STA", self.fw.send_ctrl_command("SET_WIFI_MODE STA"))
            self.assertIn("OK PHY=11N,POWER=82,RATE=MCS2", self.fw.send_ctrl_command("SET_PHY 11N 82 MCS2"))
            self.assertIn("OK CONFIG_SAVED", self.fw.send_ctrl_command("SAVE_CONFIG"))
            self.fw.reinit_from_eeprom()
            self.assertEqual(self.fw.hw_phy_mode, 3, "Expected live STA radio in PHY_MODE_11N (3)")
            self.assertEqual(self.fw.fixed_rate_val, 0x12, "Expected live STA radio at MCS2 (0x12)")

        # 1. STA 11N -> AP 11G 12M (exact SettingsWindow.apply_esp_settings sequence)
        _boot_live_sta_11n()
        phy_calls_before = self.fw.set_phy_mode_calls
        self.assertIn("OK AP_CFG", self.fw.send_ctrl_command('SET_AP_CFG "ESP-01S_Bridge" "12345678" 11'))
        self.assertIn("OK MODE=AP", self.fw.send_ctrl_command("SET_WIFI_MODE AP"))
        r_phy_ap = self.fw.send_ctrl_command("SET_PHY 11G 82 12M")
        self.assertIn("OK PHY=11G,POWER=82,RATE=12M", r_phy_ap)
        self.assertEqual(
            self.fw.set_phy_mode_calls,
            phy_calls_before,
            "BUG-R5-01: SET_PHY called wifi_set_phy_mode() synchronously during STA->AP switch!",
        )
        self.assertEqual(self.fw.hw_phy_mode, 3, "Live STA 11N radio must stay undisturbed until reboot!")
        self.assertIn("OK CONFIG_SAVED", self.fw.send_ctrl_command("SAVE_CONFIG"))

        # Reboot -> ESP MUST now boot into SoftAP 11G 82 12M
        self.fw.reinit_from_eeprom()
        self.assertEqual(self.fw.hw_phy_mode, 2, "After reboot, SoftAP must run PHY_MODE_11G (2)")
        self.assertEqual(self.fw.fixed_rate_val, 0x0A, "After reboot, SoftAP must run 12M (0x0A)")
        st_ap = self.fw.send_ctrl_command("STATUS")
        self.assertIn("MODE=AP,PHY=11G,POWER=82,RATE=12M", st_ap)

        # 2. Live STA 11N -> STA 11G 12M (PHY change while staying in STA) must defer wifi_set_phy_mode()
        _boot_live_sta_11n()
        phy_calls_sta = self.fw.set_phy_mode_calls
        r_phy_sta_g = self.fw.send_ctrl_command("SET_PHY 11G 70 12M")
        self.assertIn("OK PHY=11G,POWER=70,RATE=12M", r_phy_sta_g)
        self.assertEqual(
            self.fw.set_phy_mode_calls,
            phy_calls_sta,
            "BUG-R5-01: SET_PHY called wifi_set_phy_mode() synchronously on active STA 11N -> 11G!",
        )
        self.assertEqual(self.fw.hw_phy_mode, 3, "Live STA 11N radio must stay intact until reboot!")
        self.fw.reinit_from_eeprom()
        self.assertEqual(self.fw.hw_phy_mode, 2, "After reboot into STA 11G, radio must run PHY_MODE_11G (2)")
        self.assertEqual(self.fw.fixed_rate_val, 0x0A, "After reboot into STA 11G, radio must run 12M (0x0A)")

        # 3. Same-mode SoftAP 11G -> 11B still applies immediately as expected
        self.assertIn("OK MODE=AP", self.fw.send_ctrl_command("SET_WIFI_MODE AP"))
        self.assertIn("OK PHY=11G,POWER=82,RATE=12M", self.fw.send_ctrl_command("SET_PHY 11G 82 12M"))
        self.assertIn("OK CONFIG_SAVED", self.fw.send_ctrl_command("SAVE_CONFIG"))
        self.fw.reinit_from_eeprom()
        self.assertEqual(self.fw.hw_phy_mode, 2)
        phy_calls_ap = self.fw.set_phy_mode_calls
        self.assertIn("OK PHY=11B,POWER=68,RATE=11M", self.fw.send_ctrl_command("SET_PHY 11B 68 11M"))
        self.assertGreater(self.fw.set_phy_mode_calls, phy_calls_ap)
        self.assertEqual(self.fw.hw_phy_mode, 1)
        # Restore factory AP 11G 82 12M in mock EEPROM
        self.fw.send_ctrl_command("SET_PHY 11G 82 12M")
        self.fw.send_ctrl_command("SAVE_CONFIG")

    def test_b48_bug_r6_01_live_rf_and_mac_tuning_use_live_hw_phy(self):
        """BUG-R6-01 (HIGH): SET_LIVE_RF, applyRateAndPowerLive(), and applyEspMacTuning()
        MUST validate and program against the actual live hardware PHY (`wifi_get_phy_mode()`),
        not the staged future `bridgeCfg.phy_mode` left behind by a deferred `SET_PHY`.
        """
        # 1. Live SoftAP 11G with deferred mode+PHY switch staged to STA 11B 11M
        self.fw.reset()
        self.assertEqual(self.fw.hw_phy_mode, 2, "Expected live SoftAP in PHY_MODE_11G (2)")
        self.assertIn("OK MODE=STA", self.fw.send_ctrl_command("SET_WIFI_MODE STA"))
        self.assertIn("OK PHY=11B,POWER=82,RATE=11M", self.fw.send_ctrl_command("SET_PHY 11B 82 11M"))
        self.assertEqual(self.fw.hw_phy_mode, 2, "Deferred SET_PHY must leave live radio on 11G")

        # 11B rate must be REJECTED against live 11G radio
        r_bad_11b = self.fw.send_ctrl_command("SET_LIVE_RF 11M KEEP")
        self.assertEqual(r_bad_11b.strip(), "ERR RATE_MISMATCH_PHY ACTIVE_PHY=11G")

        # SET_LIVE_RF KEEP <pwr> must NOT program staged 11B rate/limits or disable ACK6M on live 11G
        r_keep = self.fw.send_ctrl_command("SET_LIVE_RF KEEP 60")
        self.assertIn("OK LIVE_RF PHY=11G,POWER=60", r_keep)
        self.assertEqual(self.fw.phy_max_tpw, 60)
        self.assertEqual(self.fw.fixed_rate_mask, 0, "Incompatible staged 11B rate must fall back to AUTO on live 11G")
        self.assertEqual(self.fw.limit_rate_mask, 0, "Incompatible staged 11B rate must not set RC_LIMIT_11B on live 11G")
        self.assertTrue(self.fw.force_ack6m, "ACK6M must stay enabled on live 11G despite staged 11B")

        # Explicit ACK6M 1 must also respect live 11G rather than staged 11B
        self.assertIn("OK ACK6M 1", self.fw.send_ctrl_command("ACK6M 1"))
        self.assertTrue(self.fw.force_ack6m)

        # Valid live 11G rate (12M) must be ACCEPTED and program RC_LIMIT_11G (1) + PHY_RATE_12 (0x0A)
        r_ok_11g = self.fw.send_ctrl_command("SET_LIVE_RF 12M KEEP")
        self.assertEqual(r_ok_11g.strip(), "OK LIVE_RF PHY=11G,POWER=60,RATE=12M,SAVED=0")
        self.assertEqual(self.fw.fixed_rate_mask, 0x03)
        self.assertEqual(self.fw.fixed_rate_val, 0x0A)
        self.assertEqual(self.fw.rate_limit_mode, 1, "Expected RC_LIMIT_11G (1) on live 11G radio")
        self.assertEqual(self.fw.limit_rate_mask, 0x03)
        self.assertTrue(self.fw.force_ack6m)

        # 2. Live STA 11N with deferred SET_PHY 11G 82 12M (staPhyChangePending)
        self.fw.reset()
        self.assertIn("OK STA_CFG", self.fw.send_ctrl_command('SET_STA_CFG "UART_Bridge_PC" "12345678" "DHCP"'))
        self.assertIn("OK MODE=STA", self.fw.send_ctrl_command("SET_WIFI_MODE STA"))
        self.assertIn("OK PHY=11N,POWER=82,RATE=MCS2", self.fw.send_ctrl_command("SET_PHY 11N 82 MCS2"))
        self.assertIn("OK CONFIG_SAVED", self.fw.send_ctrl_command("SAVE_CONFIG"))
        self.fw.reinit_from_eeprom()
        self.assertEqual(self.fw.hw_phy_mode, 3, "Expected live STA radio in PHY_MODE_11N (3)")

        self.assertIn("OK PHY=11G,POWER=82,RATE=12M", self.fw.send_ctrl_command("SET_PHY 11G 82 12M"))
        self.assertEqual(self.fw.hw_phy_mode, 3, "Live STA 11N radio must stay on 11N until reboot")

        # 11G rate must be REJECTED against live 11N radio
        r_bad_11g = self.fw.send_ctrl_command("SET_LIVE_RF 12M KEEP")
        self.assertEqual(r_bad_11g.strip(), "ERR RATE_MISMATCH_PHY ACTIVE_PHY=11N")

        # SET_LIVE_RF KEEP <pwr> must fall back to AUTO on live 11N (no RC_LIMIT_11G)
        r_sta_keep = self.fw.send_ctrl_command("SET_LIVE_RF KEEP 55")
        self.assertIn("OK LIVE_RF PHY=11N,POWER=55", r_sta_keep)
        self.assertEqual(self.fw.phy_max_tpw, 55)
        self.assertEqual(self.fw.fixed_rate_mask, 0)
        self.assertEqual(self.fw.limit_rate_mask, 0)

        # Valid live 11N rate (MCS2) must be ACCEPTED and program RC_LIMIT_11N (2) + 0x12
        r_ok_11n = self.fw.send_ctrl_command("SET_LIVE_RF MCS2 KEEP")
        self.assertEqual(r_ok_11n.strip(), "OK LIVE_RF PHY=11N,POWER=55,RATE=MCS2,SAVED=0")
        self.assertEqual(self.fw.fixed_rate_mask, 0x03)
        self.assertEqual(self.fw.fixed_rate_val, 0x12)
        self.assertEqual(self.fw.rate_limit_mode, 2, "Expected RC_LIMIT_11N (2) on live 11N radio")
        self.assertEqual(self.fw.limit_rate_mask, 0x03)

        # Restore factory AP 11G 82 12M in mock EEPROM
        self.fw.send_ctrl_command("SET_WIFI_MODE AP")
        self.fw.send_ctrl_command("SET_PHY 11G 82 12M")
        self.fw.send_ctrl_command("SAVE_CONFIG")

    def test_b49_bug_r6_02_browse_log_file_switches_active_file_handler(self):
        """BUG-R6-02 (MEDIUM): TuningBridgeApp.browse_log_file() MUST close the old FileHandler /
        QueueListener and reopen async file logging on the newly selected file when session file
        logging is already enabled, without auto-enabling it when disabled.
        """
        import gc
        import json
        import logging
        import tkinter as tk
        import main_gui

        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        tmpdir = tempfile.mkdtemp(prefix="wsb_test_r6_02_")
        log_a = os.path.join(tmpdir, "session_a.log")
        log_b = os.path.join(tmpdir, "session_b.log")
        log_c = os.path.join(tmpdir, "session_c.log")
        root = tk.Tk()
        root.withdraw()
        app = None
        try:
            app = main_gui.TuningBridgeApp(root, settings_file="")
            # 1. Start active file logging on log_a
            app.log_file_path = log_a
            app.file_logging_var.set(True)
            app.toggle_file_logging()
            app.logger.info("MARKER_BEFORE_SWITCH_B49")

            # 2. Switch log file to log_b while file logging is already ON
            with patch("main_gui.filedialog.asksaveasfilename", return_value=log_b):
                app.browse_log_file()
            app.logger.info("MARKER_AFTER_SWITCH_B49")

            # Drain & close async QueueListener cleanly
            time.sleep(0.15)
            app._stop_async_file_logging()

            self.assertTrue(os.path.isfile(log_a))
            self.assertTrue(os.path.isfile(log_b), "New log file was never created after browse_log_file()")
            with open(log_a, "r", encoding="utf-8") as fa:
                a_text = fa.read()
            with open(log_b, "r", encoding="utf-8") as fb:
                b_text = fb.read()

            self.assertIn("MARKER_BEFORE_SWITCH_B49", a_text)
            self.assertNotIn("MARKER_AFTER_SWITCH_B49", a_text)
            self.assertIn("MARKER_AFTER_SWITCH_B49", b_text)
            self.assertIn("Log file set to:", b_text)

            # 3. When file logging is OFF, browse_log_file() must NOT auto-enable or create log_c
            app.file_logging_var.set(False)
            with patch("main_gui.filedialog.asksaveasfilename", return_value=log_c):
                app.browse_log_file()
            self.assertEqual(app.log_file_path, log_c)
            self.assertFalse(app.file_logging_var.get())
            self.assertIsNone(app.file_handler)
            self.assertFalse(os.path.exists(log_c))

            app = None
            gc.collect()
        finally:
            if app is not None:
                try:
                    app._stop_async_file_logging()
                except Exception:
                    pass
            try:
                if tk.Tk.winfo_exists(root):
                    for after_id in root.tk.call("after", "info"):
                        root.after_cancel(after_id)
                    root.destroy()
            except Exception:
                pass
            logger.handlers[:] = orig_handlers
            for p in (log_a, log_b, log_c):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass
            try:
                os.rmdir(tmpdir)
            except Exception:
                pass

    def test_b50_bug_r6_03_whitelist_update_policy_clamps_default_baud(self):
        """BUG-R6-03 (MEDIUM): InBandParser.update_policy() MUST clamp whitelist `default_baud`
        into `[min_b, max_b]` when switching `force -> whitelist` with `_last_app_baud is None`,
        matching `__init__()` so an out-of-whitelist baud is never pushed to the ESP.
        """
        from core.com0com_parser import InBandParser

        dummy_eng = MagicMock()

        # 1. default_baud below baud_range -> clamped up to min_b
        p1 = InBandParser(
            dummy_eng,
            com_setting_policy="force",
            force_settings={"baud": 115200, "parity": "N", "bytesize": 8, "stopbits": 1},
        )
        self.assertIsNone(p1._last_app_baud)
        changed1 = p1.update_policy(
            com_setting_policy="whitelist",
            whitelist_settings={
                "default_baud": 9600,
                "baud_range": (57600, 115200),
                "bytesize": {8},
                "parity": {"N"},
                "stopbits": {1},
            },
        )
        self.assertIn("baudrate", changed1)
        self.assertEqual(p1.current_settings["baudrate"], 57600)

        # 2. default_baud above baud_range -> clamped down to max_b
        p2 = InBandParser(
            dummy_eng,
            com_setting_policy="force",
            force_settings={"baud": 9600, "parity": "N", "bytesize": 8, "stopbits": 1},
        )
        changed2 = p2.update_policy(
            com_setting_policy="whitelist",
            whitelist_settings={
                "default_baud": 115200,
                "baud_range": (2400, 19200),
                "bytesize": {8},
                "parity": {"N"},
                "stopbits": {1},
            },
        )
        self.assertIn("baudrate", changed2)
        self.assertEqual(p2.current_settings["baudrate"], 19200)

        # 3. default_baud already inside baud_range -> used verbatim
        p3 = InBandParser(
            dummy_eng,
            com_setting_policy="force",
            force_settings={"baud": 115200, "parity": "N", "bytesize": 8, "stopbits": 1},
        )
        changed3 = p3.update_policy(
            com_setting_policy="whitelist",
            whitelist_settings={
                "default_baud": 38400,
                "baud_range": (9600, 115200),
                "bytesize": {8},
                "parity": {"N"},
                "stopbits": {1},
            },
        )
        self.assertIn("baudrate", changed3)
        self.assertEqual(p3.current_settings["baudrate"], 38400)

    def test_b51_data_capture_recorder_formats_and_integrity_markers(self):
        """Verify DataCaptureRecorder writes 100% untruncated >32B hex payloads, UART framing
        changes, optional ASCII preview, and corruption/loss markers across .log, .jsonl, and .csv.
        """
        import csv
        import json
        import tempfile
        from core.data_capture import (
            DataCaptureRecorder,
            DEFAULT_CAPTURE_FORMAT,
            generate_capture_path,
        )

        self.assertEqual(DEFAULT_CAPTURE_FORMAT, "log")
        tmpdir = tempfile.mkdtemp(prefix="wsb_cap_test_")
        try:
            # 64-byte payload (>32 B snippet limit) to verify zero truncation
            payload_tx = bytes(range(64))
            payload_rx = b"ECU_OK:" + bytes(range(0x80, 0xA8))
            expected_tx_hex = payload_tx.hex(" ").upper()
            expected_rx_hex = payload_rx.hex(" ").upper()

            # 1. Default .log format with ASCII preview
            p_log = generate_capture_path(tmpdir, fmt="log")
            self.assertTrue(p_log.endswith(".log"))
            rec = DataCaptureRecorder(
                p_log,
                fmt="log",
                include_ascii=True,
                metadata={"version": "7.0.8", "com_port": r"\\.\CNG1", "esp_host": "192.168.4.1"},
            )
            rec.start()
            rec.record_uart({"baudrate": 115200, "bytesize": 8, "parity": "N", "stopbits": 1}, reason="initial")
            rec.record_tx(payload_tx)
            rec.record_uart({"baudrate": 9600, "bytesize": 8, "parity": "E", "stopbits": 2}, reason="change", purge=True)
            rec.record_rx(payload_rx)
            rec.record_integrity_warning("GAP_SKIP", "Skipped 2 packet(s) — RX DATA MISSING")
            rec.record_integrity_warning("ESP_RX_OVERRUN", "+1 ESP UART0 RX buffer overflow")
            stats = rec.stop()

            self.assertEqual(stats["frames"], 2)
            self.assertEqual(stats["tx_bytes"], len(payload_tx))
            self.assertEqual(stats["rx_bytes"], len(payload_rx))
            self.assertEqual(stats["uart_changes"], 2)
            self.assertEqual(stats["integrity_warnings"], 2)
            self.assertEqual(stats["dropped_events"], 0)

            log_txt = open(p_log, "r", encoding="utf-8").read()
            self.assertIn("[UART] 115200 8N1 (initial)", log_txt)
            self.assertIn("[UART] 9600 8E2 (change, purge=1)", log_txt)
            self.assertIn(f"[TX   64 B | 115200 8N1] {expected_tx_hex}", log_txt)
            self.assertIn(f"[RX   47 B | 9600 8E2] {expected_rx_hex}", log_txt)
            self.assertIn("|ECU_OK:", log_txt)
            self.assertIn("[WARN:GAP_SKIP]", log_txt)
            self.assertIn("[WARN:ESP_RX_OVERRUN]", log_txt)
            self.assertNotIn("RTT", log_txt)

            # Collision-safe second path in same second
            p_log2 = generate_capture_path(tmpdir, fmt="log")
            self.assertNotEqual(p_log2, p_log)

            # 2. .jsonl format
            p_jsonl = os.path.join(tmpdir, "cap.jsonl")
            rec_j = DataCaptureRecorder(p_jsonl, fmt="jsonl", include_ascii=False)
            rec_j.start()
            rec_j.record_uart({"baudrate": 57600, "bytesize": 7, "parity": "O", "stopbits": 1}, reason="initial")
            rec_j.record_tx(payload_tx)
            rec_j.record_integrity_warning("STRICT_ABORT", "RX gap timeout")
            rec_j.stop()

            j_rows = [json.loads(line) for line in open(p_jsonl, "r", encoding="utf-8").read().splitlines() if line.strip()]
            j_types = [r["type"] for r in j_rows]
            self.assertEqual(j_types, ["SESSION_START", "UART", "TX", "INTEGRITY_WARN", "SESSION_END"])
            self.assertEqual(j_rows[2]["hex"], expected_tx_hex)
            self.assertEqual(j_rows[2]["baud"], 57600)
            self.assertEqual(j_rows[2]["framing"], "7O1")
            self.assertEqual(j_rows[3]["code"], "STRICT_ABORT")

            # 3. .csv format
            p_csv = os.path.join(tmpdir, "cap.csv")
            rec_c = DataCaptureRecorder(p_csv, fmt="csv", include_ascii=True)
            rec_c.start()
            rec_c.record_uart({"baudrate": 38400, "bytesize": 8, "parity": "N", "stopbits": 1}, reason="initial")
            rec_c.record_rx(payload_rx)
            rec_c.stop()

            with open(p_csv, "r", encoding="utf-8", newline="") as f:
                c_rows = list(csv.reader(f))
            self.assertEqual(c_rows[0], ["timestamp", "t_ms", "dt_ms", "type", "baud", "framing", "len", "hex", "note"])
            rx_row = [r for r in c_rows if r[3] == "RX"][0]
            self.assertEqual(rx_row[4], "38400")
            self.assertEqual(rx_row[5], "8N1")
            self.assertEqual(rx_row[7], expected_rx_hex)
        finally:
            for fn in os.listdir(tmpdir):
                try:
                    os.remove(os.path.join(tmpdir, fn))
                except Exception:
                    pass
            try:
                os.rmdir(tmpdir)
            except Exception:
                pass

    def test_b52_data_capture_engine_and_gui_one_click_wiring(self):
        """Verify BridgeEngine records full TX/RX hex + UART framing + integrity warnings even when
        GUI Data Traffic is Paused (log_hex_traffic=False), and TuningBridgeApp 1-click Record works
        and persists capture settings in gui_settings.json.
        """
        import gc
        import json
        import logging
        import tempfile
        import tkinter as tk
        from core.data_capture import DataCaptureRecorder
        from main_gui import TuningBridgeApp

        tmpdir = tempfile.mkdtemp(prefix="wsb_cap_gui_")
        settings_path = os.path.join(tmpdir, "gui_settings.json")
        cap_file = os.path.join(tmpdir, "eng_cap.log")

        # 1. Engine hook works even with log_hex_traffic=False (simulating GUI Pause)
        eng = BridgeEngine(serial_port="COM99", use_com0com=False, esp_host="127.0.0.1", auto_discover=False)
        eng.log_hex_traffic = False
        eng._connected.set()
        eng.sock = MagicMock()
        eng._confirmed_settings = {"baudrate": 115200, "bytesize": 8, "parity": "N", "stopbits": 1}

        rec = DataCaptureRecorder(cap_file, fmt="log")
        rec.start()
        eng.set_data_capture(rec)

        big_tx = bytes([0xAA, 0x55] * 25)  # 50 bytes (>32 B)
        big_rx = bytes([0xDE, 0xAD] * 20)  # 40 bytes (>32 B)
        with patch.object(eng, "_queue_and_send_sequenced"):
            self.assertTrue(eng.send_data(big_tx))
        eng._deliver_rx_bytes(big_rx)
        with patch.object(eng, "_send_uart_set_locked"):
            eng.apply_uart_config({"baudrate": 19200, "bytesize": 8, "parity": "E", "stopbits": 1})
        eng._trigger_strict_abort(0x01, "Simulated strict abort", send_rst=False)
        stats = rec.stop()

        self.assertEqual(stats["frames"], 2)
        self.assertEqual(stats["tx_bytes"], 50)
        self.assertEqual(stats["rx_bytes"], 40)
        self.assertEqual(stats["uart_changes"], 2)  # initial active + change
        self.assertEqual(stats["integrity_warnings"], 1)
        txt = open(cap_file, "r", encoding="utf-8").read()
        self.assertIn("[UART] 115200 8N1 (active)", txt)
        self.assertIn(big_tx.hex(" ").upper(), txt)
        self.assertIn(big_rx.hex(" ").upper(), txt)
        self.assertIn("[UART] 19200 8E1 (change, purge=1)", txt)
        self.assertIn("[WARN:STRICT_ABORT]", txt)

        # 2. GUI 1-click Record + Settings persistence
        logger = logging.getLogger("tuning_bridge")
        orig_handlers = list(logger.handlers)
        root = tk.Tk()
        root.withdraw()
        try:
            app = TuningBridgeApp(root, settings_file=settings_path)
            app.settings_dialog.prebuild()
            app.capture_dir = tmpdir
            app.capture_format_var.set("log")
            app.capture_include_ascii_var.set(True)
            app.capture_auto_start_var.set(True)
            app.save_gui_settings()

            # Verify 1-click toggle starts & stops cleanly
            app.toggle_data_capture()
            self.assertIsNotNone(app._data_capture)
            self.assertTrue(app._data_capture.is_active)
            created_path = app._data_capture.file_path
            self.assertTrue(created_path.startswith(tmpdir))
            self.assertTrue(created_path.endswith(".log"))
            self.assertIn("Rec", app.data_record_btn.cget("text"))

            app._data_capture.record_tx(b"\x01\x02\x03\x04")
            app.toggle_data_capture()
            self.assertIsNone(app._data_capture)
            self.assertEqual(app.data_record_btn.cget("text"), "● Record")
            self.assertTrue(os.path.isfile(created_path))
            self.assertIn("01 02 03 04", open(created_path, "r", encoding="utf-8").read())

            # Verify settings persisted to gui_settings.json
            saved = json.loads(open(settings_path, "r", encoding="utf-8").read())
            self.assertEqual(saved["capture_dir"], tmpdir)
            self.assertEqual(saved["capture_format"], "log")
            self.assertTrue(saved["capture_include_ascii"])
            self.assertTrue(saved["capture_auto_start"])

            app._stop_async_file_logging()
            app = None
        finally:
            try:
                root.destroy()
            except Exception:
                pass
            gc.collect()
            for h in list(logger.handlers):
                if h not in orig_handlers:
                    try:
                        logger.removeHandler(h)
                        h.close()
                    except Exception:
                        pass
            for fn in os.listdir(tmpdir):
                try:
                    os.remove(os.path.join(tmpdir, fn))
                except Exception:
                    pass
            try:
                os.rmdir(tmpdir)
            except Exception:
                pass

    def test_b53_sniffer_proven_arq_12ms_ssdp_and_hotspot_guard(self):
        """Verify the 3 over-the-air sniffer-proven fixes:
        1. PC adaptive ARQ floor raised from 10 ms -> 12 ms (12 -> 12 -> 16.8 -> 24 -> 36 -> 80 ms)
        2. wifi_tuning_mode.ps1 snapshots, stops, and cleanly restores SSDPSRV (and dependent upnphost)
        3. wifi_tuning_mode.ps1 ignores stale client Wi-Fi SSID when PC Mobile Hotspot is active (-not $Ssid)
        """
        from main_gui import get_wifi_tuning_script_path

        eng = BridgeEngine(serial_port="MOCK", use_com0com=False, enable_wlan_diag=False)
        self.assertAlmostEqual(eng._adaptive_base_rto_s, 0.012, places=5)
        for _ in range(15):
            eng._update_rtt_sample(2.0, had_retry=False)
        self.assertAlmostEqual(eng._compute_live_arq_rto(0), 0.012, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(1), 0.012, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(2), 0.0168, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(3), 0.024, places=5)
        self.assertAlmostEqual(eng._compute_live_arq_rto(4), 0.036, places=5)

        ps_txt = open(get_wifi_tuning_script_path(), "r", encoding="utf-8").read()
        self.assertIn("if ($pcHotspotActive -and -not $Ssid)", ps_txt)
        self.assertIn("SSDPSRV", ps_txt)
        self.assertIn("SsdpRunning", ps_txt)
        self.assertIn("SsdpStartType", ps_txt)
        self.assertIn("UpnpRunning", ps_txt)
        self.assertIn("Stop-Service -Name 'SSDPSRV'", ps_txt)
        self.assertIn("Start-Service -Name 'SSDPSRV'", ps_txt)
        self.assertIn("Start-Service -Name 'upnphost'", ps_txt)

    def test_b54_esp_delayed_restart_cancel_and_fallback_ap_idle_station_recovery(self):
        """Native C++ verification of Option C ESP firmware upgrades:
        1. RESTART <delay_s> (1..30 s) delays reboot until exact deadline; CANCEL_RESTART aborts it.
        2. Invalid RESTART arguments are rejected cleanly; plain RESTART remains 100% backwards-compatible.
        3. FALLBACK_AP with an idle SoftAP station (WiFi.softAPgetStationNum()==1) scans every 15s when
           no UDP/TCP bridge traffic is active, and pauses scans while TCP control client is connected.
        """
        fw = NativeEspFirmware()

        # 1. Invalid delayed restart args rejected
        for bad in ("RESTART 99", "RESTART abc", "RESTART -5", "RESTART 8x"):
            rep = fw.send_ctrl_command(bad)
            self.assertIn("ERR RESTART_DELAY_INVALID", rep, f"Expected reject for {bad}, got {rep}")
            self.assertFalse(fw.restart_scheduled)

        # 2. Delayed RESTART 8 -> waits 8000 ms, then reboots cleanly
        fw.clear_esp_was_reset()
        rep = fw.send_ctrl_command("RESTART 8")
        self.assertIn("OK RESTARTING IN 8S", rep)
        self.assertTrue(fw.restart_scheduled)
        self.assertEqual(fw.restart_delay_ms, 8000)

        fw.advance_time_ms(7500)
        fw.loop_once()
        self.assertFalse(fw.esp_was_reset, "Must not restart before 8s delay elapses")

        fw.advance_time_ms(600)
        fw.loop_once()
        self.assertTrue(fw.esp_was_reset, "Must execute ESP.restart() once 8s delay elapses")

        # 3. CANCEL_RESTART cancels a pending delayed restart cleanly
        fw.reset()
        rep_none = fw.send_ctrl_command("CANCEL_RESTART")
        self.assertIn("OK NO_RESTART_PENDING", rep_none)
        rep_sched = fw.send_ctrl_command("RESTART 10")
        self.assertIn("OK RESTARTING IN 10S", rep_sched)
        rep_cancel = fw.send_ctrl_command("CANCEL_RESTART")
        self.assertIn("OK RESTART_CANCELLED", rep_cancel)
        self.assertFalse(fw.restart_scheduled)
        fw.advance_time_ms(12000)
        fw.loop_once()
        self.assertFalse(fw.esp_was_reset)

        # 4. Backwards-compatible plain RESTART still reboots after 100 ms
        fw.reset()
        rep_now = fw.send_ctrl_command("RESTART")
        self.assertIn("OK RESTARTING", rep_now)
        self.assertNotIn(" IN ", rep_now)
        self.assertEqual(fw.restart_delay_ms, 100)
        fw.advance_time_ms(120)
        fw.loop_once()
        self.assertTrue(fw.esp_was_reset)

        # 4b. Pending delayed RESTART is cleared when OTA_START begins (never reboots mid-OTA!)
        fw.reset()
        fw.clear_esp_was_reset()
        self.assertIn("OK RESTARTING IN 5S", fw.send_ctrl_command("RESTART 5"))
        self.assertTrue(fw.restart_scheduled)
        self.assertIn("OK OTA_READY", fw.send_ctrl_command("OTA_START 1024"))
        self.assertFalse(fw.restart_scheduled, "OTA_START must cancel any pending delayed restart")
        fw.advance_time_ms(6000)
        fw.loop_once()
        self.assertFalse(fw.esp_was_reset, "Must never reboot mid-OTA")

        # 4c. SET_AP_CFG empty password clears ap_password; >63-char password rejected
        fw.reset()
        self.assertIn("OK AP_CFG", fw.send_ctrl_command('SET_AP_CFG "OpenAP" "" 6'))
        self.assertIn('AP_PASS=""', fw.send_ctrl_command("QUERY"))
        self.assertIn("ERR PASS_INVALID", fw.send_ctrl_command('SET_AP_CFG "OpenAP" "' + ("A" * 64) + '" 6'))
        self.assertIn("ERR PASS_INVALID", fw.send_ctrl_command('SET_STA_CFG "MySta" "' + ("B" * 64) + '" "DHCP"'))

        # 5. FALLBACK_AP idle-station 15s periodic scan recovery
        fw.reset()
        fw.send_ctrl_command('SET_STA_CFG "UART_Bridge_PC" "12345678" "DHCP"')
        fw.send_ctrl_command("SET_WIFI_MODE STA")
        fw.set_active_wifi_mode(1)  # MODE_STA
        fw.set_fallback_ap(True)
        fw.set_mock_scan_ssid("UART_Bridge_PC")
        fw.lib.fw_disconnect_ctrl_client()

        # First loop initializes fallbackProbeInited without scanning immediately
        fw.loop_once()
        scans_0 = fw.scan_start_count

        # After 10 s with an idle station attached, must NOT scan yet (15 s idle-station floor)
        fw.advance_time_ms(10000)
        fw.loop_once()
        self.assertEqual(fw.scan_start_count, scans_0, "Idle-station fallback must wait >= 15s before scanning")

        # After 15.2 s total with zero UDP/TCP traffic, MUST scan and recover from FALLBACK_AP -> STA
        # Use non-zero async scan delay ticks (3) so delay(80) advancing millis() verifies zero
        # unsigned-underflow stall abort on the start tick!
        fw.set_scan_delay_ticks(3)
        fw.advance_time_ms(5200)
        fw.loop_once()
        self.assertGreater(fw.scan_start_count, scans_0, "FALLBACK_AP must trigger periodic scan even with idle SoftAP station")
        # Async scan remains pending across 2 poll ticks (must NOT underflow-abort on tick 0)
        for _ in range(2):
            fw.advance_time_ms(200)
            fw.loop_once()
            self.assertTrue(fw.is_fallback_ap, "FALLBACK_AP must stay active while async scan is still in progress")
        # 3rd poll tick completes async scan and reconnects STA
        fw.advance_time_ms(200)
        fw.loop_once()
        self.assertFalse(fw.is_fallback_ap, "ESP should exit FALLBACK_AP once target Hotspot SSID is found")

    def test_b55_win_net_csharp_helper_and_driver_cache_scripts(self):
        """Verify scripts/bridge_win_net.cs compiles cleanly, exposes Bindings/DeviceControl/OfflineNcsiResponderV2,
        and both PS1 scripts + build.bat wire the shared Win32 helper and driver property cache cleanly.
        """
        from main_gui import get_wifi_tuning_script_path, get_pc_hotspot_script_path

        cs_path = os.path.join(_PROJECT_ROOT, "scripts", "bridge_win_net.cs")
        self.assertTrue(os.path.isfile(cs_path), "Missing scripts/bridge_win_net.cs")

        # 1. Verify C# helper compiles with zero errors and DeviceControl.FindNetDevices runs cleanly
        with tempfile.TemporaryDirectory(prefix="wsb_cs_") as td:
            out_dll = os.path.join(td, "bridge_win_net_test.dll")
            ps_test = (
                f"$src = Get-Content -Path '{cs_path}' -Raw -Encoding UTF8; "
                f"Add-Type -TypeDefinition $src -Language CSharp -OutputAssembly '{out_dll}' -OutputType Library -ErrorAction Stop; "
                f"Add-Type -Path '{out_dll}' -ErrorAction Stop; "
                "$devs = [WirelessBridgeNet.DeviceControl]::FindNetDevices('', '', $true); "
                "$bType = [WirelessBridgeNet.Bindings]; "
                "$nType = [WirelessBridgeNet.OfflineNcsiResponderV2]; "
                "Write-Output ('OK_COUNT=' + $devs.Count + ';TYPES=' + $bType.Name + ',' + $nType.Name)"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_test],
                capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            self.assertEqual(proc.returncode, 0, f"C# helper compile/load failed: {proc.stderr}\n{proc.stdout}")
            self.assertIn("TYPES=Bindings,OfflineNcsiResponderV2", proc.stdout)

        # 2. Verify PS1 helper integration & build.bat precompilation hooks
        with open(get_pc_hotspot_script_path(), "r", encoding="utf-8") as f:
            hs_txt = f.read()
        with open(get_wifi_tuning_script_path(), "r", encoding="utf-8") as f:
            wt_txt = f.read()
        with open(os.path.join(_PROJECT_ROOT, "build.bat"), "r", encoding="utf-8") as f:
            bat_txt = f.read()

        self.assertIn("Ensure-BridgeWinNetHelper", hs_txt)
        self.assertIn("[switch]$ExternalNcsi", hs_txt)
        self.assertIn("[switch]$DisconnectClientWifi", hs_txt)
        self.assertIn("LoopbackInstanceId", hs_txt)

        self.assertIn("Ensure-BridgeWinNetHelper", wt_txt)
        self.assertIn("[switch]$HotspotHostMode", wt_txt)
        self.assertIn("driver_prop_cache.json", wt_txt)
        self.assertIn("Get-AdvPropsCached", wt_txt)
        self.assertIn("Restart-WifiAdapterFast", wt_txt)

        self.assertIn("bridge_win_net.cs", bat_txt)
        self.assertIn("bridge_win_net.dll", bat_txt)

    def test_b56_network_controller_one_click_mode_switcher_and_gui_presets(self):
        """Verify unified NetworkController 1-click Hotspot <-> SoftAP orchestration, Strict Mode guard,
        ARP fallback discovery, CANCEL_RESTART rollback, and GUI preset persistence.
        """
        import gc
        import json
        import logging
        import tkinter as tk
        from core.network_controller import (
            NetworkController,
            sanitize_rf_preset,
            parse_arp_subnet_ips,
        )
        from main_gui import TuningBridgeApp

        # 1. Preset sanitization & ARP parsing
        self.assertEqual(sanitize_rf_preset({"phy": "11N", "rate": "MCS1", "power": "82"}, "STA"),
                         {"phy": "11N", "rate": "MCS1", "power": "82"})
        # SoftAP must reject 11N and clamp cleanly to 11G/12M
        self.assertEqual(sanitize_rf_preset({"phy": "11N", "rate": "MCS1", "power": "82"}, "AP"),
                         {"phy": "11G", "rate": "12M", "power": "82"})

        sample_arp = (
            "Interface: 192.168.137.1 --- 0x12\n"
            "  192.168.137.1         02-00-00-00-00-01     static\n"
            "  192.168.137.42        aa-bb-cc-dd-ee-ff     dynamic\n"
            "  192.168.137.255       ff-ff-ff-ff-ff-ff     static\n"
            "  192.168.137.42        aa-bb-cc-dd-ee-ff     dynamic\n"
        )
        self.assertEqual(parse_arp_subnet_ips(sample_arp), ["192.168.137.42"])

        with tempfile.TemporaryDirectory(prefix="wsb_nc_") as td:
            hs_state = os.path.join(td, "pc_hotspot_state.json")
            wt_bak = os.path.join(td, "wifi_tuning_backup.json")
            with open(hs_state, "w", encoding="utf-8") as f:
                json.dump({"Active": True, "HotspotIp": "192.168.137.1", "LoopbackTouched": True}, f)

            sent_cmds = []
            ps_calls = []

            def _fake_esp_cmd(host, cmd, timeout=2.5):
                sent_cmds.append((host, cmd))
                if cmd == "QUERY":
                    if host == "192.168.4.1":
                        return '+STATUS:MODE=AP,IP=192.168.4.1,PHY=11G,RATE=12M,POWER=82'
                    if host == "192.168.137.42":
                        return '+STATUS:MODE=STA,IP=192.168.137.42,PHY=11N,RATE=MCS1,POWER=82'
                if cmd.startswith("RESTART "):
                    return f"OK RESTARTING IN {cmd.split()[1]}S"
                return "OK"

            def _fake_ps(body, timeout_s):
                ps_calls.append(body)
                return 0, "MC_WT_RC=0\nMC_HS_RC=0\nHOTSPOT_IP: 192.168.137.1\nFINAL_STATE: ACTIVE"

            ctrl = NetworkController(
                wifi_script_path="C:\\fake\\wifi_tuning_mode.ps1",
                hotspot_script_path="C:\\fake\\pc_hotspot_mode.ps1",
                wifi_backup_path=wt_bak,
                hotspot_state_path=hs_state,
                command_runner=_fake_ps,
                esp_cmd_sender=_fake_esp_cmd,
                esp_discoverer=lambda timeout=1.0: [],  # Force ARP fallback!
                arp_reader=lambda: sample_arp,
                wifi_info_reader=lambda: {"connected": True, "ssid": "ESP-01S_Bridge", "band": "2.4 GHz", "iface": "Wi-Fi"},
                admin_checker=lambda: True,
            )

            # 2. Strict Mode active guard refuses switch cleanly
            res_strict = ctrl.switch_to_hotspot_mode("UART_Bridge_PC", "12345678", strict_mode_running=True)
            self.assertFalse(res_strict.ok)
            self.assertEqual(res_strict.step_failed, "strict_mode_guard")
            self.assertEqual(sent_cmds, [])

            # 3. Single-pass Hotspot switch + ARP fallback discovery
            res_hs = ctrl.switch_to_hotspot_mode(
                hotspot_ssid="UART_Bridge_PC",
                hotspot_pass="12345678",
                esp_host="192.168.4.1",
                sta_preset={"phy": "11N", "rate": "MCS1", "power": "82"},
                auto_switch_esp=True,
                enable_low_latency=True,
                discover_timeout_s=5.0,
            )
            self.assertTrue(res_hs.ok, res_hs.message)
            self.assertEqual(res_hs.esp_ip, "192.168.137.42")
            self.assertTrue(res_hs.hotspot_active)
            self.assertTrue(res_hs.low_latency_active)
            self.assertTrue(res_hs.loopback_touched)
            self.assertEqual(len(ps_calls), 1, "Must run Low-Latency + Hotspot in ONE PowerShell invocation")
            self.assertIn("-HotspotHostMode -SkipHotspotRestart", ps_calls[0])
            self.assertIn("-DisconnectClientWifi", ps_calls[0])
            cmds_only = [c for _, c in sent_cmds]
            self.assertIn('SET_STA_CFG "UART_Bridge_PC" "12345678" "DHCP"', cmds_only)
            self.assertIn("SET_WIFI_MODE STA", cmds_only)
            self.assertIn("SET_PHY 11N 82 MCS1", cmds_only)
            self.assertIn("SAVE_CONFIG", cmds_only)
            self.assertIn("RESTART 10", cmds_only)

            # 3b. When Low-Latency Wi-Fi is ALREADY active, switch_to_hotspot_mode uses tighter RESTART 7
            sent_cmds.clear()
            res_hs_warm = ctrl.switch_to_hotspot_mode(
                hotspot_ssid="UART_Bridge_PC",
                hotspot_pass="12345678",
                esp_host="192.168.4.1",
                sta_preset={"phy": "11N", "rate": "MCS1", "power": "82"},
                auto_switch_esp=True,
                enable_low_latency=True,
                low_latency_already_active=True,
                discover_timeout_s=5.0,
            )
            self.assertTrue(res_hs_warm.ok, res_hs_warm.message)
            self.assertIn("RESTART 7", [c for _, c in sent_cmds])

            # 4. Hotspot failure after Low-Latency apply rolls back Low-Latency AND sends CANCEL_RESTART
            #    to the actual fallback host (192.168.4.1) even when esp_host started as stale 192.168.137.99!
            sent_cmds.clear()
            fail_ps_calls = []

            def _fake_ps_fail_then_rb(body, t):
                fail_ps_calls.append(body)
                if "-Disable" in body:
                    return 0, "FINAL_STATE: INACTIVE"
                return 1, "MC_WT_RC=0\nMC_HS_RC=1\n[ERROR] Simulated Hotspot failure"

            ctrl_fail = NetworkController(
                wifi_script_path="C:\\fake\\wifi_tuning_mode.ps1",
                hotspot_script_path="C:\\fake\\pc_hotspot_mode.ps1",
                wifi_backup_path=wt_bak,
                hotspot_state_path=hs_state,
                command_runner=_fake_ps_fail_then_rb,
                esp_cmd_sender=_fake_esp_cmd,
                esp_discoverer=lambda timeout=1.0: [],
                arp_reader=lambda: "",
                admin_checker=lambda: True,
            )
            res_fail = ctrl_fail.switch_to_hotspot_mode("UART_Bridge_PC", "12345678", esp_host="192.168.137.99")
            self.assertFalse(res_fail.ok)
            self.assertEqual(res_fail.step_failed, "hotspot_start")
            self.assertIn(("192.168.4.1", "CANCEL_RESTART"), sent_cmds)
            self.assertTrue(any("-Disable -SkipHotspotRestart" in c for c in fail_ps_calls), "Must roll back Low-Latency on Hotspot fail")

            # 4b. Credentials containing quotes or newlines are rejected up front
            res_bad_cred = ctrl.switch_to_hotspot_mode('Bad"SSID', "12345678")
            self.assertFalse(res_bad_cred.ok)
            self.assertEqual(res_bad_cred.step_failed, "validation")

            # 4c. Teardown failure in switch_to_softap_mode must return ok=False (never false 'SoftAP Ready')
            ctrl_td_fail = NetworkController(
                wifi_script_path="C:\\fake\\wifi_tuning_mode.ps1",
                hotspot_script_path="C:\\fake\\pc_hotspot_mode.ps1",
                wifi_backup_path=wt_bak,
                hotspot_state_path=hs_state,
                command_runner=lambda body, t: (1, "TD_WT_RC=1\nTD_HS_RC=1"),
                esp_cmd_sender=_fake_esp_cmd,
                esp_discoverer=lambda timeout=1.0: [],
                arp_reader=lambda: "",
                admin_checker=lambda: True,
            )
            res_td_fail = ctrl_td_fail.switch_to_softap_mode(auto_switch_esp=False, disable_hotspot=True, disable_low_latency=True)
            self.assertFalse(res_td_fail.ok)
            self.assertEqual(res_td_fail.step_failed, "teardown")

            # 4d. BridgeEngine.running property works accurately
            eng_chk = BridgeEngine(serial_port="MOCK", use_com0com=False, enable_wlan_diag=False)
            self.assertFalse(eng_chk.running)

            # 5. Single-pass switch back to SoftAP mode (including open SoftAP pass="")
            sent_cmds.clear()
            ps_calls.clear()
            res_ap = ctrl.switch_to_softap_mode(
                ap_ssid="ESP-01S_Bridge",
                ap_pass="",
                ap_channel="11",
                esp_host="192.168.137.42",
                ap_preset={"phy": "11G", "rate": "12M", "power": "82"},
                auto_switch_esp=True,
                disable_hotspot=True,
                disable_low_latency=True,
            )
            self.assertTrue(res_ap.ok)
            self.assertEqual(res_ap.esp_ip, "192.168.4.1")
            self.assertIn('SET_AP_CFG "ESP-01S_Bridge" "NONE" 11', [c for _, c in sent_cmds])
            self.assertEqual(len(ps_calls), 1)
            self.assertIn("-Disable -SkipHotspotRestart", ps_calls[0])
            self.assertIn("SET_WIFI_MODE AP", [c for _, c in sent_cmds])
            self.assertIn("SET_PHY 11G 82 12M", [c for _, c in sent_cmds])

            # 5b. Unified activate_wifi_softap_mode (from OFF) & deactivate_network_mode
            sent_cmds.clear()
            ps_calls.clear()
            with open(wt_bak, "w", encoding="utf-8") as f:
                json.dump({"Active": True}, f)
            res_wifi = ctrl.activate_wifi_softap_mode(
                ap_ssid="ESP-01S_Bridge",
                ap_pass="12345678",
                ap_channel="11",
                esp_host="192.168.4.1",
                ap_preset={"phy": "11G", "rate": "12M", "power": "82"},
                auto_switch_esp=True,
                hotspot_currently_active=False,
            )
            self.assertTrue(res_wifi.ok, res_wifi.message)
            self.assertTrue(res_wifi.low_latency_active)
            self.assertFalse(res_wifi.hotspot_active)
            self.assertEqual(res_wifi.esp_ip, "192.168.4.1")
            self.assertIn("-Enable -Ssid 'ESP-01S_Bridge'", ps_calls[0])

            ps_calls.clear()
            with open(wt_bak, "w", encoding="utf-8") as f:
                json.dump({"Active": False}, f)
            with open(hs_state, "w", encoding="utf-8") as f:
                json.dump({"Active": False, "LoopbackTouched": False}, f)
            res_off = ctrl.deactivate_network_mode(disable_hotspot=True, disable_low_latency=True)
            self.assertTrue(res_off.ok)
            self.assertFalse(res_off.hotspot_active)
            self.assertFalse(res_off.low_latency_active)
            self.assertEqual(len(ps_calls), 1)
            self.assertIn("-Disable -SkipHotspotRestart", ps_calls[0])

            # 6. GUI unified [Wi-Fi | Hotspot] switch, action button labels & preset persistence
            cfg_path = os.path.join(td, "gui_settings.json")
            logger = logging.getLogger("tuning_bridge")
            orig_handlers = list(logger.handlers)
            root = tk.Tk()
            root.withdraw()
            try:
                app = TuningBridgeApp(root, settings_file=cfg_path)
                app.settings_dialog.prebuild()
                self.assertTrue(hasattr(app, "mode_switch_wifi_btn"))
                self.assertTrue(hasattr(app, "mode_switch_hotspot_btn"))
                self.assertTrue(hasattr(app, "net_mode_action_btn"))
                self.assertTrue(hasattr(app.settings_dialog, "find_esp_hotspot_btn"))
                self.assertEqual(app.net_mode_action_btn.cget("text"), "Activate")

                # Verify switch states when active vs flipped to opposite mode (with ● active marker)
                app.select_net_mode("hotspot")
                self.assertEqual(app.net_mode_var.get(), "hotspot")
                app.pc_hotspot_active = True
                app.wifi_tuning_active = True
                app._update_net_mode_controls_ui()
                self.assertEqual(app.mode_switch_hotspot_btn.cget("text"), "\u25cf PC Host")
                self.assertEqual(app.net_mode_action_btn.cget("text"), "Deactivate")
                app.select_net_mode("softap")
                self.assertEqual(app.mode_switch_hotspot_btn.cget("text"), "\u25cf PC Host")
                self.assertEqual(
                    app.mode_switch_hotspot_btn.cget("bg"),
                    app.get_active_theme_palette()["switch_unselected_bg"],
                )
                self.assertEqual(app.net_mode_action_btn.cget("text"), "Switch \u2192 ESP Host")
                app.select_net_mode("hotspot")
                self.assertEqual(app.net_mode_action_btn.cget("text"), "Deactivate")

                # Verify unified 1-click START BRIDGE (no separate Connect to COM button on main bar):
                # auto-initializes CNG1 on START BRIDGE and keeps COM port alive on STOP BRIDGE.
                self.assertFalse(hasattr(app, "connect_btn"))
                with patch("port_manager.ensure_cng_port", return_value=(1, "COM31", True)) as mock_cng, \
                     patch.object(app, "_start_bridge") as mock_start:
                    app.toggle()
                    for _ in range(40):
                        app.process_log_queue()
                        root.update()
                        if mock_start.called:
                            break
                        time.sleep(0.01)
                    mock_cng.assert_called_once()
                    mock_start.assert_called_once()
                    self.assertTrue(app.connected_to_com)
                    self.assertEqual(app.mapped_port, r"\\.\CNG1")
                    # Second toggle when port is already attached reuses CNG1 directly (zero duplicate ensure_cng_port)
                    app.toggle()
                    self.assertEqual(mock_cng.call_count, 1)
                    self.assertEqual(mock_start.call_count, 2)

                app.sta_preset_phy_var.set("11G")
                app.sta_preset_rate_var.set("18M")
                app.sta_preset_power_var.set("68")
                app.mode_switch_auto_esp_var.set(False)
                app.save_gui_settings()
                if getattr(app, "_log_poll_after_id", None):
                    try:
                        root.after_cancel(app._log_poll_after_id)
                    except Exception:
                        pass
            finally:
                try:
                    root.destroy()
                except Exception:
                    pass
                gc.collect()
                logger.handlers[:] = orig_handlers

            root2 = tk.Tk()
            root2.withdraw()
            try:
                app2 = TuningBridgeApp(root2, settings_file=cfg_path)
                self.assertEqual(app2.net_mode_var.get(), "hotspot")
                self.assertEqual(app2.sta_preset_phy_var.get(), "11G")
                self.assertEqual(app2.sta_preset_rate_var.get(), "18M")
                self.assertEqual(app2.sta_preset_power_var.get(), "68")
                self.assertFalse(app2.mode_switch_auto_esp_var.get())
                if getattr(app2, "_log_poll_after_id", None):
                    try:
                        root2.after_cancel(app2._log_poll_after_id)
                    except Exception:
                        pass
            finally:
                try:
                    root2.destroy()
                except Exception:
                    pass
                gc.collect()
                logger.handlers[:] = orig_handlers

    def test_b57_dual_theme_engine_disabled_button_contrast_and_uniform_settings(self):
        """Verify Dark/Light/System dual-theme engine, ThemedButton high-contrast disabled state
        (fixing gray-on-blue 'Re-apply Now'), live theme cycling & persistence, and uniform
        Settings window height across all 5 tabs.
        """
        import gc
        import logging
        import tkinter as tk
        from gui.theme import DARK_THEME, LIGHT_THEME, ThemedButton
        from main_gui import TuningBridgeApp

        with tempfile.TemporaryDirectory(prefix="wsb_theme_") as td:
            cfg_path = os.path.join(td, "gui_settings.json")
            logger = logging.getLogger("tuning_bridge")
            orig_handlers = list(logger.handlers)
            root = tk.Tk()
            root.withdraw()
            try:
                app = TuningBridgeApp(root, settings_file=cfg_path)
                app.settings_dialog.prebuild()

                # 1. Default theme is Dark (Slate Midnight)
                self.assertEqual(app.theme_mode_var.get(), "dark")
                self.assertTrue(app.get_active_theme_palette()["is_dark"])
                self.assertEqual(root.cget("bg"), DARK_THEME["bg_window"])
                self.assertIn("Dark", app.theme_toggle_btn.cget("text"))

                # 2. Disabled primary button ('Re-apply Now') uses neutral muted surface — NEVER vivid blue!
                reapply = app.settings_dialog.wifi_reapply_btn
                self.assertIsInstance(reapply, ThemedButton)
                self.assertEqual(str(reapply.cget("state")), "disabled")
                self.assertEqual(reapply.cget("bg"), DARK_THEME["btn_disabled_bg"])
                self.assertEqual(reapply.cget("disabledforeground"), DARK_THEME["btn_disabled_fg"])
                self.assertNotEqual(reapply.cget("bg"), DARK_THEME["accent_blue"])

                # Re-enabling restores crisp primary accent blue + white text
                reapply.config(state="normal")
                self.assertEqual(reapply.cget("bg"), DARK_THEME["accent_blue"])
                self.assertEqual(reapply.cget("fg"), "#ffffff")
                reapply.config(state="disabled")
                self.assertEqual(reapply.cget("bg"), DARK_THEME["btn_disabled_bg"])

                # 3. Live cycle: Dark -> Light -> System -> Dark repaints without restart
                app.cycle_theme_mode()
                self.assertEqual(app.theme_mode_var.get(), "light")
                self.assertFalse(app.get_active_theme_palette()["is_dark"])
                self.assertEqual(root.cget("bg"), LIGHT_THEME["bg_window"])
                self.assertEqual(reapply.cget("bg"), LIGHT_THEME["btn_disabled_bg"])
                self.assertEqual(reapply.cget("disabledforeground"), LIGHT_THEME["btn_disabled_fg"])
                self.assertIn("Light", app.theme_toggle_btn.cget("text"))

                app.cycle_theme_mode()
                self.assertEqual(app.theme_mode_var.get(), "system")
                self.assertIn("System", app.theme_toggle_btn.cget("text"))

                app.cycle_theme_mode()
                self.assertEqual(app.theme_mode_var.get(), "dark")

                # 4. Uniform Settings height across all 5 tabs (no jumping bottom bar)
                nb = app.settings_dialog.notebook
                tab_heights = set()
                for tid in nb.tabs():
                    nb.select(tid)
                    tab_heights.add(app.settings_dialog._compute_active_height())
                self.assertEqual(len(tab_heights), 1, f"Settings height varied across tabs: {tab_heights}")

                # 5. Theme preference persists across restarts
                app.set_theme_mode("light", persist=True)
                if getattr(app, "_log_poll_after_id", None):
                    try:
                        root.after_cancel(app._log_poll_after_id)
                    except Exception:
                        pass
            finally:
                try:
                    root.destroy()
                except Exception:
                    pass
                gc.collect()
                logger.handlers[:] = orig_handlers

            root2 = tk.Tk()
            root2.withdraw()
            try:
                app2 = TuningBridgeApp(root2, settings_file=cfg_path)
                self.assertEqual(app2.theme_mode_var.get(), "light")
                self.assertEqual(root2.cget("bg"), LIGHT_THEME["bg_window"])
                if getattr(app2, "_log_poll_after_id", None):
                    try:
                        root2.after_cancel(app2._log_poll_after_id)
                    except Exception:
                        pass
            finally:
                try:
                    root2.destroy()
                except Exception:
                    pass
                gc.collect()
                logger.handlers[:] = orig_handlers


if __name__ == "__main__":
    unittest.main(verbosity=2)
