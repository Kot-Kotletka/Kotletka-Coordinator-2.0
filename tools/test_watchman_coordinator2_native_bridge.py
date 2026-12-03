#!/usr/bin/env python3
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import uuid
from unittest import mock

from test_watchman_coordinator2_core import FakeDomainResolver, fake_radio
from watchman_coordinator2_core import (
    Coordinator2Core,
    Discovery,
    HopPlanError,
    HopPlanPreview,
    HopPlanRow,
    MonitorRow,
    Settings,
    UNIFIED_ROLE_PRIMARY,
)
from watchman_coordinator2_native_bridge import (
    BackendAlreadyRunningError,
    BackendInstanceGuard,
    Command,
    MonitorResult,
    NativeBridge,
    _is_internal_child_launch,
    decode,
    public_error_message,
)
from watchman_imu_motion import MotionReading


def test_backend_rejects_an_ordinary_user_launch() -> None:
    assert not _is_internal_child_launch(())
    assert not _is_internal_child_launch(("--help",))
    assert not _is_internal_child_launch(("--diagnostics",))
    assert not _is_internal_child_launch(
        (
            "--diagnostics",
            "--kotletka-coordinator-child",
        )
    )


def test_backend_instance_guard_rejects_a_second_hid_owner() -> None:
    name = "Local\\KotletkaCoordinator2.Test." + uuid.uuid4().hex
    first = BackendInstanceGuard(name)
    try:
        try:
            BackendInstanceGuard(name)
        except BackendAlreadyRunningError:
            pass
        else:
            raise AssertionError("a second HID backend acquired the same mutex")
    finally:
        first.close()
    replacement = BackendInstanceGuard(name)
    replacement.close()


def test_low_level_hid_errors_are_stable_and_user_readable() -> None:
    assert "HID command" in public_error_message(OSError(31, "HidD_SetFeature failed"))
    assert "cancelled" in public_error_message(OSError(995, "operation aborted"))
    assert "USB reconnect" in public_error_message(
        OSError(6, "invalid handle")
    )
    # A Windows text in the system language is not shown.
    localized = OSError(22, "\u041e\u0448\u0438\u0431\u043a\u0430", None, 87)
    assert public_error_message(localized) == "Windows error 87"

    output: list[str] = []
    bridge = NativeBridge(FakeCore(()), None, output=output.append)  # type: ignore[arg-type]
    bridge.emit_error(
        "ERROR",
        "SET_ROLE",
        "request-1",
        "COMMAND_FAILED",
        OSError(31, "HidD_SetFeature failed"),
    )
    record = decoded(output)[0]
    assert record[0:4] == [
        "ERROR",
        "SET_ROLE",
        "request-1",
        "COMMAND_FAILED",
    ]
    assert record[4] == ""
    assert "HidD_SetFeature" not in record[5]


def test_identical_monitor_failure_is_emitted_once_until_recovery() -> None:
    output: list[str] = []
    bridge = NativeBridge(FakeCore(()), None, output=output.append)  # type: ignore[arg-type]
    for _ in range(2):
        bridge.monitor_results.put(
            MonitorResult(
                token=bridge.monitor_token,
                full=False,
                error=OSError(31, "HidD_GetFeature failed"),
            )
        )
        bridge._apply_periodic_monitor_results()
    errors = [record for record in decoded(output) if record[0] == "ERROR"]
    assert len(errors) == 1
    assert errors[0][3] == "MONITOR_REFRESH_FAILED"


@dataclass
class FakeSettings:
    ui_row_order: list[str]

    def remember_ui_row_order(self, row_keys: tuple[str, ...]) -> bool:
        normalized = list(row_keys)
        changed = normalized != self.ui_row_order
        self.ui_row_order = normalized
        return changed


@dataclass
class FakeAudit:
    events: list[tuple[str, dict[str, object]]]

    def event(self, name: str, **details: object) -> None:
        self.events.append((name, details))


def row(
    uid: str,
    serial: str,
    role: str,
    *,
    connected: bool | None = None,
) -> MonitorRow:
    tracker_connected = role == "CAT" if connected is None else connected
    return MonitorRow(
        uid=uid,
        serial=serial,
        role=role,
        board="BARE",
        channels=(2, 78, 60, 48, 13, 43, 24),
        rssi_dbm=(-54, -59, -51, -50, -54, -50, -54),
        sync_configured=True,
        sync_runtime_state="LOCKED",
        sync_phase_us=750,
        usb_domain="USB-8438",
        tracker_serial="LHR-1234ABCD" if tracker_connected else "",
        tracker_link=(
            "CONNECTED"
            if tracker_connected
            else "DISCONNECTED"
        ),
        tracker_identity=(
            "KNOWN"
            if tracker_connected
            else "NONE"
        ),
    )


