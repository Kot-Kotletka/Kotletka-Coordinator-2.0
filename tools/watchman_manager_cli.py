#!/usr/bin/env python3
"""Windows HID and Manager protocol runtime for Kotletka Coordinator.

The runtime uses Windows SetupAPI/HID directly through ctypes, so no
third-party USB package or driver is required.
"""

from __future__ import annotations

import ctypes
import struct
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable


VID_VALVE = 0x28DE
PID_WATCHMAN = 0x2102
# pid.codes explicitly reserves 1209:000A for development/testing.  It keeps a
# DOG out of Valve's normal Watchman enumeration without requiring a custom
# Windows driver.  It is deliberately *not* a permanent public product ID.
VID_PID_DOG_TEST = (0x1209, 0x000A)
WATCHMAN_USB_IDS = frozenset(((VID_VALVE, PID_WATCHMAN), VID_PID_DOG_TEST))
REPORT_ID = 0xFF
CMD_GET_MANAGER = 0xA2
CMD_SET_RAW_ID = 0xA3
CMD_RESET_RAW_ID = 0xA4
CMD_USB_SYNC = 0xAA
# 0xAD is a real Valve SET_FEATURE operation used by wireless pairing.  The
# pairing-safe v0.13 transport therefore uses the otherwise-generic 0xAE slot.
CMD_VALVE_PAIRING = 0xAD
CMD_VALVE_UNPAIR = 0xAF
# Universal PRIMARY/SHADOW firmware uses two additive commands outside the
# legacy experimental range.  0xC2 owns persistent role/control state and
# 0xC3 exposes the deliberately low-rate Primary uplink RSSI accumulator.
CMD_UNIFIED = 0xC2
CMD_PRIMARY_RSSI = 0xC3
# 0xC4 is a read-only, low-rate snapshot of Valve's stock pairing state plus
# the contemporaneous RADIO and SOF-PLL registers.  It adds no RADIO IRQ hook.
CMD_PAIRING_DIAG = 0xC4
# 0xC5 (unified v1.3.17+) is a read-only snapshot of the cumulative per-hop
# CAT reception counters.  The firmware never clears them on host request;
# consecutive snapshots are subtracted modulo the advertised counter width.
CMD_HOP_COUNTERS = 0xC5
UNIFIED_HOP_COUNT = 7
# USB-SOF sync report minor that carries the frame-1 hop anchor in the
# always-zero upper half of the former 32-bit maximum-error field.
USB_SYNC_HOP_ANCHOR_MINOR = 9
HOP_ANCHOR_VALID = 0x80
HOP_ANCHOR_LOCKED = 0x40
HOP_ANCHOR_HOP_MASK = 0x07
CAPS_MAGIC = b"WMC1"
USB_SYNC_MAGIC = b"WMSF"
USB_SYNC_V2_MAGIC = b"WMS2"
UNIFIED_CONTROL_MAGIC = b"WMU1"
PRIMARY_RSSI_MAGIC = b"WSR1"
PAIRING_DIAG_MAGIC = b"WPD1"
HOP_COUNTERS_MAGIC = b"WHC1"

# A second Coordinator worker must never wait forever behind a Windows HID
# transaction which stopped returning after a USB reset/removal.  This timeout
# covers only the per-device software queue.  The owner of the first command
# keeps its atomic SET_FEATURE -> GET_FEATURE pair; later callers fail quickly
# and can keep the rest of the UI/devices alive.
FEATURE_LOCK_TIMEOUT_SECONDS = 5.0


def cancel_thread_synchronous_io(
    thread: threading.Thread,
) -> tuple[bool, int]:
    """Ask Windows to abort synchronous device I/O issued by ``thread``."""

    native_id = thread.native_id
    if sys.platform != "win32" or native_id is None:
        return False, 0
    kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    kernel32.OpenThread.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
    kernel32.CancelSynchronousIo.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenThread(0x0001, False, int(native_id))
    if not handle:
        return False, int(ctypes.get_last_error())
    try:
        ctypes.set_last_error(0)
        cancelled = bool(kernel32.CancelSynchronousIo(handle))
        return cancelled, int(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


COMMAND_NAMES = {
    CMD_GET_MANAGER: "GET_MANAGER",
    CMD_SET_RAW_ID: "SET_RAW_ID",
    CMD_RESET_RAW_ID: "RESET_RAW_ID",
    CMD_USB_SYNC: "USB_SYNC",
    CMD_VALVE_PAIRING: "VALVE_PAIRING",
    CMD_VALVE_UNPAIR: "VALVE_UNPAIR",
    CMD_UNIFIED: "UNIFIED",
    CMD_PRIMARY_RSSI: "PRIMARY_RSSI",
    CMD_PAIRING_DIAG: "PAIRING_DIAG",
    CMD_HOP_COUNTERS: "HOP_COUNTERS",
}

UNIFIED_ROLE_PRIMARY = 0
UNIFIED_ROLE_SHADOW = 1
UNIFIED_BOARD_BARE = 0
UNIFIED_BOARD_RFX2401C = 1


DIGCF_PRESENT = 0x00000002
DIGCF_DEVICEINTERFACE = 0x00000010
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
ERROR_NO_MORE_ITEMS = 259
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_OPERATION_ABORTED = 995
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.ULONG),
        ("VendorID", wintypes.USHORT),
        ("ProductID", wintypes.USHORT),
        ("VersionNumber", wintypes.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wintypes.USHORT),
        ("UsagePage", wintypes.USHORT),
        ("InputReportByteLength", wintypes.USHORT),
        ("OutputReportByteLength", wintypes.USHORT),
        ("FeatureReportByteLength", wintypes.USHORT),
        ("Reserved", wintypes.USHORT * 17),
        ("NumberLinkCollectionNodes", wintypes.USHORT),
        ("NumberInputButtonCaps", wintypes.USHORT),
        ("NumberInputValueCaps", wintypes.USHORT),
        ("NumberInputDataIndices", wintypes.USHORT),
        ("NumberOutputButtonCaps", wintypes.USHORT),
        ("NumberOutputValueCaps", wintypes.USHORT),
        ("NumberOutputDataIndices", wintypes.USHORT),
        ("NumberFeatureButtonCaps", wintypes.USHORT),
        ("NumberFeatureValueCaps", wintypes.USHORT),
        ("NumberFeatureDataIndices", wintypes.USHORT),
    ]


@dataclass
class HidDevice:
    index: int
    path: str
    serial: str
    product: str
    version: int
    usage_page: int
    usage: int
    input_report_bytes: int
    output_report_bytes: int
    feature_report_bytes: int
    vid: int = 0
    pid: int = 0


@dataclass
class ManagerState:
    device_index: int
    physical_low: int
    physical_high: int
    effective_low: int
    effective_high: int
    derived_id: int
    watchman_id: str
    protocol: str
    config_active: bool
    txpower_dbm: int
    fem_rxen_pin: int
    fem_txen_pin: int
    flags: int
    flash_state: int
    flash_error: int
    volatile_mode: bool
    reset_on_set: bool
    persistent_mode: bool = False
    radio_watchman_id: str = ""
    radio_channels: tuple[int, ...] = ()

    @property
    def physical_uid(self) -> str:
        return f"{self.physical_high:08X}{self.physical_low:08X}"


@dataclass(frozen=True)
class UnifiedControlState:
    device_index: int
    abi_version: int
    role: int
    board: int
    desired_txpower_dbm: int
    flash_state: int
    flash_error: int
    boot_cookie: int
    sof_count: int
    rssi_divisor: int
    selected_rssi_channel: int
    persistent_role: bool
    primary_injector: bool
    shadow_cdc: bool
    hardware_rssi: bool
    full_txpower: bool
    usb_sof_sync: bool
    usb_frame: int
    radio_timer_us: int
    air_channel_phase: int
    persistent_sync: bool
    persistent_sync_phase_us: int
    autonomous_sync_supported: bool
    runtime_exact_sync_supported: bool
    config_sequence: int = 0
    persistent_config: bool = False
    transactional_config: bool = False
    dog_target_valid: bool = False
    dog_target_rotation: int = 0
    dog_target_uid: str = ""
    config_active_page: int = 0
    dog_usb_vid: int = VID_VALVE
    dog_usb_pid: int = PID_WATCHMAN
    dog_usb_permanent: bool = False
    config_quarantined: bool = False

    @property
    def role_name(self) -> str:
        return "PRIMARY" if self.role == UNIFIED_ROLE_PRIMARY else "SHADOW"

    @property
    def board_name(self) -> str:
        return "BARE" if self.board == UNIFIED_BOARD_BARE else "RFX2401C"


@dataclass(frozen=True)
class PrimaryRssiState:
    device_index: int
    protocol_major: int
    protocol_minor: int
    selected_hop: int
    channel: int
    valid_packets: int
    samples: int
    rssi_sum_magnitude: int
    last_dbm: int | None
    best_dbm: int | None
    worst_dbm: int | None
    average_dbm: int | None
    total_valid_packets: int
    total_samples: int
    invalid_packet: int
    invalid_phase: int
    per_hop_average_dbm: tuple[int | None, ...]
    per_hop_sample_counts: tuple[int, ...] = (0, 0, 0, 0, 0, 0, 0)
    counter_epoch: int = 0
    cumulative_atomic: bool = False
    cumulative_valid_packets: int = 0


@dataclass(frozen=True)
class HopCountersDelta:
    """Receptions per hop over one observation window (or since boot)."""

    valid_packets: tuple[int, ...]
    crc_bad_packets: tuple[int, ...]

    @property
    def total_valid(self) -> int:
        return sum(self.valid_packets)

    @property
    def total_crc_bad(self) -> int:
        return sum(self.crc_bad_packets)

    def valid_ratio(self, hop: int) -> float | None:
        """Valid uplinks / all receptions that reached CRC on this hop."""

        receptions = self.valid_packets[hop] + self.crc_bad_packets[hop]
        return self.valid_packets[hop] / receptions if receptions else None

    def crc_bad_ratio(self, hop: int) -> float | None:
        receptions = self.valid_packets[hop] + self.crc_bad_packets[hop]
        return self.crc_bad_packets[hop] / receptions if receptions else None

    def valid_share(self, hop: int) -> float | None:
        """This hop's part of all valid uplinks; 1/7 when no hop is lost."""

        total = self.total_valid
        return self.valid_packets[hop] / total if total else None


