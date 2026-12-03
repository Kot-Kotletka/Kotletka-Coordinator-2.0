#!/usr/bin/env python3
"""Offline parser tests for manager and v0.7 diagnostic reports."""

from __future__ import annotations

import ctypes
import struct
import threading
import time
from types import SimpleNamespace
from unittest import mock

import watchman_manager_cli as manager_cli

from watchman_manager_cli import (
    CMD_HOP_COUNTERS,
    CMD_UNIFIED,
    CMD_PRIMARY_RSSI,
    CMD_PAIRING_DIAG,
    CMD_USB_SYNC,
    CMD_VALVE_PAIRING,
    CMD_VALVE_UNPAIR,
    HOP_COUNTERS_MAGIC,
    UNIFIED_BOARD_BARE,
    UNIFIED_ROLE_PRIMARY,
    UNIFIED_ROLE_SHADOW,
    UNIFIED_CONTROL_MAGIC,
    USB_SYNC_V2_MAGIC,
    REPORT_ID,
    HidDevice,
    HopCountersDelta,
    WindowsHid,
    parse_hop_counters,
    parse_unified_control,
    parse_usb_sof_sync,
    set_valve_pairing,
    set_unified_persistent_dog_target,
    set_unified_persistent_sync,
    wait_for_unified_role_reenumeration,
    wipe_valve_pairing,
)


def test_feature_transactions_are_serialized_per_hid_path() -> None:
    api = WindowsHid.__new__(WindowsHid)
    api._feature_locks_guard = threading.Lock()
    api._feature_locks = {}
    counter_lock = threading.Lock()
    start = threading.Barrier(4)
    active = 0
    maximum_active = 0
    failures: list[BaseException] = []

    class FakeHid:
        @staticmethod
        def HidD_SetFeature(_handle: int, _buffer: object, _length: int) -> int:
            nonlocal active, maximum_active
            with counter_lock:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.02)
            return 1

        @staticmethod
        def HidD_GetFeature(_handle: int, _buffer: object, _length: int) -> int:
            nonlocal active
            time.sleep(0.01)
            with counter_lock:
                active -= 1
            return 1

    api.hid = FakeHid()
    api.kernel32 = SimpleNamespace(CloseHandle=lambda _handle: 1)
    api._open = lambda _path, _access: 1

    def worker(command: int) -> None:
        try:
            start.wait()
            api.feature_transaction(device(), command)
        except BaseException as error:
            failures.append(error)

    threads = tuple(
        threading.Thread(target=worker, args=(command,))
        for command in (CMD_UNIFIED, CMD_PRIMARY_RSSI, CMD_PAIRING_DIAG)
    )
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(2.0)

    assert not failures
    assert all(not thread.is_alive() for thread in threads)
    assert maximum_active == 1
    assert active == 0


def test_feature_queue_timeout_never_waits_forever_behind_stuck_owner() -> None:
    api = WindowsHid.__new__(WindowsHid)
    api._feature_locks_guard = threading.Lock()
    api._feature_locks = {}
    api.feature_lock_timeout_seconds = 0.05
    api._audit_sink = None
    selected = device()
    lock = api._feature_lock(selected.path)
    acquired = threading.Event()
    release = threading.Event()

    def owner() -> None:
        lock.acquire()
        acquired.set()
        release.wait(1.0)
        lock.release()

    thread = threading.Thread(target=owner, daemon=True)
    thread.start()
    assert acquired.wait(1.0)
    started = time.perf_counter()
    try:
        api.feature_transaction(selected, CMD_UNIFIED)
    except TimeoutError as error:
        assert "command queue" in str(error)
    else:
        raise AssertionError("a stuck HID queue was allowed to block forever")
    assert time.perf_counter() - started < 0.5
    release.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive()


