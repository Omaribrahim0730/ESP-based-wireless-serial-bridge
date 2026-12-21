"""Win32 API bindings, high-resolution multimedia timers, thread priorities, and COM port timeout management."""

import ctypes
from ctypes import wintypes
import socket
import logging
import sys
import threading
from pathlib import Path

# Defensive import of centralized configuration
try:
    from config import (
        SERIAL_READ_TIMEOUT_MS,
        SERIAL_WRITE_TIMEOUT_MS,
        SERIAL_WRITE_MULTIPLIER_MS,
        PURGE_TXABORT,
        PURGE_RXABORT,
        PURGE_TXCLEAR,
        PURGE_RXCLEAR,
        PURGE_ALL,
        IP_TOS_BEST_EFFORT,
    IP_TOS_VOICE,
        SIO_UDP_CONNRESET,
    )
except ImportError:
    _root = str(Path(__file__).resolve().parent.parent)
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from config import (
        SERIAL_READ_TIMEOUT_MS,
        SERIAL_WRITE_TIMEOUT_MS,
        SERIAL_WRITE_MULTIPLIER_MS,
        PURGE_TXABORT,
        PURGE_RXABORT,
        PURGE_TXCLEAR,
        PURGE_RXCLEAR,
        PURGE_ALL,
        IP_TOS_BEST_EFFORT,
    IP_TOS_VOICE,
        SIO_UDP_CONNRESET,
    )

logger = logging.getLogger(__name__)

class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ('Internal', wintypes.LPVOID),
        ('InternalHigh', wintypes.LPVOID),
        ('Offset', wintypes.DWORD),
        ('OffsetHigh', wintypes.DWORD),
        ('hEvent', wintypes.HANDLE)
    ]


class COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [
        ('ReadIntervalTimeout', wintypes.DWORD),
        ('ReadTotalTimeoutMultiplier', wintypes.DWORD),
        ('ReadTotalTimeoutConstant', wintypes.DWORD),
        ('WriteTotalTimeoutMultiplier', wintypes.DWORD),
        ('WriteTotalTimeoutConstant', wintypes.DWORD),
    ]


class COMSTAT(ctypes.Structure):
    _fields_ = [
        ('fCtsHold', wintypes.DWORD, 1),
        ('fDsrHold', wintypes.DWORD, 1),
        ('fRlsdHold', wintypes.DWORD, 1),
        ('fXoffHold', wintypes.DWORD, 1),
        ('fXoffSent', wintypes.DWORD, 1),
        ('fEof', wintypes.DWORD, 1),
        ('fTxim', wintypes.DWORD, 1),
        ('fReserved', wintypes.DWORD, 25),
        ('cbInQue', wintypes.DWORD),
        ('cbOutQue', wintypes.DWORD),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.GetCurrentThread.argtypes = []
_kernel32.GetCurrentThread.restype = wintypes.HANDLE
_kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
_kernel32.SetThreadPriority.restype = wintypes.BOOL
THREAD_PRIORITY_HIGHEST = 2

_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.SetPriorityClass.restype = wintypes.BOOL
HIGH_PRIORITY_CLASS = 0x00000080

_kernel32.SetProcessWorkingSetSizeEx.argtypes = [
    wintypes.HANDLE,
    ctypes.c_size_t,
    ctypes.c_size_t,
    wintypes.DWORD,
]
_kernel32.SetProcessWorkingSetSizeEx.restype = wintypes.BOOL
QUOTA_LIMITS_HARDWS_MIN_ENABLE = 0x00000001

_kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
_kernel32.SetThreadExecutionState.restype = wintypes.DWORD
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


_PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
_PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
_ProcessPowerThrottling = 4

_kernel32.SetCommTimeouts.argtypes = [wintypes.HANDLE, ctypes.POINTER(COMMTIMEOUTS)]
_kernel32.SetCommTimeouts.restype = wintypes.BOOL

_kernel32.PurgeComm.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.PurgeComm.restype = wintypes.BOOL

_kernel32.ClearCommError.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
_kernel32.ClearCommError.restype = wintypes.BOOL

_kernel32.CreateEventA.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCSTR]
_kernel32.CreateEventA.restype = wintypes.HANDLE

_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD

_kernel32.GetOverlappedResult.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(OVERLAPPED),
    ctypes.POINTER(wintypes.DWORD),
    wintypes.BOOL,
]
_kernel32.GetOverlappedResult.restype = wintypes.BOOL

