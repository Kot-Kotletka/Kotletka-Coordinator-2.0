#!/usr/bin/env python3
"""Low-cost, read-only motion observer for Watchman HID input reports.

The observer opens the normal Watchman input collection with a shared,
overlapped GENERIC_READ handle. Windows gives each open HID file its own input
queue, so this code neither consumes SteamVR's reports nor sends any command
to the receiver. No receiver or tracker firmware hook is involved.
"""

from __future__ import annotations

import ctypes
import math
import struct
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Sequence

from ctypes import wintypes

from watchman_hid_stream import (
    ERROR_IO_PENDING,
    ERROR_OPERATION_ABORTED,
    REPORT_ONE_SLOT,
    REPORT_TWO_SLOTS,
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
    OverlappedReader,
)
from watchman_manager_cli import HidDevice, WindowsHid


ImuSample = tuple[tuple[int, int, int], tuple[int, int, int]]


@dataclass(frozen=True, slots=True)
class MotionReading:
    """One receiver's current motion target in the inclusive range 0..1000."""

    uid: str
    target: int


@dataclass(frozen=True, slots=True)
class LinkReading:
    """One receiver's passive HID-link state.

    ``connected`` is ``None`` only when the observer itself is unavailable;
    callers can then fall back to their slower packet-counter diagnostic.
    """

    uid: str
    connected: bool | None


class MotionDetector:
    """Convert Watchman IMU samples into a 100-ms RMS motion target."""

    MAX_SAMPLE_GAP_SECONDS = 0.500
    RMS_WINDOW_SECONDS = 0.100
    ACCEL_DELTA_THRESHOLD = 150.0
    GYRO_THRESHOLD = 500.0
    RESPONSE_GAIN = 0.75
    TARGET_MAXIMUM = 1000

    def __init__(self) -> None:
        self._previous_accel: tuple[int, int, int] | None = None
        self._last_timestamp: float | None = None
        self._signal_squares: deque[tuple[float, float]] = deque()
        self._signal_square_sum = 0.0

    def reset(self) -> None:
        self._previous_accel = None
        self._last_timestamp = None
        self._signal_squares.clear()
        self._signal_square_sum = 0.0

    def _sample_signal(
        self,
        accel: tuple[int, int, int],
        gyro: tuple[int, int, int],
    ) -> float:
        accel_delta = 0.0
        if self._previous_accel is not None:
            accel_delta = math.sqrt(sum(
                (accel[index] - self._previous_accel[index]) ** 2
                for index in range(3)
            ))
        self._previous_accel = accel
        gyro_magnitude = math.sqrt(sum(value * value for value in gyro))
        return max(
            accel_delta / self.ACCEL_DELTA_THRESHOLD,
            gyro_magnitude / self.GYRO_THRESHOLD,
        )

    def _smoothed_target(
        self,
        timestamp: float,
        signals: Sequence[float],
    ) -> int:
        for signal in signals:
            signal_square = signal * signal
            self._signal_squares.append((timestamp, signal_square))
            self._signal_square_sum += signal_square
        cutoff = timestamp - self.RMS_WINDOW_SECONDS
        while self._signal_squares and self._signal_squares[0][0] <= cutoff:
            _, expired = self._signal_squares.popleft()
            self._signal_square_sum -= expired

        if not self._signal_squares:
            return 0

        rms_signal = math.sqrt(max(
            0.0,
            self._signal_square_sum / len(self._signal_squares),
        ))
        if rms_signal <= 1.0:
            return 0
        normalized = 1.0 - math.exp(
            -self.RESPONSE_GAIN * (rms_signal - 1.0),
        )
        return int(round(
            min(1.0, max(0.0, normalized)) * self.TARGET_MAXIMUM,
        ))

    def observe_report(
        self,
        timestamp: float,
        samples: Sequence[ImuSample],
    ) -> MotionReading:
        if (
            self._last_timestamp is not None
            and timestamp - self._last_timestamp > self.MAX_SAMPLE_GAP_SECONDS
        ):
            self.reset()
        self._last_timestamp = timestamp

        # A report commonly carries two consecutive slots. Add both to the
        # same time window but publish one target for the complete report.
        signals = tuple(
            self._sample_signal(accel, gyro)
            for accel, gyro in samples
        )
        return MotionReading(
            "",
            self._smoothed_target(timestamp, signals),
        )

    def observe(
        self,
        timestamp: float,
        accel: tuple[int, int, int],
        gyro: tuple[int, int, int],
    ) -> MotionReading:
        """Convenience wrapper used by deterministic detector tests."""

        return self.observe_report(timestamp, ((accel, gyro),))