def test_feature_transaction_audit_records_success_and_never_changes_result() -> None:
    api = WindowsHid.__new__(WindowsHid)
    api._feature_locks_guard = threading.Lock()
    api._feature_locks = {}
    events: list[tuple[str, dict[str, object]]] = []
    api._audit_sink = lambda event, details: events.append((event, details))

    class FakeHid:
        @staticmethod
        def HidD_SetFeature(_handle: int, _buffer: object, _length: int) -> int:
            return 1

        @staticmethod
        def HidD_GetFeature(_handle: int, buffer: object, _length: int) -> int:
            buffer[0] = REPORT_ID  # type: ignore[index]
            buffer[1] = CMD_UNIFIED  # type: ignore[index]
            return 1

    api.hid = FakeHid()
    api.kernel32 = SimpleNamespace(CloseHandle=lambda _handle: 1)
    api._open = lambda _path, _access: 1
    with mock.patch("watchman_manager_cli.time.sleep"):
        report = api.feature_transaction(device(), CMD_UNIFIED, b"abc")
    assert report[:2] == bytes((REPORT_ID, CMD_UNIFIED))
    assert [item[0] for item in events] == [
        "hid.feature.begin", "hid.feature.end",
    ]
    assert events[0][1]["payload_hex"] == "616263".upper()
    assert events[1][1]["response_hex"].startswith("FFC2")

    # A broken observer is fail-open by contract.
    api._audit_sink = lambda _event, _details: (_ for _ in ()).throw(
        RuntimeError("synthetic logger failure")
    )
    with mock.patch("watchman_manager_cli.time.sleep"):
        assert api.feature_transaction(device(), CMD_UNIFIED)[:2] == bytes(
            (REPORT_ID, CMD_UNIFIED)
        )


def test_cancelled_feature_io_is_classified_without_hiding_the_failure() -> None:
    api = WindowsHid.__new__(WindowsHid)
    api._feature_locks_guard = threading.Lock()
    api._feature_locks = {}
    events: list[tuple[str, dict[str, object]]] = []
    api._audit_sink = lambda event, details: events.append((event, details))

    class CancelledHid:
        @staticmethod
        def HidD_SetFeature(_handle: int, _buffer: object, _length: int) -> int:
            ctypes.set_last_error(manager_cli.ERROR_OPERATION_ABORTED)
            return 0

    api.hid = CancelledHid()
    api.kernel32 = SimpleNamespace(CloseHandle=lambda _handle: 1)
    api._open = lambda _path, _access: 1
    try:
        api.feature_transaction(
            device(),
            CMD_UNIFIED,
            read_response=False,
        )
    except OSError as error:
        assert error.errno == manager_cli.ERROR_OPERATION_ABORTED
    else:
        raise AssertionError("cancelled HID I/O was incorrectly reported as success")
    assert [item[0] for item in events] == [
        "hid.feature.begin",
        "hid.feature.cancelled",
    ]


def test_valve_pairing_uses_exact_stock_feature_packets() -> None:
    api = SimpleNamespace(feature_transaction=mock.Mock(return_value=b""))
    selected = device()

    set_valve_pairing(api, selected, True, timeout_ms=30_000)
    api.feature_transaction.assert_called_once_with(
        selected,
        CMD_VALVE_PAIRING,
        bytes((1, 0x30, 0x75)),
        read_response=False,
    )

    api.feature_transaction.reset_mock()
    set_valve_pairing(api, selected, False, timeout_ms=65_535)
    api.feature_transaction.assert_called_once_with(
        selected,
        CMD_VALVE_PAIRING,
        b"\x00\x00\x00",
        read_response=False,
    )

    api.feature_transaction.reset_mock()
    wipe_valve_pairing(api, selected)
    api.feature_transaction.assert_called_once_with(
        selected,
        CMD_VALVE_UNPAIR,
        b"wipe",
        read_response=False,
    )


def test_valve_pairing_rejects_timeout_outside_uint16() -> None:
    api = SimpleNamespace(feature_transaction=mock.Mock(return_value=b""))
    for timeout_ms in (-1, 65_536):
        try:
            set_valve_pairing(api, device(), True, timeout_ms=timeout_ms)
        except ValueError as error:
            assert "0..65535" in str(error)
        else:
            raise AssertionError("invalid Valve pairing timeout was accepted")
    api.feature_transaction.assert_not_called()


def _tracker_config_api(reports: list[bytes]) -> tuple[WindowsHid, list[int]]:
    api = WindowsHid.__new__(WindowsHid)
    api._feature_locks_guard = threading.Lock()
    api._feature_locks = {}
    requested: list[int] = []

    class FakeHid:
        @staticmethod
        def HidD_GetFeature(_handle: int, buffer: object, length: int) -> int:
            report_id = int(buffer[0])  # type: ignore[index]
            requested.append(report_id)
            assert reports, f"unexpected feature report 0x{report_id:02X}"
            report = reports.pop(0)
            assert report[0] == report_id
            assert len(report) <= length
            for index, value in enumerate(report):
                buffer[index] = value  # type: ignore[index]
            return 1

    api.hid = FakeHid()
    api.kernel32 = SimpleNamespace(CloseHandle=mock.Mock(return_value=1))
    api._open = mock.Mock(return_value=17)
    return api, requested


