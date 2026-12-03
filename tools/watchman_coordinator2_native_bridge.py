#!/usr/bin/env python3
"""Persistent stdio bridge between the native Direct2D UI and Coordinator2Core.

The protocol is deliberately small and line-oriented. Every field is UTF-8
percent-encoded, so tabs/newlines from a Windows device error can never break
framing. Mutations stay serialized on the command thread; passive monitoring
runs in one bounded worker and returns versioned results to that thread.
"""

from __future__ import annotations

import ctypes
import math
import msvcrt
import queue
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from watchman_coordinator2_core import (
    Coordinator2Core,
    Discovery,
    HOP_PLAN_MODE_APPLY,
    HOP_PLAN_MODE_CLEAR,
    HopPlanError,
    HopPlanPreview,
    MonitorGateBusyError,
    MonitorRow,
    REQUIRED_UNIFIED_ABI,
    TRACKER_IDENTITY_KNOWN,
    TRACKER_IDENTITY_NONE,
    TRACKER_IDENTITY_PENDING,
    TRACKER_LINK_CONNECTED,
    TRACKER_LINK_DISCONNECTED,
    hop_cat_from_row,
)
from watchman_coordinator2_hop import (
    STATE_NOT_APPLICABLE as HOP_STATE_NOT_APPLICABLE,
    STATE_UNKNOWN as HOP_STATE_UNKNOWN,
    SUPPORT_NOT_APPLICABLE as HOP_SUPPORT_NOT_APPLICABLE,
    HopCat,
    HopEvaluation,
    evaluate_stored_hop_plan,
)
from watchman_coordinator2_protocol import (
    BRIDGE_BUILD,
    PROTOCOL_VERSION,
    Command,
    decode,
    encode,
)
from watchman_imu_motion import ImuMotionMonitor, LinkReading, MotionReading
from watchman_manager_cli import HidDevice
from watchman_coordinator2_radio import prepare_radio_planner

if TYPE_CHECKING:
    from watchman_coordinator2_log import CoordinatorAuditLog


MONITOR_INTERVAL_SECONDS = 1.0
# Probe one receiver at a time, but complete a fair fallback round in at most
# half a second.  The passive HID observer normally detects links first; this
# schedule keeps its synchronous C4 fallback useful with 20-30 simultaneous
# searches without turning a single receiver into a busy poll loop.
PAIRING_PROBE_ROUND_SECONDS = 0.5
PAIRING_PROBE_MIN_INTERVAL_SECONDS = 0.015
PAIRING_PROBE_MAX_INTERVAL_SECONDS = 0.15
PAIRING_TIMEOUT_MS = 10_000
MOTION_BATCH_INTERVAL_SECONDS = 0.016
MAXIMUM_MOTION_RECEIVERS = 256
# A cheap HID fingerprint check runs on every monitor cycle.  The complete
# descriptor/configuration discovery remains as a slow reconciliation guard,
# not as an unconditional five-second tax on every connected receiver.
FULL_DISCOVERY_RECONCILE_INTERVALS = 60
BACKEND_INSTANCE_MUTEX = "Local\\KotletkaCoordinator2.BackendHidOwner"
INTERNAL_CHILD_ARGUMENT = "--kotletka-coordinator-child"
DIAGNOSTICS_ARGUMENT = "--diagnostics"
FILE_TYPE_PIPE = 0x0003


class BackendAlreadyRunningError(RuntimeError):
    pass


def _is_internal_child_launch(
    arguments: Sequence[str] | None = None,
) -> bool:
    """Accept only the native coordinator's private, pipe-backed launch.

    The packaged runtime lives only inside the launcher's private versioned
    cache. A direct, renamed or copied launch remains harmless: before touching
    HID, all three standard handles must be the anonymous pipes created by the
    native coordinator.
    """

    actual_arguments = tuple(sys.argv[1:] if arguments is None else arguments)
    if actual_arguments not in (
        (INTERNAL_CHILD_ARGUMENT,),
        (INTERNAL_CHILD_ARGUMENT, DIAGNOSTICS_ARGUMENT),
    ):
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFileType.argtypes = (ctypes.c_void_p,)
        kernel32.GetFileType.restype = ctypes.c_uint32
        streams = (sys.stdin, sys.stdout, sys.stderr)
        return all(
            kernel32.GetFileType(ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno())))
            == FILE_TYPE_PIPE
            for stream in streams
        )
    except (AttributeError, OSError, ValueError):
        return False


class BackendInstanceGuard:
    """Own the only HID backend slot in the current Windows session."""

    ERROR_ALREADY_EXISTS = 183

    def __init__(self, name: str = BACKEND_INSTANCE_MUTEX) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_wchar_p,
        )
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_int
        self._kernel32 = kernel32
        ctypes.set_last_error(0)
        self._handle = kernel32.CreateMutexW(None, 0, name)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == self.ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(self._handle)
            self._handle = None
            raise BackendAlreadyRunningError(
                "Another Kotletka Coordinator backend is already running"
            )

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            self._kernel32.CloseHandle(handle)

    def __enter__(self) -> BackendInstanceGuard:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def _windows_error_code(error: BaseException) -> int:
    for attribute in ("winerror", "errno"):
        value = getattr(error, attribute, None)
        if isinstance(value, int):
            return value
    return 0


def public_error_message(error: BaseException | str) -> str:
    """Translate low-level transport failures into one stable UI message.

    Full exception types, paths and tracebacks remain in the optional
    diagnostic log. The normal interface should explain the action a user can
    take instead of exposing ctypes/Win32 implementation details.
    """

    if isinstance(error, str):
        text = error.strip()
        lowered = text.lower()
        code = 0
    else:
        text = str(error).strip()
        lowered = text.lower()
        code = _windows_error_code(error)

    if isinstance(error, BackendAlreadyRunningError):
        return text
    if isinstance(error, MonitorGateBusyError):
        return (
            "The previous dongle operation has not finished; "
            "monitor data is not being updated for now"
        )
    if isinstance(error, HopPlanError):
        return _hop_plan_error_message(error)
    if code == 5:
        return (
            "No access to the dongle's HID interface: another "
            "program is using it or it is temporarily unavailable"
        )
    if code == 6:
        return "The dongle connection became stale after a USB reconnect"
    if code == 31:
        return (
            "The dongle rejected the HID command or is still switching "
            "modes; try again"
        )
    if code == 995:
        return "The dongle operation was cancelled while the previous action was stopping"
    if code == 1167:
        return "The dongle is disconnected or Windows is detecting it again"
    if "hid command queue did not become available" in lowered:
        return "The dongle is busy with another command; try again"
    if "usb set is still re-enumerating" in lowered:
        return "The set of USB dongles is still updating; nothing was changed"
    if (
        isinstance(error, OSError)
        and getattr(error, "winerror", None)
        and not str(error.strerror or "").isascii()
    ):
        # Windows describes its own errors in the system language.
        return f"Windows error {error.winerror}"
    return text or "Unknown coordinator error"


def _hop_plan_error_message(error: HopPlanError) -> str:
    serials = ", ".join(error.serials)
    if error.code == HopPlanError.UNSETTLED:
        return (
            "Hop anchors are still being measured (LOCK and two latches in a row are needed): "
            f"{serials}. Nothing was changed; try again in a few seconds"
        )
    if error.code == HopPlanError.CHANGED:
        return (
            "The set of CATs, a SYNC phase, a DeviceID or a hop anchor changed after "
            "the calculation. Nothing was changed; calculate the plan again"
        )
    if error.code == HopPlanError.WRITE_FAILED:
        cause = error.__cause__
        reason = public_error_message(cause) if cause is not None else str(error)
        written = (
            "Already written: " + ", ".join(error.written)
            if error.written
            else "No CAT was changed"
        )
        return (
            f"The hop plan was not written to {serials}: {reason}. {written}. "
            "Calculate the plan again"
        )
    if error.code == HopPlanError.VERIFY_FAILED:
        return (
            "The hop plan was written and read back, but the measured anchor does not "
            f"match the plan: {serials}. Turn SYNC off and on or "
            "calculate the plan again"
        )
    return str(error)


