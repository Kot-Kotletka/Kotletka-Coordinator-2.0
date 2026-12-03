#!/usr/bin/env python3
"""Host-only tests for the Coordinator 2.0 universal backend core."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import zlib
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from watchman_coordinator import FixedRadio, ManagedRadio
from watchman_manager_cli import (
    HidDevice,
    UNIFIED_BOARD_BARE,
    UNIFIED_ROLE_PRIMARY,
    UNIFIED_ROLE_SHADOW,
)
from watchman_coordinator2_core import (
    Coordinator2Core,
    Discovery,
    LiveTrackerResolver,
    OrdinaryDongle,
    PairingLinkProbeResult,
    PairingRearmResult,
    REQUIRED_UNIFIED_ABI,
    Settings,
    StockHidActivityMonitor,
    UniversalDongle,
    UsbSetReenumeratingError,
    _StockActivityWorker,
    audit_discovery_summary,
    hid_path_to_instance_id,
    tracker_serial_from_config,
)
from watchman_coordinator2_log import CoordinatorAuditLog
import watchman_coordinator2_log as coordinator2_log_module


# Negative backend tests intentionally exercise error-reporting paths. Keep
# their synthetic traces out of the user's real Coordinator log directory.
_TEST_LOCAL_APPDATA = tempfile.TemporaryDirectory(
    prefix="kotletka-coordinator2-tests-",
)
os.environ["LOCALAPPDATA"] = _TEST_LOCAL_APPDATA.name


def fake_radio(
    index: int,
    uid: str,
    serial: str,
    role: int,
    channels: tuple[int, ...],
) -> ManagedRadio:
    device = HidDevice(
        index=index,
        path=(
            rf"\\?\hid#vid_28de&pid_2102&mi_00#8&fake{index}&0&0000"
            "#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        ),
        serial=serial,
        product="Kotletka Dongle 2.0",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )
    unified = SimpleNamespace(
        abi_version=REQUIRED_UNIFIED_ABI,
        role=role,
        board=UNIFIED_BOARD_BARE,
        persistent_role=True,
        hardware_rssi=True,
        full_txpower=True,
        usb_sof_sync=True,
        desired_txpower_dbm=8,
        flash_state=0,
        flash_error=0,
        boot_cookie=1,
        sof_count=100,
        persistent_sync=False,
        persistent_sync_phase_us=0,
        autonomous_sync_supported=True,
        transactional_config=True,
        dog_usb_permanent=False,
        config_quarantined=False,
        dog_target_valid=False,
        dog_target_uid="",
    )
    state = SimpleNamespace(
        physical_uid=uid,
        watchman_id=serial[:10],
        radio_channels=channels,
        derived_id=int(serial[:10], 16),
        physical_low=int(uid[-8:], 16),
        physical_high=int(uid[:8], 16),
        effective_low=int(uid[-8:], 16),
        effective_high=int(uid[:8], 16),
        config_active=False,
    )
    return ManagedRadio(
        device=device,
        state=state,
        candidates=(),
        rx_only_shadow=role == UNIFIED_ROLE_SHADOW,
        unified=unified,
    )


class FakeDomainResolver:
    def resolve(self, _device: HidDevice) -> str:
        return "USB-TEST"


class RecordingAudit:
    """Minimal synchronous audit sink for exact GUI-event assertions."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, object]]] = []

    def event(self, event: str, **details: object) -> None:
        self.records.append((event, details))

    def exception(
        self,
        event: str,
        error: BaseException,
        **details: object,
    ) -> None:
        self.records.append((event, {"error": str(error), **details}))

    def context(self, **_details: object):
        return nullcontext()

    def operation(self, _name: str, **_details: object):
        return nullcontext("test-operation")


def test_hid_path_conversion() -> None:
    path = (
        r"\\?\hid#vid_28de&pid_2102&mi_00#8&abc&0&0000"
        "#{4d1e55b2-f16f-11cf-88cb-001111000030}"
    )
    assert hid_path_to_instance_id(path) == (
        r"HID\VID_28DE&PID_2102&MI_00\8&ABC&0&0000"
    )
    assert hid_path_to_instance_id("not-a-hid-path") is None


def test_settings_rejects_valid_json_with_the_wrong_schema() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "settings.json"
        for malformed in (
            "[]",
            '{"version": 1, "shadow_targets": [], "known_boards": []}',
        ):
            path.write_text(malformed, encoding="utf-8")
            settings = Settings(path)
            assert settings.boards == {}
            assert settings.include_other_dongles is True


def test_corrupt_settings_are_quarantined_before_defaults_are_saved() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "settings.json"
        original = "{broken-json"
        path.write_text(original, encoding="utf-8")

        settings = Settings(path)

        assert not path.exists()
        quarantined = tuple(path.parent.glob("settings.corrupt-*.json"))
        assert len(quarantined) == 1
        assert quarantined[0].read_text(encoding="utf-8") == original
        assert settings.load_warning

        settings.save()
        assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1
        assert quarantined[0].read_text(encoding="utf-8") == original