@dataclass(frozen=True)
class HopCountersState:
    device_index: int
    protocol_major: int
    protocol_minor: int
    counter_bits: int
    valid_packets: tuple[int, ...]
    crc_bad_packets: tuple[int, ...]
    hop_plan_code: int = 0
    hop_plan_corrections: int = 0
    hop_plan_reported: bool = False

    @property
    def counter_modulus(self) -> int:
        return 1 << self.counter_bits

    def since_boot(self) -> HopCountersDelta:
        """Raw counters as a window; exact until the first counter wrap."""

        return HopCountersDelta(self.valid_packets, self.crc_bad_packets)

    def since(self, previous: "HopCountersState") -> HopCountersDelta:
        """Wrap-safe difference to an earlier snapshot of the same boot.

        The device counts modulo 2**counter_bits and never clears, so the
        result is exact while fewer than 2**counter_bits packets arrived on a
        hop between the two reads (24 bits: over a day at 100 packets/s).
        """

        if previous.counter_bits != self.counter_bits:
            raise ValueError("hop counter width changed between snapshots")
        mask = self.counter_modulus - 1
        return HopCountersDelta(
            tuple(
                (now - before) & mask
                for now, before in zip(
                    self.valid_packets, previous.valid_packets
                )
            ),
            tuple(
                (now - before) & mask
                for now, before in zip(
                    self.crc_bad_packets, previous.crc_bad_packets
                )
            ),
        )


@dataclass(frozen=True)
class PairingDiagnosticState:
    device_index: int
    protocol_major: int
    protocol_minor: int
    flags: int
    air_context: bytes
    pipe_flags: tuple[int, int, int]
    pipe_timeouts: tuple[int, int, int]
    pairing_radio_state: bytes
    stock_radio_state: int
    stock_radio_callback: int
    radio_state: int
    radio_frequency: int
    radio_mode: int
    radio_rxaddresses: int
    radio_crc_ok: bool
    radio_rxmatch: int
    radio_rssi_dbm: int | None
    radio_events: int
    sync_requested_mode: int
    sync_effective_mode: int
    sync_flags: int
    sync_last_action: int
    timer_period_us: int | None
    sync_error_us: int

    @property
    def cat(self) -> bool:
        return bool(self.flags & (1 << 0))

    @property
    def pairing_requested(self) -> bool:
        """Return the host request latch, not proof that the RF pipe is live.

        Stock keeps ``air_context[1]`` asserted for the requested host
        deadline even after its much shorter pairing pipe has expired. Use
        :attr:`pairing_radio_window_active` when deciding whether a receiver
        is still searching on air.
        """

        return bool(self.flags & (1 << 2))

    @property
    def pairing_loop_requested(self) -> bool:
        return bool(self.flags & (1 << 3))

    @property
    def pairing_loop_active(self) -> bool:
        return bool(self.flags & (1 << 4))

    @property
    def pairing_restart_pending(self) -> bool:
        return bool(self.flags & (1 << 5))

    @property
    def pairing_search_pipe_active(self) -> bool:
        """Return whether the stock discovery pipe is really active.

        C4 snapshots independent stock RAM and RADIO sources. They are not
        captured atomically, so one transient field must not be trusted by
        itself. Live successful and timed-out captures established three
        matching indicators: the stock air-context search state (bytes 4/5),
        the pipe-0 countdown, and RADIO RX address 0 being enabled. Requiring
        any two tolerates a scheduler boundary while still detecting the
        natural timeout where all three disappear but the request latch stays
        set.
        """

        context = bool(
            len(self.air_context) > 5
            and self.air_context[4] != 0
            and self.air_context[5] != 0
        )
        timeout = bool(len(self.pipe_timeouts) > 0 and self.pipe_timeouts[0] != 0)
        address = bool(self.radio_rxaddresses & (1 << 0))
        return int(context) + int(timeout) + int(address) >= 2

    @property
    def pairing_candidate_pipe_active(self) -> bool:
        """Return whether stock is evaluating a discovered tracker candidate.

        A candidate temporarily moves from discovery pipe 0 to pipe 2. It
        must be allowed to complete before the Coordinator considers rearming
        the search. As above, use a two-of-three vote across independent RAM
        and RADIO evidence to tolerate a non-atomic C4 snapshot.
        """

        context = bool(
            len(self.air_context) > 10
            and self.air_context[7] != 0
            and self.air_context[10] != 0
        )
        pipe = bool(
            len(self.pipe_flags) > 2
            and len(self.pipe_timeouts) > 2
            and (self.pipe_flags[2] != 0 or self.pipe_timeouts[2] != 0)
        )
        address = bool(self.radio_rxaddresses & (1 << 2))
        return int(context) + int(pipe) + int(address) >= 2

    @property
    def pairing_radio_window_active(self) -> bool:
        """Return real on-air search/candidate activity.

        The legacy pairing-radio bytes remain conservative evidence if a
        future stock path starts using them. The host request latch is
        intentionally excluded: hardware logs proved it can stay set for
        more than six seconds after the actual RF window closes.
        """

        return bool(
            self.pairing_search_pipe_active
            or self.pairing_candidate_pipe_active
            or self.pairing_loop_requested
            or self.pairing_loop_active
            or self.pairing_restart_pending
        )

@dataclass(frozen=True)
class UsbSofSyncState:
    device_index: int
    flags: int
    enabled: bool
    armed: bool
    clear_pending: bool
    locked: bool
    sof_interrupt_enabled: bool
    ppi_channels_enabled: int
    last_action: int
    report_version: int
    target_frame: int
    last_frame: int
    expected_phase_us: int
    captured_phase_us: int
    phase_error_us: int
    timer_period_us: int
    sof_total: int
    hard_sync_total: int
    short_total: int
    long_total: int
    nominal_total: int
    missed_sof_total: int
    arm_wait_total: int
    max_abs_error_us: int
    last_frame_delta: int
    current_frame: int
    ppi_group_mask: int
    protocol_minor: int
    protocol_family: str = "legacy-one-shot"
    requested_mode: int = 0
    effective_mode: int = 0
    role: int = 0
    epoch_modulo: int = 0
    ppi_owned: bool = False
    capture_valid: bool = False
    fallback: bool = False
    correction_active: bool = False
    fault: int = 0
    epoch_total: int = 0
    stable_epochs: int = 0
    ownership_fault_total: int = 0
    # Sync report minor 9+ (unified v1.3.17+).  The anchor is the stock hop
    # index sampled when USB frame 1 started the current 2048-ms AUTO wrap.
    hop_anchor_supported: bool = False
    hop_anchor: int | None = None
    hop_anchor_locked: bool = False
    hop_anchor_latches: int = 0

    @property
    def hop_anchor_trusted(self) -> bool:
        """A real hop index that was latched while the PLL held lock."""

        return (
            self.hop_anchor is not None
            and self.hop_anchor < UNIFIED_HOP_COUNT
            and self.hop_anchor_locked
        )

    def hop_anchor_latches_since(self, previous: "UsbSofSyncState") -> int:
        """Frame-1 latches between two reads, modulo the 8-bit counter."""

        return (self.hop_anchor_latches - previous.hop_anchor_latches) & 0xFF


