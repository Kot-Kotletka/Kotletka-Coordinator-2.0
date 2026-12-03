"""Offline CAT 1.4.0 host contract. These fixtures are NOT RF measurements.

Offsets follow Watchman Custom Firmware/docs/HOST_COMPATIBILITY_RU.md and
candidate 94e89ece. Real parsers/Coordinator operations use a fake transport;
constructing WindowsHid is forbidden. No device keys or captured pairing data.
"""
from __future__ import annotations

import json
import struct
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import pytest

import watchman_manager_cli as manager
from watchman_channels import (
    channels_from_watchman_id,
    format_watchman_id,
    radio_id_from_watchman_id,
    raw_to_watchman_id,
)
from watchman_coordinator import Assignment, _find_manager_by_uid, apply_plan, discover_radios
from watchman_coordinator2_core import Coordinator2Core, Settings
from watchman_coordinator2_native_bridge import Command, NativeBridge, decode
from watchman_coordinator2_protocol import PROTOCOL_VERSION


@pytest.fixture(autouse=True)
def no_real_hid():
    with mock.patch.object(
        manager.WindowsHid, "__init__",
        side_effect=AssertionError("CAT compatibility tests must not access USB"),
    ):
        yield


def report(command: int, magic: bytes, length: int = 60) -> bytearray:
    result = bytearray(64)
    result[:7] = bytes((0xFF, command, length)) + magic
    return result


class SourceCat:
    """Deterministic wire model; reset/flash complete immediately in this fixture."""

    def __init__(self, product="Valve VR Radio"):
        self.product = product
        self.low, self.high = 0x12345678, 0x00001234
        self.effective = (self.low, self.high)
        self.uid = f"{self.high:08X}{self.low:08X}"
        self.phase: int | None = 750
        self.plan = 12
        self.boot = 7
        self.sequence = 27
        self.path = "offline-cat"
        self.searching = False
        self.connected = False
        self.quarantined = False
        self.samples = 160
        self.latches = 2
        self.calls = []
        self.writes = []

    @property
    def radio_id(self):
        return raw_to_watchman_id(*self.effective)

    @property
    def device(self):
        return manager.HidDevice(
            0, self.path, f"{self.radio_id:010X}-CAT", self.product, 1,
            0xFF00, 1, 64, 64, 64, 0x28DE, 0x2102,
        )

    def enumerate_watchman(self):
        return [self.device]

    def feature_transaction(self, device, command, payload=b"", *, read_response=True):
        self.calls.append((device.path, command, bytes(payload), read_response))
        if device.path != self.path:
            raise OSError("old HID path")
        if payload:
            assert not read_response, "mutating commands must be SET-only"
            self.writes.append((command, bytes(payload)))
            if command == 0xC2:
                assert payload[0] == 3, "only SOF/hop persistence is used by Coordinator"
                wire = int.from_bytes(payload[2:4], "little")
                phase = (wire & 0x7FF) if payload[1] else None
                code = wire >> 11
                plan = self.plan if code == 0 else (0 if code == 15 else code)
                if (phase, plan) != (self.phase, self.plan):
                    self.phase, self.plan = phase, plan
                    self.boot += 1
                    self.sequence += 1
            elif command == 0xAD:
                self.searching = bool(payload[0])
            elif command == 0xAF:
                assert payload == b"wipe"
                self.connected = False
            elif command == 0xA3:
                self.effective = struct.unpack("<II", payload)
                self.path += "-reset"
                self.boot += 1
            else:
                raise AssertionError(f"unexpected write {command:x}")
            return b""
        if command == 0xA4 and not read_response:
            self.writes.append((command, b""))
            self.effective = (self.low, self.high)
            self.path += "-reset"
            self.boot += 1
            return b""
        if command == 0xA2:
            value = report(command, b"WMC1", 54)
            value[7] = 6
            value[9] = 0xC0 | int(self.effective != (self.low, self.high))
            struct.pack_into("<IIIIII", value, 11, self.low, self.high,
                             *self.effective, self.radio_id & 0xFFFFFFFF, self.radio_id >> 32)
            value[35:40] = bytes.fromhex(f"{self.radio_id:010X}")
            value[40] = 8
            value[43:50] = bytes(channels_from_watchman_id(self.radio_id))
            value[50:55] = bytes.fromhex(format_watchman_id(radio_id_from_watchman_id(self.radio_id)))
        elif command == 0xC2:
            value = report(command, b"WMU1")
            struct.pack_into("<I", value, 7, 0x00010310)
            value[13] = 8
            struct.pack_into("<II", value, 19, self.boot, 1000)
            value[27] = 16
            value[29] = 1
            value[32:35] = bytes((1, 1, 1))
            value[40] = int(self.phase is not None)
            struct.pack_into("<H", value, 42, self.phase or 0)
            struct.pack_into("<I", value, 44, self.sequence)
            value[48] = 3 | (0x10 if self.quarantined else 0)
            value[58] = 1
            # Inactive ABI padding, not DOG support/capabilities.
            struct.pack_into("<HH", value, 59, 0x1209, 0x000A)
        elif command == 0xA9:
            value = report(command, b"WMPW")
            value[15:19] = bytes((1, 4, 0, 3))
        elif command == 0xAA:
            value = report(command, b"WMS2", 61)
            value[7:11] = bytes((2, 9, 3 if self.phase is not None else 0,
                                3 if self.phase is not None else 0))
            struct.pack_into("<H", value, 11, self.phase or 0)
            value[13] = 0x0D if self.phase is not None else 0
            struct.pack_into("<H", value, 24, 1500)
            value[54] = 0xC0 | (self.plan & 7)
            value[55] = self.latches
            struct.pack_into("<II", value, 56, 500, 0)
        elif command == 0xC3:
            value = report(command, b"WSR1")
            value[7:11] = bytes((1, 3, 0, channels_from_watchman_id(self.radio_id)[0]))
            count = self.samples // 16
            struct.pack_into("<III", value, 11, self.samples, count, 60 * count)
            value[23:27] = bytes((60, 60, 60, 60))
            struct.pack_into("<II", value, 27, self.samples * 7, count * 7)
            value[43:50] = bytes(range(60, 67))
            value[50:57] = bytes([count & 255] * 7)
            struct.pack_into("<I", value, 57, self.samples * 7)
            value[61:63] = bytes((self.boot, 1))
        elif command == 0xC4:
            value = report(command, b"WPD1")
            value[7] = 1
            value[9] = 1 | (4 if self.searching else 0)
            value[14] = value[15] = int(self.searching)
            value[25] = int(self.connected)
            struct.pack_into("<H", value, 29, 10_000 if self.searching else 0)
            struct.pack_into("<I", value, 45, 0x00033331)
            # Logical pipe 0 is discovery, pipe 2 is CAT even on physical ADDR0.
            value[52] = int(self.searching) | (4 if self.connected else 0)
            value[54] = 2 if self.connected else 0
        elif command == 0xC5:
            value = report(command, b"WHC1")
            value[7:11] = bytes((1, 1, 7, 24))
            for hop in range(7):
                value[11 + 6*hop:14 + 6*hop] = self.samples.to_bytes(3, "little")
            value[53] = self.plan | 0x10
        else:
            raise AssertionError(f"unexpected read {command:x}")
        return bytes(value)