def test_settings_save_removes_a_partial_temporary_file() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "settings.json"
        settings = Settings(path)
        real_open = Path.open
        temporary_paths: list[Path] = []

        class PartialWriter:
            def __init__(self, target: Path) -> None:
                self.target = target
                self.stream = None

            def __enter__(self) -> object:
                temporary_paths.append(self.target)
                with real_open(
                    self.target,
                    "w",
                    encoding="utf-8",
                ) as stream:
                    stream.write("partial")
                raise OSError("synthetic disk failure")

            def __exit__(self, *_args: object) -> None:
                if self.stream is not None:
                    self.stream.close()

        def failing_open(
            target: Path,
            mode: str = "r",
            *args: object,
            **kwargs: object,
        ) -> object:
            if "w" in mode and target.name.startswith(".settings.json."):
                return PartialWriter(target)
            return real_open(target, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", failing_open):
            try:
                settings.save()
            except OSError as error:
                assert "synthetic disk failure" in str(error)
            else:
                raise AssertionError("partial settings write was accepted")
        assert temporary_paths
        assert not any(target.exists() for target in temporary_paths)


def test_structured_audit_log_flushes_correlated_operations_and_errors() -> None:
    with tempfile.TemporaryDirectory() as directory:
        audit = CoordinatorAuditLog(
            app_version="test",
            firmware_abi=0x0001030B,
            directory=Path(directory),
            rotate_bytes=4096,
            flush_seconds=0.01,
        )
        with audit.operation("synthetic", uid="0001") as operation_id:
            audit.event("hid.feature.begin", command="0xC2")
        try:
            with audit.operation("failing"):
                raise RuntimeError("synthetic failure")
        except RuntimeError:
            pass
        audit.close(timeout=2.0)
        assert not audit.writer_error
        records = [
            json.loads(line)
            for path in audit.paths
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert records[0]["event"] == "session.start"
        assert records[-1]["event"] == "session.end"
        sequences = [record["sequence"] for record in records]
        assert sequences == sorted(sequences)
        hid = next(
            record for record in records if record["event"] == "hid.feature.begin"
        )
        assert hid["current_operation_id"] == operation_id
        failure = next(
            record for record in records if record["event"] == "operation.error"
        )
        assert failure["error_type"] == "RuntimeError"
        assert "synthetic failure" in failure["traceback"]


def test_structured_audit_log_keeps_correlations_across_backend_and_hid() -> None:
    with tempfile.TemporaryDirectory() as directory:
        audit = CoordinatorAuditLog(
            app_version="test",
            firmware_abi=0x0001030B,
            directory=Path(directory),
            flush_seconds=0.01,
        )
        with audit.context(job_id="job-1", bridge_id="DOG->CAT"):
            with audit.operation("synthetic"):
                audit.event("hid.feature.end", command="0xC2")
        audit.close(timeout=2.0)
        records = [
            json.loads(line)
            for path in audit.paths
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        hid = next(record for record in records if record["event"] == "hid.feature.end")
        assert hid["context"] == {"job_id": "job-1", "bridge_id": "DOG->CAT"}
        assert hid["current_operation_id"]


def test_structured_audit_log_aggregates_only_fast_primary_rssi_successes() -> None:
    with tempfile.TemporaryDirectory() as directory:
        audit = CoordinatorAuditLog(
            app_version="test",
            firmware_abi=0x0001030B,
            directory=Path(directory),
            flush_seconds=0.01,
        )
        common = {
            "serial": "CAT-1",
            "command": "0xC3",
            "command_name": "PRIMARY_RSSI",
        }
        audit.sink("hid.feature.begin", dict(common))
        audit.sink(
            "hid.feature.end",
            {**common, "duration_ms": 12.0, "response_length": 64},
        )
        audit.sink(
            "hid.feature.end",
            {**common, "duration_ms": 18.0, "response_length": 64},
        )
        audit.sink(
            "hid.feature.error",
            {**common, "duration_ms": 20.0, "error": "synthetic"},
        )
        audit.close(timeout=2.0)
        records = [
            json.loads(line)
            for path in audit.paths
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert not any(record["event"] == "hid.feature.begin" for record in records)
        summary = next(
            record for record in records if record["event"] == "hid.feature.summary"
        )
        assert summary["groups"][0]["count"] == 2
        assert summary["groups"][0]["mean_duration_ms"] == 15.0
        assert any(record["event"] == "hid.feature.error" for record in records)


def test_structured_audit_log_prunes_during_rotation() -> None:
    with tempfile.TemporaryDirectory() as directory:
        with mock.patch.object(
            CoordinatorAuditLog,
            "_prune_logs",
            wraps=CoordinatorAuditLog._prune_logs,
        ) as prune:
            audit = CoordinatorAuditLog(
                app_version="test",
                firmware_abi=0x0001030B,
                directory=Path(directory),
                rotate_bytes=4096,
                flush_seconds=0.01,
            )
            for index in range(8):
                audit.event(
                    "synthetic.rotation",
                    index=index,
                    payload="x" * 3000,
                )
            audit.close(timeout=2.0)
        assert len(audit.paths) >= 2
        # Start + at least one rotation + shutdown.
        assert prune.call_count >= 3


def test_structured_audit_log_survives_one_serialization_failure() -> None:
    with tempfile.TemporaryDirectory() as directory:
        audit = CoordinatorAuditLog(
            app_version="test",
            firmware_abi=0x0001030B,
            directory=Path(directory),
            flush_seconds=0.01,
        )
        real_safe_value = coordinator2_log_module._safe_value

        def fail_one(value: object, *, depth: int = 0) -> object:
            if isinstance(value, dict) and value.get("event") == "synthetic.bad":
                raise RuntimeError("synthetic serialization failure")
            return real_safe_value(value, depth=depth)

        with mock.patch.object(coordinator2_log_module, "_safe_value", fail_one):
            audit.event("synthetic.bad", value=object())
            audit.event("synthetic.after", value=42)
            audit.close(timeout=2.0)
        assert not audit.writer_error
        records = [
            json.loads(line)
            for path in audit.paths
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert any(
            record["event"] == "logger.serialization_error" for record in records
        )
        assert any(record["event"] == "synthetic.after" for record in records)
        assert records[-1]["event"] == "session.end"


def test_structured_audit_log_drops_instead_of_blocking_when_queue_is_full() -> None:
    audit = object.__new__(CoordinatorAuditLog)
    audit._closed = False
    audit._writer_failed = threading.Event()
    audit._queue = __import__("queue").Queue(maxsize=1)
    audit._queue.put_nowait({"occupied": True})
    audit._enqueue_lock = threading.Lock()
    audit._sequence_lock = threading.Lock()
    audit._sequence = 0
    audit._dropped_lock = threading.Lock()
    audit._dropped_events = 0
    audit._operation_local = threading.local()
    audit._context_local = threading.local()
    audit.started_monotonic = time.monotonic()
    audit.session_id = "synthetic"
    audit.event("synthetic.overload")
    assert audit.dropped_events == 1


def test_structured_audit_log_preserves_multithreaded_sequence_order() -> None:
    with tempfile.TemporaryDirectory() as directory:
        audit = CoordinatorAuditLog(
            app_version="test",
            firmware_abi=0x0001030B,
            directory=Path(directory),
            flush_seconds=0.01,
        )
        workers = [
            threading.Thread(
                target=lambda worker=index: [
                    audit.event("synthetic.concurrent", worker=worker, index=item)
                    for item in range(250)
                ]
            )
            for index in range(8)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        audit.close(timeout=3.0)
        records = [
            json.loads(line)
            for path in audit.paths
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        sequences = [record["sequence"] for record in records]
    assert sequences == sorted(sequences)
    assert (
        len([record for record in records if record["event"] == "synthetic.concurrent"])
        == 2000
    )


def test_monitor_audit_summary_never_serializes_device_id_candidates() -> None:
    radio = replace(
        fake_radio(
            0,
            "0000000000000001",
            "1111111111-CAT",
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        ),
        candidates=tuple(
            SimpleNamespace(index=index, payload="x" * 1000) for index in range(560)
        ),
    )
    discovery = Discovery((UniversalDongle(radio, "USB-TEST"),), 0, ())
    encoded = json.dumps(
        audit_discovery_summary(discovery),
        ensure_ascii=False,
    )
    assert "candidates" not in encoded
    assert len(encoded.encode("utf-8")) < 2000


def test_optimizer_scope_setting_round_trips_and_rejects_non_boolean() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "settings.json"
        settings = Settings(path)
        settings.include_other_dongles = False
        settings.save()
        restored = Settings(path)
        assert restored.include_other_dongles is False
        assert "known_trackers" not in json.loads(path.read_text(encoding="utf-8"))

        # Old builds persisted receiver -> tracker history.  Loading a current
        # Settings object removes that legacy field without losing real user
        # preferences.
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "include_other_dongles": False,
                    "shadow_targets": {},
                    "known_boards": {},
                    "known_trackers": {
                        "0011223344556677": "LHR-1234ABCD",
                    },
                }
            ),
            encoding="utf-8",
        )
        migrated = Settings(path)
        assert migrated.include_other_dongles is False
        assert "known_trackers" not in json.loads(path.read_text(encoding="utf-8"))

        path.write_text(
            '{"version": 1, "include_other_dongles": 0}',
            encoding="utf-8",
        )
        assert Settings(path).include_other_dongles is True


def test_ui_row_order_round_trips_and_rolls_back_on_save_failure() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "settings.json"
        settings = Settings(path)
        first = "0000000000000002"
        second = "0000000000000001"
        assert settings.remember_ui_row_order((first, second, first, ""))
        assert settings.ui_row_order == [first, second]
        assert not settings.remember_ui_row_order((first, second))
        assert Settings(path).ui_row_order == [first, second]

        with mock.patch.object(settings, "save", side_effect=OSError("disk full")):
            try:
                settings.remember_ui_row_order((second, first))
            except OSError as error:
                assert "disk full" in str(error)
            else:
                raise AssertionError("row order accepted a failed settings write")
        assert settings.ui_row_order == [first, second]


def test_tracker_serial_is_read_from_compressed_device_config() -> None:
    compressed = zlib.compress(
        json.dumps(
            {
                "device_class": "generic_tracker",
                "device_serial_number": "lhr-b1bf5a54",
            }
        ).encode("utf-8")
    )
    assert tracker_serial_from_config(compressed) == "LHR-B1BF5A54"
    assert tracker_serial_from_config(b"not zlib") is None
    assert tracker_serial_from_config(zlib.compress(b"[]")) is None
    assert (
        tracker_serial_from_config(
            zlib.compress(
                b'{"device_serial_number":"not-an-lhr"}',
            )
        )
        is None
    )


def test_live_tracker_resolver_forgets_identity_when_link_becomes_inactive() -> None:
    with tempfile.TemporaryDirectory():
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def probe(selected: HidDevice) -> str | None:
            calls.append(selected.serial)
            started.set()
            release.wait(1.0)
            return "LHR-1234ABCD"

        selected = fake_radio(
            0,
            "0000000000000001",
            "1122334455-CAT",
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        ).device
        receiver = selected.serial
        active = {receiver: ("0000000000000001", selected)}
        resolver = LiveTrackerResolver(object(), probe=probe)
        assert resolver.snapshot({}) == {}
        assert calls == []
        assert resolver.snapshot(active) == {}
        assert started.wait(1.0)
        release.set()
        deadline = time.monotonic() + 3.0
        mapping: dict[str, str] = {}
        while time.monotonic() < deadline:
            mapping = resolver.snapshot(active)
            if mapping:
                break
            time.sleep(0.01)
        assert mapping == {receiver: "LHR-1234ABCD"}
        assert calls == [receiver]
        assert resolver.snapshot({}) == {}
        assert resolver.mapping == {}

        # The next active relationship must identify itself again instead of
        # inheriting the LHR name seen before the radio went quiet.
        assert resolver.snapshot(active) == {}
        deadline = time.monotonic() + 1.0
        mapping = {}
        while time.monotonic() < deadline:
            mapping = resolver.snapshot(active)
            if mapping:
                break
            time.sleep(0.01)
        assert mapping == {receiver: "LHR-1234ABCD"}
        assert calls == [receiver, receiver]
        resolver.close()

        # A process restart also starts with no historical receiver -> LHR
        # mapping.  The current live tracker is probed normally.
        restarted_probe = mock.Mock(return_value="LHR-FFFFFFFF")
        restarted = LiveTrackerResolver(
            object(),
            probe=restarted_probe,
        )
        assert restarted.snapshot(active) == {}
        deadline = time.monotonic() + 1.0
        mapping = {}
        while time.monotonic() < deadline:
            mapping = restarted.snapshot(active)
            if mapping:
                break
            time.sleep(0.01)
        assert mapping == {receiver: "LHR-FFFFFFFF"}
        restarted_probe.assert_called_once_with(selected)
        restarted.close()


def test_live_tracker_resolver_emits_only_a_current_identity_event() -> None:
    selected = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    ).device
    uid = "0000000000000001"
    active = {uid: (uid, selected)}
    notified = threading.Event()
    notifications: list[tuple[str, str, int]] = []
    resolver = LiveTrackerResolver(
        object(),
        probe=mock.Mock(return_value="LHR-1234ABCD"),
    )
    resolver.set_identity_callback(
        lambda event_uid, tracker, generation: (
            notifications.append((event_uid, tracker, generation)),
            notified.set(),
        )
    )
    try:
        assert resolver.snapshot(active) == {}
        assert notified.wait(1.0)
        assert len(notifications) == 1
        event_uid, tracker, generation = notifications[0]
        assert (event_uid, tracker) == (uid, "LHR-1234ABCD")
        assert resolver.identity_event_is_current(uid, tracker, generation)

        resolver.forget(uid)
        assert not resolver.identity_event_is_current(uid, tracker, generation)
    finally:
        resolver.close()


def test_tracker_identity_probe_error_is_visible_only_for_the_live_link() -> None:
    selected = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    ).device
    active = {selected.serial: ("0000000000000001", selected)}
    resolver = LiveTrackerResolver(
        object(),
        probe=mock.Mock(side_effect=OSError("synthetic HID timeout")),
    )
    try:
        assert resolver.snapshot(active) == {}
        deadline = time.monotonic() + 1.0
        while not resolver.diagnostics() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert resolver.diagnostics() == {
            selected.serial: "synthetic HID timeout",
        }
        assert resolver.snapshot({}) == {}
        assert resolver.diagnostics() == {}
    finally:
        resolver.close()


def test_tracker_identity_keeps_retrying_after_two_transient_failures() -> None:
    selected = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    ).device
    receiver = selected.serial
    active = {receiver: ("0000000000000001", selected)}
    probe = mock.Mock(
        side_effect=(
            OSError("first synthetic HID timeout"),
            OSError("second synthetic HID timeout"),
            "LHR-1234ABCD",
        )
    )
    resolver = LiveTrackerResolver(
        object(),
        probe=probe,
    )
    resolver.FAST_RETRY_SECONDS = 0.01
    resolver.RETRY_SECONDS = 0.01
    try:
        deadline = time.monotonic() + 2.0
        mapping: dict[str, str] = {}
        while time.monotonic() < deadline:
            mapping = resolver.snapshot(active)
            if mapping:
                break
            time.sleep(0.005)
        assert mapping == {receiver: "LHR-1234ABCD"}
        assert probe.call_count == 3
        assert resolver.diagnostics() == {}
    finally:
        resolver.close()


def test_stock_tracker_resolves_from_hid_only_while_live() -> None:
    class Activity:
        live = True
        closed = False
        forgotten: list[str] = []

        def snapshot(
            self,
            visible: dict[str, tuple[str, HidDevice]],
        ) -> dict[str, tuple[str, HidDevice]]:
            return dict(visible) if self.live else {}

        def close(self) -> None:
            self.closed = True

        def forget(self, uid: str) -> None:
            self.forgotten.append(uid)

    with tempfile.TemporaryDirectory():
        stock = fake_radio(
            1,
            "0000000000000002",
            "66778899AA-1YX",
            UNIFIED_ROLE_PRIMARY,
            (5, 8, 17, 25, 27, 37, 39),
        ).device
        visible = {stock.serial: ("0000000000000002", stock)}
        activity = Activity()
        probe = mock.Mock(return_value="LHR-66778899")
        resolver = LiveTrackerResolver(
            object(),
            probe=probe,
            stock_activity_monitor=activity,
        )
        assert resolver.snapshot({}, visible) == {}
        deadline = time.monotonic() + 1.0
        mapping: dict[str, str] = {}
        while time.monotonic() < deadline:
            mapping = resolver.snapshot({}, visible)
            if mapping:
                break
            time.sleep(0.01)
        assert mapping == {stock.serial: "LHR-66778899"}
        probe.assert_called_once_with(stock)
        resolver.forget("0000000000000002")
        assert activity.forgotten == ["0000000000000002"]
        activity.live = False
        assert resolver.snapshot({}, visible) == {}
        resolver.close()
        assert activity.closed


def test_monitor_reuses_primary_packet_window_for_live_tracker_detection() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(
        uid=radio.physical_uid,
        device=radio.device,
        unified=radio.unified,
        role=UNIFIED_ROLE_PRIMARY,
        channels=radio.state.radio_channels,
        domain="USB-TEST",
    )
    discovery = Discovery((cat,), 0, ())

    class Resolver:
        calls: list[set[str]] = []

        def snapshot(
            self,
            active: dict[str, tuple[object, ...]],
            visible: dict[str, tuple[object, ...]],
        ) -> dict[str, str]:
            assert visible == {}
            self.calls.append(set(active))
            return {receiver: "LHR-1234ABCD" for receiver in active}

    resolver = Resolver()
    core = Coordinator2Core(
        api=SimpleNamespace(feature_transaction=lambda *_args, **_kwargs: b""),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=resolver,
    )
    sync = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=2,
        effective_mode=2,
        locked=True,
        ppi_owned=True,
        expected_phase_us=750,
        phase_error_us=0,
    )
    packet_counts = iter((250, 250, 0, 0, 0, 0))
    cumulative_counts = iter((250, 500, 500, 500, 500, 500))
    sample_counts = iter(
        (
            (1,) * 7,
            (2,) * 7,
            (2,) * 7,
            (2,) * 7,
            (2,) * 7,
            (2,) * 7,
        )
    )

    def rssi(*_args: object, **_kwargs: object) -> object:
        return SimpleNamespace(
            per_hop_average_dbm=(-50,) * 7,
            total_valid_packets=next(packet_counts),
            cumulative_valid_packets=next(cumulative_counts),
            cumulative_atomic=True,
            per_hop_sample_counts=next(sample_counts),
        )

    clock = SimpleNamespace(now=0.0)
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=radio.unified,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=sync,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            side_effect=rssi,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.monotonic",
            side_effect=lambda: clock.now,
        ),
    ):
        first_cumulative = core.monitor(discovery)[0]
        clock.now = 1.0
        connected = core.monitor(discovery)[0]
        clock.now = 2.0
        held = core.monitor(discovery)[0]
        clock.now = 4.1
        disconnected = core.monitor(discovery)[0]
        core.set_tracker_hid_link_state(cat.uid, True)
        clock.now = 5.0
        stream_connected = core.monitor(discovery)[0]
        core.set_tracker_hid_link_state(cat.uid, False)
        clock.now = 6.0
        stream_disconnected = core.monitor(discovery)[0]

    assert resolver.calls == [
        set(),
        {radio.physical_uid},
        {radio.physical_uid},
        set(),
        {radio.physical_uid},
        set(),
    ]
    assert not first_cumulative.tracker_connected
    assert first_cumulative.tracker_serial == ""
    assert connected.tracker_connected
    assert connected.tracker_serial == "LHR-1234ABCD"
    assert held.tracker_connected
    assert held.tracker_serial == "LHR-1234ABCD"
    assert not disconnected.tracker_connected
    assert disconnected.tracker_serial == ""
    assert stream_connected.tracker_connected
    assert stream_connected.tracker_serial == "LHR-1234ABCD"
    assert not stream_disconnected.tracker_connected
    assert stream_disconnected.tracker_serial == ""
    assert stream_disconnected.rssi_dbm == (None,) * 7