@dataclass
class FakeCore:
    rows: tuple[MonitorRow, ...]

    def __post_init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.tracker_identity_callback: object = None
        self.settings = FakeSettings([])
        self.hid_links: dict[str, bool] = {}
        self.usb_changed = False
        self.preview_discovery: Discovery | None = None
        self.fail_pair_uids: set[str] = set()
        self.fail_stop_pairing_uids: set[str] = set()
        self.fail_unpair_uids: set[str] = set()
        self.poll_pairing_value: object = False
        self.hop_preview = HopPlanPreview(mode="APPLY", rows=())
        self.hop_apply_error: Exception | None = None

    def set_tracker_identity_callback(self, callback: object) -> None:
        self.tracker_identity_callback = callback

    def tracker_identity_event_is_current(
        self,
        uid: str,
        tracker: str,
        generation: int,
    ) -> bool:
        self.calls.append(
            ("tracker_identity_event_is_current", uid, tracker, generation)
        )
        return True

    def set_tracker_hid_link_state(
        self,
        uid: str,
        connected: bool | None,
    ) -> bool:
        self.calls.append(("set_tracker_hid_link_state", uid, connected))
        existed = uid in self.hid_links
        previous = self.hid_links.get(uid)
        if connected is None:
            if not existed:
                return False
            self.hid_links.pop(uid, None)
            return True
        if existed and previous is connected:
            return False
        self.hid_links[uid] = connected
        return True

    def observe_live_tracker(
        self,
        uid: str,
        device: object,
        receiver: str,
    ) -> str:
        self.calls.append(("observe_live_tracker", uid, device, receiver))
        return ""

    def discover(self, *, stable: bool = True) -> Discovery:
        self.calls.append(("discover", stable))
        return Discovery((), 0, ())

    def startup_rows(self, discovery: Discovery) -> tuple[MonitorRow, ...]:
        self.calls.append(("startup_rows", discovery))
        return self.rows

    def usb_set_changed(self, _discovery: Discovery | None = None) -> bool:
        self.calls.append(("usb_set_changed",))
        return self.usb_changed

    def monitor(self, discovery: Discovery) -> tuple[MonitorRow, ...]:
        self.calls.append(("monitor", discovery))
        return self.rows


    def preview_optimization(
        self,
        *,
        include_fixed: bool,
        discovery: Discovery | None = None,
    ) -> object:
        self.calls.append(("preview_optimization", include_fixed))
        self.preview_discovery = discovery
        assignment = SimpleNamespace(
            physical_uid="CAT-UID",
            original_serial="8DD7542E23-CAT",
            planned_watchman_id="0102030405",
            channels=(2, 78, 60, 48, 13, 43, 24),
            sync_phase_us=750,
            changes_identity=True,
        )
        return SimpleNamespace(
            assignments=(assignment,),
            fixed_radios=(object(),) if include_fixed else (),
            baseline=SimpleNamespace(exact_pairs=7),
            optimized=SimpleNamespace(exact_pairs=0),
        )

    def apply_optimization_and_sync(
        self,
        plan: object,
        *,
        include_fixed: bool,
    ) -> None:
        self.calls.append(("apply_optimization_and_sync", plan, include_fixed))

    def preview_hop_plan(self, mode: str) -> HopPlanPreview:
        self.calls.append(("preview_hop_plan", mode))
        return self.hop_preview

    def apply_hop_plan(self, preview: HopPlanPreview) -> tuple[str, ...]:
        self.calls.append(("apply_hop_plan", preview))
        if self.hop_apply_error is not None:
            raise self.hop_apply_error
        return tuple(item.serial for item in preview.writes)

    def resync(self) -> None:
        self.calls.append(("resync",))

    def disable_sync(self) -> None:
        self.calls.append(("disable_sync",))

    def start_pairing(self, uid: str, *, timeout_ms: int) -> object:
        self.calls.append(("start_pairing", uid, timeout_ms))
        if uid in self.fail_pair_uids:
            raise RuntimeError(f"pair failed for {uid}")
        return SimpleNamespace(
            timeout_ms=timeout_ms,
        )

    def stop_pairing(
        self,
        uid: str,
    ) -> None:
        self.calls.append(("stop_pairing", uid))
        if uid in self.fail_stop_pairing_uids:
            raise RuntimeError(f"stop failed for {uid}")

    def poll_pairing_link(self, uid: str) -> object:
        self.calls.append(("poll_pairing_link", uid))
        return self.poll_pairing_value

    def unpair(self, uid: str) -> None:
        self.calls.append(("unpair", uid))
        if uid in self.fail_unpair_uids:
            raise RuntimeError(f"unpair failed for {uid}")

    def request_shutdown(self) -> None:
        self.calls.append(("request_shutdown",))


def decoded(lines: list[str]) -> list[list[str]]:
    return [[decode(field) for field in line.split("\t")] for line in lines]


def test_request_id_is_separate_from_command_arguments() -> None:
    fake = FakeCore(())
    bridge = NativeBridge(fake, None, output=lambda _line: None)  # type: ignore[arg-type]
    bridge.enqueue_line("PAIR\t%4042\tCAT-UID")
    command = bridge.commands.get_nowait()
    assert command.name == "PAIR"
    assert command.request_id == "42"
    assert command.arguments == ("CAT-UID",)


def test_snapshot_protocol() -> None:
    output: list[str] = []
    fake = FakeCore(
        (
            row("CAT-UID", "8DD7542E23-CAT", "CAT"),
            row("STOCK-UID", "4AA71EE39F-DYX", "STOCK"),
        )
    )
    bridge = NativeBridge(fake, None, output=output.append, monitor_interval=0.05)  # type: ignore[arg-type]
    result = bridge.refresh(force=True)
    assert len(result) == 2
    records = decoded(output)
    assert records[0] == ["SNAPSHOT", "1", "2", "COMPLETE"]
    assert records[1][0:5] == ["ROW", "CAT-UID", "8DD7542E23-CAT", "CAT", "BARE"]
    assert records[1][5] == "2,78,60,48,13,43,24"
    assert records[1][6] == "-54,-59,-51,-50,-54,-50,-54"
    assert records[1][7:10] == ["1", "LOCKED", "750"]
    assert records[1][13:16] == ["CONNECTED", "KNOWN", "LHR-1234ABCD"]
    assert records[2][0:4] == ["ROW", "STOCK-UID", "4AA71EE39F-DYX", "STOCK"]
    assert records[2][13:15] == ["DISCONNECTED", "NONE"]
    # Protocol 5 excludes relay fields; STOCK has no hop plan.
    assert len(records[1]) == len(records[2]) == 26
    assert records[2][19:] == ["NOT_APPLICABLE", "", "", "", "", "NOT_APPLICABLE", ""]
    assert records[-1] == ["END", "1"]


def test_mutations_are_serialized_and_refreshed() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=output.append)
    bridge.execute(Command("SYNC_OFF", ()))
    names = [call[0] for call in fake.calls]
    assert names[0] == "disable_sync"
    assert names[-2:] == ["discover", "monitor"]
    assert decoded(output)[-1] == ["OK", "SYNC_OFF", "", "committed_snapshot=1"]


def test_empty_device_uid_is_rejected_before_any_mutation() -> None:
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(
        fake,
        None,
        output=lambda _line: None,
    )  # type: ignore[arg-type]

    try:
        bridge.execute(Command("PAIR", ("",)))
    except ValueError as error:
        assert str(error) == "PAIR requires a non-empty device UID"
    else:
        raise AssertionError("SET_ROLE accepted an empty device UID")
    assert fake.calls == []


def test_pairing_session_can_be_cancelled() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT", connected=False),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.last_rows = {item.uid: item for item in fake.rows}
    bridge.execute(Command("PAIR", ("CAT-UID",)))
    assert "CAT-UID" in bridge.pairing_sessions
    records = decoded(output)
    row_record = next(record for record in records if record[0] == "ROW")
    assert row_record[17] == "SEARCHING"
    assert row_record[18] == "10"

    bridge._stop_pairing_session("CAT-UID", automatic=False)
    assert "CAT-UID" not in bridge.pairing_sessions
    assert bridge.monitor_requested
    assert (
        "stop_pairing",
        "CAT-UID",
    ) in fake.calls
    assert fake.calls[-1] == ("stop_pairing", "CAT-UID")