def test_tracker_config_stream_is_bounded_and_uses_one_hid_session() -> None:
    length = bytes((0x10, 0x00, 0x05))
    first = bytes((0x11, 3)) + b"abc"
    second = bytes((0x11, 4)) + b"defg"
    end = bytes((0x11, 0))
    reports = [length, first, second, end]
    api, requested = _tracker_config_api(reports)

    # Valve's stream is known to contain exactly two bytes more than the
    # advertised value.  The reader must preserve them for zlib.
    assert api.read_tracker_config(device()) == b"abcdefg"
    assert requested == [0x10, 0x11, 0x11, 0x11]
    api._open.assert_called_once()
    api.kernel32.CloseHandle.assert_called_once_with(17)
    assert reports == []

    truncated, _ = _tracker_config_api([
        bytes((0x10, 0x00, 0x05)),
        bytes((0x11, 3)) + b"abc",
        bytes((0x11, 0)),
    ])
    try:
        truncated.read_tracker_config(device())
    except ValueError as error:
        assert "ended early" in str(error)
    else:
        raise AssertionError("truncated tracker config was accepted")

    overrun, _ = _tracker_config_api([
        bytes((0x10, 0x00, 0x05)),
        bytes((0x11, 8)) + b"abcdefgh",
    ])
    try:
        overrun.read_tracker_config(device())
    except ValueError as error:
        assert "advertised length" in str(error)
    else:
        raise AssertionError("tracker config overrun was accepted")


def test_role_reenumeration_polls_only_the_selected_hid_path() -> None:
    selected = device()
    physical_uid = "0011223344556677"
    manager = SimpleNamespace(physical_uid=physical_uid)
    unified = SimpleNamespace(
        flash_state=0,
        flash_error=0,
        role=UNIFIED_ROLE_SHADOW,
        board=UNIFIED_BOARD_BARE,
    )
    enumerate_watchman = mock.Mock(
        side_effect=AssertionError("role wait enumerated unrelated dongles"),
    )
    api = SimpleNamespace(enumerate_watchman=enumerate_watchman)
    with mock.patch.object(
        manager_cli, "read_manager_state", return_value=manager,
    ) as read_manager, mock.patch.object(
        manager_cli, "read_unified_control", return_value=unified,
    ) as read_unified:
        state = wait_for_unified_role_reenumeration(
            api,
            physical_uid,
            expected_role=UNIFIED_ROLE_SHADOW,
            expected_board=UNIFIED_BOARD_BARE,
            previous_device=selected,
            timeout_seconds=0.1,
        )
    assert state is unified
    read_manager.assert_called_once_with(api, selected)
    read_unified.assert_called_once_with(api, selected)
    enumerate_watchman.assert_not_called()


def test_role_reenumeration_follows_the_new_usb_identity_after_detach() -> None:
    """A CAT -> DOG reset must be verified on the newly enumerated HID path."""

    selected = device()
    reenumerated = HidDevice(
        index=11,
        path="fake-dog-path",
        serial="0F5F04E6C7-DOG",
        product="Kotletka Dongle 2.0",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )
    physical_uid = "0011223344556677"
    manager = SimpleNamespace(physical_uid=physical_uid)
    unified = SimpleNamespace(
        flash_state=0,
        flash_error=0,
        role=UNIFIED_ROLE_SHADOW,
        board=UNIFIED_BOARD_BARE,
    )
    api = SimpleNamespace(enumerate_watchman=mock.Mock(return_value=[reenumerated]))

    def manager_for_path(_api: object, candidate: HidDevice) -> object:
        if candidate is selected:
            raise OSError("the old CAT HID path was detached")
        assert candidate is reenumerated
        return manager

    with mock.patch.object(
        manager_cli, "read_manager_state", side_effect=manager_for_path,
    ) as read_manager, mock.patch.object(
        manager_cli, "read_unified_control", return_value=unified,
    ) as read_unified:
        state = wait_for_unified_role_reenumeration(
            api,
            physical_uid,
            expected_role=UNIFIED_ROLE_SHADOW,
            expected_board=UNIFIED_BOARD_BARE,
            previous_device=selected,
            timeout_seconds=0.2,
        )

    assert state is unified
    api.enumerate_watchman.assert_called_once_with()
    assert read_manager.call_args_list == [
        mock.call(api, selected),
        mock.call(api, reenumerated),
    ]
    read_unified.assert_called_once_with(api, reenumerated)