def decode_imu_samples(report: bytes) -> tuple[ImuSample, ...]:
    """Return (accel, gyro) tuples without allocating WatchmanSlot objects."""

    if not report:
        return ()
    if report[0] == REPORT_ONE_SLOT:
        slot_offsets = (1,)
    elif report[0] == REPORT_TWO_SLOTS:
        slot_offsets = (1, 30)
    else:
        return ()

    result: list[ImuSample] = []
    for slot_offset in slot_offsets:
        # slot[1] is size; payload starts at slot[3]. Watchman v2 IMU is flags
        # + timestamp remainder + accel XYZ + gyro XYZ.
        if slot_offset + 17 > len(report):
            continue
        size_field = report[slot_offset + 1]
        flags = report[slot_offset + 3]
        if size_field < 15 or not (flags & 0x80):
            continue
        values = struct.unpack_from("<hhhhhh", report, slot_offset + 5)
        result.append((values[0:3], values[3:6]))
    return tuple(result)


@dataclass(slots=True)
class _MotionWorker:
    uid: str
    serial: str
    device: HidDevice
    stop_event: threading.Event
    detector: MotionDetector = field(default_factory=MotionDetector)
    thread: threading.Thread | None = None
    error: str = ""
    started_at: float = 0.0
    last_sample_at: float = 0.0
    last_target: int = 0
    last_published_target: int | None = None
    last_published_link: bool | None = None
    proved_healthy: bool = False


