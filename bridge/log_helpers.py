import time
import logging

# Category tags
SYS = "SYS"
PORT = "PORT"
PORT_CFG = "PORT-CFG"
COM2ESP = "COM ➔ ESP"
ESP2COM = "ESP ➔ COM"
DATA_UART = "DATA-UART"
WARN = "WARN"
ERR = "ERR"


def format_hex_snippet(data: bytes, max_bytes: int = 32) -> str:
    """Return a compact space-separated uppercase hex snippet for GUI display.
    Truncates long payloads with an ellipsis.
    """
    if not data:
        return ""
    try:
        snippet = " ".join(f"{b:02X}" for b in data[:max_bytes])
    except Exception:
        s = str(data)
        return (s[:max_bytes * 2] + "...") if len(s) > max_bytes * 2 else s
    if len(data) > max_bytes:
        snippet += " ..."
    return snippet


class CategoryFormatter(logging.Formatter):
    """Formatter that ensures a category tag appears after the timestamp.

    Usage: logger.info("message", extra={"category": COM2ESP})
    If category is not provided, the formatter leaves the tag blank.
    """

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, 'category') or record.category is None:
            record.category = ''

        t = time.localtime(record.created)
        msec = int(record.msecs)
        ts = f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}.{msec:03d}"

        message = super().format(record)
        cat = record.category
        if cat == COM2ESP:
            return f"{ts}  TX \u25b8 {message}"
        if cat == ESP2COM:
            return f"{ts}  RX \u25c2 {message}"
        if cat == DATA_UART:
            return f"{ts}  \u2500\u2500 {message} \u2500\u2500"
        if record.levelno < logging.INFO:
            dbg_tag = f"{cat}/DBG" if cat else "DBG"
            return f"{ts} [{dbg_tag}] {message}"
        if cat:
            return f"{ts} [{cat}] {message}"
        return f"{ts} {message}"