def test_persistent_sync_reenumeration_polls_only_selected_hid_path() -> None:
    selected = device()
    physical_uid = "0011223344556677"
    manager = SimpleNamespace(physical_uid=physical_uid)
    current = SimpleNamespace(
        autonomous_sync_supported=True,
        flash_state=0,
        persistent_sync=False,
        persistent_sync_phase_us=0,
        boot_cookie=10,
    )
    ready = SimpleNamespace(
        autonomous_sync_supported=True,
        flash_state=0,
        flash_error=0,
        persistent_sync=True,
        persistent_sync_phase_us=750,
        boot_cookie=11,
    )
    enumerate_watchman = mock.Mock(
        side_effect=AssertionError("SOF wait enumerated unrelated dongles"),
    )
    api = SimpleNamespace(
        enumerate_watchman=enumerate_watchman,
        feature_transaction=mock.Mock(return_value=b""),
    )
    with mock.patch.object(
        manager_cli, "read_manager_state", return_value=manager,
    ) as read_manager, mock.patch.object(
        manager_cli, "read_unified_control", side_effect=(current, ready),
    ) as read_unified:
        state = set_unified_persistent_sync(api, selected, 750)
    assert state is ready
    assert read_manager.call_count == 2
    assert read_unified.call_count == 2
    enumerate_watchman.assert_not_called()


def test_persistent_sync_force_restart_toggles_matching_record() -> None:
    selected = device()
    physical_uid = "0011223344556677"
    manager = SimpleNamespace(physical_uid=physical_uid)
    current = SimpleNamespace(
        autonomous_sync_supported=True,
        flash_state=0,
        flash_error=0,
        persistent_sync=True,
        persistent_sync_phase_us=750,
        boot_cookie=10,
    )
    sync_off = SimpleNamespace(
        autonomous_sync_supported=True,
        flash_state=0,
        flash_error=0,
        persistent_sync=False,
        persistent_sync_phase_us=0,
        boot_cookie=11,
    )
    sync_on = SimpleNamespace(
        autonomous_sync_supported=True,
        flash_state=0,
        flash_error=0,
        persistent_sync=True,
        persistent_sync_phase_us=750,
        boot_cookie=12,
    )
    api = SimpleNamespace(
        enumerate_watchman=mock.Mock(
            side_effect=AssertionError(
                "forced SOF restart enumerated unrelated dongles"
            ),
        ),
        feature_transaction=mock.Mock(return_value=b""),
    )
    with mock.patch.object(
        manager_cli, "read_manager_state", return_value=manager,
    ) as read_manager, mock.patch.object(
        manager_cli,
        "read_unified_control",
        side_effect=(current, current, sync_off, sync_off, sync_on),
    ) as read_unified:
        state = set_unified_persistent_sync(
            api, selected, 750, force_restart=True,
        )

    assert state is sync_on
    assert api.feature_transaction.call_count == 2
    assert api.feature_transaction.call_args_list[0].args[2] == bytes((3, 0, 0, 0))
    assert api.feature_transaction.call_args_list[1].args[2] == bytes((3, 1, 0xEE, 0x02))
    assert read_manager.call_count == 6
    assert read_unified.call_count == 5
    api.enumerate_watchman.assert_not_called()


def device() -> HidDevice:
    return HidDevice(
        index=7,
        path="fake",
        serial="0F5F04E6C7-DYX",
        product="Kotletka Dongle",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )


def unified_v12_report(
    *,
    sequence: int = 7,
    flash_state: int = 0,
    target_uid: int = 0x1122334455667788,
    rotation: int = 3,
) -> bytes:
    report = bytearray(64)
    report[0:3] = bytes((REPORT_ID, CMD_UNIFIED, 60))
    report[3:7] = UNIFIED_CONTROL_MAGIC
    struct.pack_into("<I", report, 7, 0x00010200)
    report[11:15] = bytes((UNIFIED_ROLE_SHADOW, UNIFIED_BOARD_BARE, 0xD8, flash_state))
    struct.pack_into("<III", report, 15, 0, 9, 10)
    report[27:35] = bytes((16, 0, 1, 1, 1, 1, 1, 1))
    struct.pack_into("<HH", report, 35, 100, 733)
    report[39:41] = bytes((2, 0))
    struct.pack_into("<H", report, 42, 0)
    struct.pack_into("<I", report, 44, sequence)
    report[48] = 0x07
    report[49] = rotation
    report[50:58] = target_uid.to_bytes(8, "little")
    report[58] = 2
    struct.pack_into("<HH", report, 59, 0x1209, 0x000A)
    return bytes(report)


