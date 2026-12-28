"""Non-blocking Raw Hex + UART Framing Capture Recorder for Wireless Serial Bridge.

Records 100% untruncated TX/RX hex payloads, UART framing changes (baudrate, data bits,
parity, stop bits), inter-frame timing deltas, and data-integrity warning markers
(overruns, gap skips, serial drops, strict aborts) on a dedicated background writer
thread so disk I/O never adds latency to the real-time serial/UDP bridge threads.
"""

import csv
import io
import json
import os
import queue
import threading
import time

CAPTURE_FORMATS = (
    ("log", "Hex Log (.log)"),
    ("jsonl", "JSON Lines (.jsonl)"),
    ("csv", "CSV (.csv)"),
)
VALID_CAPTURE_FORMATS = ("log", "jsonl", "csv")
DEFAULT_CAPTURE_FORMAT = "log"

_QUEUE_MAXSIZE = 16384
_FLUSH_INTERVAL_S = 0.5
_SENTINEL = None


def normalize_capture_format(fmt: str) -> str:
    key = str(fmt or DEFAULT_CAPTURE_FORMAT).strip().lower().lstrip(".")
    if key == "txt":
        return "log"
    return key if key in VALID_CAPTURE_FORMATS else DEFAULT_CAPTURE_FORMAT


def format_uart_framing(settings: dict) -> tuple:
    """Extract normalized (baud: int, bits: int, parity: str, stops: int, label: str)."""
    if not isinstance(settings, dict):
        return 0, 8, "N", 1, "unknown"
    try:
        baud = int(settings.get("baudrate", 0))
    except Exception:
        baud = 0
    try:
        bits = int(settings.get("bytesize", 8))
    except Exception:
        bits = 8
    parity = str(settings.get("parity", "N") or "N").strip().upper()[:1] or "N"
    try:
        stops = int(settings.get("stopbits", 1))
    except Exception:
        stops = 1
    label = f"{baud} {bits}{parity}{stops}" if baud > 0 else f"{bits}{parity}{stops}"
    return baud, bits, parity, stops, label


def generate_capture_path(folder: str, fmt: str = DEFAULT_CAPTURE_FORMAT, prefix: str = "bridge_hex") -> str:
    """Build a collision-safe timestamped capture file path inside `folder`."""
    ext = normalize_capture_format(fmt)
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    candidate = os.path.join(folder, f"{prefix}_{stamp}.{ext}")
    if not os.path.exists(candidate):
        return candidate
    for suffix in range(1, 1000):
        alt = os.path.join(folder, f"{prefix}_{stamp}_{suffix:02d}.{ext}")
        if not os.path.exists(alt):
            return alt
    return os.path.join(folder, f"{prefix}_{stamp}_{int(time.time() * 1000) % 10000}.{ext}")


def _format_hex_full(data: bytes) -> str:
    """Return full untruncated space-separated uppercase hex string."""
    if not data:
        return ""
    return data.hex(" ").upper()


def _format_ascii_preview(data: bytes) -> str:
    """Return printable ASCII representation (non-printable mapped to '.')."""
    if not data:
        return ""
    return "".join(chr(b) if 0x20 <= b <= 0x7E else "." for b in data)


def _fmt_wall_time(t_wall: float) -> str:
    lt = time.localtime(t_wall)
    ms = int((t_wall - int(t_wall)) * 1000.0) % 1000
    return f"{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}"


def _fmt_iso_local(t_wall: float) -> str:
    lt = time.localtime(t_wall)
    ms = int((t_wall - int(t_wall)) * 1000.0) % 1000
    return time.strftime("%Y-%m-%d %H:%M:%S", lt) + f".{ms:03d}"