class WindowsHid:
    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("watchman_manager_cli.py currently requires Windows")
        self.hid = ctypes.WinDLL("hid.dll", use_last_error=True)
        self.setupapi = ctypes.WinDLL("setupapi.dll", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        # A Watchman feature transaction is a two-step protocol: SET_FEATURE
        # selects a private command and GET_FEATURE reads that command's
        # response.  Coordinator monitoring and DOG bridge workers can use the
        # same HID collection from different threads.  Without a per-device
        # gate, another SET_FEATURE can land between those two calls and make
        # the first caller parse the wrong response.  Keep different dongles
        # parallel, but make each individual HID command/response atomic.
        self._feature_locks_guard = threading.Lock()
        self._feature_locks: dict[str, threading.RLock] = {}
        self._audit_sink: Callable[[str, dict[str, object]], None] | None = None
        self._declare_functions()

    def set_audit_sink(
        self,
        sink: Callable[[str, dict[str, object]], None] | None,
    ) -> None:
        """Attach an optional non-blocking observer for host-side HID I/O."""

        self._audit_sink = sink

    def _audit_event(self, event: str, **details: object) -> None:
        sink = getattr(self, "_audit_sink", None)
        if sink is None:
            return
        try:
            sink(event, details)
        except Exception:
            # Diagnostics must never alter a HID transaction's result.
            pass

    def _feature_lock(self, path: str) -> threading.RLock:
        with self._feature_locks_guard:
            lock = self._feature_locks.get(path)
            if lock is None:
                lock = threading.RLock()
                self._feature_locks[path] = lock
            return lock

    @contextmanager
    def _feature_transaction_gate(self, path: str):
        """Bound one HID collection's command queue without breaking atomicity."""

        lock = self._feature_lock(path)
        timeout = max(
            0.01,
            float(
                getattr(
                    self,
                    "feature_lock_timeout_seconds",
                    FEATURE_LOCK_TIMEOUT_SECONDS,
                )
            ),
        )
        started = time.monotonic()
        if not lock.acquire(timeout=timeout):
            waited_ms = round((time.monotonic() - started) * 1000.0, 3)
            self._audit_event(
                "hid.feature.queue_timeout",
                path=path,
                timeout_seconds=timeout,
                waited_ms=waited_ms,
            )
            raise TimeoutError(
                "Watchman HID command queue did not become available within "
                f"{timeout:g}s ({path})"
            )
        try:
            yield
        finally:
            lock.release()

    def _declare_functions(self) -> None:
        self.hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(GUID)]
        self.hid.HidD_GetHidGuid.restype = None
        self.hid.HidD_GetAttributes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(HIDD_ATTRIBUTES),
        ]
        self.hid.HidD_GetAttributes.restype = wintypes.BOOLEAN
        for name in (
            "HidD_GetSerialNumberString",
            "HidD_GetProductString",
            "HidD_SetFeature",
            "HidD_GetFeature",
        ):
            function = getattr(self.hid, name)
            function.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
            function.restype = wintypes.BOOLEAN
        self.hid.HidD_GetPreparsedData.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self.hid.HidD_GetPreparsedData.restype = wintypes.BOOLEAN
        self.hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
        self.hid.HidD_FreePreparsedData.restype = wintypes.BOOLEAN
        self.hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
        self.hid.HidP_GetCaps.restype = ctypes.c_long

        self.setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        self.setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
        self.setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            wintypes.DWORD,
            ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ]
        self.setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
        self.setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self.setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
        self.setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
        self.setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        self.kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self.kernel32.CreateFileW.restype = wintypes.HANDLE
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL

    def _open(self, path: str, access: int) -> int:
        handle = self.kernel32.CreateFileW(
            path,
            access,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        value = ctypes.cast(handle, ctypes.c_void_p).value
        if value == INVALID_HANDLE_VALUE:
            raise OSError(ctypes.get_last_error(), f"CreateFile failed for {path}")
        return handle

    def _get_string(self, function, handle: int) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        if not function(handle, buffer, ctypes.sizeof(buffer)):
            return ""
        return buffer.value

    def enumerate_paths(self) -> list[str]:
        hid_guid = GUID()
        self.hid.HidD_GetHidGuid(ctypes.byref(hid_guid))
        info = self.setupapi.SetupDiGetClassDevsW(
            ctypes.byref(hid_guid),
            None,
            None,
            DIGCF_PRESENT | DIGCF_DEVICEINTERFACE,
        )
        info_value = ctypes.cast(info, ctypes.c_void_p).value
        if info_value == INVALID_HANDLE_VALUE:
            raise OSError(ctypes.get_last_error(), "SetupDiGetClassDevsW failed")
        paths: list[str] = []
        try:
            index = 0
            while True:
                interface = SP_DEVICE_INTERFACE_DATA()
                interface.cbSize = ctypes.sizeof(interface)
                if not self.setupapi.SetupDiEnumDeviceInterfaces(
                    info,
                    None,
                    ctypes.byref(hid_guid),
                    index,
                    ctypes.byref(interface),
                ):
                    error = ctypes.get_last_error()
                    if error == ERROR_NO_MORE_ITEMS:
                        break
                    raise OSError(error, "SetupDiEnumDeviceInterfaces failed")
                required = wintypes.DWORD()
                self.setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info,
                    ctypes.byref(interface),
                    None,
                    0,
                    ctypes.byref(required),
                    None,
                )
                if ctypes.get_last_error() != ERROR_INSUFFICIENT_BUFFER:
                    raise OSError(
                        ctypes.get_last_error(),
                        "SetupDiGetDeviceInterfaceDetailW size query failed",
                    )
                detail = ctypes.create_string_buffer(required.value)
                # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize is 8 on Win64 and
                # 6 on Win32.  DevicePath itself starts four bytes in.
                ctypes.cast(detail, ctypes.POINTER(wintypes.DWORD))[0] = (
                    8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
                )
                if not self.setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info,
                    ctypes.byref(interface),
                    detail,
                    required,
                    None,
                    None,
                ):
                    raise OSError(
                        ctypes.get_last_error(),
                        "SetupDiGetDeviceInterfaceDetailW failed",
                    )
                paths.append(ctypes.wstring_at(ctypes.addressof(detail) + 4))
                index += 1
        finally:
            self.setupapi.SetupDiDestroyDeviceInfoList(info)
        return paths

    def describe(self, path: str, index: int) -> HidDevice | None:
        try:
            handle = self._open(path, 0)
        except OSError:
            return None
        try:
            attributes = HIDD_ATTRIBUTES()
            attributes.Size = ctypes.sizeof(attributes)
            if not self.hid.HidD_GetAttributes(handle, ctypes.byref(attributes)):
                return None
            if (attributes.VendorID, attributes.ProductID) not in WATCHMAN_USB_IDS:
                return None
            caps = HIDP_CAPS()
            preparsed = ctypes.c_void_p()
            if not self.hid.HidD_GetPreparsedData(handle, ctypes.byref(preparsed)):
                return None
            try:
                if self.hid.HidP_GetCaps(preparsed, ctypes.byref(caps)) < 0:
                    return None
            finally:
                self.hid.HidD_FreePreparsedData(preparsed)
            return HidDevice(
                index=index,
                path=path,
                serial=self._get_string(self.hid.HidD_GetSerialNumberString, handle),
                product=self._get_string(self.hid.HidD_GetProductString, handle),
                version=attributes.VersionNumber,
                usage_page=caps.UsagePage,
                usage=caps.Usage,
                input_report_bytes=caps.InputReportByteLength,
                output_report_bytes=caps.OutputReportByteLength,
                feature_report_bytes=caps.FeatureReportByteLength,
                vid=attributes.VendorID,
                pid=attributes.ProductID,
            )
        finally:
            self.kernel32.CloseHandle(handle)

    def enumerate_watchman(self) -> list[HidDevice]:
        audit_enabled = getattr(self, "_audit_sink", None) is not None
        started = time.perf_counter() if audit_enabled else 0.0
        if audit_enabled:
            self._audit_event("hid.enumerate.begin")
        try:
            devices: list[HidDevice] = []
            for path in self.enumerate_paths():
                device = self.describe(path, len(devices))
                if device is not None:
                    devices.append(device)
        except Exception as error:
            if audit_enabled:
                self._audit_event(
                    "hid.enumerate.error",
                    duration_ms=round(
                        (time.perf_counter() - started) * 1000.0,
                        3,
                    ),
                    error_type=type(error).__name__,
                    error=str(error),
                )
            raise
        if audit_enabled:
            self._audit_event(
                "hid.enumerate.end",
                duration_ms=round(
                    (time.perf_counter() - started) * 1000.0,
                    3,
                ),
                count=len(devices),
                devices=[
                    {
                        "index": item.index,
                        "serial": item.serial,
                        "product": item.product,
                        "vid": f"0x{item.vid:04X}",
                        "pid": f"0x{item.pid:04X}",
                        "version": item.version,
                        "usage_page": item.usage_page,
                        "usage": item.usage,
                        "feature_report_bytes": item.feature_report_bytes,
                        "path": item.path,
                    }
                    for item in devices
                ],
            )
        return devices

    def feature_transaction(
        self,
        device: HidDevice,
        command: int,
        payload: bytes = b"",
        *,
        read_response: bool = True,
    ) -> bytes:
        audit_enabled = getattr(self, "_audit_sink", None) is not None
        started = time.perf_counter() if audit_enabled else 0.0
        common = (
            {
                "device_index": device.index,
                "serial": device.serial,
                "product": device.product,
                "vid": f"0x{device.vid:04X}",
                "pid": f"0x{device.pid:04X}",
                "path": device.path,
                "command": f"0x{command:02X}",
                "command_name": COMMAND_NAMES.get(command, "UNKNOWN"),
                "payload_length": len(payload),
                "payload_hex": payload.hex().upper(),
                "read_response": read_response,
            }
            if audit_enabled
            else {}
        )
        if audit_enabled:
            self._audit_event("hid.feature.begin", **common)
        try:
            if len(payload) > 61:
                raise ValueError("Watchman manager payload is limited to 61 bytes")
            if device.feature_report_bytes < 43:
                raise RuntimeError(
                    f"HID collection {device.index} has no 64-byte Watchman feature report"
                )
            with self._feature_transaction_gate(device.path):
                handle = self._open(device.path, GENERIC_READ | GENERIC_WRITE)
                try:
                    length = device.feature_report_bytes
                    set_buffer = (ctypes.c_ubyte * length)()
                    set_buffer[0] = REPORT_ID
                    set_buffer[1] = command
                    set_buffer[2] = len(payload)
                    for index, value in enumerate(payload, 3):
                        set_buffer[index] = value
                    if not self.hid.HidD_SetFeature(handle, set_buffer, length):
                        raise OSError(ctypes.get_last_error(), "HidD_SetFeature failed")
                    if not read_response:
                        response = b""
                    else:
                        time.sleep(0.01)
                        get_buffer = (ctypes.c_ubyte * length)()
                        get_buffer[0] = REPORT_ID
                        if not self.hid.HidD_GetFeature(handle, get_buffer, length):
                            raise OSError(
                                ctypes.get_last_error(), "HidD_GetFeature failed"
                            )
                        response = bytes(get_buffer)
                finally:
                    self.kernel32.CloseHandle(handle)
        except Exception as error:
            if audit_enabled:
                event = (
                    "hid.feature.cancelled"
                    if isinstance(error, OSError)
                    and int(getattr(error, "errno", 0) or 0)
                    == ERROR_OPERATION_ABORTED
                    else "hid.feature.error"
                )
                self._audit_event(
                    event,
                    **common,
                    duration_ms=round(
                        (time.perf_counter() - started) * 1000.0,
                        3,
                    ),
                    error_type=type(error).__name__,
                    error=str(error),
                )
            raise
        if audit_enabled:
            self._audit_event(
                "hid.feature.end",
                **common,
                duration_ms=round(
                    (time.perf_counter() - started) * 1000.0,
                    3,
                ),
                response_length=len(response),
                response_hex=response.hex().upper(),
            )
        return response

    def read_tracker_config(
        self,
        device: HidDevice,
        *,
        timeout_seconds: float = 3.0,
        maximum_bytes: int = 65536,
    ) -> bytes:
        """Read one wireless tracker's compressed JSON configuration.

        Watchman exposes the attached device through the standard feature
        reports 0x10 (stream length/reset) and 0x11 (stream chunks).  This is
        intentionally a read-only, bounded operation: it does not send the
        protocol-changing 0x87/0x96 diagnostic commands and it never starts
        SteamVR.  Callers are expected to cache the identity from the returned
        JSON instead of polling this stream.
        """

        audit_enabled = getattr(self, "_audit_sink", None) is not None
        started = time.perf_counter() if audit_enabled else 0.0
        audit_common = (
            {
                "device_index": device.index,
                "serial": device.serial,
                "product": device.product,
                "path": device.path,
                "timeout_seconds": timeout_seconds,
                "maximum_bytes": maximum_bytes,
            }
            if audit_enabled
            else {}
        )
        if audit_enabled:
            self._audit_event("hid.tracker_config.begin", **audit_common)
        try:
            result = self._read_tracker_config_impl(
                device,
                timeout_seconds=timeout_seconds,
                maximum_bytes=maximum_bytes,
            )
        except Exception as error:
            if audit_enabled:
                self._audit_event(
                    "hid.tracker_config.error",
                    **audit_common,
                    duration_ms=round(
                        (time.perf_counter() - started) * 1000.0,
                        3,
                    ),
                    error_type=type(error).__name__,
                    error=str(error),
                )
            raise
        if audit_enabled:
            self._audit_event(
                "hid.tracker_config.end",
                **audit_common,
                duration_ms=round(
                    (time.perf_counter() - started) * 1000.0,
                    3,
                ),
                result_bytes=len(result),
            )
        return result

    def _read_tracker_config_impl(
        self,
        device: HidDevice,
        *,
        timeout_seconds: float,
        maximum_bytes: int,
    ) -> bytes:
        if timeout_seconds <= 0:
            raise ValueError("tracker config timeout must be positive")
        if maximum_bytes <= 0 or maximum_bytes > 0x100000:
            raise ValueError("tracker config size limit is invalid")
        if device.feature_report_bytes < 43:
            raise RuntimeError(
                f"HID collection {device.index} has no Watchman feature report"
            )

        audit_enabled = getattr(self, "_audit_sink", None) is not None
        deadline = time.monotonic() + timeout_seconds

        def get_report(handle: int, report_id: int) -> bytes:
            last_error = 0
            attempts = 0
            request_started = time.perf_counter() if audit_enabled else 0.0
            while time.monotonic() < deadline:
                attempts += 1
                attempt_started = time.perf_counter() if audit_enabled else 0.0
                if audit_enabled:
                    self._audit_event(
                        "hid.tracker_feature.attempt",
                        serial=device.serial,
                        path=device.path,
                        report_id=f"0x{report_id:02X}",
                        attempt=attempts,
                    )
                length = device.feature_report_bytes
                buffer = (ctypes.c_ubyte * length)()
                buffer[0] = report_id
                ctypes.set_last_error(0)
                if self.hid.HidD_GetFeature(handle, buffer, length):
                    report = bytes(buffer)
                    if report[0] != report_id:
                        raise ValueError(
                            f"Watchman returned report 0x{report[0]:02X} "
                            f"while 0x{report_id:02X} was requested"
                        )
                    if audit_enabled:
                        self._audit_event(
                            "hid.tracker_feature.end",
                            serial=device.serial,
                            path=device.path,
                            report_id=f"0x{report_id:02X}",
                            attempts=attempts,
                            duration_ms=round(
                                (time.perf_counter() - request_started) * 1000.0,
                                3,
                            ),
                            response_length=len(report),
                            response_hex=report.hex().upper(),
                        )
                    return report
                last_error = ctypes.get_last_error()
                if audit_enabled:
                    self._audit_event(
                        "hid.tracker_feature.retry",
                        serial=device.serial,
                        path=device.path,
                        report_id=f"0x{report_id:02X}",
                        attempt=attempts,
                        windows_error=last_error,
                        duration_ms=round(
                            (time.perf_counter() - attempt_started) * 1000.0,
                            3,
                        ),
                    )
                time.sleep(0.02)
            error = TimeoutError(
                f"tracker feature 0x{report_id:02X} timed out "
                f"(Windows error {last_error})"
            )
            if audit_enabled:
                self._audit_event(
                    "hid.tracker_feature.error",
                    serial=device.serial,
                    path=device.path,
                    report_id=f"0x{report_id:02X}",
                    attempts=attempts,
                    duration_ms=round(
                        (time.perf_counter() - request_started) * 1000.0,
                        3,
                    ),
                    error_type=type(error).__name__,
                    error=str(error),
                )
            raise error

        with self._feature_transaction_gate(device.path):
            handle = self._open(device.path, GENERIC_READ | GENERIC_WRITE)
            try:
                read_mode = get_report(handle, 0x10)
                expected = (read_mode[1] << 8) | read_mode[2]
                if expected <= 0 or expected > maximum_bytes:
                    raise ValueError(
                        f"tracker reported invalid config length {expected}"
                    )

                # Real Valve firmware currently advertises a length that is
                # two bytes shorter than the compressed stream.  Permit only
                # that observed framing quirk; a larger overrun means that the
                # stream is corrupt or another client disturbed the transfer.
                stream_limit = min(maximum_bytes, expected + 2)
                chunks = bytearray()
                while True:
                    report = get_report(handle, 0x11)
                    chunk_length = report[1]
                    if chunk_length == 0:
                        break
                    if chunk_length > len(report) - 2:
                        raise ValueError(
                            f"tracker config chunk is too long: {chunk_length}"
                        )
                    chunks.extend(report[2 : 2 + chunk_length])
                    if len(chunks) > stream_limit:
                        raise ValueError(
                            "tracker config exceeded its advertised length: "
                            f"{len(chunks)} > {stream_limit}"
                        )
                # Valve firmware can advertise two bytes less than the stream
                # it actually returns.  Reject truncation but retain the valid
                # trailing bytes for zlib instead of forcing equality.
                if len(chunks) < expected:
                    raise ValueError(
                        f"tracker config stream ended early: {len(chunks)} < {expected}"
                    )
                return bytes(chunks)
            finally:
                self.kernel32.CloseHandle(handle)


