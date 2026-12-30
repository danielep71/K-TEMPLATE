#!/usr/bin/env python3
"""Find and end one Excel process by its id and start time, on Windows.

A process is named by its id and its start time, a Windows FILETIME (100 ns
intervals since 1601, UTC), as the Excel run records them for the instance it
starts. Each function opens the process by its id and goes on only while its
start time is the recorded one, so a process that reuses the id is never
touched. Nothing here looks a process up by its name.

Off Windows every answer is None: the state cannot be read there.
Standard library only.
"""

from __future__ import annotations

import sys
from typing import Any

QUERY_LIMITED_INFORMATION = 0x1000
TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
# The error of OpenProcess when no process has the id. Any other error, such as
# access denied, says nothing about whether the process runs.
ERROR_INVALID_PARAMETER = 87
# Window class of a standard dialog box, such as a message box or a VBA error.
DIALOG_CLASS = "#32770"
# A variable, not the platform test itself, so that type checkers on any platform
# check both branches.
WINDOWS = sys.platform == "win32"


def _kernel32() -> Any:
    import ctypes  # noqa: PLC0415 - Windows only

    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]


def _last_error() -> int:
    import ctypes  # noqa: PLC0415 - Windows only

    return int(ctypes.get_last_error())  # type: ignore[attr-defined,unused-ignore]


def _gone() -> bool:
    """Whether the OpenProcess that just failed failed because no process has the id."""
    return _last_error() == ERROR_INVALID_PARAMETER


def _start_matches(kernel32: Any, handle: int, start: int) -> bool | None:
    import ctypes  # noqa: PLC0415 - Windows only
    from ctypes import wintypes  # noqa: PLC0415 - Windows only

    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel32.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
        return None
    return ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) == start


def running(process_id: int, start: int) -> bool | None:
    """Whether the process with this id still runs and started at ``start``."""
    if not WINDOWS:
        return None
    import ctypes  # noqa: PLC0415 - Windows only
    from ctypes import wintypes  # noqa: PLC0415 - Windows only

    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(QUERY_LIMITED_INFORMATION, False, process_id)
    if not handle:
        return False if _gone() else None
    try:
        matches = _start_matches(kernel32, handle, start)
        code = wintypes.DWORD()
        if matches is None or not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return matches and code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def end(process_id: int, start: int, wait: float) -> str:
    """End the process with this id while its start time is ``start``, and wait up to
    ``wait`` seconds for it to exit: STOPPED, EXITED (it was gone already, or the id
    now names another process), SURVIVED or UNKNOWN."""
    if not WINDOWS:
        return "UNKNOWN"
    kernel32 = _kernel32()
    access = QUERY_LIMITED_INFORMATION | TERMINATE | SYNCHRONIZE
    handle = kernel32.OpenProcess(access, False, process_id)
    if not handle:
        return "EXITED" if _gone() else "UNKNOWN"
    try:
        matches = _start_matches(kernel32, handle, start)
        if matches is None:
            return "UNKNOWN"
        if not matches:
            return "EXITED"
        kernel32.TerminateProcess(handle, 1)
        ended = kernel32.WaitForSingleObject(handle, int(wait * 1000)) == 0
        return "STOPPED" if ended else "SURVIVED"
    finally:
        kernel32.CloseHandle(handle)


def dialogs(process_id: int) -> list[str] | None:
    """The titles of the visible dialog boxes the process shows, or None where they
    cannot be read."""
    if not WINDOWS:
        return None
    import ctypes  # noqa: PLC0415 - Windows only
    from ctypes import wintypes  # noqa: PLC0415 - Windows only

    user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    found: list[str] = []

    def visit(window: int, _: int) -> bool:
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == process_id and user32.IsWindowVisible(window):
            name = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(window, name, 256)
            if name.value == DIALOG_CLASS:
                title = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(window, title, 512)
                found.append(title.value)
        return True

    prototype = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined,unused-ignore]
        wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    if not user32.EnumWindows(prototype(visit), 0):
        return None
    return found


def describe_dialogs(titles: list[str] | None) -> str:
    """What the dialog check found, for the watchdog's reason."""
    if titles is None:
        return "whether a dialog was open is not known"
    if not titles:
        return "no dialog was open"
    return "a dialog was open: " + ", ".join(repr(title) for title in titles)