_kernel32.DeviceIoControl.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(OVERLAPPED),
]
_kernel32.DeviceIoControl.restype = wintypes.BOOL

_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_kernel32.WriteFile.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(OVERLAPPED),
]
_kernel32.WriteFile.restype = wintypes.BOOL

_kernel32.CancelIoEx.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(OVERLAPPED),
]
_kernel32.CancelIoEx.restype = wintypes.BOOL

_kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
_kernel32.ResetEvent.restype = wintypes.BOOL

ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258


def set_process_high_priority():
    """Request HIGH process priority class so the bridge is never starved by background apps."""
    try:
        p = _kernel32.GetCurrentProcess()
        return bool(_kernel32.SetPriorityClass(p, HIGH_PRIORITY_CLASS))
    except Exception:
        return False


def protect_process_from_paging(min_mb: int = 64, max_mb: int = 256) -> dict:
    """Protect the bridge process against slow-HDD pagefile swaps, EcoQoS throttling, and idle sleep.

    1. SetProcessWorkingSetSizeEx(QUOTA_LIMITS_HARDWS_MIN_ENABLE): Pins the bridge's minimum
       working set in physical RAM so Windows never swaps Python/Tk pages out to a slow HDD.
    2. SetProcessInformation(ProcessPowerThrottling): Disables Windows 10/11 EcoQoS throttling
       when the ECU tuning app is in the foreground and the bridge runs in the background.
    3. SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED): Keeps the laptop awake and
       deters idle Windows background maintenance bursts during an active tuning session.
    """
    res = {"working_set_pinned": False, "ecoqos_disabled": False, "awake_locked": False}
    if sys.platform != "win32":
        return res
    try:
        p = _kernel32.GetCurrentProcess()
        min_bytes = max(32, int(min_mb)) * 1024 * 1024
        max_bytes = max(min_mb + 32, int(max_mb)) * 1024 * 1024
        if _kernel32.SetProcessWorkingSetSizeEx(p, min_bytes, max_bytes, QUOTA_LIMITS_HARDWS_MIN_ENABLE):
            res["working_set_pinned"] = True
        else:
            # Soft working-set floor fallback if RAM or privilege policy rejects hard floor
            if _kernel32.SetProcessWorkingSetSizeEx(p, min_bytes, max_bytes, 0):
                res["working_set_pinned"] = True
    except Exception:
        pass

    try:
        set_proc_info = getattr(_kernel32, "SetProcessInformation", None)
        if set_proc_info is not None:
            set_proc_info.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            set_proc_info.restype = wintypes.BOOL
            st = _PROCESS_POWER_THROTTLING_STATE(
                Version=_PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                ControlMask=_PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
                StateMask=0,
            )
            if set_proc_info(_kernel32.GetCurrentProcess(), _ProcessPowerThrottling, ctypes.byref(st), ctypes.sizeof(st)):
                res["ecoqos_disabled"] = True
    except Exception:
        pass

    try:
        if _kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
            res["awake_locked"] = True
    except Exception:
        pass

    return res


def release_execution_state():
    """Release the ES_SYSTEM_REQUIRED awake lock when the bridge stops."""
    if sys.platform != "win32":
        return
    try:
        _kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        pass


def set_thread_high_priority():
    """Request highest real-time thread scheduling priority for I/O forwarding."""
    try:
        h = _kernel32.GetCurrentThread()
        _kernel32.SetThreadPriority(h, THREAD_PRIORITY_HIGHEST)
    except Exception:
        pass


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