def set_valve_pairing(
    api: WindowsHid,
    device: HidDevice,
    enabled: bool,
    *,
    timeout_ms: int = 0,
) -> None:
    """Start or stop Valve Watchman pairing on exactly one receiver.

    This is the stock manager operation used by ``lighthouse_console``.  It is
    intentionally sent as a SET_FEATURE-only transaction: pairing has no
    useful synchronous response and an immediate GET would add delay while the
    receiver is changing radio state.
    """

    if not 0 <= timeout_ms <= 0xFFFF:
        raise ValueError("Valve pairing timeout must be in range 0..65535 ms")
    if not enabled:
        timeout_ms = 0
    payload = bytes(
        (
            1 if enabled else 0,
            timeout_ms & 0xFF,
            (timeout_ms >> 8) & 0xFF,
        )
    )
    api.feature_transaction(
        device,
        CMD_VALVE_PAIRING,
        payload,
        read_response=False,
    )


def wipe_valve_pairing(api: WindowsHid, device: HidDevice) -> None:
    """Erase the pairing record on exactly one selected Watchman receiver."""

    api.feature_transaction(
        device,
        CMD_VALVE_UNPAIR,
        b"wipe",
        read_response=False,
    )


def parse_manager_state(device: HidDevice, report: bytes) -> ManagerState:
    if len(report) < 43 or report[0] != REPORT_ID or report[1] != CMD_GET_MANAGER:
        raise ValueError("not a Watchman Manager 0xA2 response")
    payload_length = report[2]
    if payload_length < 40 or report[3:7] != CAPS_MAGIC:
        raise ValueError("manager magic/version response is absent")
    flags = report[9]
    physical_low, physical_high = struct.unpack_from("<II", report, 11)
    effective_low, effective_high = struct.unpack_from("<II", report, 19)
    derived_low, derived_high = struct.unpack_from("<II", report, 27)
    protocol_major = report[7]
    volatile_mode = protocol_major >= 4 and bool(flags & 0x20)
    persistent_mode = protocol_major >= 6 and bool(flags & 0x80)
    if persistent_mode and payload_length >= 54:
        flash_state = report[55]
        flash_error = report[56]
    elif payload_length >= 42 and not volatile_mode:
        flash_state = report[43]
        flash_error = report[44]
    else:
        flash_state = 0
        flash_error = 0
    return ManagerState(
        device_index=device.index,
        physical_low=physical_low,
        physical_high=physical_high,
        effective_low=effective_low,
        effective_high=effective_high,
        derived_id=(derived_high << 32) | derived_low,
        watchman_id=report[35:40].hex().upper(),
        protocol=f"{report[7]}.{report[8]}",
        config_active=bool(flags & 0x01),
        txpower_dbm=report[40],
        fem_rxen_pin=report[41],
        fem_txen_pin=report[42],
        flags=flags,
        flash_state=flash_state,
        flash_error=flash_error,
        volatile_mode=volatile_mode,
        reset_on_set=protocol_major >= 4 and bool(flags & 0x40),
        persistent_mode=persistent_mode,
        radio_watchman_id=(
            report[50:55].hex().upper()
            if protocol_major >= 4 and payload_length >= 52
            else ""
        ),
        radio_channels=(
            tuple(report[43:50]) if protocol_major >= 4 and payload_length >= 47 else ()
        ),
    )


def read_manager_state(api: WindowsHid, device: HidDevice) -> ManagerState:
    return parse_manager_state(
        device,
        api.feature_transaction(device, CMD_GET_MANAGER),
    )


def _validate_private_report(
    report: bytes,
    command: int,
    magic: bytes,
    minimum_payload: int,
) -> None:
    if (
        len(report) < minimum_payload + 3
        or report[0] != REPORT_ID
        or report[1] != command
        or report[2] < minimum_payload
        or report[3:7] != magic
    ):
        raise ValueError(
            f"invalid Watchman diagnostic response for command 0x{command:02X}"
        )


def parse_unified_control(
    device: HidDevice,
    report: bytes,
) -> UnifiedControlState:
    # ABI 1.1 adds persistent-sync fields through report byte 43.  Require the
    # complete layout up front so a truncated/stale HID response is reported as
    # a protocol error rather than leaking an IndexError out of the monitor.
    _validate_private_report(report, CMD_UNIFIED, UNIFIED_CONTROL_MAGIC, 41)
    abi_version = struct.unpack_from("<I", report, 7)[0]
    role = report[11]
    board = report[12]
    flash_state = report[14]
    if abi_version >> 16 != 1:
        raise ValueError(f"unsupported unified firmware ABI 0x{abi_version:08X}")
    if role not in (UNIFIED_ROLE_PRIMARY, UNIFIED_ROLE_SHADOW):
        raise ValueError(f"invalid unified firmware role {role}")
    if board not in (UNIFIED_BOARD_BARE, UNIFIED_BOARD_RFX2401C):
        raise ValueError(f"invalid unified firmware board type {board}")
    if flash_state not in (0, 1, 2, 3, 4, 0x80):
        raise ValueError(f"invalid unified role flash state 0x{flash_state:02X}")
    if (
        report[27] != 16
        or report[28] >= 7
        or struct.unpack_from("<H", report, 35)[0] >= 2048
        or report[39] >= 7
    ):
        raise ValueError("invalid unified control timing/RSSI snapshot")
    autonomous_sync_supported = abi_version >= 0x00010100
    # Unified ABI 1.0 predates persistent AUTO and used the original runtime
    # MEASURE/PLL implementation.  ABI 1.1+ production images are deliberately
    # autonomous-only unless they advertise the explicit capability bit.
    runtime_exact_sync_supported = abi_version < 0x00010100 or bool(report[41])
    persistent_sync = bool(report[40]) if autonomous_sync_supported else False
    persistent_sync_phase_us = (
        struct.unpack_from("<H", report, 42)[0] if autonomous_sync_supported else 0
    )
    if autonomous_sync_supported and (
        report[40] not in (0, 1)
        or report[41] not in (0, 1)
        or (persistent_sync and persistent_sync_phase_us not in (0, 750))
        or (not persistent_sync and persistent_sync_phase_us != 0)
    ):
        raise ValueError("invalid unified persistent SOF synchronization state")

    config_sequence = 0
    persistent_config = False
    transactional_config = False
    dog_target_valid = False
    dog_target_rotation = 0
    dog_target_uid = ""
    config_active_page = 0
    dog_usb_vid = VID_VALVE
    dog_usb_pid = PID_WATCHMAN
    dog_usb_permanent = False
    config_quarantined = False
    if abi_version >= 0x00010200:
        # ABI 1.2 extends the report through byte 62 with the transactional
        # WCF2 store and the management-only DOG USB identity.
        _validate_private_report(
            report,
            CMD_UNIFIED,
            UNIFIED_CONTROL_MAGIC,
            60,
        )
        config_sequence = struct.unpack_from("<I", report, 44)[0]
        config_flags = report[48]
        if config_flags & ~0x1F:
            raise ValueError("invalid unified persistent-config flags")
        persistent_config = bool(config_flags & 0x01)
        transactional_config = bool(config_flags & 0x02)
        dog_target_valid = bool(config_flags & 0x04)
        dog_usb_permanent = bool(config_flags & 0x08)
        config_quarantined = bool(config_flags & 0x10)
        dog_target_rotation = report[49]
        target_low = struct.unpack_from("<I", report, 50)[0]
        target_high = struct.unpack_from("<I", report, 54)[0]
        config_active_page = report[58]
        dog_usb_vid = struct.unpack_from("<H", report, 59)[0]
        dog_usb_pid = struct.unpack_from("<H", report, 61)[0]
        if not transactional_config:
            raise ValueError("unified ABI 1.2 lacks transactional config support")
        if config_active_page not in (0, 1, 2):
            raise ValueError("invalid unified persistent-config active page")
        if dog_usb_vid == 0 or dog_usb_pid == 0:
            raise ValueError("invalid unified DOG USB identity")
        if dog_target_valid:
            if role != UNIFIED_ROLE_SHADOW:
                raise ValueError("persistent DOG target is present in PRIMARY role")
            if dog_target_rotation >= 7 or (target_low | target_high) == 0:
                raise ValueError("invalid unified persistent DOG target")
            dog_target_uid = f"{target_high:08X}{target_low:08X}"
        elif dog_target_rotation != 0 or (target_low | target_high) != 0:
            raise ValueError("disabled unified DOG target contains stale data")
    return UnifiedControlState(
        device_index=device.index,
        abi_version=abi_version,
        role=role,
        board=board,
        desired_txpower_dbm=struct.unpack_from("<b", report, 13)[0],
        flash_state=flash_state,
        flash_error=struct.unpack_from("<I", report, 15)[0],
        boot_cookie=struct.unpack_from("<I", report, 19)[0],
        sof_count=struct.unpack_from("<I", report, 23)[0],
        rssi_divisor=report[27],
        selected_rssi_channel=report[28],
        persistent_role=bool(report[29]),
        primary_injector=bool(report[30]),
        shadow_cdc=bool(report[31]),
        hardware_rssi=bool(report[32]),
        full_txpower=bool(report[33]),
        usb_sof_sync=bool(report[34]),
        usb_frame=struct.unpack_from("<H", report, 35)[0],
        radio_timer_us=struct.unpack_from("<H", report, 37)[0],
        air_channel_phase=report[39],
        persistent_sync=persistent_sync,
        persistent_sync_phase_us=persistent_sync_phase_us,
        autonomous_sync_supported=autonomous_sync_supported,
        runtime_exact_sync_supported=runtime_exact_sync_supported,
        config_sequence=config_sequence,
        persistent_config=persistent_config,
        transactional_config=transactional_config,
        dog_target_valid=dog_target_valid,
        dog_target_rotation=dog_target_rotation,
        dog_target_uid=dog_target_uid,
        config_active_page=config_active_page,
        dog_usb_vid=dog_usb_vid,
        dog_usb_pid=dog_usb_pid,
        dog_usb_permanent=dog_usb_permanent,
        config_quarantined=config_quarantined,
    )