def test_autonomous_sync_mode_is_displayed_as_real_lock() -> None:
    locked = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=3,
        effective_mode=3,
        locked=True,
        ppi_owned=True,
    )
    acquiring = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=3,
        effective_mode=3,
        locked=False,
        ppi_owned=True,
    )
    assert Coordinator2Core._sync_runtime_state(locked) == "LOCKED"
    assert Coordinator2Core._sync_runtime_state(acquiring) == "ACQUIRING"


def test_failed_runtime_sync_read_preserves_persistent_configuration() -> None:
    configured = SimpleNamespace(
        persistent_sync=True,
        persistent_sync_phase_us=750,
    )
    disabled = SimpleNamespace(
        persistent_sync=False,
        persistent_sync_phase_us=0,
    )

    assert Coordinator2Core._monitor_sync_fields(None, configured) == (
        "ACQUIRING",
        750,
    )
    assert Coordinator2Core._monitor_sync_fields(None, disabled) == (
        "OFF",
        None,
    )


def test_monitor_does_not_report_sync_off_after_one_failed_runtime_read() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    configured = SimpleNamespace(
        **{
            **vars(radio.unified),
            "persistent_sync": True,
            "persistent_sync_phase_us": 750,
        }
    )
    cat = SimpleNamespace(
        uid=radio.physical_uid,
        device=radio.device,
        unified=configured,
        role=UNIFIED_ROLE_PRIMARY,
        channels=radio.state.radio_channels,
        domain="USB-TEST",
    )
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
    )

    rssi_read = mock.Mock(
        return_value=SimpleNamespace(
            total_valid_packets=0,
            cumulative_valid_packets=0,
            cumulative_atomic=True,
            per_hop_average_dbm=(None,) * 7,
            per_hop_sample_counts=(0,) * 7,
        )
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=configured,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            side_effect=OSError("synthetic transient sync read"),
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            rssi_read,
        ),
    ):
        monitored = core.monitor(Discovery((cat,), 0, ()))[0]

    assert monitored.sync_runtime_state == "ACQUIRING"
    assert monitored.sync_phase_us == 750
    assert "synthetic transient sync read" in monitored.error
    rssi_read.assert_called_once()


def test_discovery_shows_cat_and_stock_but_excludes_dog() -> None:
    cat = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    dog = fake_radio(
        1,
        "0000000000000002",
        "66778899AA-DOG",
        UNIFIED_ROLE_SHADOW,
        (38, 4, 7, 16, 24, 26, 36),
    )
    dog.unified.dog_target_valid = True
    dog.unified.dog_target_uid = cat.physical_uid
    legacy = ManagedRadio(
        device=replace(
            cat.device,
            index=2,
            serial="AABBCCDDEE-LEGACY",
            product="Legacy Watchman Manager",
        ),
        state=SimpleNamespace(
            physical_uid="0000000000000003",
            derived_id=0xAABBCCDDEE,
            radio_channels=(2, 13, 24, 35, 46, 57, 68),
        ),
        candidates=(),
        unified=None,
    )
    fixed = FixedRadio(
        serial="0102030405-STOCK",
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(4, 7, 16, 24, 26, 36, 38),
    )
    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(Path(directory) / "settings.json")
        core = Coordinator2Core(
            api=object(),
            settings=settings,
            domain_resolver=FakeDomainResolver(),
        )
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            return_value=([cat, dog, legacy], [fixed], ["ordinary visible"]),
        ):
            discovery = core.discover()
    assert len(discovery.dongles) == 1
    assert len(discovery.ordinary) == 2
    assert len(discovery.dongles) + len(discovery.ordinary) == 3
    assert discovery.ignored_count == 1
    assert {item.source for item in discovery.ordinary} == {"LEGACY", "STOCK"}
    assert {item.serial for item in discovery.ordinary} == {
        legacy.device.serial,
        fixed.serial,
    }
    legacy_visible = next(
        item for item in discovery.ordinary if item.source == "LEGACY"
    )
    fixed_visible = next(item for item in discovery.ordinary if item.source == "STOCK")
    assert legacy_visible.domain == "USB-TEST"
    assert fixed_visible.domain.startswith("UNKNOWN:")
    assert [item.uid for item in discovery.dongles] == [cat.physical_uid]
    assert {item.domain for item in discovery.dongles} == {"USB-TEST"}


def test_current_discovery_uses_release_radio_classifier() -> None:
    api = object()
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=api,
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=SimpleNamespace(snapshot=lambda *_args: {}),
        )
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            return_value=([], [], []),
        ) as discover:
            core.discover()

    discover.assert_called_once_with(api)


def test_startup_discovery_uses_one_pass_without_removing_stable_default() -> None:
    api = object()
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=api,
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=SimpleNamespace(snapshot=lambda *_args: {}),
        )
        with (
            mock.patch(
                "watchman_coordinator2_core.discover_radios",
                return_value=([], [], []),
            ) as fast,
            mock.patch(
                "watchman_coordinator2_core.discover_radios_stable",
                return_value=([], [], []),
            ) as stable,
        ):
            core.discover(stable=False)
            core.discover()

    fast.assert_called_once_with(api)
    stable.assert_called_once_with(api)


def test_startup_rows_expose_identity_without_claiming_live_telemetry() -> None:
    cat_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = UniversalDongle(cat_radio, "USB-CAT")
    stock = OrdinaryDongle(
        uid="READONLY-STOCK",
        serial="0102030405-DYX",
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(2, 13, 24, 35, 46, 57, 68),
        domain="USB-STOCK",
        source="STOCK",
    )
    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(Path(directory) / "settings.json")
        core = Coordinator2Core(
            api=object(),
            settings=settings,
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=SimpleNamespace(snapshot=lambda *_args: {}),
        )
        rows = core.startup_rows(Discovery((cat,), 0, (), (stock,)))

    assert [item.role for item in rows] == ["CAT", "STOCK"]
    assert rows[0].sync_phase_us is None
    assert rows[0].sync_configured is False
    assert rows[0].sync_runtime_state == "OFF"
    assert rows[0].tracker_link == "UNKNOWN"
    assert rows[0].tracker_identity == "UNKNOWN"
    assert rows[0].rssi_dbm == (None,) * 7
    assert not rows[0].tracker_connected
    assert rows[1].read_only
    assert rows[1].sync_configured is None
    assert rows[1].sync_runtime_state == "NOT_APPLICABLE"


def test_mutating_discovery_rejects_a_transient_partial_usb_set() -> None:
    first_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second_radio = fake_radio(
        1,
        "0000000000000002",
        "66778899AA-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 10, 17, 25, 27, 35, 39),
    )
    first = SimpleNamespace(uid=first_radio.physical_uid, device=first_radio.device)
    second = SimpleNamespace(uid=second_radio.physical_uid, device=second_radio.device)
    partial = Discovery((first,), 0, ())
    complete = Discovery((first, second), 0, ())
    api = SimpleNamespace(
        enumerate_watchman=lambda: [first_radio.device, second_radio.device],
    )
    core = Coordinator2Core(
        api=api,
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "discover",
            side_effect=(partial, partial, complete, complete, complete, complete),
        ) as discover,
        mock.patch("watchman_coordinator2_core.time.sleep"),
    ):
        result = core._discover_complete_set_for_global_operation(
            timeout_seconds=1.0,
        )
    assert result is complete
    assert discover.call_count == 6


def test_mutating_discovery_never_bypasses_failed_usb_enumeration() -> None:
    core = Coordinator2Core(
        api=SimpleNamespace(
            enumerate_watchman=mock.Mock(
                side_effect=OSError("synthetic enumeration failure"),
            ),
        ),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )

    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = Clock()
    with (
        mock.patch.object(core, "discover") as discover,
        mock.patch(
            "watchman_coordinator2_core.time.monotonic",
            side_effect=clock.monotonic,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.sleep",
            side_effect=clock.sleep,
        ),
    ):
        try:
            core._discover_complete_set_for_global_operation(
                timeout_seconds=0.5,
            )
        except UsbSetReenumeratingError as error:
            assert any(
                "enumeration unavailable" in item for item in error.missing_serials
            )
        else:
            raise AssertionError("enumeration failure bypassed the set guard")
    discover.assert_not_called()