def test_unified_v12_target_and_test_pid_are_strictly_parsed() -> None:
    state = parse_unified_control(device(), unified_v12_report())
    assert state.abi_version == 0x00010200
    assert not state.runtime_exact_sync_supported
    assert state.transactional_config and state.persistent_config
    assert state.dog_target_valid and state.dog_target_rotation == 3
    assert state.dog_target_uid == "1122334455667788"
    assert (state.dog_usb_vid, state.dog_usb_pid) == (0x1209, 0x000A)
    assert not state.dog_usb_permanent

    runtime_exact = bytearray(unified_v12_report())
    runtime_exact[41] = 1
    assert parse_unified_control(
        device(), bytes(runtime_exact)
    ).runtime_exact_sync_supported


def test_persistent_dog_target_command_waits_for_commit() -> None:
    target_uid = "1122334455667788"
    radio_id = bytes.fromhex("40AABBCCDD")
    channels = (4, 7, 16, 24, 26, 36, 38)

    class TargetApi:
        def __init__(self) -> None:
            self.sequence = 7
            self.flash_reads = 0
            self.payloads: list[bytes] = []

        def feature_transaction(
            self,
            _device: HidDevice,
            command: int,
            payload: bytes = b"",
            *,
            read_response: bool = True,
        ) -> bytes:
            assert command == CMD_UNIFIED
            if payload:
                assert not read_response
                self.payloads.append(payload)
                self.sequence += 1
                self.flash_reads = 1
                return b""
            state = 1 if self.flash_reads else 0
            self.flash_reads = max(0, self.flash_reads - 1)
            return unified_v12_report(
                sequence=self.sequence,
                flash_state=state,
            )

    api = TargetApi()
    state = set_unified_persistent_dog_target(
        api,
        device(),
        target_uid,
        radio_id=radio_id,
        channels=channels,
        rotation=3,
        timeout_seconds=1.0,
    )
    assert state.config_sequence == 8 and state.flash_state == 0
    assert api.payloads == [
        bytes((4, 1, 3))
        + int(target_uid, 16).to_bytes(8, "little")
        + radio_id
        + bytes(channels)
    ]


def hop_counters_report(
    valid: tuple[int, ...] = (700, 701, 702, 703, 704, 705, 706),
    crc_bad: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6),
) -> bytes:
    report = bytearray(64)
    report[0:3] = bytes((REPORT_ID, CMD_HOP_COUNTERS, 60))
    report[3:7] = HOP_COUNTERS_MAGIC
    report[7:11] = bytes((1, 0, 7, 24))
    for hop in range(7):
        base = 11 + hop * 6
        report[base:base + 3] = (valid[hop] & 0xFFFFFF).to_bytes(3, "little")
        report[base + 3:base + 6] = (
            crc_bad[hop] & 0xFFFFFF
        ).to_bytes(3, "little")
    return bytes(report)


def usb_sync_report(
    *,
    minor: int = 9,
    phase_us: int = 750,
    flags: int = 0x505,
    max_error: int = 4,
    anchor_flags: int = 0xC5,
    latches: int = 17,
) -> bytes:
    """WMS2 AUTO report exactly as wm_sync_get_feature_c() lays it out."""

    report = bytearray(64)
    report[0:3] = bytes((REPORT_ID, CMD_USB_SYNC, 60))
    report[3:7] = USB_SYNC_V2_MAGIC
    report[7:11] = bytes((1, minor, 3, 3))
    struct.pack_into("<H", report, 11, phase_us)
    report[13] = flags & 0xFF
    report[14] = 8 | (((flags >> 8) & 0x07) << 4)
    struct.pack_into("<HHHhHH", report, 16, 1, 97, 251, 1, 1500, 3)
    struct.pack_into("<IIIIII", report, 28, 5000, 0, 33, 10, 500, 855)
    if minor >= 9:
        struct.pack_into("<H", report, 52, max_error)
        report[54] = anchor_flags
        report[55] = latches
    else:
        struct.pack_into("<I", report, 52, max_error)
    struct.pack_into("<II", report, 56, 32, 0)
    return bytes(report)


def unified_cat_report(*, boot_cookie: int = 9) -> bytes:
    report = bytearray(unified_v12_report())
    struct.pack_into("<I", report, 7, 0x00010310)
    report[11] = UNIFIED_ROLE_PRIMARY
    struct.pack_into("<I", report, 19, boot_cookie)
    # A CAT carries no persistent DOG target.
    report[48] = 0x03
    report[49:58] = bytes(9)
    return bytes(report)


