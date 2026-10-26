"""
Round-Trip Latency and First-Byte Integrity Benchmark Tool.
Designed for Wireless UART Bridge (ESP-01S + com0com loopback testing).

Usage:
    python latency_test.py [COM_PORT] [BAUD_RATE] [NUM_PACKETS] [PAYLOAD_SIZE]

Examples:
    python latency_test.py
    python latency_test.py COM3 9600 50 1
    python latency_test.py COM1 115200 200 8
"""

import sys
import time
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
        timeouts.ReadTotalTimeoutMultiplier = 0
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
    """Format bytes as space-separated hex uppercase string."""
    return " ".join(f"0x{b:02X}" for b in data)


def run_first_byte_check(ser) -> bool:
    """Test the very first byte transmitted (0x00) to verify zero spurious prefix bytes."""
    print("-------------------------------------------------------")
    print(" [Step 1] First-Byte Integrity Check")
    print(" Sending single test byte 0x00 and checking loopback...")

    time.sleep(0.05)
    ser.reset_input_buffer()
    ser.reset_output_buffer()

    test_byte = b'\x00'
    t0 = time.perf_counter()
    ser.write(test_byte)

    # Read response byte(s)
    received = ser.read(1)
    # Check if any extra byte arrived immediately after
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
        print(f" [FAIL] Timeout: No response received within 500 ms.")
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
    port = sys.argv[1] if len(sys.argv) > 1 else None
    baud = int(sys.argv[2]) if len(sys.argv) > 2 else 9600
    count = int(sys.argv[3]) if len(sys.argv) > 3 else 50
    size = int(sys.argv[4]) if len(sys.argv) > 4 else 1

    if not port:
        port = get_default_port()
        if not port:
            print("Error: No COM ports found on system.")
            return
        print(f"Auto-selected COM port: {port}")

    print(f"\n=======================================================")
    print(f" Wireless UART Bridge: Round-Trip Latency & Integrity Test")
    print(f" Port: {port} | Baud: {baud} | Packets: {count} | Payload: {size} B")
    print(f" Ensure ESP TX (GPIO1) is jumpered to RX (GPIO3)")
    print(f"=======================================================\n")

    try:
        ser = serial.Serial(port, baudrate=baud, timeout=0.5)
        configure_port_timeouts(ser._port_handle, 500)
    except Exception as e:
        print(f"Error opening port {port}: {e}")
        return

    # 1. First-Byte Integrity Check
    run_first_byte_check(ser)

    # 2. Main Round-Trip Latency Benchmark
    print("-------------------------------------------------------")
    print(" [Step 2] Measuring Round-Trip Times (Target: < 20 ms)")
    print("-------------------------------------------------------")

    latencies_ms = []
    lost = 0

    for i in range(1, count + 1):
        payload = bytes([(i + j) & 0xFF for j in range(size)])

        t0 = time.perf_counter()
        ser.write(payload)

        # Direct OS-level read without polling loops or artificial sleep
        recv = ser.read(size)
        t1 = time.perf_counter()

        if len(recv) == size:
            rtt_ms = (t1 - t0) * 1000.0
            latencies_ms.append(rtt_ms)
            status = "OK (<20ms)" if rtt_ms < 20.0 else "SLOW (>20ms)"
            if i % 5 == 0 or count <= 20 or rtt_ms >= 20.0:
                print(f"  Packet {i:3d}/{count}: {rtt_ms:6.2f} ms  [{status}]  TX=[{format_hex(payload[:4])}...] RX=[{format_hex(recv[:4])}...]")
        else:
            lost += 1
            print(f"  Packet {i:3d}/{count}: TIMEOUT (Received {len(recv)}/{size} bytes)")

        # Pacing between packets (20ms typical of ECU polling interval)
        time.sleep(0.02)

    ser.close()

    # 3. Benchmark Statistics
    print("\n=================== Benchmark Summary ===================")
    if latencies_ms:
        latencies_ms.sort()
        avg_ms = statistics.mean(latencies_ms)
        min_ms = min(latencies_ms)
        max_ms = max(latencies_ms)
        median_ms = statistics.median(latencies_ms)
        p95_idx = int(0.95 * len(latencies_ms))
        p95_ms = latencies_ms[min(p95_idx, len(latencies_ms) - 1)]
        stdev_ms = statistics.stdev(latencies_ms) if len(latencies_ms) > 1 else 0.0

        print(f"  Packets Sent     : {count}")
        print(f"  Packets Recv     : {len(latencies_ms)} ({100.0 * len(latencies_ms)/count:.1f}%)")
        print(f"  Packets Lost     : {lost}")
        print(f"---------------------------------------------------------")
        print(f"  Min RTT Latency  : {min_ms:6.2f} ms")
        print(f"  Avg RTT Latency  : {avg_ms:6.2f} ms")
        print(f"  Median (P50) RTT : {median_ms:6.2f} ms")
        print(f"  95th %-tile (P95): {p95_ms:6.2f} ms")
        print(f"  Max RTT Latency  : {max_ms:6.2f} ms")
        print(f"  Jitter (StdDev)  : {stdev_ms:6.2f} ms")
        print(f"---------------------------------------------------------")
        if avg_ms < 20.0:
            print(f"  STATUS: TARGET ACHIEVED (< 20 ms round trip) [SUCCESS]")
        else:
            print(f"  STATUS: {avg_ms:.1f} ms (Target was < 20 ms)")
    else:
        print("  All packets timed out! Check ESP connection and loopback jumper.")
    print("=========================================================\n")


if __name__ == "__main__":
    main()