def make_core(tmp_path, api):
    return Coordinator2Core(
        api=api, settings=Settings(tmp_path / "settings.json"),
        domain_resolver=SimpleNamespace(resolve=lambda _device: "USB-TEST"),
        tracker_resolver=SimpleNamespace(snapshot=lambda *_args, **_kwargs: {}, forget=mock.Mock()),
    )


@pytest.mark.parametrize("product", ["Valve VR Radio", "Kotletka Dongle 2.0"])
def test_cat_product_discovery_and_changed_path_keep_physical_uid(tmp_path, product):
    api = SourceCat(product)
    core = make_core(tmp_path, api)
    found = core.discover(stable=False)
    assert len(found.cats) == 1 and not found.ordinary
    assert found.cats[0].uid == api.uid
    assert core._connected_universal_serials() == (api.device.serial,)
    api.path = "offline-new-usb-path"
    assert core._find_universal_by_uid(api.uid).device.path == api.path
    assert not api.writes


def test_source_cat_real_parsers_feed_v6_snapshot(tmp_path):
    api = SourceCat()
    core = make_core(tmp_path, api)
    discovery = core.discover(stable=False)
    first = core.monitor(discovery)[0]
    assert not first.error and first.role == "CAT" and not first.read_only
    assert (first.firmware_version, first.hop_plan_support) == ("1.4.0", "SUPPORTED")
    assert (first.sync_configured, first.sync_runtime_state, first.sync_phase_us) == (True, "LOCKED", 750)
    api.samples += 16
    api.latches += 1
    row = core.monitor(discovery)[0]
    assert row.rssi_dbm == tuple(-x for x in range(60, 67))
    assert row.hop_plan_anchor == 4
    output = []
    bridge = NativeBridge(core, None, output=output.append)
    bridge.publish_snapshot((row,))
    wire = [decode(field) for field in output[1].split("\t")]
    assert PROTOCOL_VERSION == 6 and len(wire) == 26
    assert wire[19:24] == ["SUPPORTED", "1.4.0", "4", "4", "1"]
    assert not api.writes