def test_pair_preserves_other_links_without_global_rediscovery() -> None:
    output: list[str] = []
    fake = FakeCore(
        (
            row("CAT-A", "8DD7542E23-CAT", "CAT", connected=True),
            row("CAT-B", "4AA71EE39F-CAT", "CAT", connected=True),
            row("CAT-C", "481860598E-CAT", "CAT", connected=False),
        )
    )
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    cached_discovery = Discovery((), 0, ())
    bridge.discovery = cached_discovery
    bridge.last_rows = {item.uid: item for item in fake.rows}

    bridge.execute(Command("PAIR", ("CAT-C",), "pair-1"))

    assert bridge.discovery is cached_discovery
    assert bridge.monitor_requested
    assert not any(call[0] in ("discover", "monitor") for call in fake.calls)
    records = decoded(output)
    snapshot_rows = {
        record[1]: record
        for record in records
        if record[0] == "ROW"
    }
    assert snapshot_rows["CAT-A"][13] == "CONNECTED"
    assert snapshot_rows["CAT-B"][13] == "CONNECTED"
    assert snapshot_rows["CAT-C"][13] == "DISCONNECTED"
    assert snapshot_rows["CAT-C"][17] == "SEARCHING"
    assert records[-1][0:3] == ["OK", "PAIR", "pair-1"]


def test_unpair_updates_only_selected_row_without_global_rediscovery() -> None:
    output: list[str] = []
    fake = FakeCore(
        (
            row("CAT-A", "8DD7542E23-CAT", "CAT", connected=True),
            row("CAT-B", "4AA71EE39F-CAT", "CAT", connected=True),
        )
    )
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    cached_discovery = Discovery((), 0, ())
    bridge.discovery = cached_discovery
    bridge.last_rows = {item.uid: item for item in fake.rows}

    bridge.execute(Command("UNPAIR", ("CAT-A",), "unpair-1"))

    assert bridge.discovery is cached_discovery
    assert bridge.last_rows["CAT-A"].tracker_connected is False
    assert bridge.last_rows["CAT-A"].tracker_serial == ""
    assert bridge.last_rows["CAT-B"].tracker_connected is True
    assert ("set_tracker_hid_link_state", "CAT-A", False) in fake.calls
    assert not any(call[0] in ("discover", "monitor") for call in fake.calls)
    records = decoded(output)
    snapshot_rows = {
        record[1]: record
        for record in records
        if record[0] == "ROW"
    }
    assert snapshot_rows["CAT-A"][13] == "DISCONNECTED"
    assert snapshot_rows["CAT-B"][13] == "CONNECTED"
    assert records[-1][0:3] == ["OK", "UNPAIR", "unpair-1"]


def test_automatic_pairing_timeout_requests_immediate_snapshot() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT", connected=False),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.last_rows = {item.uid: item for item in fake.rows}
    bridge._start_pairing_session("CAT-UID")
    bridge.pairing_sessions["CAT-UID"].deadline = time.monotonic() - 0.001
    bridge.pairing_tick()
    assert "CAT-UID" not in bridge.pairing_sessions
    assert bridge.monitor_requested
    records = decoded(output)
    assert any(record[0] == "SNAPSHOT" for record in records)
    timeout_row = next(record for record in records if record[0] == "ROW")
    assert timeout_row[17:19] == ["", ""]


def test_pairing_link_keeps_verified_discovery_and_never_reenters_startup() -> None:
    output: list[str] = []
    disconnected = row(
        "CAT-UID",
        "8DD7542E23-CAT",
        "CAT",
        connected=False,
    )
    fake = FakeCore((disconnected,))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    cached_discovery = Discovery((), 0, ())
    bridge.discovery = cached_discovery
    bridge.last_rows = {disconnected.uid: disconnected}
    bridge._start_pairing_session(disconnected.uid)

    fake.poll_pairing_value = True
    bridge.pairing_tick()

    assert bridge.discovery is cached_discovery
    assert bridge.monitor_requested
    assert disconnected.uid not in bridge.pairing_sessions
    assert bridge.last_rows[disconnected.uid].tracker_connected

    # A cached lifecycle publication before the monitor completes must retain
    # the LINK edge instead of briefly returning this row to disconnected.
    output.clear()
    bridge.publish_snapshot(tuple(bridge.last_rows.values()))
    cached_row = next(record for record in decoded(output) if record[0] == "ROW")
    assert cached_row[13] == "CONNECTED"

    output.clear()
    bridge._start_periodic_monitor()
    assert bridge.monitor_thread is not None
    bridge.monitor_thread.join(timeout=1.0)
    assert not bridge.monitor_thread.is_alive()
    wake = bridge.commands.get(timeout=1.0)
    assert wake.name == "_MONITOR_READY"
    bridge._apply_periodic_monitor_results()
    snapshots = [record for record in decoded(output) if record[0] == "SNAPSHOT"]
    assert len(snapshots) == 1
    assert snapshots[0][2:] == ["1", "COMPLETE"]
    assert not any(call[0] == "startup_rows" for call in fake.calls)


def test_tracker_identity_event_keeps_verified_discovery() -> None:
    output: list[str] = []
    disconnected = row(
        "CAT-UID",
        "8DD7542E23-CAT",
        "CAT",
        connected=False,
    )
    fake = FakeCore((disconnected,))
    bridge = NativeBridge(
        fake,
        None,
        output=output.append,
    )  # type: ignore[arg-type]
    cached_discovery = Discovery((), 0, ())
    bridge.discovery = cached_discovery
    bridge.last_rows = {disconnected.uid: disconnected}
    bridge._start_pairing_session(disconnected.uid)
    bridge.identity_events.put((disconnected.uid, "LHR-1234ABCD", 7))

    assert bridge._process_identity_events()
    assert bridge.discovery is cached_discovery
    assert bridge.monitor_requested
    assert disconnected.uid not in bridge.pairing_sessions
    committed = bridge.last_rows[disconnected.uid]
    assert committed.tracker_connected
    assert committed.tracker_serial == "LHR-1234ABCD"
    assert not committed.tracker_identity_error

    output.clear()
    bridge.publish_snapshot(tuple(bridge.last_rows.values()))
    cached = [record for record in decoded(output) if record[0] == "ROW"]
    assert len(cached) == 1
    assert cached[0][13:16] == ["CONNECTED", "KNOWN", "LHR-1234ABCD"]


