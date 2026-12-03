#!/usr/bin/env python3
"""Small universal-firmware backend for Kotletka Coordinator 2.0.

The public surface deliberately contains no legacy PASSIVE/ESCAPE/BLACKBOX
commands. Current CAT firmware is controllable; stock
Valve Watchman radio settings remain read-only, while their native
Valve Pair/Unpair relationship operations are available on the selected HID.
The backend uses the already verified channel optimizer and USB-SOF
transaction code for controllable dongles only.
"""

from __future__ import annotations

import ctypes
import datetime as dt
import functools
import hashlib
import json
import os
import re
import sys
import threading
import time
import traceback
import zlib
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence

from ctypes import wintypes

# Source tools are intentionally runnable without installing this workspace as
# a Python package. Add the repository root once before importing the firmware
# protocol packages that live beside ``tools``.
WORKSPACE = Path(__file__).resolve().parent.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from watchman_channels import channels_from_watchman_id  # noqa: E402
from watchman_coordinator import (  # noqa: E402
    Assignment,
    FixedRadio,
    ManagedRadio,
    OptimizationPlan,
    SCOPE_MANAGED_ONLY,
    SCOPE_WITH_FIXED,
    apply_plan,
    discover_radios,
    discover_radios_stable,
    is_supported_coordinator_receiver,
    multi_role_usb_sof_layout,
    optimize_scope,
)
from watchman_manager_cli import (  # noqa: E402
    UNIFIED_BOARD_BARE,
    UNIFIED_BOARD_RFX2401C,
    UNIFIED_ROLE_PRIMARY,
    HidDevice,
    PairingDiagnosticState,
    PrimaryRssiState,
    UnifiedControlState,
    UsbSofSyncState,
    WindowsHid,
    cancel_thread_synchronous_io,
    disable_usb_sof_sync,
    read_hop_counters,
    read_primary_rssi,
    read_manager_state,
    read_pairing_diagnostic,
    read_unified_control,
    read_usb_sof_sync,
    set_valve_pairing,
    set_unified_persistent_sync,
    wipe_valve_pairing,
)
from watchman_coordinator2_hop import (  # noqa: E402
    CAPABILITY_COMMAND as HOP_CAPABILITY_COMMAND,
    STATE_APPLIED as HOP_STATE_APPLIED,
    STATE_MISMATCH as HOP_STATE_MISMATCH,
    STATE_NOT_APPLICABLE as HOP_STATE_NOT_APPLICABLE,
    STATE_NO_SYNC as HOP_STATE_NO_SYNC,
    STATE_STALE as HOP_STATE_STALE,
    STATE_UNSUPPORTED as HOP_STATE_UNSUPPORTED,
    SUPPORT_NOT_APPLICABLE as HOP_SUPPORT_NOT_APPLICABLE,
    SUPPORT_SUPPORTED as HOP_SUPPORT_SUPPORTED,
    SUPPORT_UNKNOWN as HOP_SUPPORT_UNKNOWN,
    SUPPORT_UNSUPPORTED as HOP_SUPPORT_UNSUPPORTED,
    HopCat,
    HopEvaluation,
    HopGroup,
    evaluate_hop_plan,
    format_firmware_version,
    hop_plan_supported,
    parse_hop_capability,
    stored_anchor_from_code,
)
from watchman_hid_stream import (  # noqa: E402
    ERROR_IO_PENDING,
    ERROR_OPERATION_ABORTED,
    REPORT_ONE_SLOT,
    REPORT_TWO_SLOTS,
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
    OverlappedReader,
)

if TYPE_CHECKING:
    from watchman_coordinator2_log import CoordinatorAuditLog


DONGLE_PRODUCT = "Kotletka Dongle 2.0"
CAT_PRODUCTS = frozenset((DONGLE_PRODUCT, "Valve VR Radio"))


def _cat_hid_candidate(device: HidDevice) -> bool:
    return bool(
        is_supported_coordinator_receiver(device)
        and device.product in CAT_PRODUCTS
        and device.serial.upper().endswith("-CAT")
        and device.feature_report_bytes >= 43
    )


SETTINGS_VERSION = 1
SYNC_PHASES_US = (0, 750)
RSSI_HOLD_SECONDS = 5.0
TRACKER_LIVE_HOLD_SECONDS = 3.0
REQUIRED_UNIFIED_ABI = 0x00010310
CFG_SUCCESS = 0

# Coordinator protocol state is semantic rather than textual.  The native
# frontend must never infer device truth from labels such as ``LOCK`` or
# ``Connecting``.
SYNC_RUNTIME_OFF = "OFF"
SYNC_RUNTIME_MEASURING = "MEASURING"
SYNC_RUNTIME_ACQUIRING = "ACQUIRING"
SYNC_RUNTIME_LOCKED = "LOCKED"
SYNC_RUNTIME_FAULT = "FAULT"
SYNC_RUNTIME_NOT_APPLICABLE = "NOT_APPLICABLE"

TRACKER_LINK_UNKNOWN = "UNKNOWN"
TRACKER_LINK_DISCONNECTED = "DISCONNECTED"
TRACKER_LINK_CONNECTED = "CONNECTED"
TRACKER_LINK_NOT_APPLICABLE = "NOT_APPLICABLE"

TRACKER_IDENTITY_UNKNOWN = "UNKNOWN"
TRACKER_IDENTITY_NONE = "NONE"
TRACKER_IDENTITY_PENDING = "PENDING"
TRACKER_IDENTITY_KNOWN = "KNOWN"
TRACKER_IDENTITY_FAILED = "FAILED"
TRACKER_IDENTITY_NOT_APPLICABLE = "NOT_APPLICABLE"

# Internal coordination must be bounded.  USB/HID is external state: a
# removed device or a wedged Windows call must turn into a visible error, not
# an application thread waiting on a Python lock forever.
OPERATION_GATE_TIMEOUT_SECONDS = 8.0
# Monitoring has its own bounded worker; it never waits on the UI thread.
MONITOR_GATE_TIMEOUT_SECONDS = 2.0
GATE_POLL_SECONDS = 0.10

HOP_PLAN_MODE_APPLY = "APPLY"
HOP_PLAN_MODE_CLEAR = "CLEAR"
HOP_PLAN_ACTION_WRITE = "WRITE"
HOP_PLAN_ACTION_KEEP = "KEEP"
HOP_PLAN_ACTION_SKIP = "SKIP"
# The firmware latches the anchor once per 2048-ms USB frame wrap, and a
# stored plan is applied by one hop slip after LOCK.  Two latches plus that
# correction fit comfortably into this bound.
HOP_PLAN_SETTLE_TIMEOUT_SECONDS = 8.0
# After a plan write the CAT resets, reacquires LOCK, latches and corrects.
HOP_PLAN_VERIFY_TIMEOUT_SECONDS = 25.0
HOP_PLAN_POLL_SECONDS = 0.25
# The stored plan changes only through a reset, which the monitor sees as a
# new boot cookie.  The slow periodic re-read is a reconciliation guard.
HOP_PLAN_READBACK_PASSES = 10


class UsbSetReenumeratingError(RuntimeError):
    """A complete-set operation saw a temporarily incomplete USB set."""

    def __init__(self, missing_serials: Sequence[str] = ()) -> None:
        self.missing_serials = tuple(str(item) for item in missing_serials)
        super().__init__(
            "USB set is still re-enumerating; no changes were made"
            + (
                ": missing " + ", ".join(self.missing_serials)
                if self.missing_serials
                else ""
            )
        )


class MonitorGateBusyError(TimeoutError):
    """A passive monitor pass yielded to an in-flight device operation."""

    audit_as_warning = True


class HopPlanError(RuntimeError):
    """A hop-plan operation stopped for a reason the user can act on.

    ``code`` is stable protocol vocabulary; the frontend bridge owns the
    wording.  ``serials`` names the receivers the condition applies to and
    ``written`` those whose plan record had already been changed.
    """

    UNSETTLED = "UNSETTLED"
    CHANGED = "CHANGED"
    WRITE_FAILED = "WRITE_FAILED"
    VERIFY_FAILED = "VERIFY_FAILED"

    def __init__(
        self,
        code: str,
        message: str,
        *,
        serials: Sequence[str] = (),
        written: Sequence[str] = (),
    ) -> None:
        self.code = code
        self.serials = tuple(str(item) for item in serials)
        self.written = tuple(str(item) for item in written)
        super().__init__(message)


def _audited_operation(
    name: str,
) -> Callable[[Callable[..., object]], Callable[..., object]]:
    """Record one backend call without changing its locking or exceptions."""

    def decorate(function: Callable[..., object]) -> Callable[..., object]:
        @functools.wraps(function)
        def wrapped(self: object, *args: object, **kwargs: object) -> object:
            audit = getattr(self, "audit", None)
            if audit is None:
                return function(self, *args, **kwargs)
            compact_args = tuple(_compact_audit_value(value) for value in args)
            compact_kwargs = {
                key: _compact_audit_value(value) for key, value in kwargs.items()
            }
            with audit.operation(
                name,
                args=compact_args,
                kwargs=compact_kwargs,
            ) as operation_id:
                result = function(self, *args, **kwargs)
                audit.event(
                    "operation.result",
                    operation=name,
                    operation_id=operation_id,
                    result=_compact_audit_value(result),
                )
                return result

        return wrapped

    return decorate


def _settings_path() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    return root / "Kotletka Coordinator 2.0" / "settings.json"


def hid_path_to_instance_id(path: str) -> str | None:
    """Convert a Windows HID interface path to its PnP instance id."""

    normalized = path.strip()
    if normalized.startswith("\\\\?\\"):
        normalized = normalized[4:]
    parts = normalized.split("#")
    if len(parts) < 3 or parts[0].lower() != "hid":
        return None
    return "HID\\" + parts[1].upper() + "\\" + parts[2].upper()


class UsbDomainResolver:
    """Resolve the PCI USB host-controller ancestor without subprocesses."""

    def __init__(self) -> None:
        self.available = os.name == "nt"
        if not self.available:
            return
        try:
            self.cfg = ctypes.WinDLL("cfgmgr32.dll")
            self.cfg.CM_Locate_DevNodeW.argtypes = [
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_wchar_p,
                ctypes.c_uint32,
            ]
            self.cfg.CM_Locate_DevNodeW.restype = ctypes.c_uint32
            self.cfg.CM_Get_Parent.argtypes = [
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_uint32,
                ctypes.c_uint32,
            ]
            self.cfg.CM_Get_Parent.restype = ctypes.c_uint32
            self.cfg.CM_Get_Device_IDW.argtypes = [
                ctypes.c_uint32,
                ctypes.c_wchar_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
            ]
            self.cfg.CM_Get_Device_IDW.restype = ctypes.c_uint32
        except (AttributeError, OSError):
            self.available = False

    def _device_id(self, node: int) -> str | None:
        buffer = ctypes.create_unicode_buffer(1024)
        if self.cfg.CM_Get_Device_IDW(node, buffer, len(buffer), 0) != CFG_SUCCESS:
            return None
        return buffer.value

    def resolve(self, device: HidDevice) -> str:
        instance_id = hid_path_to_instance_id(device.path)
        if not self.available or instance_id is None:
            return f"UNKNOWN:{device.serial or device.index}"
        node = ctypes.c_uint32()
        if (
            self.cfg.CM_Locate_DevNodeW(
                ctypes.byref(node),
                instance_id,
                0,
            )
            != CFG_SUCCESS
        ):
            return f"UNKNOWN:{device.serial or device.index}"
        chain: list[str] = []
        current = node.value
        for _ in range(20):
            identifier = self._device_id(current)
            if identifier:
                chain.append(identifier)
                if identifier.upper().startswith("PCI\\"):
                    # A short stable label keeps the monitor readable while
                    # the complete controller ID remains deterministic.
                    digest = (
                        hashlib.sha1(identifier.upper().encode("utf-8"))
                        .hexdigest()[:4]
                        .upper()
                    )
                    return f"USB-{digest}"
            parent = ctypes.c_uint32()
            if (
                self.cfg.CM_Get_Parent(
                    ctypes.byref(parent),
                    current,
                    0,
                )
                != CFG_SUCCESS
            ):
                break
            current = parent.value
        return f"UNKNOWN:{device.serial or device.index}"


@dataclass(frozen=True)
class UniversalDongle:
    radio: ManagedRadio
    domain: str

    @property
    def uid(self) -> str:
        return self.radio.physical_uid

    @property
    def device(self) -> HidDevice:
        return self.radio.device

    @property
    def unified(self) -> UnifiedControlState:
        assert self.radio.unified is not None
        return self.radio.unified

    @property
    def role(self) -> int:
        return self.unified.role

    @property
    def channels(self) -> tuple[int, ...]:
        return tuple(
            self.radio.state.radio_channels
            or channels_from_watchman_id(self.radio.state.derived_id)
        )


@dataclass(frozen=True)
class OrdinaryDongle:
    """One fixed-radio receiver with only native Pair/Unpair writes."""

    uid: str
    serial: str
    product: str
    watchman_id: int
    channels: tuple[int, ...]
    domain: str
    source: str
    blocks_optimization: bool = True
    # A parsed universal control report is still authoritative for identity
    # even when its ABI is too old for Coordinator writes.  Keep the real
    # CAT role visible instead of falsely presenting custom firmware as
    # STOCK; compatibility and mutability are separate properties.
    display_role: str = "STOCK"
    compatibility_error: str = ""
    # Exact HID collection retained for local stock operations.  This is not
    # used by the optimizer and may be absent in synthetic/legacy snapshots.
    device: HidDevice | None = None


@dataclass(frozen=True)
class MonitorRow:
    uid: str
    serial: str
    role: str
    board: str
    channels: tuple[int, ...]
    rssi_dbm: tuple[int | None, ...]
    sync_configured: bool | None
    sync_runtime_state: str
    sync_phase_us: int | None
    usb_domain: str
    error: str = ""
    read_only: bool = False
    tracker_serial: str = ""
    tracker_identity_error: str = ""
    tracker_link: str = TRACKER_LINK_UNKNOWN
    tracker_identity: str = TRACKER_IDENTITY_UNKNOWN
    # CAT hop plan (unified v1.3.21+).  ``hop_anchor`` is the measured hop
    # index of USB frame 1 and is published only when it was latched under
    # LOCK; ``hop_plan_anchor`` is the record stored in the dongle.
    hop_plan_support: str = HOP_SUPPORT_UNKNOWN
    firmware_version: str = ""
    hop_anchor: int | None = None
    hop_anchor_stable: bool = False
    hop_plan_anchor: int | None = None
    hop_plan_corrections: int | None = None

    @property
    def tracker_connected(self) -> bool:
        """Compatibility view derived from the single semantic link state."""

        return self.tracker_link == TRACKER_LINK_CONNECTED


def hop_cat_from_row(row: MonitorRow) -> HopCat | None:
    """Planner view of one monitor row; ``None`` for anything but a CAT."""

    if row.role != "CAT":
        return None
    if row.read_only:
        # A read-only CAT runs firmware the Coordinator does not write to.
        support = HOP_SUPPORT_UNSUPPORTED
    elif row.hop_plan_support == HOP_SUPPORT_NOT_APPLICABLE:
        # "Not applicable" is reserved for non-CAT rows on the wire.
        support = HOP_SUPPORT_UNKNOWN
    else:
        support = row.hop_plan_support
    return HopCat(
        uid=row.uid,
        serial=row.serial,
        usb_domain=row.usb_domain,
        channels=tuple(row.channels),
        support=support,
        sync_locked=row.sync_runtime_state == SYNC_RUNTIME_LOCKED,
        sync_settling=row.sync_runtime_state
        in (SYNC_RUNTIME_ACQUIRING, SYNC_RUNTIME_MEASURING),
        phase_us=row.sync_phase_us,
        anchor=row.hop_anchor,
        anchor_stable=row.hop_anchor_stable,
        stored_anchor=row.hop_plan_anchor,
        corrections=row.hop_plan_corrections,
        firmware_version=row.firmware_version,
    )


def evaluate_hop_rows(rows: Sequence[MonitorRow]) -> HopEvaluation:
    """Plan and classify the CATs of one monitor snapshot."""

    return evaluate_hop_plan(
        tuple(cat for cat in map(hop_cat_from_row, rows) if cat is not None)
    )


@dataclass(frozen=True)
class HopPlanRow:
    """One CAT of a hop-plan preview and what applying it would do."""

    uid: str
    serial: str
    usb_domain: str
    channels: tuple[int, ...]
    phase_us: int | None
    measured_anchor: int | None
    stored_anchor: int | None
    planned_anchor: int | None
    action: str
    state: str


@dataclass(frozen=True)
class HopPlanPreview:
    mode: str
    rows: tuple[HopPlanRow, ...]
    baseline_cost: tuple[int, ...] = (0,) * 6
    planned_cost: tuple[int, ...] = (0,) * 6
    # Exact planner input per USB domain, in ``watchman_hop_plan.py plan``
    # snapshot format, so a preview can be cross-checked from the command line.
    snapshots: tuple[tuple[dict[str, object], ...], ...] = ()

    @property
    def writes(self) -> tuple[HopPlanRow, ...]:
        return tuple(
            row for row in self.rows if row.action == HOP_PLAN_ACTION_WRITE
        )


@dataclass(frozen=True)
class Discovery:
    dongles: tuple[UniversalDongle, ...]
    ignored_count: int
    warnings: tuple[str, ...]
    ordinary: tuple[OrdinaryDongle, ...] = ()

    @property
    def cats(self) -> tuple[UniversalDongle, ...]:
        return tuple(item for item in self.dongles if item.role == UNIFIED_ROLE_PRIMARY)