def test_fixed_aware_discovery_rejects_a_disappearing_stock_receiver() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(uid=radio.physical_uid, device=radio.device)
    stock = OrdinaryDongle(
        uid="READONLY-STOCK-1",
        serial="AABBCCDDEE-STOCK",
        product="Valve VR Radio",
        watchman_id=0xAABBCCDDEE,
        channels=(5, 10, 17, 25, 27, 35, 39),
        domain="USB-TEST",
        source="STOCK",
        blocks_optimization=True,
    )
    complete = Discovery((cat,), 0, (), (stock,))
    without_stock = Discovery((cat,), 0, (), ())
    core = Coordinator2Core(
        api=SimpleNamespace(enumerate_watchman=lambda: [radio.device]),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    core._last_discovery = complete

    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = Clock()
    with (
        mock.patch.object(
            core,
            "discover",
            return_value=without_stock,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.monotonic",
            side_effect=clock.monotonic,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.sleep",
            side_effect=clock.sleep,
        ),
    ):
        try:
            core._discover_complete_set_for_global_operation(
                timeout_seconds=0.1,
                include_ordinary=True,
            )
        except UsbSetReenumeratingError as error:
            assert stock.serial in error.missing_serials
        else:
            raise AssertionError("a previously visible STOCK receiver vanished")


def test_mutating_discovery_counts_duplicate_usb_serials() -> None:
    serial = "1122334455-CAT"
    first_radio = fake_radio(
        0,
        "0000000000000001",
        serial,
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second_radio = fake_radio(
        1,
        "0000000000000002",
        serial,
        UNIFIED_ROLE_PRIMARY,
        (5, 10, 17, 25, 27, 35, 39),
    )
    first = SimpleNamespace(uid=first_radio.physical_uid, device=first_radio.device)
    second = SimpleNamespace(uid=second_radio.physical_uid, device=second_radio.device)
    partial = Discovery((first,), 0, ())
    complete = Discovery((first, second), 0, ())
    api = SimpleNamespace(
        enumerate_watchman=lambda: [first_radio.device, second_radio.device],
    )
    core = Coordinator2Core(
        api=api,
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "discover",
            side_effect=(
                partial,
                partial,
                partial,
                partial,
                complete,
                complete,
                complete,
                complete,
            ),
        ) as discover,
        mock.patch("watchman_coordinator2_core.time.sleep"),
    ):
        result = core._discover_complete_set_for_global_operation(
            timeout_seconds=1.0,
        )
    assert result is complete
    assert discover.call_count == 8


def test_mutating_discovery_scales_timeout_for_many_slow_dongles() -> None:
    radios = tuple(
        fake_radio(
            index,
            f"{index + 1:016X}",
            f"{index + 1:010X}-CAT",
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        )
        for index in range(11)
    )
    dongles = tuple(
        SimpleNamespace(uid=radio.physical_uid, device=radio.device) for radio in radios
    )
    complete = Discovery(dongles, 0, ())
    api = SimpleNamespace(
        enumerate_watchman=lambda: [radio.device for radio in radios],
    )
    core = Coordinator2Core(
        api=api,
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )

    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = Clock()

    def slow_discovery() -> Discovery:
        clock.now += 1.75
        return complete

    with (
        mock.patch.object(
            core,
            "discover",
            side_effect=slow_discovery,
        ) as discover,
        mock.patch(
            "watchman_coordinator2_core.time.monotonic",
            side_effect=clock.monotonic,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.sleep",
            side_effect=clock.sleep,
        ),
    ):
        result = core._discover_complete_set_for_global_operation(
            timeout_seconds=5.0,
        )
    assert result is complete
    assert discover.call_count == 4
    assert clock.now > 7.0


def test_mutating_discovery_never_forgets_a_last_visible_dongle() -> None:
    first_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second_radio = fake_radio(
        1,
        "0000000000000002",
        "66778899AA-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 10, 17, 25, 27, 35, 39),
    )
    first = SimpleNamespace(uid=first_radio.physical_uid, device=first_radio.device)
    second = SimpleNamespace(uid=second_radio.physical_uid, device=second_radio.device)
    partial = Discovery((first,), 0, ())
    complete = Discovery((first, second), 0, ())
    core = Coordinator2Core(
        api=SimpleNamespace(enumerate_watchman=lambda: [first_radio.device]),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    core._last_discovery = complete

    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = Clock()

    def slow_partial_discovery() -> Discovery:
        clock.now += 2.5
        return partial

    with (
        mock.patch.object(
            core,
            "discover",
            side_effect=slow_partial_discovery,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.monotonic",
            side_effect=clock.monotonic,
        ),
        mock.patch(
            "watchman_coordinator2_core.time.sleep",
            side_effect=clock.sleep,
        ),
    ):
        try:
            core._discover_complete_set_for_global_operation(
                timeout_seconds=0.1,
            )
        except UsbSetReenumeratingError as error:
            assert error.missing_serials == (second_radio.device.serial,)
        else:
            raise AssertionError("a previously visible CAT was silently omitted")


def test_mutating_discovery_accepts_deviceid_serial_changes_for_same_uids() -> None:
    old_radios = tuple(
        fake_radio(
            index,
            f"{index + 1:016X}",
            f"{index + 1:010X}-CAT",
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        )
        for index in range(2)
    )
    new_radios = tuple(
        fake_radio(
            index,
            old_radios[index].physical_uid,
            f"{index + 101:010X}-CAT",
            UNIFIED_ROLE_PRIMARY,
            (5, 10, 17, 25, 27, 35, 39),
        )
        for index in range(2)
    )
    before = Discovery(
        tuple(
            SimpleNamespace(uid=radio.physical_uid, device=radio.device)
            for radio in old_radios
        ),
        0,
        (),
    )
    after = Discovery(
        tuple(
            SimpleNamespace(uid=radio.physical_uid, device=radio.device)
            for radio in new_radios
        ),
        0,
        (),
    )
    core = Coordinator2Core(
        api=SimpleNamespace(
            enumerate_watchman=lambda: [radio.device for radio in new_radios],
        ),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    core._last_discovery = before
    with (
        mock.patch.object(
            core,
            "discover",
            return_value=after,
        ) as discover,
        mock.patch("watchman_coordinator2_core.time.sleep"),
    ):
        result = core._discover_complete_set_for_global_operation(
            timeout_seconds=1.0,
        )
    assert result is after
    assert discover.call_count == 4


def test_local_uid_resolution_is_constant_time_with_thirty_dongles() -> None:
    cached = tuple(
        SimpleNamespace(
            uid=f"{index + 1:016X}",
            device=fake_radio(
                index,
                f"{index + 1:016X}",
                f"{index + 1:010X}-CAT",
                UNIFIED_ROLE_PRIMARY,
                (4, 7, 16, 24, 26, 36, 38),
            ).device,
        )
        for index in range(30)
    )
    enumerate_watchman = mock.Mock(
        side_effect=AssertionError("local lookup enumerated the USB set"),
    )
    core = Coordinator2Core(
        api=SimpleNamespace(enumerate_watchman=enumerate_watchman),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    core._universal_cache = {item.uid: item for item in cached}
    selected = cached[22]
    with (
        mock.patch.object(
            core,
            "_read_selected_universal",
            return_value=selected,
        ) as read_selected,
        mock.patch.object(
            core,
            "_discover_complete_set_for_global_operation",
            side_effect=AssertionError("local lookup ran the global guard"),
        ),
    ):
        found = core._find_universal_by_uid(
            selected.uid.lower(),
            timeout_seconds=0.0,
        )
    assert found is selected
    read_selected.assert_called_once_with(
        selected,
        selected.device,
        selected.uid,
    )
    enumerate_watchman.assert_not_called()


def test_local_uid_resolution_reenumerates_the_dongle_product_after_usb_reset() -> None:
    radio = fake_radio(
        0,
        "00000000000000A1",
        "1234567890-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cached = SimpleNamespace(uid=radio.physical_uid, device=radio.device)
    moved_device = replace(radio.device, path="new-hid-path-after-usb-reset")
    live = SimpleNamespace(uid=radio.physical_uid, device=moved_device)
    api = SimpleNamespace(
        enumerate_watchman=mock.Mock(
            return_value=[
                replace(moved_device, product="Kotletka Coordinator 2.0"),
                moved_device,
            ]
        ),
    )
    core = Coordinator2Core(
        api=api,
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    core._universal_cache = {cached.uid: cached}

    def read_selected(_cached: object, device: HidDevice, uid: str) -> object | None:
        assert uid == cached.uid
        if device.path == cached.device.path:
            raise OSError("stale HID path")
        if device.product != "Kotletka Dongle 2.0":
            raise AssertionError("the application product was treated as a dongle")
        return live

    with mock.patch.object(
        core,
        "_read_selected_universal",
        side_effect=read_selected,
    ) as read_selected_mock:
        found = core._find_universal_by_uid(cached.uid, timeout_seconds=0.0)
    assert found is live
    api.enumerate_watchman.assert_called_once()
    assert read_selected_mock.call_count == 2


def test_monitor_usb_probe_uses_only_hid_metadata_for_thirty_dongles() -> None:
    devices = [
        fake_radio(
            index,
            f"{index + 1:016X}",
            f"{index + 1:010X}-CAT",
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        ).device
        for index in range(30)
    ]
    api = SimpleNamespace(enumerate_watchman=lambda: list(devices))
    core = Coordinator2Core(
        api=api,
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    core._hid_fingerprint = core._current_hid_fingerprint()
    assert core.usb_set_changed() is False

    devices.pop()
    assert core.usb_set_changed() is True


def usb_core(directory: str, devices: list[HidDevice]) -> Coordinator2Core:
    return Coordinator2Core(
        api=SimpleNamespace(
            enumerate_watchman=lambda: list(devices),
            enumerate_paths=lambda: [device.path for device in devices],
        ),
        settings=Settings(Path(directory) / "settings.json"),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(snapshot=lambda *_args: {}),
    )


def cat_radios(count: int) -> list[ManagedRadio]:
    return [
        fake_radio(
            index,
            f"{index + 1:016X}",
            f"{index + 1:010X}-CAT",
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        )
        for index in range(count)
    ]


def test_dongle_unplugged_during_the_scan_is_noticed_afterwards() -> None:
    radios = cat_radios(3)
    devices = [radio.device for radio in radios]

    def scan(_api: object) -> tuple[list[ManagedRadio], list[FixedRadio], list[str]]:
        # The list was read; the dongle goes while the scan is still running.
        devices.pop()
        return radios, [], []

    with tempfile.TemporaryDirectory() as directory:
        core = usb_core(directory, devices)
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable", side_effect=scan
        ):
            discovery = core.discover()
        assert len(discovery.dongles) == 3
        assert core.usb_set_changed(discovery) is True


def test_usb_set_is_compared_for_the_set_the_monitor_uses() -> None:
    radios = cat_radios(2)
    devices = [radio.device for radio in radios]
    with tempfile.TemporaryDirectory() as directory:
        core = usb_core(directory, devices)
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            side_effect=lambda _api: (
                [radio for radio in radios if radio.device in devices], [], []),
        ):
            shown = core.discover()
            assert core.usb_set_changed(shown) is False
            devices.pop()
            newest = core.discover()
        # Nothing changed since the newest scan, but the table shows the older.
        assert core.usb_set_changed(newest) is False
        assert core.usb_set_changed(shown) is True


def test_drop_unplugged_removes_only_absent_dongles() -> None:
    radios = cat_radios(3)
    devices = [radio.device for radio in radios]
    legacy = replace(
        fake_radio(7, "F" * 16, "0707070707-LYX", UNIFIED_ROLE_PRIMARY,
                   (4, 7, 16, 24, 26, 36, 38)),
        unified=None,
    )
    everything = [*radios, legacy]
    devices.append(legacy.device)
    with tempfile.TemporaryDirectory() as directory:
        core = usb_core(directory, devices)
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            side_effect=lambda _api: (everything, [], []),
        ):
            discovery = core.discover()
        assert (len(discovery.dongles), len(discovery.ordinary)) == (3, 1)
        assert core.drop_unplugged(discovery) is discovery

        # Present, but Windows did not let it be opened this time.
        api = core.api
        core.api = SimpleNamespace(
            enumerate_watchman=lambda: list(devices[1:]),
            enumerate_paths=api.enumerate_paths,
        )
        assert core.drop_unplugged(discovery) is discovery
        core.api = api

        del devices[0], devices[-1]
        left = core.drop_unplugged(discovery)
        assert [item.uid for item in left.dongles] == [
            radio.physical_uid for radio in radios[1:]]
        assert left.ordinary == ()
        assert core.usb_set_changed(left) is False
        assert core._last_discovery == left
        assert sorted(core._universal_cache) == [
            radio.physical_uid for radio in radios[1:]]
        assert core._ordinary_cache == {}


def test_drop_unplugged_leaves_a_moved_dongle_to_the_full_scan() -> None:
    radios = cat_radios(2)
    devices = [radio.device for radio in radios]
    with tempfile.TemporaryDirectory() as directory:
        core = usb_core(directory, devices)
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            side_effect=lambda _api: (radios, [], []),
        ):
            discovery = core.discover()
        # A new DeviceID or another port is a new path of the same dongle.
        devices[0] = replace(devices[0], path=devices[0].path.replace("fake0", "moved"))
        assert core.drop_unplugged(discovery) is discovery
        assert core.usb_set_changed(discovery) is True


def test_monitor_adds_ordinary_without_private_feature_transactions() -> None:
    ordinary = OrdinaryDongle(
        uid="READONLY-0123456789ABCDEF",
        serial="0102030405-STOCK",
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(4, 7, 16, 24, 26, 36, 38),
        domain="USB-TEST",
        source="STOCK",
    )

    class Api:
        def feature_transaction(self, *_args: object, **_kwargs: object) -> bytes:
            raise AssertionError("read-only STOCK row attempted a private command")

    core = Coordinator2Core(
        api=Api(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
    )
    rows = core.monitor(Discovery((), 0, (), (ordinary,)))
    assert len(rows) == 1
    row = rows[0]
    assert row.serial == ordinary.serial
    assert row.role == "STOCK"
    assert row.read_only is True
    assert row.channels == ordinary.channels
    assert row.rssi_dbm == (None,) * 7
    assert row.sync_runtime_state == "NOT_APPLICABLE"


def test_monitor_shows_live_hid_tracker_on_stock_without_extra_radio_probe() -> None:
    device = fake_radio(
        0,
        "0000000000000001",
        "0102030405-1YX",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    ).device
    ordinary = OrdinaryDongle(
        uid="READONLY-0123456789ABCDEF",
        serial=device.serial,
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(4, 7, 16, 24, 26, 36, 38),
        domain="USB-TEST",
        source="STOCK",
        device=device,
    )

    class Resolver:
        def snapshot(
            self,
            active: dict[str, tuple[str, HidDevice]],
            visible: dict[str, tuple[str, HidDevice]],
        ) -> dict[str, str]:
            assert active == {}
            assert visible == {
                ordinary.uid: (ordinary.uid, device, device.serial),
            }
            return {ordinary.uid: "LHR-3AE41C2D"}

    class Api:
        def feature_transaction(self, *_args: object, **_kwargs: object) -> bytes:
            raise AssertionError("STOCK tracker display attempted a radio probe")

    core = Coordinator2Core(
        api=Api(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=Resolver(),
    )
    row = core.monitor(Discovery((), 0, (), (ordinary,)))[0]
    assert row.tracker_connected
    assert row.tracker_serial == "LHR-3AE41C2D"


def test_stock_fallback_observer_stops_after_imu_link_becomes_authoritative() -> None:
    device = fake_radio(
        0,
        "0000000000000001",
        "0102030405-1YX",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    ).device
    ordinary = OrdinaryDongle(
        uid="READONLY-IMU-AUTHORITY",
        serial=device.serial,
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(4, 7, 16, 24, 26, 36, 38),
        domain="USB-TEST",
        source="STOCK",
        device=device,
    )

    class Resolver:
        calls: list[tuple[set[str], set[str]]] = []

        def snapshot(
            self,
            active: dict[str, tuple[str, HidDevice]],
            visible: dict[str, tuple[str, HidDevice]],
        ) -> dict[str, str]:
            self.calls.append((set(active), set(visible)))
            return {
                uid: "LHR-3AE41C2D"
                for uid in active
            }

    resolver = Resolver()
    core = Coordinator2Core(
        api=SimpleNamespace(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=resolver,
    )
    discovery = Discovery((), 0, (), (ordinary,))

    core.set_tracker_hid_link_state(ordinary.uid, True)
    connected = core.monitor(discovery)[0]
    assert resolver.calls[-1] == ({ordinary.uid}, set())
    assert connected.tracker_connected
    assert connected.tracker_serial == "LHR-3AE41C2D"
    assert connected.tracker_link == "CONNECTED"
    assert connected.tracker_identity == "KNOWN"

    core.set_tracker_hid_link_state(ordinary.uid, False)
    disconnected = core.monitor(discovery)[0]
    assert resolver.calls[-1] == (set(), set())
    assert not disconnected.tracker_connected
    assert disconnected.tracker_serial == ""
    assert disconnected.tracker_link == "DISCONNECTED"
    assert disconnected.tracker_identity == "NONE"


def test_duplicate_receiver_serials_keep_tracker_identity_scoped_by_uid() -> None:
    serial = "0102030405-1YX"
    first_device = replace(
        fake_radio(
            0,
            "0000000000000001",
            serial,
            UNIFIED_ROLE_PRIMARY,
            (4, 7, 16, 24, 26, 36, 38),
        ).device,
        path=r"\\?\hid#vid_28de&pid_2101#duplicate-first",
    )
    second_device = replace(
        first_device,
        index=1,
        path=r"\\?\hid#vid_28de&pid_2101#duplicate-second",
    )
    ordinary = (
        OrdinaryDongle(
            uid="READONLY-DUPLICATE0001",
            serial=serial,
            product=first_device.product,
            watchman_id=0x0102030405,
            channels=(4, 7, 16, 24, 26, 36, 38),
            domain="USB-TEST",
            source="STOCK",
            device=first_device,
        ),
        OrdinaryDongle(
            uid="READONLY-DUPLICATE0002",
            serial=serial,
            product=second_device.product,
            watchman_id=0x0102030405,
            channels=(4, 7, 16, 24, 26, 36, 38),
            domain="USB-TEST",
            source="STOCK",
            device=second_device,
        ),
    )

    class Resolver:
        def snapshot(
            self,
            active: dict[str, tuple[str, HidDevice]],
            visible: dict[str, tuple[str, HidDevice]],
        ) -> dict[str, str]:
            assert active == {}
            assert set(visible) == {item.uid for item in ordinary}
            return {
                ordinary[0].uid: "LHR-11111111",
                ordinary[1].uid: "LHR-22222222",
            }

    core = Coordinator2Core(
        api=SimpleNamespace(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=Resolver(),
    )
    rows = core.monitor(Discovery((), 0, (), ordinary))
    by_uid = {row.uid: row for row in rows}
    assert by_uid[ordinary[0].uid].tracker_serial == "LHR-11111111"
    assert by_uid[ordinary[1].uid].tracker_serial == "LHR-22222222"
    assert all(row.tracker_connected for row in rows)


def test_tracker_resolver_internal_typeerror_is_not_retried_as_an_old_api() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(
        uid=radio.physical_uid,
        radio=radio,
        device=radio.device,
        unified=radio.unified,
        role=UNIFIED_ROLE_PRIMARY,
        channels=radio.state.radio_channels,
        domain="USB-TEST",
    )

    class Resolver:
        calls = 0

        def snapshot(self, _active: object, _visible: object) -> object:
            self.calls += 1
            raise TypeError("synthetic resolver defect")

    resolver = Resolver()
    core = Coordinator2Core(
        api=SimpleNamespace(feature_transaction=lambda *_args, **_kwargs: b""),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=resolver,
    )
    sync = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=2,
        effective_mode=2,
        locked=True,
        ppi_owned=True,
        expected_phase_us=0,
        phase_error_us=0,
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=radio.unified,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=sync,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            return_value=SimpleNamespace(
                per_hop_average_dbm=(None,) * 7,
                total_valid_packets=0,
                per_hop_sample_counts=(0,) * 7,
            ),
        ),
    ):
        try:
            core.monitor(Discovery((cat,), 0, ()))
        except TypeError as error:
            assert "synthetic resolver defect" in str(error)
        else:
            raise AssertionError("resolver TypeError was swallowed")
    assert resolver.calls == 1


def test_optimizer_exposes_both_fixed_aware_and_managed_only_scopes() -> None:
    cat_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(
        uid=cat_radio.physical_uid,
        radio=cat_radio,
        role=UNIFIED_ROLE_PRIMARY,
        device=cat_radio.device,
    )
    ordinary = OrdinaryDongle(
        uid="READONLY-0123456789ABCDEF",
        serial="0102030405-STOCK",
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(4, 7, 16, 24, 26, 36, 38),
        domain="USB-TEST",
        source="STOCK",
    )
    discovery = Discovery((cat,), 0, (), (ordinary,))
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    managed_plan = SimpleNamespace(fixed_radios=())
    fixed_plan = SimpleNamespace(fixed_radios=(ordinary,))
    with (
        mock.patch.object(
            core,
            "discover",
            return_value=discovery,
        ) as discover,
        mock.patch.object(
            core,
            "_discover_complete_set_for_global_operation",
            side_effect=AssertionError(
                "read-only preview must not run the write guard"
            ),
        ),
        mock.patch(
            "watchman_coordinator2_core.optimize_scope",
            side_effect=(managed_plan, fixed_plan),
        ) as optimizer,
    ):
        assert core.preview_optimization(include_fixed=False) is managed_plan
        assert core.preview_optimization(include_fixed=True) is fixed_plan

    assert discover.call_count == 2
    first, second = optimizer.call_args_list
    assert len(first.args[1]) == 1
    assert first.kwargs["scope"] == "managed-only"
    assert len(second.args[1]) == 1
    assert second.args[1][0].serial == ordinary.serial
    assert second.kwargs["scope"] == "with-fixed"


def test_fixed_aware_plan_rejects_changed_ordinary_dongle_snapshot() -> None:
    cat_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(
        uid=cat_radio.physical_uid,
        radio=cat_radio,
        role=UNIFIED_ROLE_PRIMARY,
        device=cat_radio.device,
    )
    original_fixed = FixedRadio(
        serial="0102030405-STOCK",
        product="Valve Watchman Dongle",
        watchman_id=0x0102030405,
        channels=(4, 7, 16, 24, 26, 36, 38),
    )
    changed = OrdinaryDongle(
        uid="READONLY-CHANGED",
        serial="AABBCCDDEE-STOCK",
        product="Valve Watchman Dongle",
        watchman_id=0xAABBCCDDEE,
        channels=(5, 10, 17, 25, 27, 35, 39),
        domain="USB-TEST",
        source="STOCK",
    )
    discovery = Discovery((cat,), 0, (), (changed,))
    plan = SimpleNamespace(
        assignments=(
            SimpleNamespace(
                physical_uid=cat.uid,
                current_watchman_id=cat_radio.state.watchman_id,
            ),
        ),
        fixed_radios=(original_fixed,),
    )
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "_discover_complete_set_for_global_operation",
            return_value=discovery,
        ),
        mock.patch("watchman_coordinator2_core.apply_plan") as apply,
    ):
        try:
            core.apply_optimization_and_sync(plan, include_fixed=True)
        except RuntimeError as error:
            assert "ordinary/fixed dongle set changed" in str(error)
        else:
            raise AssertionError("stale fixed-aware plan was applied")
    apply.assert_not_called()


def test_plan_apply_rejects_a_missing_planned_uid_after_write() -> None:
    first_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second_radio = fake_radio(
        1,
        "0000000000000002",
        "66778899AA-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 10, 17, 25, 27, 35, 39),
    )
    first = SimpleNamespace(
        uid=first_radio.physical_uid,
        radio=first_radio,
        device=first_radio.device,
        role=UNIFIED_ROLE_PRIMARY,
        channels=first_radio.state.radio_channels,
    )
    second = SimpleNamespace(
        uid=second_radio.physical_uid,
        radio=second_radio,
        device=second_radio.device,
        role=UNIFIED_ROLE_PRIMARY,
        channels=second_radio.state.radio_channels,
    )
    before = Discovery((first, second), 0, ())
    after = Discovery((first,), 0, ())
    assignments = tuple(
        SimpleNamespace(
            physical_uid=item.uid,
            current_watchman_id=item.radio.state.watchman_id,
            planned_watchman_id=item.radio.state.watchman_id,
            channels=item.channels,
            sync_phase_us=0,
        )
        for item in (first, second)
    )
    plan = SimpleNamespace(assignments=assignments, fixed_radios=())
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "_discover_complete_set_for_global_operation",
            side_effect=(before, after),
        ),
        mock.patch(
            "watchman_coordinator2_core.apply_plan",
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=SimpleNamespace(requested_mode=0),
        ),
        mock.patch.object(core, "_apply_sync") as apply_sync,
    ):
        with mock.patch.object(core, "_rollback_optimization_snapshot"):
            try:
                core.apply_optimization_and_sync(plan)
            except RuntimeError as error:
                assert "missing planned CAT" in str(error)
            else:
                raise AssertionError("missing planned CAT was accepted")
    apply_sync.assert_not_called()


def test_primary_rssi_uses_cumulative_atomic_windows_without_clear() -> None:
    cat = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )

    class Api:
        def __init__(self) -> None:
            self.clears: list[tuple[object, int, bytes, bool]] = []

        def feature_transaction(
            self,
            device: object,
            command: int,
            payload: bytes = b"",
            *,
            read_response: bool = True,
        ) -> bytes:
            self.clears.append((device, command, payload, read_response))
            return b""

    api = Api()
    core = Coordinator2Core(
        api=api,
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
    )
    discovery = Discovery(
        dongles=(
            SimpleNamespace(
                uid=cat.physical_uid,
                device=cat.device,
                unified=cat.unified,
                role=UNIFIED_ROLE_PRIMARY,
                channels=cat.state.radio_channels,
                domain="USB-TEST",
            ),
        ),
        ignored_count=0,
        warnings=(),
    )
    sync = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=2,
        effective_mode=2,
        locked=True,
        ppi_owned=True,
        expected_phase_us=750,
        phase_error_us=1,
    )
    rssi_reports = iter(
        (
            SimpleNamespace(
                total_valid_packets=100,
                cumulative_valid_packets=100,
                cumulative_atomic=True,
                per_hop_average_dbm=(-40, -41, -42, -43, -44, -45, -46),
                per_hop_sample_counts=(10, 10, 10, 10, 10, 10, 10),
            ),
            SimpleNamespace(
                total_valid_packets=100,
                cumulative_valid_packets=200,
                cumulative_atomic=True,
                per_hop_average_dbm=(-50, -51, -52, -53, -54, -55, -56),
                per_hop_sample_counts=(11, 11, 11, 11, 11, 11, 11),
            ),
            SimpleNamespace(
                total_valid_packets=20,
                cumulative_valid_packets=20,
                cumulative_atomic=True,
                per_hop_average_dbm=(-60, -61, -62, -63, -64, -65, -66),
                per_hop_sample_counts=(2, 2, 2, 2, 2, 2, 2),
            ),
        )
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=cat.unified,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=sync,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            side_effect=lambda *_args: next(rssi_reports),
        ),
    ):
        first = core.monitor(discovery)[0]
        second = core.monitor(discovery)[0]
        rebooted = SimpleNamespace(
            **{
                **vars(cat.unified),
                "boot_cookie": cat.unified.boot_cookie + 1,
                "sof_count": 1,
            }
        )
        with mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=rebooted,
        ):
            after_reset = core.monitor(discovery)[0]
    assert first.rssi_dbm == (None,) * 7
    assert second.rssi_dbm == (-50, -51, -52, -53, -54, -55, -56)
    assert after_reset.rssi_dbm == (None,) * 7
    # The only feature transaction the monitor issues itself is the read-only
    # hop-plan capability query (0xA9); nothing clears or writes a counter.
    assert all(
        command == 0xA9 and payload == b"" and read_response
        for _device, command, payload, read_response in api.clears
    )