def test_pairing_stop_failure_cannot_latch_searching() -> None:
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT", connected=False),))
    bridge = NativeBridge(
        fake,
        None,
        output=lambda _line: None,
    )  # type: ignore[arg-type]
    bridge.last_rows = {item.uid: item for item in fake.rows}
    bridge._start_pairing_session("CAT-UID")
    fake.fail_stop_pairing_uids.add("CAT-UID")

    try:
        bridge._stop_pairing_session("CAT-UID", automatic=True)
    except RuntimeError as error:
        assert "stop failed" in str(error)
    else:
        raise AssertionError("pairing stop fault was hidden")
    assert "CAT-UID" not in bridge.pairing_sessions
    assert bridge.monitor_requested


def test_radio_mutation_is_rejected_while_pairing_is_active() -> None:
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT", connected=False),))
    bridge = NativeBridge(
        fake,
        None,
        output=lambda _line: None,
    )  # type: ignore[arg-type]
    bridge.last_rows = {item.uid: item for item in fake.rows}
    bridge._start_pairing_session("CAT-UID")
    calls_before = list(fake.calls)

    try:
        bridge.execute(Command("SYNC_ON", ()))
    except RuntimeError as error:
        assert "while searching for trackers" in str(error)
    else:
        raise AssertionError("SYNC_ON overlapped active pairing")
    assert fake.calls == calls_before


def test_pair_all_continues_after_one_receiver_fails() -> None:
    output: list[str] = []
    fake = FakeCore(
        (
            row("CAT-A", "8DD7542E23-CAT", "CAT", connected=False),
            row("CAT-B", "4AA71EE39F-CAT", "CAT", connected=False),
        )
    )
    fake.fail_pair_uids.add("CAT-A")
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]

    bridge.execute(Command("PAIR_ALL", (), "all-1"))

    started = [call[1] for call in fake.calls if call[0] == "start_pairing"]
    assert started == ["CAT-A", "CAT-B"]
    assert "CAT-B" in bridge.pairing_sessions
    records = decoded(output)
    assert any(record[0:3] == ["OK", "PAIR_ALL", "all-1"] for record in records)
    assert any(
        record[0:4]
        == [
            "ERROR",
            "PAIRING_GROUP",
            "",
            "PARTIAL_FAILURE",
        ]
        for record in records
    )


def test_pairing_fallback_completes_a_fair_round_for_thirty_receivers() -> None:
    rows = tuple(
        row(
            f"CAT-{index:02d}",
            f"{index:010X}-CAT",
            "CAT",
            connected=False,
        )
        for index in range(30)
    )
    fake = FakeCore(rows)
    bridge = NativeBridge(fake, None, output=lambda _line: None)  # type: ignore[arg-type]
    bridge.last_rows = {item.uid: item for item in rows}
    for item in rows:
        bridge._start_pairing_session(item.uid)

    assert 0.015 <= bridge._pairing_probe_interval() <= (0.5 / 30) + 1e-9
    for _ in rows:
        bridge.pairing_tick()

    probes = [call[1] for call in fake.calls if call[0] == "poll_pairing_link"]
    assert len(probes) == len(rows)
    assert set(probes) == {item.uid for item in rows}


def test_pair_all_preserves_connected_rows_without_global_rediscovery() -> None:
    output: list[str] = []
    fake = FakeCore(
        (
            row("CAT-A", "8DD7542E23-CAT", "CAT", connected=True),
            row("CAT-B", "4AA71EE39F-CAT", "CAT", connected=False),
        )
    )
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    cached_discovery = Discovery((), 0, ())
    bridge.discovery = cached_discovery
    # The one-second bridge cache is stale, while the command's selected
    # monitor has already proved CAT-A connected.
    bridge.last_rows = {
        item.uid: (
            replace(
                item,
                tracker_serial="",
                tracker_link="DISCONNECTED",
                tracker_identity="NONE",
            )
            if item.uid == "CAT-A"
            else item
        )
        for item in fake.rows
    }

    bridge.execute(Command("PAIR_ALL", (), "all-2"))

    assert bridge.discovery is cached_discovery
    assert sum(call[0] == "monitor" for call in fake.calls) == 1
    assert not any(call[0] == "discover" for call in fake.calls)
    records = decoded(output)
    snapshot_rows = {
        record[1]: record
        for record in records
        if record[0] == "ROW"
    }
    assert snapshot_rows["CAT-A"][13] == "CONNECTED"
    assert snapshot_rows["CAT-B"][13] == "DISCONNECTED"
    assert snapshot_rows["CAT-B"][17] == "SEARCHING"
    assert records[-1][0:3] == ["OK", "PAIR_ALL", "all-2"]


def test_optimization_requires_preview_token_before_apply() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.execute(Command("PREVIEW_OPTIMIZATION", ("1",), "77"))
    assert ("preview_optimization", True) in fake.calls
    assert not any(call[0] == "apply_optimization_and_sync" for call in fake.calls)
    records = decoded(output)
    plan = next(record for record in records if record[0] == "PLAN")
    token = plan[1]
    assert plan[2:8] == ["1", "1", "7", "0", "1", "1"]

    bridge.execute(Command("APPLY_OPTIMIZATION", (token,), "78"))
    assert any(call[0] == "apply_optimization_and_sync" for call in fake.calls)
    assert token not in bridge.optimization_plans


def test_preview_reuses_verified_discovery_without_forced_monitor() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    cached = Discovery((), 0, ())
    bridge.discovery = cached

    bridge.execute(Command("PREVIEW_OPTIMIZATION", ("0",), "preview-1"))

    assert fake.preview_discovery is cached
    assert ("usb_set_changed",) in fake.calls
    assert not any(call[0] in ("discover", "monitor") for call in fake.calls)
    assert decoded(output)[-1] == [
        "OK",
        "PREVIEW_OPTIMIZATION",
        "preview-1",
        "preview_ready",
    ]


def hop_row(
    uid: str,
    serial: str,
    channels: tuple[int, ...],
    phase: int,
    anchor: int | None,
    stored: int | None,
    **changes: object,
) -> MonitorRow:
    fields: dict[str, object] = {
        "channels": channels,
        "sync_phase_us": phase,
        "hop_plan_support": "SUPPORTED",
        "firmware_version": "1.3.22",
        "hop_anchor": anchor,
        "hop_anchor_stable": anchor is not None,
        "hop_plan_anchor": stored,
        "hop_plan_corrections": 0,
    }
    fields.update(changes)
    return replace(row(uid, serial, "CAT"), **fields)


