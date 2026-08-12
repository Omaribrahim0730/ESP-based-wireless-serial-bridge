import datetime
import logging

# Category tags
SYS = "SYS"
PORT = "PORT"
PORT_CFG = "PORT-CFG"  # renamed from CFG-SYNC to imply COM port setting changes
COM2ESP = "COM ➔ ESP"
ESP2COM = "ESP ➔ COM"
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
        # If data isn't bytes-like, fall back to string conversion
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
        # Ensure record has a category attribute for the format string
        if not hasattr(record, 'category') or record.category is None:
            record.category = ''

        # Use local system time instead of UTC so the log clock matches the user's machine.
        local_dt = datetime.datetime.now().astimezone()
        ts = local_dt.strftime('%H:%M:%S.%f')[:-3]

        # Use the standard message formatting but prepend our timestamp + category
        message = super().format(record)
        if record.category:
            return f"{ts} [{record.category}] {message}"
        return f"{ts} {message}"
