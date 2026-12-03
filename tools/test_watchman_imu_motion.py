#!/usr/bin/env python3
from __future__ import annotations

import math
import struct
import threading
import time
from types import SimpleNamespace
from unittest import mock

from watchman_imu_motion import (
    ImuMotionMonitor,
    LinkReading,
    MotionDetector,
    _MotionWorker,
    decode_imu_samples,
)
from watchman_hid_stream import WAIT_OBJECT_0, WAIT_TIMEOUT


def make_report(
    *samples: tuple[tuple[int, int, int], tuple[int, int, int]],
) -> bytes:
    if len(samples) not in (1, 2):
        raise ValueError("a Watchman report carries one or two slots")
    report = bytearray(59)
    report[0] = 0x23 if len(samples) == 1 else 0x24
    for slot_offset, (accel, gyro) in zip((1, 30), samples):
        report[slot_offset + 1] = 15
        report[slot_offset + 3] = 0xE8
        report[slot_offset + 4] = 0x42
        struct.pack_into("<hhhhhh", report, slot_offset + 5, *(accel + gyro))
    return bytes(report)


def test_decodes_stock_watchman_imu_order() -> None:
    first = ((-4096, 12, -3), (7, -8, 9))
    second = ((-3900, -20, 6), (-11, 13, -15))
    assert decode_imu_samples(make_report(first)) == (first,)
    assert decode_imu_samples(make_report(first, second)) == (first, second)


def test_static_tracker_stays_at_zero() -> None:
    detector = MotionDetector()
    reading = None
    for index in range(250):
        noise = (index % 3) - 1
        reading = detector.observe(
            index / 250.0,
            (-4096 + noise, noise, -noise),
            (10 + noise, -8, 6),
        )
    assert reading is not None
    assert reading.target == 0


def test_response_curve_is_continuous_and_bounded() -> None:
    detector = MotionDetector()
    detector.observe(0.0, (-4096, 0, 0), (0, 0, 0))

    threshold = detector.observe(0.004, (-3946, 0, 0), (0, 0, 0))
    assert threshold.target == 0

    ratio_two = detector.observe(0.008, (-3946, 0, 0), (1000, 0, 0))
    rms_signal = math.sqrt((0.0**2 + 1.0**2 + 2.0**2) / 3.0)
    expected = round((1.0 - math.exp(-0.75 * (rms_signal - 1.0))) * 1000.0)
    assert ratio_two.target == expected

    saturated = detector.observe(0.012, (12000, 8000, -6000), (32000, 0, 0))
    assert 990 <= saturated.target <= 1000


def test_two_slots_publish_one_maximum_target() -> None:
    detector = MotionDetector()
    detector.observe_report(
        0.0,
        (((-4096, 0, 0), (0, 0, 0)),),
    )
    combined = detector.observe_report(
        0.020,
        (
            ((-3396, 300, 0), (2500, -1800, 900)),
            ((-4096, 0, 0), (8, -6, 5)),
        ),
    )
    assert combined.target > 900

    # A single calm report does not erase energy still inside the 100-ms
    # window, so isolated slot-to-slot zeroes cannot blink the UI off.
    calm = detector.observe_report(
        0.040,
        (
            ((-4096, 0, 0), (8, -6, 5)),
            ((-4096, 0, 0), (8, -6, 5)),
        ),
    )
    assert calm.target > 0
    for timestamp in (0.060, 0.080, 0.100, 0.121):
        calm = detector.observe_report(
            timestamp,
            (((-4096, 0, 0), (8, -6, 5)),),
        )
    assert calm.target == 0


def test_rms_window_retains_a_spike_for_one_hundred_milliseconds() -> None:
    detector = MotionDetector()
    detector.observe(0.000, (-4096, 0, 0), (0, 0, 0))
    spike = detector.observe(0.020, (-4096, 0, 0), (2000, 0, 0))
    assert spike.target > 0

    reading = spike
    for timestamp in (0.040, 0.060, 0.080, 0.100, 0.119):
        reading = detector.observe(timestamp, (-4096, 0, 0), (0, 0, 0))
    assert reading.target > 0

    expired = detector.observe(0.121, (-4096, 0, 0), (0, 0, 0))
    assert expired.target == 0


def test_long_gap_resets_acceleration_baseline() -> None:
    detector = MotionDetector()
    detector.observe(0.0, (-4096, 0, 0), (0, 0, 0))
    after_gap = detector.observe(1.0, (4096, 0, 0), (0, 0, 0))
    assert after_gap.target == 0


def test_publisher_preserves_every_changed_smoothed_target() -> None:
    published = []
    monitor = ImuMotionMonitor(None, published.append)  # type: ignore[arg-type]
    worker = _MotionWorker(
        uid="CAT-A",
        serial="CAT-A",
        device=SimpleNamespace(),  # type: ignore[arg-type]
        stop_event=threading.Event(),
    )
    monitor.workers[worker.uid] = worker
    monitor._publish_target(worker, 500)
    monitor._publish_target(worker, 502)
    monitor._publish_target(worker, 510)
    monitor._publish_target(worker, 0)
    assert [(item.uid, item.target) for item in published] == [
        ("CAT-A", 500),
        ("CAT-A", 502),
        ("CAT-A", 510),
        ("CAT-A", 0),
    ]