def hop_fields(records: list[list[str]], epoch: int) -> dict[str, list[str]]:
    """UID -> the seven hop-plan ROW fields of one published snapshot."""

    start = max(
        index
        for index, record in enumerate(records)
        if record[0] == "SNAPSHOT" and record[1] == str(epoch)
    )
    result: dict[str, list[str]] = {}
    for record in records[start + 1 :]:
        if record[0] != "ROW":
            break
        result[record[1]] = record[19:26]
    return result


def test_snapshot_reports_stored_plan_without_replanning_unselected_cats() -> None:
    ladder = (5, 16, 27, 38, 49, 60, 71)
    planned = (
        hop_row("00000000C0000001", "0000000001-CAT", ladder, 0, 0, 0),
        hop_row("00000000C0000002", "0000000002-CAT", ladder, 0, 1, 1),
    )
    old = hop_row(
        "00000000C0000004",
        "0000000004-CAT",
        ladder,
        0,
        3,
        None,
        hop_plan_support="UNSUPPORTED",
        firmware_version="1.3.20",
        hop_plan_corrections=None,
    )
    output: list[str] = []
    fake = FakeCore(planned + (old, row("STOCK-UID", "4AA71EE39F-DYX", "STOCK")))
    audit = FakeAudit([])
    bridge = NativeBridge(fake, audit, output=output.append)  # type: ignore[arg-type]
    bridge.refresh(force=True)
    fields = hop_fields(decoded(output), 1)
    assert fields["00000000C0000001"] == ["SUPPORTED", "1.3.22", "0", "0", "0", "APPLIED", "0"]
    assert fields["00000000C0000002"] == ["SUPPORTED", "1.3.22", "1", "1", "0", "APPLIED", "1"]
    # Flagged, measured anchor still shown, never given a recommendation.
    assert fields["00000000C0000004"] == ["UNSUPPORTED", "1.3.20", "3", "", "", "UNSUPPORTED", ""]
    assert fields["STOCK-UID"] == ["NOT_APPLICABLE", "", "", "", "", "NOT_APPLICABLE", ""]

    def evaluations() -> int:
        return sum(name == "native.hop_plan.evaluated" for name, _details in audit.events)

    # An unchanged table is not planned again on every one-second snapshot.
    bridge.refresh(force=True)
    assert evaluations() == 1

    # A CAT outside the earlier selection joins: it must not invalidate those
    # receivers' stored plan. The newcomer has no stored plan to verify.
    joined = hop_row("00000000C0000003", "0000000003-CAT", ladder, 0, 4, None)
    fake.rows = planned + (joined, old)
    bridge.refresh(force=True)
    assert evaluations() == 2
    fields = hop_fields(decoded(output), 3)
    assert fields["00000000C0000003"][5] == "UNKNOWN"
    assert fields["00000000C0000003"][6] == ""
    assert fields["00000000C0000001"][5] == "APPLIED"

    # Readback does not silently run another optimiser after a phase change.
    fake.rows = (planned[0], replace(planned[1], sync_phase_us=750))
    bridge.refresh(force=True)
    fields = hop_fields(decoded(output), 4)
    assert fields["00000000C0000002"][5] == "APPLIED"
    assert fields["00000000C0000002"][6] == "1"

    # SYNC off: the stored plan is still reported, just not applied.
    fake.rows = tuple(
        replace(item, sync_runtime_state="OFF", sync_phase_us=None, hop_anchor=None,
                hop_anchor_stable=False)
        for item in planned
    )
    bridge.refresh(force=True)
    fields = hop_fields(decoded(output), 5)
    assert fields["00000000C0000002"] == ["SUPPORTED", "1.3.22", "", "1", "0", "NO_SYNC", ""]


def test_hop_plan_requires_preview_token_and_applies_only_preview() -> None:
    def plan_row(uid: str, action: str, planned: int | None, state: str) -> HopPlanRow:
        return HopPlanRow(
            uid=uid,
            serial=uid + "-CAT",
            usb_domain="USB-8438",
            channels=(2, 78, 60, 48, 13, 43, 24),
            phase_us=750,
            measured_anchor=None if action == "SKIP" else 3,
            stored_anchor=None if action == "WRITE" else 3,
            planned_anchor=planned,
            action=action,
            state=state,
        )

    output: list[str] = []
    fake = FakeCore((row("CAT-A", "CAT-A-CAT", "CAT"),))
    fake.hop_preview = HopPlanPreview(
        mode="APPLY",
        rows=(
            plan_row("CAT-A", "WRITE", 5, "STALE"),
            plan_row("CAT-B", "KEEP", 3, "APPLIED"),
            plan_row("CAT-C", "SKIP", None, "UNSUPPORTED"),
        ),
        baseline_cost=(2, 0, 1, 0, 0, 0),
        planned_cost=(0, 0, 1, 0, 0, 0),
    )
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]

    try:
        bridge.execute(Command("APPLY_HOP_PLAN", ("1",), "early"))
    except ValueError:
        pass
    else:
        raise AssertionError("hop plan was applied without a preview")
    assert fake.calls == []

    bridge.execute(Command("PREVIEW_HOP_PLAN", ("apply",), "p1"))
    assert fake.calls == [("preview_hop_plan", "APPLY")]
    records = decoded(output)
    header = next(record for record in records if record[0] == "HOP_PLAN")
    token = header[1]
    assert header[2:] == ["APPLY", "3", "1", "2,0,1,0,0,0", "0,0,1,0,0,0"]
    assert [record[2:] for record in records if record[0] == "HOP_PLAN_ROW"] == [
        ["CAT-A", "CAT-A-CAT", "USB-8438", "750", "3", "", "5", "WRITE", "STALE"],
        ["CAT-B", "CAT-B-CAT", "USB-8438", "750", "3", "3", "3", "KEEP", "APPLIED"],
        ["CAT-C", "CAT-C-CAT", "USB-8438", "750", "", "3", "", "SKIP", "UNSUPPORTED"],
    ]
    assert records[-2] == ["HOP_PLAN_END", token]
    # Read-only: no forced discovery, no snapshot, nothing paused.
    assert records[-1] == ["OK", "PREVIEW_HOP_PLAN", "p1", "preview_ready"]
    assert not any(record[0] == "SNAPSHOT" for record in records)

    bridge.execute(Command("APPLY_HOP_PLAN", (token,), "a1"))
    names = [call[0] for call in fake.calls]
    assert names[1:] == ["apply_hop_plan", "discover", "monitor"]
    assert fake.calls[1][1] is fake.hop_preview
    assert decoded(output)[-1][0:3] == ["OK", "APPLY_HOP_PLAN", "a1"]
    assert token not in bridge.hop_plans

    # A token is single-use, and a discarded preview cannot be applied.
    for stale_token in (token, None):
        if stale_token is None:
            bridge.execute(Command("PREVIEW_HOP_PLAN", ("CLEAR",), "p2"))
            assert fake.calls[-1] == ("preview_hop_plan", "CLEAR")
            stale_token = next(iter(bridge.hop_plans))
            bridge.execute(Command("DISCARD_HOP_PLAN", (stale_token,), "d1"))
            assert decoded(output)[-1] == ["OK", "DISCARD_HOP_PLAN", "d1", "discarded"]
        before = len(fake.calls)
        try:
            bridge.execute(Command("APPLY_HOP_PLAN", (stale_token,), "a2"))
        except ValueError:
            pass
        else:
            raise AssertionError("an expired hop plan was applied")
        assert len(fake.calls) == before

    try:
        bridge.execute(Command("PREVIEW_HOP_PLAN", ("ERASE",), "p3"))
    except ValueError:
        pass
    else:
        raise AssertionError("unknown hop-plan mode accepted")


