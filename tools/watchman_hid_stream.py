#!/usr/bin/env python3
"""Shared overlapped reader for the stock Watchman HID stream on Windows.

The logger opens the normal 0xFF00:0x0001 input collection with shared,
overlapped read handles.  It never sends output or feature reports.  This is
therefore suitable for observing clean/stock firmware while SteamVR owns the
same receiver.

Watchman report 0x23 contains one 29-byte radio slot.  Report 0x24 contains
two consecutive 29-byte slots.  The slot layout used here follows Valve's
stock format as independently decoded by libsurvive:

    byte 0       upper byte of the 16-bit packet time
    byte 1       size field
    byte 2       lower byte of the 16-bit packet time
    byte 3..     payload (size - 1 bytes)

For Watchman v2 payloads byte 3 is the payload flags byte.  If its IMU bit is
set, byte 4 is the low-resolution remainder of the tracker timestamp.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from watchman_manager_cli import (
    FILE_SHARE_READ,
    FILE_SHARE_WRITE,
    GENERIC_READ,
    INVALID_HANDLE_VALUE,
    OPEN_EXISTING,
    HidDevice,
    WindowsHid,
)


REPORT_ONE_SLOT = 0x23
REPORT_TWO_SLOTS = 0x24

FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258

class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]
























class OverlappedReader:
    def __init__(self, api: WindowsHid) -> None:
        self.api = api
        self.kernel32 = api.kernel32
        self._declare()

    def _declare(self) -> None:
        kernel32 = self.kernel32
        kernel32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(OVERLAPPED),
        ]
        kernel32.ReadFile.restype = wintypes.BOOL
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
        kernel32.ResetEvent.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.GetOverlappedResult.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(OVERLAPPED),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
        ]
        kernel32.GetOverlappedResult.restype = wintypes.BOOL
        kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
        kernel32.CancelIoEx.restype = wintypes.BOOL
        self.api.hid.HidD_FlushQueue.argtypes = [wintypes.HANDLE]
        self.api.hid.HidD_FlushQueue.restype = wintypes.BOOLEAN

    def open(self, device: HidDevice) -> tuple[int, int, OVERLAPPED]:
        handle = self.kernel32.CreateFileW(
            device.path,
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            None,
        )
        if ctypes.cast(handle, ctypes.c_void_p).value == INVALID_HANDLE_VALUE:
            raise OSError(ctypes.get_last_error(), f"shared HID open failed for {device.serial}")
        event = self.kernel32.CreateEventW(None, True, False, None)
        if not event:
            error = ctypes.get_last_error()
            self.kernel32.CloseHandle(handle)
            raise OSError(error, f"CreateEvent failed for {device.serial}")
        overlapped = OVERLAPPED()
        overlapped.hEvent = event
        return handle, event, overlapped
