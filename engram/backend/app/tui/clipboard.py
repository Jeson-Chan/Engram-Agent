"""Cross-platform clipboard helper for Engram TUI (stdlib only).

Writes selected text to both the native OS clipboard (Win32 API / pbcopy /
wl-copy / xclip / xsel) and Textual's OSC 52 ``app.copy_to_clipboard`` when an
``App`` instance is supplied.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
from typing import Any

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

_POSIX_CLIPBOARD_COMMANDS: tuple[list[str], ...] = (
    ["wl-copy"],
    ["xclip", "-selection", "clipboard"],
    ["xsel", "--clipboard", "--input"],
)


def _copy_windows_clipboard(text: str) -> bool:
    """Copy Unicode text to the Windows clipboard via Win32 ctypes APIs."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False

    try:
        user32 = windll.user32
        kernel32 = windll.kernel32

        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_bool
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = ctypes.c_bool
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_bool

        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_bool
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p

        data = text.encode("utf-16-le") + b"\x00\x00"
        if not user32.OpenClipboard(None):
            return False

        hglobal: Any = None
        owned = False
        try:
            if not user32.EmptyClipboard():
                return False
            hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hglobal:
                return False
            owned = True
            ptr = kernel32.GlobalLock(hglobal)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hglobal)
            if not user32.SetClipboardData(CF_UNICODETEXT, hglobal):
                return False
            owned = False
            return True
        finally:
            if owned and hglobal:
                kernel32.GlobalFree(hglobal)
            user32.CloseClipboard()
    except Exception:
        return False


def _run_clipboard_command(cmd: list[str], payload: bytes) -> bool:
    """Run a native clipboard CLI tool with UTF-8 stdin."""
    exe = shutil.which(cmd[0])
    if not exe:
        return False
    try:
        subprocess.run(
            [exe, *cmd[1:]],
            input=payload,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=True,
        )
        return True
    except Exception:
        return False


def _copy_native_clipboard(text: str) -> bool:
    """Copy text to the OS native clipboard without external Python packages."""
    if sys.platform == "win32":
        return _copy_windows_clipboard(text)

    payload = text.encode("utf-8")
    if sys.platform == "darwin":
        return _run_clipboard_command(["pbcopy"], payload)

    for cmd in _POSIX_CLIPBOARD_COMMANDS:
        if _run_clipboard_command(cmd, payload):
            return True
    return False


def copy_text_to_clipboard(text: str, *, app: Any = None) -> bool:
    """Copy non-empty ``text`` to native OS clipboard and Textual OSC 52."""
    if not text:
        return False

    native_ok = _copy_native_clipboard(text)
    osc52_ok = False
    if app is not None and hasattr(app, "copy_to_clipboard"):
        try:
            app.copy_to_clipboard(text)
            osc52_ok = True
        except Exception:
            osc52_ok = False

    return native_ok or osc52_ok