def test_hop_plan_failure_is_reported_in_plain_words_and_token_is_spent() -> None:
    fake = FakeCore((row("CAT-A", "CAT-A-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=lambda _line: None)  # type: ignore[arg-type]
    bridge.execute(Command("PREVIEW_HOP_PLAN", ("APPLY",), "p1"))
    token = next(iter(bridge.hop_plans))
    fake.hop_apply_error = HopPlanError(
        HopPlanError.CHANGED,
        "CAT set changed after preview",
    )
    try:
        bridge.execute(Command("APPLY_HOP_PLAN", (token,), "a1"))
    except HopPlanError as error:
        assert "calculate the plan again" in public_error_message(error)
        assert "Nothing was changed" in public_error_message(error)
    else:
        raise AssertionError("a rejected hop plan was reported as applied")
    assert bridge.hop_plans == {}

    unsettled = HopPlanError(
        HopPlanError.UNSETTLED,
        "hop anchors are still being measured: 8D996B0E10-CAT",
        serials=("8D996B0E10-CAT",),
    )
    assert "8D996B0E10-CAT" in public_error_message(unsettled)
    assert "Nothing was changed" in public_error_message(unsettled)
    try:
        raise HopPlanError(
            HopPlanError.WRITE_FAILED,
            "027BE118F0-CAT: hop-plan write failed",
            serials=("027BE118F0-CAT",),
            written=("8D996B0E10-CAT",),
        ) from OSError(1167, "device not connected")
    except HopPlanError as failed:
        message = public_error_message(failed)
    assert "027BE118F0-CAT" in message and "Already written: 8D996B0E10-CAT" in message
    assert "disconnected" in message
    missed = HopPlanError(
        HopPlanError.VERIFY_FAILED,
        "anchor 1, plan 5",
        serials=("C9A83A5F1C-CAT",),
    )
    assert "read back" in public_error_message(missed)
    assert "C9A83A5F1C-CAT" in public_error_message(missed)


def test_sync_off_command_never_reaches_a_hop_plan_operation() -> None:
    fake = FakeCore((row("CAT-A", "CAT-A-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=lambda _line: None)  # type: ignore[arg-type]
    bridge.execute(Command("PREVIEW_HOP_PLAN", ("APPLY",), "p1"))
    token = next(iter(bridge.hop_plans))
    bridge.execute(Command("SYNC_OFF", (), "s1"))
    bridge.execute(Command("SYNC_ON", (), "s2"))
    names = [call[0] for call in fake.calls]
    assert "disable_sync" in names and "resync" in names
    assert "apply_hop_plan" not in names
    assert names.count("preview_hop_plan") == 1
    # The pending preview is not silently consumed either.
    assert token in bridge.hop_plans


def test_due_pairing_work_is_not_starved_by_nonempty_command_queue() -> None:
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT", connected=False),))
    bridge = NativeBridge(
        fake,
        None,
        output=lambda _line: None,
        monitor_interval=0.05,
    )  # type: ignore[arg-type]
    bridge.read_stdin = lambda: None  # type: ignore[method-assign]
    bridge.last_rows = {item.uid: item for item in fake.rows}
    bridge._start_pairing_session("CAT-UID")
    bridge.pairing_sessions["CAT-UID"].deadline = time.monotonic() - 0.001
    for index in range(64):
        bridge.commands.put(
            Command(
                "SET_ROW_ORDER",
                (f"ROW-{index}",),
                f"queued-{index}",
            )
        )
    bridge.commands.put(Command("STOP", (), "stop"))

    bridge.run()

    assert "CAT-UID" not in bridge.pairing_sessions
    assert any(call[0] == "stop_pairing" for call in fake.calls)


def test_ui_events_are_not_duplicated_through_backend_protocol() -> None:
    output: list[str] = []
    audit = FakeAudit([])
    bridge = NativeBridge(  # type: ignore[arg-type]
        FakeCore(()),
        audit,
        output=output.append,
    )
    try:
        bridge.execute(
            Command(
                "UI_EVENT",
                ("pointer.up", "RowAction", "CAT-UID", "3", "-1", "91", "242", ""),
            )
        )
    except ValueError as error:
        assert str(error) == "unknown command: UI_EVENT"
    else:
        raise AssertionError("UI_EVENT unexpectedly remained in backend protocol")
    assert output == []
    assert not any(item[0] == "native.ui.event" for item in audit.events)


def test_first_command_accepts_utf8_bom_from_windows_powershell() -> None:
    bridge = NativeBridge(  # type: ignore[arg-type]
        FakeCore(()),
        None,
        output=lambda _line: None,
    )

    bridge.enqueue_line("\ufeffSTOP\t%40bom-test\n")

    assert bridge.commands.get_nowait() == Command("STOP", (), "bom-test")


def test_standalone_utf8_bom_record_is_ignored() -> None:
    bridge = NativeBridge(  # type: ignore[arg-type]
        FakeCore(()),
        None,
        output=lambda _line: None,
    )

    bridge.enqueue_line("\ufeff\n")

    assert bridge.commands.empty()


def test_row_order_is_saved_and_applied_to_snapshots() -> None:
    output: list[str] = []
    fake = FakeCore(
        (
            row("CAT-UID", "8DD7542E23-CAT", "CAT"),
            row("STOCK-UID", "4AA71EE39F-DYX", "STOCK"),
        )
    )
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.execute(Command("SET_ROW_ORDER", ("STOCK-UID", "CAT-UID"), "79"))
    assert fake.settings.ui_row_order == ["STOCK-UID", "CAT-UID"]
    assert not any(call[0] in ("discover", "monitor") for call in fake.calls)
    bridge.refresh(force=True)
    records = decoded(output)
    rows = [record for record in records if record[0] == "ROW"]
    assert [record[1] for record in rows] == ["STOCK-UID", "CAT-UID"]


def test_motion_protocol_is_incremental_and_bounded() -> None:
    output: list[str] = []
    fake = FakeCore(())
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.publish_motion(MotionReading("CAT-A", 720))
    bridge.publish_motion(MotionReading("CAT-A", 721))
    bridge.publish_motion(MotionReading("CAT-B", 0))
    bridge.publish_motion(MotionReading("CAT-C", 1400))
    assert output == []
    assert bridge.commands.get_nowait().name == "_MOTION_DIRTY"
    bridge._flush_motion()
    assert decoded(output) == [
        ["MOTION", "CAT-A", "721"],
        ["MOTION", "CAT-B", "0"],
        ["MOTION", "CAT-C", "1000"],
    ]


def test_periodic_monitor_applies_result_on_bridge_thread() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.discovery = Discovery((), 0, ())
    bridge._start_periodic_monitor()
    assert bridge.monitor_thread is not None
    bridge.monitor_thread.join(timeout=1.0)
    assert not bridge.monitor_thread.is_alive()
    wake = bridge.commands.get_nowait()
    assert wake.name == "_MONITOR_READY"
    assert output == []
    bridge._apply_periodic_monitor_results()
    assert decoded(output)[0] == ["SNAPSHOT", "1", "1", "COMPLETE"]
    assert not bridge.monitor_in_flight


def test_initial_monitor_publishes_fast_rows_before_detailed_snapshot() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    detailed_monitor_started = threading.Event()
    release_detailed_monitor = threading.Event()
    regular_monitor = fake.monitor

    def delayed_monitor(discovery: Discovery) -> tuple[MonitorRow, ...]:
        detailed_monitor_started.set()
        assert release_detailed_monitor.wait(timeout=1.0)
        return regular_monitor(discovery)

    fake.monitor = delayed_monitor  # type: ignore[method-assign]
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]

    bridge._start_periodic_monitor()
    assert bridge.monitor_thread is not None
    assert detailed_monitor_started.wait(timeout=1.0)
    assert bridge.commands.get(timeout=1.0).name == "_STARTUP_DISCOVERY_READY"
    assert output == []

    bridge._apply_startup_discovery_results()
    records = decoded(output)
    assert records[0] == ["SNAPSHOT", "1", "1", "STARTUP"]
    assert records[-1] == ["END", "1"]
    assert bridge.monitor_in_flight

    release_detailed_monitor.set()
    bridge.monitor_thread.join(timeout=1.0)
    assert not bridge.monitor_thread.is_alive()
    assert bridge.commands.get(timeout=1.0).name == "_MONITOR_READY"
    bridge._apply_periodic_monitor_results()
    records = decoded(output)
    assert [record for record in records if record[0] == "SNAPSHOT"] == [
        ["SNAPSHOT", "1", "1", "STARTUP"],
        ["SNAPSHOT", "2", "1", "COMPLETE"],
    ]
    assert ("discover", False) in fake.calls
    assert any(call[0] == "startup_rows" for call in fake.calls)
    assert not bridge.monitor_in_flight
    # The fast pass is intentionally not marked as the stable reconciliation.
    assert bridge.last_full_discovery_epoch == -60


def test_periodic_monitor_cannot_overwrite_authoritative_refresh() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.discovery = Discovery((), 0, ())
    bridge._start_periodic_monitor()
    assert bridge.monitor_thread is not None
    bridge.monitor_thread.join(timeout=1.0)
    bridge.monitor_token += 1
    bridge._apply_periodic_monitor_results()
    assert output == []
    assert not bridge.monitor_in_flight


def test_foreground_command_time_is_excluded_from_monitor_stall_budget(
) -> None:
    fake = FakeCore(())
    bridge = NativeBridge(
        fake,
        None,
        output=lambda _line: None,
    )  # type: ignore[arg-type]
    bridge.monitor_in_flight = True
    bridge.monitor_started_at = 40.0
    values = iter((100.0, 105.3))
    with mock.patch(
        "watchman_coordinator2_native_bridge.time.monotonic",
        side_effect=lambda: next(values),
    ):
        started_at = time.monotonic()
        bridge._exclude_command_time_from_monitor_stall(started_at)

    assert bridge.monitor_started_at == 45.3


def test_stalled_monitor_retires_backend_instead_of_freezing() -> None:
    output: list[str] = []
    fake = FakeCore(())
    bridge = NativeBridge(
        fake,
        None,
        output=output.append,
        monitor_interval=60.0,
    )  # type: ignore[arg-type]
    bridge.read_stdin = lambda: None  # type: ignore[method-assign]
    bridge.monitor_in_flight = True
    bridge.monitor_started_at = time.monotonic() - 6.0

    bridge.run()

    records = decoded(output)
    assert any(
        record[0:4] == ["FATAL", "MONITOR", "", "MONITOR_STALLED"] for record in records
    )
    assert bridge.stopping.is_set()
    assert ("request_shutdown",) in fake.calls


def test_cached_monitor_uses_fingerprint_instead_of_full_rediscovery() -> None:
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(
        fake,
        None,
        output=lambda _line: None,
    )  # type: ignore[arg-type]
    bridge.refresh(force=True)
    bridge.refresh()
    assert sum(call[0] == "discover" for call in fake.calls) == 1
    assert sum(call[0] == "usb_set_changed" for call in fake.calls) == 1

    fake.usb_changed = True
    bridge.refresh()
    assert sum(call[0] == "discover" for call in fake.calls) == 2


def test_hid_link_transition_updates_one_cached_row_immediately() -> None:
    output: list[str] = []
    fake = FakeCore((row("CAT-UID", "8DD7542E23-CAT", "CAT"),))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    bridge.refresh(force=True)
    device = SimpleNamespace(serial="8DD7542E23-CAT")
    bridge.link_receivers["CAT-UID"] = (device.serial, device)
    output.clear()

    bridge._apply_hid_link("CAT-UID", "0")
    records = decoded(output)
    assert records[0] == ["SNAPSHOT", "2", "1", "COMPLETE"]
    assert records[1][0] == "ROW"
    assert records[1][6] == ",,,,,,"
    assert records[1][13:17] == ["DISCONNECTED", "NONE", "", ""]
    assert records[-1] == ["END", "2"]

    output.clear()
    bridge._apply_hid_link("CAT-UID", "0")
    assert output == []

    bridge._apply_hid_link("CAT-UID", "1")
    records = decoded(output)
    assert records[0] == ["SNAPSHOT", "3", "1", "COMPLETE"]
    assert records[1][13] == "CONNECTED"
    assert bridge.monitor_requested
    assert ("observe_live_tracker", "CAT-UID", device, device.serial) in fake.calls
    assert not any(call[0] in ("discover", "monitor") for call in fake.calls[-2:])


def test_new_hid_link_invalidates_monitor_result_captured_before_edge() -> None:
    output: list[str] = []
    disconnected = row(
        "CAT-UID",
        "8DD7542E23-CAT",
        "CAT",
        connected=False,
    )
    fake = FakeCore((disconnected,))
    bridge = NativeBridge(fake, None, output=output.append)  # type: ignore[arg-type]
    discovery = Discovery((), 0, ())
    bridge.discovery = discovery
    bridge.last_rows = {disconnected.uid: disconnected}
    bridge.monitor_in_flight = True
    bridge.monitor_results.put(
        MonitorResult(
            token=bridge.monitor_token,
            full=False,
            discovery=discovery,
            rows=(disconnected,),
        )
    )

    bridge._apply_hid_link("CAT-UID", "1")
    assert bridge.last_rows["CAT-UID"].tracker_connected is True
    link_snapshot_epoch = bridge.snapshot_epoch

    bridge._apply_periodic_monitor_results()

    assert bridge.last_rows["CAT-UID"].tracker_connected is True
    assert bridge.snapshot_epoch == link_snapshot_epoch
    assert not bridge.monitor_in_flight


class UsbBench:
    """A bridge over the real core; only Windows and the radio reads are fake."""

    def __init__(self, directory: str, count: int) -> None:
        self.radios = [
            fake_radio(
                index,
                f"{index + 1:016X}",
                f"{index + 1:010X}-CAT",
                UNIFIED_ROLE_PRIMARY,
                (4, 7, 16, 24, 26, 36, 38),
            )
            for index in range(count)
        ]
        self.present = list(self.radios)
        self.scans = 0
        self.during_monitor: list[object] = []
        api = SimpleNamespace(
            enumerate_watchman=lambda: [item.device for item in self.present],
            enumerate_paths=lambda: [item.device.path for item in self.present],
        )
        self.core = Coordinator2Core(
            api=api,
            settings=Settings(Path(directory) / "settings.json"),
            domain_resolver=FakeDomainResolver(),
            tracker_resolver=SimpleNamespace(snapshot=lambda *_args: {}),
        )
        self.core.monitor = self.monitor  # type: ignore[method-assign]
        self.output: list[str] = []
        self.bridge = NativeBridge(self.core, None, output=self.output.append)

    def scan(self, _api: object) -> tuple[list[object], list[object], list[str]]:
        self.scans += 1
        return list(self.present), [], []

    def monitor(self, discovery: Discovery) -> tuple[MonitorRow, ...]:
        if self.during_monitor:
            self.during_monitor.pop(0)()
        return tuple(
            row(item.uid, item.device.serial, "CAT") for item in discovery.dongles
        )

    def run_pass(self) -> list[str]:
        """One monitor pass, as the loop of the bridge makes it."""

        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            side_effect=self.scan,
        ):
            self.bridge.monitor_requested = False
            self.bridge._start_periodic_monitor()
            assert self.bridge.monitor_thread is not None
            self.bridge.monitor_thread.join(timeout=5.0)
            self.bridge._apply_periodic_monitor_results()
        return sorted(self.bridge.last_rows)

    def start(self) -> None:
        with mock.patch(
            "watchman_coordinator2_core.discover_radios_stable",
            side_effect=self.scan,
        ):
            self.bridge.refresh(force=True)
        for radio in self.present:
            self.bridge._apply_hid_link(radio.physical_uid, "1")
        self.scans = 0


def test_unplugged_dongle_leaves_the_table_without_a_rescan() -> None:
    with tempfile.TemporaryDirectory() as directory:
        bench = UsbBench(directory, 3)
        bench.start()
        bench.present.pop(0)
        assert bench.run_pass() == [item.physical_uid for item in bench.radios[1:]]
        assert bench.scans == 0
        # The shorter set is the known one now.
        assert bench.run_pass() == [item.physical_uid for item in bench.radios[1:]]
        assert bench.scans == 0


def test_link_edge_during_the_monitor_does_not_keep_an_unplugged_dongle() -> None:
    with tempfile.TemporaryDirectory() as directory:
        bench = UsbBench(directory, 3)
        bench.start()
        bench.present.pop(0)
        bench.during_monitor.append(
            lambda: bench.bridge._apply_hid_link(bench.radios[1].physical_uid, "0")
        )
        # The edge makes this pass stale, so its rows are not shown ...
        bench.run_pass()
        assert bench.bridge.monitor_requested
        # ... but the dongle must not come back with the next one.
        assert bench.run_pass() == [item.physical_uid for item in bench.radios[1:]]
        assert bench.scans == 0


def test_link_edge_during_the_monitor_does_not_lose_a_new_dongle() -> None:
    with tempfile.TemporaryDirectory() as directory:
        bench = UsbBench(directory, 3)
        late = bench.present.pop()
        bench.start()
        bench.present.append(late)
        bench.during_monitor.append(
            lambda: bench.bridge._apply_hid_link(bench.radios[0].physical_uid, "0")
        )
        bench.run_pass()
        assert bench.bridge.monitor_requested
        assert bench.run_pass() == [item.physical_uid for item in bench.radios]
        # The rescan was finished already: it is used, not repeated.
        assert bench.scans == 1


def test_monitor_error_after_a_rescan_does_not_keep_the_old_device_set() -> None:
    with tempfile.TemporaryDirectory() as directory:
        bench = UsbBench(directory, 3)
        late = bench.present.pop()
        bench.start()
        bench.present.append(late)

        def fail() -> None:
            raise OSError(31, "HidD_GetFeature failed")

        bench.during_monitor.append(fail)
        bench.run_pass()
        assert bench.run_pass() == [item.physical_uid for item in bench.radios]


if __name__ == "__main__":
    for name, test in tuple(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
    print("All offline checks passed")