def test_hop_counters_report_is_strictly_parsed() -> None:
    state = parse_hop_counters(device(), hop_counters_report())
    assert state.device_index == 7
    assert (state.protocol_major, state.protocol_minor) == (1, 0)
    assert state.counter_bits == 24 and state.counter_modulus == 1 << 24
    assert state.valid_packets == (700, 701, 702, 703, 704, 705, 706)
    assert state.crc_bad_packets == (0, 1, 2, 3, 4, 5, 6)

    # The last counter byte is report[52]; nothing behind it is interpreted.
    padded = bytearray(hop_counters_report())
    padded[53:64] = bytes((0xA5,)) * 11
    assert parse_hop_counters(device(), bytes(padded)) == state

    def rejected(mutate) -> bool:
        broken = bytearray(hop_counters_report())
        mutate(broken)
        try:
            parse_hop_counters(device(), bytes(broken))
        except ValueError:
            return True
        return False

    def set_byte(index: int, value: int):
        return lambda report: report.__setitem__(index, value)

    assert rejected(set_byte(1, CMD_PRIMARY_RSSI))   # stale neighbour report
    assert rejected(set_byte(3, ord("X")))           # magic
    assert rejected(set_byte(7, 2))                  # major
    assert rejected(set_byte(9, 6))                  # hop count
    assert rejected(set_byte(10, 32))                # counter width
    assert rejected(set_byte(2, 49))                 # declared payload too short
    try:
        parse_hop_counters(device(), hop_counters_report()[:52])
    except ValueError:
        pass
    else:
        raise AssertionError("truncated hop counter report was accepted")
    # A v1.3.16 dongle answers 0xC5 with whatever report was selected last.
    try:
        parse_hop_counters(device(), unified_v12_report())
    except ValueError:
        pass
    else:
        raise AssertionError("foreign report was accepted as hop counters")


def test_hop_counter_windows_are_wrap_safe_without_a_device_clear() -> None:
    before = parse_hop_counters(
        device(),
        hop_counters_report(
            valid=(0xFFFFFE, 10, 20, 30, 40, 50, 60),
            crc_bad=(0xFFFFFF, 0, 0, 0, 0, 0, 0),
        ),
    )
    after = parse_hop_counters(
        device(),
        hop_counters_report(
            valid=(0x000062, 110, 120, 130, 140, 150, 60),
            crc_bad=(0x000000, 0, 5, 0, 0, 0, 0),
        ),
    )
    window = after.since(before)
    assert window.valid_packets == (100, 100, 100, 100, 100, 100, 0)
    assert window.crc_bad_packets == (1, 0, 5, 0, 0, 0, 0)
    assert window.total_valid == 600 and window.total_crc_bad == 6
    assert abs(window.valid_ratio(0) - 100 / 101) < 1e-12
    assert abs(window.crc_bad_ratio(2) - 5 / 105) < 1e-12
    assert abs(window.valid_share(1) - 1 / 6) < 1e-12
    # A silent hop has no receptions to split, but a well-defined zero share.
    assert window.valid_ratio(6) is None and window.crc_bad_ratio(6) is None
    assert window.valid_share(6) == 0.0
    # Reading twice without traffic is a zero window, not a reset.
    idle = after.since(after)
    assert idle.total_valid == 0 and idle.total_crc_bad == 0
    assert idle.valid_share(0) is None
    assert after.since_boot().valid_packets == after.valid_packets

    lines = manager_cli.format_hop_statistics(window)
    assert lines[0].split() == [
        "hop", "valid", "crc-bad", "valid%", "crc-bad%", "share",
    ]
    assert lines[1].split() == ["0", "100", "1", "99.0%", "1.0%", "16.7%"]
    assert lines[3].split() == ["2", "100", "5", "95.2%", "4.8%", "16.7%"]
    assert lines[7].split() == ["6", "0", "0", "-", "-", "0.0%"]
    assert lines[8].split() == ["all", "600", "6", "99.0%", "1.0%", "100.0%"]
    empty = manager_cli.format_hop_statistics(
        HopCountersDelta((0,) * 7, (0,) * 7)
    )
    assert empty[8].split() == ["all", "0", "0", "-", "-", "-"]