def test_pairing_fast_probe_reads_only_the_selected_cat() -> None:
    first_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second_radio = fake_radio(
        1,
        "0000000000000002",
        "6677889900-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 8, 17, 25, 27, 37, 39),
    )
    first = UniversalDongle(first_radio, "USB-A")
    second = UniversalDongle(second_radio, "USB-B")
    resolver = SimpleNamespace(observe_live_receiver=mock.Mock(return_value=""))
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=resolver,
    )
    core._universal_cache = {first.uid: first, second.uid: second}

    def report(total: int, sample: int) -> SimpleNamespace:
        return SimpleNamespace(
            total_valid_packets=total,
            cumulative_valid_packets=total,
            cumulative_atomic=True,
            per_hop_average_dbm=(-50,) * 7,
            per_hop_sample_counts=(sample,) * 7,
        )

    reports = iter((report(100, 10), report(104, 11)))
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=first.unified,
        ) as read_control,
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            side_effect=lambda *_args: next(reports),
        ) as read_rssi,
        mock.patch(
            "watchman_coordinator2_core.read_pairing_diagnostic",
            return_value=SimpleNamespace(protocol_major=1),
        ) as read_pairing_diag,
        mock.patch.object(
            core,
            "discover",
            side_effect=AssertionError("fast pairing probe scanned every dongle"),
        ),
    ):
        assert not core.poll_pairing_link(first.uid.lower())
        assert core.poll_pairing_link(first.uid)

    assert [call.args[1] for call in read_control.call_args_list] == [
        first.device,
        first.device,
    ]
    assert [call.args[1] for call in read_rssi.call_args_list] == [
        first.device,
        first.device,
    ]
    assert [call.args[1] for call in read_pairing_diag.call_args_list] == [
        first.device,
        first.device,
    ]
    resolver.observe_live_receiver.assert_called_once_with(
        first.uid,
        first.uid,
        first.device,
        first.device.serial,
    )
    assert first.uid in core.tracker_last_valid
    assert second.uid not in core.rssi_epochs