def test_removed_relay_commands_fail_before_any_device_access(tmp_path):
    api = SourceCat()
    bridge = NativeBridge(make_core(tmp_path, api), None, output=lambda _line: None)
    for name, arguments in (("SET_ROLE", (api.uid, "DOG")),
                            ("SET_TARGET", ("DOG", api.uid)), ("CLEAR_TARGET", ("DOG",))):
        with pytest.raises(ValueError, match="unknown command"):
            bridge.execute(Command(name, arguments))
    assert not api.calls


def test_dog_usb_personality_is_excluded_before_private_queries():
    api = SourceCat()
    dog_serial = replace(api.device, path="never-open-serial", serial="1234567890-DOG")
    dog_pid = replace(api.device, path="never-open-pid", serial="1234567890", vid=0x1209, pid=0x000A)
    api.enumerate_watchman = lambda: [dog_serial, dog_pid, api.device]
    managed, fixed, warnings = discover_radios(api)
    assert len(managed) == 1 and not fixed and not warnings
    assert _find_manager_by_uid(api, api.uid)[0].path == api.path
    assert all(path == api.path for path, *_ in api.calls)


def test_old_settings_migrate_without_losing_preferences(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "version": 1, "shadow_targets": {"a": "b"}, "bridge_rotations": {"a": 4},
        "known_boards": {"0000000000000001": 1},
        "ui_row_order": ["A", "B", "ABSENT"], "include_other_dongles": False,
    }))
    settings = Settings(path)
    assert settings.boards == {"0000000000000001": 1}
    assert settings.ui_row_order == ["A", "B", "ABSENT"]
    assert settings.include_other_dongles is False
    stored = json.loads(path.read_text())
    assert "shadow_targets" not in stored and "bridge_rotations" not in stored


def test_pair_unpair_does_not_reset_sof_or_touch_hop_plan(tmp_path):
    api = SourceCat()
    core = make_core(tmp_path, api)
    core.discover(stable=False)
    before = (api.phase, api.plan, api.boot, api.sequence)
    start = core.start_pairing(api.uid, timeout_ms=10_000)
    assert start.initial_radio_verified and not start.startup_rearm_attempted
    core.stop_pairing(api.uid)
    core.unpair(api.uid)
    assert api.writes == [(0xAD, b"\x01\x10\x27"), (0xAD, b"\0\0\0"),
                          (0xAD, b"\0\0\0"), (0xAF, b"wipe")]
    assert before == (api.phase, api.plan, api.boot, api.sequence)
    api.connected = True
    diagnostic = manager.read_pairing_diagnostic(api, api.device)
    assert not diagnostic.pairing_search_pipe_active


def test_sof_noop_and_anchor_write_encodings_preserve_identity():
    api = SourceCat()
    device = api.device
    before = (api.boot, api.sequence)
    manager.set_unified_persistent_sync(api, device, 750)
    assert not api.writes and before == (api.boot, api.sequence)
    manager.set_unified_persistent_sync(api, device, 750, hop_anchor=6)
    assert api.writes == [(0xC2, b"\x03\x01" + struct.pack("<H", 750 | (14 << 11)))]
    manager.set_unified_persistent_sync(api, device, None)
    assert api.phase is None and api.plan == 14
    manager.set_unified_persistent_sync(api, device, 0, clear_hop_plan=True)
    assert api.phase == 0 and api.plan == 0
    assert api.device.serial == device.serial and api.uid == f"{api.high:08X}{api.low:08X}"


def test_optimizer_assignment_reenumerates_new_source_cat():
    api = SourceCat()
    low, high = api.low + 1, api.high
    planned = raw_to_watchman_id(low, high)
    assignment = Assignment(
        physical_uid=api.uid, original_serial=api.device.serial,
        current_watchman_id=f"{api.radio_id:010X}", planned_watchman_id=f"{planned:010X}",
        raw_low=low, raw_high=high, channels=channels_from_watchman_id(planned),
        sync_phase_us=750, sync_role=0, table_index=0, changes_identity=True,
    )
    result = apply_plan(api, SimpleNamespace(assignments=(assignment,)))
    assert result[0].physical_uid == api.uid
    assert result[0].effective_low == low
    assert api.writes == [(0xA3, struct.pack("<II", low, high))]


def test_quarantined_configuration_is_reported_without_auto_writes(tmp_path):
    api = SourceCat()
    api.quarantined = True
    api.phase = None
    core = make_core(tmp_path, api)
    rows = core.monitor(core.discover(stable=False))
    assert rows[0].sync_configured is False
    assert "configuration" in rows[0].error
    assert not api.writes