class DataCaptureRecorder:
    """Asynchronous, non-blocking raw hex + UART framing + integrity-marker file recorder."""

    def __init__(
        self,
        file_path: str,
        fmt: str = None,
        include_ascii: bool = False,
        metadata: dict = None,
        queue_maxsize: int = _QUEUE_MAXSIZE,
    ):
        self.file_path = os.path.abspath(file_path)
        if fmt is None:
            _, ext = os.path.splitext(self.file_path)
            fmt = ext.lstrip(".") or DEFAULT_CAPTURE_FORMAT
        self.fmt = normalize_capture_format(fmt)
        self.include_ascii = bool(include_ascii)
        self.metadata = dict(metadata) if isinstance(metadata, dict) else {}

        self._queue = queue.Queue(maxsize=max(64, int(queue_maxsize)))
        self._thread = None
        self._fh = None
        self._active = False
        self._lock = threading.Lock()

        # Timestamps & active UART framing state (maintained by writer thread)
        self._start_wall = 0.0
        self._start_mono = 0.0
        self._last_mono = 0.0
        self._uart_cfg = (0, 8, "N", 1, "unknown")

        # Live stats (read safely from GUI telemetry tick)
        self.frames_written = 0
        self.bytes_captured = 0
        self.tx_bytes = 0
        self.rx_bytes = 0
        self.uart_changes = 0
        self.integrity_warnings = 0
        self.dropped_events = 0
        self._pending_overflow_count = 0
        self.last_error = None

    @property
    def is_active(self) -> bool:
        return self._active

    def start(self):
        """Open target file and start the background writer thread."""
        with self._lock:
            if self._active:
                return
            parent = os.path.dirname(self.file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            newline = "" if self.fmt == "csv" else "\n"
            self._fh = open(self.file_path, "w", encoding="utf-8", newline=newline)
            self._start_wall = time.time()
            self._start_mono = time.perf_counter()
            self._last_mono = self._start_mono
            self._active = True
            self._write_header()
            self._thread = threading.Thread(
                target=self._writer_loop,
                name="DataCaptureWriter",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout_s: float = 3.0) -> dict:
        """Flush queued records, write session footer, and close file cleanly."""
        with self._lock:
            if not self._active:
                return self.get_stats()
            self._active = False
            thread = self._thread
            self._thread = None

        # Signal writer thread to drain & exit
        try:
            self._queue.put(_SENTINEL, timeout=1.0)
        except Exception:
            pass

        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_s)

        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None
        return self.get_stats()

    def get_stats(self) -> dict:
        return {
            "active": self._active,
            "file_path": self.file_path,
            "format": self.fmt,
            "frames": self.frames_written,
            "bytes": self.bytes_captured,
            "tx_bytes": self.tx_bytes,
            "rx_bytes": self.rx_bytes,
            "uart_changes": self.uart_changes,
            "integrity_warnings": self.integrity_warnings,
            "dropped_events": self.dropped_events,
            "last_error": self.last_error,
        }

    # ---------------- Non-blocking Producer API (Hot-Path Safe) ----------------

    def _enqueue(self, item: tuple):
        if not self._active:
            return
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self.dropped_events += 1
            self._pending_overflow_count += 1

    def record_tx(self, payload: bytes):
        if not self._active or not payload:
            return
        self._enqueue((time.time(), time.perf_counter(), "TX", bytes(payload), None))

    def record_rx(self, payload: bytes):
        if not self._active or not payload:
            return
        self._enqueue((time.time(), time.perf_counter(), "RX", bytes(payload), None))

    def record_uart(self, settings: dict, reason: str = "change", purge: bool = False):
        if not self._active or not isinstance(settings, dict):
            return
        self._enqueue((time.time(), time.perf_counter(), "UART", dict(settings), (str(reason), bool(purge))))

    def record_integrity_warning(self, code: str, detail: str):
        """Record a data-corruption/loss marker (ESP_RX_OVERRUN, GAP_SKIP, SERIAL_DROP, STRICT_ABORT)."""
        if not self._active:
            return
        self._enqueue((time.time(), time.perf_counter(), "WARN", str(code), str(detail)))

    # ---------------- Background Writer Thread ----------------

    def _write_header(self):
        meta = self.metadata
        ver = meta.get("version", "")
        com = meta.get("com_port", "")
        host = meta.get("esp_host", "")
        strict = meta.get("strict_mode", None)
        started_str = _fmt_iso_local(self._start_wall)

        if self.fmt == "log":
            ver_part = f" v{ver}" if ver else ""
            strict_part = f" | Strict={1 if strict else 0}" if strict is not None else ""
            self._fh.write(f"# Wireless Serial Bridge{ver_part} | Raw Hex & UART Capture\n")
            self._fh.write(f"# Started: {started_str} | COM: {com or 'n/a'} | ESP: {host or 'n/a'}{strict_part}\n")
        elif self.fmt == "jsonl":
            rec = {
                "type": "SESSION_START",
                "ts": round(self._start_wall, 6),
                "time": started_str,
                "version": ver,
                "com_port": com,
                "esp_host": host,
                "strict_mode": bool(strict) if strict is not None else False,
            }
            self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        elif self.fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["timestamp", "t_ms", "dt_ms", "type", "baud", "framing", "len", "hex", "note"])
            w.writerow([
                started_str, "0.00", "0.00", "SESSION_START", "", "", 0, "",
                f"version={ver} com={com} esp={host} strict={1 if strict else 0}",
            ])
            self._fh.write(buf.getvalue())
        self._fh.flush()

    def _write_footer(self):
        if self._fh is None:
            return
        now_wall = time.time()
        elapsed_ms = (time.perf_counter() - self._start_mono) * 1000.0
        stopped_str = _fmt_iso_local(now_wall)
        if self.fmt == "log":
            self._fh.write(
                f"# Stopped: {stopped_str} | Frames: {self.frames_written} | "
                f"Bytes: {self.bytes_captured} (TX={self.tx_bytes}, RX={self.rx_bytes}) | "
                f"UART changes: {self.uart_changes} | Integrity warnings: {self.integrity_warnings}"
                + (f" | Capture dropped: {self.dropped_events}" if self.dropped_events else "")
                + "\n"
            )
        elif self.fmt == "jsonl":
            rec = {
                "type": "SESSION_END",
                "ts": round(now_wall, 6),
                "time": stopped_str,
                "t_ms": round(elapsed_ms, 2),
                "frames": self.frames_written,
                "bytes": self.bytes_captured,
                "tx_bytes": self.tx_bytes,
                "rx_bytes": self.rx_bytes,
                "uart_changes": self.uart_changes,
                "integrity_warnings": self.integrity_warnings,
                "dropped_events": self.dropped_events,
            }
            self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        elif self.fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([
                stopped_str, f"{elapsed_ms:.2f}", "0.00", "SESSION_END", "", "",
                self.bytes_captured, "",
                f"frames={self.frames_written} tx={self.tx_bytes} rx={self.rx_bytes} "
                f"uart_changes={self.uart_changes} warnings={self.integrity_warnings} dropped={self.dropped_events}",
            ])
            self._fh.write(buf.getvalue())

    def _emit_event(self, t_wall: float, t_mono: float, kind: str, data, extra):
        t_ms = max(0.0, (t_mono - self._start_mono) * 1000.0)
        dt_ms = max(0.0, (t_mono - self._last_mono) * 1000.0)
        self._last_mono = t_mono
        ts_str = _fmt_wall_time(t_wall)

        if kind == "UART":
            baud, bits, parity, stops, label = format_uart_framing(data)
            self._uart_cfg = (baud, bits, parity, stops, label)
            self.uart_changes += 1
            reason, purge = extra if isinstance(extra, tuple) else ("change", False)
            note = f"{reason}, purge=1" if purge else reason
            if self.fmt == "log":
                self._fh.write(f"{ts_str} (+{dt_ms:6.1f}ms) [UART] {label} ({note})\n")
            elif self.fmt == "jsonl":
                rec = {
                    "type": "UART",
                    "ts": round(t_wall, 6),
                    "time": ts_str,
                    "t_ms": round(t_ms, 2),
                    "dt_ms": round(dt_ms, 2),
                    "baud": baud,
                    "bits": bits,
                    "parity": parity,
                    "stops": stops,
                    "framing": f"{bits}{parity}{stops}",
                    "reason": reason,
                    "purge": bool(purge),
                }
                self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            elif self.fmt == "csv":
                buf = io.StringIO()
                csv.writer(buf).writerow([
                    ts_str, f"{t_ms:.2f}", f"{dt_ms:.2f}", "UART", baud, f"{bits}{parity}{stops}", 0, "", note
                ])
                self._fh.write(buf.getvalue())
            return

        if kind in ("TX", "RX"):
            baud, bits, parity, stops, label = self._uart_cfg
            framing_short = f"{bits}{parity}{stops}"
            nbytes = len(data)
            hex_full = _format_hex_full(data)
            self.frames_written += 1
            self.bytes_captured += nbytes
            if kind == "TX":
                self.tx_bytes += nbytes
            else:
                self.rx_bytes += nbytes

            if self.fmt == "log":
                ascii_part = f"  |{_format_ascii_preview(data)}|" if self.include_ascii else ""
                self._fh.write(f"{ts_str} (+{dt_ms:6.1f}ms) [{kind} {nbytes:4d} B | {label}] {hex_full}{ascii_part}\n")
            elif self.fmt == "jsonl":
                rec = {
                    "type": kind,
                    "ts": round(t_wall, 6),
                    "time": ts_str,
                    "t_ms": round(t_ms, 2),
                    "dt_ms": round(dt_ms, 2),
                    "baud": baud,
                    "bits": bits,
                    "parity": parity,
                    "stops": stops,
                    "framing": framing_short,
                    "len": nbytes,
                    "hex": hex_full,
                }
                if self.include_ascii:
                    rec["ascii"] = _format_ascii_preview(data)
                self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            elif self.fmt == "csv":
                buf = io.StringIO()
                note = _format_ascii_preview(data) if self.include_ascii else ""
                csv.writer(buf).writerow([
                    ts_str, f"{t_ms:.2f}", f"{dt_ms:.2f}", kind, baud, framing_short, nbytes, hex_full, note
                ])
                self._fh.write(buf.getvalue())
            return

        if kind == "WARN":
            code = str(data)
            detail = str(extra or "")
            self.integrity_warnings += 1
            baud, bits, parity, stops, _ = self._uart_cfg
            framing_short = f"{bits}{parity}{stops}"
            if self.fmt == "log":
                self._fh.write(f"{ts_str} (+{dt_ms:6.1f}ms) [WARN:{code}] {detail}\n")
            elif self.fmt == "jsonl":
                rec = {
                    "type": "INTEGRITY_WARN",
                    "code": code,
                    "ts": round(t_wall, 6),
                    "time": ts_str,
                    "t_ms": round(t_ms, 2),
                    "dt_ms": round(dt_ms, 2),
                    "baud": baud,
                    "framing": framing_short,
                    "detail": detail,
                }
                self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            elif self.fmt == "csv":
                buf = io.StringIO()
                csv.writer(buf).writerow([
                    ts_str, f"{t_ms:.2f}", f"{dt_ms:.2f}", f"WARN:{code}", baud, framing_short, 0, "", detail
                ])
                self._fh.write(buf.getvalue())

    def _writer_loop(self):
        last_flush = time.perf_counter()
        dirty = False
        try:
            while True:
                try:
                    item = self._queue.get(timeout=0.2)
                except queue.Empty:
                    if dirty and self._fh is not None:
                        self._fh.flush()
                        dirty = False
                        last_flush = time.perf_counter()
                    continue

                if item is _SENTINEL:
                    break

                # Flush pending capture queue overflow marker first if any records were dropped
                if self._pending_overflow_count > 0:
                    ov = self._pending_overflow_count
                    self._pending_overflow_count = 0
                    self._emit_event(
                        time.time(),
                        time.perf_counter(),
                        "WARN",
                        "CAPTURE_OVERFLOW",
                        f"Capture disk queue full — dropped {ov} record(s); capture may have gaps",
                    )

                self._emit_event(*item)
                dirty = True
                now_p = time.perf_counter()
                if (now_p - last_flush) >= _FLUSH_INTERVAL_S:
                    self._fh.flush()
                    dirty = False
                    last_flush = now_p

            # Drain any remaining items enqueued before sentinel
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is _SENTINEL:
                    continue
                self._emit_event(*item)
                dirty = True

            if self._pending_overflow_count > 0:
                ov = self._pending_overflow_count
                self._pending_overflow_count = 0
                self._emit_event(
                    time.time(),
                    time.perf_counter(),
                    "WARN",
                    "CAPTURE_OVERFLOW",
                    f"Capture disk queue full — dropped {ov} record(s); capture may have gaps",
                )

            self._write_footer()
            if self._fh is not None:
                self._fh.flush()
        except Exception as e:
            self.last_error = str(e)
            self._active = False
        finally:
            with self._lock:
                if self._fh is not None:
                    try:
                        self._fh.flush()
                        self._fh.close()
                    except Exception:
                        pass
                    self._fh = None