def test_pairing_fast_probe_retries_one_stale_private_report() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = UniversalDongle(radio, "USB-A")
    audit = RecordingAudit()
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(observe_live_receiver=mock.Mock()),
        audit=audit,
    )
    core._universal_cache = {cat.uid: cat}
    rssi = SimpleNamespace(
        total_valid_packets=10,
        cumulative_valid_packets=10,
        cumulative_atomic=True,
        per_hop_average_dbm=(-50,) * 7,
        per_hop_sample_counts=(1,) * 7,
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            side_effect=(
                ValueError("invalid Watchman diagnostic response for command 0xC2"),
                cat.unified,
            ),
        ) as read_control,
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            return_value=rssi,
        ) as read_rssi,
        mock.patch(
            "watchman_coordinator2_core.read_pairing_diagnostic",
            side_effect=OSError("C4 unsupported"),
        ) as read_pairing_diag,
    ):
        assert not core.poll_pairing_link(cat.uid)

    assert read_control.call_count == 2
    read_rssi.assert_called_once_with(core.api, cat.device)
    read_pairing_diag.assert_called_once_with(core.api, cat.device)
    assert any(
        event == "pairing.fast_link_probe.retry" for event, _details in audit.records
    )


def test_pairing_fast_probe_retries_stale_c4_without_disabling_it() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = UniversalDongle(radio, "USB-A")
    audit = RecordingAudit()
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(observe_live_receiver=mock.Mock()),
        audit=audit,
    )
    core._universal_cache = {cat.uid: cat}
    rssi = SimpleNamespace(
        total_valid_packets=10,
        cumulative_valid_packets=10,
        cumulative_atomic=True,
        per_hop_average_dbm=(-50,) * 7,
        per_hop_sample_counts=(1,) * 7,
    )
    diagnostic = SimpleNamespace(flags=0x1C)
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=cat.unified,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            return_value=rssi,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_pairing_diagnostic",
            side_effect=(
                ValueError("invalid Watchman diagnostic response for command 0xC4"),
                diagnostic,
            ),
        ) as read_pairing_diag,
    ):
        result = core.poll_pairing_link(cat.uid)

    assert not result
    assert result.diagnostic is diagnostic
    assert result.diagnostic_error == ""
    assert read_pairing_diag.call_count == 2
    assert cat.uid not in core._pairing_diag_retry_after
    assert any(
        event == "pairing.radio_state_probe.retry" for event, _details in audit.records
    )


def test_pairing_c4_failure_uses_short_backoff_not_permanent_disable() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = UniversalDongle(radio, "USB-A")
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(observe_live_receiver=mock.Mock()),
    )
    core._universal_cache = {cat.uid: cat}
    reports = iter(
        (
            SimpleNamespace(
                total_valid_packets=value,
                cumulative_valid_packets=value,
                cumulative_atomic=True,
                per_hop_average_dbm=(-50,) * 7,
                per_hop_sample_counts=(1,) * 7,
            )
            for value in (10, 10, 10)
        )
    )
    diagnostic = SimpleNamespace(flags=0x1C)
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=cat.unified,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            side_effect=lambda *_args: next(reports),
        ),
        mock.patch(
            "watchman_coordinator2_core.read_pairing_diagnostic",
            side_effect=(OSError("temporary C4 failure"), diagnostic),
        ) as read_pairing_diag,
    ):
        first = core.poll_pairing_link(cat.uid)
        second = core.poll_pairing_link(cat.uid)
        assert read_pairing_diag.call_count == 1
        path, cookie, _retry_after, error = core._pairing_diag_retry_after[cat.uid]
        core._pairing_diag_retry_after[cat.uid] = (path, cookie, 0.0, error)
        third = core.poll_pairing_link(cat.uid)

    assert first.diagnostic is None
    assert second.diagnostic is None
    assert second.diagnostic_error == "temporary C4 failure"
    assert third.diagnostic is diagnostic
    assert read_pairing_diag.call_count == 2
    assert cat.uid not in core._pairing_diag_retry_after


def test_pairing_rearm_verifies_off_before_restoring_on() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = UniversalDongle(radio, "USB-A")
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(),
    )
    core._universal_cache = {cat.uid: cat}
    with (
        mock.patch.object(
            core,
            "_find_pairing_receiver",
            return_value=(cat.device, cat.device.serial, True),
        ),
        mock.patch.object(
            core,
            "_wait_pairing_radio_request",
            side_effect=(True, True),
        ) as wait_state,
        mock.patch(
            "watchman_coordinator2_core.set_valve_pairing",
        ) as set_pairing,
    ):
        result = core.rearm_pairing(cat.uid.lower(), timeout_ms=7250)

    assert result == PairingRearmResult(
        receiver_uid=cat.uid,
        receiver_serial=cat.device.serial,
        timeout_ms=7250,
        disabled_verified=True,
        enabled_verified=True,
    )
    assert set_pairing.call_args_list == [
        mock.call(core.api, cat.device, False),
        mock.call(core.api, cat.device, True, timeout_ms=7250),
    ]
    assert wait_state.call_args_list == [
        mock.call(cat.device, enabled=False),
        mock.call(cat.device, enabled=True),
    ]


def test_pairing_transition_wait_requires_latch_and_real_radio_window() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = UniversalDongle(radio, "USB-A")
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(),
    )
    # These intermediate samples are the dangerous states: relying on the
    # request latch alone would accept them and let OFF/ON collapse.
    latch_cleared_radio_alive = SimpleNamespace(
        pairing_requested=False,
        pairing_radio_window_active=True,
    )
    fully_off = SimpleNamespace(
        pairing_requested=False,
        pairing_radio_window_active=False,
    )
    latch_set_radio_not_started = SimpleNamespace(
        pairing_requested=True,
        pairing_radio_window_active=False,
    )
    fully_on = SimpleNamespace(
        pairing_requested=True,
        pairing_radio_window_active=True,
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_pairing_diagnostic",
            side_effect=(
                latch_cleared_radio_alive,
                fully_off,
                latch_set_radio_not_started,
                fully_on,
            ),
        ) as read_diagnostic,
        mock.patch(
            "watchman_coordinator2_core.time.sleep",
        ) as wait,
    ):
        assert core._wait_pairing_radio_request(cat.device, enabled=False)
        assert core._wait_pairing_radio_request(cat.device, enabled=True)

    assert read_diagnostic.call_count == 4
    assert wait.call_count == 2


def test_incremental_live_observation_preserves_other_tracker_links() -> None:
    first = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second = fake_radio(
        1,
        "0000000000000002",
        "6677889900-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 8, 17, 25, 27, 37, 39),
    )
    resolver = LiveTrackerResolver(object())
    resolver.active = {
        first.physical_uid: (
            first.physical_uid,
            first.device,
            first.device.serial,
        ),
        second.physical_uid: (
            second.physical_uid,
            second.device,
            second.device.serial,
        ),
    }
    resolver.mapping = {
        first.physical_uid: "LHR-11111111",
        second.physical_uid: "LHR-22222222",
    }

    observed = resolver.observe_live_receiver(
        first.physical_uid,
        first.physical_uid,
        first.device,
        first.device.serial,
    )

    assert observed == "LHR-11111111"
    assert resolver.mapping == {
        first.physical_uid: "LHR-11111111",
        second.physical_uid: "LHR-22222222",
    }
    assert set(resolver.active) == {
        first.physical_uid,
        second.physical_uid,
    }


def test_relationship_change_rebaselines_counters_without_false_reconnect() -> None:
    """A packet from the interval containing Unpair is not a new link."""

    cat_radio = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(
        uid=cat_radio.physical_uid,
        device=cat_radio.device,
        unified=cat_radio.unified,
        role=UNIFIED_ROLE_PRIMARY,
        channels=cat_radio.state.radio_channels,
        domain="USB-TEST",
    )
    discovery = Discovery((cat,), 0, ())

    class Resolver:
        def __init__(self) -> None:
            self.forgotten: list[str] = []

        def snapshot(
            self,
            active: dict[str, tuple[object, ...]],
            _visible: dict[str, tuple[object, ...]],
        ) -> dict[str, str]:
            return {key: "LHR-1234ABCD" for key in active}

        def diagnostics(self) -> dict[str, str]:
            return {}

        def forget(self, uid: str) -> None:
            self.forgotten.append(uid)

    resolver = Resolver()
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=resolver,
    )
    sync = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=2,
        effective_mode=2,
        locked=True,
        ppi_owned=True,
        expected_phase_us=750,
        phase_error_us=0,
    )

    def report(total: int, samples: int) -> SimpleNamespace:
        return SimpleNamespace(
            total_valid_packets=total,
            cumulative_valid_packets=total,
            cumulative_atomic=True,
            per_hop_average_dbm=(-50,) * 7,
            per_hop_sample_counts=(samples,) * 7,
        )

    reports = iter(
        (
            report(100, 10),  # Initial baseline.
            report(110, 11),  # Proven live tracker.
            report(111, 12),  # Interval straddling the relationship command.
            report(111, 12),  # No packets from a new relationship.
        )
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=cat.unified,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=sync,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            side_effect=lambda *_args, **_kwargs: next(reports),
        ),
    ):
        baseline = core.monitor(discovery)[0]
        connected = core.monitor(discovery)[0]
        assert not baseline.tracker_connected
        assert connected.tracker_connected
        assert connected.tracker_serial == "LHR-1234ABCD"

        core._forget_tracker_identity(cat.uid, rebaseline_radio=True)
        assert cat.uid not in core.rssi_epochs
        assert cat.uid not in core.rssi_last
        assert cat.uid not in core.tracker_last_valid

        post_command = core.monitor(discovery)[0]
        quiet = core.monitor(discovery)[0]

    assert not post_command.tracker_connected
    assert post_command.tracker_serial == ""
    assert not quiet.tracker_connected
    assert quiet.tracker_serial == ""
    assert resolver.forgotten == [cat.uid]


