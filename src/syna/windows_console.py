"""Windows console control-event bridge for reliable Ctrl+C shutdown.

Windows delivers Ctrl+C and Ctrl+Break as console control events. Python's
`signal` handlers depend on the interpreter checking pending signals on the
main thread, and a process launched in the background can inherit the
console attribute that tells Windows to ignore Ctrl+C. That combination
explains a server where pressing Ctrl+C prints nothing and does nothing:
the event never reaches the Python handler at all.

This module clears that inherited ignore attribute and registers a native
`SetConsoleCtrlHandler` callback that invokes the shutdown callback directly
from the console control thread. Non-Windows platforms are unaffected.
"""

from __future__ import annotations

import ctypes
import signal
import sys
from collections.abc import Callable

from .config import get_logger

CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1


def _load_kernel32():
    """Load the Windows kernel32 DLL, or return None off Windows."""
    if sys.platform != "win32":
        return None
    return ctypes.WinDLL("kernel32", use_last_error=True)


def console_control_signal(event_type: int) -> int | None:
    """Map a Windows console control event to a Python signal number."""
    if event_type == CTRL_C_EVENT:
        return signal.SIGINT
    if event_type == CTRL_BREAK_EVENT:
        return getattr(signal, "SIGBREAK", signal.SIGINT)
    return None


def clear_inherited_ctrl_c_ignore(kernel32=None) -> bool:
    """Clear the process's inherited ignore-Ctrl+C console attribute.

    Calls `SetConsoleCtrlHandler(NULL, FALSE)`, the documented way to
    restore normal Ctrl+C processing when a launcher inherited the ignore
    attribute. Returns whether the call succeeded; failures are silent
    because the signal path still remains available as a fallback.
    """
    if kernel32 is None:
        try:
            kernel32 = _load_kernel32()
        except OSError:
            return False
    if kernel32 is None:
        return False
    try:
        from ctypes import wintypes

        kernel32.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, wintypes.BOOL]
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        return bool(kernel32.SetConsoleCtrlHandler(None, False))
    except Exception:
        get_logger().debug("Clearing Windows Ctrl+C ignore flag failed", exc_info=True)
        return False


class WindowsConsoleControlBridge:
    """Route native Windows console control events into a callback.

    The callback receives the Python signal number for each Ctrl+C or
    Ctrl+Break event. Installing registers the native handler and clears a
    possibly inherited ignore-Ctrl+C flag; uninstalling removes the native
    handler. The bridge is inert on non-Windows platforms.
    """

    def __init__(
        self,
        on_interrupt: Callable[[int], None],
        kernel32_factory: Callable[[], object | None] | None = None,
    ):
        self._on_interrupt = on_interrupt
        self._kernel32_factory = kernel32_factory or _load_kernel32
        self._kernel32 = None
        self._handler_type = None
        self._callback = None

    def _handle_console_event(self, event_type: int) -> int:
        """Handle one native console event; return 1 when it was consumed."""
        sig = console_control_signal(int(event_type))
        if sig is None:
            return 0
        self._on_interrupt(sig)
        return 1

    def install(self) -> bool:
        """Register the native console control handler; True on success."""
        try:
            kernel32 = self._kernel32_factory()
            if kernel32 is None:
                return False
            from ctypes import wintypes

            handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def callback(event_type):
                return self._handle_console_event(event_type)

            clear_inherited_ctrl_c_ignore(kernel32)
            self._callback = handler_type(callback)
            kernel32.SetConsoleCtrlHandler.argtypes = [handler_type, wintypes.BOOL]
            kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
            if not kernel32.SetConsoleCtrlHandler(self._callback, True):
                self._callback = None
                return False
            self._kernel32 = kernel32
            self._handler_type = handler_type
            return True
        except Exception:
            get_logger().debug(
                "Installing Windows console control handler failed", exc_info=True
            )
            self._kernel32 = None
            self._handler_type = None
            self._callback = None
            return False

    def uninstall(self) -> None:
        """Remove the native console control handler if installed."""
        if self._kernel32 is None or self._callback is None:
            return
        try:
            from ctypes import wintypes

            handler_type = self._handler_type or ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.DWORD
            )
            self._kernel32.SetConsoleCtrlHandler.argtypes = [
                handler_type,
                wintypes.BOOL,
            ]
            self._kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
            self._kernel32.SetConsoleCtrlHandler(self._callback, False)
        except Exception:
            get_logger().debug(
                "Removing Windows console control handler failed", exc_info=True
            )
        self._kernel32 = None
        self._handler_type = None
        self._callback = None