def test_silent_input_releases_the_last_positive_target_once() -> None:
    published = []
    monitor = ImuMotionMonitor(None, published.append)  # type: ignore[arg-type]
    worker = _MotionWorker(
        uid="CAT-A",
        serial="CAT-A",
        device=SimpleNamespace(),  # type: ignore[arg-type]
        stop_event=threading.Event(),
        last_sample_at=time.monotonic() - 1.0,
        last_target=700,
        last_published_target=700,
    )
    monitor.workers[worker.uid] = worker

    monitor._release_silent_worker(worker)
    monitor._release_silent_worker(worker)

    assert worker.last_target == 0
    assert [(item.uid, item.target) for item in published] == [("CAT-A", 0)]


def test_hid_link_uses_half_second_silence_and_publishes_only_transitions() -> None:
    links: list[LinkReading] = []
    monitor = ImuMotionMonitor(  # type: ignore[arg-type]
        None,
        lambda _reading: None,
        publish_link=links.append,
    )
    worker = _MotionWorker(
        uid="CAT-A",
        serial="CAT-A",
        device=SimpleNamespace(),  # type: ignore[arg-type]
        stop_event=threading.Event(),
        started_at=99.0,
    )
    monitor.workers[worker.uid] = worker

    with mock.patch("watchman_imu_motion.time.monotonic", return_value=99.499):
        monitor._update_silent_link(worker)
    assert links == []

    with mock.patch("watchman_imu_motion.time.monotonic", return_value=99.5):
        monitor._update_silent_link(worker)
        monitor._update_silent_link(worker)
    assert links == [LinkReading("CAT-A", False)]

    monitor._publish_link_state(worker, True)
    monitor._publish_link_state(worker, True)
    assert links == [
        LinkReading("CAT-A", False),
        LinkReading("CAT-A", True),
    ]


def test_timed_out_wait_rechecks_a_packet_completed_before_python_resumes() -> None:
    signaled_reader = SimpleNamespace(
        kernel32=SimpleNamespace(
            WaitForSingleObject=mock.Mock(return_value=WAIT_OBJECT_0),
        ),
    )
    assert ImuMotionMonitor._read_completed_after_timeout(
        signaled_reader, 123,
    )
    signaled_reader.kernel32.WaitForSingleObject.assert_called_once_with(123, 0)

    pending_reader = SimpleNamespace(
        kernel32=SimpleNamespace(
            WaitForSingleObject=mock.Mock(return_value=WAIT_TIMEOUT),
        ),
    )
    assert not ImuMotionMonitor._read_completed_after_timeout(
        pending_reader, 456,
    )
    pending_reader.kernel32.WaitForSingleObject.assert_called_once_with(456, 0)


def test_failed_imu_handle_uses_bounded_backoff_and_success_resets_it() -> None:
    monitor = ImuMotionMonitor(None, lambda _reading: None)  # type: ignore[arg-type]
    device = SimpleNamespace(path="HID-A")
    first = _MotionWorker(
        uid="CAT-A",
        serial="CAT-A",
        device=device,  # type: ignore[arg-type]
        stop_event=threading.Event(),
    )
    monitor.workers[first.uid] = first
    with mock.patch("watchman_imu_motion.time.monotonic", return_value=100.0):
        assert monitor._schedule_worker_retry(first) == 1.0
    assert monitor.retry_after[first.uid] == 101.0

    second = _MotionWorker(
        uid="CAT-A",
        serial="CAT-A",
        device=device,  # type: ignore[arg-type]
        stop_event=threading.Event(),
    )
    monitor.workers[second.uid] = second
    with mock.patch("watchman_imu_motion.time.monotonic", return_value=200.0):
        assert monitor._schedule_worker_retry(second) == 2.0
    assert monitor.retry_after[second.uid] == 202.0

    monitor._mark_worker_healthy(second)
    assert second.uid not in monitor.retry_after
    assert second.uid not in monitor.retry_attempts

    third = _MotionWorker(
        uid="CAT-A",
        serial="CAT-A",
        device=device,  # type: ignore[arg-type]
        stop_event=threading.Event(),
    )
    monitor.workers[third.uid] = third
    with mock.patch("watchman_imu_motion.time.monotonic", return_value=300.0):
        assert monitor._schedule_worker_retry(third) == 1.0


def main() -> None:
    test_decodes_stock_watchman_imu_order()
    test_static_tracker_stays_at_zero()
    test_response_curve_is_continuous_and_bounded()
    test_two_slots_publish_one_maximum_target()
    test_rms_window_retains_a_spike_for_one_hundred_milliseconds()
    test_long_gap_resets_acceleration_baseline()
    test_publisher_preserves_every_changed_smoothed_target()
    test_silent_input_releases_the_last_positive_target_once()
    test_hid_link_uses_half_second_silence_and_publishes_only_transitions()
    test_timed_out_wait_rechecks_a_packet_completed_before_python_resumes()
    test_failed_imu_handle_uses_bounded_backoff_and_success_resets_it()
    print("PASS read-only Watchman IMU decoder and continuous motion target")


if __name__ == "__main__":
    main()