def test_stock_forget_rejects_a_read_started_before_relationship_change() -> None:
    """A pending STOCK ReadFile cannot resurrect the wiped relationship."""

    device = HidDevice(
        index=1,
        path="stock-path",
        serial="1122334455-DYX",
        product="Valve VR Radio",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )
    observer = StockHidActivityMonitor(object())
    worker = _StockActivityWorker(
        key="STOCK",
        receiver=device.serial,
        uid="READONLY-STOCK",
        device=device,
        stop_event=threading.Event(),
        last_activity=123.0,
    )
    observer.workers[worker.key] = worker
    old_generation = worker.activity_generation

    observer.forget(worker.uid)
    observer._record_activity(worker, old_generation)
    assert worker.last_activity == 0.0

    observer._record_activity(worker, worker.activity_generation)
    assert worker.last_activity > 0.0


def test_primary_rssi_holds_each_hop_for_five_seconds() -> None:
    cat = fake_radio(
        0,
        "0000000000000001",
        "1122334455-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )

    class Api:
        def feature_transaction(
            self,
            device: object,
            command: int,
            payload: bytes = b"",
            *,
            read_response: bool = True,
        ) -> bytes:
            return b""

    core = Coordinator2Core(
        api=Api(),
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=FakeDomainResolver(),
        tracker_resolver=SimpleNamespace(snapshot=lambda _active, _visible: {}),
    )
    discovery = Discovery(
        dongles=(
            SimpleNamespace(
                uid=cat.physical_uid,
                device=cat.device,
                unified=cat.unified,
                role=UNIFIED_ROLE_PRIMARY,
                channels=cat.state.radio_channels,
                domain="USB-TEST",
            ),
        ),
        ignored_count=0,
        warnings=(),
    )
    sync = SimpleNamespace(
        fault=0,
        fallback=False,
        requested_mode=2,
        effective_mode=2,
        locked=True,
        ppi_owned=True,
        expected_phase_us=750,
        phase_error_us=1,
    )
    samples = iter(
        (
            SimpleNamespace(
                total_valid_packets=0,
                per_hop_average_dbm=(None,) * 7,
                per_hop_sample_counts=(0,) * 7,
            ),
            SimpleNamespace(
                total_valid_packets=100,
                per_hop_average_dbm=(-40, -41, None, -43, -44, -45, -46),
                per_hop_sample_counts=(1, 1, 0, 1, 1, 1, 1),
            ),
            SimpleNamespace(
                total_valid_packets=200,
                per_hop_average_dbm=(None, -51, -52, None, None, None, None),
                per_hop_sample_counts=(1, 2, 1, 1, 1, 1, 1),
            ),
            SimpleNamespace(
                total_valid_packets=300,
                per_hop_average_dbm=(None,) * 7,
                per_hop_sample_counts=(1, 2, 1, 1, 1, 1, 1),
            ),
            SimpleNamespace(
                total_valid_packets=400,
                per_hop_average_dbm=(None,) * 7,
                per_hop_sample_counts=(1, 2, 1, 1, 1, 1, 1),
            ),
        )
    )
    with (
        mock.patch(
            "watchman_coordinator2_core.read_unified_control",
            return_value=cat.unified,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=sync,
        ),
        mock.patch(
            "watchman_coordinator2_core.read_primary_rssi",
            side_effect=lambda *_args, **_kwargs: next(samples),
        ),
        mock.patch(
            "watchman_coordinator2_core.time.monotonic",
            side_effect=(0.0, 1.0, 2.0, 6.0, 6.001),
        ),
    ):
        baseline = core.monitor(discovery)[0]
        fresh = core.monitor(discovery)[0]
        mixed = core.monitor(discovery)[0]
        boundary = core.monitor(discovery)[0]
        expired = core.monitor(discovery)[0]

    assert baseline.rssi_dbm == (None,) * 7
    assert fresh.rssi_dbm == (-40, -41, None, -43, -44, -45, -46)
    assert mixed.rssi_dbm == (-40, -51, -52, -43, -44, -45, -46)
    assert boundary.rssi_dbm == (-40, -51, -52, -43, -44, -45, -46)
    assert expired.rssi_dbm == (None, -51, -52, None, None, None, None)


def test_monitor_gate_timeout_returns_instead_of_hanging_forever() -> None:
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=object(), settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
        )
        core.monitor_gate_timeout_seconds = 0.05
        acquired = threading.Event()
        release = threading.Event()

        def owner() -> None:
            with core.operation_lock:
                acquired.set()
                release.wait(1.0)

        thread = threading.Thread(target=owner, daemon=True)
        thread.start()
        assert acquired.wait(1.0)
        started = time.perf_counter()
        try:
            try:
                core.monitor(Discovery((), 0, ()))
            except TimeoutError as error:
                assert "bounded HID window" in str(error)
            else:
                raise AssertionError("monitor must time out behind a mutation")
        finally:
            release.set()
            thread.join(timeout=1.0)
        assert not thread.is_alive()
        assert time.perf_counter() - started < 0.5


def test_mutation_gate_timeout_returns_instead_of_hanging_forever() -> None:
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=object(),
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
        )
        core.operation_gate_timeout_seconds = 0.05
        acquired = threading.Event()
        release = threading.Event()

        def owner() -> None:
            core.operation_lock.acquire()
            acquired.set()
            release.wait(1.0)
            core.operation_lock.release()

        thread = threading.Thread(target=owner, daemon=True)
        thread.start()
        assert acquired.wait(1.0)
        started = time.perf_counter()
        try:
            try:
                core.discover()
            except TimeoutError as error:
                assert "did not release" in str(error)
            else:
                raise AssertionError("mutation waited forever on operation_lock")
        finally:
            release.set()
        thread.join(timeout=1.0)
        assert not thread.is_alive()
        assert time.perf_counter() - started < 0.5


def test_sync_failure_restores_every_participant() -> None:
    radio_a = fake_radio(
        0,
        "0000000000000001",
        "1111111111-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    radio_b = fake_radio(
        1,
        "0000000000000002",
        "2222222222-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 10, 17, 25, 27, 35, 39),
    )
    cat_a = SimpleNamespace(
        uid=radio_a.physical_uid,
        role=UNIFIED_ROLE_PRIMARY,
        domain="USB-A",
        radio=radio_a,
        device=radio_a.device,
        unified=radio_a.unified,
    )
    cat_b = SimpleNamespace(
        uid=radio_b.physical_uid,
        role=UNIFIED_ROLE_PRIMARY,
        domain="USB-B",
        radio=radio_b,
        device=radio_b.device,
        unified=radio_b.unified,
    )
    discovery = Discovery((cat_a, cat_b), 0, ())
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}),
        domain_resolver=FakeDomainResolver(),
    )
    off = SimpleNamespace(
        protocol_family="sof-pll",
        protocol_minor=7,
        requested_mode=0,
        effective_mode=0,
        locked=False,
        ppi_owned=False,
        fault=0,
        fallback=False,
        expected_phase_us=0,
        last_frame=17,
    )
    with (
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=off,
        ),
        mock.patch.object(
            core,
            "_find_universal_by_uid",
            side_effect=lambda uid: {cat_a.uid: cat_a, cat_b.uid: cat_b}[uid],
        ),
        mock.patch(
            "watchman_coordinator2_core.set_unified_persistent_sync",
            side_effect=(
                radio_a.unified,
                RuntimeError("synthetic USB-B failure"),
            ),
        ),
        mock.patch.object(
            core,
            "_restore_sync_rollback",
            return_value=(),
        ) as restore,
    ):
        try:
            core._apply_sync(
                discovery,
                {cat_a.uid: 0, cat_b.uid: 750},
            )
        except RuntimeError as error:
            assert "synthetic USB-B failure" in str(error)
        else:
            raise AssertionError("multi-domain partial SYNC was accepted")
    restore.assert_called_once()
    assert [item.uid for item in restore.call_args.args[0]] == [
        cat_a.uid,
        cat_b.uid,
    ]
    assert restore.call_args.args[1] == (cat_a, cat_b)


def test_sync_invalid_phase_performs_no_write_or_rollback() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1111111111-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    cat = SimpleNamespace(
        uid=radio.physical_uid,
        role=UNIFIED_ROLE_PRIMARY,
        domain="USB-A",
        radio=radio,
        device=radio.device,
        unified=radio.unified,
    )
    discovery = Discovery((cat,), 0, ())
    off = SimpleNamespace(
        protocol_family="sof-pll",
        protocol_minor=7,
        requested_mode=0,
        effective_mode=0,
        locked=False,
        ppi_owned=False,
        fault=0,
        fallback=False,
        expected_phase_us=0,
        last_frame=0,
    )
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=off,
        ),
        mock.patch.object(
            core,
            "_restore_sync_rollback",
        ) as restore,
        mock.patch(
            "watchman_coordinator2_core.set_unified_persistent_sync",
        ) as persist,
    ):
        try:
            core._apply_sync(discovery, {cat.uid: 123})
        except RuntimeError as error:
            assert "no SYNC state was changed" in str(error)
        else:
            raise AssertionError("unsupported SYNC phase was accepted")

    restore.assert_not_called()
    persist.assert_not_called()


def test_disable_sync_failure_restores_every_dongle() -> None:
    first_radio = fake_radio(
        0,
        "0000000000000001",
        "1111111111-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    second_radio = fake_radio(
        1,
        "0000000000000002",
        "2222222222-CAT",
        UNIFIED_ROLE_PRIMARY,
        (5, 10, 17, 25, 27, 35, 39),
    )
    first = SimpleNamespace(
        uid=first_radio.physical_uid,
        role=UNIFIED_ROLE_PRIMARY,
        domain="USB-A",
        radio=first_radio,
        device=first_radio.device,
        unified=first_radio.unified,
    )
    second = SimpleNamespace(
        uid=second_radio.physical_uid,
        role=UNIFIED_ROLE_PRIMARY,
        domain="USB-B",
        radio=second_radio,
        device=second_radio.device,
        unified=second_radio.unified,
    )
    discovery = Discovery((first, second), 0, ())
    previous = SimpleNamespace(
        protocol_family="sof-pll",
        protocol_minor=4,
        requested_mode=2,
        effective_mode=2,
        locked=True,
        ppi_owned=True,
        fault=0,
        fallback=False,
        expected_phase_us=0,
        last_frame=17,
    )
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "_discover_complete_set_for_global_operation",
            return_value=discovery,
        ),
        mock.patch.object(
            core,
            "_read_sync_retry",
            return_value=previous,
        ),
        mock.patch.object(
            core,
            "_disable_sync_retry",
            side_effect=(None, RuntimeError("synthetic disable failure")),
        ),
        mock.patch.object(
            core,
            "_restore_sync_rollback",
            return_value=(),
        ) as restore,
    ):
        try:
            core.disable_sync()
        except RuntimeError as error:
            assert "every dongle was restored" in str(error)
        else:
            raise AssertionError("partial SYNC disable was accepted")

    snapshot = restore.call_args.args[0]
    assert [entry.uid for entry in snapshot] == [first.uid, second.uid]
    assert restore.call_args.args[1] == discovery.dongles


def test_release_gate_rejects_non_autonomous_or_old_universal_firmware() -> None:
    current = fake_radio(
        0,
        "0000000000000001",
        "1111111111-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    non_autonomous = replace(
        current,
        unified=SimpleNamespace(
            **{
                **vars(current.unified),
                "autonomous_sync_supported": False,
            }
        ),
    )
    old_abi = replace(
        current,
        unified=SimpleNamespace(
            **{
                **vars(current.unified),
                "abi_version": 0x00010100,
            }
        ),
    )

    assert Coordinator2Core._is_current_universal(current)
    assert not Coordinator2Core._is_current_universal(non_autonomous)
    assert not Coordinator2Core._is_current_universal(old_abi)


