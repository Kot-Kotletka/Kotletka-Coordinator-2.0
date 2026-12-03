#!/usr/bin/env python3
"""Host-only tests for the Coordinator 2.0 CAT hop-plan integration.

Nothing here opens a HID device.  The planning rules are compared with the
command-line planner on a shared set of snapshots, and the write path runs
the real ``set_unified_persistent_sync`` against an emulated firmware so the
wire command, the post-reset readback and the on-air check are exercised
together.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import random
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import watchman_coordinator2_core as core_module
import watchman_hop_plan as planner
import watchman_manager_cli as manager
from watchman_coordinator2_core import (
    Coordinator2Core,
    Discovery,
    HOP_PLAN_ACTION_KEEP,
    HOP_PLAN_ACTION_SKIP,
    HOP_PLAN_ACTION_WRITE,
    HopPlanError,
    MonitorRow,
    OrdinaryDongle,
    REQUIRED_UNIFIED_ABI,
    evaluate_hop_rows,
)
from watchman_coordinator2_hop import (
    STATE_APPLIED,
    STATE_MEASURING,
    STATE_MISMATCH,
    STATE_NO_SYNC,
    STATE_SINGLE,
    STATE_STALE,
    STATE_TOO_MANY,
    STATE_UNKNOWN,
    STATE_UNSUPPORTED,
    hop_plan_supported,
    parse_hop_capability,
    planner_identity,
    planner_snapshot,
)
from watchman_manager_cli import (
    HidDevice,
    UNIFIED_BOARD_BARE,
    UNIFIED_ROLE_PRIMARY,
)


# Keep synthetic audit traces out of the user's real Coordinator directory.
_TEST_LOCAL_APPDATA = tempfile.TemporaryDirectory(
    prefix="kotletka-coordinator2-hop-tests-",
)
os.environ["LOCALAPPDATA"] = _TEST_LOCAL_APPDATA.name


# The six v1.3.22 test CATs: physical UID, USB serial, radio table, SYNC
# phase and the anchor each one holds under the plan applied from the CLI.
TEST_FLEET = (
    ("E3F01EAD996B066E", "8D996B0E10-CAT", (38, 21, 6, 54, 71, 33, 63), 0, 2),
    ("DA68A07B812DFD01", "4B812DF877-CAT", (74, 49, 9, 22, 43, 63, 28), 0, 0),
    ("8C84F3027BE11270", "027BE118F0-CAT", (48, 19, 74, 60, 4, 40, 24), 0, 5),
    ("C07328D9A83A5CE8", "C9A83A5F1C-CAT", (43, 29, 60, 2, 13, 55, 77), 750, 6),
    ("25B7EC779AF7E04E", "479AF7E1CF-CAT", (74, 22, 33, 60, 55, 39, 7), 750, 2),
    ("39B7B2F7C224B301", "C7C224C198-CAT", (43, 31, 15, 49, 71, 9, 61), 750, 0),
)
BOOTLOADER_SERIALS = (
    "DEAD996B066E",
    "E07B812DFD01",
    "F3027BE11270",
    "E8D9A83A5CE8",
    "EC779AF7E04E",
    "F2F7C224B301",
)
LADDER = (5, 16, 27, 38, 49, 60, 71)


def cat_row(
    uid: str,
    serial: str,
    channels: tuple[int, ...],
    phase: int | None,
    anchor: int | None,
    stored: int | None = None,
    *,
    support: str = "SUPPORTED",
    stable: bool = True,
    sync: str = "LOCKED",
    corrections: int | None = 0,
    domain: str = "USB-TEST",
    read_only: bool = False,
) -> MonitorRow:
    return MonitorRow(
        uid=uid,
        serial=serial,
        role="CAT",
        board="BARE",
        channels=channels,
        rssi_dbm=(None,) * 7,
        sync_configured=True,
        sync_runtime_state=sync,
        sync_phase_us=phase,
        usb_domain=domain,
        read_only=read_only,
        hop_plan_support=support,
        firmware_version="1.3.22",
        hop_anchor=anchor,
        hop_anchor_stable=stable and anchor is not None,
        hop_plan_anchor=stored,
        hop_plan_corrections=corrections,
    )


def fleet_rows(anchors=None, stored=None) -> list[MonitorRow]:
    return [
        cat_row(
            uid,
            serial,
            channels,
            phase,
            anchor if anchors is None else anchors[index],
            None if stored is None else stored[index],
        )
        for index, (uid, serial, channels, phase, anchor) in enumerate(TEST_FLEET)
    ]


def bootloader_serial(uid: str) -> str:
    """USB serial the Open DFU bootloader builds from a physical UID.

    The bootloader prints ``(DEVICEADDR[1] | 0xC000) & 0xFFFF`` and
    ``DEVICEADDR[0]``, the two FICR words the application reports as the
    physical UID.  The rule of the fleet tool, restated here because that
    tool is not part of the release sources.
    """

    high, low = int(uid[:8], 16), int(uid[8:], 16)
    return f"{(high & 0xFFFF) | 0xC000:04X}{low:08X}"


def cli_snapshot(rows: list[MonitorRow]) -> list[dict]:
    """The same receivers as the fleet probe writes them for the CLI planner."""

    return [
        {
            "serial": bootloader_serial(row.uid),
            "usb": row.serial,
            "channels": list(row.channels),
            "phase": row.sync_phase_us,
            "locked": True,
            "anchor_locked": True,
            "anchor": row.hop_anchor,
            "anchor_after": row.hop_anchor,
        }
        for row in rows
    ]


def cli_anchors(rows: list[MonitorRow]) -> dict[str, int]:
    result = planner.plan_anchors(cli_snapshot(rows))
    return {item["usb"]: item["anchor"] for item in result["receivers"]}


def coordinator_anchors(rows: list[MonitorRow]) -> dict[str, int]:
    evaluation = evaluate_hop_rows(rows)
    by_uid = {row.uid: row.serial for row in rows}
    return {by_uid[uid]: anchor for uid, anchor in evaluation.recommended.items()}


def random_table(generator: random.Random) -> tuple[int, ...]:
    return tuple(generator.sample(range(2, 81), 7))


def random_uid(generator: random.Random) -> str:
    return f"{generator.getrandbits(64):016X}"


def test_planner_identity_is_the_fleet_bootloader_serial() -> None:
    for (uid, *_rest), bootloader in zip(TEST_FLEET, BOOTLOADER_SERIALS):
        assert planner_identity(uid) == bootloader
    generator = random.Random(20261008)
    for _ in range(500):
        uid = random_uid(generator)
        assert planner_identity(uid) == bootloader_serial(uid)
        assert planner_identity(uid.lower()) == planner_identity(uid)


def test_capability_page_is_read_like_the_fleet_tool() -> None:
    def page(major: int, minor: int, patch: int, bits: int) -> bytes:
        report = bytearray(64)
        report[:3] = bytes((0xFF, 0xA9, 60))
        report[3:7] = b"WMPW"
        report[15:19] = bytes((major, minor, patch, bits))
        return bytes(report)

    # What the fleet tool's parse_release returns for the same pages.
    # Firmware older than v1.3.19 leaves the four bytes zero: no release.
    expected = {
        (1, 3, 22, 3): ((1, 3, 22), 3),
        (1, 3, 21, 2): ((1, 3, 21), 2),
        (1, 3, 20, 3): ((1, 3, 20), 3),
        (1, 3, 19, 1): ((1, 3, 19), 1),
        (1, 3, 22, 1): ((1, 3, 22), 1),
        (0, 0, 0, 0): (None, 0),
        (2, 0, 0, 2): ((2, 0, 0), 2),
    }
    for release, parsed in expected.items():
        assert parse_hop_capability(page(*release)) == parsed
    supported = {
        release: hop_plan_supported(*parse_hop_capability(page(*release)))
        for release in ((1, 3, 22, 3), (1, 3, 21, 2), (2, 0, 0, 2),
                        (1, 3, 20, 3), (1, 3, 22, 1), (0, 0, 0, 0))
    }
    # Both conditions are required: the bit alone on an older release, or a
    # new release without the bit, is "no hop plan".
    assert supported == {
        (1, 3, 22, 3): True,
        (1, 3, 21, 2): True,
        (2, 0, 0, 2): True,
        (1, 3, 20, 3): False,
        (1, 3, 22, 1): False,
        (0, 0, 0, 0): False,
    }
    for broken in (b"", page(1, 3, 22, 3)[:18], b"\xff\xaa" + bytes(62)):
        try:
            parse_hop_capability(broken)
        except ValueError:
            pass
        else:
            raise AssertionError("malformed capability page accepted")


def test_coordinator_plan_equals_cli_planner_on_shared_snapshots() -> None:
    generator = random.Random(1322)
    snapshots: list[list[MonitorRow]] = [fleet_rows()]
    # The real fleet from every starting position the planner can meet.
    for _ in range(40):
        snapshots.append(fleet_rows([generator.randrange(7) for _ in TEST_FLEET]))
    # Subsets, as when dongles are unplugged.
    for size in range(2, 6):
        for _ in range(8):
            picked = generator.sample(fleet_rows(), size)
            snapshots.append(
                [replace(row, hop_anchor=generator.randrange(7)) for row in picked]
            )
    # Synthetic groups up to the planner limit, including shared channels.
    for size in (2, 3, 5, 7, 8):
        for _ in range(4):
            shared = random_table(generator)
            rows = []
            for index in range(size):
                table = shared if generator.random() < 0.3 else random_table(generator)
                rows.append(
                    cat_row(
                        random_uid(generator),
                        f"{index:010X}-CAT",
                        table,
                        generator.choice((0, 750)),
                        generator.randrange(7),
                    )
                )
            snapshots.append(rows)

    assert len(snapshots) >= 90
    for rows in snapshots:
        expected = cli_anchors(rows)
        shuffled = list(rows)
        generator.shuffle(shuffled)
        assert coordinator_anchors(shuffled) == expected
        # The snapshot the Coordinator logs is the planner's own input.
        cats = [core_module.hop_cat_from_row(row) for row in shuffled]
        logged = planner.plan_anchors([dict(row) for row in planner_snapshot(cats)])
        assert {item["usb"]: item["anchor"] for item in logged["receivers"]} == expected


def test_coordinator_plan_equals_the_plan_command_output() -> None:
    rows = fleet_rows([3, 3, 3, 1, 1, 1])
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "snapshot.json"
        snapshot.write_text(json.dumps(cli_snapshot(rows)), encoding="utf-8")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            assert planner.main(["plan", "--snapshot", str(snapshot)]) == 0
    printed = json.loads(stdout.getvalue())
    assert coordinator_anchors(rows) == {
        item["usb"]: item["anchor"] for item in printed["receivers"]
    }
    assert printed["improvement_predicted"]


def test_applied_cli_plan_is_recognised_as_current() -> None:
    held = [anchor for *_rest, anchor in TEST_FLEET]
    evaluation = evaluate_hop_rows(fleet_rows(stored=held))
    assert set(evaluation.states.values()) == {STATE_APPLIED}
    assert list(evaluation.recommended.values()) == [
        anchor
        for _uid, anchor in sorted(
            ((uid, anchor) for uid, *_rest, anchor in TEST_FLEET),
            key=lambda item: planner_identity(item[0]),
        )
    ]


def two_ladders(second_anchor: int, *, second_stored: int | None) -> list[MonitorRow]:
    return [
        cat_row("00000000C0000001", "0000000001-CAT", LADDER, 0, 0, 0),
        cat_row(
            "00000000C0000002",
            "0000000002-CAT",
            LADDER,
            0,
            second_anchor,
            second_stored,
        ),
    ]


def test_plan_goes_stale_when_cat_set_changes() -> None:
    rows = two_ladders(1, second_stored=1)
    assert set(evaluate_hop_rows(rows).states.values()) == {STATE_APPLIED}

    # A CAT joins: it has no stored plan, so the group is no longer covered.
    joined = rows + [cat_row("00000000C0000003", "0000000003-CAT", LADDER, 0, 4)]
    states = evaluate_hop_rows(joined).states
    assert states["00000000C0000003"] == STATE_STALE
    assert STATE_STALE in states.values()

    # A CAT leaves: the plan is recalculated for the rest, never reused.
    left = evaluate_hop_rows(rows[:1] + joined[2:])
    assert set(left.states) == {"00000000C0000001", "00000000C0000003"}
    assert left.states["00000000C0000003"] == STATE_STALE


def test_plan_goes_stale_when_phase_changes() -> None:
    rows = two_ladders(1, second_stored=1)
    assert set(evaluate_hop_rows(rows).states.values()) == {STATE_APPLIED}
    # One tick apart is collision-free on one phase, but the same two CATs on
    # different phases overlap on the shared tick boundary.
    moved = [rows[0], replace(rows[1], sync_phase_us=750)]
    evaluation = evaluate_hop_rows(moved)
    assert evaluation.states["00000000C0000002"] == STATE_STALE
    assert evaluation.recommended["00000000C0000002"] != 1


def test_plan_goes_stale_when_channel_table_or_device_id_changes() -> None:
    rows = two_ladders(6, second_stored=6)
    assert set(evaluate_hop_rows(rows).states.values()) == {STATE_APPLIED}
    rotated = LADDER[1:] + LADDER[:1]
    # Same stored anchor, new table: every tick now lands on the neighbour.
    changed_table = [rows[0], replace(rows[1], channels=rotated)]
    evaluation = evaluate_hop_rows(changed_table)
    assert evaluation.states["00000000C0000002"] == STATE_STALE
    assert evaluation.recommended["00000000C0000002"] != 6
    # A DeviceID change makes the firmware drop its plan record altogether.
    new_identity = [
        rows[0],
        replace(rows[1], serial="00000000AA-CAT", channels=rotated, hop_plan_anchor=None),
    ]
    assert evaluate_hop_rows(new_identity).states["00000000C0000002"] == STATE_STALE


def test_unsupported_cat_is_flagged_and_left_out_of_the_plan() -> None:
    rows = fleet_rows()
    old = replace(rows[0], hop_plan_support="UNSUPPORTED", firmware_version="1.3.20")
    legacy = cat_row(
        "ABCDEF0123456789",
        "033DA3198E-CAT",
        LADDER,
        None,
        None,
        support="UNKNOWN",
        sync="NOT_APPLICABLE",
        read_only=True,
    )
    evaluation = evaluate_hop_rows([old, legacy] + rows[1:])
    assert evaluation.states[old.uid] == STATE_UNSUPPORTED
    assert evaluation.states[legacy.uid] == STATE_UNSUPPORTED
    assert old.uid not in evaluation.recommended
    assert legacy.uid not in evaluation.recommended
    planned = {
        item["serial"] for group in evaluation.groups for item in group.snapshot
    }
    assert planned == set(BOOTLOADER_SERIALS[1:])
    # The remaining five are planned exactly as the CLI plans those five.
    assert coordinator_anchors([old, legacy] + rows[1:]) == cli_anchors(rows[1:])
    assert not evaluation.settling


def test_sync_off_keeps_the_stored_plan_but_stops_planning() -> None:
    held = [anchor for *_rest, anchor in TEST_FLEET]
    rows = [
        replace(row, sync_runtime_state="OFF", sync_phase_us=None, hop_anchor=None,
                hop_anchor_stable=False)
        for row in fleet_rows(stored=held)
    ]
    evaluation = evaluate_hop_rows(rows)
    assert set(evaluation.states.values()) == {STATE_NO_SYNC}
    assert evaluation.recommended == {} and not evaluation.groups
    assert not evaluation.settling
    assert [row.hop_plan_anchor for row in rows] == held


def test_unsettled_anchor_holds_the_whole_usb_domain() -> None:
    held = [anchor for *_rest, anchor in TEST_FLEET]
    rows = fleet_rows(stored=held)
    for patch in (
        {"hop_anchor_stable": False},
        {"hop_anchor": None, "hop_anchor_stable": False},
        {"sync_runtime_state": "ACQUIRING"},
        {"hop_plan_support": "UNKNOWN"},
        # Stored plan, anchor elsewhere, correction not spent yet.
        {"hop_anchor": (held[2] + 1) % 7, "hop_plan_corrections": 0},
    ):
        evaluation = evaluate_hop_rows(rows[:2] + [replace(rows[2], **patch)] + rows[3:])
        assert evaluation.settling and evaluation.unsettled == (rows[2].uid,), patch
        assert evaluation.recommended == {}, patch
        assert set(evaluation.states.values()) <= {STATE_MEASURING, STATE_UNKNOWN}

    # The correction was spent and still missed: a fact, not a transient.
    missed = replace(rows[2], hop_anchor=(held[2] + 1) % 7, hop_plan_corrections=1)
    evaluation = evaluate_hop_rows(rows[:2] + [missed] + rows[3:])
    assert not evaluation.settling
    assert STATE_MEASURING not in evaluation.states.values()
    assert evaluation.states[missed.uid] in (STATE_MISMATCH, STATE_STALE)


def test_usb_domains_are_planned_separately_within_the_planner_limit() -> None:
    generator = random.Random(8)
    rows = [
        cat_row(
            random_uid(generator),
            f"{index:010X}-CAT",
            random_table(generator),
            generator.choice((0, 750)),
            generator.randrange(7),
            domain="USB-A" if index < 5 else "USB-B",
        )
        for index in range(9)
    ]
    evaluation = evaluate_hop_rows(rows)
    assert [len(group.cats) for group in evaluation.groups] == [5, 4]
    expected = {**cli_anchors(rows[:5]), **cli_anchors(rows[5:])}
    assert coordinator_anchors(rows) == expected

    crowded = [replace(row, usb_domain="USB-A") for row in rows]
    evaluation = evaluate_hop_rows(crowded)
    assert set(evaluation.states.values()) == {STATE_TOO_MANY}
    assert evaluation.recommended == {} and not evaluation.settling

    alone = evaluate_hop_rows(rows[:1])
    assert alone.states == {rows[0].uid: STATE_SINGLE}


# --- emulated firmware -----------------------------------------------------

LOCK_SECONDS = 1.0
LATCH_SECONDS = 2.0
CORRECTION_SECONDS = 4.0
LATCH_PERIOD_SECONDS = 2.048


@dataclass
class FakeCat:
    uid: str
    serial: str
    channels: tuple[int, ...]
    phase: int | None = 0
    plan: int | None = None
    raw_anchor: int = 0
    version: tuple[int, int, int] = (1, 3, 22)
    capabilities: int = 3
    boot: int = 7
    runtime_sync: bool = True
    correction_works: bool = True
    fail_next_write: bool = False
    flash_error: int = 0
    session_start: float = -100.0
    writes: list[tuple[int, int | None, int]] = field(default_factory=list)
    readbacks: int = 0

    @property
    def device(self) -> HidDevice:
        return HidDevice(
            index=int(self.uid[-2:], 16),
            path="fake-" + self.uid,
            serial=self.serial,
            product="Kotletka Dongle 2.0",
            version=1,
            usage_page=0xFF00,
            usage=1,
            input_report_bytes=64,
            output_report_bytes=64,
            feature_report_bytes=64,
        )


class FakeFleet:
    """Unified v1.3.22 as the host sees it, on a virtual clock."""

    def __init__(self, cats: list[FakeCat], ordinary: tuple = ()) -> None:
        self.cats = {cat.uid: cat for cat in cats}
        self.ordinary = tuple(ordinary)
        self.clock = 0.0
        self.transactions: list[tuple[str, int, bytes]] = []

    # virtual time
    def now(self) -> float:
        return self.clock

    def sleep(self, seconds: float) -> None:
        self.clock += max(0.0, float(seconds))

    def _cat(self, device: HidDevice) -> FakeCat:
        return self.cats[device.path.removeprefix("fake-")]

    def _session(self, cat: FakeCat) -> float:
        return self.clock - cat.session_start

    def _locked(self, cat: FakeCat) -> bool:
        return bool(
            cat.runtime_sync
            and cat.phase is not None
            and self._session(cat) >= LOCK_SECONDS
        )

    def _corrected(self, cat: FakeCat) -> bool:
        return bool(
            cat.plan is not None
            and self._locked(cat)
            and self._session(cat) >= CORRECTION_SECONDS
        )

    def anchor(self, cat: FakeCat) -> int | None:
        if not self._locked(cat) or self._session(cat) < LATCH_SECONDS:
            return None
        if self._corrected(cat) and cat.correction_works:
            return cat.plan
        return cat.raw_anchor

    # HID surface
    def feature_transaction(
        self,
        device: HidDevice,
        command: int,
        payload: bytes = b"",
        *,
        read_response: bool = True,
    ) -> bytes:
        cat = self._cat(device)
        self.transactions.append((cat.serial, command, bytes(payload)))
        if command == 0xA9:
            report = bytearray(64)
            report[:3] = bytes((0xFF, 0xA9, 60))
            report[3:7] = b"WMPW"
            report[15:19] = bytes((*cat.version, cat.capabilities))
            return bytes(report)
        assert command == manager.CMD_UNIFIED and not read_response, command
        action, enabled, low, high = payload
        assert action == 3
        wire = low | (high << 8)
        assert not wire >> 15, "reserved plan bit set"
        phase = (wire & 0x7FF) if enabled else None
        code = (wire >> 11) & 0xF
        assert code in (0, 15) or 8 <= code <= 14, code
        plan = cat.plan if code == 0 else None if code == 15 else code - 8
        cat.writes.append((enabled, phase, code))
        if cat.fail_next_write:
            # The transactional flash write fails: old record, error latched.
            cat.flash_error = 3
            return b""
        if (phase, plan) != (cat.phase, cat.plan):
            # A changed record is flashed and the dongle resets: a new SOF
            # session, an arbitrary new anchor, persistent AUTO sync again.
            cat.phase, cat.plan = phase, plan
            cat.boot += 1
            cat.session_start = self.clock
            cat.runtime_sync = True
            cat.raw_anchor = (cat.raw_anchor + 3) % 7
        return b""

    def enumerate_watchman(self) -> list[HidDevice]:
        return [cat.device for cat in self.cats.values()]

    def read_manager_state(self, _api: object, device: HidDevice) -> SimpleNamespace:
        return SimpleNamespace(physical_uid=self._cat(device).uid)

    def control(self, cat: FakeCat) -> SimpleNamespace:
        return SimpleNamespace(
            abi_version=REQUIRED_UNIFIED_ABI,
            role=UNIFIED_ROLE_PRIMARY,
            board=UNIFIED_BOARD_BARE,
            boot_cookie=cat.boot,
            persistent_sync=cat.phase is not None,
            persistent_sync_phase_us=cat.phase or 0,
            autonomous_sync_supported=True,
            flash_state=0x80 if cat.flash_error else 0,
            flash_error=cat.flash_error,
            config_quarantined=False,
        )

    def read_unified_control(self, _api: object, device: HidDevice) -> SimpleNamespace:
        return self.control(self._cat(device))

    def read_usb_sof_sync(self, _api: object, device: HidDevice) -> SimpleNamespace:
        cat = self._cat(device)
        mode = 3 if cat.runtime_sync and cat.phase is not None else 0
        locked = self._locked(cat)
        anchor = self.anchor(cat)
        return SimpleNamespace(
            protocol_minor=9,
            requested_mode=mode,
            effective_mode=mode,
            locked=locked,
            ppi_owned=locked,
            fault=0,
            fallback=False,
            expected_phase_us=cat.phase or 0,
            hop_anchor_supported=cat.version >= (1, 3, 17),
            hop_anchor=anchor,
            hop_anchor_locked=anchor is not None,
            hop_anchor_trusted=anchor is not None,
            hop_anchor_latches=int(self.clock / LATCH_PERIOD_SECONDS + cat.boot) & 0xFF,
        )

    def read_hop_counters(self, _api: object, device: HidDevice) -> SimpleNamespace:
        cat = self._cat(device)
        cat.readbacks += 1
        reported = cat.version >= (1, 3, 21)
        corrected = self._corrected(cat) and cat.raw_anchor != cat.plan
        return SimpleNamespace(
            hop_plan_reported=reported,
            hop_plan_code=0 if cat.plan is None or not reported else 8 | cat.plan,
            hop_plan_corrections=1 if corrected and reported else 0,
        )

    def disable_usb_sof_sync(self, _api: object, device: HidDevice) -> None:
        self._cat(device).runtime_sync = False

    # Coordinator surface
    def dongle(self, cat: FakeCat) -> SimpleNamespace:
        return SimpleNamespace(
            uid=cat.uid,
            device=cat.device,
            unified=self.control(cat),
            role=UNIFIED_ROLE_PRIMARY,
            channels=cat.channels,
            domain="USB-TEST",
        )

    def discovery(self) -> Discovery:
        return Discovery(
            dongles=tuple(self.dongle(cat) for cat in self.cats.values()),
            ignored_count=0,
            warnings=(),
            ordinary=self.ordinary,
        )

    def find(self, uid: str, **_kwargs: object) -> SimpleNamespace:
        return self.dongle(self.cats[uid])

    def plan_writes(self) -> dict[str, list[tuple[int, int | None, int]]]:
        return {cat.serial: cat.writes for cat in self.cats.values() if cat.writes}

    def cli_plan(self) -> dict[str, int]:
        result = planner.plan_anchors(
            [
                {
                    "serial": bootloader_serial(cat.uid),
                    "usb": cat.serial,
                    "channels": list(cat.channels),
                    "phase": cat.phase,
                    "locked": True,
                    "anchor_locked": True,
                    "anchor": self.anchor(cat),
                }
                for cat in self.cats.values()
            ]
        )
        return {item["usb"]: item["anchor"] for item in result["receivers"]}


def make_fleet(anchors=(4, 4, 4, 4, 4, 4), plans=None) -> FakeFleet:
    return FakeFleet(
        [
            FakeCat(
                uid,
                serial,
                channels,
                phase=phase,
                raw_anchor=anchors[index],
                plan=None if plans is None else plans[index],
                boot=7 + index,
            )
            for index, (uid, serial, channels, phase, _held) in enumerate(TEST_FLEET)
        ]
    )


@contextmanager
def running(fleet: FakeFleet):
    core = Coordinator2Core(
        api=fleet,
        settings=mock.Mock(targets={}, boards={}),
        domain_resolver=SimpleNamespace(resolve=lambda _device: "USB-TEST"),
    )
    with contextlib.ExitStack() as stack:
        for target, name, value in (
            ("time", "monotonic", fleet.now),
            ("time", "sleep", fleet.sleep),
            (manager, "read_unified_control", fleet.read_unified_control),
            (manager, "read_hop_counters", fleet.read_hop_counters),
            (manager, "read_manager_state", fleet.read_manager_state),
            (core_module, "read_unified_control", fleet.read_unified_control),
            (core_module, "read_hop_counters", fleet.read_hop_counters),
            (core_module, "read_usb_sof_sync", fleet.read_usb_sof_sync),
            (core_module, "disable_usb_sof_sync", fleet.disable_usb_sof_sync),
            (core_module, "read_primary_rssi", mock.Mock(side_effect=OSError("no RSSI"))),
            (core, "discover", lambda **_kwargs: fleet.discovery()),
            (
                core,
                "_discover_complete_set_for_global_operation",
                lambda **_kwargs: fleet.discovery(),
            ),
            (core, "_find_universal_by_uid", fleet.find),
            (core, "_snapshot_sync_rollback", lambda _dongles: ()),
        ):
            if isinstance(target, str):
                stack.enter_context(mock.patch(f"{target}.{name}", value))
            else:
                stack.enter_context(mock.patch.object(target, name, value))
        yield core


def rows_by_serial(preview) -> dict[str, object]:
    return {row.serial: row for row in preview.rows}


def test_monitor_reports_anchor_plan_corrections_and_support() -> None:
    fleet = make_fleet(plans=(2, None, 5, 6, 2, 0), anchors=(2, 0, 1, 6, 2, 0))
    cats = list(fleet.cats.values())
    cats[1].version, cats[1].capabilities = (1, 3, 20), 3
    cats[4].capabilities = 1
    cats[2].correction_works = False
    legacy = OrdinaryDongle(
        uid="LEGACY-UID",
        serial="033DA3198E-CAT",
        product="Kotletka Dongle 2.0",
        watchman_id=0x033DA3198E,
        channels=LADDER,
        domain="USB-TEST",
        source="LEGACY",
        display_role="CAT",
        compatibility_error="firmware ABI is too old",
    )
    fleet.ordinary = (legacy,)
    with running(fleet) as core:
        discovery = fleet.discovery()
        first = {row.serial: row for row in core.monitor(discovery)}
        fleet.sleep(1.0)
        core.monitor(discovery)
        fleet.sleep(LATCH_PERIOD_SECONDS)
        rows = {row.serial: row for row in core.monitor(discovery)}

    current = rows["8D996B0E10-CAT"]
    assert (current.hop_plan_support, current.firmware_version) == ("SUPPORTED", "1.3.22")
    assert (current.hop_anchor, current.hop_plan_anchor) == (2, 2)
    assert current.hop_plan_corrections == 0
    # One sample is not a stable anchor; the same value on a later latch is.
    assert not first["8D996B0E10-CAT"].hop_anchor_stable
    assert current.hop_anchor_stable

    missed = rows["027BE118F0-CAT"]
    assert (missed.hop_anchor, missed.hop_plan_anchor) == (1, 5)
    assert missed.hop_plan_corrections == 1

    # Capability bit on a release older than 1.3.21, and a current release
    # without the bit: both flagged, and neither is asked for a plan record.
    old = rows["4B812DF877-CAT"]
    no_bit = rows["479AF7E1CF-CAT"]
    assert (old.hop_plan_support, old.firmware_version) == ("UNSUPPORTED", "1.3.20")
    assert (no_bit.hop_plan_support, no_bit.firmware_version) == ("UNSUPPORTED", "1.3.22")
    assert old.hop_anchor == 0 and old.hop_plan_anchor is None
    assert old.hop_plan_corrections is None
    assert cats[1].readbacks == 0 and cats[4].readbacks == 0

    assert rows["033DA3198E-CAT"].hop_plan_support == "UNSUPPORTED"
    assert rows["033DA3198E-CAT"].read_only
    # Monitoring is read-only: one capability query per boot and nothing else
    # through the raw transaction path; the legacy dongle is never addressed.
    assert all(command == 0xA9 and not payload for _s, command, payload in fleet.transactions)
    assert sorted(serial for serial, _c, _p in fleet.transactions) == sorted(
        cat.serial for cat in cats
    )
    assert fleet.plan_writes() == {}
    evaluation = evaluate_hop_rows(tuple(rows.values()))
    assert evaluation.states[old.uid] == STATE_UNSUPPORTED
    assert evaluation.states["LEGACY-UID"] == STATE_UNSUPPORTED


class RecordingAudit:
    def __init__(self) -> None:
        self.events: list[str] = []

    def event(self, event: str, **_details: object) -> None:
        self.events.append(event)

    def exception(self, event: str, _error: BaseException, **_details: object) -> None:
        self.events.append(event)

    def operation(self, _name: str, **_details: object):
        return contextlib.nullcontext("test-operation")


def test_monitor_row_survives_a_failed_hop_read() -> None:
    fleet = make_fleet()
    with running(fleet) as core:
        core.audit = RecordingAudit()
        audit_records = core.audit.events
        with mock.patch.object(
            core_module,
            "read_hop_counters",
            side_effect=OSError(31, "HidD_GetFeature failed"),
        ):
            discovery = fleet.discovery()
            failed = core.monitor(discovery)
            core.monitor(discovery)
        recovered = core.monitor(discovery)
    assert {row.hop_plan_support for row in failed} == {"UNKNOWN"}
    assert all(row.sync_runtime_state == "LOCKED" for row in failed)
    assert all("HidD_GetFeature" not in row.error for row in failed)
    assert set(evaluate_hop_rows(failed).states.values()) == {STATE_UNKNOWN}
    # Reported once per receiver, not once per second.
    assert audit_records.count("hop_plan.monitor_read_error") == len(fleet.cats)
    assert {row.hop_plan_support for row in recovered} == {"SUPPORTED"}


def test_preview_matches_cli_and_apply_writes_only_changed_anchors() -> None:
    fleet = make_fleet(anchors=(4, 4, 4, 1, 1, 1))
    expected = fleet.cli_plan()
    assert len(set(expected.values())) > 1
    with running(fleet) as core:
        started = fleet.now()
        preview = core.preview_hop_plan("APPLY")
        # An anchor seen once is not planned from: with no monitor history the
        # preview has to span a second frame-1 latch.
        assert fleet.now() - started >= LATCH_PERIOD_SECONDS
        assert fleet.plan_writes() == {}, "preview must not write"
        planned = {row.serial: row.planned_anchor for row in preview.rows}
        assert planned == expected
        # Nothing is stored yet, so every planned CAT needs its record; the
        # CLI snapshot is the planner's exact input.
        assert {row.action for row in preview.rows} == {HOP_PLAN_ACTION_WRITE}
        logged = planner.plan_anchors([dict(row) for row in preview.snapshots[0]])
        assert {item["usb"]: item["anchor"] for item in logged["receivers"]} == expected
        assert list(preview.planned_cost) == logged["planned"]
        assert list(preview.baseline_cost) == logged["baseline"]

        written = core.apply_hop_plan(preview)
        assert sorted(written) == sorted(expected)
        # Wire command: AUTO stays enabled on the same phase, plan code 8|anchor.
        for uid, serial, _channels, phase, _held in TEST_FLEET:
            assert fleet.cats[uid].writes == [(1, phase, 8 | expected[serial])]
        # apply returned only after every CAT was locked on its planned anchor.
        assert {
            cat.serial: fleet.anchor(cat) for cat in fleet.cats.values()
        } == expected

        # A second calculation finds its own result and writes nothing.
        again = core.preview_hop_plan("APPLY")
        assert {row.action for row in again.rows} == {HOP_PLAN_ACTION_KEEP}
        assert {row.state for row in again.rows} == {STATE_APPLIED}
        assert {row.serial: row.planned_anchor for row in again.rows} == expected
        assert core.apply_hop_plan(again) == ()
    assert all(len(cat.writes) == 1 for cat in fleet.cats.values())


def test_apply_skips_cats_whose_stored_anchor_is_already_planned() -> None:
    held = [anchor for *_rest, anchor in TEST_FLEET]
    fleet = make_fleet(anchors=held, plans=held)
    # One CAT lost its record (as after a DeviceID change) and sits elsewhere.
    lost = fleet.cats[TEST_FLEET[2][0]]
    lost.plan, lost.raw_anchor = None, (held[2] + 2) % 7
    expected = fleet.cli_plan()
    with running(fleet) as core:
        preview = core.preview_hop_plan("APPLY")
        actions = {row.serial: row.action for row in preview.rows}
        changed = {
            row.serial
            for row in preview.rows
            if row.stored_anchor != row.planned_anchor
        }
        assert lost.serial in changed
        assert {s for s, a in actions.items() if a == HOP_PLAN_ACTION_WRITE} == changed
        assert {row.serial: row.planned_anchor for row in preview.rows} == expected
        assert sorted(core.apply_hop_plan(preview)) == sorted(changed)
    assert set(fleet.plan_writes()) == changed
    assert len(changed) < len(fleet.cats)
    assert {cat.serial: fleet.anchor(cat) for cat in fleet.cats.values()} == expected


def test_apply_refuses_inputs_that_changed_after_preview() -> None:
    def mutate_phase(fleet: FakeFleet) -> None:
        fleet.cats[TEST_FLEET[0][0]].phase = 750

    def mutate_table(fleet: FakeFleet) -> None:
        cat = fleet.cats[TEST_FLEET[1][0]]
        cat.channels = cat.channels[1:] + cat.channels[:1]

    def mutate_identity(fleet: FakeFleet) -> None:
        fleet.cats[TEST_FLEET[1][0]].serial = "00000000AA-CAT"

    def mutate_anchor(fleet: FakeFleet) -> None:
        cat = fleet.cats[TEST_FLEET[3][0]]
        cat.raw_anchor = (cat.raw_anchor + 1) % 7

    def remove_cat(fleet: FakeFleet) -> None:
        fleet.cats.pop(TEST_FLEET[5][0])

    def add_cat(fleet: FakeFleet) -> None:
        fleet.cats["00000000C0000009"] = FakeCat(
            "00000000C0000009", "0000000009-CAT", LADDER, phase=0, raw_anchor=3
        )

    for mutate in (mutate_phase, mutate_table, mutate_identity, mutate_anchor,
                   remove_cat, add_cat):
        fleet = make_fleet(anchors=(4, 4, 4, 1, 1, 1))
        with running(fleet) as core:
            preview = core.preview_hop_plan("APPLY")
            mutate(fleet)
            fleet.sleep(3 * LATCH_PERIOD_SECONDS)
            try:
                core.apply_hop_plan(preview)
            except HopPlanError as error:
                assert error.code == HopPlanError.CHANGED, mutate.__name__
            else:
                raise AssertionError(f"{mutate.__name__}: stale preview applied")
        assert fleet.plan_writes() == {}, mutate.__name__


def test_failed_write_stops_the_apply_and_names_what_was_written() -> None:
    fleet = make_fleet(anchors=(4, 4, 4, 1, 1, 1))
    with running(fleet) as core:
        preview = core.preview_hop_plan("APPLY")
        order = [row.serial for row in preview.writes]
        broken = next(cat for cat in fleet.cats.values() if cat.serial == order[2])
        broken.fail_next_write = True
        try:
            core.apply_hop_plan(preview)
        except HopPlanError as error:
            assert error.code == HopPlanError.WRITE_FAILED
            assert error.serials == (order[2],)
            assert list(error.written) == order[:2]
        else:
            raise AssertionError("flash failure was reported as success")
    # The receivers after the failure were never commanded.
    assert set(fleet.plan_writes()) == set(order[:3])


def test_stored_plan_that_never_reaches_the_air_is_reported() -> None:
    fleet = make_fleet(anchors=(4, 4, 4, 1, 1, 1))
    with running(fleet) as core:
        preview = core.preview_hop_plan("APPLY")
        stuck = next(
            fleet.cats[row.uid]
            for row in preview.writes
            # After its reset this CAT comes up three hops further on.
            if (fleet.cats[row.uid].raw_anchor + 3) % 7 != row.planned_anchor
        )
        stuck.correction_works = False
        try:
            core.apply_hop_plan(preview)
        except HopPlanError as error:
            assert error.code == HopPlanError.VERIFY_FAILED
            assert error.serials == (stuck.serial,)
        else:
            raise AssertionError("an unapplied anchor passed verification")
        # Readback did succeed, so the record is there and only the on-air
        # proof is missing; the next calculation works from the real anchors.
        assert stuck.plan is not None
        after = rows_by_serial(core.preview_hop_plan("APPLY"))
        assert after[stuck.serial].measured_anchor == stuck.raw_anchor


def test_preview_waits_for_stable_anchors_and_gives_up_in_bounded_time() -> None:
    fleet = make_fleet(anchors=(4, 4, 4, 1, 1, 1))
    late = fleet.cats[TEST_FLEET[0][0]]
    late.session_start = 0.0  # just reset: no LOCK, no latch yet
    with running(fleet) as core:
        started = fleet.now()
        preview = core.preview_hop_plan("APPLY")
        waited = fleet.now() - started
        assert LATCH_SECONDS <= waited <= core_module.HOP_PLAN_SETTLE_TIMEOUT_SECONDS
        assert {row.action for row in preview.rows} == {HOP_PLAN_ACTION_WRITE}

        late.runtime_sync = True
        late.session_start = fleet.now() + 3600.0  # never locks
        try:
            core.preview_hop_plan("APPLY")
        except HopPlanError as error:
            assert error.code == HopPlanError.UNSETTLED
            assert error.serials == (late.serial,)
        else:
            raise AssertionError("preview planned around an unsettled CAT")
    assert fleet.plan_writes() == {}


def test_clear_resets_only_cats_that_hold_a_plan() -> None:
    held = [anchor for *_rest, anchor in TEST_FLEET]
    fleet = make_fleet(anchors=held, plans=(2, None, 5, None, 2, 0))
    with running(fleet) as core:
        preview = core.preview_hop_plan("CLEAR")
        actions = {row.serial: row.action for row in preview.rows}
        holders = {cat.serial for cat in fleet.cats.values() if cat.plan is not None}
        assert {s for s, a in actions.items() if a == HOP_PLAN_ACTION_WRITE} == holders
        assert {s for s, a in actions.items() if a == HOP_PLAN_ACTION_KEEP} == (
            set(actions) - holders
        )
        assert sorted(core.apply_hop_plan(preview)) == sorted(holders)
        # Wire command 15 with the SYNC phase preserved, and a zero readback.
        for cat in fleet.cats.values():
            assert cat.writes == ([(1, cat.phase, 15)] if cat.serial in holders else [])
            assert cat.plan is None and cat.phase is not None
        assert {row.action for row in core.preview_hop_plan("CLEAR").rows} == {
            HOP_PLAN_ACTION_KEEP
        }


def test_sync_off_does_not_erase_or_rewrite_the_plan() -> None:
    held = [anchor for *_rest, anchor in TEST_FLEET]
    fleet = make_fleet(anchors=held, plans=held)
    with running(fleet) as core:
        core.disable_sync()
        assert all(not cat.runtime_sync for cat in fleet.cats.values())
        # Runtime OFF only: no persistent write, no reset, records intact.
        assert fleet.plan_writes() == {}
        assert [cat.plan for cat in fleet.cats.values()] == held

        rows = core.monitor(fleet.discovery())
        assert [row.hop_plan_anchor for row in rows] == held
        assert {row.sync_runtime_state for row in rows} == {"OFF"}
        assert set(evaluate_hop_rows(rows).states.values()) == {STATE_NO_SYNC}

        # Without LOCK there is nothing to plan, and a clear would have to
        # reset the dongles back into AUTO sync, so both leave them alone.
        apply_preview = core.preview_hop_plan("APPLY")
        assert {row.action for row in apply_preview.rows} == {HOP_PLAN_ACTION_SKIP}
        clear_preview = core.preview_hop_plan("CLEAR")
        assert {row.action for row in clear_preview.rows} == {HOP_PLAN_ACTION_SKIP}
        assert {row.state for row in clear_preview.rows} == {STATE_NO_SYNC}
        assert [row.stored_anchor for row in clear_preview.rows] == held
        assert core.apply_hop_plan(apply_preview) == ()
        assert core.apply_hop_plan(clear_preview) == ()
    assert fleet.plan_writes() == {}
    assert [cat.plan for cat in fleet.cats.values()] == held


def test_unsupported_cat_is_never_written() -> None:
    fleet = make_fleet(anchors=(4, 4, 4, 1, 1, 1))
    old = fleet.cats[TEST_FLEET[0][0]]
    old.version = (1, 3, 20)
    with running(fleet) as core:
        preview = core.preview_hop_plan("APPLY")
        rows = rows_by_serial(preview)
        assert rows[old.serial].action == HOP_PLAN_ACTION_SKIP
        assert rows[old.serial].state == STATE_UNSUPPORTED
        assert rows[old.serial].planned_anchor is None
        core.apply_hop_plan(preview)
        assert rows_by_serial(core.preview_hop_plan("CLEAR"))[old.serial].action == (
            HOP_PLAN_ACTION_KEEP
        )
    assert old.writes == [] and old.readbacks == 0
    assert set(fleet.plan_writes()) == {
        cat.serial for cat in fleet.cats.values() if cat is not old
    }


def main() -> None:
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)} Coordinator 2.0 hop-plan tests")


if __name__ == "__main__":
    main()
