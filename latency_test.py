"""
Round-Trip Latency, Endurance & First-Byte Integrity Benchmark Tool (v5.0 ULL-RUDP).
Designed for Wireless UART Bridge (ESP-01S + com0com loopback testing).

Targets:
  • Average RTT Latency : < 20.0 ms
  • Worst-Case (Max) RTT: < 50.0 ms (even over 10+ minutes of continuous connection)

Usage:
    python latency_test.py [COM_PORT] [BAUD_RATE] [NUM_PACKETS] [PAYLOAD_SIZE] [--duration SECONDS]

Examples:
    python latency_test.py
    python latency_test.py COM3 9600 100 1
    python latency_test.py COM3 57600 0 8 --duration 600
"""

import sys
import time
import argparse
import statistics
import ctypes
from ctypes import wintypes
import serial
import serial.tools.list_ports


def enable_high_resolution_timer():
    """Request 1ms timer interrupt resolution on Windows to avoid 15.6ms sleep quantization."""
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def disable_high_resolution_timer():
    """Restore default Windows timer interrupt resolution."""
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


def configure_port_timeouts(port_handle, timeout_ms=500):
    """Configure Windows COMMTIMEOUTS for immediate return on available data."""
    try:
        class COMMTIMEOUTS(ctypes.Structure):
            _fields_ = [
                ('ReadIntervalTimeout', wintypes.DWORD),
                ('ReadTotalTimeoutMultiplier', wintypes.DWORD),
                ('ReadTotalTimeoutConstant', wintypes.DWORD),
                ('WriteTotalTimeoutMultiplier', wintypes.DWORD),
                ('WriteTotalTimeoutConstant', wintypes.DWORD),
            ]

        timeouts = COMMTIMEOUTS()
        timeouts.ReadIntervalTimeout = 0xFFFFFFFF
        timeouts.ReadTotalTimeoutMultiplier = 0xFFFFFFFF
        timeouts.ReadTotalTimeoutConstant = timeout_ms
        timeouts.WriteTotalTimeoutMultiplier = 0
        timeouts.WriteTotalTimeoutConstant = 500
        ctypes.windll.kernel32.SetCommTimeouts(port_handle, ctypes.byref(timeouts))
    except Exception:
        pass


def get_default_port():
    """Try to find the paired com0com CNCB port, or fall back to the first available COM port."""
    try:
        import port_manager
        _, real_port = port_manager.get_cng_details()
        if real_port:
            return real_port
    except Exception:
        pass

    ports = [p.device for p in serial.tools.list_ports.comports()]
    return ports[0] if ports else None


def format_hex(data: bytes) -> str:
    return " ".join(f"0x{b:02X}" for b in data)


def run_first_byte_check(ser) -> bool:
    """Test the very first byte transmitted (0x00) to verify zero spurious prefix bytes."""
    print("-------------------------------------------------------")
    print(" [Step 1] First-Byte Binary Transparency Check")
    print(" Sending single test byte 0x00 and checking loopback...")

    time.sleep(0.05)
    ser.reset_input_buffer()
    ser.reset_output_buffer()

    test_byte = b'\x00'
    t0 = time.perf_counter()
    ser.write(test_byte)

    received = ser.read(1)
    time.sleep(0.01)
    if ser.in_waiting > 0:
        received += ser.read(ser.in_waiting)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if received == test_byte:
        print(f" [PASS] Clean 1-byte loopback: TX=[{format_hex(test_byte)}] -> RX=[{format_hex(received)}]")
        print(f"        First-byte RTT: {elapsed_ms:.2f} ms | ZERO spurious bytes detected!")
        print("-------------------------------------------------------\n")
        return True
    elif len(received) > 1 and received.endswith(test_byte):
        spurious = received[:-len(test_byte)]
        print(f" [BUG DETECTED] Spurious prefix byte(s) received!")
        print(f"        TX: [{format_hex(test_byte)}]")
        print(f"        RX: [{format_hex(received)}]")
        print(f"        Extra prefix bytes: [{format_hex(spurious)}]")
        print("-------------------------------------------------------\n")
        return False
    elif not received:
        print(" [FAIL] Timeout: No response received within 500 ms.")
        print("        Check if ESP Wi-Fi is connected and TX (GPIO1) is jumpered to RX (GPIO3).")
        print("-------------------------------------------------------\n")
        return False
    else:
        print(f" [FAIL] Mismatched data: TX=[{format_hex(test_byte)}] -> RX=[{format_hex(received)}]")
        print("-------------------------------------------------------\n")
        return False