def read_unified_control(
    api: WindowsHid,
    device: HidDevice,
) -> UnifiedControlState:
    return parse_unified_control(
        device,
        api.feature_transaction(device, CMD_UNIFIED),
    )


def _rssi_magnitude_to_dbm(value: int, available: bool) -> int | None:
    return -value if available else None


def parse_primary_rssi(
    device: HidDevice,
    report: bytes,
) -> PrimaryRssiState:
    _validate_private_report(report, CMD_PRIMARY_RSSI, PRIMARY_RSSI_MAGIC, 47)
    protocol_minor = report[8]
    if report[7] != 1 or protocol_minor < 1:
        raise ValueError("unsupported unified Primary RSSI report ABI")
    _validate_private_report(report, CMD_PRIMARY_RSSI, PRIMARY_RSSI_MAGIC, 54)
    selected_hop = report[9]
    samples = struct.unpack_from("<I", report, 15)[0]
    if selected_hop >= 7 or report[10] > 80:
        raise ValueError("invalid unified Primary RSSI hop/channel")
    per_hop_average = tuple(
        _rssi_magnitude_to_dbm(report[43 + index], report[43 + index] != 0)
        for index in range(7)
    )
    return PrimaryRssiState(
        device_index=device.index,
        protocol_major=report[7],
        protocol_minor=protocol_minor,
        selected_hop=selected_hop,
        channel=report[10],
        valid_packets=struct.unpack_from("<I", report, 11)[0],
        samples=samples,
        rssi_sum_magnitude=struct.unpack_from("<I", report, 19)[0],
        last_dbm=_rssi_magnitude_to_dbm(report[23], samples != 0),
        best_dbm=_rssi_magnitude_to_dbm(report[24], samples != 0),
        worst_dbm=_rssi_magnitude_to_dbm(report[25], samples != 0),
        average_dbm=_rssi_magnitude_to_dbm(report[26], samples != 0),
        total_valid_packets=struct.unpack_from("<I", report, 27)[0],
        total_samples=struct.unpack_from("<I", report, 31)[0],
        invalid_packet=struct.unpack_from("<I", report, 35)[0],
        invalid_phase=struct.unpack_from("<I", report, 39)[0],
        per_hop_average_dbm=per_hop_average,
        per_hop_sample_counts=tuple(report[50:57]),
        counter_epoch=report[61] if protocol_minor >= 2 else 0,
        cumulative_atomic=protocol_minor >= 2 and bool(report[62] & 1),
        cumulative_valid_packets=(
            struct.unpack_from("<I", report, 57)[0]
            if protocol_minor >= 2
            else struct.unpack_from("<I", report, 27)[0]
        ),
    )


def read_primary_rssi(
    api: WindowsHid,
    device: HidDevice,
) -> PrimaryRssiState:
    return parse_primary_rssi(
        device,
        api.feature_transaction(device, CMD_PRIMARY_RSSI),
    )


def parse_hop_counters(
    device: HidDevice,
    report: bytes,
) -> HopCountersState:
    # Header through the counter width first, then the complete table: a
    # stale or truncated HID response must be a protocol error, not garbage.
    _validate_private_report(report, CMD_HOP_COUNTERS, HOP_COUNTERS_MAGIC, 8)
    if report[7] != 1:
        raise ValueError("unsupported unified hop counter report ABI")
    hop_count = report[9]
    counter_bits = report[10]
    if hop_count != UNIFIED_HOP_COUNT or counter_bits != 24:
        raise ValueError(
            "unsupported unified hop counter layout: "
            f"hops={hop_count}, bits={counter_bits}"
        )
    _validate_private_report(
        report, CMD_HOP_COUNTERS, HOP_COUNTERS_MAGIC, 8 + hop_count * 6
    )
    has_plan = report[8] >= 1
    if has_plan:
        _validate_private_report(report, CMD_HOP_COUNTERS, HOP_COUNTERS_MAGIC, 51)
    valid: list[int] = []
    crc_bad: list[int] = []
    for hop in range(hop_count):
        base = 11 + hop * 6
        valid.append(int.from_bytes(report[base:base + 3], "little"))
        crc_bad.append(int.from_bytes(report[base + 3:base + 6], "little"))
    return HopCountersState(
        device_index=device.index,
        protocol_major=report[7],
        protocol_minor=report[8],
        counter_bits=counter_bits,
        valid_packets=tuple(valid),
        crc_bad_packets=tuple(crc_bad),
        hop_plan_code=report[53] & 15 if has_plan else 0,
        hop_plan_corrections=report[53] >> 4 if has_plan else 0,
        hop_plan_reported=has_plan,
    )


def read_hop_counters(
    api: WindowsHid,
    device: HidDevice,
) -> HopCountersState:
    return parse_hop_counters(
        device,
        api.feature_transaction(device, CMD_HOP_COUNTERS),
    )


def parse_pairing_diagnostic(
    device: HidDevice,
    report: bytes,
) -> PairingDiagnosticState:
    _validate_private_report(report, CMD_PAIRING_DIAG, PAIRING_DIAG_MAGIC, 60)
    if report[7] != 1:
        raise ValueError("unsupported unified pairing diagnostic ABI")
    pipe_flags = tuple(report[28 + index * 3] for index in range(3))
    pipe_timeouts = tuple(
        struct.unpack_from("<H", report, 29 + index * 3)[0] for index in range(3)
    )
    encoded_period = report[61]
    rssi_magnitude = report[55]
    return PairingDiagnosticState(
        device_index=device.index,
        protocol_major=report[7],
        protocol_minor=report[8],
        flags=report[9],
        air_context=bytes(report[10:28]),
        pipe_flags=(pipe_flags[0], pipe_flags[1], pipe_flags[2]),
        pipe_timeouts=(pipe_timeouts[0], pipe_timeouts[1], pipe_timeouts[2]),
        pairing_radio_state=bytes(report[37:41]),
        stock_radio_state=struct.unpack_from("<I", report, 41)[0],
        stock_radio_callback=struct.unpack_from("<I", report, 45)[0],
        radio_state=report[49],
        radio_frequency=report[50],
        radio_mode=report[51],
        radio_rxaddresses=report[52],
        radio_crc_ok=bool(report[53]),
        radio_rxmatch=report[54],
        radio_rssi_dbm=(-rssi_magnitude if rssi_magnitude else None),
        radio_events=report[56],
        sync_requested_mode=report[57],
        sync_effective_mode=report[58],
        sync_flags=report[59],
        sync_last_action=report[60],
        timer_period_us=(1400 + encoded_period if encoded_period != 0xFF else None),
        sync_error_us=struct.unpack_from("<b", report, 62)[0],
    )


def read_pairing_diagnostic(
    api: WindowsHid,
    device: HidDevice,
) -> PairingDiagnosticState:
    return parse_pairing_diagnostic(
        device,
        api.feature_transaction(device, CMD_PAIRING_DIAG),
    )


def wait_for_unified_role_reenumeration(
    api: WindowsHid,
    physical_uid: str,
    *,
    expected_role: int,
    expected_board: int,
    previous_device: HidDevice | None = None,
    timeout_seconds: float = 15.0,
) -> UnifiedControlState:
    """Wait for one physical receiver, without polling every dongle's UID.

    A role write resets only the selected nRF52840.  Its existing HID path is
    therefore tried directly first.  Full HID enumeration is merely a cheap
    path lookup fallback after re-enumeration; feature reports are read from
    the matching path/serial identity before considering any other device.
    """

    deadline = time.monotonic() + timeout_seconds
    last: UnifiedControlState | None = None
    matched_physical = False

    def inspect(candidate: HidDevice) -> UnifiedControlState | None:
        nonlocal last, matched_physical
        if candidate.feature_report_bytes < 43:
            return None
        try:
            manager = read_manager_state(api, candidate)
        except (OSError, ValueError):
            return None
        if manager.physical_uid != physical_uid:
            return None
        matched_physical = True
        try:
            last = read_unified_control(api, candidate)
        except (OSError, ValueError):
            return None
        if last.flash_state & 0x80 or last.flash_error:
            raise RuntimeError(
                "unified role flash operation failed: "
                f"state=0x{last.flash_state:02X}, error={last.flash_error}"
            )
        if (
            last.flash_state == 0
            and last.role == expected_role
            and last.board == expected_board
        ):
            return last
        return None

    while time.monotonic() < deadline:
        matched_physical = False
        if previous_device is not None:
            ready = inspect(previous_device)
            if ready is not None:
                return ready
            if matched_physical:
                # The selected receiver is still on its original path but has
                # not finished flash/reset yet.  No other receiver can satisfy
                # this write, so do not inspect the rest of the USB set.
                time.sleep(0.1)
                continue
        try:
            devices = api.enumerate_watchman()
        except OSError:
            time.sleep(0.1)
            continue
        identity = (
            previous_device.serial.partition("-")[0].upper()
            if previous_device is not None
            else ""
        )
        ordered = sorted(
            (
                candidate
                for candidate in devices
                if candidate.feature_report_bytes >= 43
            ),
            key=lambda candidate: (
                0
                if previous_device is not None
                and candidate.path == previous_device.path
                else 1
                if previous_device is not None
                and candidate.serial == previous_device.serial
                else 2
                if identity and candidate.serial.partition("-")[0].upper() == identity
                else 3,
                candidate.index,
            ),
        )
        for candidate in ordered:
            if previous_device is not None and candidate.path == previous_device.path:
                # The same path was already tried directly above.
                continue
            ready = inspect(candidate)
            if ready is not None:
                return ready
            if matched_physical:
                break
        time.sleep(0.1)
    if last is None:
        raise TimeoutError("unified dongle did not re-enumerate after role change")
    raise TimeoutError(
        "unified dongle re-enumerated with the wrong role: "
        f"role={last.role_name}, board={last.board_name}, "
        f"flash=0x{last.flash_state:02X}"
    )