def configure_port_timeouts(
    port_handle,
    timeout_ms: int = SERIAL_READ_TIMEOUT_MS,
    write_timeout_ms: int = SERIAL_WRITE_TIMEOUT_MS,
    write_multiplier_ms: int = SERIAL_WRITE_MULTIPLIER_MS,
) -> bool:
    """Configure Windows COMMTIMEOUTS for immediate return on available data and fast write recovery.

    Configures:
      - ReadIntervalTimeout = MAXDWORD (0xFFFFFFFF)
      - ReadTotalTimeoutMultiplier = MAXDWORD (0xFFFFFFFF)
      - ReadTotalTimeoutConstant = timeout_ms (default SERIAL_READ_TIMEOUT_MS = 250 ms)
      - WriteTotalTimeoutMultiplier = write_multiplier_ms (default SERIAL_WRITE_MULTIPLIER_MS = 2 ms/byte)
      - WriteTotalTimeoutConstant = write_timeout_ms (default SERIAL_WRITE_TIMEOUT_MS = 500 ms)

    Args:
        port_handle: Win32 port HANDLE or serial.Serial object.
        timeout_ms: Read slice timeout constant in milliseconds.
        write_timeout_ms: Write base timeout constant in milliseconds.
        write_multiplier_ms: Per-byte write timeout multiplier in milliseconds.

    Returns:
        bool: True on success, False if invalid handle or SetCommTimeouts failed.
    """
    try:
        if hasattr(port_handle, '_port_handle'):
            port_handle = port_handle._port_handle
        if not port_handle or port_handle in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return False
        timeouts = COMMTIMEOUTS()
        timeouts.ReadIntervalTimeout = 0xFFFFFFFF
        timeouts.ReadTotalTimeoutMultiplier = 0xFFFFFFFF
        timeouts.ReadTotalTimeoutConstant = timeout_ms
        timeouts.WriteTotalTimeoutMultiplier = write_multiplier_ms
        timeouts.WriteTotalTimeoutConstant = write_timeout_ms
        res = bool(_kernel32.SetCommTimeouts(port_handle, ctypes.byref(timeouts)))
        if not res:
            logger.warning(f"SetCommTimeouts failed (WinError {ctypes.get_last_error()})")
            return False
        return True
    except Exception as e:
        logger.warning(f"configure_port_timeouts failed: {e}")
        return False


def purge_serial_tx(port_handle) -> bool:
    """Purge unread CNG1 TX (which is COM1 RX) when the application changes baud rate,
    matching standard physical USB-UART driver behavior (discarding stale noise from old baud)."""
    try:
        if hasattr(port_handle, '_port_handle'):
            port_handle = port_handle._port_handle
        if not port_handle or port_handle in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return False
        p_res = bool(_kernel32.PurgeComm(port_handle, PURGE_TXABORT | PURGE_TXCLEAR))
        if not p_res:
            logger.warning(f"PurgeComm(TXABORT|TXCLEAR) failed (WinError {ctypes.get_last_error()})")
            return False
        errors = wintypes.DWORD()
        stat = COMSTAT()
        c_res = bool(_kernel32.ClearCommError(port_handle, ctypes.byref(errors), ctypes.byref(stat)))
        if not c_res:
            logger.warning(f"ClearCommError failed (WinError {ctypes.get_last_error()})")
            return False
        return True
    except Exception as e:
        logger.warning(f"purge_serial_tx failed: {e}")
        return False


def purge_comm_all(port_handle) -> bool:
    """Purge unread RX, abort pending TX, clear driver buffers, and reset COM error flags.

    Calls Win32 PurgeComm(port_handle, PURGE_ALL) and ClearCommError(port_handle, ...).

    Args:
        port_handle: Win32 port HANDLE (int), or a serial.Serial instance.

    Returns:
        bool: True on success, False if invalid handle or failure.
    """
    try:
        if hasattr(port_handle, '_port_handle'):
            port_handle = port_handle._port_handle
        if not port_handle or port_handle in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return False
        errors = wintypes.DWORD()
        stat = COMSTAT()
        p_res = bool(_kernel32.PurgeComm(port_handle, PURGE_ALL))
        if not p_res:
            logger.warning(f"PurgeComm(PURGE_ALL) failed (WinError {ctypes.get_last_error()})")
            return False
        c_res = bool(_kernel32.ClearCommError(port_handle, ctypes.byref(errors), ctypes.byref(stat)))
        if not c_res:
            logger.warning(f"ClearCommError failed (WinError {ctypes.get_last_error()})")
            return False
        return True
    except Exception as e:
        logger.warning(f"purge_comm_all failed: {e}")
        return False


