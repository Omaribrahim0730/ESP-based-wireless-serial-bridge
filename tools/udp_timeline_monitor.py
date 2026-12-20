"""
UDP Packet Timeline & Spike Forensic Diagnostic Monitor (ULL-RUDP).

Monitors the exact microsecond timeline of every packet across all 6 stages:
  Stage 1 [PC COM -> Bridge] : App ser.write(COMx) -> Bridge ser.read(CNG1)
  Stage 2 [Bridge Framing]   : Bridge ser.read(CNG1) -> UDP sock.sendto()
  Stage 3 [Wi-Fi Out + ACK]  : UDP sock.sendto() -> [7ms Fast-ARQ Retries] -> ESP PKT_ACK RX
  Stage 4 [ESP UART + Wi-Fi] : ESP PKT_ACK RX -> ESP UART Loopback -> [ESP Retries] -> ESP PKT_DATA RX
  Stage 5 [Bridge -> CNG1]   : ESP PKT_DATA RX -> Bridge ser.write(CNG1)
  Stage 6 [CNG1 -> PC COM]   : Bridge ser.write(CNG1) -> App ser.read(COMx) wakeup

For every latency spike (>= --spike-ms, default 20.0 ms), prints a chronological
microsecond timeline of all serial + UDP events and an automated root-cause verdict:
  • WIFI_BLACKOUT / OFF_CHANNEL_SCAN (Wi-Fi radio blocked for 30-50ms across multiple 7ms retries)
  • WIFI_SINGLE_PACKET_DROP          (1 packet lost in air, recovered by 7ms Fast-ARQ)
  • ESP_TURNAROUND_STALL             (ESP ACKed quickly and had 0 retries, but delayed sending DATA)
  • PC_OS_OR_COM0COM_STALL           (Wi-Fi + ESP were fast, delay happened inside Windows/com0com/threads)

Usage:
  1. Full End-to-End Mode (COMx <-> com0com <-> BridgeEngine <-> UDP <-> ESP):
     (Close 'Wireless serial bridge v7.exe' first so this tool can instrument BridgeEngine directly)
     python tools/udp_timeline_monitor.py [COM_PORT] [BAUD] [COUNT] [SIZE] [--duration SEC] [--spike-ms 20]

  2. Direct UDP Mode (Bypasses com0com/pySerial; tests BridgeEngine UDP <-> ESP directly):
     python tools/udp_timeline_monitor.py --direct-udp --count 200 --spike-ms 20
"""

import sys
import os
import time
import argparse
import threading
import statistics
import logging
import serial
import serial.tools.list_ports