def audit_discovery_summary(discovery: Discovery) -> dict[str, object]:
    """Keep useful topology in logs without serializing ID candidate tables."""

    def managed(item: object) -> dict[str, object]:
        device = getattr(item, "device", None)
        unified = getattr(item, "unified", None)
        raw_role = getattr(item, "role", "")
        if raw_role == UNIFIED_ROLE_PRIMARY:
            role = "CAT"
        else:
            role = str(raw_role)
        return {
            "uid": str(getattr(item, "uid", "")),
            "serial": str(getattr(device, "serial", "") or getattr(item, "serial", "")),
            "role": role,
            "board": getattr(unified, "board", getattr(item, "board", "")),
            "abi_version": getattr(unified, "abi_version", None),
            "channels": tuple(getattr(item, "channels", ())),
            "domain": str(getattr(item, "domain", getattr(item, "usb_domain", ""))),
            "tx_dbm": getattr(
                unified,
                "desired_txpower_dbm",
                getattr(item, "tx_dbm", None),
            ),
            "persistent_sync": getattr(unified, "persistent_sync", None),
            "persistent_sync_phase_us": getattr(
                unified,
                "persistent_sync_phase_us",
                getattr(item, "sync_phase_us", None),
            ),
        }

    return {
        "dongles": [managed(item) for item in discovery.dongles],
        "ordinary": [
            {
                "uid": item.uid,
                "serial": item.serial,
                "role": item.display_role,
                "source": item.source,
                "channels": tuple(item.channels),
                "domain": item.domain,
                "compatibility_error": item.compatibility_error,
            }
            for item in getattr(discovery, "ordinary", ())
        ],
        "ignored_count": int(discovery.ignored_count),
        "warnings": tuple(getattr(discovery, "warnings", ())),
    }


def audit_monitor_rows(rows: Sequence[MonitorRow]) -> list[dict[str, object]]:
    return [dict(vars(row)) for row in rows]


def _compact_audit_value(value: object) -> object:
    if isinstance(value, Discovery):
        return audit_discovery_summary(value)
    if isinstance(value, (tuple, list)) and all(
        isinstance(item, MonitorRow) for item in value
    ):
        return audit_monitor_rows(value)
    return value


@dataclass(frozen=True)
class PairingStartResult:
    receiver_uid: str
    receiver_serial: str
    timeout_ms: int
    initial_radio_verified: bool | None = None
    startup_rearm_attempted: bool = False
    startup_rearm_disabled_verified: bool = False
    startup_rearm_enabled_verified: bool = False
    link_detected_during_start: bool = False


@dataclass(frozen=True)
class PairingLinkProbeResult:
    """One low-cost live-link sample from an actively pairing CAT.

    Boolean conversion answers the common connected/not-connected question,
    while the diagnostic fields let the GUI distinguish "no tracker packet
    yet" from "the stock pairing loop has already stopped" without another
    full discovery pass.
    """

    connected: bool
    diagnostic: PairingDiagnosticState | None
    diagnostic_error: str = ""

    def __bool__(self) -> bool:
        return self.connected


@dataclass(frozen=True)
class PairingRearmResult:
    receiver_uid: str
    receiver_serial: str
    timeout_ms: int
    disabled_verified: bool
    enabled_verified: bool


@dataclass(frozen=True)
class _SyncRollbackEntry:
    uid: str
    persistent_sync_phase_us: int | None


@dataclass(frozen=True)
class _OptimizationRollbackSnapshot:
    assignments: tuple[Assignment, ...]
    sync: tuple[_SyncRollbackEntry, ...]


@dataclass
class _StockActivityWorker:
    key: str
    receiver: str
    uid: str
    device: HidDevice
    stop_event: threading.Event
    thread: threading.Thread | None = None
    last_activity: float = 0.0
    # A relationship-changing command invalidates a ReadFile that was already
    # pending when the command was sent.  Without this generation, that old
    # completion can resurrect a tracker immediately after a successful wipe.
    activity_generation: int = 0
    error: str = ""


class StockHidActivityMonitor:
    """Detect live STOCK uplinks through a shared read-only HID queue.

    Each file handle owns an independent Windows input queue, so flushing or
    reading this observer never consumes SteamVR's reports.  A connected
    receiver is sampled four times per second instead of draining all ~667-Hz
    Watchman traffic; disconnected receivers sleep in one pending ReadFile.
    No feature/output report is ever sent to the dongle.
    """

    SAMPLE_SECONDS = 0.25
    WAIT_MILLISECONDS = 250
    RETRY_SECONDS = 2.0

    def __init__(
        self,
        api: WindowsHid,
        *,
        audit: CoordinatorAuditLog | None = None,
    ) -> None:
        self.api = api
        self.audit = audit
        self.lock = threading.RLock()
        self.workers: dict[str, _StockActivityWorker] = {}
        self.retry_after: dict[str, float] = {}
        self.closed = False

    def _record_activity(
        self,
        worker: _StockActivityWorker,
        activity_generation: int,
    ) -> None:
        with self.lock:
            if (
                self.workers.get(worker.key) is worker
                and worker.activity_generation == activity_generation
            ):
                worker.last_activity = time.monotonic()

    def forget(self, uid: str) -> None:
        """Invalidate held activity before a pairing relationship can change."""

        uid = uid.strip().upper()
        with self.lock:
            for worker in self.workers.values():
                if worker.uid.upper() == uid:
                    worker.last_activity = 0.0
                    worker.activity_generation += 1
        if self.audit is not None:
            self.audit.event("tracker.stock_observer.forget", uid=uid)

    def _run(self, worker: _StockActivityWorker) -> None:
        reader = OverlappedReader(self.api)
        handle: int | None = None
        event: int | None = None
        if self.audit is not None:
            self.audit.event(
                "tracker.stock_observer.begin",
                receiver_key=worker.key,
                receiver=worker.receiver,
                uid=worker.uid,
                serial=worker.device.serial,
                path=worker.device.path,
            )
        try:
            handle, event, overlapped = reader.open(worker.device)
            while not worker.stop_event.is_set():
                with self.lock:
                    activity_generation = worker.activity_generation
                # Discard only this observer handle's accumulated reports.
                # SteamVR owns a different file object and a different queue.
                if not reader.api.hid.HidD_FlushQueue(handle):
                    raise OSError(
                        ctypes.get_last_error(),
                        "STOCK HID queue flush failed",
                    )
                if not reader.kernel32.ResetEvent(event):
                    raise OSError(ctypes.get_last_error(), "ResetEvent failed")
                buffer = (ctypes.c_ubyte * max(1, worker.device.input_report_bytes))()
                transferred = wintypes.DWORD()
                immediate = reader.kernel32.ReadFile(
                    handle,
                    buffer,
                    worker.device.input_report_bytes,
                    None,
                    ctypes.byref(overlapped),
                )
                if not immediate and ctypes.get_last_error() != ERROR_IO_PENDING:
                    raise OSError(
                        ctypes.get_last_error(),
                        "STOCK overlapped ReadFile failed",
                    )
                while not immediate:
                    wait = reader.kernel32.WaitForSingleObject(
                        event,
                        self.WAIT_MILLISECONDS,
                    )
                    if worker.stop_event.is_set():
                        reader.kernel32.CancelIoEx(handle, ctypes.byref(overlapped))
                        reader.kernel32.WaitForSingleObject(event, 1000)
                        return
                    if wait == WAIT_OBJECT_0:
                        break
                    if wait != WAIT_TIMEOUT:
                        raise OSError(int(wait), "WaitForSingleObject failed")
                if not reader.kernel32.GetOverlappedResult(
                    handle,
                    ctypes.byref(overlapped),
                    ctypes.byref(transferred),
                    False,
                ):
                    error = ctypes.get_last_error()
                    if error == ERROR_OPERATION_ABORTED and worker.stop_event.is_set():
                        return
                    raise OSError(error, "STOCK GetOverlappedResult failed")
                if transferred.value and int(buffer[0]) in (
                    REPORT_ONE_SLOT,
                    REPORT_TWO_SLOTS,
                ):
                    self._record_activity(worker, activity_generation)
                worker.stop_event.wait(self.SAMPLE_SECONDS)
        except Exception as caught:
            if self.audit is not None:
                self.audit.exception(
                    "tracker.stock_observer.error",
                    caught,
                    trace=traceback.format_exc(),
                    receiver_key=worker.key,
                    receiver=worker.receiver,
                    uid=worker.uid,
                    serial=worker.device.serial,
                    path=worker.device.path,
                    retry_seconds=self.RETRY_SECONDS,
                )
            with self.lock:
                worker.error = str(caught)
                self.retry_after[worker.key] = time.monotonic() + self.RETRY_SECONDS
        finally:
            if handle is not None:
                reader.kernel32.CancelIoEx(handle, None)
                reader.kernel32.CloseHandle(handle)
            if event is not None:
                reader.kernel32.CloseHandle(event)
            if self.audit is not None:
                self.audit.event(
                    "tracker.stock_observer.end",
                    receiver_key=worker.key,
                    receiver=worker.receiver,
                    uid=worker.uid,
                    serial=worker.device.serial,
                    path=worker.device.path,
                    stopped=worker.stop_event.is_set(),
                    error=worker.error,
                )

    def snapshot(
        self,
        visible_receivers: dict[str, tuple[str, HidDevice, str]],
    ) -> dict[str, tuple[str, HidDevice, str]]:
        visible = {
            str(key).strip().upper(): (
                str(value[0]).strip().upper(),
                value[1],
                str(value[2] if len(value) >= 3 else key).strip().upper(),
            )
            for key, value in visible_receivers.items()
            if key and isinstance(value, tuple) and len(value) >= 2
        }
        now = time.monotonic()
        with self.lock:
            if self.closed:
                return {}
            for key, worker in tuple(self.workers.items()):
                current = visible.get(key)
                changed = bool(
                    current is None
                    or current[0] != worker.uid
                    or current[1].path != worker.device.path
                )
                stopped = bool(
                    worker.thread is not None and not worker.thread.is_alive()
                )
                if changed or stopped:
                    worker.stop_event.set()
                    self.workers.pop(key, None)
            for key, (uid, device, receiver) in visible.items():
                if key in self.workers:
                    continue
                if now < self.retry_after.get(key, 0.0):
                    continue
                worker = _StockActivityWorker(
                    key=key,
                    receiver=receiver,
                    uid=uid,
                    device=device,
                    stop_event=threading.Event(),
                )
                worker.thread = threading.Thread(
                    target=self._run,
                    args=(worker,),
                    name=f"stock-hid-{uid}",
                    daemon=True,
                )
                self.workers[key] = worker
                worker.thread.start()
            return {
                key: (worker.uid, worker.device, worker.receiver)
                for key, worker in self.workers.items()
                if now - worker.last_activity <= TRACKER_LIVE_HOLD_SECONDS
                and worker.last_activity > 0.0
            }

    def request_close(self) -> tuple[_StockActivityWorker, ...]:
        with self.lock:
            self.closed = True
            workers = tuple(self.workers.values())
            for worker in workers:
                worker.stop_event.set()
        return workers

    def close(self) -> None:
        workers = self.request_close()
        for worker in workers:
            if worker.thread is not None:
                worker.thread.join(timeout=1.0)
        with self.lock:
            self.workers.clear()


TRACKER_SERIAL_RE = re.compile(r"LHR-[0-9A-F]{8}", re.IGNORECASE)


def tracker_serial_from_config(compressed: bytes) -> str | None:
    """Extract the exact LHR identity from a Watchman config stream."""

    try:
        decoded = zlib.decompress(compressed)
        config = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError, zlib.error):
        return None
    if not isinstance(config, dict):
        return None
    serial = str(config.get("device_serial_number", "")).strip().upper()
    return serial if TRACKER_SERIAL_RE.fullmatch(serial) else None


def read_tracker_identity(
    api: WindowsHid,
    device: HidDevice,
    *,
    timeout_seconds: float = 3.0,
) -> str | None:
    """Read one connected tracker's identity through standard HID reports."""

    compressed = api.read_tracker_config(
        device,
        timeout_seconds=timeout_seconds,
    )
    return tracker_serial_from_config(compressed)