def test_usb_sync_minor9_exposes_hop_anchor_without_moving_fields() -> None:
    state = parse_usb_sof_sync(device(), usb_sync_report())
    assert state.protocol_family == "sof-pll" and state.protocol_minor == 9
    assert state.hop_anchor_supported
    assert state.hop_anchor == 5 and state.hop_anchor_locked
    assert state.hop_anchor_latches == 17 and state.hop_anchor_trusted
    # The anchor bytes must never leak into the maximum error and every
    # neighbouring field keeps its v1.8 offset.
    assert state.max_abs_error_us == 4
    assert state.locked and state.ppi_owned
    assert (state.requested_mode, state.effective_mode) == (3, 3)
    assert state.expected_phase_us == 750
    assert state.phase_error_us == 1 and state.timer_period_us == 1500
    assert (state.sof_total, state.epoch_total) == (5000, 33)
    assert (state.short_total, state.long_total, state.nominal_total) == (
        10, 500, 855,
    )
    assert state.stable_epochs == 32 and state.ownership_fault_total == 0

    # v1.3.16 (minor 8) still publishes a full 32-bit maximum and no anchor.
    legacy = parse_usb_sof_sync(
        device(), usb_sync_report(minor=8, max_error=0x00010004)
    )
    assert legacy.max_abs_error_us == 0x00010004
    assert not legacy.hop_anchor_supported and legacy.hop_anchor is None
    assert not legacy.hop_anchor_trusted and legacy.hop_anchor_latches == 0

    # Nothing latched yet: the hop bits are meaningless without VALID.
    waiting = parse_usb_sof_sync(
        device(), usb_sync_report(anchor_flags=0x03, latches=0)
    )
    assert waiting.hop_anchor_supported and waiting.hop_anchor is None
    assert not waiting.hop_anchor_locked and not waiting.hop_anchor_trusted
    # Latched while the PLL was still acquiring: shown, but not trusted.
    acquiring = parse_usb_sof_sync(device(), usb_sync_report(anchor_flags=0x85))
    assert acquiring.hop_anchor == 5 and not acquiring.hop_anchor_locked
    assert not acquiring.hop_anchor_trusted
    # Hop index 7 does not exist in the seven-channel table.
    invalid = parse_usb_sof_sync(device(), usb_sync_report(anchor_flags=0xC7))
    assert invalid.hop_anchor == 7 and not invalid.hop_anchor_trusted

    wrapped = parse_usb_sof_sync(device(), usb_sync_report(latches=3))
    earlier = parse_usb_sof_sync(device(), usb_sync_report(latches=250))
    assert wrapped.hop_anchor_latches_since(earlier) == 9
    assert wrapped.hop_anchor_latches_since(wrapped) == 0

    assert "hop anchor: 5 (latched under PLL lock; latch #17 mod 256)" == (
        manager_cli.format_hop_anchor(state)
    )
    assert "may be one hop off" in manager_cli.format_hop_anchor(acquiring)
    assert "INVALID" in manager_cli.format_hop_anchor(invalid)
    assert "not latched yet" in manager_cli.format_hop_anchor(waiting)
    assert "needs 1.9" in manager_cli.format_hop_anchor(legacy)
    assert "unavailable" in manager_cli.format_hop_anchor(None)


