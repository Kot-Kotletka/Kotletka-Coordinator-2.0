#!/usr/bin/env python3
"""CAT hop-anchor planning rules for Kotletka Coordinator 2.0.

Decision logic only; this module performs no HID I/O.  The exact search and
its objective stay in ``watchman_hop_plan.plan_anchors`` so the Coordinator
and the command-line planner cannot drift apart: the code below only builds
that planner's snapshot from live CAT state and classifies every CAT against
the result.

Nothing is remembered between calls.  A plan is "stale" exactly when the
planner, fed the receivers that are present right now, no longer returns the
anchors stored in the dongles; a changed CAT set, phase, DeviceID or channel
table therefore shows up without any host-side bookkeeping.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from watchman_hop_plan import plan_anchors


HOP_COUNT = 7
SYNC_PHASES_US = (0, 750)
# v1.3.21 introduced the persistent plan; both the release number and the
# capability bit must agree before any plan command is offered.
HOP_PLAN_MIN_FIRMWARE = (1, 3, 21)
HOP_PLAN_CAPABILITY = 0x02
# Limit of the exact search in watchman_hop_plan.validate_snapshot.
HOP_PLAN_GROUP_LIMIT = 8
CAPABILITY_COMMAND = 0xA9
CAPABILITY_MAGIC = b"WMPW"
CAPABILITY_RELEASE_OFFSET = 15

SUPPORT_SUPPORTED = "SUPPORTED"
SUPPORT_UNSUPPORTED = "UNSUPPORTED"
SUPPORT_UNKNOWN = "UNKNOWN"
SUPPORT_NOT_APPLICABLE = "NOT_APPLICABLE"

# Per-CAT verdicts.  The first group excludes a receiver from planning, the
# second describes a receiver the planner has placed.
STATE_NOT_APPLICABLE = "NOT_APPLICABLE"
STATE_UNSUPPORTED = "UNSUPPORTED"
STATE_UNKNOWN = "UNKNOWN"
STATE_NO_SYNC = "NO_SYNC"
STATE_INVALID_TABLE = "INVALID_TABLE"
STATE_MEASURING = "MEASURING"
STATE_SINGLE = "SINGLE"
STATE_TOO_MANY = "TOO_MANY"
STATE_STALE = "STALE"
STATE_MISMATCH = "MISMATCH"
STATE_APPLIED = "APPLIED"

# A receiver in one of these states will leave it by itself within seconds.
TRANSIENT_STATES = (STATE_UNKNOWN, STATE_MEASURING)

_PHYSICAL_UID = re.compile(r"[0-9A-F]{16}")


def parse_hop_capability(
    report: bytes,
) -> tuple[tuple[int, int, int] | None, int]:
    """Release number and capability bits of the WMPW (0xA9) page.

    Firmware older than v1.3.19 leaves the four bytes zero: no release and
    therefore no capabilities.
    """

    if (
        len(report) < CAPABILITY_RELEASE_OFFSET + 4
        or report[0] != 0xFF
        or report[1] != CAPABILITY_COMMAND
        or report[3:7] != CAPABILITY_MAGIC
    ):
        raise ValueError("not a Watchman WMPW (0xA9) response")
    major, minor, patch, capabilities = report[
        CAPABILITY_RELEASE_OFFSET:CAPABILITY_RELEASE_OFFSET + 4
    ]
    if (major, minor, patch) == (0, 0, 0):
        return None, 0
    return (major, minor, patch), capabilities


def hop_plan_supported(
    version: tuple[int, int, int] | None,
    capabilities: int,
) -> bool:
    return bool(
        version is not None
        and version >= HOP_PLAN_MIN_FIRMWARE
        and capabilities & HOP_PLAN_CAPABILITY
    )


def format_firmware_version(version: tuple[int, int, int] | None) -> str:
    return "" if version is None else ".".join(str(part) for part in version)


def stored_anchor_from_code(code: int) -> int | None:
    """Decode the 0xC5 plan nibble: 0 is "no plan", 8..14 are anchors 0..6."""

    return code - 8 if 8 <= code < 8 + HOP_COUNT else None


def planner_identity(physical_uid: str) -> str:
    """Receiver identity the command-line planner sorts by.

    Fleet snapshots name a receiver by the USB serial of its Open DFU
    bootloader, ``(DEVICEADDR[1] | 0xC000) & 0xFFFF`` followed by
    ``DEVICEADDR[0]``.  The planner keeps the first receiver in that order on
    its measured anchor, so the Coordinator has to use the same key to return
    the same anchors.
    """

    uid = physical_uid.strip().upper()
    if not _PHYSICAL_UID.fullmatch(uid):
        return uid
    return f"{(int(uid[:8], 16) & 0xFFFF) | 0xC000:04X}{int(uid[8:], 16):08X}"


@dataclass(frozen=True)
class HopCat:
    """Everything the planning rules need to know about one CAT."""

    uid: str
    serial: str
    usb_domain: str
    channels: tuple[int, ...]
    support: str
    sync_locked: bool
    # SYNC is enabled but has not reached LOCK yet.
    sync_settling: bool
    phase_us: int | None
    # Hop index latched at USB frame 1 while the PLL held LOCK.
    anchor: int | None
    # The same anchor was observed on two different frame-1 latches.
    anchor_stable: bool
    stored_anchor: int | None
    corrections: int | None
    firmware_version: str = ""

    @property
    def identity(self) -> str:
        return planner_identity(self.uid)


@dataclass(frozen=True)
class HopGroup:
    """One USB timing domain the planner has placed."""

    usb_domain: str
    cats: tuple[HopCat, ...]
    planned: tuple[int, ...]
    baseline_cost: tuple[int, ...]
    planned_cost: tuple[int, ...]
    snapshot: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class HopEvaluation:
    states: dict[str, str]
    recommended: dict[str, int]
    groups: tuple[HopGroup, ...]
    # Receivers that are themselves still settling, not merely waiting for a
    # neighbour in their USB domain.
    unsettled: tuple[str, ...]

    @property
    def settling(self) -> bool:
        return bool(self.unsettled)

    def state(self, uid: str) -> str:
        return self.states.get(uid, STATE_NOT_APPLICABLE)


def _valid_table(channels: Sequence[int]) -> bool:
    return (
        len(channels) == HOP_COUNT
        and len(set(channels)) == HOP_COUNT
        and all(type(channel) is int and 2 <= channel <= 80 for channel in channels)
    )


def _excluded_state(cat: HopCat) -> str | None:
    """Reason this CAT cannot take part in planning right now, if any."""

    if cat.support == SUPPORT_UNSUPPORTED:
        return STATE_UNSUPPORTED
    if cat.support != SUPPORT_SUPPORTED:
        return STATE_UNKNOWN
    if cat.sync_settling:
        return STATE_MEASURING
    # The firmware stores a plan without LOCK but never applies it; an
    # unlocked receiver also has no trustworthy anchor to plan from.
    if not cat.sync_locked or cat.phase_us not in SYNC_PHASES_US:
        return STATE_NO_SYNC
    if not _valid_table(cat.channels):
        return STATE_INVALID_TABLE
    if (
        type(cat.anchor) is not int
        or not 0 <= cat.anchor < HOP_COUNT
        or not cat.anchor_stable
    ):
        return STATE_MEASURING
    if (
        cat.stored_anchor is not None
        and cat.anchor != cat.stored_anchor
        and not cat.corrections
    ):
        # A stored plan is applied by one hop slip shortly after LOCK.  Until
        # that correction has been spent the measured anchor is about to move.
        return STATE_MEASURING
    return None


def planner_snapshot(cats: Sequence[HopCat]) -> tuple[dict[str, object], ...]:
    """Rows in the exact format ``watchman_hop_plan.py plan`` reads."""

    return tuple(
        {
            "serial": cat.identity,
            "usb": cat.serial,
            "channels": [int(channel) for channel in cat.channels],
            "phase": cat.phase_us,
            "locked": True,
            "anchor_locked": True,
            "anchor": cat.anchor,
            "anchor_after": cat.anchor,
        }
        for cat in cats
    )


def evaluate_hop_plan(cats: Sequence[HopCat]) -> HopEvaluation:
    """Classify every CAT and plan each USB timing domain that is ready.

    USB frame numbers, and with them hop anchors, are only comparable between
    receivers of one host controller, so every domain is planned on its own.
    """

    states: dict[str, str] = {}
    recommended: dict[str, int] = {}
    groups: list[HopGroup] = []
    unsettled: list[str] = []
    by_domain: dict[str, list[HopCat]] = {}
    for cat in cats:
        by_domain.setdefault(cat.usb_domain, []).append(cat)

    for domain in sorted(by_domain):
        members = by_domain[domain]
        ready: list[HopCat] = []
        waiting = False
        for cat in members:
            excluded = _excluded_state(cat)
            if excluded is None:
                ready.append(cat)
                continue
            states[cat.uid] = excluded
            if excluded in TRANSIENT_STATES:
                waiting = True
                unsettled.append(cat.uid)
        if waiting:
            # Planning around a receiver that is about to join would publish
            # a plan that is stale a moment later.
            for cat in ready:
                states[cat.uid] = STATE_MEASURING
            continue
        if not ready:
            continue
        if len(ready) == 1:
            states[ready[0].uid] = STATE_SINGLE
            continue
        if len(ready) > HOP_PLAN_GROUP_LIMIT:
            for cat in ready:
                states[cat.uid] = STATE_TOO_MANY
            continue
        snapshot = planner_snapshot(ready)
        try:
            result = plan_anchors([dict(row) for row in snapshot])
        except ValueError:
            for cat in ready:
                states[cat.uid] = STATE_INVALID_TABLE
            continue
        planned_by_identity = {
            str(receiver["serial"]): int(receiver["anchor"])
            for receiver in result["receivers"]
        }
        ordered = tuple(sorted(ready, key=lambda cat: cat.identity))
        for cat in ordered:
            anchor = planned_by_identity[cat.identity]
            recommended[cat.uid] = anchor
            if cat.stored_anchor != anchor:
                states[cat.uid] = STATE_STALE
            elif cat.anchor != anchor:
                # The stored plan is right but its one correction of this
                # SOF session did not land on it.
                states[cat.uid] = STATE_MISMATCH
            else:
                states[cat.uid] = STATE_APPLIED
        groups.append(
            HopGroup(
                usb_domain=domain,
                cats=ordered,
                planned=tuple(planned_by_identity[cat.identity] for cat in ordered),
                baseline_cost=tuple(int(value) for value in result["baseline"]),
                planned_cost=tuple(int(value) for value in result["planned"]),
                snapshot=snapshot,
            )
        )
    return HopEvaluation(
        states=states,
        recommended=recommended,
        groups=tuple(groups),
        unsettled=tuple(unsettled),
    )


def evaluate_stored_hop_plan(cats: Sequence[HopCat]) -> HopEvaluation:
    """Display readback, not a second global optimisation behind the user's back.

    A joint plan was calculated for an explicit selection. Replanning all live
    CATs here would include unselected receivers and mark a valid plan stale.
    Green now means the stored anchor is reached; yellow means a settled mismatch.
    """
    states, recommended, unsettled = {}, {}, []
    for cat in cats:
        excluded = _excluded_state(cat)
        if excluded is not None:
            states[cat.uid] = excluded
            if excluded in TRANSIENT_STATES:
                unsettled.append(cat.uid)
        elif cat.stored_anchor is None:
            states[cat.uid] = STATE_UNKNOWN
        else:
            recommended[cat.uid] = cat.stored_anchor
            states[cat.uid] = STATE_APPLIED if cat.anchor == cat.stored_anchor else STATE_MISMATCH
    return HopEvaluation(states, recommended, (), tuple(unsettled))


__all__ = [
    "HOP_PLAN_CAPABILITY",
    "HOP_PLAN_GROUP_LIMIT",
    "HOP_PLAN_MIN_FIRMWARE",
    "HopCat",
    "HopEvaluation",
    "HopGroup",
    "STATE_APPLIED",
    "STATE_INVALID_TABLE",
    "STATE_MEASURING",
    "STATE_MISMATCH",
    "STATE_NOT_APPLICABLE",
    "STATE_NO_SYNC",
    "STATE_SINGLE",
    "STATE_STALE",
    "STATE_TOO_MANY",
    "STATE_UNKNOWN",
    "STATE_UNSUPPORTED",
    "SUPPORT_NOT_APPLICABLE",
    "SUPPORT_SUPPORTED",
    "SUPPORT_UNKNOWN",
    "SUPPORT_UNSUPPORTED",
    "TRANSIENT_STATES",
    "evaluate_hop_plan",
    "format_firmware_version",
    "hop_plan_supported",
    "parse_hop_capability",
    "planner_identity",
    "planner_snapshot",
    "stored_anchor_from_code",
]