def set_unified_role(
    api: WindowsHid,
    device: HidDevice,
    role: int,
    board: int = UNIFIED_BOARD_BARE,
    *,
    timeout_seconds: float = 15.0,
) -> UnifiedControlState:
    if role not in (UNIFIED_ROLE_PRIMARY, UNIFIED_ROLE_SHADOW):
        raise ValueError("unified role must be PRIMARY or SHADOW")
    if board not in (UNIFIED_BOARD_BARE, UNIFIED_BOARD_RFX2401C):
        raise ValueError("unified board must be BARE or RFX2401C")
    current = read_unified_control(api, device)
    if current.role == role and current.board == board and current.flash_state == 0:
        return current
    manager = read_manager_state(api, device)
    try:
        api.feature_transaction(
            device,
            CMD_UNIFIED,
            bytes((0, role, board)),
            read_response=False,
        )
    except OSError:
        # The verified asynchronous flash path ends in a system reset, which
        # may tear down the Windows control transfer before it returns.
        pass
    return wait_for_unified_role_reenumeration(
        api,
        manager.physical_uid,
        expected_role=role,
        expected_board=board,
        previous_device=device,
        timeout_seconds=timeout_seconds,
    )


def set_unified_persistent_sync(
    api: WindowsHid,
    device: HidDevice,
    phase_us: int | None,
    *,
    timeout_seconds: float = 15.0,
    force_restart: bool = False,
    hop_anchor: int | None = None,
    clear_hop_plan: bool = False,
) -> UnifiedControlState:
    """Persist AUTO phase and verify the post-reset record.

    ``force_restart`` recovers a dongle whose persistent AUTO setting survived
    but whose runtime mode was disabled by an older host.  The firmware quite
    deliberately treats an identical persistent record as a no-op, so a real
    recovery is performed as two verified transitions (AUTO -> OFF -> AUTO)
    instead of waiting forever for a reset that cannot happen.  Normal calls
    remain flash-write-free when the requested record is already present.
    """

    if phase_us not in (None, 0, 750):
        raise ValueError("persistent SOF phase must be OFF, 0 us, or 750 us")
    if (hop_anchor is not None and (type(hop_anchor) is not int or not 0 <= hop_anchor < 7)) or (hop_anchor is not None and clear_hop_plan):
        raise ValueError("choose one hop anchor 0..6 or clear_hop_plan")
    current = read_unified_control(api, device)
    plan_requested = hop_anchor is not None or clear_hop_plan
    expected_plan = (8 | hop_anchor) if hop_anchor is not None else 0
    plan_matches = True
    if plan_requested:
        capability = api.feature_transaction(device, 0xA9)
        _validate_private_report(capability, 0xA9, b"WMPW", 16)
        if not capability[18] & 2:
            raise RuntimeError("firmware does not support experimental CAT hop plans")
        if hop_anchor is not None and current.role != UNIFIED_ROLE_PRIMARY:
            raise ValueError("a hop plan can only be assigned to CAT")
        current_plan = read_hop_counters(api, device)
        if not current_plan.hop_plan_reported:
            raise RuntimeError("firmware lacks hop-plan readback; update the experimental build first")
        plan_matches = current_plan.hop_plan_code == expected_plan
    if not current.autonomous_sync_supported:
        raise RuntimeError("unified firmware does not support persistent SOF sync")
    enabled = phase_us is not None
    expected_phase = 0 if phase_us is None else phase_us
    record_matches = (
        current.flash_state == 0
        and current.persistent_sync == enabled
        and current.persistent_sync_phase_us == expected_phase
        and plan_matches
    )
    if record_matches:
        if not force_restart:
            return current
        if not enabled:
            raise ValueError("force_restart requires an enabled SOF phase")

        # An identical WCF2 record is acknowledged without flash wear or a
        # reset.  Older host code nevertheless waited for boot_cookie to
        # change and reported a false timeout.  Toggle the durable AUTO bit
        # off first, verify that reset, reacquire the selected HID path, and
        # then restore the requested phase.  DOG target fields live in the
        # same transactional record and are preserved by both transitions.
        manager = read_manager_state(api, device)
        set_unified_persistent_sync(
            api,
            device,
            None,
            timeout_seconds=timeout_seconds,
            force_restart=False,
        )

        deadline = time.monotonic() + timeout_seconds
        rebound: HidDevice | None = None
        identity = device.serial.partition("-")[0].upper()
        while time.monotonic() < deadline and rebound is None:
            # The HID path is normally reusable after this same-role reset.
            # Probe it first so a forced restart does not scan/read every
            # receiver in a large installation merely to relocate one UID.
            try:
                candidate_manager = read_manager_state(api, device)
            except (OSError, ValueError):
                candidate_manager = None
            if (
                candidate_manager is not None
                and candidate_manager.physical_uid == manager.physical_uid
            ):
                rebound = device
                break
            try:
                enumerated = api.enumerate_watchman()
            except OSError:
                enumerated = []
            candidates = sorted(
                (
                    candidate
                    for candidate in enumerated
                    if candidate.path != device.path
                    and candidate.feature_report_bytes >= 43
                ),
                key=lambda candidate: (
                    0 if candidate.serial.partition("-")[0].upper() == identity else 1,
                    candidate.index,
                ),
            )
            for candidate in candidates:
                try:
                    candidate_manager = read_manager_state(api, candidate)
                except (OSError, ValueError):
                    continue
                if candidate_manager.physical_uid == manager.physical_uid:
                    rebound = candidate
                    break
            if rebound is None:
                time.sleep(0.1)
        if rebound is None:
            raise TimeoutError(
                "unified dongle did not re-enumerate during forced SOF restart"
            )
        return set_unified_persistent_sync(
            api,
            rebound,
            phase_us,
            timeout_seconds=timeout_seconds,
            force_restart=False,
            hop_anchor=hop_anchor,
            clear_hop_plan=clear_hop_plan,
        )
    previous_boot_cookie = current.boot_cookie
    manager = read_manager_state(api, device)
    wire_phase = expected_phase | ((15 if clear_hop_plan else (8 | hop_anchor) if hop_anchor is not None else 0) << 11)
    payload = bytes(
        (
            3,
            1 if enabled else 0,
            wire_phase & 0xFF,
            (wire_phase >> 8) & 0xFF,
        )
    )
    try:
        api.feature_transaction(device, CMD_UNIFIED, payload, read_response=False)
    except OSError:
        # A successful transactional flash write intentionally resets the
        # dongle and can tear down this control transfer on Windows.
        pass

    deadline = time.monotonic() + timeout_seconds
    last: UnifiedControlState | None = None
    matched_physical = False

    def inspect(candidate: HidDevice) -> UnifiedControlState | None:
        nonlocal last, matched_physical
        if candidate.feature_report_bytes < 43:
            return None
        try:
            state_manager = read_manager_state(api, candidate)
        except (OSError, ValueError):
            return None
        if state_manager.physical_uid != manager.physical_uid:
            return None
        matched_physical = True
        try:
            last = read_unified_control(api, candidate)
        except (OSError, ValueError):
            return None
        if last.flash_state & 0x80 or last.flash_error:
            raise RuntimeError(
                "persistent SOF flash operation failed: "
                f"state=0x{last.flash_state:02X}, error={last.flash_error}"
            )
        if (
            last.flash_state == 0
            and last.persistent_sync == enabled
            and last.persistent_sync_phase_us == expected_phase
            # Flash readback is published just before the deferred reset.
            # A plan command is not complete until the new boot is readable.
            and (not (force_restart or plan_requested)
                 or last.boot_cookie != previous_boot_cookie)
        ):
            if plan_requested:
                try:
                    plan = read_hop_counters(api, candidate)
                except (OSError, ValueError):
                    return None
                if not plan.hop_plan_reported or plan.hop_plan_code != expected_plan:
                    return None
            return last
        return None

    while time.monotonic() < deadline:
        matched_physical = False
        ready = inspect(device)
        if ready is not None:
            return ready
        if matched_physical:
            time.sleep(0.1)
            continue
        try:
            devices = api.enumerate_watchman()
        except OSError:
            time.sleep(0.1)
            continue
        identity = device.serial.partition("-")[0].upper()
        ordered = sorted(
            (
                candidate
                for candidate in devices
                if candidate.feature_report_bytes >= 43
            ),
            key=lambda candidate: (
                0
                if candidate.path == device.path
                else 1
                if candidate.serial == device.serial
                else 2
                if candidate.serial.partition("-")[0].upper() == identity
                else 3,
                candidate.index,
            ),
        )
        for candidate in ordered:
            if candidate.path == device.path:
                continue
            ready = inspect(candidate)
            if ready is not None:
                return ready
            if matched_physical:
                break
        time.sleep(0.1)
    if last is None:
        raise TimeoutError("unified dongle did not re-enumerate after SOF change")
    raise TimeoutError(
        "unified dongle re-enumerated with wrong persistent SOF state: "
        f"enabled={last.persistent_sync}, phase={last.persistent_sync_phase_us}"
    )