def configure_low_latency_udp_socket(sock: socket.socket):
    """Configure a Windows UDP socket with AC_BE (IP_TOS=0x00) and disable ICMP Port Unreachable resets."""
    # 1. Disable Windows SIO_UDP_CONNRESET so ICMP unreachable never raises WinError 10054
    try:
        connreset_val = getattr(socket, 'SIO_UDP_CONNRESET', SIO_UDP_CONNRESET)
        sock.ioctl(connreset_val, False)
    except Exception:
        pass

    # 2. Explicitly use IP_TOS = 0x00 (802.11e AC_BE, matching ESP8266 activeUdpTos = 0x00).
    #    Avoids WMM AC_VO (0xB8 / DSCP EF) whose tiny cwMax=7 causes backoff collisions under
    #    congestion on Windows systems with DisableUserTOSSetting=0 enabled.
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, IP_TOS_BEST_EFFORT)
    except Exception:
        pass

    # 3. Enlarge kernel socket buffers to prevent local drops during bursts
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
    except Exception:
        pass


class _OwnedEventHandle:
    """RAII wrapper around a Win32 Event HANDLE so exiting threads never leak kernel handles."""
    def __init__(self, handle):
        self.handle = handle

    def close(self):
        h = self.handle
        self.handle = None
        if h:
            try:
                _kernel32.CloseHandle(h)
            except Exception:
                pass

    def __del__(self):
        self.close()


_tls_overlapped = threading.local()


def _get_thread_overlapped_event():
    """Return a reusable thread-local manual-reset Win32 Event handle for OVERLAPPED writes."""
    wrapper = getattr(_tls_overlapped, "h_event_obj", None)
    if wrapper is not None and wrapper.handle:
        _kernel32.ResetEvent(wrapper.handle)
        return wrapper.handle
    h_ev = _kernel32.CreateEventA(None, True, False, None)
    if h_ev:
        _tls_overlapped.h_event_obj = _OwnedEventHandle(h_ev)
    return h_ev


def _discard_thread_overlapped_event():
    """Close and clear the thread-local OVERLAPPED event on abnormal cancellation or thread exit."""
    wrapper = getattr(_tls_overlapped, "h_event_obj", None)
    if wrapper is not None:
        _tls_overlapped.h_event_obj = None
        wrapper.close()


def write_overlapped(port_handle, data: bytes, timeout_ms: int) -> int:
    """WriteFile with reusable thread-local OVERLAPPED event.

    Args:
        port_handle: Win32 port HANDLE (int) or serial.Serial instance.
        data: bytes to write.
        timeout_ms: Total timeout in milliseconds.

    Returns:
        int: Number of bytes actually written (may be < len(data) on timeout).
             Returns len(data) if purged via ERROR_OPERATION_ABORTED (995).
             Never raises unhandled exceptions; returns 0 on failure/timeout.
    """
    try:
        if hasattr(port_handle, '_port_handle'):
            port_handle = port_handle._port_handle
        if not port_handle or port_handle in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return 0
        if not data:
            return 0

        h_event = _get_thread_overlapped_event()
        if not h_event:
            return 0

        ov = OVERLAPPED()
        ov.hEvent = h_event
        written = wintypes.DWORD(0)

        res = _kernel32.WriteFile(
            port_handle,
            data,
            len(data),
            ctypes.byref(written),
            ctypes.byref(ov)
        )

        if res:
            return written.value

        err = ctypes.get_last_error()
        if err == ERROR_OPERATION_ABORTED:
            return len(data)
        if err != ERROR_IO_PENDING:
            logger.warning(f"write_overlapped WriteFile failed (WinError {err})")
            return 0

        wait_res = _kernel32.WaitForSingleObject(ov.hEvent, timeout_ms)
        if wait_res == WAIT_OBJECT_0:
            if _kernel32.GetOverlappedResult(port_handle, ctypes.byref(ov), ctypes.byref(written), False):
                return written.value
            err_res = ctypes.get_last_error()
            if err_res == ERROR_OPERATION_ABORTED:
                return len(data)
            logger.warning(f"write_overlapped GetOverlappedResult failed (WinError {err_res})")
            return written.value
        elif wait_res == WAIT_TIMEOUT:
            _kernel32.CancelIoEx(port_handle, ctypes.byref(ov))
            _kernel32.GetOverlappedResult(port_handle, ctypes.byref(ov), ctypes.byref(written), True)
            return written.value
        else:
            _kernel32.CancelIoEx(port_handle, ctypes.byref(ov))
            _kernel32.GetOverlappedResult(port_handle, ctypes.byref(ov), ctypes.byref(written), True)
            _discard_thread_overlapped_event()
            return written.value

    except Exception as e:
        _discard_thread_overlapped_event()
        logger.warning(f"write_overlapped failed: {e}")
        return 0