def _sequence(values: Iterable[object]) -> str:
    return ",".join("" if value is None else str(value) for value in values)


@dataclass(slots=True)
class MonitorResult:
    token: int
    full: bool
    discovery: Discovery | None = None
    rows: tuple[MonitorRow, ...] = ()
    error: Exception | None = None
    trace: str = ""


@dataclass(slots=True)
class StartupDiscoveryResult:
    token: int
    discovery: Discovery
    rows: tuple[MonitorRow, ...]


@dataclass(slots=True)
class PairingSession:
    uid: str
    started_at: float
    deadline: float
    initially_connected: bool
    initial_tracker: str
    seen_disconnected: bool
    last_probe_at: float = 0.0
    last_rearm_at: float = 0.0
    inactive_samples: int = 0


class NativeBridge:
    def __init__(
        self,
        core: Coordinator2Core,
        audit: CoordinatorAuditLog | None,
        *,
        output: Callable[[str], None] | None = None,
        monitor_interval: float = MONITOR_INTERVAL_SECONDS,
    ) -> None:
        self.core = core
        self.audit = audit
        self.output = output or self._stdout
        self._uses_stdout = output is None
        self.monitor_interval = max(0.05, float(monitor_interval))
        self.commands: queue.Queue[Command] = queue.Queue()
        self.stopping = threading.Event()
        self.discovery: Discovery | None = None
        self.monitor_epoch = 0
        self.snapshot_epoch = 0
        self.last_full_discovery_epoch = -FULL_DISCOVERY_RECONCILE_INTERVALS
        self._output_lock = threading.Lock()
        self.last_rows: dict[str, MonitorRow] = {}
        # Preserve the exact already-enumerated HID collection for each
        # passive input observer.  A positive link edge can then start only
        # that receiver's LHR lookup instead of waiting for a full monitor.
        self.link_receivers: dict[str, tuple[str, HidDevice]] = {}
        self.pairing_sessions: dict[str, PairingSession] = {}
        self.identity_events: queue.Queue[tuple[str, str, int]] = queue.Queue()
        self.optimization_plans: dict[str, tuple[object, bool]] = {}
        self.hop_plans: dict[str, HopPlanPreview] = {}
        self.next_plan_id = 1
        # The hop-plan verdict is a pure function of the CAT rows.  Remember
        # the input so an unchanged table costs one tuple comparison instead
        # of another exact search on every one-second snapshot.
        self._hop_cats: tuple[HopCat, ...] | None = None
        self._hop_evaluation: HopEvaluation | None = None
        self.motion_monitor: ImuMotionMonitor | None = None
        self.monitor_requested = False
        self.monitor_gate_skip_count = 0
        self.last_monitor_success_at = time.monotonic()
        self.monitor_busy_reported = False
        self.monitor_error_reported_signature = ""
        self.monitor_token = 0
        self.monitor_in_flight = False
        self.monitor_started_at = 0.0
        self.monitor_stall_reported = False
        self.monitor_results: queue.Queue[MonitorResult] = queue.Queue()
        self.startup_results: queue.Queue[StartupDiscoveryResult] = queue.Queue()
        self.monitor_thread: threading.Thread | None = None
        self._motion_lock = threading.Lock()
        self._motion_pending: dict[str, int] = {}
        self._motion_wakeup_queued = False
        self._motion_flush_at = 0.0
        self.core.set_tracker_identity_callback(self._queue_tracker_identity)

    @staticmethod
    def _stdout(line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def emit(self, *fields: object) -> None:
        line = "\t".join(encode(field) for field in fields)
        with self._output_lock:
            self.output(line)

    def emit_error(
        self,
        kind: str,
        operation: str,
        request_id: str,
        error_code: str,
        error: BaseException | str,
    ) -> None:
        self.emit(
            kind,
            operation,
            request_id,
            error_code,
            "",
            public_error_message(error),
        )

    def _emit_many(self, records: Iterable[Sequence[object]]) -> None:
        lines = ["\t".join(encode(field) for field in fields) for fields in records]
        if not lines:
            return
        with self._output_lock:
            if self._uses_stdout:
                # One kernel write/flush per frame instead of one per receiver
                # prevents IMU activity from contending with command replies.
                sys.stdout.write("\n".join(lines) + "\n")
                sys.stdout.flush()
            else:
                for line in lines:
                    self.output(line)

    def publish_motion(self, reading: MotionReading) -> None:
        uid = reading.uid.strip().upper()
        if not uid:
            return
        wake = False
        with self._motion_lock:
            if (
                uid not in self._motion_pending
                and len(self._motion_pending) >= MAXIMUM_MOTION_RECEIVERS
            ):
                return
            self._motion_pending[uid] = max(
                0,
                min(1000, int(reading.target)),
            )
            if not self._motion_wakeup_queued:
                self._motion_wakeup_queued = True
                wake = True
        if wake:
            self.commands.put(Command("_MOTION_DIRTY", ()))

    def _flush_motion(self) -> None:
        with self._motion_lock:
            pending = self._motion_pending
            self._motion_pending = {}
            self._motion_wakeup_queued = False
            self._motion_flush_at = 0.0
        self._emit_many(
            ("MOTION", uid, target) for uid, target in sorted(pending.items())
        )

    def queue_hid_link(self, reading: LinkReading) -> None:
        # Use the existing command queue only as a cross-thread wakeup.  Link
        # transitions are rare, and all state mutation remains serialized on
        # the bridge thread with the normal HID monitor and UI commands.
        value = "" if reading.connected is None else ("1" if reading.connected else "0")
        self.commands.put(Command("_HID_LINK", (reading.uid, value)))

    def _apply_hid_link(self, uid: str, value: str) -> None:
        uid = uid.strip().upper()
        connected = None if value == "" else value == "1"
        changed = self.core.set_tracker_hid_link_state(uid, connected)
        if not changed:
            return

        # The passive monitor snapshots HID-link state near the beginning of
        # a comparatively long HID transaction.  A LINK edge received while
        # that transaction is in flight is newer than its eventual result.
        # Retire the old token before changing the cached row so the late
        # result cannot roll this authoritative edge back for one UI frame.
        self.monitor_token += 1

        row = self.last_rows.get(uid)
        tracker_serial = row.tracker_serial if row is not None else ""
        identity_fast_path = False
        if connected is True and row is not None:
            receiver = self.link_receivers.get(uid)
            if receiver is not None:
                serial, device = receiver
                try:
                    tracker_serial = self.core.observe_live_tracker(
                        uid,
                        device,
                        serial,
                    )
                    identity_fast_path = True
                except Exception as caught:
                    # Naming is informational.  A failed config-read launch
                    # must never hide the already-proven live radio stream.
                    if self.audit is not None:
                        self.audit.exception(
                            "native.hid_link.identity_fast_path_failed",
                            caught,
                            trace=traceback.format_exc(),
                            uid=uid,
                            serial=serial,
                        )
        snapshot_changed = False
        if connected is not None and row is not None:
            updated = replace(
                row,
                tracker_serial=tracker_serial if connected else "",
                # Identity errors belong to one HID-link generation. A new
                # positive edge starts in PENDING and must not inherit a
                # failure from the previous tracker relationship.
                tracker_identity_error="",
                tracker_link=(
                    TRACKER_LINK_CONNECTED
                    if connected
                    else TRACKER_LINK_DISCONNECTED
                ),
                tracker_identity=(
                    TRACKER_IDENTITY_KNOWN
                    if connected and tracker_serial
                    else TRACKER_IDENTITY_PENDING
                    if connected
                    else TRACKER_IDENTITY_NONE
                ),
                rssi_dbm=row.rssi_dbm if connected else (None,) * 7,
            )
            snapshot_changed = updated != row
            self.last_rows[uid] = updated
        if snapshot_changed:
            self.publish_snapshot(tuple(self.last_rows.values()))

        # A normal monitor pass still refreshes RSSI and validates the complete
        # device set.  The LHR lookup above no longer waits for that pass.
        # Losing the observer itself also requires a prompt C3 fallback sample;
        # proven silence is already published immediately.
        if connected is not False:
            self.monitor_requested = True
        self.audit_event(
            "native.hid_link.applied",
            uid=uid,
            connected=connected,
            snapshot_changed=snapshot_changed,
            identity_fast_path=identity_fast_path,
        )

    def audit_event(self, event: str, **details: object) -> None:
        if self.audit is not None:
            self.audit.event(event, frontend="Direct2D", **details)

    def enqueue_line(self, line: str) -> None:
        fields = line.rstrip("\r\n").split("\t")
        if not fields or not fields[0]:
            return
        # .NET Framework's redirected StandardInput writer (used by Windows
        # PowerShell 5.1 and some third-party launchers) may prefix the first
        # protocol line with a UTF-8 BOM.  It is transport metadata, not part
        # of the command verb.
        name = decode(fields[0]).lstrip("\ufeff").strip().upper()
        if not name:
            return
        decoded_fields = tuple(decode(field) for field in fields[1:])
        request_id = ""
        if decoded_fields and decoded_fields[0].startswith("@"):
            request_id = decoded_fields[0][1:]
            decoded_fields = decoded_fields[1:]
        command = Command(name, decoded_fields, request_id)
        self.audit_event(
            "native.command.queued",
            command=command.name,
            request_id=command.request_id,
            arguments=command.arguments,
        )
        self.commands.put(command)

    def read_stdin(self) -> None:
        try:
            for line in sys.stdin:
                self.enqueue_line(line)
        finally:
            self.commands.put(Command("STOP", ()))

    def _queue_tracker_identity(
        self,
        uid: str,
        tracker: str,
        generation: int,
    ) -> None:
        self.identity_events.put((uid, tracker, generation))

    def _evaluate_hop_plan(self, rows: Sequence[MonitorRow]) -> None:
        """Read back each stored anchor without including unselected CATs in a new plan."""

        cats = tuple(cat for cat in map(hop_cat_from_row, rows) if cat is not None)
        if cats == self._hop_cats:
            return
        self._hop_cats = cats
        try:
            self._hop_evaluation = evaluate_stored_hop_plan(cats)
        except Exception as error:
            # The verdict is advisory.  A planner fault must not take the
            # device table down with it; every CAT reads UNKNOWN instead.
            self._hop_evaluation = None
            if self.audit is not None:
                self.audit.exception(
                    "native.hop_plan.evaluation_failed",
                    error,
                    trace=traceback.format_exc(),
                )
            return
        self.audit_event(
            "native.hop_plan.evaluated",
            states=dict(self._hop_evaluation.states),
            recommended=dict(self._hop_evaluation.recommended),
            snapshots=tuple(group.snapshot for group in self._hop_evaluation.groups),
        )

    def _hop_verdict(self, row: MonitorRow) -> tuple[str, int | None]:
        if row.role != "CAT":
            return HOP_STATE_NOT_APPLICABLE, None
        evaluation = self._hop_evaluation
        if evaluation is None or row.uid not in evaluation.states:
            return HOP_STATE_UNKNOWN, None
        return evaluation.states[row.uid], evaluation.recommended.get(row.uid)

    def _row_fields(self, row: MonitorRow) -> tuple[object, ...]:
        pairing = self.pairing_sessions.get(row.uid)
        hop_cat = hop_cat_from_row(row)
        hop_state, hop_recommended = self._hop_verdict(row)
        pairing_remaining_seconds = (
            max(0, math.ceil(pairing.deadline - time.monotonic()))
            if pairing is not None
            else None
        )
        return (
            "ROW",
            row.uid,
            row.serial,
            row.role,
            row.board,
            _sequence(row.channels),
            _sequence(row.rssi_dbm),
            (
                ""
                if row.sync_configured is None
                else "1"
                if row.sync_configured
                else "0"
            ),
            row.sync_runtime_state,
            row.sync_phase_us,
            row.usb_domain,
            row.error,
            1 if row.read_only else 0,
            row.tracker_link,
            row.tracker_identity,
            row.tracker_serial,
            row.tracker_identity_error,
            "SEARCHING" if pairing is not None else "",
            pairing_remaining_seconds,
            hop_cat.support if hop_cat is not None else HOP_SUPPORT_NOT_APPLICABLE,
            row.firmware_version,
            row.hop_anchor,
            row.hop_plan_anchor,
            row.hop_plan_corrections,
            hop_state,
            hop_recommended,
        )

    def _finish_pairing_success(self, uid: str) -> None:
        uid = uid.strip().upper()
        session = self.pairing_sessions.pop(uid, None)
        if session is None:
            return
        self.audit_event(
            "native.pairing.link_detected",
            uid=uid,
            pairing_elapsed_ms=round(
                (time.monotonic() - session.started_at) * 1000.0,
                3,
            ),
        )

    def _stop_pairing_session(
        self,
        uid: str,
        *,
        automatic: bool,
    ) -> bool:
        uid = uid.strip().upper()
        session = self.pairing_sessions.pop(uid, None)
        if session is None:
            return False
        stop_error: Exception | None = None
        try:
            self.core.stop_pairing(uid)
        except Exception as error:
            stop_error = error
        # A timeout changes SEARCHING outside command execution. Publish that
        # change immediately (coalesced with any other expiring sessions) so
        # the UI ends its group-search busy state at the real deadline rather
        # than up to one monitor interval later.
        self.monitor_requested = True
        self.audit_event(
            "native.pairing.stopped",
            uid=uid,
            automatic=automatic,
            pairing_elapsed_ms=round(
                (time.monotonic() - session.started_at) * 1000.0,
                3,
            ),
        )
        if stop_error is not None:
            raise stop_error
        return True


    def _require_no_active_pairing(self, operation: str) -> None:
        if not self.pairing_sessions:
            return
        active = ", ".join(sorted(self.pairing_sessions))
        raise RuntimeError(f"{operation} is not available while searching for trackers: {active}")

    def _stop_all_pairing(self) -> None:
        for uid in tuple(self.pairing_sessions):
            try:
                self._stop_pairing_session(
                    uid,
                    automatic=True,
                )
            except Exception as error:
                self.audit_event(
                    "native.pairing.shutdown_stop_failed",
                    level="ERROR",
                    uid=uid,
                    error=str(error),
                )

    def _start_pairing_session(self, uid: str) -> None:
        uid = uid.strip().upper()
        if uid in self.pairing_sessions:
            return
        previous = self.last_rows.get(uid)
        result = self.core.start_pairing(uid, timeout_ms=PAIRING_TIMEOUT_MS)
        if result is None:
            return
        started = time.monotonic()
        timeout_ms = int(getattr(result, "timeout_ms", PAIRING_TIMEOUT_MS))
        initially_connected = bool(previous and previous.tracker_connected)
        self.pairing_sessions[uid] = PairingSession(
            uid=uid,
            started_at=started,
            deadline=started + timeout_ms / 1000.0,
            initially_connected=initially_connected,
            initial_tracker=(
                previous.tracker_serial
                if previous is not None and initially_connected
                else ""
            ),
            seen_disconnected=not initially_connected,
        )
        self.audit_event(
            "native.pairing.search_started",
            uid=uid,
            timeout_ms=timeout_ms,
        )

    def _process_identity_events(self) -> bool:
        changed = False
        while True:
            try:
                uid, tracker, generation = self.identity_events.get_nowait()
            except queue.Empty:
                break
            uid = uid.strip().upper()
            tracker = tracker.strip().upper()
            if not uid or not tracker:
                continue
            if not self.core.tracker_identity_event_is_current(
                uid,
                tracker,
                generation,
            ):
                continue
            # Naming belongs to the same authoritative HID generation as the
            # positive link edge.  A monitor that started before this event
            # must not replace the newly named tracker with its older row.
            self.monitor_token += 1
            row = self.last_rows.get(uid)
            if row is not None:
                # TRACKER is an authoritative lifecycle edge, not merely a
                # frontend hint.  Commit it to the bridge cache before
                # emitting it so any cached snapshot published before the
                # follow-up monitor cannot roll the LHR id back to
                # "Connecting" (or to an empty value).
                self.last_rows[uid] = replace(
                    row,
                    tracker_serial=tracker,
                    tracker_identity_error="",
                    tracker_link=TRACKER_LINK_CONNECTED,
                    tracker_identity=TRACKER_IDENTITY_KNOWN,
                )
            self._finish_pairing_success(uid)
            # Pairing changes radio state, not the USB device set. Keep the
            # verified Discovery (and its complete SYNC/link rows) so the
            # follow-up monitor cannot re-enter the lightweight STARTUP path
            # and briefly replace the live UI with an incomplete snapshot.
            self.monitor_requested = True
            changed = True
        if changed:
            # Lifecycle state has one authoritative transport: a versioned
            # snapshot.  A separate TRACKER event used to race the following
            # monitor and forced the frontend to merge two sources of truth.
            self._publish_cached_radio_lifecycle_state()
        return changed

    @staticmethod
    def _pairing_radio_active(diagnostic: object) -> bool:
        radio_window = getattr(
            diagnostic,
            "pairing_radio_window_active",
            None,
        )
        if radio_window is not None:
            return bool(radio_window)
        return bool(
            getattr(diagnostic, "pairing_search_pipe_active", False)
            or getattr(diagnostic, "pairing_candidate_pipe_active", False)
            or getattr(diagnostic, "pairing_loop_requested", False)
            or getattr(diagnostic, "pairing_loop_active", False)
            or getattr(diagnostic, "pairing_restart_pending", False)
        )

    def pairing_tick(self) -> None:
        now = time.monotonic()
        expired_state_changed = False
        for uid, session in tuple(self.pairing_sessions.items()):
            row = self.last_rows.get(uid)
            if row is not None and not row.tracker_connected:
                session.seen_disconnected = True
            if now >= session.deadline:
                try:
                    self._stop_pairing_session(uid, automatic=True)
                except Exception as error:
                    self.audit_event(
                        "native.pairing.timeout_stop_failed",
                        level="ERROR",
                        uid=uid,
                        error=str(error),
                    )
                finally:
                    # _stop_pairing_session removes the UI lifecycle before
                    # attempting the potentially failing HID stop/readback.
                    expired_state_changed = (
                        uid not in self.pairing_sessions
                        or expired_state_changed
                    )

        if expired_state_changed:
            # SEARCHING is derived from pairing_sessions rather than stored in
            # MonitorRow. Publish the now-authoritative lifecycle immediately;
            # waiting for a full HID monitor made a ten-second search appear
            # to continue after the radio had already stopped.
            self._publish_cached_radio_lifecycle_state()

        candidates = [
            session
            for session in self.pairing_sessions.values()
            if (
                (row := self.last_rows.get(session.uid)) is not None
                and row.role == "CAT"
                and not row.read_only
            )
        ]
        if not candidates:
            return
        session = min(
            candidates,
            key=lambda item: (item.last_probe_at, item.uid),
        )
        session.last_probe_at = now
        try:
            result = self.core.poll_pairing_link(session.uid)
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            self.audit_event(
                "native.pairing.fast_probe.error",
                level="WARNING",
                uid=session.uid,
                error=str(error),
            )
            return
        if bool(result):
            # ``poll_pairing_link`` is newer than any monitor already in
            # flight.  Make the later monitor result stale before notifying
            # the frontend about the positive edge.
            self.monitor_token += 1
            row = self.last_rows.get(session.uid)
            if row is not None:
                # Keep the cached snapshot in the same connected lifecycle
                # state as the LINK event.  Otherwise another command can
                # publish the old disconnected row before the requested
                # monitor completes and make every related control flicker.
                self.last_rows[session.uid] = replace(
                    row,
                    tracker_identity_error="",
                    tracker_link=TRACKER_LINK_CONNECTED,
                    tracker_identity=(
                        TRACKER_IDENTITY_KNOWN
                        if row.tracker_serial
                        else TRACKER_IDENTITY_PENDING
                    ),
                )
            self._finish_pairing_success(session.uid)
            self._publish_cached_radio_lifecycle_state()
            # A newly linked tracker does not change USB topology. Reusing the
            # verified Discovery gives the next monitor a full, authoritative
            # refresh without publishing another startup-only snapshot.
            self.monitor_requested = True
            return

        diagnostic = getattr(result, "diagnostic", None)
        if diagnostic is None:
            session.inactive_samples = 0
            return
        if self._pairing_radio_active(diagnostic):
            session.inactive_samples = 0
            return
        if (
            now - max(session.started_at, session.last_rearm_at) < 0.5
            or session.deadline - now <= 0.75
        ):
            session.inactive_samples = 0
            return
        row = self.last_rows.get(session.uid)
        if row is not None and row.tracker_connected:
            session.inactive_samples = 0
            return
        session.inactive_samples += 1
        if session.inactive_samples < 2:
            return
        remaining_ms = max(
            1,
            min(0xFFFF, int((session.deadline - now) * 1000.0)),
        )
        rearm = self.core.rearm_pairing(
            session.uid,
            timeout_ms=remaining_ms,
        )
        session.last_rearm_at = time.monotonic()
        session.inactive_samples = 0
        self.audit_event(
            "native.pairing.rearm.completed",
            uid=session.uid,
            disabled_verified=bool(getattr(rearm, "disabled_verified", False)),
            enabled_verified=bool(getattr(rearm, "enabled_verified", False)),
        )

    def _pairing_probe_interval(self) -> float:
        eligible = sum(
            1
            for session in self.pairing_sessions.values()
            if (
                (row := self.last_rows.get(session.uid)) is not None
                and row.role == "CAT"
                and not row.read_only
            )
        )
        if eligible <= 0:
            return PAIRING_PROBE_MAX_INTERVAL_SECONDS
        return max(
            PAIRING_PROBE_MIN_INTERVAL_SECONDS,
            min(
                PAIRING_PROBE_MAX_INTERVAL_SECONDS,
                PAIRING_PROBE_ROUND_SECONDS / eligible,
            ),
        )

    def _finish_connected_pairings(self, rows: Sequence[MonitorRow]) -> None:
        by_uid = {row.uid: row for row in rows}
        for uid, session in tuple(self.pairing_sessions.items()):
            row = by_uid.get(uid)
            if row is None:
                continue
            if not row.tracker_connected:
                session.seen_disconnected = True
                continue
            different_tracker = bool(
                session.initial_tracker
                and row.tracker_serial
                and row.tracker_serial != session.initial_tracker
            )
            if (
                session.initially_connected
                and not session.seen_disconnected
                and not different_tracker
            ):
                continue
            try:
                self._finish_pairing_success(uid)
            except Exception as error:
                self.audit_event(
                    "native.pairing.bridge_restore_failed",
                    level="ERROR",
                    uid=uid,
                    error=str(error),
                )


    def publish_snapshot(
        self,
        rows: Sequence[MonitorRow],
        *,
        complete: bool = True,
    ) -> None:
        self.snapshot_epoch += 1
        epoch = self.snapshot_epoch
        self._evaluate_hop_plan(rows)
        self.emit(
            "SNAPSHOT",
            epoch,
            len(rows),
            "COMPLETE" if complete else "STARTUP",
        )
        for row in rows:
            self.emit(*self._row_fields(row))
        self.emit("END", epoch)
        self.audit_event(
            "native.snapshot.sent",
            epoch=epoch,
            row_count=len(rows),
            complete=complete,
        )

    def _ordered_rows(
        self,
        rows: Sequence[MonitorRow],
    ) -> tuple[MonitorRow, ...]:
        settings = getattr(self.core, "settings", None)
        preferred = tuple(getattr(settings, "ui_row_order", ()) or ())
        if not preferred:
            return tuple(rows)
        by_uid = {row.uid.upper(): row for row in rows}
        ordered = [
            by_uid.pop(uid.upper()) for uid in preferred if uid.upper() in by_uid
        ]
        ordered.extend(row for row in rows if row.uid.upper() in by_uid)
        return tuple(ordered)

    @staticmethod
    def _motion_receivers(
        discovery: Discovery,
    ) -> dict[str, tuple[str, HidDevice]]:
        receivers: dict[str, tuple[str, HidDevice]] = {}
        for dongle in discovery.dongles:
            receivers[dongle.uid] = (
                dongle.device.serial or dongle.uid,
                dongle.device,
            )
        for dongle in discovery.ordinary:
            if dongle.device is None:
                continue
            receivers[dongle.uid] = (
                dongle.device.serial or dongle.serial,
                dongle.device,
            )
        return receivers

    def _usb_set_changed(self, discovery: Discovery) -> bool:
        """A failed check is no evidence that the device set is still valid."""

        checker = getattr(self.core, "usb_set_changed", None)
        if not callable(checker):
            return True
        try:
            return bool(checker(discovery))
        except Exception as error:
            self.audit_event(
                "native.usb_fingerprint.failed",
                level="WARNING",
                error=str(error),
            )
            return True

    def refresh(self, *, force: bool = False) -> tuple[MonitorRow, ...]:
        if force:
            # Any periodic result already in flight describes state from before
            # this authoritative command refresh and must not overwrite it.
            self.monitor_token += 1
        usb_changed = (
            not force
            and self.discovery is not None
            and self._usb_set_changed(self.discovery)
        )
        full = bool(
            force
            or self.discovery is None
            or usb_changed
            or self.monitor_epoch - self.last_full_discovery_epoch
            >= FULL_DISCOVERY_RECONCILE_INTERVALS
        )
        discovery = self.core.discover() if full else self.discovery
        assert discovery is not None
        rows = tuple(self.core.monitor(discovery))
        return self._apply_monitor_success(discovery, rows, full=full)

    def _publish_cached_radio_lifecycle_state(self) -> bool:
        """Commit Pair/Unpair state without rediscovering unrelated USB HID.

        Pairing and wiping alter selected receivers, not the USB device set.
        A forced rediscovery here used to replace all HID handles and briefly
        rebaseline every receiver.  Reuse the last authoritative rows, add
        SEARCHING through ``_row_fields``, and validate asynchronously.
        """

        if not self.last_rows:
            return False
        # A monitor started before SET_FEATURE cannot be authoritative for the
        # new pairing lifecycle.  Retire it before publishing the commit.
        self.monitor_token += 1
        self.publish_snapshot(
            self._ordered_rows(tuple(self.last_rows.values())),
        )
        self.monitor_requested = True
        return True

    def _mark_cached_receiver_unpaired(self, uid: str) -> None:
        """Apply one verified wipe immediately without touching other rows."""

        uid = uid.strip().upper()
        # The wipe is authoritative even if the observer still owns one
        # already-completed input report.  Its next real silence/reconnect
        # transition will continue from this explicit disconnected state.
        self.core.set_tracker_hid_link_state(uid, False)
        row = self.last_rows.get(uid)
        if row is None:
            return
        self.last_rows[uid] = replace(
            row,
            tracker_serial="",
            tracker_identity_error="",
            tracker_link=TRACKER_LINK_DISCONNECTED,
            tracker_identity=TRACKER_IDENTITY_NONE,
            rssi_dbm=(None,) * 7,
        )

    def _apply_monitor_success(
        self,
        discovery: Discovery,
        rows: Sequence[MonitorRow],
        *,
        full: bool,
    ) -> tuple[MonitorRow, ...]:
        ordered = self._ordered_rows(rows)
        self.last_monitor_success_at = time.monotonic()
        self.monitor_busy_reported = False
        self.monitor_error_reported_signature = ""
        link_receivers = {
            uid.strip().upper(): receiver
            for uid, receiver in self._motion_receivers(discovery).items()
        }
        # Publish the map before starting a new observer thread.  Its first
        # input report can arrive immediately on an already-connected tracker.
        self.link_receivers = link_receivers
        if self.motion_monitor is not None:
            self.motion_monitor.update_receivers(link_receivers)
        self.last_rows = {row.uid: row for row in ordered}
        self._finish_connected_pairings(ordered)
        self.discovery = discovery
        self.monitor_epoch += 1
        if full:
            self.last_full_discovery_epoch = self.monitor_epoch
        self.publish_snapshot(ordered)
        return ordered

    def _periodic_monitor_worker(
        self,
        token: int,
        cached_discovery: Discovery | None,
        monitor_epoch: int,
        last_full_epoch: int,
    ) -> None:
        try:
            startup = cached_discovery is None
            usb_changed = False
            if not startup:
                checker = getattr(self.core, "usb_set_changed", None)
                if callable(checker):
                    usb_changed = bool(checker(cached_discovery))
                drop_unplugged = getattr(self.core, "drop_unplugged", None)
                if usb_changed and callable(drop_unplugged):
                    # An unplugged dongle leaves the table at once; the scan of
                    # the remaining ones takes seconds and shows nothing new.
                    cached_discovery = drop_unplugged(cached_discovery)
                    usb_changed = bool(checker(cached_discovery))
            full = bool(
                not startup
                and (
                    usb_changed
                    or monitor_epoch - last_full_epoch
                    >= FULL_DISCOVERY_RECONCILE_INTERVALS
                )
            )
            if startup:
                discovery = self.core.discover(stable=False)
                startup_rows = tuple(self.core.startup_rows(discovery))
                self.startup_results.put(
                    StartupDiscoveryResult(token, discovery, startup_rows)
                )
                self.commands.put(Command("_STARTUP_DISCOVERY_READY", ()))
            else:
                discovery = self.core.discover() if full else cached_discovery
            assert discovery is not None
            rows = tuple(self.core.monitor(discovery))
            result = MonitorResult(
                token=token,
                full=full,
                discovery=discovery,
                rows=rows,
            )
        except Exception as error:
            result = MonitorResult(
                token=token,
                full=False,
                error=error,
                trace=traceback.format_exc(),
            )
        self.monitor_results.put(result)
        self.commands.put(Command("_MONITOR_READY", ()))

    def _apply_startup_discovery_results(self) -> None:
        while True:
            try:
                result = self.startup_results.get_nowait()
            except queue.Empty:
                break
            if result.token != self.monitor_token or self.discovery is not None:
                self.audit_event(
                    "native.startup_snapshot.discarded",
                    result_token=result.token,
                    current_token=self.monitor_token,
                )
                continue
            ordered = self._ordered_rows(result.rows)
            self.publish_snapshot(ordered, complete=False)
            self.audit_event(
                "native.startup_snapshot.sent",
                row_count=len(ordered),
            )

    def _start_periodic_monitor(self) -> None:
        if self.monitor_in_flight or self.stopping.is_set():
            return
        self.monitor_in_flight = True
        self.monitor_started_at = time.monotonic()
        self.monitor_stall_reported = False
        token = self.monitor_token
        self.monitor_thread = threading.Thread(
            target=self._periodic_monitor_worker,
            args=(
                token,
                self.discovery,
                self.monitor_epoch,
                self.last_full_discovery_epoch,
            ),
            name="coordinator2-passive-monitor",
            daemon=True,
        )
        self.monitor_thread.start()

    def _apply_periodic_monitor_results(self) -> None:
        while True:
            try:
                result = self.monitor_results.get_nowait()
            except queue.Empty:
                break
            self.monitor_in_flight = False
            self.monitor_started_at = 0.0
            self.monitor_stall_reported = False
            if result.token != self.monitor_token:
                self.audit_event(
                    "native.monitor.stale_result_discarded",
                    result_token=result.token,
                    current_token=self.monitor_token,
                )
                # Only the rows are stale: a radio event does not change the
                # device set. Keep the newest one and read its rows again.
                if (
                    result.error is None
                    and result.discovery is not None
                    and self.discovery is not None
                    and result.discovery is not self.discovery
                    and not self._usb_set_changed(result.discovery)
                ):
                    self.discovery = result.discovery
                    self.monitor_requested = True
                continue
            if result.error is None and result.discovery is not None:
                self.monitor_gate_skip_count = 0
                self._apply_monitor_success(
                    result.discovery,
                    result.rows,
                    full=result.full,
                )
                continue
            error = result.error or RuntimeError("periodic monitor failed")
            if isinstance(error, MonitorGateBusyError):
                self.monitor_gate_skip_count += 1
                self.audit_event(
                    "native.monitor.deferred",
                    level="WARNING",
                    consecutive=self.monitor_gate_skip_count,
                    error=str(error),
                )
                if (
                    self.monitor_busy_reported
                    or time.monotonic() - self.last_monitor_success_at < 10.0
                ):
                    continue
                self.monitor_busy_reported = True
                code = "MONITOR_BUSY"
            else:
                self.monitor_gate_skip_count = 0
                code = "MONITOR_REFRESH_FAILED"
            signature = f"{code}:{type(error).__name__}:{error}"
            if signature == self.monitor_error_reported_signature:
                continue
            self.monitor_error_reported_signature = signature
            self.emit_error("ERROR", "MONITOR", "", code, error)
            if self.audit is not None:
                self.audit.exception(
                    "native.monitor.error",
                    error,
                    trace=result.trace,
                )

    def _exclude_command_time_from_monitor_stall(self, started_at: float) -> None:
        """Do not classify intentional HID serialization as a monitor wedge.

        A passive monitor can already be waiting on the shared HID gate when a
        foreground mutation starts. Long group operations (notably UNPAIR_ALL)
        legitimately own that gate for several seconds. The monitor did not
        consume that time and must receive its full five-second execution
        budget after the command releases the gate.
        """

        elapsed = max(0.0, time.monotonic() - started_at)
        if not self.monitor_in_flight or self.monitor_started_at <= 0.0:
            return
        self.monitor_started_at += elapsed
        self.audit_event(
            "native.monitor.command_wait_excluded",
            command_elapsed_ms=round(elapsed * 1000.0, 3),
        )


    def _require(self, command: Command, count: int) -> tuple[str, ...]:
        if len(command.arguments) != count:
            raise ValueError(
                f"{command.name} requires {count} argument(s), "
                f"got {len(command.arguments)}"
            )
        return command.arguments

    @staticmethod
    def _require_device_uid(value: str, command_name: str) -> str:
        uid = value.strip().upper()
        if not uid:
            raise ValueError(f"{command_name} requires a non-empty device UID")
        return uid

    def _preview_optimization(self, include_fixed: bool) -> None:
        cached_discovery = self.discovery
        if cached_discovery is not None:
            # A failed check is not proof that the cache is current. Fall back
            # to a complete read-only discovery.
            if self._usb_set_changed(cached_discovery):
                cached_discovery = None
        plan = self.core.preview_optimization(
            include_fixed=include_fixed,
            discovery=cached_discovery,
        )
        token = str(self.next_plan_id)
        self.next_plan_id += 1
        self.optimization_plans.clear()
        self.optimization_plans[token] = (plan, include_fixed)
        assignments = tuple(getattr(plan, "assignments"))
        baseline = getattr(plan, "baseline")
        optimized = getattr(plan, "optimized")
        self.emit(
            "PLAN",
            token,
            1 if include_fixed else 0,
            len(getattr(plan, "fixed_radios")),
            int(getattr(baseline, "exact_pairs")),
            int(getattr(optimized, "exact_pairs")),
            sum(bool(item.changes_identity) for item in assignments),
            len(assignments),
        )
        for assignment in assignments:
            self.emit(
                "PLAN_ROW",
                token,
                assignment.physical_uid,
                assignment.original_serial,
                assignment.planned_watchman_id,
                _sequence(assignment.channels),
                assignment.sync_phase_us,
                1 if assignment.changes_identity else 0,
            )
        self.emit("PLAN_END", token)

    def _preview_hop_plan(self, command: Command) -> None:
        (mode_text,) = self._require(command, 1)
        mode = mode_text.strip().upper()
        if mode not in (HOP_PLAN_MODE_APPLY, HOP_PLAN_MODE_CLEAR):
            raise ValueError("hop-plan mode must be APPLY or CLEAR")
        preview = self.core.preview_hop_plan(mode)
        token = str(self.next_plan_id)
        self.next_plan_id += 1
        self.hop_plans.clear()
        self.hop_plans[token] = preview
        rows = tuple(preview.rows)
        self.emit(
            "HOP_PLAN",
            token,
            mode,
            len(rows),
            len(preview.writes),
            _sequence(preview.baseline_cost),
            _sequence(preview.planned_cost),
        )
        for row in rows:
            self.emit(
                "HOP_PLAN_ROW",
                token,
                row.uid,
                row.serial,
                row.usb_domain,
                row.phase_us,
                row.measured_anchor,
                row.stored_anchor,
                row.planned_anchor,
                row.action,
                row.state,
            )
        self.emit("HOP_PLAN_END", token)

    def _apply_hop_plan(self, command: Command) -> None:
        self._require_no_active_pairing(command.name)
        (token,) = self._require(command, 1)
        preview = self.hop_plans.get(token)
        if preview is None:
            raise ValueError("hop plan is absent or expired")
        try:
            self.core.apply_hop_plan(preview)
        finally:
            self.hop_plans.pop(token, None)


    def _remember_row_order(self, command: Command) -> None:
        if not command.arguments:
            raise ValueError("SET_ROW_ORDER requires at least one row key")
        remember = getattr(
            getattr(self.core, "settings", None),
            "remember_ui_row_order",
            None,
        )
        if not callable(remember):
            raise RuntimeError("backend settings do not support row ordering")
        remember(command.arguments)

    def _apply_optimization(self, command: Command) -> None:
        self._require_no_active_pairing(command.name)
        (token,) = self._require(command, 1)
        pending = self.optimization_plans.get(token)
        if pending is None:
            raise ValueError("optimization plan is absent or expired")
        plan, include_fixed = pending
        try:
            self.core.apply_optimization_and_sync(
                plan, include_fixed=include_fixed,
            )
        finally:
            self.optimization_plans.pop(token, None)

    def _unpair_receiver(self, uid: str) -> list[str]:
        failures: list[str] = []
        try:
            self._stop_pairing_session(uid, automatic=False)
        except Exception as error:
            failures.append(public_error_message(error))
        try:
            self.core.unpair(uid)
        except Exception as error:
            failures.append(public_error_message(error))
        else:
            self._mark_cached_receiver_unpaired(uid)
        return failures

    def _execute_pairing_group(
        self,
        command: Command,
    ) -> list[tuple[str, str]]:
        self._require(command, 0)
        discovery = self.discovery or self.core.discover()
        rows = self._ordered_rows(tuple(self.core.monitor(discovery)))
        # This selected-command monitor is authoritative.  Keep its complete
        # rows as the base for the lifecycle snapshot emitted below; otherwise
        # PAIR_ALL/UNPAIR_ALL can republish the preceding one-second cache and
        # briefly roll every unrelated receiver backward.  It also closes any
        # search whose tracker connected immediately before the group command.
        self.discovery = discovery
        self.last_rows = {row.uid: row for row in rows}
        self._finish_connected_pairings(rows)
        failures: list[tuple[str, str]] = []
        for row in rows:
            if command.name == "PAIR_ALL":
                if row.tracker_connected:
                    continue
                try:
                    self._start_pairing_session(row.uid)
                except Exception as error:
                    failures.append((row.uid, public_error_message(error)))
                continue
            failures.extend(
                (row.uid, message)
                for message in self._unpair_receiver(
                    row.uid,
                )
            )
        return failures

    def _complete_command(
        self,
        command: Command,
        group_failures: Sequence[tuple[str, str]],
    ) -> None:
        name = command.name
        if (
            name in ("PAIR", "PAIR_ALL", "UNPAIR", "UNPAIR_ALL")
            and self._publish_cached_radio_lifecycle_state()
        ):
            self.emit(
                "OK",
                name,
                command.request_id,
                f"committed_snapshot={self.snapshot_epoch}",
            )
        else:
            self.discovery = None
            try:
                # Publish the authoritative state before completing the request.
                # The native frontend therefore cannot unlock a control while it
                # is still displaying the pre-command snapshot.
                self.refresh(force=True)
            except Exception as error:
                # The radio operation itself has already completed and, where
                # applicable, passed firmware readback.  A failed UI refresh must
                # not turn that verified success into a false command failure.
                self.emit(
                    "OK",
                    name,
                    command.request_id,
                    "committed_without_snapshot",
                )
                self.emit_error(
                    "ERROR",
                    "MONITOR",
                    "",
                    "MONITOR_REFRESH_FAILED",
                    error,
                )
                if self.audit is not None:
                    self.audit.exception(
                        "native.command.commit_refresh_failed",
                        error,
                        trace=traceback.format_exc(),
                        command=name,
                        request_id=command.request_id,
                    )
            else:
                self.emit(
                    "OK",
                    name,
                    command.request_id,
                    f"committed_snapshot={self.snapshot_epoch}",
                )
        if group_failures:
            details = "; ".join(f"{uid}: {message}" for uid, message in group_failures)
            self.emit_error(
                "ERROR",
                "PAIRING_GROUP",
                "",
                "PARTIAL_FAILURE",
                details,
            )
            self.audit_event(
                "native.pairing.group_partial_failure",
                level="ERROR",
                command=name,
                failures=tuple(group_failures),
            )

    def execute(self, command: Command) -> None:
        name = command.name
        group_failures: list[tuple[str, str]] = []
        if name == "STOP":
            self._stop_all_pairing()
            self.stopping.set()
            self.emit("OK", name, command.request_id, "stopping")
            return
        if name == "SET_ROW_ORDER":
            self._remember_row_order(command)
            self.emit("OK", name, command.request_id, "completed")
            return
        elif name == "PREVIEW_OPTIMIZATION":
            (include_fixed_text,) = self._require(command, 1)
            self._preview_optimization(
                include_fixed_text.strip() in ("1", "TRUE", "YES")
            )
            # Preview is read-only and already emits the complete PLAN stream.
            # A second forced discover+monitor added seconds of HID traffic
            # without making the later transactional apply any safer.
            self.emit("OK", name, command.request_id, "preview_ready")
            return
        elif name == "APPLY_OPTIMIZATION":
            self._apply_optimization(command)
        elif name in ("OPTIMIZE_SELECTED", "RESET_SELECTED"):
            self._require_no_active_pairing(name)
            result = self.core.configure_selected(
                command.arguments, reset=name == "RESET_SELECTED",
                # A RadioProgress also names the stage, the CAT and the share done.
                progress=lambda message: self.emit("PROGRESS", name, command.request_id, message,
                                                   *getattr(message, "fields", ())),
            )
            if result["written"]:
                self._complete_command(command, ())
            else:
                # Nothing was written: the table already shows the truth.
                self.emit("OK", name, command.request_id, "unchanged")
            text = f"Done · CATs: {result['count']}."
            if result["changed_ids"]:
                text += " IDs changed; trackers may need to be paired again."
            self.emit("RESULT", name, command.request_id, text)
            return
        elif name == "DISCARD_OPTIMIZATION":
            (token,) = self._require(command, 1)
            self.optimization_plans.pop(token, None)
            self.emit("OK", name, command.request_id, "discarded")
            return
        elif name == "PREVIEW_HOP_PLAN":
            self._preview_hop_plan(command)
            # Read-only, like PREVIEW_OPTIMIZATION: the HOP_PLAN stream is the
            # whole answer and the apply path validates it again.
            self.emit("OK", name, command.request_id, "preview_ready")
            return
        elif name == "APPLY_HOP_PLAN":
            self._apply_hop_plan(command)
        elif name == "DISCARD_HOP_PLAN":
            (token,) = self._require(command, 1)
            self.hop_plans.pop(token, None)
            self.emit("OK", name, command.request_id, "discarded")
            return
        elif name in ("SYNC_ON", "SYNC_OFF"):
            self._require_no_active_pairing(name)
            self._require(command, 0)
            if name == "SYNC_ON":
                self.core.resync()
            else:
                self.core.disable_sync()
        elif name == "PAIR":
            (uid,) = self._require(command, 1)
            self._start_pairing_session(self._require_device_uid(uid, name))
        elif name == "UNPAIR":
            (uid,) = self._require(command, 1)
            uid = self._require_device_uid(uid, name)
            failures = self._unpair_receiver(uid)
            if failures:
                raise RuntimeError("; ".join(failures))
        elif name in ("PAIR_ALL", "UNPAIR_ALL"):
            group_failures = self._execute_pairing_group(command)
        else:
            raise ValueError(f"unknown command: {name}")

        self._complete_command(command, group_failures)

    def run(self) -> None:
        # Do this BEFORE starting read_stdin, not on the first optimisation.
        # NumPy's Windows native-DLL initialization can deadlock against a
        # concurrent blocked stdin PIPE read (numpy/numpy#24290).
        prepare_radio_planner()
        reader = threading.Thread(
            target=self.read_stdin,
            name="native-bridge-stdin",
            daemon=True,
        )
        reader.start()
        # Session identity is part of snapshot ordering even when diagnostic
        # logging is disabled.  A restarted backend begins generation 1 again;
        # the frontend distinguishes that valid new epoch from a stale frame
        # belonging to the retired process by this token.
        session_id = (
            self.audit.session_id
            if self.audit is not None
            else uuid.uuid4().hex
        )
        self.emit(
            "READY",
            PROTOCOL_VERSION,
            BRIDGE_BUILD,
            REQUIRED_UNIFIED_ABI,
            session_id,
        )
        self.audit_event(
            "native.bridge.ready",
            protocol_version=PROTOCOL_VERSION,
            build=BRIDGE_BUILD,
            session_id=session_id,
        )
        next_monitor = time.monotonic()
        next_pairing_probe = time.monotonic()
        while not self.stopping.is_set():
            now = time.monotonic()
            if self._motion_flush_at and now >= self._motion_flush_at:
                self._flush_motion()
            if (
                self.monitor_in_flight
                and not self.monitor_stall_reported
                and now - self.monitor_started_at >= 5.0
            ):
                self.monitor_stall_reported = True
                self.emit_error(
                    "FATAL",
                    "MONITOR",
                    "",
                    "MONITOR_STALLED",
                    "The passive monitor did not finish within 5 seconds",
                )
                self.audit_event(
                    "native.monitor.stalled",
                    level="ERROR",
                    stall_elapsed_ms=round(
                        (now - self.monitor_started_at) * 1000.0,
                        3,
                    ),
                )
                # A Python worker blocked in a Windows HID request cannot be
                # cancelled safely.  Retire this backend process so the native
                # host can start a fresh HID owner instead of freezing monitor
                # state permanently.
                self.stopping.set()
                break
            # Run due passive work before reading another command. Previously
            # these tasks ran only after queue.Empty, so a steady stream of UI
            # commands or HID link events could starve pairing expiry,
            # identity publication and the monitor indefinitely.
            try:
                identity_changed = self._process_identity_events()
            except Exception as error:
                identity_changed = False
                self.audit_event(
                    "native.tracker_identity.processing_failed",
                    level="ERROR",
                    error=str(error),
                )
            now = time.monotonic()
            if self.pairing_sessions and now >= next_pairing_probe:
                try:
                    self.pairing_tick()
                except Exception as error:
                    self.audit_event(
                        "native.pairing.tick_failed",
                        level="ERROR",
                        error=str(error),
                    )
                next_pairing_probe = (
                    time.monotonic() + self._pairing_probe_interval()
                )
            if identity_changed or self.monitor_requested:
                next_monitor = min(next_monitor, time.monotonic())
            now = time.monotonic()
            if now >= next_monitor:
                self.monitor_requested = False
                self._start_periodic_monitor()
                next_monitor = time.monotonic() + self.monitor_interval

            now = time.monotonic()
            wake_at = next_monitor
            if self.pairing_sessions:
                wake_at = min(wake_at, next_pairing_probe)
            if self._motion_flush_at:
                wake_at = min(wake_at, self._motion_flush_at)
            if self.monitor_requested or not self.identity_events.empty():
                wake_at = now
            timeout = max(0.0, wake_at - now)
            try:
                command = self.commands.get(timeout=timeout)
            except queue.Empty:
                continue
            try:
                if command.name == "_MONITOR_READY":
                    self._apply_periodic_monitor_results()
                    if self.monitor_requested:
                        next_monitor = min(next_monitor, time.monotonic())
                    continue
                if command.name == "_STARTUP_DISCOVERY_READY":
                    self._apply_startup_discovery_results()
                    continue
                if command.name == "_HID_LINK":
                    uid, value = self._require(command, 2)
                    self._apply_hid_link(uid, value)
                    continue
                if command.name == "_MOTION_DIRTY":
                    if not self._motion_flush_at:
                        self._motion_flush_at = (
                            time.monotonic() + MOTION_BATCH_INTERVAL_SECONDS
                        )
                    continue
                self.emit("BEGIN", command.name, command.request_id)
                self.audit_event(
                    "native.command.started",
                    command=command.name,
                    request_id=command.request_id,
                    arguments=command.arguments,
                )
                command_started_at = time.monotonic()
                try:
                    self.execute(command)
                finally:
                    self._exclude_command_time_from_monitor_stall(
                        command_started_at
                    )
                self.audit_event(
                    "native.command.completed",
                    command=command.name,
                )
            except Exception as error:
                self.emit_error(
                    "ERROR",
                    command.name,
                    command.request_id,
                    "COMMAND_FAILED",
                    error,
                )
                if self.audit is not None:
                    self.audit.exception(
                        "native.command.error",
                        error,
                        trace=traceback.format_exc(),
                        command=command.name,
                        request_id=command.request_id,
                        arguments=command.arguments,
                    )
            next_monitor = min(
                next_monitor,
                time.monotonic() + self.monitor_interval,
            )
        self._flush_motion()
        self.core.request_shutdown()
        monitor_thread = self.monitor_thread
        if monitor_thread is not None and monitor_thread.is_alive():
            monitor_thread.join(timeout=2.0)


def main() -> int:
    # A direct user launch is not an application mode. Exit silently before
    # creating the singleton, audit log, HID API or any worker thread.
    if not _is_internal_child_launch():
        return 64
    diagnostics_enabled = tuple(sys.argv[1:]) == (
        INTERNAL_CHILD_ARGUMENT,
        DIAGNOSTICS_ARGUMENT,
    )
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(
        encoding="utf-8",
        errors="backslashreplace",
        newline="\n",
        write_through=True,
    )
    audit: CoordinatorAuditLog | None = None
    core: Coordinator2Core | None = None
    motion_monitor: ImuMotionMonitor | None = None
    instance_guard: BackendInstanceGuard | None = None
    try:
        instance_guard = BackendInstanceGuard()
        if diagnostics_enabled:
            from watchman_coordinator2_log import CoordinatorAuditLog

            audit = CoordinatorAuditLog(
                app_version=BRIDGE_BUILD,
                firmware_abi=REQUIRED_UNIFIED_ABI,
            )
        core = Coordinator2Core(
            audit=audit,
        )
        bridge = NativeBridge(core, audit)
        motion_monitor = ImuMotionMonitor(
            core.api,
            bridge.publish_motion,
            publish_link=bridge.queue_hid_link,
            audit=audit,
        )
        bridge.motion_monitor = motion_monitor
        bridge.run()
        return 0
    except BaseException as error:
        line = "\t".join(
            encode(field)
            for field in (
                "FATAL",
                "BACKEND",
                "",
                "BACKEND_FATAL",
                "",
                public_error_message(error),
            )
        )
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        if audit is not None:
            audit.exception(
                "native.bridge.fatal",
                error,
                trace=traceback.format_exc(),
            )
        return 1
    finally:
        if motion_monitor is not None:
            motion_monitor.close()
        if core is not None:
            try:
                core.request_shutdown()
            except BaseException as error:
                if audit is not None:
                    audit.exception(
                        "native.bridge.shutdown_error",
                        error,
                        trace=traceback.format_exc(),
                    )
        if audit is not None:
            audit.event("native.bridge.closed")
            audit.close(timeout=0.5)
        if instance_guard is not None:
            instance_guard.close()


if __name__ == "__main__":
    raise SystemExit(main())