def main():
    enable_high_resolution_timer()
    try:
        _run_benchmark()
    finally:
        disable_high_resolution_timer()


def _run_benchmark():
    parser = argparse.ArgumentParser(description="Wireless UART Bridge v5.0 Latency & Endurance Benchmark")
    parser.add_argument("port", nargs="?", default=None, help="COM port (e.g. COM3)")
    parser.add_argument("baud", nargs="?", type=int, default=9600, help="Baud rate (default: 9600)")
    parser.add_argument("count", nargs="?", type=int, default=100, help="Number of packets (default: 100)")
    parser.add_argument("size", nargs="?", type=int, default=1, help="Payload bytes per packet (default: 1)")
    parser.add_argument("--duration", type=float, default=0.0, help="Run duration in seconds (e.g. 600 for 10 min)")
    args = parser.parse_args()

    port = args.port
    baud = args.baud
    count = args.count
    size = args.size
    duration_s = args.duration

    if not port:
        port = get_default_port()
        if not port:
            print("Error: No COM ports found on system.")
            return
        print(f"Auto-selected COM port: {port}")

    mode_desc = f"{duration_s:.0f}s Endurance" if duration_s > 0 else f"{count} Packets"
    print("\n=======================================================")
    print(" Wireless UART Bridge v5.0 (ULL-RUDP) Benchmark")
    print(f" Port: {port} | Baud: {baud} | Mode: {mode_desc} | Payload: {size} B")
    print(" Targets: Avg < 20.0 ms | Worst-Case (Max) < 50.0 ms")
    print(" Ensure ESP TX (GPIO1) is jumpered to RX (GPIO3)")
    print("=======================================================\n")

    try:
        ser = serial.Serial(port, baudrate=baud, timeout=0.5)
        configure_port_timeouts(ser._port_handle, 500)
    except Exception as e:
        print(f"Error opening port {port}: {e}")
        return

    run_first_byte_check(ser)

    print("-------------------------------------------------------")
    print(" [Step 2] Measuring Round-Trip Latency (Avg <20ms, Max <50ms)")
    print("-------------------------------------------------------")

    latencies_ms = []
    lost = 0
    corrupted = 0
    over_20ms = 0
    over_50ms = 0

    start_time = time.perf_counter()
    last_report_time = start_time
    i = 0

    try:
        while True:
            i += 1
            if duration_s > 0:
                if (time.perf_counter() - start_time) >= duration_s:
                    i -= 1
                    break
            else:
                if i > count:
                    i -= 1
                    break

            payload = bytes([(i + j) & 0xFF for j in range(size)])

            t0 = time.perf_counter()
            ser.write(payload)

            recv = bytearray()
            while len(recv) < size and (time.perf_counter() - t0) < 0.5:
                chunk = ser.read(size - len(recv))
                if chunk:
                    recv.extend(chunk)
                else:
                    break
            t1 = time.perf_counter()

            if len(recv) == size:
                if bytes(recv) != payload:
                    corrupted += 1
                    print(f"  Packet {i:5d}: CORRUPTED TX=[{format_hex(payload[:4])}] RX=[{format_hex(recv[:4])}]")
                else:
                    rtt_ms = (t1 - t0) * 1000.0
                    latencies_ms.append(rtt_ms)
                    if rtt_ms >= 20.0:
                        over_20ms += 1
                    if rtt_ms >= 50.0:
                        over_50ms += 1
                    status = "OK (<20ms)" if rtt_ms < 20.0 else ("WARN (<50ms)" if rtt_ms < 50.0 else "SPIKE (>=50ms)")
                    if duration_s == 0 and (i % 10 == 0 or count <= 20 or rtt_ms >= 20.0):
                        print(f"  Packet {i:4d}/{count}: {rtt_ms:6.2f} ms  [{status}]")
                    elif duration_s > 0 and rtt_ms >= 35.0:
                        elapsed_s = t1 - start_time
                        print(f"  [{elapsed_s:6.1f}s] Packet {i:5d}: {rtt_ms:6.2f} ms  [{status}]")
            else:
                lost += 1
                print(f"  Packet {i:5d}: TIMEOUT (Received {len(recv)}/{size} bytes)")

            # Periodic 10s progress summary during long endurance runs
            if duration_s > 0 and (t1 - last_report_time) >= 10.0 and latencies_ms:
                last_report_time = t1
                elapsed_s = t1 - start_time
                cur_avg = statistics.mean(latencies_ms)
                cur_max = max(latencies_ms)
                print(
                    f"  --> [{elapsed_s:5.0f}s / {duration_s:.0f}s] Sent: {i} | "
                    f"Avg: {cur_avg:5.2f} ms | Max: {cur_max:5.2f} ms | Lost: {lost}"
                )

            time.sleep(0.02)
    except KeyboardInterrupt:
        print("\nBenchmark interrupted by user; computing summary...")

    ser.close()
    total_sent = i

    print("\n=================== Benchmark Summary ===================")
    if latencies_ms:
        latencies_ms.sort()
        avg_ms = statistics.mean(latencies_ms)
        min_ms = min(latencies_ms)
        max_ms = max(latencies_ms)
        median_ms = statistics.median(latencies_ms)
        p95_ms = latencies_ms[min(int(0.95 * len(latencies_ms)), len(latencies_ms) - 1)]
        p99_ms = latencies_ms[min(int(0.99 * len(latencies_ms)), len(latencies_ms) - 1)]
        stdev_ms = statistics.stdev(latencies_ms) if len(latencies_ms) > 1 else 0.0

        print(f"  Packets Sent     : {total_sent}")
        print(f"  Packets Recv     : {len(latencies_ms)} ({100.0 * len(latencies_ms) / max(1, total_sent):.2f}%)")
        print(f"  Packets Lost     : {lost}")
        print(f"  Packets Corrupted: {corrupted}")
        print("---------------------------------------------------------")
        print(f"  Min RTT Latency  : {min_ms:6.2f} ms")
        print(f"  Avg RTT Latency  : {avg_ms:6.2f} ms   (Target: < 20.0 ms)")
        print(f"  Median (P50) RTT : {median_ms:6.2f} ms")
        print(f"  95th %-tile (P95): {p95_ms:6.2f} ms")
        print(f"  99th %-tile (P99): {p99_ms:6.2f} ms")
        print(f"  Max RTT Latency  : {max_ms:6.2f} ms   (Target: < 50.0 ms)")
        print(f"  Jitter (StdDev)  : {stdev_ms:6.2f} ms")
        print(f"  Packets >= 20 ms : {over_20ms}")
        print(f"  Packets >= 50 ms : {over_50ms}")
        print("---------------------------------------------------------")
        avg_ok = avg_ms < 20.0
        max_ok = max_ms < 50.0 and lost == 0 and corrupted == 0
        if avg_ok and max_ok:
            print("  STATUS: ALL TARGETS ACHIEVED (Avg < 20ms & Max < 50ms) [PASS]")
        else:
            print(f"  STATUS: Avg={avg_ms:.2f}ms ({'PASS' if avg_ok else 'FAIL'}), Max={max_ms:.2f}ms ({'PASS' if max_ok else 'FAIL'})")
    else:
        print("  All packets timed out! Check ESP connection and loopback jumper.")
    print("=========================================================\n")


if __name__ == "__main__":
    main()