def set_unified_persistent_dog_target(
    api: WindowsHid,
    device: HidDevice,
    target_uid: str | None,
    *,
    radio_id: bytes = b"",
    channels: tuple[int, ...] = (),
    rotation: int = 0,
    timeout_seconds: float = 3.0,
) -> UnifiedControlState:
    """Persist or clear a DOG target and verify the committed WCF2 copy.

    The operation does not reset USB.  Firmware arms the live plan at the next
    stock pre-RX boundary and independently commits an inactive flash page.
    The old page remains bootable until byte-for-byte readback and CRC
    validation of the new page have completed.
    """

    current = read_unified_control(api, device)
    if current.abi_version < 0x00010200 or not current.transactional_config:
        raise RuntimeError("unified firmware does not support persistent DOG targets")
    if current.role != UNIFIED_ROLE_SHADOW:
        raise ValueError("a persistent target can be assigned only in DOG role")

    enabled = target_uid is not None
    if enabled:
        normalized_uid = target_uid.strip().upper().replace("-", "")
        if len(normalized_uid) != 16:
            raise ValueError(
                "DOG target UID must contain exactly 16 hexadecimal digits"
            )
        try:
            uid_value = int(normalized_uid, 16)
        except ValueError as error:
            raise ValueError("DOG target UID is not hexadecimal") from error
        if uid_value == 0:
            raise ValueError("DOG target UID must be non-zero")
        if len(radio_id) != 5:
            raise ValueError("DOG target radio ID must contain exactly 5 bytes")
        if (
            len(channels) != 7
            or len(set(channels)) != 7
            or any(not 0 <= channel <= 80 for channel in channels)
        ):
            raise ValueError("DOG target must contain seven unique channels in 0..80")
        if not 0 <= rotation < 7:
            raise ValueError("DOG target rotation must be in range 0..6")
        uid_bytes = uid_value.to_bytes(8, "little")
        payload = bytes((4, 1, rotation)) + uid_bytes + radio_id + bytes(channels)
        expected_uid = normalized_uid
    else:
        if radio_id or channels or rotation:
            raise ValueError("clearing a DOG target must not include radio data")
        payload = bytes((4, 0, 0)) + bytes(20)
        expected_uid = ""

    api.feature_transaction(
        device,
        CMD_UNIFIED,
        payload,
        read_response=False,
    )
    deadline = time.monotonic() + timeout_seconds
    last = current
    while time.monotonic() < deadline:
        time.sleep(0.02)
        last = read_unified_control(api, device)
        if last.flash_state & 0x80 or last.flash_error:
            raise RuntimeError(
                "persistent DOG target flash operation failed: "
                f"state=0x{last.flash_state:02X}, error={last.flash_error}"
            )
        if (
            last.flash_state == 0
            and last.persistent_config
            and last.dog_target_valid == enabled
            and last.dog_target_uid == expected_uid
            and (not enabled or last.dog_target_rotation == rotation)
        ):
            return last
    raise TimeoutError(
        "persistent DOG target did not commit: "
        f"valid={last.dog_target_valid}, uid={last.dog_target_uid or '-'}, "
        f"rotation={last.dog_target_rotation}, flash=0x{last.flash_state:02X}"
    )


def parse_usb_sof_sync(device: HidDevice, report: bytes) -> UsbSofSyncState:
    if len(report) >= 7 and report[3:7] == USB_SYNC_V2_MAGIC:
        _validate_private_report(report, CMD_USB_SYNC, USB_SYNC_V2_MAGIC, 60)
        protocol_minor = report[8]
        if protocol_minor >= 8:
            flags = report[13] | ((report[14] >> 4) << 8)
            last_action = report[14] & 0x0F
        else:
            flags = report[13]
            last_action = report[14]
        requested_mode = report[9]
        effective_mode = report[10]
        target_frame = struct.unpack_from("<H", report, 16)[0]
        if protocol_minor >= 4:
            expected_phase_us = struct.unpack_from("<H", report, 11)[0]
            role = (
                0 if expected_phase_us == 750 else 1 if expected_phase_us == 0 else -1
            )
            epoch_modulo = 0 if target_frame == 0xFFFF else target_frame % 3
        else:
            role = report[11]
            expected_phase_us = 750 if role == 0 else 0
            epoch_modulo = report[12]
        hop_anchor_supported = protocol_minor >= USB_SYNC_HOP_ANCHOR_MINOR
        if hop_anchor_supported:
            # The circular error never exceeds 750 us, so minor 9 keeps the
            # maximum in the low half and publishes the hop anchor above it.
            max_abs_error_us = struct.unpack_from("<H", report, 52)[0]
            anchor_flags = report[54]
            hop_anchor_latches = report[55]
        else:
            max_abs_error_us = struct.unpack_from("<I", report, 52)[0]
            anchor_flags = 0
            hop_anchor_latches = 0
        hop_anchor_latched = bool(anchor_flags & HOP_ANCHOR_VALID)
        return UsbSofSyncState(
            device_index=device.index,
            flags=flags,
            enabled=requested_mode != 0,
            armed=bool(flags & 0x02),
            clear_pending=bool(flags & 0x40),
            locked=bool(flags & 0x04),
            # SOF remains owned and enabled by the stock USB stack.  This is
            # informational, not something the new disable command changes.
            sof_interrupt_enabled=True,
            ppi_channels_enabled=0x40 if flags & 0x01 else 0,
            last_action=last_action,
            report_version=report[7],
            target_frame=target_frame,
            last_frame=struct.unpack_from("<H", report, 18)[0],
            expected_phase_us=expected_phase_us,
            captured_phase_us=struct.unpack_from("<H", report, 20)[0],
            phase_error_us=struct.unpack_from("<h", report, 22)[0],
            timer_period_us=struct.unpack_from("<H", report, 24)[0],
            sof_total=struct.unpack_from("<I", report, 28)[0],
            hard_sync_total=0,
            short_total=struct.unpack_from("<I", report, 40)[0],
            long_total=struct.unpack_from("<I", report, 44)[0],
            nominal_total=struct.unpack_from("<I", report, 48)[0],
            missed_sof_total=struct.unpack_from("<I", report, 32)[0],
            arm_wait_total=0,
            max_abs_error_us=max_abs_error_us,
            last_frame_delta=struct.unpack_from("<H", report, 26)[0],
            current_frame=struct.unpack_from("<H", report, 18)[0],
            ppi_group_mask=0,
            protocol_minor=protocol_minor,
            protocol_family="sof-pll",
            requested_mode=requested_mode,
            effective_mode=effective_mode,
            role=role,
            epoch_modulo=epoch_modulo,
            ppi_owned=bool(flags & 0x01),
            capture_valid=bool(flags & 0x08),
            fallback=bool(flags & 0x10),
            correction_active=bool(flags & 0x40),
            fault=report[15],
            epoch_total=struct.unpack_from("<I", report, 36)[0],
            stable_epochs=struct.unpack_from("<I", report, 56)[0],
            ownership_fault_total=struct.unpack_from("<I", report, 60)[0],
            hop_anchor_supported=hop_anchor_supported,
            hop_anchor=(
                anchor_flags & HOP_ANCHOR_HOP_MASK
                if hop_anchor_latched else None
            ),
            hop_anchor_locked=(
                hop_anchor_latched and bool(anchor_flags & HOP_ANCHOR_LOCKED)
            ),
            hop_anchor_latches=hop_anchor_latches,
        )
    _validate_private_report(report, CMD_USB_SYNC, USB_SYNC_MAGIC, 60)
    flags = report[7]
    return UsbSofSyncState(
        device_index=device.index,
        flags=flags,
        enabled=bool(flags & 0x01),
        armed=bool(flags & 0x02),
        clear_pending=bool(flags & 0x04),
        locked=bool(flags & 0x08),
        sof_interrupt_enabled=bool(report[8]),
        ppi_channels_enabled=report[9],
        last_action=report[10],
        report_version=report[11],
        target_frame=struct.unpack_from("<H", report, 12)[0],
        last_frame=struct.unpack_from("<H", report, 14)[0],
        expected_phase_us=struct.unpack_from("<H", report, 16)[0],
        captured_phase_us=struct.unpack_from("<H", report, 18)[0],
        phase_error_us=struct.unpack_from("<h", report, 20)[0],
        timer_period_us=struct.unpack_from("<H", report, 22)[0],
        sof_total=struct.unpack_from("<I", report, 24)[0],
        hard_sync_total=struct.unpack_from("<I", report, 28)[0],
        short_total=struct.unpack_from("<I", report, 32)[0],
        long_total=struct.unpack_from("<I", report, 36)[0],
        nominal_total=struct.unpack_from("<I", report, 40)[0],
        missed_sof_total=struct.unpack_from("<I", report, 44)[0],
        arm_wait_total=struct.unpack_from("<I", report, 48)[0],
        max_abs_error_us=struct.unpack_from("<H", report, 52)[0],
        last_frame_delta=struct.unpack_from("<H", report, 54)[0],
        current_frame=struct.unpack_from("<H", report, 56)[0],
        ppi_group_mask=report[58],
        protocol_minor=report[59],
    )


def read_usb_sof_sync(api: WindowsHid, device: HidDevice) -> UsbSofSyncState:
    # Windows HID can occasionally return the report selected by a nearby
    # feature transaction when several Watchman interfaces are polled at a
    # high rate.  This command is read-only, so retrying the complete
    # transaction is safe and prevents a single stale report from aborting a
    # long multi-dongle capture before it has even started.
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            return parse_usb_sof_sync(
                device,
                api.feature_transaction(device, CMD_USB_SYNC),
            )
        except (OSError, RuntimeError, ValueError, struct.error) as error:
            last_error = error
            if attempt < 3:
                time.sleep(0.001)
    assert last_error is not None
    raise last_error


def disable_usb_sof_sync(api: WindowsHid, device: HidDevice) -> UsbSofSyncState:
    return parse_usb_sof_sync(
        device,
        api.feature_transaction(device, CMD_USB_SYNC, b"\x00"),
    )


def wait_for_manager_reenumeration(
    api: WindowsHid,
    physical_uid: str,
    *,
    expected_config_active: bool,
    expected_low: int,
    expected_high: int,
    timeout_seconds: float = 15.0,
) -> ManagerState:
    """Find a rebooted manager by immutable FICR UID, not its changing USB path."""
    deadline = time.monotonic() + timeout_seconds
    last_matching: ManagerState | None = None
    while time.monotonic() < deadline:
        try:
            devices = api.enumerate_watchman()
        except OSError:
            time.sleep(0.1)
            continue
        for device in devices:
            if device.feature_report_bytes < 43:
                continue
            try:
                state = read_manager_state(api, device)
            except (OSError, ValueError):
                continue
            if state.physical_uid != physical_uid:
                continue
            last_matching = state
            if state.flash_state & 0x80 or state.flash_error:
                raise RuntimeError(
                    "manager flash operation failed before reset: "
                    f"state=0x{state.flash_state:02X}, "
                    f"nrf_error={state.flash_error}"
                )
            if (
                state.config_active == expected_config_active
                and state.effective_low == expected_low
                and state.effective_high == expected_high
                and state.watchman_id == f"{state.derived_id:010X}"
                and (not state.persistent_mode or state.flash_state == 0)
            ):
                return state
        time.sleep(0.1)
    if last_matching is None:
        raise TimeoutError("dongle did not re-enumerate after manager operation/reset")
    raise TimeoutError(
        "dongle re-enumerated, but the requested identity was not active: "
        f"config_active={last_matching.config_active}, "
        f"raw={last_matching.effective_high:08X}:{last_matching.effective_low:08X}"
    )