class LiveTrackerResolver:
    """Name active trackers using Watchman HID only.

    CAT liveness comes from the existing CRC-valid counter; STOCK liveness is
    observed through a sampled shared read-only HID queue.  For a newly active
    relationship, one bounded read of standard feature reports 0x10/0x11 runs
    in the background.  Its identity is kept only while that uplink remains
    active; no historical receiver-to-tracker relationship is persisted or
    reused.  The resolver deliberately has no VR-runtime dependency.
    """

    FAST_RETRY_SECONDS = 1.0
    RETRY_SECONDS = 10.0

    def __init__(
        self,
        api: WindowsHid,
        probe: Callable[[HidDevice], str | None] | None = None,
        stock_activity_monitor: object | None = None,
        audit: CoordinatorAuditLog | None = None,
    ) -> None:
        self.api = api
        self.audit = audit
        self.probe = probe or (lambda device: read_tracker_identity(api, device))
        self.probe_enabled = probe is not None or callable(
            getattr(api, "read_tracker_config", None)
        )
        self.stock_activity = stock_activity_monitor
        if self.stock_activity is None and isinstance(api, WindowsHid):
            self.stock_activity = StockHidActivityMonitor(api, audit=audit)
        self.lock = threading.RLock()
        self.closed = False
        self.active: dict[str, tuple[str, HidDevice, str]] = {}
        self.mapping: dict[str, str] = {}
        self.pending: dict[str, int] = {}
        self.generation: dict[str, int] = {}
        self.attempts: dict[str, int] = {}
        self.retry_after: dict[str, float] = {}
        self.probe_errors: dict[str, str] = {}
        self.threads: set[threading.Thread] = set()
        self.identity_callback: Callable[[str, str, int], None] | None = None

    def set_identity_callback(
        self,
        callback: Callable[[str, str, int], None] | None,
    ) -> None:
        """Publish a proven LHR-ID without waiting for the next monitor tick."""

        with self.lock:
            self.identity_callback = None if self.closed else callback

    def identity_event_is_current(
        self,
        uid: str,
        tracker: str,
        generation: int,
    ) -> bool:
        """Reject a callback superseded by Unpair, reconnect or HID replug."""

        uid = uid.strip().upper()
        tracker = tracker.strip().upper()
        with self.lock:
            return bool(
                not self.closed
                and self.generation.get(uid) == int(generation)
                and self.mapping.get(uid) == tracker
                and any(
                    active_uid == uid
                    for active_uid, _device, _receiver in self.active.values()
                )
            )

    def _known_tracker(self, uid: str) -> str | None:
        return self.mapping.get(uid)

    def _remember_tracker(self, uid: str, tracker: str) -> None:
        tracker = tracker.strip().upper()
        if not TRACKER_SERIAL_RE.fullmatch(tracker):
            return
        self.mapping[uid] = tracker

    def forget(self, uid: str) -> None:
        """Forget the current in-memory identity before pairing can change."""

        uid = uid.strip().upper()
        if self.audit is not None:
            self.audit.event("tracker.identity.forget", uid=uid)
        with self.lock:
            self.mapping.pop(uid, None)
            self.generation[uid] = self.generation.get(uid, 0) + 1
            self.pending.pop(uid, None)
            self.attempts.pop(uid, None)
            self.retry_after.pop(uid, None)
            self.probe_errors.pop(uid, None)
        forget_activity = getattr(self.stock_activity, "forget", None)
        if callable(forget_activity):
            forget_activity(uid)

    @staticmethod
    def _active_by_uid(
        active: dict[str, tuple[str, HidDevice, str]],
    ) -> dict[str, tuple[str, str]]:
        return {
            uid: (key, device.path) for key, (uid, device, _receiver) in active.items()
        }

    def _run_probe(
        self,
        receiver: str,
        uid: str,
        device: HidDevice,
        generation: int,
    ) -> None:
        tracker: str | None = None
        probe_error = ""
        notify_callback: Callable[[str, str, int], None] | None = None
        notify_tracker = ""
        if self.audit is not None:
            self.audit.event(
                "tracker.identity_probe.begin",
                receiver=receiver,
                uid=uid,
                serial=device.serial,
                path=device.path,
                generation=generation,
            )
        try:
            tracker = self.probe(device)
        except Exception as caught:
            probe_error = str(caught) or caught.__class__.__name__
            tracker = None
            if self.audit is not None:
                self.audit.exception(
                    "tracker.identity_probe.error",
                    caught,
                    trace=traceback.format_exc(),
                    receiver=receiver,
                    uid=uid,
                    serial=device.serial,
                    path=device.path,
                    generation=generation,
                )
        with self.lock:
            if self.pending.get(uid) == generation:
                self.pending.pop(uid, None)
            # ``receiver`` is the resolver's current relationship key.  New
            # callers use the immutable physical UID; legacy/test callers may
            # still use a receiver serial.  Looking it up by UID here broke
            # the latter and, more importantly, could accept a stale probe.
            current = self.active.get(receiver)
            still_current = bool(
                not self.closed
                and current is not None
                and current[0] == uid
                and current[1].path == device.path
                and self.generation.get(uid) == generation
            )
            if still_current and tracker is not None:
                self._remember_tracker(uid, tracker)
                self.retry_after.pop(uid, None)
                self.probe_errors.pop(uid, None)
                notify_tracker = self.mapping.get(uid, "")
                if notify_tracker:
                    notify_callback = self.identity_callback
            elif still_current:
                self.probe_errors[uid] = (
                    probe_error or "the HID configuration has no valid LHR ID"
                )
                # A transient HID timeout must not leave a live tracker named
                # "Connecting" until the relationship happens to reset.  Do
                # one quick retry, then keep probing at a deliberately sparse
                # cadence for as long as the same radio link remains active.
                # ``pending`` still guarantees at most one read per receiver.
                attempts = self.attempts.get(uid, 1)
                retry_seconds = (
                    self.FAST_RETRY_SECONDS if attempts < 2 else self.RETRY_SECONDS
                )
                self.retry_after[uid] = time.monotonic() + retry_seconds
            self.threads.discard(threading.current_thread())
        if notify_callback is not None:
            try:
                notify_callback(uid, notify_tracker, generation)
            except Exception as caught:
                # Tracker naming is informational; a failed GUI notification
                # must not poison the resolver or radio monitor.
                if self.audit is not None:
                    self.audit.exception(
                        "tracker.identity_callback.error",
                        caught,
                        trace=traceback.format_exc(),
                        receiver=receiver,
                        uid=uid,
                        tracker=notify_tracker,
                        generation=generation,
                    )
        if self.audit is not None:
            self.audit.event(
                "tracker.identity_probe.end",
                receiver=receiver,
                uid=uid,
                serial=device.serial,
                path=device.path,
                generation=generation,
                still_current=still_current,
                tracker=tracker or "",
                error=probe_error,
            )

    def _invalidate_relationship_locked(self, uid: str) -> None:
        """Invalidate one relationship while ``self.lock`` is held."""

        self.mapping.pop(uid, None)
        self.generation[uid] = self.generation.get(uid, 0) + 1
        self.attempts.pop(uid, None)
        self.retry_after.pop(uid, None)
        self.probe_errors.pop(uid, None)

    def _start_probe_locked(
        self,
        key: str,
        uid: str,
        device: HidDevice,
        now: float,
    ) -> None:
        """Start at most one identity read while ``self.lock`` is held."""

        if (
            self._known_tracker(uid) is not None
            or not self.probe_enabled
            or uid in self.pending
            or now < self.retry_after.get(uid, 0.0)
        ):
            return
        generation = self.generation.setdefault(uid, 1)
        self.attempts[uid] = self.attempts.get(uid, 0) + 1
        thread = threading.Thread(
            target=self._run_probe,
            args=(key, uid, device, generation),
            name=f"tracker-identity-{uid}",
            daemon=True,
        )
        self.pending[uid] = generation
        self.threads.add(thread)
        thread.start()

    def observe_live_receiver(
        self,
        key: str,
        uid: str,
        device: HidDevice,
        receiver: str,
    ) -> str:
        """Incrementally publish one live CAT without clearing other links.

        The pairing fast path knows only the selected CAT.  Calling the normal
        full ``snapshot`` with that partial set would incorrectly make every
        other CAT/STOCK relationship disappear.  This method updates exactly
        one physical receiver and leaves the rest of the resolver untouched.
        """

        key = key.strip().upper()
        uid = uid.strip().upper()
        receiver = receiver.strip().upper()
        if not key or not uid:
            return ""
        now = time.monotonic()
        with self.lock:
            if self.closed:
                return ""
            old_at_key = self.active.get(key)
            if old_at_key is not None and old_at_key[0] != uid:
                self._invalidate_relationship_locked(old_at_key[0])
            previous = self._active_by_uid(self.active).get(uid)
            for other_key, value in tuple(self.active.items()):
                if other_key != key and value[0] == uid:
                    self.active.pop(other_key, None)
            current = (key, device.path)
            if previous != current:
                self._invalidate_relationship_locked(uid)
            self.active[key] = (uid, device, receiver)
            self._start_probe_locked(key, uid, device, now)
            return self.mapping.get(uid, "")

    def snapshot(
        self,
        active_receivers: dict[str, tuple[object, ...]] | None = None,
        visible_receivers: dict[str, tuple[object, ...]] | None = None,
    ) -> dict[str, str]:
        def normalize(
            values: dict[str, tuple[object, ...]],
        ) -> dict[str, tuple[str, HidDevice, str]]:
            result: dict[str, tuple[str, HidDevice, str]] = {}
            for raw_key, value in values.items():
                if not raw_key or not isinstance(value, tuple) or len(value) < 2:
                    continue
                key = str(raw_key).strip().upper()
                uid = str(value[0]).strip().upper()
                device = value[1]
                receiver = str(value[2] if len(value) >= 3 else raw_key).strip().upper()
                result[key] = (uid, device, receiver)
            return result

        active = normalize(active_receivers or {})
        visible = normalize(visible_receivers or {})
        if self.stock_activity is not None:
            try:
                active.update(self.stock_activity.snapshot(visible))
            except Exception as error:
                # Passive naming must never break the radio monitor.
                if self.audit is not None:
                    self.audit.exception(
                        "tracker.stock_observer.snapshot_error",
                        error,
                        trace=traceback.format_exc(),
                    )
        if active_receivers is None and visible_receivers is None:
            return {}
        now = time.monotonic()
        with self.lock:
            if self.closed:
                return {}
            previous = self._active_by_uid(self.active)
            current = self._active_by_uid(active)
            for uid in previous.keys() | current.keys():
                if previous.get(uid) != current.get(uid):
                    # A receiver becoming quiet, reconnecting, or changing its
                    # active HID path invalidates the old tracker identity.
                    # The next live relationship must identify itself again.
                    self._invalidate_relationship_locked(uid)
            self.active = active

            for key in sorted(active):
                uid, device, _receiver = active[key]
                self._start_probe_locked(key, uid, device, now)

            result = {
                key: tracker
                for key, (uid, _device, _receiver) in active.items()
                if (tracker := self._known_tracker(uid)) is not None
            }
        return result

    def diagnostics(self) -> dict[str, str]:
        """Return only current relationship errors, keyed like ``snapshot``."""

        with self.lock:
            return {
                key: error
                for key, (uid, _device, _receiver) in self.active.items()
                if (error := self.probe_errors.get(uid))
            }

    def request_close(self) -> tuple[threading.Thread, ...]:
        with self.lock:
            self.closed = True
            self.identity_callback = None
            threads = tuple(self.threads)
            self.active.clear()
            self.mapping.clear()
            self.probe_errors.clear()
        request_activity_close = getattr(
            self.stock_activity,
            "request_close",
            None,
        )
        if callable(request_activity_close):
            request_activity_close()
        for thread in threads:
            if thread.is_alive():
                cancel_thread_synchronous_io(thread)
        return threads

    def close(self) -> None:
        threads = self.request_close()
        if self.stock_activity is not None:
            try:
                self.stock_activity.close()
            except Exception as error:
                if self.audit is not None:
                    self.audit.exception(
                        "tracker.stock_observer.close_error",
                        error,
                        trace=traceback.format_exc(),
                    )
        for thread in threads:
            thread.join(timeout=0.2)