class ImuMotionMonitor:
    """Maintain read-only IMU workers and publish per-receiver target changes."""

    WAIT_MILLISECONDS = 100
    SAMPLE_SECONDS = 0.020
    SILENCE_RELEASE_SECONDS = 0.100
    LINK_SILENCE_SECONDS = 0.500
    RETRY_INITIAL_SECONDS = 1.0
    RETRY_MAXIMUM_SECONDS = 30.0

    def __init__(
        self,
        api: WindowsHid,
        publish: Callable[[MotionReading], None],
        *,
        publish_link: Callable[[LinkReading], None] | None = None,
        audit: object | None = None,
    ) -> None:
        self.api = api
        self.publish = publish
        self.publish_link = publish_link
        self.audit = audit
        self.lock = threading.RLock()
        self.workers: dict[str, _MotionWorker] = {}
        self.retry_after: dict[str, float] = {}
        self.retry_attempts: dict[str, int] = {}
        self.closed = threading.Event()

    def _audit_event(self, name: str, **details: object) -> None:
        if self.audit is not None:
            self.audit.event(name, **details)

    def _schedule_worker_retry(self, worker: _MotionWorker) -> float:
        """Back off a persistently unavailable HID collection per receiver."""

        with self.lock:
            if (
                self.closed.is_set()
                or worker.stop_event.is_set()
                or self.workers.get(worker.uid) is not worker
            ):
                return 0.0
            attempts = self.retry_attempts.get(worker.uid, 0) + 1
            self.retry_attempts[worker.uid] = attempts
            delay = min(
                self.RETRY_MAXIMUM_SECONDS,
                self.RETRY_INITIAL_SECONDS * (2 ** min(attempts - 1, 5)),
            )
            self.retry_after[worker.uid] = time.monotonic() + delay
            return delay

    def _mark_worker_healthy(self, worker: _MotionWorker) -> None:
        """Reset retry history after the replacement handle proves activity."""

        if worker.proved_healthy:
            return
        with self.lock:
            if self.workers.get(worker.uid) is not worker:
                return
            worker.proved_healthy = True
            self.retry_after.pop(worker.uid, None)
            self.retry_attempts.pop(worker.uid, None)

    def _publish_target(
        self,
        worker: _MotionWorker,
        target: int,
        *,
        allow_detached: bool = False,
        force: bool = False,
        reason: str = "sample",
    ) -> None:
        target = max(0, min(MotionDetector.TARGET_MAXIMUM, int(target)))
        with self.lock:
            if not allow_detached and self.workers.get(worker.uid) is not worker:
                return
            previous = worker.last_published_target
            if not force and previous == target:
                return
            worker.last_published_target = target

        if previous is not None and (previous == 0) != (target == 0):
            self._audit_event(
                "motion.activity.changed",
                uid=worker.uid,
                serial=worker.serial,
                active=target > 0,
                target=target,
                reason=reason,
            )
        try:
            self.publish(MotionReading(worker.uid, target))
        except Exception as caught:
            if self.audit is not None:
                self.audit.exception(
                    "motion.publish.error",
                    caught,
                    trace=traceback.format_exc(),
                    uid=worker.uid,
                    target=target,
                )

    def _publish_link_state(
        self,
        worker: _MotionWorker,
        connected: bool | None,
        *,
        allow_detached: bool = False,
        force: bool = False,
        reason: str = "sample",
    ) -> None:
        """Publish only link transitions, never one event per HID report."""

        with self.lock:
            if not allow_detached and self.workers.get(worker.uid) is not worker:
                return
            previous = worker.last_published_link
            if not force and previous is connected:
                return
            worker.last_published_link = connected

        self._audit_event(
            "tracker.hid_link.changed",
            uid=worker.uid,
            serial=worker.serial,
            connected=connected,
            reason=reason,
            silence_threshold_ms=round(self.LINK_SILENCE_SECONDS * 1000.0),
        )
        if self.publish_link is None:
            return
        try:
            self.publish_link(LinkReading(worker.uid, connected))
        except Exception as caught:
            if self.audit is not None:
                self.audit.exception(
                    "tracker.hid_link.publish_error",
                    caught,
                    trace=traceback.format_exc(),
                    uid=worker.uid,
                    connected=connected,
                )

    def update_receivers(
        self,
        receivers: dict[str, tuple[str, HidDevice]],
    ) -> None:
        desired = {
            uid.strip().upper(): (serial.strip().upper(), device)
            for uid, (serial, device) in receivers.items()
            if uid and device.input_report_bytes >= 30
        }
        detached: list[_MotionWorker] = []
        added: list[_MotionWorker] = []
        now = time.monotonic()
        with self.lock:
            if self.closed.is_set():
                return
            for stale_uid in tuple(self.retry_after):
                if stale_uid not in desired:
                    self.retry_after.pop(stale_uid, None)
                    self.retry_attempts.pop(stale_uid, None)
            for uid, worker in tuple(self.workers.items()):
                current = desired.get(uid)
                changed = bool(
                    current is None
                    or current[0] != worker.serial
                    or current[1].path != worker.device.path
                )
                stopped = bool(
                    worker.thread is not None and not worker.thread.is_alive()
                )
                if changed or stopped:
                    worker.stop_event.set()
                    self.workers.pop(uid, None)
                    detached.append(worker)
                    if changed:
                        # A new HID path is a new device lifetime. Do not make
                        # it inherit the failure history of the stale handle.
                        self.retry_after.pop(uid, None)
                        self.retry_attempts.pop(uid, None)
            for uid, (serial, device) in desired.items():
                if uid in self.workers:
                    continue
                if now < self.retry_after.get(uid, 0.0):
                    continue
                worker = _MotionWorker(
                    uid=uid,
                    serial=serial,
                    device=device,
                    stop_event=threading.Event(),
                )
                worker.thread = threading.Thread(
                    target=self._run_worker,
                    args=(worker,),
                    name=f"watchman-imu-{uid}",
                    daemon=True,
                )
                self.workers[uid] = worker
                added.append(worker)
        for worker in detached:
            self._publish_link_state(
                worker,
                None,
                allow_detached=True,
                force=True,
                reason="receiver_removed",
            )
            if worker.uid not in desired:
                self._publish_target(
                    worker,
                    0,
                    allow_detached=True,
                    reason="receiver_removed",
                )
        for worker in added:
            # Remove an old authoritative state before the replacement HID
            # handle proves either activity or 500 ms of silence.
            self._publish_link_state(
                worker,
                None,
                force=True,
                reason="observer_started",
            )
            # Reset an old frontend intensity before a replacement worker can
            # publish its first fresh sample for the same UID.
            self._publish_target(
                worker,
                0,
                force=True,
                reason="observer_started",
            )
            assert worker.thread is not None
            worker.thread.start()

    def _release_silent_worker(self, worker: _MotionWorker) -> None:
        if (
            worker.last_target > 0
            and worker.last_sample_at > 0.0
            and time.monotonic() - worker.last_sample_at
            >= self.SILENCE_RELEASE_SECONDS
        ):
            worker.last_target = 0
            self._publish_target(worker, 0, reason="input_silence")

    def _update_silent_link(self, worker: _MotionWorker) -> None:
        reference = worker.last_sample_at or worker.started_at
        if (
            reference > 0.0
            and time.monotonic() - reference >= self.LINK_SILENCE_SECONDS
        ):
            self._publish_link_state(
                worker,
                False,
                reason="input_silence",
            )

    @staticmethod
    def _read_completed_after_timeout(reader: OverlappedReader, event: int) -> bool:
        """Close the scheduler race between a timed wait and link silence.

        ``WaitForSingleObject`` may time out in the kernel and return to a
        Python thread that is not scheduled until much later.  The pending
        HID read can complete during that gap.  Rechecking the event before
        publishing silence prevents a completed packet from producing a
        transient false disconnect followed immediately by reconnect.
        """

        recheck = reader.kernel32.WaitForSingleObject(event, 0)
        if recheck == WAIT_OBJECT_0:
            return True
        if recheck == WAIT_TIMEOUT:
            return False
        raise OSError(int(recheck), "WaitForSingleObject recheck failed")

    def _run_worker(self, worker: _MotionWorker) -> None:
        reader = OverlappedReader(self.api)
        handle: int | None = None
        event: int | None = None
        self._audit_event(
            "motion.observer.begin",
            uid=worker.uid,
            serial=worker.serial,
            path=worker.device.path,
        )
        try:
            handle, event, overlapped = reader.open(worker.device)
            worker.started_at = time.monotonic()
            buffer = (
                ctypes.c_ubyte * max(1, worker.device.input_report_bytes)
            )()
            while not worker.stop_event.is_set() and not self.closed.is_set():
                # Drop only this observer handle's backlog and take a fresh
                # report at 50 Hz. SteamVR owns a separate HID file queue.
                if not reader.api.hid.HidD_FlushQueue(handle):
                    raise OSError(
                        ctypes.get_last_error(), "IMU HID queue flush failed",
                    )
                if not reader.kernel32.ResetEvent(event):
                    raise OSError(ctypes.get_last_error(), "ResetEvent failed")
                immediate = reader.kernel32.ReadFile(
                    handle,
                    buffer,
                    worker.device.input_report_bytes,
                    None,
                    ctypes.byref(overlapped),
                )
                if not immediate and ctypes.get_last_error() != ERROR_IO_PENDING:
                    raise OSError(
                        ctypes.get_last_error(), "IMU overlapped ReadFile failed",
                    )
                while not immediate:
                    wait = reader.kernel32.WaitForSingleObject(
                        event, self.WAIT_MILLISECONDS,
                    )
                    if worker.stop_event.is_set() or self.closed.is_set():
                        reader.kernel32.CancelIoEx(handle, ctypes.byref(overlapped))
                        reader.kernel32.WaitForSingleObject(event, 1000)
                        return
                    if wait == WAIT_OBJECT_0:
                        break
                    if wait == WAIT_TIMEOUT:
                        if self._read_completed_after_timeout(reader, event):
                            break
                        self._release_silent_worker(worker)
                        self._update_silent_link(worker)
                        continue
                    raise OSError(int(wait), "WaitForSingleObject failed")
                transferred = wintypes.DWORD()
                if not reader.kernel32.GetOverlappedResult(
                    handle,
                    ctypes.byref(overlapped),
                    ctypes.byref(transferred),
                    False,
                ):
                    error = ctypes.get_last_error()
                    if error == ERROR_OPERATION_ABORTED and (
                        worker.stop_event.is_set() or self.closed.is_set()
                    ):
                        return
                    raise OSError(error, "IMU GetOverlappedResult failed")
                report = bytes(buffer[: transferred.value])
                self._mark_worker_healthy(worker)
                samples = decode_imu_samples(report)
                if samples:
                    timestamp = time.monotonic()
                    worker.last_sample_at = timestamp
                    self._publish_link_state(worker, True)
                    reading = worker.detector.observe_report(timestamp, samples)
                    worker.last_target = reading.target
                    self._publish_target(worker, reading.target)
                else:
                    self._release_silent_worker(worker)
                    self._update_silent_link(worker)
                worker.stop_event.wait(self.SAMPLE_SECONDS)
        except Exception as caught:
            worker.error = str(caught)
            retry_seconds = self._schedule_worker_retry(worker)
            if self.audit is not None:
                self.audit.exception(
                    "motion.observer.error",
                    caught,
                    trace=traceback.format_exc(),
                    uid=worker.uid,
                    serial=worker.serial,
                    path=worker.device.path,
                    retry_seconds=retry_seconds,
                )
        finally:
            self._publish_link_state(
                worker,
                None,
                allow_detached=True,
                force=True,
                reason="observer_stopped",
            )
            self._publish_target(
                worker,
                0,
                reason="observer_stopped",
            )
            if handle is not None:
                reader.kernel32.CancelIoEx(handle, None)
                reader.kernel32.CloseHandle(handle)
            if event is not None:
                reader.kernel32.CloseHandle(event)
            self._audit_event(
                "motion.observer.end",
                uid=worker.uid,
                serial=worker.serial,
                error=worker.error,
            )

    def close(self) -> None:
        self.closed.set()
        with self.lock:
            workers = tuple(self.workers.values())
            for worker in workers:
                worker.stop_event.set()
        for worker in workers:
            if worker.thread is not None:
                worker.thread.join(timeout=1.0)
        with self.lock:
            self.workers.clear()
            self.retry_after.clear()
            self.retry_attempts.clear()