# --- read-only hop telemetry console (unified v1.3.17+) ---------------------
#
# Everything below only issues the empty-selector SET_FEATURE that Windows HID
# needs before a GET_FEATURE.  It never writes role, sync, target, identity or
# pairing state, so it is safe to run next to SteamVR and the Coordinator.

_HOP_TELEMETRY_READ_ERRORS = (OSError, RuntimeError, ValueError, struct.error)


@dataclass(frozen=True)
class HopTelemetrySnapshot:
    device: HidDevice
    control: UnifiedControlState
    sync: UsbSofSyncState | None
    counters: HopCountersState | None
    sync_error: str = ""
    counters_error: str = ""

    @property
    def label(self) -> str:
        role = "CAT" if self.control.role == UNIFIED_ROLE_PRIMARY else "DOG"
        name = self.device.serial or f"hid#{self.device.index}"
        return f"{role} {name}"


def format_hop_anchor(sync: UsbSofSyncState | None) -> str:
    if sync is None:
        return "hop anchor: USB-SOF sync report unavailable"
    if not sync.hop_anchor_supported:
        return (
            "hop anchor: not reported by this firmware "
            f"(sync report 1.{sync.protocol_minor}, "
            f"needs 1.{USB_SYNC_HOP_ANCHOR_MINOR})"
        )
    if sync.hop_anchor is None:
        return "hop anchor: not latched yet (AUTO sync has not seen USB frame 1)"
    if sync.hop_anchor >= UNIFIED_HOP_COUNT:
        quality = "INVALID stock hop index"
    elif sync.hop_anchor_locked:
        quality = "latched under PLL lock"
    else:
        quality = "latched while acquiring, may be one hop off"
    return (
        f"hop anchor: {sync.hop_anchor} ({quality}; "
        f"latch #{sync.hop_anchor_latches} mod 256)"
    )


def format_sync_summary(sync: UsbSofSyncState | None) -> str:
    if sync is None:
        return "sync: unavailable"
    if sync.protocol_family != "sof-pll":
        return "sync: legacy one-shot report"
    mode = {0: "OFF", 3: "AUTO"}.get(
        sync.requested_mode, f"mode {sync.requested_mode}"
    )
    lock = "LOCKED" if sync.locked else "not locked"
    return (
        f"sync: {mode} phase {sync.expected_phase_us} us, {lock}, "
        f"error {sync.phase_error_us:+d} us, "
        f"max since lock {sync.max_abs_error_us} us"
    )


def _format_ratio(value: float | None) -> str:
    return f"{'-':>6}" if value is None else f"{value * 100.0:5.1f}%"


def format_hop_statistics(window: HopCountersDelta) -> list[str]:
    """Per-hop table: counts, valid/CRC-bad ratio and share of valid uplinks.

    ``valid%``/``crc-bad%`` split the receptions that reached the CRC check on
    one hop.  ``share`` is that hop's part of all valid uplinks: every hop is
    visited equally often, so anything well below 1/7 (14.3%) is a hop on
    which packets are being lost before they are received at all.
    """

    lines = ["hop     valid  crc-bad  valid%  crc-bad%   share"]
    hop_count = len(window.valid_packets)
    for hop in range(hop_count):
        lines.append(
            f"{hop:>3} {window.valid_packets[hop]:>9} "
            f"{window.crc_bad_packets[hop]:>8}  "
            f"{_format_ratio(window.valid_ratio(hop))}   "
            f"{_format_ratio(window.crc_bad_ratio(hop))}  "
            f"{_format_ratio(window.valid_share(hop))}"
        )
    receptions = window.total_valid + window.total_crc_bad
    lines.append(
        f"all {window.total_valid:>9} {window.total_crc_bad:>8}  "
        f"{_format_ratio(window.total_valid / receptions if receptions else None)}   "
        f"{_format_ratio(window.total_crc_bad / receptions if receptions else None)}  "
        f"{_format_ratio(1.0 if window.total_valid else None)}"
    )
    return lines


def collect_hop_telemetry(
    api: WindowsHid,
    *,
    include_dog: bool = False,
) -> list[HopTelemetrySnapshot]:
    """One read-only pass over every unified dongle (CAT only by default)."""

    snapshots: list[HopTelemetrySnapshot] = []
    for device in api.enumerate_watchman():
        if device.feature_report_bytes < 43:
            continue
        try:
            control = read_unified_control(api, device)
        except _HOP_TELEMETRY_READ_ERRORS:
            continue  # not a unified-firmware Manager collection
        primary = control.role == UNIFIED_ROLE_PRIMARY
        if not primary and not include_dog:
            continue
        sync: UsbSofSyncState | None = None
        counters: HopCountersState | None = None
        sync_error = ""
        counters_error = ""
        try:
            sync = read_usb_sof_sync(api, device)
        except _HOP_TELEMETRY_READ_ERRORS as error:
            sync_error = str(error)
        if primary:
            # The per-hop counters live in the CAT receive observer; a DOG
            # reports all zeroes, so it is not queried.
            try:
                counters = read_hop_counters(api, device)
            except _HOP_TELEMETRY_READ_ERRORS as error:
                counters_error = str(error)
        snapshots.append(
            HopTelemetrySnapshot(
                device=device,
                control=control,
                sync=sync,
                counters=counters,
                sync_error=sync_error,
                counters_error=counters_error,
            )
        )
    return snapshots


def format_hop_telemetry(
    snapshot: HopTelemetrySnapshot,
    previous: HopTelemetrySnapshot | None = None,
) -> list[str]:
    """Human-readable block for one dongle; ``previous`` selects a window."""

    control = snapshot.control
    lines = [
        f"{snapshot.label}  ABI 0x{control.abi_version:08X}  "
        f"boot #{control.boot_cookie}",
        "  " + format_sync_summary(snapshot.sync),
        "  " + format_hop_anchor(snapshot.sync),
    ]
    if snapshot.sync_error:
        lines.append(f"  sync read failed: {snapshot.sync_error}")
    same_boot = (
        previous is not None
        and previous.control.boot_cookie == control.boot_cookie
    )
    if same_boot and snapshot.sync is not None and previous.sync is not None:
        now, before = snapshot.sync, previous.sync
        if now.hop_anchor_supported and before.hop_anchor_supported:
            latches = now.hop_anchor_latches_since(before)
            if now.hop_anchor != before.hop_anchor:
                lines.append(
                    f"  hop anchor CHANGED {before.hop_anchor} -> "
                    f"{now.hop_anchor} over {latches} frame-1 latch(es)"
                )
            else:
                lines.append(
                    f"  hop anchor unchanged over {latches} frame-1 latch(es)"
                )
    if control.role != UNIFIED_ROLE_PRIMARY:
        return lines
    if snapshot.counters is None:
        lines.append(
            "  per-hop counters: not available "
            f"({snapshot.counters_error or 'needs unified v1.3.17+'})"
        )
        return lines
    if same_boot and previous.counters is not None:
        lines.append("  receptions since the previous snapshot:")
        window = snapshot.counters.since(previous.counters)
    else:
        if previous is not None and not same_boot:
            lines.append("  dongle rebooted: counters restarted")
        lines.append(
            "  receptions since boot "
            f"(modulo 2^{snapshot.counters.counter_bits}):"
        )
        window = snapshot.counters.since_boot()
    lines.extend("    " + line for line in format_hop_statistics(window))
    return lines


def format_hop_anchor_overview(
    snapshots: list[HopTelemetrySnapshot],
) -> list[str]:
    """Group the CAT dongles by sync phase and trusted hop anchor."""

    groups: dict[tuple[int, int], list[str]] = {}
    untrusted: list[str] = []
    for snapshot in snapshots:
        if snapshot.control.role != UNIFIED_ROLE_PRIMARY:
            continue
        sync = snapshot.sync
        if sync is None or not sync.hop_anchor_trusted:
            untrusted.append(snapshot.label)
            continue
        assert sync.hop_anchor is not None
        groups.setdefault(
            (sync.expected_phase_us, sync.hop_anchor), []
        ).append(snapshot.label)
    lines = ["CAT hop anchors (tick phase / hop index at USB frame 1):"]
    for (phase, hop), labels in sorted(groups.items()):
        lines.append(
            f"  phase {phase:>3} us, hop {hop}: {len(labels)} - "
            + ", ".join(labels)
        )
    if untrusted:
        lines.append(
            "  no trusted anchor (not locked / not reported): "
            + ", ".join(untrusted)
        )
    if not groups and not untrusted:
        lines.append("  no CAT dongle found")
    return lines


def run_hop_stats(
    api: WindowsHid,
    *,
    interval_seconds: float,
    count: int,
    include_dog: bool,
    emit: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    previous: dict[str, HopTelemetrySnapshot] = {}
    for iteration in range(count):
        if iteration:
            sleep(interval_seconds)
        snapshots = collect_hop_telemetry(api, include_dog=include_dog)
        if count > 1:
            emit(f"=== snapshot {iteration + 1}/{count} ===")
        if not snapshots:
            emit("no unified Watchman dongle found")
        for snapshot in snapshots:
            for line in format_hop_telemetry(
                snapshot, previous.get(snapshot.device.path)
            ):
                emit(line)
        for line in format_hop_anchor_overview(snapshots):
            emit(line)
        previous = {snapshot.device.path: snapshot for snapshot in snapshots}
    return 0


def main(argv: list[str] | None = None) -> int:
    # Imported here on purpose: the packaged Coordinator backend bundles this
    # module without argparse and never calls main().
    import argparse

    parser = argparse.ArgumentParser(
        description="Read-only Watchman unified firmware diagnostics.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    hop_stats = commands.add_parser(
        "hop-stats",
        help=(
            "hop anchor of every CAT and the valid/CRC-bad share per hop "
            "(read-only, unified v1.3.17+)"
        ),
    )
    hop_stats.add_argument(
        "--interval", type=float, default=2.0,
        help="seconds between snapshots when --count is above 1 (default 2)",
    )
    hop_stats.add_argument(
        "--count", type=int, default=1,
        help=(
            "number of snapshots; the first shows totals since boot, later "
            "ones the wrap-safe difference to the previous snapshot"
        ),
    )
    hop_stats.add_argument(
        "--all-roles", action="store_true",
        help="also list DOG receivers (sync and hop anchor only)",
    )
    arguments = parser.parse_args(argv)
    if arguments.count < 1 or arguments.interval < 0.0:
        parser.error("--count must be at least 1 and --interval non-negative")
    try:
        return run_hop_stats(
            WindowsHid(),
            interval_seconds=arguments.interval,
            count=arguments.count,
            include_dog=arguments.all_roles,
        )
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