_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
_BRIDGE_DIR = os.path.abspath(os.path.join(_TOOLS_DIR, "..", "bridge"))
for _p in (_BRIDGE_DIR, _TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from config import APP_VERSION
import bridge_engine
from bridge_engine import (
    BridgeEngine,
    enable_high_resolution_timer,
    disable_high_resolution_timer,
    set_process_high_priority,
    set_thread_high_priority,
)
from latency_test import configure_port_timeouts, get_default_port


PKT_NAMES = {
    0x01: "SYN",
    0x02: "SYN_ACK",
    0x03: "DATA",
    0x04: "ACK",
    0x05: "PING",
    0x06: "PONG",
    0x07: "UART_SET",
    0x08: "UART_ACK",
    0x09: "RST",
}


def classify_spike(stages: dict, retries_pc: int, retries_esp: int, dup_ack: bool, rtt_ms: float) -> tuple[str, str]:
    """Classify the root cause of a latency spike from stage deltas and retry telemetry."""
    pc_local_ms = stages['d1_com_to_bridge_ms'] + stages['d2_bridge_tx_ms'] + stages['d5_bridge_rx_ms'] + stages['d6_bridge_to_com_ms']
    wifi_out_ms = stages['d3_wifi_ack_ms']
    esp_and_in_ms = stages['d4_esp_loopback_ms']
    net_total_ms = wifi_out_ms + esp_and_in_ms

    if pc_local_ms >= max(12.0, 0.45 * rtt_ms):
        slowest_pc = max(
            ('App COM Write -> Bridge CNG1 Read (com0com TX / Thread wakeup)', stages['d1_com_to_bridge_ms']),
            ('Bridge CNG1 Read -> UDP sendto()', stages['d2_bridge_tx_ms']),
            ('Bridge UDP RX -> CNG1 Write', stages['d5_bridge_rx_ms']),
            ('Bridge CNG1 Write -> App COM Read (com0com RX / Thread wakeup)', stages['d6_bridge_to_com_ms']),
            key=lambda x: x[1],
        )
        return (
            "PC_OS_OR_COM0COM_STALL",
            f"Windows/com0com local pipeline took {pc_local_ms:.2f} ms (Wi-Fi+ESP only took {net_total_ms:.2f} ms). "
            f"Slowest local stage: {slowest_pc[0]} = {slowest_pc[1]:.2f} ms.",
        )

    if retries_pc >= 2 or retries_esp >= 2 or wifi_out_ms >= 22.0:
        if dup_ack:
            return (
                "WIFI_ADAPTER_TX_QUEUE_FREEZE",
                f"PC sent {retries_pc} Fast-ARQ retries while Wi-Fi took {wifi_out_ms:.2f} ms, and ESP reported "
                f"FLAG_DUP_ACK=True (meaning original + retries arrived at ESP in a burst after PC Wi-Fi adapter "
                f"returned from an off-channel scan or driver stall).",
            )
        if retries_pc >= 2 and wifi_out_ms >= 18.0:
            return (
                "WIFI_BLACKOUT_OUTBOUND",
                f"Wi-Fi channel blocked outbound PC->ESP for {wifi_out_ms:.2f} ms; PC transmitted {retries_pc} "
                f"Fast-ARQ retries (every 7 ms) before ESP received the packet and replied.",
            )
        if retries_esp >= 2 and esp_and_in_ms >= 18.0:
            return (
                "WIFI_BLACKOUT_INBOUND",
                f"ESP received packet in {wifi_out_ms:.2f} ms, but inbound ESP->PC Wi-Fi was blocked for "
                f"{esp_and_in_ms:.2f} ms; ESP had to retry PKT_DATA {retries_esp} times (every 7 ms).",
            )
        return (
            "WIFI_CHANNEL_STALL",
            f"Wi-Fi radio stall of {net_total_ms:.2f} ms (Outbound ACK: {wifi_out_ms:.2f} ms, "
            f"Inbound DATA: {esp_and_in_ms:.2f} ms, PC retries={retries_pc}, ESP retries={retries_esp}).",
        )

    if retries_pc == 1 or retries_esp == 1:
        side = "PC->ESP outbound" if retries_pc == 1 else "ESP->PC inbound"
        return (
            "WIFI_SINGLE_PACKET_DROP",
            f"Single {side} UDP packet dropped in RF air; recovered by 7 ms Fast-ARQ retry "
            f"(PC retries={retries_pc}, ESP retries={retries_esp}, total RTT={rtt_ms:.2f} ms).",
        )

    if wifi_out_ms < 8.0 and retries_esp == 0 and esp_and_in_ms >= 15.0:
        return (
            "WIFI_SOFTAP_QUEUE_OR_ESP_HOLD",
            f"ESP ACKed outbound packet in {wifi_out_ms:.2f} ms, then PKT_DATA arrived {esp_and_in_ms:.2f} ms later "
            f"(if esp_retries=1 arrives <1ms after esp_retries=0, or esp_fast_uart=True, the packet was queued on time "
            f"by the ESP and buffered in the 802.11 Wi-Fi MAC while the PC Wi-Fi card was in power-save/off-channel).",
        )

    return (
        "WIFI_JITTER_NO_LOSS",
        f"No UDP packet loss (PC retries=0, ESP retries=0), but 802.11 CSMA/CA airtime contention delayed "
        f"Wi-Fi delivery (Outbound ACK: {wifi_out_ms:.2f} ms, Inbound DATA: {esp_and_in_ms:.2f} ms).",
    )


def format_timeline_event(ev: dict, t_ref: float, t_prev: float) -> str:
    """Format a single microsecond flight-recorder event relative to packet start t_ref."""
    rel_ms = (ev['t'] - t_ref) * 1000.0
    step_ms = (ev['t'] - t_prev) * 1000.0
    etype = ev['event']

    if etype == 'APP_COM_WRITE':
        desc = f"App ser.write({ev.get('nbytes', 0)} B) on {ev.get('port', 'COM')} started"
    elif etype == 'SER_RX':
        desc = f"Bridge tx_thread read {ev.get('nbytes', 0)} B from CNG1"
    elif etype == 'UDP_TX':
        pname = PKT_NAMES.get(ev.get('pkt_type', 0), 'PKT')
        desc = (
            f"Bridge UDP TX {pname} seq={ev.get('seq')} len={ev.get('nbytes')} B "
            f"(prev_len={ev.get('prev_len')} B)"
        )
    elif etype == 'UDP_RETRY':
        desc = (
            f"Bridge Fast-ARQ RETRY #{ev.get('retry')} seq={ev.get('seq')} "
            f"[{ev.get('reason')}] (packet age={ev.get('age_ms', 0.0):.2f} ms)"
        )
    elif etype == 'UDP_TX_PING':
        desc = f"Bridge UDP TX Keep-Alive PING token={ev.get('token')}"
    elif etype == 'UDP_ACKED':
        desc = (
            f"ESP ACKed PC seq={ev.get('seq')} (total_ack={ev.get('total_ack_ms', 0.0):.2f} ms, "
            f"last_try={ev.get('last_try_ms', 0.0):.2f} ms, pc_retries={ev.get('pc_retries', 0)}, "
            f"dup_ack={ev.get('dup_ack')}, nack={ev.get('nack')})"
        )
    elif etype == 'UDP_RX_ACK':
        desc = (
            f"Bridge UDP RX standalone PKT_ACK ack={ev.get('ack')} "
            f"(dup_ack={ev.get('dup_ack')}, nack={ev.get('nack')})"
        )
    elif etype == 'UDP_RX_PONG':
        desc = f"Bridge UDP RX Keep-Alive PONG token={ev.get('token')} (ping_rtt={ev.get('rtt_ms', 0.0):.2f} ms)"
    elif etype == 'UDP_RX_DATA':
        desc = (
            f"Bridge UDP RX PKT_DATA seq={ev.get('seq')} ack={ev.get('ack')} len={ev.get('nbytes')} B "
            f"(esp_retries={ev.get('esp_retries', 0)}, esp_fast_uart={ev.get('esp_fast_uart', False)}, "
            f"prev_len={ev.get('prev_len', 0)} B, diff={ev.get('diff', 0)})"
        )
    elif etype == 'SER_TX':
        desc = f"Bridge rx_thread wrote {ev.get('nbytes', 0)} B to CNG1 (write_call={ev.get('write_ms', 0.0):.3f} ms)"
    elif etype == 'APP_COM_READ':
        desc = f"App ser.read({ev.get('nbytes', 0)} B) completed on {ev.get('port', 'COM')}"
    else:
        desc = str(ev)

    return f"    +{rel_ms:8.3f} ms  (step +{step_ms:7.3f} ms) | {etype:<14s} | {desc}"


def analyze_packet_window(pkt_num: int, t0: float, t6: float, events: list, port_name: str, direct_udp: bool = False):
    """Extract the 6 stage deltas and retry counts from a packet's event window."""
    ser_rx_ev = next((e for e in events if e['event'] == 'SER_RX' and e['t'] >= t0), None)
    udp_tx_ev = next((e for e in events if e['event'] == 'UDP_TX' and e['t'] >= t0), None)
    tx_seq = udp_tx_ev['seq'] if udp_tx_ev else None

    ack_ev = next(
        (e for e in events if e['event'] == 'UDP_ACKED' and (tx_seq is None or e.get('seq') == tx_seq) and e['t'] >= t0),
        None,
    )
    rx_data_ev = next((e for e in events if e['event'] == 'UDP_RX_DATA' and e['t'] >= t0 and e.get('diff', 0) >= 0), None)
    ser_tx_ev = next((e for e in events if e['event'] == 'SER_TX' and e['t'] >= t0), None)

    t1 = ser_rx_ev['t'] if ser_rx_ev else t0
    t2 = udp_tx_ev['t'] if udp_tx_ev else t1
    t4 = rx_data_ev['t'] if rx_data_ev else t6
    t3 = ack_ev['t'] if ack_ev else min(t4, t6)
    t5 = ser_tx_ev['t'] if ser_tx_ev else t4

    if direct_udp:
        d1 = 0.0
        d2 = (t2 - t0) * 1000.0
        d3 = max(0.0, (t3 - t2) * 1000.0)
        d4 = max(0.0, (t4 - t3) * 1000.0)
        d5 = 0.0
        d6 = max(0.0, (t6 - t4) * 1000.0)
    else:
        d1 = max(0.0, (t1 - t0) * 1000.0)
        d2 = max(0.0, (t2 - t1) * 1000.0)
        d3 = max(0.0, (t3 - t2) * 1000.0)
        d4 = max(0.0, (t4 - t3) * 1000.0)
        d5 = max(0.0, (t5 - t4) * 1000.0)
        d6 = max(0.0, (t6 - t5) * 1000.0)

    retries_pc = ack_ev.get('pc_retries', 0) if ack_ev else sum(
        1 for e in events if e['event'] == 'UDP_RETRY' and (tx_seq is None or e.get('seq') == tx_seq)
    )
    dup_ack = bool(ack_ev.get('dup_ack', False)) if ack_ev else False
    retries_esp = rx_data_ev.get('esp_retries', 0) if rx_data_ev else 0

    stages = {
        'd1_com_to_bridge_ms': d1,
        'd2_bridge_tx_ms': d2,
        'd3_wifi_ack_ms': d3,
        'd4_esp_loopback_ms': d4,
        'd5_bridge_rx_ms': d5,
        'd6_bridge_to_com_ms': d6,
    }
    rtt_ms = (t6 - t0) * 1000.0
    verdict_code, verdict_detail = classify_spike(stages, retries_pc, retries_esp, dup_ack, rtt_ms)

    full_events = [{'t': t0, 'event': 'APP_COM_WRITE', 'nbytes': udp_tx_ev.get('nbytes', 1) if udp_tx_ev else 1, 'port': port_name}]
    full_events.extend(events)
    full_events.append({'t': t6, 'event': 'APP_COM_READ', 'nbytes': rx_data_ev.get('nbytes', 1) if rx_data_ev else 1, 'port': port_name})
    full_events.sort(key=lambda x: x['t'])

    return {
        'pkt_num': pkt_num,
        'seq': tx_seq,
        'rtt_ms': rtt_ms,
        'stages': stages,
        'retries_pc': retries_pc,
        'retries_esp': retries_esp,
        'dup_ack': dup_ack,
        'verdict_code': verdict_code,
        'verdict_detail': verdict_detail,
        'events': full_events,
        't0': t0,
    }


def format_spike_report(info: dict) -> str:
    """Build a detailed human-readable forensic report for a latency spike."""
    s = info['stages']
    rtt = info['rtt_ms']
    lines = [
        "",
        "=" * 94,
        f" [SPIKE FORENSIC REPORT] Packet #{info['pkt_num']} (UDP seq={info['seq']}) | Total RTT = {rtt:.3f} ms",
        f" Root-Cause Verdict : [{info['verdict_code']}]",
        f" Explanation        : {info['verdict_detail']}",
        "-" * 94,
        " Stage-by-Stage Breakdown:",
        f"   1. App COM Write -> Bridge CNG1 Read : {s['d1_com_to_bridge_ms']:7.3f} ms  ({100.0 * s['d1_com_to_bridge_ms'] / max(0.001, rtt):5.1f}%)",
        f"   2. Bridge CNG1 Read -> UDP sendto()  : {s['d2_bridge_tx_ms']:7.3f} ms  ({100.0 * s['d2_bridge_tx_ms'] / max(0.001, rtt):5.1f}%)",
        f"   3. UDP sendto() -> ESP PKT_ACK RX    : {s['d3_wifi_ack_ms']:7.3f} ms  ({100.0 * s['d3_wifi_ack_ms'] / max(0.001, rtt):5.1f}%)  [PC Retries: {info['retries_pc']}, DupACK: {info['dup_ack']}]",
        f"   4. ESP PKT_ACK -> ESP PKT_DATA RX    : {s['d4_esp_loopback_ms']:7.3f} ms  ({100.0 * s['d4_esp_loopback_ms'] / max(0.001, rtt):5.1f}%)  [ESP Retries: {info['retries_esp']}]",
        f"   5. ESP PKT_DATA RX -> Bridge Write   : {s['d5_bridge_rx_ms']:7.3f} ms  ({100.0 * s['d5_bridge_rx_ms'] / max(0.001, rtt):5.1f}%)",
        f"   6. Bridge Write -> App COM Read      : {s['d6_bridge_to_com_ms']:7.3f} ms  ({100.0 * s['d6_bridge_to_com_ms'] / max(0.001, rtt):5.1f}%)",
        "-" * 94,
        " Microsecond Event Timeline (relative to Packet Write T0):",
    ]
    t_ref = info['t0']
    t_prev = t_ref
    for ev in info['events']:
        lines.append(format_timeline_event(ev, t_ref, t_prev))
        t_prev = ev['t']
    lines.append("=" * 94)
    return "\n".join(lines)


def run_monitor():
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description=f"UDP Packet Timeline & Spike Forensic Monitor (v{APP_VERSION})")
    parser.add_argument("port", nargs="?", default=None, help="Application COM port (default: auto-detect CNCB/COMx)")
    parser.add_argument("baud", nargs="?", type=int, default=9600, help="Baud rate (default: 9600)")
    parser.add_argument("count", nargs="?", type=int, default=200, help="Number of test packets (default: 200)")
    parser.add_argument("size", nargs="?", type=int, default=1, help="Payload bytes per packet (default: 1)")
    parser.add_argument("--duration", type=float, default=0.0, help="Run duration in seconds (overrides count if > 0)")
    parser.add_argument("--spike-ms", type=float, default=20.0, help="Threshold in ms to dump full packet timeline (default: 20.0)")
    parser.add_argument("--interval-ms", type=float, default=20.0, help="Delay between packets in ms (default: 20.0)")
    parser.add_argument("--esp-ip", type=str, default="192.168.4.1", help="ESP IP address (default: 192.168.4.1)")
    parser.add_argument("--direct-udp", action="store_true", help="Bypass com0com/pySerial and test UDP Port 23 directly")
    parser.add_argument("--log-file", type=str, default="timeline_spike_report.log", help="Output file for forensic spike logs")
    args = parser.parse_args()

    enable_high_resolution_timer()
    set_process_high_priority()
    set_thread_high_priority()

    # Keep console logger quiet for normal bridge messages so timeline output is crystal clear
    quiet_logger = logging.getLogger("timeline_bridge")
    quiet_logger.setLevel(logging.WARNING)
    if not quiet_logger.handlers:
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(logging.Formatter("  [BRIDGE] %(message)s"))
        quiet_logger.addHandler(ch)

    direct_udp = args.direct_udp
    app_port = args.port or get_default_port()

    # Check if \\.\CNG1 is available when not in --direct-udp mode
    if not direct_udp:
        try:
            test_cng = serial.Serial(bridge_engine.COM_PORT, timeout=0.1)
            test_cng.close()
        except Exception:
            print("\n [!] Notice: \\\\.\\CNG1 is currently held open by another process (e.g. 'Wireless serial bridge v7.exe').")
            print("     • To trace the FULL 6-stage pipeline (COMx -> com0com -> BridgeEngine -> UDP -> ESP),")
            print("       close 'Wireless serial bridge v7.exe' and run this command again.")
            print("     • Switching automatically to --direct-udp mode to trace UDP <-> ESP directly right now!\n")
            direct_udp = True

    mode_label = "DIRECT UDP Port 23 (Bypassing com0com)" if direct_udp else f"FULL 6-STAGE PIPELINE ({app_port} <-> CNG1 <-> UDP <-> ESP)"
    dur_label = f"{args.duration:.0f}s Endurance" if args.duration > 0 else f"{args.count} Packets"

    print("\n" + "=" * 94)
    print(f" Wireless UART Bridge v{APP_VERSION} — UDP Packet Timeline & Spike Forensic Monitor")
    print(f" Mode          : {mode_label}")
    print(f" Baud / Payload: {args.baud} baud | {args.size} B payload | {dur_label}")
    print(f" Spike Trigger : Dump full microsecond timeline when RTT >= {args.spike_ms:.1f} ms")
    print(f" Forensic Log  : {os.path.abspath(args.log_file)}")
    print("=" * 94)

    rx_event = threading.Event()
    rx_buf = bytearray()
    rx_lock = threading.Lock()

    engine = BridgeEngine(
        serial_port=bridge_engine.COM_PORT,
        use_com0com=not direct_udp,
        com_setting_policy='force',
        force_settings={'baud': args.baud, 'bytesize': 8, 'parity': 'N', 'stopbits': 1},
        logger=quiet_logger,
        esp_host=args.esp_ip,
        auto_discover=True,
    )

    app_ser = None
    try:
        if direct_udp:
            # Start UDP session directly without opening CNG1
            engine.parser = engine._create_parser()
            orig_deliver = engine._deliver_rx_bytes

            def hooked_deliver(chunk: bytes):
                t_w = time.perf_counter()
                engine._record_timeline('SER_TX', t_perf=t_w, nbytes=len(chunk), write_ms=0.0)
                with rx_lock:
                    rx_buf.extend(chunk)
                    rx_event.set()

            engine._deliver_rx_bytes = hooked_deliver
            print(" Connecting to ESP ULL-RUDP Port 23...")
            engine._connect_esp()
            rx_t = threading.Thread(target=engine.rx_thread, name="RxThread", daemon=True)
            hb_t = threading.Thread(target=engine.heartbeat_thread, name="HeartbeatThread", daemon=True)
            engine._rx_thread_ref = rx_t
            engine._hb_thread_ref = hb_t
            rx_t.start()
            hb_t.start()
        else:
            print(f" Starting in-process BridgeEngine on {bridge_engine.COM_PORT} and connecting to ESP...")
            engine.start()
            t_wait = time.time()
            while not engine.is_connected() and (time.time() - t_wait) < 6.0:
                time.sleep(0.05)
            if not engine.is_connected():
                print(f" [ERROR] BridgeEngine could not establish UDP session with ESP at {engine.esp_host}:{bridge_engine.DATA_PORT}.")
                return

            app_ser = serial.Serial(app_port, baudrate=args.baud, timeout=0.5)
            configure_port_timeouts(app_ser._port_handle, 500)
            time.sleep(0.05)
            app_ser.reset_input_buffer()
            app_ser.reset_output_buffer()

        print(f" Connected to ESP at {engine.esp_host}:{bridge_engine.DATA_PORT}! Running timeline monitor...\n")

        all_infos = []
        spike_count = 0
        verdict_counts = {}
        lost_count = 0

        with open(args.log_file, "a", encoding="utf-8") as logf:
            logf.write(f"\n=== Timeline Monitor Session Started at {time.strftime('%Y-%m-%d %H:%M:%S')} ({mode_label}) ===\n")

            start_perf = time.perf_counter()
            i = 0
            while True:
                i += 1
                if args.duration > 0:
                    if (time.perf_counter() - start_perf) >= args.duration:
                        i -= 1
                        break
                else:
                    if i > args.count:
                        i -= 1
                        break

                payload = bytes([(i + j) & 0xFF for j in range(args.size)])
                t0 = time.perf_counter()

                if direct_udp:
                    with rx_lock:
                        rx_buf.clear()
                        rx_event.clear()
                    engine._last_ser_rx_perf = t0
                    engine.send_data(payload)
                    deadline = t0 + 0.5
                    while True:
                        with rx_lock:
                            if len(rx_buf) >= args.size:
                                recv = bytes(rx_buf[:args.size])
                                break
                        rem = deadline - time.perf_counter()
                        if rem <= 0:
                            with rx_lock:
                                recv = bytes(rx_buf)
                            break
                        rx_event.wait(min(0.005, rem))
                        rx_event.clear()
                    t6 = time.perf_counter()
                else:
                    app_ser.write(payload)
                    recv = bytearray()
                    while len(recv) < args.size and (time.perf_counter() - t0) < 0.5:
                        chunk = app_ser.read(args.size - len(recv))
                        if chunk:
                            recv.extend(chunk)
                        else:
                            break
                    t6 = time.perf_counter()

                # Allow any trailing async timeline callbacks within 0.2ms to settle
                win_events = engine.get_timeline_events(since_t=t0 - 0.005)
                pkt_events = [e for e in win_events if t0 <= e['t'] <= t6 + 0.001]

                if len(recv) == args.size and bytes(recv) == payload:
                    info = analyze_packet_window(
                        pkt_num=i,
                        t0=t0,
                        t6=t6,
                        events=pkt_events,
                        port_name="UDP" if direct_udp else app_port,
                        direct_udp=direct_udp,
                    )
                    all_infos.append(info)
                    rtt = info['rtt_ms']
                    s = info['stages']

                    if rtt >= args.spike_ms:
                        spike_count += 1
                        vcode = info['verdict_code']
                        verdict_counts[vcode] = verdict_counts.get(vcode, 0) + 1
                        report_text = format_spike_report(info)
                        print(report_text)
                        logf.write(report_text + "\n")
                        logf.flush()
                    elif i % 10 == 0 or args.count <= 25:
                        print(
                            f"  Pkt {i:4d}: RTT={rtt:6.2f} ms | "
                            f"COM->Brg={s['d1_com_to_bridge_ms']:4.2f} | "
                            f"BrgTX={s['d2_bridge_tx_ms']:4.2f} | "
                            f"WiFi_ACK={s['d3_wifi_ack_ms']:5.2f} (retry={info['retries_pc']}) | "
                            f"ESP+WiFi_RX={s['d4_esp_loopback_ms']:5.2f} (retry={info['retries_esp']}) | "
                            f"Brg->COM={s['d5_bridge_rx_ms'] + s['d6_bridge_to_com_ms']:4.2f}"
                        )
                else:
                    lost_count += 1
                    dump_lines = [
                        f"\n [TIMEOUT] Packet #{i} timed out after {(t6 - t0) * 1000.0:.1f} ms (received {len(recv)}/{args.size} B):"
                    ]
                    t_prev = t0
                    for ev in pkt_events:
                        dump_lines.append(format_timeline_event(ev, t0, t_prev))
                        t_prev = ev['t']
                    dump_str = "\n".join(dump_lines)
                    print(dump_str)
                    logf.write(dump_str + "\n")
                    logf.flush()

                if args.interval_ms > 0:
                    time.sleep(args.interval_ms / 1000.0)

    except KeyboardInterrupt:
        print("\n Interrupted by user; generating stage-by-stage summary...")
    finally:
        if app_ser and app_ser.is_open:
            app_ser.close()
        engine.stop()
        disable_high_resolution_timer()

    if not all_infos:
        print("\n No packets completed. Check ESP power, Wi-Fi connection, and GPIO1-GPIO3 loopback jumper.")
        return

    def stage_stats(key):
        vals = sorted(x['stages'][key] for x in all_infos)
        n = len(vals)
        return (
            statistics.mean(vals),
            vals[min(int(0.95 * n), n - 1)],
            vals[min(int(0.99 * n), n - 1)],
            max(vals),
        )

    rtts = sorted(x['rtt_ms'] for x in all_infos)
    n = len(rtts)
    print("\n" + "=" * 94)
    print(" AGGREGATE STAGE-BY-STAGE TIMELINE SUMMARY")
    print("=" * 94)
    print(f" Packets Completed : {n} (Lost/Timeout: {lost_count}) | Spikes (>= {args.spike_ms:.1f} ms): {spike_count}")
    print("-" * 94)
    print(f" {'Pipeline Stage':<46s} | {'Avg (ms)':>9s} | {'P95 (ms)':>9s} | {'P99 (ms)':>9s} | {'Max (ms)':>9s}")
    print("-" * 94)

    stage_labels = [
        ('d1_com_to_bridge_ms', '1. App COM Write -> Bridge CNG1 Read'),
        ('d2_bridge_tx_ms',     '2. Bridge CNG1 Read -> UDP sendto()'),
        ('d3_wifi_ack_ms',      '3. UDP sendto() -> ESP PKT_ACK RX (Wi-Fi Out)'),
        ('d4_esp_loopback_ms',  '4. ESP PKT_ACK -> ESP PKT_DATA RX (UART+Wi-Fi)'),
        ('d5_bridge_rx_ms',     '5. ESP PKT_DATA RX -> Bridge CNG1 Write'),
        ('d6_bridge_to_com_ms', '6. Bridge CNG1 Write -> App COM Read'),
    ]
    for key, label in stage_labels:
        avg_v, p95_v, p99_v, max_v = stage_stats(key)
        print(f" {label:<46s} | {avg_v:9.3f} | {p95_v:9.3f} | {p99_v:9.3f} | {max_v:9.3f}")

    print("-" * 94)
    print(
        f" {'TOTAL END-TO-END ROUND TRIP (RTT)':<46s} | "
        f"{statistics.mean(rtts):9.3f} | "
        f"{rtts[min(int(0.95 * n), n - 1)]:9.3f} | "
        f"{rtts[min(int(0.99 * n), n - 1)]:9.3f} | "
        f"{max(rtts):9.3f}"
    )
    print("-" * 94)
    if verdict_counts:
        print(" Spike Root-Cause Breakdown:")
        for vcode, cnt in sorted(verdict_counts.items(), key=lambda x: -x[1]):
            print(f"   • {vcode:<34s} : {cnt} spike(s)")
    else:
        print(f" Zero spikes >= {args.spike_ms:.1f} ms occurred during this run!")
    print("=" * 94 + "\n")


if __name__ == "__main__":
    run_monitor()