def test_hop_stats_console_is_read_only_and_reports_every_cat() -> None:
    def hid(index: int, serial: str) -> HidDevice:
        item = device()
        item.index = index
        item.path = f"path-{index}"
        item.serial = serial
        return item

    devices = [
        hid(0, "AAAAAAAAAA-DYX-CAT"),
        hid(1, "BBBBBBBBBB-DYX-CAT"),
        hid(2, "CCCCCCCCCC-DYX-DOG"),
        hid(3, "DDDDDDDDDD-DYX-CAT"),
    ]
    transactions: list[tuple[str, int, bytes]] = []
    passes = {"count": 0}

    class FakeApi:
        def enumerate_watchman(self) -> list[HidDevice]:
            passes["count"] += 1
            return list(devices)

        def feature_transaction(
            self, item: HidDevice, command: int, payload: bytes = b"",
        ) -> bytes:
            transactions.append((item.path, command, bytes(payload)))
            second = passes["count"] >= 2
            if command == CMD_UNIFIED:
                if item.index == 2:
                    return unified_v12_report()
                return unified_cat_report()
            if command == CMD_USB_SYNC:
                if item.index == 0:
                    return usb_sync_report(
                        anchor_flags=0xC5, latches=18 if second else 17,
                    )
                if item.index == 1:
                    # This CAT's anchor moves between the two snapshots.
                    return usb_sync_report(
                        phase_us=0,
                        anchor_flags=0xC2 if second else 0xC5,
                        latches=18 if second else 17,
                    )
                if item.index == 2:
                    return usb_sync_report(anchor_flags=0xC1)
                # v1.3.16 CAT: minor 8, no anchor, no 0xC5.
                return usb_sync_report(minor=8)
            if command == CMD_HOP_COUNTERS:
                if item.index == 3:
                    return unified_cat_report()  # stale foreign report
                if second:
                    return hop_counters_report(
                        valid=(800, 801, 802, 803, 804, 805, 706),
                        crc_bad=(0, 1, 2, 3, 4, 5, 16),
                    )
                return hop_counters_report()
            raise AssertionError(f"unexpected command 0x{command:02X}")

    output: list[str] = []
    slept: list[float] = []
    result = manager_cli.run_hop_stats(
        FakeApi(),
        interval_seconds=1.5,
        count=2,
        include_dog=False,
        emit=output.append,
        sleep=slept.append,
    )
    assert result == 0 and slept == [1.5]

    # Read-only: only empty selectors of the three diagnostic reports, and
    # never the per-hop report on a DOG (it is skipped entirely by default).
    assert {command for _path, command, _payload in transactions} == {
        CMD_UNIFIED, CMD_USB_SYNC, CMD_HOP_COUNTERS,
    }
    assert all(payload == b"" for _path, _command, payload in transactions)
    assert ("path-2", CMD_USB_SYNC, b"") not in transactions
    assert ("path-2", CMD_HOP_COUNTERS, b"") not in transactions

    text = "\n".join(output)
    first, second = text.split("=== snapshot 2/2 ===")
    assert "=== snapshot 1/2 ===" in first
    assert "CAT AAAAAAAAAA-DYX-CAT  ABI 0x00010310  boot #9" in first
    assert "hop anchor: 5 (latched under PLL lock; latch #17 mod 256)" in first
    assert "receptions since boot (modulo 2^24):" in first
    assert "DOG" not in text
    # The first snapshot shows since-boot totals; hop 6 saw 706 valid uplinks
    # and 6 CRC errors (99.2% / 0.8%), which is 14.3% of all valid uplinks.
    assert any(
        line.split() == ["6", "706", "6", "99.2%", "0.8%", "14.3%"]
        for line in first.splitlines()
    )
    # The second snapshot is the window: 100 valid on hops 0..5 and a silent,
    # CRC-failing hop 6.
    assert "receptions since the previous snapshot:" in second
    assert any(
        line.split() == ["0", "100", "0", "100.0%", "0.0%", "16.7%"]
        for line in second.splitlines()
    )
    assert any(
        line.split() == ["6", "0", "10", "0.0%", "100.0%", "0.0%"]
        for line in second.splitlines()
    )
    assert "hop anchor unchanged over 1 frame-1 latch(es)" in second
    assert "hop anchor CHANGED 5 -> 2 over 1 frame-1 latch(es)" in second
    # A pre-1.3.17 CAT is listed with an explicit explanation, not dropped.
    assert "CAT DDDDDDDDDD-DYX-CAT" in second
    assert "hop anchor: not reported by this firmware" in second
    assert "per-hop counters: not available" in second
    # Overview: CATs grouped by tick phase and trusted anchor.
    assert "  phase 750 us, hop 5: 1 - CAT AAAAAAAAAA-DYX-CAT" in second
    assert "  phase   0 us, hop 2: 1 - CAT BBBBBBBBBB-DYX-CAT" in second
    assert (
        "  no trusted anchor (not locked / not reported): "
        "CAT DDDDDDDDDD-DYX-CAT"
    ) in second

    # --all-roles lists a DOG with sync/anchor only and still no 0xC5 read.
    transactions.clear()
    output.clear()
    manager_cli.run_hop_stats(
        FakeApi(), interval_seconds=0.0, count=1, include_dog=True,
        emit=output.append, sleep=slept.append,
    )
    assert any(line.startswith("DOG CCCCCCCCCC-DYX-DOG") for line in output)
    assert ("path-2", CMD_USB_SYNC, b"") in transactions
    assert ("path-2", CMD_HOP_COUNTERS, b"") not in transactions


def test_hop_stats_cli_parses_arguments_without_touching_hid() -> None:
    calls: list[dict[str, object]] = []

    def fake_run(api: object, **options: object) -> int:
        calls.append({"api": api, **options})
        return 0

    with mock.patch.object(manager_cli, "WindowsHid", lambda: "api"), \
            mock.patch.object(manager_cli, "run_hop_stats", fake_run):
        assert manager_cli.main(["hop-stats"]) == 0
        assert manager_cli.main(
            ["hop-stats", "--count", "5", "--interval", "0.5", "--all-roles"]
        ) == 0
        for invalid in (["hop-stats", "--count", "0"],
                        ["hop-stats", "--interval", "-1"], []):
            try:
                with mock.patch("sys.stderr"):
                    manager_cli.main(invalid)
            except SystemExit as error:
                assert error.code == 2
            else:
                raise AssertionError(f"accepted invalid arguments {invalid}")
    assert calls == [
        {"api": "api", "interval_seconds": 2.0, "count": 1,
         "include_dog": False},
        {"api": "api", "interval_seconds": 0.5, "count": 5,
         "include_dog": True},
    ]


def main() -> None:
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)} release manager/HID tests")


if __name__ == "__main__":
    main()