class Settings:
    def __init__(
        self,
        path: Path | None = None,
        *,
        audit: CoordinatorAuditLog | None = None,
    ) -> None:
        self.path = path or _settings_path()
        self.audit = audit
        self._lock = threading.RLock()
        self.boards: dict[str, int] = {}
        self.ui_row_order: list[str] = []
        self.load_warning = ""
        # This is only the preferred optimizer scope.  Loading the GUI must
        # never apply a radio plan or enable SYNC automatically.
        self.include_other_dongles = True
        self.load()

    def _quarantine(self, reason: str) -> None:
        if not self.path.exists():
            return
        timestamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        quarantine = self.path.with_name(
            f"{self.path.stem}.corrupt-{timestamp}{self.path.suffix}"
        )
        try:
            os.replace(self.path, quarantine)
        except OSError as error:
            self.load_warning = (
                f"The settings are damaged ({reason}) and could not be "
                f"backed up: {error}"
            )
        else:
            self.load_warning = (
                f"The settings are damaged ({reason}) and were moved to {quarantine}"
            )
        if self.audit is not None:
            self.audit.event(
                "settings.quarantine",
                level="WARNING",
                path=str(self.path),
                reason=reason,
                warning=self.load_warning,
            )

    def load(self) -> None:
        if self.audit is not None:
            self.audit.event("settings.load.begin", path=str(self.path))
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if self.audit is not None:
                self.audit.event("settings.load.missing", path=str(self.path))
            return
        except OSError as error:
            self.load_warning = f"The settings could not be read: {error}"
            if self.audit is not None:
                self.audit.exception(
                    "settings.load.error",
                    error,
                    path=str(self.path),
                )
            return
        except (ValueError, TypeError) as error:
            self._quarantine(str(error))
            return
        if not isinstance(value, dict):
            self._quarantine("the root value must be an object")
            return
        if value.get("version") != SETTINGS_VERSION:
            self._quarantine(f"unsupported version {value.get('version')!r}")
            return
        raw_include_other = value.get("include_other_dongles", True)
        if isinstance(raw_include_other, bool):
            self.include_other_dongles = raw_include_other
        boards: dict[str, int] = {}
        raw_boards = value.get("known_boards", {})
        if not isinstance(raw_boards, dict):
            raw_boards = {}
        for key, raw_board in raw_boards.items():
            try:
                board = int(raw_board)
            except (TypeError, ValueError):
                continue
            if re.fullmatch(r"[0-9A-Fa-f]{16}", str(key)) and board in (
                UNIFIED_BOARD_BARE,
                UNIFIED_BOARD_RFX2401C,
            ):
                boards[str(key).upper()] = board
        self.boards = boards
        raw_row_order = value.get("ui_row_order", [])
        if not isinstance(raw_row_order, list):
            raw_row_order = []
        row_order: list[str] = []
        seen_row_keys: set[str] = set()
        for raw_key in raw_row_order:
            key = str(raw_key).strip().upper()
            if not key or len(key) > 512 or key in seen_row_keys:
                continue
            row_order.append(key)
            seen_row_keys.add(key)
        self.ui_row_order = row_order
        # Builds through 2.11.9 persisted receiver -> LHR history here.  It is
        # deliberately ignored and removed: pairing UI now represents only a
        # currently active uplink, never a remembered relationship.
        if any(key in value for key in ("known_trackers", "shadow_targets", "bridge_rotations")):
            try:
                self.save()
            except OSError:
                pass
        if self.audit is not None:
            self.audit.event(
                "settings.load.end",
                path=str(self.path),
                include_other_dongles=self.include_other_dongles,
                boards=self.boards,
                ui_row_order=self.ui_row_order,
                warning=self.load_warning,
            )

    def save(self) -> None:
        with self._lock:
            value = {
                "version": SETTINGS_VERSION,
                "include_other_dongles": self.include_other_dongles,
                "known_boards": dict(self.boards),
                "ui_row_order": list(self.ui_row_order),
            }
        if self.audit is not None:
            self.audit.event(
                "settings.save.begin",
                path=str(self.path),
                value=value,
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{time.time_ns()}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError as error:
            if self.audit is not None:
                self.audit.exception(
                    "settings.save.error",
                    error,
                    path=str(self.path),
                    value=value,
                )
            raise
        finally:
            # If a disk/permission error happens after creating the temporary
            # file, do not accumulate stale settings fragments forever.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        if self.audit is not None:
            self.audit.event(
                "settings.save.end",
                path=str(self.path),
                value=value,
            )


    def remember_ui_row_order(self, row_keys: Sequence[str]) -> bool:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw_key in row_keys:
            key = str(raw_key).strip().upper()
            if not key or len(key) > 512 or key in seen:
                continue
            normalized.append(key)
            seen.add(key)
        with self._lock:
            if self.ui_row_order == normalized:
                return False
            previous = list(self.ui_row_order)
            self.ui_row_order = normalized
            try:
                self.save()
            except BaseException:
                self.ui_row_order = previous
                raise
        return True


class Coordinator2Core:
    """Serialized operations used by both the GUI and deterministic tests."""

    def __init__(
        self,
        api: WindowsHid | None = None,
        *,
        settings: Settings | None = None,
        domain_resolver: UsbDomainResolver | None = None,
        tracker_resolver: object | None = None,
        audit: CoordinatorAuditLog | None = None,
    ) -> None:
        self.audit = audit
        self.api = api or WindowsHid()
        set_audit_sink = getattr(self.api, "set_audit_sink", None)
        if callable(set_audit_sink):
            set_audit_sink(audit.sink if audit is not None else None)
        self.settings = settings or Settings(audit=audit)
        if settings is not None and hasattr(settings, "audit"):
            settings.audit = audit
        self.domain_resolver = domain_resolver or UsbDomainResolver()
        self.tracker_resolver = tracker_resolver or LiveTrackerResolver(
            self.api,
            audit=audit,
        )
        self.operation_lock = threading.RLock()
        self.operation_gate_timeout_seconds = OPERATION_GATE_TIMEOUT_SECONDS
        self.monitor_gate_timeout_seconds = MONITOR_GATE_TIMEOUT_SECONDS
        self.shutdown_requested = threading.Event()
        # UID alone is not an RSSI epoch: the same physical dongle keeps its
        # UID across a firmware reset and USB replug.  Cumulative v1.3.9
        # counters are converted to wrap-safe deltas on the host and are never
        # cleared while RADIO IRQ owns them.
        self.rssi_epochs: dict[str, tuple[int, int, str, int, tuple[int, ...]]] = {}
        # Hold the latest raw value briefly during ordinary monitoring so a
        # hop with no sample in one host interval does not flicker.  Explicit
        # Unpair clears this cache immediately; it is never carried into a new
        # relationship.
        self.rssi_last: dict[str, tuple[tuple[int, float] | None, ...]] = {}
        # A positive interval counter is held briefly to bridge an empty GUI
        # polling interval.  It is never persisted across USB removal/reboot.
        self.tracker_last_valid: dict[str, float] = {}
        # The existing shared HID/IMU observer supplies the fast authoritative
        # link state.  ``tracker_last_valid`` remains the fallback when that
        # observer is unavailable; no extra feature transaction is required.
        self.tracker_hid_link: dict[str, bool] = {}
        self.tracker_hid_link_lock = threading.RLock()
        # The monitor already performs the expensive complete discovery.  A
        # local command must reuse that snapshot
        # and validate only the selected physical receiver.  Never turn a
        # one-device write into O(number_of_connected_dongles) feature reads.
        self._last_discovery: Discovery | None = None
        self._universal_cache: dict[str, UniversalDongle] = {}
        self._ordinary_cache: dict[str, OrdinaryDongle] = {}
        self._hid_fingerprint: tuple[tuple[object, ...], ...] | None = None
        # The scan which the fingerprint belongs to.
        self._fingerprint_discovery: Discovery | None = None
        # A SET_FEATURE transition can leave one stale private GET response in
        # the Windows feature-report queue.  Never interpret that one response
        # as permanent lack of C4 support: current universal firmware requires
        # C4.  A short per-boot backoff prevents a genuinely failing HID path
        # from being hammered while still recovering automatically.
        self._pairing_diag_retry_after: dict[str, tuple[str, int, float, str]] = {}
        # Hop-plan telemetry, keyed by physical UID and valid for one boot
        # cookie.  Capability never changes within a boot; the stored plan
        # changes only through a reset; anchor stability needs two latches.
        self._hop_capability: dict[str, tuple[int, str, str]] = {}
        self._hop_readback: dict[str, tuple[int, int | None, int, int]] = {}
        self._hop_anchor_seen: dict[str, tuple[int, int, int, bool]] = {}
        self._hop_monitor_errors: dict[str, str] = {}

    def _save_settings_cache_best_effort(self, *, reason: str) -> str:
        """Persist host-only cache without changing a verified radio result.

        Persistent CAT configuration lives in dongle flash and is authoritative.
        A full disk or a transient settings.json permission error must therefore
        be visible in diagnostics, but must never turn a successfully verified
        firmware transaction into a reported failure or interrupt its rollback.
        """

        try:
            self.settings.save()
        except OSError as error:
            if self.audit is not None:
                self.audit.event(
                    "settings.cache_save_deferred",
                    level="WARNING",
                    reason=reason,
                    path=str(getattr(self.settings, "path", "")),
                    error_type=type(error).__name__,
                    error=str(error),
                )
            return str(error)
        return ""

    def _merge_rssi_samples(
        self,
        uid: str,
        samples: tuple[int | None, ...],
        now: float,
    ) -> tuple[int | None, ...]:
        cached = list(self.rssi_last.get(uid, (None,) * 7))
        displayed: list[int | None] = []
        for index, sample in enumerate(samples):
            if sample is not None:
                cached[index] = (sample, now)
                displayed.append(sample)
                continue
            previous = cached[index]
            if previous is not None and now - previous[1] <= RSSI_HOLD_SECONDS:
                displayed.append(previous[0])
            else:
                cached[index] = None
                displayed.append(None)
        self.rssi_last[uid] = tuple(cached)
        return tuple(displayed)

    def _held_rssi_samples(
        self,
        uid: str,
        now: float,
    ) -> tuple[int | None, ...]:
        return self._merge_rssi_samples(uid, (None,) * 7, now)

    def _record_primary_rssi_sample(
        self,
        uid: str,
        device: HidDevice,
        unified: UnifiedControlState,
        rssi_state: PrimaryRssiState,
        now: float,
    ) -> tuple[tuple[int | None, ...], int, bool]:
        """Convert one cumulative firmware report into a host-side interval.

        Both the one-second table monitor and the short-lived pairing probe
        must advance exactly the same epoch.  Keeping that logic here prevents
        either reader from treating the other reader's baseline as a reboot or
        reporting the same packets twice.
        """

        cumulative_atomic = bool(getattr(rssi_state, "cumulative_atomic", False))
        total_valid = int(
            getattr(
                rssi_state,
                "cumulative_valid_packets",
                rssi_state.total_valid_packets,
            )
            if cumulative_atomic
            else rssi_state.total_valid_packets
        )
        current_identity = (
            int(unified.boot_cookie),
            int(unified.sof_count) & 0xFFFFFFFF,
            device.path,
        )
        previous_epoch = self.rssi_epochs.get(uid)
        same_epoch = previous_epoch is not None
        if previous_epoch is not None:
            (
                previous_cookie,
                previous_sof,
                previous_path,
                _previous_valid,
                _previous_samples,
            ) = previous_epoch
            sof_delta = (current_identity[1] - previous_sof) & 0xFFFFFFFF
            same_epoch = bool(
                current_identity[0] == previous_cookie
                and current_identity[2] == previous_path
                and sof_delta < 0x80000000
            )

        if same_epoch:
            assert previous_epoch is not None
            previous_valid = previous_epoch[3]
            previous_samples = previous_epoch[4]
            sample_counts = tuple(
                int(value) & 0xFF for value in rssi_state.per_hop_sample_counts
            )
            fresh_samples = tuple(
                rssi_value if ((count - old) & 0xFF) != 0 else None
                for rssi_value, count, old in zip(
                    # The established host dataclass field keeps its
                    # historical name, but ABI 1.3.9 fills it with the latest
                    # raw RSSISAMPLE rather than an average.
                    rssi_state.per_hop_average_dbm,
                    sample_counts,
                    previous_samples,
                    strict=True,
                )
            )
            displayed = self._merge_rssi_samples(uid, fresh_samples, now)
            valid_delta = (total_valid - previous_valid) & 0xFFFFFFFF
        else:
            # Never carry samples or link state across a firmware reboot, USB
            # re-enumeration or a newly detected epoch.
            self.rssi_last.pop(uid, None)
            self.tracker_last_valid.pop(uid, None)
            sample_counts = tuple(
                int(value) & 0xFF for value in rssi_state.per_hop_sample_counts
            )
            displayed = (None,) * 7
            valid_delta = 0

        self.rssi_epochs[uid] = (
            current_identity[0],
            current_identity[1],
            current_identity[2],
            total_valid,
            sample_counts,
        )
        if same_epoch and valid_delta > 0:
            self.tracker_last_valid[uid] = now
        return displayed, valid_delta, same_epoch

    @staticmethod
    def _is_current_universal(radio: ManagedRadio) -> bool:
        state = radio.unified
        return bool(
            state is not None
            and state.role == UNIFIED_ROLE_PRIMARY
            and state.abi_version == REQUIRED_UNIFIED_ABI
            and state.persistent_role
            and state.hardware_rssi
            and state.full_txpower
            and state.usb_sof_sync
            and state.autonomous_sync_supported
            and state.transactional_config
        )

    @staticmethod
    def _ordinary_uid(source: str, serial: str, watchman_id: int) -> str:
        material = f"{source}\0{serial}\0{watchman_id:010X}".encode(
            "utf-8",
            errors="replace",
        )
        return "READONLY-" + hashlib.sha1(material).hexdigest()[:16].upper()

    def _safe_domain(self, device: HidDevice | None, serial: str) -> str:
        if device is None:
            return f"UNKNOWN:{serial or '-'}"
        try:
            return self.domain_resolver.resolve(device)
        except (OSError, RuntimeError, ValueError) as error:
            if self.audit is not None:
                self.audit.exception(
                    "usb.domain.resolve_error",
                    error,
                    serial=serial,
                    device=device,
                )
            return f"UNKNOWN:{serial or device.index}"

    def _watchman_devices_by_serial(
        self,
    ) -> dict[tuple[str, str], tuple[HidDevice, ...]]:
        """Return every exact HID path for fixed radios, including duplicates."""

        enumerate_watchman = getattr(self.api, "enumerate_watchman", None)
        if not callable(enumerate_watchman):
            return {}
        try:
            devices = enumerate_watchman()
        except (OSError, RuntimeError, ValueError) as error:
            if self.audit is not None:
                self.audit.exception(
                    "hid.enumerate.fixed_mapping_error",
                    error,
                )
            return {}
        grouped: dict[tuple[str, str], list[HidDevice]] = {}
        for device in devices:
            if not device.serial or not is_supported_coordinator_receiver(device):
                continue
            grouped.setdefault((device.serial, device.product), []).append(device)
        return {
            key: tuple(sorted(value, key=lambda item: (item.path, item.index)))
            for key, value in grouped.items()
        }

    def _current_hid_fingerprint(self) -> tuple[tuple[object, ...], ...] | None:
        """Cheap topology snapshot; no private feature report is read."""

        enumerate_watchman = getattr(self.api, "enumerate_watchman", None)
        if not callable(enumerate_watchman):
            return None
        try:
            devices = enumerate_watchman()
        except OSError as error:
            if self.audit is not None:
                self.audit.exception("hid.fingerprint.error", error)
            return None
        return tuple(
            sorted(
                (
                    device.path.casefold(),
                    device.serial,
                    device.product,
                    int(device.version),
                    int(device.feature_report_bytes),
                )
                for device in devices
                if is_supported_coordinator_receiver(device)
            )
        )

    @_audited_operation("usb_set_changed")
    def usb_set_changed(self, discovery: Discovery | None = None) -> bool:
        """Tell the monitor whether a costly complete rediscovery is needed.

        The fingerprint describes the newest scan only. A caller which still
        holds an older one, because the newest was lost on its way, has to scan
        again even when nothing changed on USB since then.
        """

        if discovery is not None and discovery is not self._fingerprint_discovery:
            return True
        current = self._current_hid_fingerprint()
        return bool(
            current is None
            or self._hid_fingerprint is None
            or current != self._hid_fingerprint
        )

    def drop_unplugged(self, discovery: Discovery) -> Discovery:
        """Remove absent dongles from the newest scan without another scan.

        Only a plain removal is handled here. A dongle which came back under
        another path (a new DeviceID, another port) needs the complete scan,
        and so does everything else that is not a removal.
        """

        enumerate_paths = getattr(self.api, "enumerate_paths", None)
        if not callable(enumerate_paths):
            return discovery
        # A CAT which a running command restarts is not unplugged.
        with self._monitor_transaction():
            known = self._hid_fingerprint
            current = self._current_hid_fingerprint()
            if (
                discovery is not self._fingerprint_discovery
                or known is None
                or current is None
                or not set(current) <= set(known)
            ):
                return discovery
            try:
                present = {path.casefold() for path in enumerate_paths()}
            except OSError as error:
                if self.audit is not None:
                    self.audit.exception("hid.enumerate.presence_error", error)
                return discovery
            absent = {str(entry[0]) for entry in known} - present

            def kept(item: UniversalDongle | OrdinaryDongle) -> bool:
                return item.device is None or item.device.path.casefold() not in absent

            def without_absent(value: Discovery) -> Discovery:
                return replace(
                    value,
                    dongles=tuple(filter(kept, value.dongles)),
                    ordinary=tuple(filter(kept, value.ordinary)),
                )

            result = without_absent(discovery)
            if result == discovery:
                return discovery
            removed = {
                item.device.path.casefold()
                for item in (*discovery.dongles, *discovery.ordinary)
                if item.device is not None and not kept(item)
            }
            # Whatever else is missing stays in the fingerprint, so it still
            # asks for the complete scan.
            self._hid_fingerprint = tuple(
                entry for entry in known if entry[0] not in removed
            )
            self._fingerprint_discovery = result
            if self._last_discovery is not None:
                self._last_discovery = without_absent(self._last_discovery)
            self._universal_cache = {
                uid: item for uid, item in self._universal_cache.items() if kept(item)
            }
            self._ordinary_cache = {
                uid: item for uid, item in self._ordinary_cache.items() if kept(item)
            }
            if self.audit is not None:
                self.audit.event("usb.unplugged", paths=sorted(removed))
            return result

    @_audited_operation("discover")
    def discover(self, *, stable: bool = True) -> Discovery:
        with self._operation_transaction("discover"):
            fingerprint = self._current_hid_fingerprint()
            # Rendering the initial table does not mutate any radio.  One
            # complete pass is therefore authoritative enough to publish the
            # devices that are already present; the next background pass and
            # every complete-set mutation still use the stable two-scan gate.
            discover = discover_radios_stable if stable else discover_radios
            managed, fixed, warnings = discover(self.api)
            accepted: list[UniversalDongle] = []
            ordinary: list[OrdinaryDongle] = []
            settings_changed = False
            for radio in managed:
                if radio.rx_only_shadow or (
                    radio.unified is not None
                    and radio.unified.role != UNIFIED_ROLE_PRIMARY
                ):
                    continue
                if not self._is_current_universal(radio):
                    watchman_id = int(radio.state.derived_id)
                    serial = radio.device.serial or f"{watchman_id:010X}-STOCK"
                    legacy_role = "STOCK"
                    compatibility_error = ""
                    if radio.unified is not None:
                        legacy_role = "CAT"
                        abi = int(radio.unified.abi_version)
                        required = REQUIRED_UNIFIED_ABI
                        compatibility_error = (
                            "Incompatible firmware version: "
                            f"ABI {abi >> 16}.{(abi >> 8) & 0xFF}.{abi & 0xFF}; "
                            f"{required >> 16}."
                            f"{(required >> 8) & 0xFF}.{required & 0xFF} is required. "
                            "The role is correct; its settings cannot be changed."
                        )
                    ordinary.append(
                        OrdinaryDongle(
                            uid=self._ordinary_uid(
                                f"LEGACY:{radio.physical_uid}",
                                serial,
                                watchman_id,
                            ),
                            serial=serial,
                            product=radio.device.product,
                            watchman_id=watchman_id,
                            channels=tuple(
                                radio.state.radio_channels
                                or channels_from_watchman_id(watchman_id)
                            ),
                            domain=self._safe_domain(radio.device, serial),
                            source="LEGACY",
                            blocks_optimization=True,
                            display_role=legacy_role,
                            compatibility_error=compatibility_error,
                            device=radio.device,
                        )
                    )
                    continue
                assert radio.unified is not None
                if radio.unified.config_quarantined:
                    warnings.append(
                        f"UID={radio.physical_uid}: persistent config is "
                        "quarantined; explicit CAT configuration recovery is required"
                    )
                if self.settings.boards.get(radio.physical_uid) != radio.unified.board:
                    self.settings.boards[radio.physical_uid] = radio.unified.board
                    settings_changed = True
                accepted.append(
                    UniversalDongle(
                        radio=radio,
                        domain=self._safe_domain(radio.device, radio.device.serial),
                    )
                )
            fixed_devices = self._watchman_devices_by_serial() if fixed else {}
            fixed_device_offsets: Counter[tuple[str, str]] = Counter()
            for fixed_index, radio in enumerate(fixed):
                serial = radio.serial or f"{radio.watchman_id:010X}-STOCK"
                device_key = (radio.serial, radio.product)
                device_candidates = fixed_devices.get(device_key, ())
                device_offset = fixed_device_offsets[device_key]
                fixed_device_offsets[device_key] += 1
                fixed_device = (
                    device_candidates[device_offset]
                    if device_offset < len(device_candidates)
                    else None
                )
                ordinary.append(
                    OrdinaryDongle(
                        # Two stock receivers are allowed to expose the same
                        # radio serial/DeviceID.  Keep both Treeview row IDs
                        # distinct instead of collapsing them into one item.
                        uid=self._ordinary_uid(
                            (
                                f"STOCK-PATH:{fixed_device.path.casefold()}"
                                if fixed_device is not None
                                else f"STOCK-INDEX:{fixed_index}"
                            ),
                            serial,
                            radio.watchman_id,
                        ),
                        serial=serial,
                        product=radio.product,
                        watchman_id=radio.watchman_id,
                        channels=tuple(radio.channels),
                        domain=self._safe_domain(fixed_device, serial),
                        source="STOCK",
                        blocks_optimization=True,
                        device=fixed_device,
                    )
                )
            if settings_changed:
                self._save_settings_cache_best_effort(
                    reason="discovery_reconciled_authoritative_firmware",
                )
            accepted.sort(key=lambda item: (item.role, item.uid))
            ordinary.sort(key=lambda item: (item.serial, item.uid))
            ignored = max(
                0,
                len(managed) + len(fixed) - len(accepted) - len(ordinary),
            )
            result = Discovery(
                tuple(accepted),
                ignored,
                tuple(warnings),
                tuple(ordinary),
            )
            self._last_discovery = result
            self._universal_cache = {item.uid: item for item in result.dongles}
            self._ordinary_cache = {item.uid: item for item in result.ordinary}
            # A set that changed under the scan is not a known one: the next
            # check must ask for another scan.
            self._hid_fingerprint = (
                fingerprint
                if fingerprint == self._current_hid_fingerprint()
                else None
            )
            self._fingerprint_discovery = result
            return result

    @staticmethod
    def _universal_monitor_row(
        dongle: UniversalDongle,
        unified: UnifiedControlState,
        *,
        channels: tuple[int, ...],
        rssi_dbm: tuple[int | None, ...],
        sync_runtime_state: str,
        sync_phase_us: int | None,
        error: str = "",
    ) -> MonitorRow:
        return MonitorRow(
            uid=dongle.uid, serial=dongle.device.serial, role="CAT",
            board="RFX2401C" if unified.board == UNIFIED_BOARD_RFX2401C else "BARE",
            channels=channels, rssi_dbm=rssi_dbm,
            sync_configured=bool(unified.persistent_sync),
            sync_runtime_state=sync_runtime_state, sync_phase_us=sync_phase_us,
            usb_domain=dongle.domain, error=error,
        )

    @staticmethod
    def _ordinary_monitor_row(dongle: OrdinaryDongle) -> MonitorRow:
        return MonitorRow(
            uid=dongle.uid,
            serial=dongle.serial,
            role=dongle.display_role,
            board=dongle.source,
            channels=dongle.channels,
            rssi_dbm=(None,) * 7,
            sync_configured=None,
            sync_runtime_state=SYNC_RUNTIME_NOT_APPLICABLE,
            sync_phase_us=None,
            usb_domain=dongle.domain,
            error=dongle.compatibility_error,
            read_only=True,
            tracker_link=TRACKER_LINK_UNKNOWN,
            tracker_identity=TRACKER_IDENTITY_UNKNOWN,
            # A CAT whose firmware ABI is too old for Coordinator writes also
            # predates the hop plan; it is never sent a plan command.
            hop_plan_support=(
                HOP_SUPPORT_UNSUPPORTED
                if dongle.display_role == "CAT"
                else HOP_SUPPORT_NOT_APPLICABLE
            ),
        )

    def startup_rows(self, discovery: Discovery) -> tuple[MonitorRow, ...]:
        """Publish known CAT/STOCK identity without extra HID requests."""
        rows = [
            self._universal_monitor_row(
                dongle, dongle.unified, channels=dongle.channels, rssi_dbm=(None,) * 7,
                sync_runtime_state=SYNC_RUNTIME_ACQUIRING if dongle.unified.persistent_sync else SYNC_RUNTIME_OFF,
                sync_phase_us=dongle.unified.persistent_sync_phase_us if dongle.unified.persistent_sync else None,
            )
            for dongle in discovery.cats
        ]
        rows.extend(self._ordinary_monitor_row(item) for item in discovery.ordinary)
        return tuple(rows)

    def _connected_universal_serials(self) -> tuple[str, ...] | None:
        if not hasattr(self.api, "enumerate_watchman"):
            return None
        try:
            devices = self.api.enumerate_watchman()
        except OSError as error:
            if self.audit is not None:
                self.audit.exception(
                    "hid.enumerate.connected_universal_error",
                    error,
                )
            raise
        return tuple(
            device.serial
            for device in devices
            if device.serial
            and _cat_hid_candidate(device)
        )

    def _discover_complete_set_for_global_operation(
        self,
        *,
        timeout_seconds: float = 5.0,
        include_ordinary: bool = False,
    ) -> Discovery:
        """Reject a transient partial HID set before a complete-set operation.

        This guard is intentionally reserved for frequency optimization and
        all-dongle SYNC transactions.  Local configuration commands must
        never call it: their safety boundary is the selected physical UID.
        """

        started = time.monotonic()
        deadline = started + timeout_seconds
        # DeviceID changes intentionally change the USB serial descriptor.
        # Completeness must therefore be anchored to immutable physical UIDs,
        # never to CAT serials.  The raw HID count still detects a device
        # that enumerates but cannot yet answer the private manager report.
        known_by_uid = {
            item.uid: item.device.serial
            for item in (
                self._last_discovery.dongles if self._last_discovery is not None else ()
            )
        }
        known_ordinary_by_uid = {
            item.uid: item.serial
            for item in (
                self._last_discovery.ordinary
                if self._last_discovery is not None
                else ()
            )
            if item.blocks_optimization
        }
        required_uids = set(known_by_uid)
        required_ordinary_uids = (
            set(known_ordinary_by_uid) if include_ordinary else set()
        )
        observed_uids: set[str] = set()
        observed_ordinary_uids: set[str] = set()
        observed_count = len(required_uids)
        previous: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        consecutive = 0
        latest: Discovery | None = None
        last_enumeration_error = ""
        while time.monotonic() < deadline:
            try:
                expected_serials = self._connected_universal_serials()
            except OSError as error:
                last_enumeration_error = str(error) or error.__class__.__name__
                consecutive = 0
                time.sleep(0.20)
                continue
            expected_count = (
                len(expected_serials)
                if expected_serials is not None
                else observed_count
            )
            observed_count = max(observed_count, expected_count)
            # Four complete scans intentionally protect writes from a partial
            # HID set.  A scan is roughly linear in the number of receivers;
            # with 11 dongles it currently takes about 1.8 seconds, so the old
            # fixed five-second deadline could never finish four passes.  Give
            # large sets a proportional budget without weakening the guard.
            scaled_timeout = 4.0 + 1.0 * observed_count
            deadline = max(deadline, started + scaled_timeout)
            latest = self.discover()
            actual_uids = {item.uid for item in latest.dongles}
            actual_ordinary_uids = (
                {item.uid for item in latest.ordinary if item.blocks_optimization}
                if include_ordinary
                else set()
            )
            observed_uids.update(actual_uids)
            observed_ordinary_uids.update(actual_ordinary_uids)
            # When a synthetic API has no cheap enumerate_watchman(), four
            # stable full discoveries remain a valid fallback.  Production
            # Windows HID additionally checks the raw universal collection
            # count before accepting those scans.
            if expected_serials is None:
                expected_count = len(actual_uids)
                observed_count = max(observed_count, expected_count)
            snapshot = (
                tuple(sorted(actual_uids)),
                tuple(sorted(actual_ordinary_uids)),
            )
            if (
                required_uids | observed_uids <= actual_uids
                and len(actual_uids) >= observed_count
                and expected_count == len(actual_uids)
                and (
                    required_ordinary_uids | observed_ordinary_uids
                    <= actual_ordinary_uids
                )
            ):
                consecutive = consecutive + 1 if snapshot == previous else 1
            else:
                consecutive = 0
            previous = snapshot
            if consecutive >= 4:
                return latest
            time.sleep(0.20)
        actual_uids = (
            {item.uid for item in latest.dongles} if latest is not None else set()
        )
        missing_uids = sorted((required_uids | observed_uids) - actual_uids)
        missing = [known_by_uid.get(uid, f"UID={uid}") for uid in missing_uids]
        actual_ordinary_uids = (
            {
                item.uid
                for item in (latest.ordinary if latest is not None else ())
                if item.blocks_optimization
            }
            if include_ordinary
            else set()
        )
        missing_ordinary_uids = sorted(
            (required_ordinary_uids | observed_ordinary_uids) - actual_ordinary_uids
        )
        missing.extend(
            known_ordinary_by_uid.get(uid, f"STOCK UID={uid}")
            for uid in missing_ordinary_uids
        )
        unidentified_count = max(
            0,
            observed_count - len(actual_uids) - len(missing_uids),
        )
        if unidentified_count:
            missing.append(
                f"{unidentified_count} unidentified receiver"
                + ("s" if unidentified_count != 1 else "")
            )
        if last_enumeration_error and not missing:
            missing.append("USB enumeration unavailable: " + last_enumeration_error)
        raise UsbSetReenumeratingError(missing)

    @staticmethod
    def _serial_identity(serial: str) -> str:
        """Return the stable radio part of ``XXXXXXXXXX-CAT``."""

        return serial.partition("-")[0].upper()

    def _remember_universal(self, dongle: UniversalDongle) -> None:
        self._universal_cache[dongle.uid] = dongle
        if self._last_discovery is None:
            return
        by_uid = {item.uid: item for item in self._last_discovery.dongles}
        by_uid[dongle.uid] = dongle
        self._last_discovery = Discovery(
            tuple(sorted(by_uid.values(), key=lambda item: (item.role, item.uid))),
            self._last_discovery.ignored_count,
            self._last_discovery.warnings,
            self._last_discovery.ordinary,
        )

    def _read_selected_universal(
        self,
        cached: UniversalDongle,
        device: HidDevice,
        expected_uid: str,
    ) -> UniversalDongle | None:
        """Validate one HID collection and refresh its live radio state."""

        manager = read_manager_state(self.api, device)
        if manager.physical_uid != expected_uid:
            return None
        unified = read_unified_control(self.api, device)
        radio = ManagedRadio(
            device=device,
            state=manager,
            candidates=cached.radio.candidates,
            rx_only_shadow=False,
            unified=unified,
        )
        if not self._is_current_universal(radio):
            raise RuntimeError(
                f"UID={expected_uid}: selected dongle has an incompatible firmware ABI"
            )
        live = UniversalDongle(
            radio=radio,
            domain=self._safe_domain(device, device.serial),
        )
        self._remember_universal(live)
        return live

    def _cached_universal(self, uid: str) -> UniversalDongle:
        cached = self._universal_cache.get(uid)
        if cached is not None:
            return cached
        # A row cannot be selected before monitor discovery has populated this
        # cache.  Refuse a stale/unknown request instead of silently turning a
        # local command into a complete USB scan.
        raise ValueError(
            "selected universal dongle is absent from the latest monitor snapshot"
        )

    def _find_universal_by_uid(
        self,
        uid: str,
        *,
        timeout_seconds: float = 10.0,
    ) -> UniversalDongle:
        """Resolve one physical UID without rediscovering every receiver.

        The cached HID path is tried directly.  Enumeration is used only when
        that path is temporarily unavailable after a firmware reset, and
        candidates sharing its path/serial identity are checked before any
        last-resort fallback.  Thus the normal path performs feature reads on
        exactly one dongle and does not grow with the size of the USB set.
        """

        uid = uid.upper()
        cached = self._cached_universal(uid)
        deadline = time.monotonic() + timeout_seconds
        first = True
        while first or time.monotonic() < deadline:
            first = False
            try:
                live = self._read_selected_universal(cached, cached.device, uid)
                if live is not None:
                    return live
            except (OSError, RuntimeError, ValueError) as error:
                if self.audit is not None:
                    self.audit.exception(
                        "dongle.resolve.cached_path_error",
                        error,
                        uid=uid,
                        serial=cached.device.serial,
                        path=cached.device.path,
                    )

            enumerate_watchman = getattr(self.api, "enumerate_watchman", None)
            if callable(enumerate_watchman):
                try:
                    devices = [
                        device
                        for device in enumerate_watchman()
                        if _cat_hid_candidate(device)
                    ]
                except OSError as error:
                    if self.audit is not None:
                        self.audit.exception(
                            "dongle.resolve.enumerate_error",
                            error,
                            uid=uid,
                        )
                    devices = []
                identity = self._serial_identity(cached.device.serial)
                devices.sort(
                    key=lambda device: (
                        0
                        if device.path == cached.device.path
                        else 1
                        if device.serial == cached.device.serial
                        else 2
                        if self._serial_identity(device.serial) == identity
                        else 3,
                        device.index,
                    )
                )
                # Normally the exact HID path is first and succeeds.  Reading
                # further candidates happens only after a genuine stale-path
                # or duplicate-identity anomaly.
                for device in devices:
                    try:
                        live = self._read_selected_universal(cached, device, uid)
                    except (OSError, RuntimeError, ValueError) as error:
                        if self.audit is not None:
                            self.audit.exception(
                                "dongle.resolve.candidate_error",
                                error,
                                uid=uid,
                                candidate_serial=device.serial,
                                candidate_path=device.path,
                            )
                        continue
                    if live is not None:
                        return live
            if time.monotonic() < deadline:
                time.sleep(0.10)
        raise RuntimeError(f"UID={uid}: dongle did not re-enumerate")

    @staticmethod
    def _read_sync_retry(
        api: WindowsHid,
        device: HidDevice,
        attempts: int = 3,
    ) -> UsbSofSyncState:
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                return read_usb_sof_sync(api, device)
            except (OSError, ValueError) as error:
                last = error
                if attempt + 1 < attempts:
                    time.sleep(0.025)
        assert last is not None
        raise last

    @staticmethod
    def _disable_sync_retry(
        api: WindowsHid,
        dongle: UniversalDongle,
        attempts: int = 3,
    ) -> None:
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                disable_usb_sof_sync(api, dongle.device)
                return
            except (OSError, ValueError) as error:
                last = error
                if attempt + 1 < attempts:
                    time.sleep(0.025 * (attempt + 1))
        assert last is not None
        raise RuntimeError(
            f"{dongle.device.serial} (UID={dongle.uid}): "
            f"disable SOF sync failed after {attempts} attempts: {last}"
        ) from last

    @staticmethod
    def _sync_runtime_state(state: UsbSofSyncState) -> str:
        if state.fault or state.fallback:
            return SYNC_RUNTIME_FAULT
        if (
            state.requested_mode in (2, 3)
            and state.effective_mode == state.requested_mode
        ):
            return (
                SYNC_RUNTIME_LOCKED
                if state.locked and state.ppi_owned
                else SYNC_RUNTIME_ACQUIRING
            )
        if state.requested_mode == 1:
            return SYNC_RUNTIME_MEASURING
        return SYNC_RUNTIME_OFF

    @classmethod
    def _monitor_sync_fields(
        cls,
        state: UsbSofSyncState | None,
        unified: object,
    ) -> tuple[str, int | None]:
        """Return stable presentation fields for one passive monitor sample.

        A failed runtime sync read is not evidence that persistent SOF sync
        was disabled.  The unified control block is read first (and discovery
        retains its last verified copy), so use its persistent configuration
        as the conservative presentation fallback.  The original read error
        remains in ``MonitorRow.error`` for diagnostics.
        """

        if state is not None:
            return (
                cls._sync_runtime_state(state),
                (
                    state.expected_phase_us
                    if state.requested_mode in (2, 3)
                    else None
                ),
            )
        if bool(getattr(unified, "persistent_sync", False)):
            phase = int(getattr(unified, "persistent_sync_phase_us", 0))
            return (
                SYNC_RUNTIME_ACQUIRING,
                phase if phase in (0, 750) else None,
            )
        return SYNC_RUNTIME_OFF, None

    def _hop_fields(
        self,
        dongle: UniversalDongle,
        unified: object,
        sync: UsbSofSyncState | None,
        sync_runtime_state: str,
        *,
        fresh: bool = False,
    ) -> dict[str, object]:
        """Read the hop-plan telemetry of one CAT as ``MonitorRow`` fields.

        ``fresh`` forces the stored-plan readback: a planning operation must
        never act on a cached record.  Any HID or protocol error propagates;
        the passive monitor wraps this call, operations report the failure.
        """

        uid = dongle.uid
        boot = int(getattr(unified, "boot_cookie", 0))

        capability = self._hop_capability.get(uid)
        if capability is None or capability[0] != boot:
            version, capability_bits = parse_hop_capability(
                self.api.feature_transaction(dongle.device, HOP_CAPABILITY_COMMAND)
            )
            capability = (
                boot,
                HOP_SUPPORT_SUPPORTED
                if hop_plan_supported(version, capability_bits)
                else HOP_SUPPORT_UNSUPPORTED,
                format_firmware_version(version),
            )
            self._hop_capability[uid] = capability
        _capability_boot, support, firmware_version = capability

        anchor: int | None = None
        stable = False
        if (
            sync is not None
            and sync_runtime_state == SYNC_RUNTIME_LOCKED
            and bool(getattr(sync, "hop_anchor_trusted", False))
        ):
            anchor = int(sync.hop_anchor)
            latches = int(getattr(sync, "hop_anchor_latches", 0))
            seen = self._hop_anchor_seen.get(uid)
            if seen is not None and seen[:2] == (boot, anchor):
                # The 8-bit latch counter advances every 2048 ms; any other
                # value proves a second, independent frame-1 latch.
                stable = seen[3] or latches != seen[2]
                self._hop_anchor_seen[uid] = (boot, anchor, seen[2], stable)
            else:
                self._hop_anchor_seen[uid] = (boot, anchor, latches, False)
        else:
            self._hop_anchor_seen.pop(uid, None)

        stored: int | None = None
        corrections: int | None = None
        if (
            support == HOP_SUPPORT_SUPPORTED
            and sync is not None
            and not bool(getattr(sync, "hop_anchor_supported", False))
        ):
            # The capability bit promises a plan the sync report cannot verify.
            support = HOP_SUPPORT_UNSUPPORTED
        if support == HOP_SUPPORT_SUPPORTED:
            readback = self._hop_readback.get(uid)
            if (
                fresh
                or readback is None
                or readback[0] != boot
                or readback[3] <= 0
                # While the anchor is off the stored plan the corrections
                # counter tells "about to be corrected" from "missed".
                or (
                    readback[1] is not None
                    and anchor is not None
                    and anchor != readback[1]
                )
            ):
                counters = read_hop_counters(self.api, dongle.device)
                if counters.hop_plan_reported:
                    readback = (
                        boot,
                        stored_anchor_from_code(int(counters.hop_plan_code)),
                        int(counters.hop_plan_corrections),
                        HOP_PLAN_READBACK_PASSES,
                    )
                else:
                    readback = None
            else:
                readback = (readback[0], readback[1], readback[2], readback[3] - 1)
            if readback is None:
                self._hop_readback.pop(uid, None)
                support = HOP_SUPPORT_UNSUPPORTED
            else:
                self._hop_readback[uid] = readback
                stored, corrections = readback[1], readback[2]
        return {
            "hop_plan_support": support,
            "firmware_version": firmware_version,
            "hop_anchor": anchor,
            "hop_anchor_stable": stable,
            "hop_plan_anchor": stored,
            "hop_plan_corrections": corrections,
        }

    def _monitor_hop_fields(
        self,
        dongle: UniversalDongle,
        unified: object,
        sync: UsbSofSyncState | None,
        sync_runtime_state: str,
    ) -> dict[str, object]:
        """Hop telemetry for one passive monitor row; never fails the row."""

        try:
            fields = self._hop_fields(dongle, unified, sync, sync_runtime_state)
        except Exception as error:
            # Informational, like tracker naming: a failed capability or
            # readback read must not turn a healthy radio row into a monitor
            # failure.  UNKNOWN keeps this CAT out of planning until a later
            # pass succeeds.
            signature = f"{type(error).__name__}: {error}"
            if (
                self.audit is not None
                and self._hop_monitor_errors.get(dongle.uid) != signature
            ):
                self.audit.exception(
                    "hop_plan.monitor_read_error",
                    error,
                    uid=dongle.uid,
                    serial=dongle.device.serial,
                )
            self._hop_monitor_errors[dongle.uid] = signature
            return {"hop_plan_support": HOP_SUPPORT_UNKNOWN}
        self._hop_monitor_errors.pop(dongle.uid, None)
        return fields

    @contextmanager
    def _operation_transaction(
        self,
        name: str,
        *,
        timeout_seconds: float | None = None,
    ):
        """Acquire the re-entrant mutation gate with a hard deadline."""

        timeout = max(
            0.01,
            float(
                self.operation_gate_timeout_seconds
                if timeout_seconds is None
                else timeout_seconds
            ),
        )
        started = time.perf_counter()
        if not self.operation_lock.acquire(timeout=timeout):
            waited_ms = round((time.perf_counter() - started) * 1000.0, 3)
            if self.audit is not None:
                self.audit.event(
                    "core.operation_gate.timeout",
                    level="ERROR",
                    operation=name,
                    timeout_seconds=timeout,
                    waited_ms=waited_ms,
                )
            raise TimeoutError(
                f"{name}: another Coordinator operation did not release its "
                f"gate within {timeout:g}s"
            )
        try:
            yield
        finally:
            self.operation_lock.release()

    @contextmanager
    def _monitor_transaction(self):
        """Bounded monitor access to the same serialized CAT operation gate."""
        deadline = time.perf_counter() + max(0.01, float(self.monitor_gate_timeout_seconds))
        acquired = False
        while not self.shutdown_requested.is_set():
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            if self.operation_lock.acquire(timeout=min(GATE_POLL_SECONDS, remaining)):
                acquired = True
                break
        else:
            raise RuntimeError("Coordinator is shutting down")
        if not acquired:
            if self.audit is not None:
                self.audit.event("core.monitor_gate.timeout", level="WARNING",
                                 timeout_seconds=self.monitor_gate_timeout_seconds)
            raise MonitorGateBusyError("radio monitor could not enter its bounded HID window; the previous operation is still busy")
        try:
            yield
        finally:
            self.operation_lock.release()

    @_audited_operation("monitor")
    def monitor(self, discovery: Discovery | None = None) -> tuple[MonitorRow, ...]:
        with self._monitor_transaction():
            discovery = discovery or self.discover()
            present_uids = {item.uid for item in discovery.dongles}
            present_primary_uids = {
                item.uid.upper()
                for item in discovery.dongles
                if item.role == UNIFIED_ROLE_PRIMARY
            }
            present_receiver_uids = present_primary_uids | {
                item.uid.upper()
                for item in discovery.ordinary
                if item.device is not None
            }
            with self.tracker_hid_link_lock:
                for stale_uid in tuple(self.tracker_hid_link):
                    if stale_uid not in present_receiver_uids:
                        self.tracker_hid_link.pop(stale_uid, None)
                hid_link = dict(self.tracker_hid_link)
            for stale_uid in tuple(self.rssi_epochs):
                if stale_uid not in present_uids:
                    self.rssi_epochs.pop(stale_uid, None)
                    self.rssi_last.pop(stale_uid, None)
            for stale_uid in tuple(self.tracker_last_valid):
                if stale_uid not in present_primary_uids:
                    self.tracker_last_valid.pop(stale_uid, None)
            for hop_cache in (
                self._hop_capability,
                self._hop_readback,
                self._hop_anchor_seen,
                self._hop_monitor_errors,
            ):
                for stale_uid in tuple(hop_cache):
                    if stale_uid not in present_uids:
                        hop_cache.pop(stale_uid, None)
            rows: list[MonitorRow] = []
            for dongle in discovery.dongles:
                errors: list[str] = []
                rssi: tuple[int | None, ...] = (None,) * 7
                rssi_resolved = False
                rssi_now = time.monotonic()
                sync: UsbSofSyncState | None = None
                unified = dongle.unified
                try:
                    unified = read_unified_control(self.api, dongle.device)
                except (OSError, ValueError, RuntimeError) as caught:
                    # Discovery retains the last verified control block.  A
                    # transient refresh failure must not suppress independent
                    # SYNC and RSSI reads in this monitor pass.
                    errors.append(str(caught))
                if unified.role != UNIFIED_ROLE_PRIMARY:
                    continue
                if unified.config_quarantined:
                    errors.append("persistent CAT configuration requires explicit recovery")
                try:
                    sync = self._read_sync_retry(self.api, dongle.device)
                except (OSError, ValueError, RuntimeError) as caught:
                    errors.append(str(caught))
                if unified.role == UNIFIED_ROLE_PRIMARY:
                    try:
                        rssi_state: PrimaryRssiState = read_primary_rssi(
                            self.api,
                            dongle.device,
                        )
                        rssi, _valid_delta, _same_epoch = (
                            self._record_primary_rssi_sample(
                                dongle.uid,
                                dongle.device,
                                unified,
                                rssi_state,
                                rssi_now,
                            )
                        )
                        if hid_link.get(dongle.uid.upper()) is False:
                            rssi = (None,) * 7
                            self.rssi_last.pop(dongle.uid, None)
                            self.tracker_last_valid.pop(dongle.uid, None)
                        rssi_resolved = True
                    except (OSError, ValueError, RuntimeError) as caught:
                        errors.append(str(caught))
                if unified.role == UNIFIED_ROLE_PRIMARY and not rssi_resolved:
                    rssi = self._held_rssi_samples(dongle.uid, rssi_now)
                sync_runtime_state, sync_phase_us = (
                    self._monitor_sync_fields(sync, unified)
                )
                display_channels = dongle.channels
                row = self._universal_monitor_row(
                    dongle,
                    unified,
                    channels=display_channels,
                    rssi_dbm=rssi,
                    sync_runtime_state=sync_runtime_state,
                    sync_phase_us=sync_phase_us,
                    error="; ".join(dict.fromkeys(errors)),
                )
                if unified.role == UNIFIED_ROLE_PRIMARY:
                    row = replace(
                        row,
                        **self._monitor_hop_fields(
                            dongle,
                            unified,
                            sync,
                            sync_runtime_state,
                        ),
                    )
                rows.append(row)
            for dongle in discovery.ordinary:
                rows.append(self._ordinary_monitor_row(dongle))
            # Reuse the final radio sample timestamp.  Besides avoiding an
            # unnecessary clock read, this measures every hold against a time
            # that belongs to the same completed monitor pass.
            live_now = rssi_now if discovery.dongles else time.monotonic()
            live_receivers = {
                dongle.uid.upper(): (
                    dongle.uid,
                    dongle.device,
                    dongle.device.serial,
                )
                for dongle in discovery.cats
                if (
                    hid_link.get(dongle.uid.upper()) is True
                    or (
                        dongle.uid.upper() not in hid_link
                        and (last_valid := self.tracker_last_valid.get(dongle.uid))
                        is not None
                        and live_now - last_valid <= TRACKER_LIVE_HOLD_SECONDS
                    )
                )
            }
            # LiveTrackerResolver uses HID only: it samples a separate shared
            # read-only queue and performs at most one standard config read for
            # a newly seen active relationship.  Identity is discarded as soon
            # as the passive input stream goes quiet.
            visible_receivers = {
                dongle.uid.upper(): (
                    dongle.uid,
                    dongle.device,
                    dongle.serial,
                )
                for dongle in discovery.ordinary
                if dongle.device is not None
                and dongle.uid.upper() not in hid_link
            }
            # The same already-open IMU observer also covers STOCK receivers.
            # Feed proven live STOCK streams directly to the identity resolver;
            # its slower four-Hz observer remains the fallback only while no
            # authoritative HID-link state is available.  Excluding known
            # true/false receivers above prevents two reader threads from
            # flushing and sampling the same STOCK collection.
            live_receivers.update(
                {
                    dongle.uid.upper(): (
                        dongle.uid,
                        dongle.device,
                        dongle.serial,
                    )
                    for dongle in discovery.ordinary
                    if dongle.device is not None
                    and hid_link.get(dongle.uid.upper()) is True
                }
            )
            tracker_by_receiver = self.tracker_resolver.snapshot(
                live_receivers,
                visible_receivers,
            )
            tracker_identity_errors: dict[str, str] = {}
            diagnostics = getattr(self.tracker_resolver, "diagnostics", None)
            if callable(diagnostics):
                try:
                    tracker_identity_errors = dict(diagnostics())
                except Exception as error:
                    # Identity diagnostics are informational and must not
                    # turn a healthy radio row into a monitor failure.
                    if self.audit is not None:
                        self.audit.exception(
                            "tracker.identity_diagnostics.error",
                            error,
                            trace=traceback.format_exc(),
                        )
                    tracker_identity_errors = {}
            resolved_rows: list[MonitorRow] = []
            for row in rows:
                uid = row.uid.upper()
                tracker = (
                    tracker_by_receiver.get(uid, "")
                    if hid_link.get(uid) is not False
                    else ""
                )
                connected = (
                    hid_link[uid]
                    if uid in hid_link
                    else uid in live_receivers or uid in tracker_by_receiver
                )
                identity_error = tracker_identity_errors.get(uid, "")
                if connected:
                    identity = (
                        TRACKER_IDENTITY_KNOWN
                        if tracker
                        else TRACKER_IDENTITY_FAILED
                        if identity_error
                        else TRACKER_IDENTITY_PENDING
                    )
                else:
                    identity = TRACKER_IDENTITY_NONE
                resolved_rows.append(
                    replace(
                        row,
                        tracker_serial=tracker,
                        tracker_identity_error=identity_error,
                        tracker_link=(
                            TRACKER_LINK_CONNECTED
                            if connected
                            else TRACKER_LINK_DISCONNECTED
                        ),
                        tracker_identity=identity,
                    )
                )
            return tuple(resolved_rows)


    def request_shutdown(self) -> None:
        """Signal every background facility without waiting for its thread."""

        self.shutdown_requested.set()
        resolver = self.tracker_resolver
        request_resolver_close = getattr(resolver, "request_close", None)
        if callable(request_resolver_close):
            request_resolver_close()

    def set_tracker_identity_callback(
        self,
        callback: Callable[[str, str, int], None] | None,
    ) -> None:
        setter = getattr(self.tracker_resolver, "set_identity_callback", None)
        if callable(setter):
            setter(callback)

    def observe_live_tracker(
        self,
        uid: str,
        device: HidDevice,
        receiver: str,
    ) -> str:
        """Start one receiver's LHR lookup without a full monitor pass.

        The passive HID observer already proved that this exact receiver has
        begun delivering tracker input.  Feed that one relationship directly
        to ``LiveTrackerResolver`` so its background config read can start now;
        no discovery, RADIO diagnostic read or USB-topology scan runs on this
        calling thread.
        """

        uid = uid.strip().upper()
        receiver = receiver.strip().upper()
        if not uid:
            return ""
        observe = getattr(
            self.tracker_resolver,
            "observe_live_receiver",
            None,
        )
        if not callable(observe):
            return ""
        return str(observe(uid, uid, device, receiver) or "")

    def set_tracker_hid_link_state(
        self,
        uid: str,
        connected: bool | None,
    ) -> bool:
        """Apply a passive input-stream transition without touching RADIO.

        ``None`` means that the observer handle is unavailable, so normal C3
        packet-counter liveness becomes authoritative again.
        """

        uid = uid.strip().upper()
        if not uid:
            return False
        with self.tracker_hid_link_lock:
            previous = self.tracker_hid_link.get(uid)
            existed = uid in self.tracker_hid_link
            if connected is None:
                if not existed:
                    return False
                self.tracker_hid_link.pop(uid, None)
            else:
                connected = bool(connected)
                if existed and previous is connected:
                    return False
                self.tracker_hid_link[uid] = connected
        if connected is False:
            # Do not let a proven silent stream retain the previous LHR-ID.
            # C3 is deliberately not rebaselined: it remains a usable fallback
            # if this observer later reports itself unavailable.
            self.rssi_last.pop(uid, None)
            self._forget_tracker_identity(uid)
        if self.audit is not None:
            self.audit.event(
                "tracker.hid_link.applied",
                uid=uid,
                connected=connected,
                fallback_to_c3=connected is None,
            )
        return True

    def tracker_identity_event_is_current(
        self,
        uid: str,
        tracker: str,
        generation: int,
    ) -> bool:
        validator = getattr(
            self.tracker_resolver,
            "identity_event_is_current",
            None,
        )
        return bool(callable(validator) and validator(uid, tracker, generation))

    @_audited_operation("poll_pairing_link")
    def poll_pairing_link(self, uid: str) -> PairingLinkProbeResult:
        """Probe only the selected CAT for new CRC-valid uplink packets.

        This is intentionally not a miniature full monitor: it performs no
        HID enumeration, no USB-topology lookup, no SYNC read and no relay
        status query.  During an active pairing window it reads only the CAT's
        unified epoch and cumulative RSSI/counter report, sharing the exact
        same epoch state and locks as the one-second monitor.
        """

        uid = uid.strip().upper()
        device: HidDevice | None = None
        receiver = ""
        valid_delta = 0
        same_epoch = False
        pairing_diag: PairingDiagnosticState | None = None
        pairing_diag_error = ""
        with self._monitor_transaction():
            dongle = self._cached_universal(uid)
            if dongle.role != UNIFIED_ROLE_PRIMARY:
                return PairingLinkProbeResult(False, None)
            device = dongle.device
            receiver = device.serial
            for attempt in range(2):
                try:
                    unified = read_unified_control(self.api, device)
                    if unified.role != UNIFIED_ROLE_PRIMARY:
                        return PairingLinkProbeResult(False, None)
                    rssi_state = read_primary_rssi(self.api, device)
                    break
                except ValueError as error:
                    if (
                        attempt != 0
                        or "invalid Watchman diagnostic response" not in str(error)
                    ):
                        raise
                    # A SET_FEATURE state transition can leave one stale
                    # private GET response in Windows' feature-report path.
                    # Pairing itself is unaffected; retry once inside the same
                    # selected-CAT transaction so the GUI does not turn a
                    # recoverable 200-ms sample into a false operation error.
                    if self.audit is not None:
                        self.audit.event(
                            "pairing.fast_link_probe.retry",
                            level="WARNING",
                            uid=uid,
                            receiver=receiver,
                            error=str(error),
                        )
            diag_identity = (
                device.path,
                int(unified.boot_cookie),
            )
            now = time.monotonic()
            cached_diag = self._pairing_diag_retry_after.get(uid)
            should_probe_diag = not (
                cached_diag is not None
                and cached_diag[0] == diag_identity[0]
                and cached_diag[1] == diag_identity[1]
                and now < cached_diag[2]
            )
            if should_probe_diag:
                for attempt in range(2):
                    try:
                        pairing_diag = read_pairing_diagnostic(
                            self.api,
                            device,
                        )
                    except (OSError, RuntimeError, ValueError) as error:
                        pairing_diag_error = str(error)
                        if (
                            attempt == 0
                            and isinstance(error, ValueError)
                            and "invalid Watchman diagnostic response"
                            in pairing_diag_error
                        ):
                            if self.audit is not None:
                                self.audit.event(
                                    "pairing.radio_state_probe.retry",
                                    level="WARNING",
                                    uid=uid,
                                    receiver=receiver,
                                    error=pairing_diag_error,
                                )
                            continue
                        self._pairing_diag_retry_after[uid] = (
                            diag_identity[0],
                            diag_identity[1],
                            now + 0.75,
                            pairing_diag_error,
                        )
                        break
                    else:
                        pairing_diag_error = ""
                        self._pairing_diag_retry_after.pop(uid, None)
                        break
            elif cached_diag is not None:
                pairing_diag_error = cached_diag[3]
            _rssi, valid_delta, same_epoch = self._record_primary_rssi_sample(
                uid,
                device,
                unified,
                rssi_state,
                time.monotonic(),
            )

        connected = bool(same_epoch and valid_delta > 0)
        if connected and device is not None:
            self.observe_live_tracker(uid, device, receiver)
        if self.audit is not None:
            self.audit.event(
                "pairing.fast_link_probe.sample",
                uid=uid,
                receiver=receiver,
                same_epoch=same_epoch,
                valid_delta=valid_delta,
                connected=connected,
                pairing_diag=pairing_diag,
                pairing_diag_error=pairing_diag_error,
            )
        return PairingLinkProbeResult(
            connected=connected,
            diagnostic=pairing_diag,
            diagnostic_error=pairing_diag_error,
        )


    @staticmethod
    def _require_sync_lock(state: UsbSofSyncState, serial: str) -> None:
        requested = int(state.requested_mode)
        if (
            requested not in (2, 3)
            or state.effective_mode != requested
            or not state.locked
            or not state.ppi_owned
            or state.fault
            or state.fallback
        ):
            raise RuntimeError(f"{serial}: USB SOF SYNC readback is not LOCK")


    def _forget_tracker_identity(
        self,
        uid: str,
        *,
        rebaseline_radio: bool = False,
    ) -> None:
        uid = uid.upper()
        # The monitor deliberately holds one positive packet interval for a
        # few seconds.  That is useful for display, but it must not survive a
        # Pair/Unpair command or the old relationship can look like proof of
        # a newly completed pairing.
        self.tracker_last_valid.pop(uid, None)
        if rebaseline_radio:
            # ``total_valid_packets`` is cumulative.  A monitor interval that
            # straddles Unpair contains packets from the old relationship;
            # comparing it with the pre-command baseline falsely looks like a
            # new tracker and makes the UI show "Connecting..." after a
            # successful wipe.  Remove the whole epoch so the first
            # post-command report is a baseline only.  Pairing-start
            # deliberately keeps its baseline so a genuinely new packet is
            # detected immediately.
            self.rssi_epochs.pop(uid, None)
            self.rssi_last.pop(uid, None)
        forget = getattr(self.tracker_resolver, "forget", None)
        if callable(forget):
            forget(uid)

    def _find_ordinary_pairing_receiver(self, uid: str) -> OrdinaryDongle:
        """Resolve exactly one selected STOCK/legacy-primary HID collection.

        No private manager report is required.  The cached path is preferred;
        after a USB replug a serial/product fallback is accepted only when it
        is unique.  Duplicate stock serials therefore fail closed instead of
        applying Pair/Unpair to an arbitrary receiver.
        """

        cached = self._ordinary_cache.get(uid)
        if cached is None and self._last_discovery is not None:
            cached = next(
                (item for item in self._last_discovery.ordinary if item.uid == uid),
                None,
            )
        if cached is None:
            raise ValueError(
                "selected read-only dongle is absent from the latest monitor snapshot"
            )
        if cached.device is None:
            raise RuntimeError(
                f"{cached.serial}: exact HID collection is unavailable; refresh USB"
            )

        enumerate_watchman = getattr(self.api, "enumerate_watchman", None)
        if not callable(enumerate_watchman):
            return cached
        try:
            devices = tuple(enumerate_watchman())
        except (OSError, RuntimeError, ValueError) as error:
            # The subsequent HID transaction still validates/open the exact
            # cached path and will return the authoritative transport error.
            if self.audit is not None:
                self.audit.exception(
                    "pairing.receiver_reenumeration_error",
                    error,
                    uid=uid,
                    serial=cached.serial,
                    path=cached.device.path,
                )
            return cached
        exact = next(
            (item for item in devices if item.path == cached.device.path),
            None,
        )
        if exact is None:
            candidates = tuple(
                item
                for item in devices
                if item.serial == cached.serial and item.product == cached.product
            )
            if len(candidates) != 1:
                raise RuntimeError(
                    f"{cached.serial}: HID path changed and the receiver "
                    "cannot be selected unambiguously"
                )
            exact = candidates[0]
        if not is_supported_coordinator_receiver(exact):
            raise RuntimeError(
                "selected receiver no longer has a supported CAT/STOCK personality"
            )
        live = replace(
            cached,
            device=exact,
            domain=self._safe_domain(exact, cached.serial),
        )
        self._ordinary_cache[uid] = live
        return live

    def _find_pairing_receiver(
        self,
        uid: str,
    ) -> tuple[HidDevice, str, bool]:
        """Return device, serial and whether it is a managed CAT."""

        if uid in self._universal_cache or re.fullmatch(r"[0-9A-F]{16}", uid):
            dongle = self._find_universal_by_uid(uid, timeout_seconds=1.0)
            if dongle.role != UNIFIED_ROLE_PRIMARY:
                raise ValueError("pairing is blocked on an unsupported receiver role")
            return dongle.device, dongle.device.serial, True
        ordinary = self._find_ordinary_pairing_receiver(uid)
        assert ordinary.device is not None
        return ordinary.device, ordinary.serial, False

    def _wait_pairing_radio_request(
        self,
        device: HidDevice,
        *,
        enabled: bool,
        timeout_seconds: float = 0.25,
    ) -> bool:
        """Wait briefly for stock 0xAD processing without delaying the GUI.

        SET_FEATURE acknowledges receipt before the stock Watchman main loop
        has necessarily applied the request.  A back-to-back OFF/ON can thus
        overwrite OFF before the radio task sees it.  C4 is read-only and lets
        the background operation prove that the intermediate state occurred.
        """

        deadline = time.monotonic() + max(0.01, timeout_seconds)
        while True:
            try:
                state = read_pairing_diagnostic(self.api, device)
            except (OSError, RuntimeError, ValueError):
                state = None
            if state is not None:
                # ``pairing_requested`` is only the host-side request latch.
                # Stock may keep it asserted after the real discovery pipe has
                # already expired.  Conversely, immediately after OFF the
                # latch can clear before the radio task has actually torn its
                # pipe down.  Verify both halves of the transition so OFF/ON
                # cannot collapse into one stock command.
                requested = bool(state.pairing_requested)
                radio_window = state.pairing_radio_window_active
                transitioned = bool(
                    (requested and radio_window)
                    if enabled
                    else (not requested and not radio_window)
                )
                if transitioned:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    @_audited_operation("rearm_pairing")
    def rearm_pairing(
        self,
        uid: str,
        *,
        timeout_ms: int,
    ) -> PairingRearmResult:
        """Restart an ended stock pairing loop inside the original deadline.

        This never rediscovers every receiver: the caller already owns
        an active pairing session on this
        one CAT.  OFF is read-back verified before ON so the two stock requests
        cannot collapse into one pending command.
        """

        uid = uid.strip().upper()
        if not 1 <= timeout_ms <= 0xFFFF:
            raise ValueError("pairing rearm timeout must be in range 1..65535 ms")
        with self._operation_transaction("rearm_pairing"):
            device, serial, managed_cat = self._find_pairing_receiver(uid)
            if not managed_cat:
                raise ValueError("automatic pairing rearm requires a managed CAT")
            set_valve_pairing(self.api, device, False)
            disabled_verified = self._wait_pairing_radio_request(
                device,
                enabled=False,
            )
            # Always restore ON even if diagnostic readback was temporarily
            # unavailable.  Leaving a user-requested session OFF is worse than
            # recording that its intermediate verification was inconclusive.
            set_valve_pairing(
                self.api,
                device,
                True,
                timeout_ms=timeout_ms,
            )
            enabled_verified = self._wait_pairing_radio_request(
                device,
                enabled=True,
            )
            return PairingRearmResult(
                receiver_uid=uid,
                receiver_serial=serial,
                timeout_ms=timeout_ms,
                disabled_verified=disabled_verified,
                enabled_verified=enabled_verified,
            )

    @_audited_operation("start_pairing")
    def start_pairing(
        self,
        uid: str,
        *,
        timeout_ms: int = 10_000,
        cancel_event: threading.Event | None = None,
    ) -> PairingStartResult | None:
        """Start stock Valve pairing on one explicitly selected receiver."""

        uid = uid.upper()
        with self._operation_transaction("start_pairing"):
            if cancel_event is not None and cancel_event.is_set():
                return None
            device, serial, managed_cat = self._find_pairing_receiver(uid)
            if cancel_event is not None and cancel_event.is_set():
                return None
            initial_radio_verified: bool | None = None
            startup_rearm_attempted = False
            startup_rearm_disabled_verified = False
            startup_rearm_enabled_verified = False
            link_detected_during_start = False
            if cancel_event is not None and cancel_event.is_set():
                return None
            # Invalidate the old relationship before the first ON.  A
            # tracker can complete pairing while C4 verification is still
            # running; forgetting afterwards would erase that genuinely
            # new identity event.
            self._forget_tracker_identity(uid)
            set_valve_pairing(
                self.api,
                device,
                True,
                timeout_ms=timeout_ms,
            )
            if managed_cat:
                initial_radio_verified = self._wait_pairing_radio_request(
                    device,
                    enabled=True,
                )
            if cancel_event is not None and cancel_event.is_set():
                # Cancellation raced with the short SET_FEATURE call.
                # Undo it so the receiver cannot keep searching invisibly.
                set_valve_pairing(self.api, device, False)
                if managed_cat:
                    self._wait_pairing_radio_request(
                        device,
                        enabled=False,
                    )
                return None
            if managed_cat and not initial_radio_verified:
                # A newly paired tracker may close the discovery pipe
                # before the first C4 read.  Check for a real uplink before
                # touching the radio again, otherwise an eager rearm could
                # disrupt a pairing that already succeeded.
                try:
                    link_detected_during_start = bool(self.poll_pairing_link(uid))
                except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                    if self.audit is not None:
                        self.audit.event(
                            "pairing.startup_link_probe.unavailable",
                            level="WARNING",
                            uid=uid,
                            receiver=serial,
                            error=str(error),
                        )
                if not link_detected_during_start:
                    # SET_FEATURE acceptance proves only that 0xAD reached
                    # the firmware.  Hardware logs showed that stock can
                    # leave the request latch set while never opening its
                    # discovery pipe.  Repair that state immediately,
                    # rather than waiting several seconds for the GUI's
                    # round-robin watchdog.
                    startup_rearm_attempted = True
                    set_valve_pairing(self.api, device, False)
                    startup_rearm_disabled_verified = (
                        self._wait_pairing_radio_request(
                            device,
                            enabled=False,
                        )
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    set_valve_pairing(
                        self.api,
                        device,
                        True,
                        timeout_ms=timeout_ms,
                    )
                    startup_rearm_enabled_verified = (
                        self._wait_pairing_radio_request(
                            device,
                            enabled=True,
                        )
                    )
            if cancel_event is not None and cancel_event.is_set():
                set_valve_pairing(self.api, device, False)
                if managed_cat:
                    self._wait_pairing_radio_request(
                        device,
                        enabled=False,
                    )
                return None
            if self.audit is not None:
                self.audit.event(
                    "pairing.startup_radio_verified",
                    uid=uid,
                    receiver=serial,
                    managed_cat=managed_cat,
                    initial_radio_verified=initial_radio_verified,
                    startup_rearm_attempted=startup_rearm_attempted,
                    startup_rearm_disabled_verified=(startup_rearm_disabled_verified),
                    startup_rearm_enabled_verified=(startup_rearm_enabled_verified),
                    link_detected_during_start=link_detected_during_start,
                )
            return PairingStartResult(
                receiver_uid=uid,
                receiver_serial=serial,
                timeout_ms=timeout_ms,
                initial_radio_verified=initial_radio_verified,
                startup_rearm_attempted=startup_rearm_attempted,
                startup_rearm_disabled_verified=(startup_rearm_disabled_verified),
                startup_rearm_enabled_verified=startup_rearm_enabled_verified,
                link_detected_during_start=link_detected_during_start,
            )

    @_audited_operation("stop_pairing")
    def stop_pairing(self, uid: str) -> None:
        """Stop the selected receiver's search, without changing its link or SYNC."""
        uid = uid.upper()
        with self._operation_transaction("stop_pairing"):
            device, _serial, _managed_cat = self._find_pairing_receiver(uid)
            set_valve_pairing(self.api, device, False)

    @_audited_operation("unpair")
    def unpair(self, uid: str) -> None:
        """Wipe only the selected receiver, preserving other CATs and SYNC."""
        uid = uid.upper()
        with self._operation_transaction("unpair"):
            device, _serial, _managed_cat = self._find_pairing_receiver(uid)
            set_valve_pairing(self.api, device, False)
            wipe_valve_pairing(self.api, device)
            self._forget_tracker_identity(uid, rebaseline_radio=True)

    @staticmethod
    def _phase_map_from_plan(plan: OptimizationPlan) -> dict[str, int]:
        return {
            assignment.physical_uid: assignment.sync_phase_us
            for assignment in plan.assignments
        }

    @staticmethod
    def _fixed_radios_from_discovery(
        discovery: Discovery,
    ) -> tuple[FixedRadio, ...]:
        return tuple(
            FixedRadio(
                serial=item.serial,
                product=item.product,
                watchman_id=item.watchman_id,
                channels=item.channels,
            )
            for item in discovery.ordinary
            if item.blocks_optimization
        )

    @staticmethod
    def _fixed_snapshot(
        radios: Sequence[FixedRadio],
    ) -> tuple[tuple[object, ...], ...]:
        return tuple(
            sorted(
                (
                    int(item.watchman_id),
                    item.serial,
                    item.product,
                    tuple(item.channels),
                )
                for item in radios
            )
        )


    def _snapshot_sync_rollback(
        self,
        participants: Sequence[UniversalDongle],
    ) -> tuple[_SyncRollbackEntry, ...]:
        """Read every participant before the first SYNC mutation."""

        snapshot: list[_SyncRollbackEntry] = []
        for dongle in participants:
            control = getattr(dongle, "unified", None)
            persistent_phase = (
                int(control.persistent_sync_phase_us)
                if control is not None and control.persistent_sync
                else None
            )
            snapshot.append(
                _SyncRollbackEntry(
                    uid=dongle.uid,
                    persistent_sync_phase_us=persistent_phase,
                )
            )
            # Prove that the runtime report is readable before the first
            # persistent write.  Its exact state need not be stored: every
            # accepted release dongle uses persistent autonomous SYNC.
            self._read_sync_retry(self.api, dongle.device)
        return tuple(snapshot)

    def _restore_sync_rollback(
        self,
        snapshot: Sequence[_SyncRollbackEntry],
        known_participants: Sequence[UniversalDongle] = (),
    ) -> tuple[str, ...]:
        """Best-effort restore of every pre-transaction SYNC participant."""

        failures: list[str] = []
        live_by_uid: dict[str, UniversalDongle] = {}
        known_by_uid = {item.uid: item for item in known_participants}
        for entry in snapshot:
            try:
                live_by_uid[entry.uid] = self._find_universal_by_uid(
                    entry.uid,
                    timeout_seconds=2.0,
                )
            except Exception as error:
                fallback = known_by_uid.get(entry.uid)
                if fallback is None:
                    failures.append(f"{entry.uid} resolve: {error}")
                else:
                    live_by_uid[entry.uid] = fallback
                    if self.audit is not None:
                        self.audit.event(
                            "sync.rollback_cached_device_fallback",
                            level="WARNING",
                            uid=entry.uid,
                            resolve_error=str(error),
                        )

        autonomous_expected: dict[str, int] = {}
        for entry in snapshot:
            dongle = live_by_uid.get(entry.uid)
            if dongle is None:
                continue
            try:
                set_unified_persistent_sync(
                    self.api,
                    dongle.device,
                    entry.persistent_sync_phase_us,
                )
                if entry.persistent_sync_phase_us is not None:
                    autonomous_expected[entry.uid] = entry.persistent_sync_phase_us
            except Exception as error:
                failures.append(f"{entry.uid} AUTO SYNC: {error}")

        if autonomous_expected:
            try:
                self._wait_for_autonomous_sync(
                    autonomous_expected,
                    complete_set_operation=False,
                )
            except Exception as error:
                failures.append(f"AUTO SYNC verification: {error}")
        return tuple(failures)

    def _wait_for_autonomous_sync(
        self,
        expected: dict[str, int],
        *,
        timeout_seconds: float = 10.0,
        complete_set_operation: bool = True,
    ) -> tuple[dict[str, UsbSofSyncState], Discovery]:
        deadline = time.monotonic() + timeout_seconds
        latest: dict[str, UsbSofSyncState] = {}
        latest_discovery: Discovery | None = None
        while time.monotonic() < deadline:
            if complete_set_operation:
                latest_discovery = self.discover()
            else:
                local: list[UniversalDongle] = []
                for uid in expected:
                    try:
                        local.append(
                            self._find_universal_by_uid(
                                uid,
                                timeout_seconds=0.15,
                            )
                        )
                    except (OSError, RuntimeError, ValueError):
                        continue
                latest_discovery = Discovery(tuple(local), 0, ())
            by_uid = {item.uid: item for item in latest_discovery.dongles}
            complete = True
            for uid, phase in expected.items():
                dongle = by_uid.get(uid)
                if dongle is None:
                    complete = False
                    continue
                try:
                    state = self._read_sync_retry(self.api, dongle.device)
                except (OSError, ValueError):
                    complete = False
                    continue
                latest[uid] = state
                if (
                    state.protocol_minor < 5
                    or state.requested_mode != 3
                    or state.effective_mode != 3
                    or state.expected_phase_us != phase
                    or not state.locked
                    or not state.ppi_owned
                    or state.fault
                    or state.fallback
                ):
                    complete = False
            if complete and latest_discovery is not None:
                return latest, latest_discovery
            time.sleep(0.20)
        details = []
        for uid, phase in expected.items():
            state = latest.get(uid)
            if state is None:
                details.append(f"{uid}: no report")
            else:
                details.append(
                    f"{uid}: target={phase}, mode={state.requested_mode}/"
                    f"{state.effective_mode}, actual={state.expected_phase_us}, "
                    f"lock={int(state.locked)}, fault={state.fault}"
                )
        raise RuntimeError(
            "autonomous USB SOF lock was not acquired: " + "; ".join(details)
        )

    def _apply_sync(
        self,
        discovery: Discovery,
        phase_by_uid: dict[str, int],
        *,
        complete_set_operation: bool = True,
    ) -> dict[str, int]:
        """Apply SYNC atomically from the host's point of view.

        All participants are snapshotted before the first persistent/runtime
        write.  Any failure, including final readback, restores every touched
        CAT rather than leaving an earlier USB domain changed.
        """

        snapshot_phases = dict(phase_by_uid)
        participants = tuple(
            item for item in discovery.dongles if item.uid in snapshot_phases
        )
        if not participants:
            return {}
        snapshot = self._snapshot_sync_rollback(participants)
        mutation_started = [False]
        try:
            return self._apply_sync_unchecked(
                discovery,
                phase_by_uid,
                complete_set_operation=complete_set_operation,
                mutation_started=mutation_started,
            )
        except Exception as apply_error:
            if not mutation_started[0]:
                raise RuntimeError(
                    f"SOF SYNC preflight/readback failed ({apply_error}); "
                    "no SYNC state was changed"
                ) from apply_error
            restore_errors = self._restore_sync_rollback(
                snapshot,
                participants,
            )
            if restore_errors:
                raise RuntimeError(
                    f"SOF SYNC apply failed ({apply_error}); previous-state "
                    "rollback was incomplete: " + " | ".join(restore_errors)
                ) from apply_error
            raise RuntimeError(
                f"SOF SYNC apply failed ({apply_error}); every participant "
                "was restored to its previous state"
            ) from apply_error

    def _apply_sync_unchecked(
        self,
        discovery: Discovery,
        phase_by_uid: dict[str, int],
        *,
        complete_set_operation: bool = True,
        mutation_started: list[bool] | None = None,
    ) -> dict[str, int]:
        if mutation_started is None:
            mutation_started = [False]
        phase_by_uid = dict(phase_by_uid)
        participants = [item for item in discovery.dongles if item.uid in phase_by_uid]
        if not participants:
            return {}

        # Complete the readability/flash preflight before changing a channel
        # table or persistent AUTO record.  Discovery admits only the exact
        # release ABI, so every participant uses autonomous USB-SOF SYNC.
        autonomous_expected: dict[str, int] = {}
        autonomous_restart: set[str] = set()
        for dongle in participants:
            phase = int(phase_by_uid[dongle.uid])
            if phase not in SYNC_PHASES_US:
                raise RuntimeError(
                    f"{dongle.device.serial}: unsupported persistent phase {phase} us"
                )
            state = self._read_sync_retry(self.api, dongle.device)
            control = dongle.unified
            if control.flash_state not in (0, 0x80):
                raise RuntimeError(
                    f"{dongle.device.serial}: role/autosync flash is not idle "
                    f"(state=0x{control.flash_state:02X}, "
                    f"error={control.flash_error})"
                )
            autonomous_expected[dongle.uid] = phase
            runtime_configured = (
                state.protocol_minor >= 5
                and state.requested_mode == 3
                and state.effective_mode == 3
                and state.expected_phase_us == phase
                and state.ppi_owned
                and not state.fault
                and not state.fallback
            )
            persisted = (
                control.persistent_sync
                and control.persistent_sync_phase_us == phase
            )
            if not runtime_configured:
                # A prior coordinator version could issue OFF even though
                # the persistent AUTO record remained valid.  Rewriting the
                # same record performs one local firmware restart and
                # reacquires AUTO; no other dongle is touched.
                autonomous_restart.add(dongle.uid)
            if not persisted:
                autonomous_restart.add(dongle.uid)

        scope_uids = {item.uid for item in discovery.dongles}
        for uid in sorted(autonomous_restart):
            mutation_started[0] = True
            live = self._find_universal_by_uid(uid)
            control = live.unified
            phase = autonomous_expected[uid]
            force_restart = bool(
                control.persistent_sync and control.persistent_sync_phase_us == phase
            )
            set_unified_persistent_sync(
                self.api,
                live.device,
                phase,
                force_restart=force_restart,
            )

        if autonomous_expected:
            _auto_states, live_discovery = self._wait_for_autonomous_sync(
                autonomous_expected,
                complete_set_operation=complete_set_operation,
            )
            live_by_uid = {item.uid: item for item in live_discovery.dongles}
            missing = sorted(scope_uids - set(live_by_uid))
            unexpected = sorted(set(live_by_uid) - scope_uids)
            if missing or unexpected:
                details = []
                if missing:
                    details.append("missing " + ", ".join(missing))
                if unexpected:
                    details.append("added " + ", ".join(unexpected))
                raise RuntimeError(
                    "dongle set changed while applying autonomous SYNC: "
                    + "; ".join(details)
                )
            discovery = Discovery(
                tuple(live_by_uid[uid] for uid in sorted(scope_uids)),
                0,
                (),
            )
            phase_by_uid = {
                uid: phase for uid, phase in phase_by_uid.items() if uid in scope_uids
            }
            participants = [
                item for item in discovery.dongles if item.uid in phase_by_uid
            ]
        targets: dict[str, int] = {}
        # Verify every participant after persistent updates and re-enumeration.
        for dongle in participants:
            state = self._read_sync_retry(self.api, dongle.device)
            self._require_sync_lock(state, dongle.device.serial)
            if state.expected_phase_us != phase_by_uid[dongle.uid]:
                raise RuntimeError(
                    f"{dongle.device.serial}: USB SOF phase readback mismatch"
                )
            targets.setdefault(dongle.domain, int(state.last_frame))
        return targets

    @_audited_operation("preview_optimization")
    def preview_optimization(
        self,
        *,
        include_fixed: bool = False,
        discovery: Discovery | None = None,
    ) -> OptimizationPlan:
        with self._operation_transaction("preview_optimization"):
            # Preview is read-only.  A single complete discovery is enough to
            # build the proposal; the transactional apply path below performs
            # the four-pass stable-set validation again before the first HID
            # write and rejects a plan if any CAT/STOCK identity changed.
            # Repeating that mutation guard while merely opening the preview
            # added several seconds on large USB hubs without making a write
            # any safer.
            discovery = discovery or self.discover()
            if not discovery.cats:
                raise RuntimeError("no CAT dongles were found")
            role_count = min(2, len(discovery.cats))
            fixed = self._fixed_radios_from_discovery(discovery)
            return optimize_scope(
                [item.radio for item in discovery.cats],
                fixed,
                scope=(SCOPE_WITH_FIXED if include_fixed else SCOPE_MANAGED_ONLY),
                sync_role_count=role_count,
            )

    @_audited_operation("configure_selected")
    def configure_selected(self, uids: Sequence[str], *, reset: bool,
                           progress: Callable[[str], None]) -> dict:
        from watchman_coordinator2_radio import run_selected

        return run_selected(self, uids, reset=reset, progress=progress)

    @_audited_operation("apply_optimization_and_sync")
    def apply_optimization_and_sync(
        self,
        plan: OptimizationPlan,
        *,
        include_fixed: bool = False,
    ) -> tuple[OptimizationPlan, dict[str, int]]:
        with self._operation_transaction("apply_optimization_and_sync"):
            before = self._discover_complete_set_for_global_operation(
                include_ordinary=include_fixed,
            )
            expected = {
                item.physical_uid: item.current_watchman_id for item in plan.assignments
            }
            actual = {item.uid: item.radio.state.watchman_id for item in before.cats}
            if actual != expected:
                raise RuntimeError(
                    "CAT set or DeviceID changed after preview; calculate a new plan"
                )
            if include_fixed:
                actual_fixed = self._fixed_snapshot(
                    self._fixed_radios_from_discovery(before),
                )
                expected_fixed = self._fixed_snapshot(plan.fixed_radios)
                if actual_fixed != expected_fixed:
                    raise RuntimeError(
                        "ordinary/fixed dongle set changed after preview; "
                        "calculate a new plan"
                    )
            assignments_snapshot = tuple(
                Assignment(
                    physical_uid=cat.uid,
                    original_serial=cat.device.serial,
                    current_watchman_id=cat.radio.state.watchman_id,
                    planned_watchman_id=cat.radio.state.watchman_id,
                    raw_low=cat.radio.state.effective_low,
                    raw_high=cat.radio.state.effective_high,
                    table_index=-1,
                    channels=cat.channels,
                    sync_role=index % 2,
                    sync_phase_us=0,
                    changes_identity=False,
                )
                for index, cat in enumerate(before.cats)
            )
            sync_snapshot: list[_SyncRollbackEntry] = []
            for cat in before.cats:
                control = getattr(cat, "unified", None)
                persistent_phase = (
                    int(control.persistent_sync_phase_us)
                    if control is not None and control.persistent_sync
                    else None
                )
                sync_snapshot.append(
                    _SyncRollbackEntry(
                        uid=cat.uid,
                        persistent_sync_phase_us=persistent_phase,
                    )
                )
                self._read_sync_retry(self.api, cat.device)
            snapshot = _OptimizationRollbackSnapshot(
                assignments=assignments_snapshot,
                sync=tuple(sync_snapshot),
            )
            sync_started = False
            try:
                apply_plan(self.api, plan)
                live = self._discover_complete_set_for_global_operation(
                    include_ordinary=include_fixed,
                )
                planned = {item.physical_uid: item for item in plan.assignments}
                live_uids = {cat.uid for cat in live.cats}
                missing = sorted(set(planned) - live_uids)
                unexpected = sorted(live_uids - set(planned))
                if missing or unexpected:
                    details = []
                    if missing:
                        details.append("missing planned CAT " + ", ".join(missing))
                    if unexpected:
                        details.append("unexpected CAT " + ", ".join(unexpected))
                    raise RuntimeError(
                        "CAT set changed during plan apply: " + "; ".join(details)
                    )
                for cat in live.cats:
                    assignment = planned[cat.uid]
                    if cat.radio.state.watchman_id != assignment.planned_watchman_id:
                        raise RuntimeError(f"UID={cat.uid}: DeviceID readback mismatch")
                    if cat.channels != assignment.channels:
                        raise RuntimeError(f"UID={cat.uid}: channel readback mismatch")
                sync_started = True
                targets = self._apply_sync(
                    live,
                    self._phase_map_from_plan(plan),
                )
                return plan, targets
            except Exception as apply_error:
                rollback_error = self._rollback_optimization_snapshot(
                    snapshot,
                    restore_sync=sync_started,
                )
                if rollback_error:
                    raise RuntimeError(
                        f"Frequency/SYNC apply failed ({apply_error}); "
                        f"rollback was incomplete ({rollback_error})"
                    ) from apply_error
                raise RuntimeError(
                    f"Frequency/SYNC apply failed ({apply_error}); previous "
                    "DeviceID/SYNC state was restored"
                ) from apply_error

    def _rollback_optimization_snapshot(
        self,
        snapshot: _OptimizationRollbackSnapshot,
        *,
        restore_sync: bool,
    ) -> str:
        """Best-effort restoration of DeviceID and the pre-transaction SYNC."""

        failures: list[str] = []
        rollback_plan = type(
            "RollbackPlan",
            (),
            {
                "assignments": snapshot.assignments,
            },
        )()
        try:
            apply_plan(self.api, rollback_plan)
        except Exception as batch_error:
            # Continue per UID after a batch failure.  apply_plan is already
            # idempotent and skips every identity that the batch restored
            # before the error, while giving us precise residual failures.
            for assignment in snapshot.assignments:
                one_plan = type(
                    "RollbackPlan",
                    (),
                    {
                        "assignments": (assignment,),
                    },
                )()
                try:
                    apply_plan(self.api, one_plan)
                except Exception as error:
                    failures.append(f"{assignment.physical_uid}: {error}")
            if failures:
                failures.insert(0, f"DeviceID batch: {batch_error}")
        if not restore_sync:
            return " | ".join(failures)

        try:
            live = self.discover()
            live_by_uid = {item.uid: item for item in live.cats}
        except Exception as error:
            failures.append(f"SYNC rediscovery: {error}")
            return " | ".join(failures)

        expected_uids = {entry.uid for entry in snapshot.sync}
        missing = sorted(expected_uids - set(live_by_uid))
        if missing:
            failures.append("SYNC missing CAT " + ", ".join(missing))

        autonomous_expected: dict[str, int] = {}
        for entry in snapshot.sync:
            dongle = live_by_uid.get(entry.uid)
            if dongle is None:
                continue
            try:
                set_unified_persistent_sync(
                    self.api,
                    dongle.device,
                    entry.persistent_sync_phase_us,
                )
                if entry.persistent_sync_phase_us is not None:
                    autonomous_expected[entry.uid] = entry.persistent_sync_phase_us
            except Exception as error:
                failures.append(f"{entry.uid} SYNC: {error}")

        if autonomous_expected:
            try:
                self._wait_for_autonomous_sync(
                    autonomous_expected,
                    complete_set_operation=False,
                )
            except Exception as error:
                failures.append(f"AUTO SYNC verification: {error}")
        return " | ".join(failures)

    @_audited_operation("resync")
    def resync(self) -> dict[str, int]:
        with self._operation_transaction("resync"):
            discovery = self._discover_complete_set_for_global_operation()
            if not discovery.cats:
                raise RuntimeError("no CAT dongles were found")
            layout = multi_role_usb_sof_layout(
                [item.radio for item in discovery.cats],
                role_count=min(2, len(discovery.cats)),
            )
            phase_by_uid = {
                assignment.radio.physical_uid: assignment.phase_us
                for assignment in layout
            }
            return self._apply_sync(discovery, phase_by_uid)

    @_audited_operation("disable_sync")
    def disable_sync(self) -> None:
        with self._operation_transaction("disable_sync"):
            discovery = self._discover_complete_set_for_global_operation()
            snapshot = self._snapshot_sync_rollback(discovery.dongles)
            failures: list[str] = []
            for item in discovery.dongles:
                try:
                    self._disable_sync_retry(self.api, item)
                except (OSError, RuntimeError, ValueError) as error:
                    failures.append(f"{item.device.serial}: {error}")
            if failures:
                restore_errors = self._restore_sync_rollback(
                    snapshot,
                    discovery.dongles,
                )
                if restore_errors:
                    raise RuntimeError(
                        "SOF sync disable failed ("
                        + " | ".join(failures)
                        + "); previous-state rollback was incomplete: "
                        + " | ".join(restore_errors)
                    )
                raise RuntimeError(
                    "SOF sync disable failed; every dongle was restored to "
                    "its previous state: " + " | ".join(failures)
                )

    def _sample_hop_cats(self, discovery: Discovery) -> tuple[HopCat, ...]:
        """Read the live planning state of every CAT in ``discovery``."""

        cats: list[HopCat] = []
        for dongle in discovery.cats:
            unified = read_unified_control(self.api, dongle.device)
            sync = self._read_sync_retry(self.api, dongle.device)
            sync_runtime_state, sync_phase_us = self._monitor_sync_fields(
                sync,
                unified,
            )
            row = self._universal_monitor_row(
                dongle,
                unified,
                channels=dongle.channels,
                rssi_dbm=(None,) * 7,
                sync_runtime_state=sync_runtime_state,
                sync_phase_us=sync_phase_us,
            )
            cat = hop_cat_from_row(
                replace(
                    row,
                    **self._hop_fields(
                        dongle,
                        unified,
                        sync,
                        sync_runtime_state,
                        fresh=True,
                    ),
                )
            )
            if cat is not None:
                cats.append(cat)
        for ordinary in discovery.ordinary:
            cat = hop_cat_from_row(self._ordinary_monitor_row(ordinary))
            if cat is not None:
                cats.append(cat)
        return tuple(cats)

    def _settled_hop_evaluation(
        self,
        discovery: Discovery,
    ) -> tuple[tuple[HopCat, ...], HopEvaluation]:
        """Sample until every anchor is stable, within a hard deadline."""

        deadline = time.monotonic() + HOP_PLAN_SETTLE_TIMEOUT_SECONDS
        while True:
            cats = self._sample_hop_cats(discovery)
            evaluation = evaluate_hop_plan(cats)
            if not evaluation.settling:
                return cats, evaluation
            if time.monotonic() >= deadline:
                serial_by_uid = {cat.uid: cat.serial for cat in cats}
                serials = tuple(
                    serial_by_uid.get(uid, uid) for uid in evaluation.unsettled
                )
                raise HopPlanError(
                    HopPlanError.UNSETTLED,
                    "hop anchors are still being measured: " + ", ".join(serials),
                    serials=serials,
                )
            time.sleep(HOP_PLAN_POLL_SECONDS)

    def _build_hop_preview(self, mode: str, discovery: Discovery) -> HopPlanPreview:
        # A preview row is compared verbatim before the first write, so it
        # carries only values that hold still while nothing changes: clearing
        # needs no anchors and a skipped CAT's anchor is not an input.
        rows: list[HopPlanRow] = []
        planned_groups: tuple[HopGroup, ...] = ()
        if mode == HOP_PLAN_MODE_CLEAR:
            for cat in self._sample_hop_cats(discovery):
                state = (
                    HOP_STATE_UNSUPPORTED
                    if cat.support != HOP_SUPPORT_SUPPORTED
                    else HOP_STATE_NOT_APPLICABLE
                )
                if cat.stored_anchor is None:
                    action = HOP_PLAN_ACTION_KEEP
                elif cat.sync_locked or cat.sync_settling:
                    action = HOP_PLAN_ACTION_WRITE
                else:
                    # The reset that commits a plan change restarts the
                    # persistent AUTO sync the user has switched off.
                    action = HOP_PLAN_ACTION_SKIP
                    state = HOP_STATE_NO_SYNC
                rows.append(
                    HopPlanRow(
                        uid=cat.uid,
                        serial=cat.serial,
                        usb_domain=cat.usb_domain,
                        channels=cat.channels,
                        phase_us=cat.phase_us,
                        measured_anchor=None,
                        stored_anchor=cat.stored_anchor,
                        planned_anchor=None,
                        action=action,
                        state=state,
                    )
                )
        else:
            cats, evaluation = self._settled_hop_evaluation(discovery)
            planned_groups = evaluation.groups
            for cat in cats:
                state = evaluation.state(cat.uid)
                planned = evaluation.recommended.get(cat.uid)
                action = (
                    HOP_PLAN_ACTION_WRITE
                    if state == HOP_STATE_STALE
                    else HOP_PLAN_ACTION_KEEP
                    if state in (HOP_STATE_APPLIED, HOP_STATE_MISMATCH)
                    else HOP_PLAN_ACTION_SKIP
                )
                rows.append(
                    HopPlanRow(
                        uid=cat.uid,
                        serial=cat.serial,
                        usb_domain=cat.usb_domain,
                        channels=cat.channels,
                        phase_us=cat.phase_us,
                        measured_anchor=(
                            None if action == HOP_PLAN_ACTION_SKIP else cat.anchor
                        ),
                        stored_anchor=cat.stored_anchor,
                        planned_anchor=planned,
                        action=action,
                        state=state,
                    )
                )
        return HopPlanPreview(
            mode=mode,
            rows=tuple(rows),
            baseline_cost=tuple(
                sum(group.baseline_cost[index] for group in planned_groups)
                for index in range(6)
            ),
            planned_cost=tuple(
                sum(group.planned_cost[index] for group in planned_groups)
                for index in range(6)
            ),
            snapshots=tuple(group.snapshot for group in planned_groups),
        )

    @_audited_operation("preview_hop_plan")
    def preview_hop_plan(self, mode: str = HOP_PLAN_MODE_APPLY) -> HopPlanPreview:
        """Calculate what a hop-plan apply or clear would write; read-only."""

        if mode not in (HOP_PLAN_MODE_APPLY, HOP_PLAN_MODE_CLEAR):
            raise ValueError("hop-plan mode must be APPLY or CLEAR")
        with self._operation_transaction("preview_hop_plan"):
            # One discovery is enough for a proposal.  The apply path repeats
            # the stable-set guard and rejects any input that changed since.
            return self._build_hop_preview(mode, self.discover())

    def _write_hop_plan_row(self, mode: str, row: HopPlanRow) -> None:
        """Commit one CAT's plan record; returns after reboot and readback."""

        live = self._find_universal_by_uid(row.uid)
        control = live.unified
        if control.role != UNIFIED_ROLE_PRIMARY:
            raise RuntimeError("receiver is no longer a CAT")
        if control.config_quarantined or control.flash_state or control.flash_error:
            raise RuntimeError(
                "persistent configuration is not healthy/idle "
                f"(state=0x{control.flash_state:02X}, error={control.flash_error})"
            )
        phase = (
            int(control.persistent_sync_phase_us)
            if control.persistent_sync
            else None
        )
        if mode == HOP_PLAN_MODE_CLEAR:
            set_unified_persistent_sync(
                self.api,
                live.device,
                phase,
                clear_hop_plan=True,
            )
            return
        if phase is None or phase != row.phase_us:
            raise RuntimeError("persistent SOF phase changed after preview")
        assert row.planned_anchor is not None
        set_unified_persistent_sync(
            self.api,
            live.device,
            phase,
            hop_anchor=row.planned_anchor,
        )

    def _wait_for_hop_anchors(self, rows: Sequence[HopPlanRow]) -> None:
        """Prove that every listed CAT is locked on its planned anchor."""

        deadline = time.monotonic() + HOP_PLAN_VERIFY_TIMEOUT_SECONDS
        pending: dict[str, str] = {}
        while True:
            pending = {}
            for row in rows:
                try:
                    live = self._find_universal_by_uid(
                        row.uid,
                        timeout_seconds=0.15,
                    )
                    sync = self._read_sync_retry(self.api, live.device)
                except (OSError, RuntimeError, ValueError) as error:
                    pending[row.serial] = str(error)
                    continue
                if self._sync_runtime_state(sync) != SYNC_RUNTIME_LOCKED:
                    pending[row.serial] = "no LOCK"
                elif not sync.hop_anchor_trusted:
                    pending[row.serial] = "anchor not latched under LOCK"
                elif sync.hop_anchor != row.planned_anchor:
                    pending[row.serial] = (
                        f"anchor {sync.hop_anchor}, plan {row.planned_anchor}"
                    )
            if not pending:
                return
            if time.monotonic() >= deadline:
                raise HopPlanError(
                    HopPlanError.VERIFY_FAILED,
                    "hop plan was stored and read back, but the measured "
                    "anchor did not reach it: "
                    + "; ".join(f"{serial}: {why}" for serial, why in pending.items()),
                    serials=tuple(pending),
                )
            time.sleep(HOP_PLAN_POLL_SECONDS)

    @_audited_operation("apply_hop_plan")
    def apply_hop_plan(self, preview: HopPlanPreview) -> tuple[str, ...]:
        """Write a previewed hop plan (or clear) and verify it on the air.

        Only CATs whose stored record changes are written; each write resets
        that CAT.  Nothing is written when the receivers no longer match the
        preview.  Returns the serials that were written.
        """

        with self._operation_transaction("apply_hop_plan"):
            discovery = self._discover_complete_set_for_global_operation()
            current = self._build_hop_preview(preview.mode, discovery)
            if current.rows != preview.rows:
                raise HopPlanError(
                    HopPlanError.CHANGED,
                    "CAT set, SYNC phase, DeviceID or hop anchors changed "
                    "after preview; calculate a new plan",
                )
            written: list[str] = []
            for row in current.writes:
                try:
                    self._write_hop_plan_row(current.mode, row)
                except Exception as error:
                    raise HopPlanError(
                        HopPlanError.WRITE_FAILED,
                        f"{row.serial}: hop-plan write failed: {error}",
                        serials=(row.serial,),
                        written=written,
                    ) from error
                written.append(row.serial)
            if current.mode == HOP_PLAN_MODE_APPLY and written:
                # Receivers that were left alone must still be where the
                # planner assumed them; a known mismatch stays a mismatch.
                self._wait_for_hop_anchors(
                    tuple(
                        row
                        for row in current.rows
                        if row.action == HOP_PLAN_ACTION_WRITE
                        or row.state == HOP_STATE_APPLIED
                    )
                )
            return tuple(written)


__all__ = [
    "Coordinator2Core",
    "Discovery",
    "HOP_PLAN_ACTION_KEEP",
    "HOP_PLAN_ACTION_SKIP",
    "HOP_PLAN_ACTION_WRITE",
    "HOP_PLAN_MODE_APPLY",
    "HOP_PLAN_MODE_CLEAR",
    "HopPlanError",
    "HopPlanPreview",
    "HopPlanRow",
    "MonitorRow",
    "OrdinaryDongle",
    "PairingStartResult",
    "SYNC_PHASES_US",
    "Settings",
    "LiveTrackerResolver",
    "UNIFIED_BOARD_BARE",
    "UNIFIED_BOARD_RFX2401C",
    "UNIFIED_ROLE_PRIMARY",
    "UniversalDongle",
    "UsbDomainResolver",
    "evaluate_hop_rows",
    "hid_path_to_instance_id",
    "hop_cat_from_row",
    "read_tracker_identity",
    "tracker_serial_from_config",
]