def test_autonomous_locking_state_waits_without_rewriting_flash() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1111111111-CAT",
        UNIFIED_ROLE_PRIMARY,
        (4, 7, 16, 24, 26, 36, 38),
    )
    control = SimpleNamespace(
        **{
            **vars(radio.unified),
            "abi_version": 0x00010102,
            "autonomous_sync_supported": True,
            "persistent_sync": True,
            "persistent_sync_phase_us": 750,
        }
    )
    radio = replace(radio, unified=control)
    dongle = SimpleNamespace(
        uid=radio.physical_uid,
        role=UNIFIED_ROLE_PRIMARY,
        domain="USB-TEST",
        radio=radio,
        device=radio.device,
        unified=control,
    )
    discovery = Discovery((dongle,), 0, ())
    locking = SimpleNamespace(
        protocol_family="sof-pll",
        protocol_minor=5,
        requested_mode=3,
        effective_mode=3,
        locked=False,
        ppi_owned=True,
        fault=0,
        fallback=False,
        expected_phase_us=750,
        last_frame=10,
    )
    locked = SimpleNamespace(
        protocol_family="sof-pll",
        protocol_minor=5,
        requested_mode=3,
        effective_mode=3,
        locked=True,
        ppi_owned=True,
        fault=0,
        fallback=False,
        expected_phase_us=750,
        last_frame=11,
    )
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}),
        domain_resolver=FakeDomainResolver(),
    )
    reads = iter((locking, locking, locked))
    with (
        mock.patch.object(
            core,
            "_read_sync_retry",
            side_effect=lambda *_args: next(reads),
        ),
        mock.patch.object(
            core,
            "_wait_for_autonomous_sync",
            return_value=({dongle.uid: locked}, discovery),
        ) as wait_for_lock,
        mock.patch(
            "watchman_coordinator2_core.set_unified_persistent_sync",
        ) as persist,
    ):
        targets = core._apply_sync(discovery, {dongle.uid: 750})

    persist.assert_not_called()
    wait_for_lock.assert_called_once_with(
        {dongle.uid: 750},
        complete_set_operation=True,
    )
    assert targets == {"USB-TEST": 11}


def test_local_autonomous_wait_accepts_locking_then_lock() -> None:
    radio = fake_radio(
        0,
        "0000000000000001",
        "1111111111-CAT",
        UNIFIED_ROLE_SHADOW,
        (4, 7, 16, 24, 26, 36, 38),
    )
    dongle = SimpleNamespace(
        uid=radio.physical_uid,
        role=UNIFIED_ROLE_SHADOW,
        domain="USB-TEST",
        radio=radio,
        device=radio.device,
        unified=radio.unified,
    )
    locking = SimpleNamespace(
        protocol_minor=7,
        requested_mode=3,
        effective_mode=3,
        expected_phase_us=750,
        locked=False,
        ppi_owned=True,
        fault=0,
        fallback=False,
    )
    locked = SimpleNamespace(**{**vars(locking), "locked": True})
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(targets={}),
        domain_resolver=FakeDomainResolver(),
    )
    with (
        mock.patch.object(
            core,
            "_find_universal_by_uid",
            return_value=dongle,
        ) as resolve,
        mock.patch.object(
            core,
            "_read_sync_retry",
            side_effect=(locking, locked),
        ) as read_sync,
        mock.patch(
            "watchman_coordinator2_core.time.sleep",
        ),
    ):
        states, live = core._wait_for_autonomous_sync(
            {dongle.uid: 750},
            timeout_seconds=1.0,
            complete_set_operation=False,
        )

    assert states[dongle.uid] is locked
    assert live.dongles == (dongle,)
    assert resolve.call_count == 2
    assert read_sync.call_count == 2


def test_pairing_and_unpair_are_scoped_to_one_selected_cat() -> None:
    cat = SimpleNamespace(
        uid="0000000000000001",
        role=UNIFIED_ROLE_PRIMARY,
        device=SimpleNamespace(serial="1111111111-CAT"),
    )
    tracker_resolver = SimpleNamespace(forget=mock.Mock())
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=object(),
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=tracker_resolver,
        )
        core.tracker_last_valid[cat.uid] = time.monotonic()
        with (
            mock.patch.object(
                core,
                "_find_universal_by_uid",
                return_value=cat,
            ),
            mock.patch.object(
                core,
                "_wait_pairing_radio_request",
                return_value=True,
            ),
            mock.patch(
                "watchman_coordinator2_core.set_valve_pairing",
            ) as set_pairing,
            mock.patch(
                "watchman_coordinator2_core.wipe_valve_pairing",
            ) as wipe,
        ):
            started = core.start_pairing(cat.uid.lower(), timeout_ms=30_000)
            assert started.receiver_uid == cat.uid
            assert started.receiver_serial == cat.device.serial
            assert started.initial_radio_verified is True
            assert not started.startup_rearm_attempted
            assert not started.link_detected_during_start
            set_pairing.assert_called_once_with(
                core.api,
                cat.device,
                True,
                timeout_ms=30_000,
            )
            tracker_resolver.forget.assert_called_once_with(cat.uid)
            assert cat.uid not in core.tracker_last_valid

            set_pairing.reset_mock()
            core.stop_pairing(cat.uid)
            set_pairing.assert_called_once_with(core.api, cat.device, False)

            set_pairing.reset_mock()
            tracker_resolver.forget.reset_mock()
            core.unpair(cat.uid)
            assert set_pairing.call_args_list == [
                mock.call(core.api, cat.device, False),
            ]
            wipe.assert_called_once_with(core.api, cat.device)
            tracker_resolver.forget.assert_called_once_with(cat.uid)


def test_pairing_start_immediately_repairs_a_missing_radio_pipe() -> None:
    device = SimpleNamespace(serial="1111111111-CAT")
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=object(),
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
        )
        with (
            mock.patch.object(
                core,
                "_find_pairing_receiver",
                return_value=(device, device.serial, True),
            ),
            mock.patch.object(
                core,
                "_forget_tracker_identity",
            ),
            mock.patch.object(
                core,
                "poll_pairing_link",
                return_value=PairingLinkProbeResult(
                    False,
                    None,
                ),
            ) as link_probe,
            mock.patch.object(
                core,
                "_wait_pairing_radio_request",
                side_effect=(False, True, True),
            ) as verify,
            mock.patch(
                "watchman_coordinator2_core.set_valve_pairing",
            ) as set_pairing,
        ):
            started = core.start_pairing(
                "0000000000000001",
                timeout_ms=10_000,
            )

    assert started is not None
    assert started.initial_radio_verified is False
    assert started.startup_rearm_attempted
    assert started.startup_rearm_disabled_verified
    assert started.startup_rearm_enabled_verified
    assert not started.link_detected_during_start
    assert set_pairing.call_args_list == [
        mock.call(core.api, device, True, timeout_ms=10_000),
        mock.call(core.api, device, False),
        mock.call(core.api, device, True, timeout_ms=10_000),
    ]
    assert verify.call_args_list == [
        mock.call(device, enabled=True),
        mock.call(device, enabled=False),
        mock.call(device, enabled=True),
    ]
    link_probe.assert_called_once_with("0000000000000001")


def test_pairing_start_does_not_rearm_an_already_connected_tracker() -> None:
    device = SimpleNamespace(serial="1111111111-CAT")
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=object(),
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
        )
        with (
            mock.patch.object(
                core,
                "_find_pairing_receiver",
                return_value=(device, device.serial, True),
            ),
            mock.patch.object(
                core,
                "_forget_tracker_identity",
            ),
            mock.patch.object(
                core,
                "poll_pairing_link",
                return_value=PairingLinkProbeResult(
                    True,
                    None,
                ),
            ) as link_probe,
            mock.patch.object(
                core,
                "_wait_pairing_radio_request",
                return_value=False,
            ) as verify,
            mock.patch(
                "watchman_coordinator2_core.set_valve_pairing",
            ) as set_pairing,
        ):
            started = core.start_pairing(
                "0000000000000001",
                timeout_ms=10_000,
            )

    assert started is not None
    assert started.initial_radio_verified is False
    assert not started.startup_rearm_attempted
    assert started.link_detected_during_start
    set_pairing.assert_called_once_with(
        core.api,
        device,
        True,
        timeout_ms=10_000,
    )
    verify.assert_called_once_with(device, enabled=True)
    link_probe.assert_called_once_with("0000000000000001")


def test_cancelled_pairing_start_never_sends_hid_commands() -> None:
    cancel = threading.Event()
    cancel.set()
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=object(), settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
        )
        with mock.patch("watchman_coordinator2_core.set_valve_pairing") as command:
            assert core.start_pairing("0000000000000001", cancel_event=cancel) is None
        command.assert_not_called()


def test_pairing_and_unpair_support_one_selected_stock_receiver() -> None:
    stock_device = HidDevice(
        index=40,
        path=r"\\?\hid#vid_28de&pid_2101#stock40",
        serial="4444444444-DYX",
        product="Valve VR Radio",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )
    stock = OrdinaryDongle(
        uid="READONLY-STOCK00000001",
        serial=stock_device.serial,
        product=stock_device.product,
        watchman_id=0x4444444444,
        channels=(4, 7, 16, 24, 26, 36, 38),
        domain="USB-TEST",
        source="STOCK",
        device=stock_device,
    )
    api = SimpleNamespace(enumerate_watchman=mock.Mock(return_value=[stock_device]))
    tracker_resolver = SimpleNamespace(forget=mock.Mock())
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=api,
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=tracker_resolver,
        )
        core._last_discovery = Discovery((), 0, (), (stock,))
        core._ordinary_cache = {stock.uid: stock}
        with (
            mock.patch(
                "watchman_coordinator2_core.set_valve_pairing",
            ) as set_pairing,
            mock.patch(
                "watchman_coordinator2_core.wipe_valve_pairing",
            ) as wipe,
        ):
            started = core.start_pairing(stock.uid.lower(), timeout_ms=30_000)
            assert started.receiver_uid == stock.uid
            assert started.receiver_serial == stock.serial
            set_pairing.assert_called_once_with(
                core.api,
                stock_device,
                True,
                timeout_ms=30_000,
            )
            tracker_resolver.forget.assert_called_once_with(stock.uid)

            set_pairing.reset_mock()
            core.stop_pairing(stock.uid)
            set_pairing.assert_called_once_with(core.api, stock_device, False)

            set_pairing.reset_mock()
            tracker_resolver.forget.reset_mock()
            core.unpair(stock.uid)
            set_pairing.assert_called_once_with(core.api, stock_device, False)
            wipe.assert_called_once_with(core.api, stock_device)
            tracker_resolver.forget.assert_called_once_with(stock.uid)


def test_stock_pairing_fails_closed_after_an_ambiguous_usb_replug() -> None:
    cached_device = HidDevice(
        index=50,
        path=r"\\?\hid#vid_28de&pid_2101#old-path",
        serial="5555555555-DYX",
        product="Valve VR Radio",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )
    replacements = [
        replace(cached_device, index=index, path=f"new-path-{index}")
        for index in (51, 52)
    ]
    stock = OrdinaryDongle(
        uid="READONLY-STOCK00000002",
        serial=cached_device.serial,
        product=cached_device.product,
        watchman_id=0x5555555555,
        channels=(4, 7, 16, 24, 26, 36, 38),
        domain="USB-TEST",
        source="STOCK",
        device=cached_device,
    )
    api = SimpleNamespace(enumerate_watchman=lambda: replacements)
    with tempfile.TemporaryDirectory() as directory:
        core = Coordinator2Core(
            api=api,
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=SimpleNamespace(forget=mock.Mock()),
        )
        core._last_discovery = Discovery((), 0, (), (stock,))
        core._ordinary_cache = {stock.uid: stock}
        with mock.patch(
            "watchman_coordinator2_core.set_valve_pairing",
        ) as set_pairing:
            try:
                core.start_pairing(stock.uid, timeout_ms=30_000)
            except RuntimeError as error:
                assert "cannot be selected unambiguously" in str(error)
            else:
                raise AssertionError("ambiguous STOCK receiver was selected")
            set_pairing.assert_not_called()


def test_coordinator2_exposes_no_runtime_tx_control() -> None:
    core = Coordinator2Core(
        api=object(),
        settings=mock.Mock(),
        domain_resolver=FakeDomainResolver(),
    )
    assert not hasattr(core, "set_txpower")




if __name__ == "__main__":
    for name, test in tuple(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
    print("All offline checks passed")
