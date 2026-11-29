"""Minimal Win32 process handles shared by lock, proof, and tunnel."""

import ctypes
import os

from . import settings

WAIT_OBJECT = 0
WAIT_TIMEOUT = 0x102


def _kernel32():
    """Return the kernel32 library, or None off Windows."""
    if os.name != "nt":
        return None

    return ctypes.windll.kernel32


def open_process(pid: int) -> int:
    """Open a waitable handle, or 0 when the process is gone or denied."""
    kernel32 = _kernel32()

    if kernel32 is None or pid <= 0:
        return 0

    return kernel32.OpenProcess(settings.PROCESS_WAIT, False, pid)


def close(handle: int) -> None:
    """Release a handle returned by open_process."""
    kernel32 = _kernel32()

    if kernel32 is not None and handle:
        kernel32.CloseHandle(handle)


def wait(handle: int, milliseconds: int) -> int:
    """Wait for a handle; zero polls. Returns the Win32 wait code."""
    kernel32 = _kernel32()

    if kernel32 is None:
        return WAIT_TIMEOUT

    return kernel32.WaitForSingleObject(handle, int(milliseconds))


def alive(pid: int) -> bool:
    """Return True while the process runs; denied access counts as gone."""
    handle = open_process(pid)

    if not handle:
        return False

    try:
        return wait(handle, 0) == WAIT_TIMEOUT
    finally:
        close(handle)
