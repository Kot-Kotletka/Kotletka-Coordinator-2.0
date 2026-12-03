"""Selected-CAT radio configuration. No HID access until run_selected is called.

The planner is Claude's offline search in watchman_stable_plan (the owner's rules
of 2026-10-21); it takes its identity catalogue from watchman_spread_plan.
This layer owns selection, preflight, persistent writes, readback and rollback.
It never includes an unselected receiver in the optimisation or write set.
"""
from __future__ import annotations

import re
import struct
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Sequence

from watchman_channels import channels_from_watchman_id, raw_to_watchman_id
from watchman_coordinator2_hop import hop_plan_supported, parse_hop_capability, stored_anchor_from_code
from watchman_manager_cli import (
    CMD_RESET_RAW_ID, CMD_SET_RAW_ID, UNIFIED_ROLE_PRIMARY, UsbSofSyncState,
    disable_usb_sof_sync, read_hop_counters, set_unified_persistent_sync,
)


def prepare_radio_planner():
    """Load NumPy before a background thread starts reading the stdin pipe.

    First-importing its native DLLs while that read is blocked can deadlock on
    Windows (numpy/numpy#24290). This only imports code: it builds no ID pools
    and accesses no devices.
    """
    import watchman_stable_plan

    return watchman_stable_plan


class RadioProgress(str):
    """A progress line that also says what has really been done.

    ``stage``  check, plan, same (a CAT that needs nothing), write, written,
               verified, verify, restore or done.
    ``index``  CATs already written, of ``total`` that need writing.
    ``uid``    the CAT the line is about, or empty. The text of a ``written``
               line is the serial the CAT has now.
    ``done``   share of the work finished, and ``goal`` the share after the step
               in progress; None while the amount of work is not known.
    """

    stage: str
    index: int
    total: int
    uid: str
    done: int
    goal: int

    def __new__(cls, text: str, *, stage: str, index: int = 0, total: int = 0, uid: str = "",
                done: float | None = None, goal: float | None = None) -> "RadioProgress":
        line = super().__new__(cls, text)
        line.stage, line.index, line.total, line.uid = stage, index, total, uid
        line.done = -1 if done is None else min(1000, max(0, round(done * 1000)))
        line.goal = line.done if done is None or goal is None else min(1000, max(line.done, round(goal * 1000)))
        return line

    @property
    def fields(self) -> tuple[str, int, int, str, int, int]:
        return self.stage, self.index, self.total, self.uid, self.done, self.goal


# How much of the work each step is. The ID and the SYNC record are separate
# firmware commands and each one restarts the dongle (about 2 s of USB); reading
# a CAT back takes a fraction of that.
RESTART_SHARE, VERIFY_SHARE = 2.0, 0.3


class _Work:
    """Turns finished steps into RadioProgress lines."""

    def __init__(self, progress: Callable[[str], None], total: float, cats: int) -> None:
        self.progress, self.total, self.cats, self.finished = progress, total or 1.0, cats, 0.0

    def say(self, text: str, stage: str, index: int, uid: str = "", *, step: float = 0.0) -> None:
        """``step`` is the size of the step that starts now."""
        self.progress(RadioProgress(text, stage=stage, index=index, total=self.cats, uid=uid,
                                    done=self.finished / self.total,
                                    goal=min(self.total, self.finished + step) / self.total))

    def add(self, step: float) -> None:
        self.finished = min(self.total, self.finished + step)


@dataclass(frozen=True)
class RadioSettings:
    uid: str
    serial: str
    domain: str
    physical_low: int
    physical_high: int
    raw_low: int
    raw_high: int
    active: bool
    phase: int | None
    anchor: int | None
    board: int
    power: int
    # What SYNC was doing when this was read; not a setting.
    sync: UsbSofSyncState | None = field(default=None, compare=False, repr=False)


def selected_uids(values: Sequence[str]) -> tuple[str, ...]:
    result = tuple(value.strip().upper() for value in values)
    if (not 1 <= len(result) <= 64 or len(set(result)) != len(result)
            or any(not re.fullmatch(r"[0-9A-F]{16}", uid) for uid in result)):
        raise ValueError("Select 1 to 64 different CATs with a valid hardware UID")
    return tuple(sorted(result))


def _read(core, uid: str, *, timeout_seconds: float = 10.0) -> RadioSettings:
    cat = core._find_universal_by_uid(uid, timeout_seconds=timeout_seconds)
    state, control = cat.radio.state, cat.unified
    identity = raw_to_watchman_id(state.effective_low, state.effective_high)
    if state.derived_id != identity or cat.channels != channels_from_watchman_id(identity):
        raise RuntimeError(f"{cat.device.serial}: the current ID and channels do not match")
    if cat.role != UNIFIED_ROLE_PRIMARY:
        raise ValueError(f"{cat.device.serial}: the selected device is no longer a CAT")
    if (control.config_quarantined or control.flash_state or control.flash_error
            or state.flash_state or state.flash_error):
        raise RuntimeError(f"{cat.device.serial}: the configuration is damaged or being written")
    version, capabilities = parse_hop_capability(core.api.feature_transaction(cat.device, 0xA9))
    if not hop_plan_supported(version, capabilities):
        raise RuntimeError(f"{cat.device.serial}: update the firmware, it has no hop plan support")
    hop = read_hop_counters(core.api, cat.device)
    if not hop.hop_plan_reported or hop.hop_plan_code not in (0, *range(8, 15)):
        raise RuntimeError(f"{cat.device.serial}: the stored hop plan is not valid")
    sync = core._read_sync_retry(core.api, cat.device)
    domain = cat.domain if not cat.domain.startswith("UNKNOWN:") else f"UNKNOWN:{uid}"
    return RadioSettings(uid, cat.device.serial, domain, state.physical_low, state.physical_high,
                         state.effective_low, state.effective_high, state.config_active,
                         control.persistent_sync_phase_us if control.persistent_sync else None,
                         stored_anchor_from_code(hop.hop_plan_code), control.board, control.desired_txpower_dbm,
                         sync)


def _settled(target: RadioSettings, sync: UsbSofSyncState) -> bool:
    """Is SYNC already doing what the target record asks for?"""
    if target.phase is None:
        return not sync.requested_mode and not sync.effective_mode
    return (sync.locked and sync.ppi_owned and not sync.fault and not sync.fallback
            and sync.requested_mode == sync.effective_mode == 3
            and sync.expected_phase_us == target.phase
            and (target.anchor is None or
                 (sync.hop_anchor_trusted and sync.hop_anchor == target.anchor)))


def _write_identity(core, target: RadioSettings) -> bool:
    """Set the DeviceID if it differs; True when the dongle was restarted for it."""
    cat = core._find_universal_by_uid(target.uid)
    state = cat.radio.state
    if ((state.effective_low, state.effective_high, state.config_active)
            == (target.raw_low, target.raw_high, target.active)):
        return False
    physical = (target.raw_low, target.raw_high) == (target.physical_low, target.physical_high)
    if not target.active and not physical:
        raise ValueError("Contradictory DeviceID state")
    command = CMD_SET_RAW_ID if target.active else CMD_RESET_RAW_ID
    payload = struct.pack("<II", target.raw_low, target.raw_high) if target.active else b""
    try:
        core.api.feature_transaction(cat.device, command, payload, read_response=False)
    except OSError:
        # The command can reset USB before SET_FEATURE completes; only readback
        # below decides whether it succeeded.
        pass
    deadline = time.monotonic() + 15.0
    while True:
        try:
            live = core._find_universal_by_uid(target.uid, timeout_seconds=0.2)
            state = live.radio.state
            if ((state.effective_low, state.effective_high, state.config_active)
                    == (target.raw_low, target.raw_high, target.active)):
                expected = raw_to_watchman_id(target.raw_low, target.raw_high)
                if state.derived_id != expected or live.channels != channels_from_watchman_id(expected):
                    raise RuntimeError("The DeviceID and channels do not match the plan")
                return True
        except (OSError, RuntimeError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{target.serial}: the new DeviceID is not confirmed")
        time.sleep(0.1)


def _write(core, target: RadioSettings, restarted: Callable[[], None] = lambda: None) -> None:
    if _write_identity(core, target):
        restarted()
    live = core._find_universal_by_uid(target.uid)
    sync = core._read_sync_retry(core.api, live.device)
    force = (target.phase is not None and live.unified.persistent_sync
             and live.unified.persistent_sync_phase_us == target.phase
             and (sync.requested_mode != 3 or sync.fault or sync.fallback))
    set_unified_persistent_sync(core.api, live.device, target.phase,
                               hop_anchor=target.anchor, clear_hop_plan=target.anchor is None,
                               force_restart=bool(force))
    # A pre-existing volatile ON with a durable OFF record needs no flash
    # write, but still has to be stopped during Reset.
    if target.phase is None:
        live = core._find_universal_by_uid(target.uid)
        sync = core._read_sync_retry(core.api, live.device)
        if sync.requested_mode or sync.effective_mode:
            disable_usb_sof_sync(core.api, live.device)


def _configuration(settings: RadioSettings) -> tuple:
    return (settings.raw_low, settings.raw_high, settings.active, settings.phase,
            settings.anchor, settings.board, settings.power)


def _serial(settings: RadioSettings) -> str:
    return f"{raw_to_watchman_id(settings.raw_low, settings.raw_high):010X}-CAT"


def _restarts(old: RadioSettings, new: RadioSettings) -> int:
    """How often the dongle has to restart to get from one to the other."""
    identity = (old.raw_low, old.raw_high, old.active) != (new.raw_low, new.raw_high, new.active)
    # A new ID also clears the stored hop anchor.
    record = (old.phase, None if identity else old.anchor) != (new.phase, new.anchor)
    return max(1, int(identity) + int(record))


def _verified(core, target: RadioSettings) -> bool:
    """One look at one CAT: is everything stored and is SYNC doing it?"""
    try:
        actual = _read(core, target.uid, timeout_seconds=0.2)
    except (OSError, RuntimeError, ValueError):
        return False
    return _configuration(actual) == _configuration(target) and _settled(target, actual.sync)


def _verify(core, targets: Sequence[RadioSettings],
            verified: Callable[[RadioSettings], None] = lambda _: None) -> None:
    # One common deadline, not N * 25 seconds; only selected receivers read.
    pending = list(targets)
    deadline = time.monotonic() + 25.0
    while pending:
        for target in tuple(pending):
            if _verified(core, target):
                pending.remove(target)
                verified(target)
        if pending:
            if time.monotonic() >= deadline:
                raise RuntimeError("Settings or SYNC not confirmed: "
                                   + ", ".join(row.serial for row in pending))
            time.sleep(0.25)


def run_selected(core, uids: Sequence[str], *, reset: bool,
                 progress: Callable[[str], None]) -> dict:
    requested = [uid.strip().upper() for uid in uids]
    uids = selected_uids(uids)
    count = len(uids)
    with core._operation_transaction("selected_radio_configuration"):
        progress(RadioProgress("Checking the selected CATs", stage="check", total=count))
        inspected = []
        for index, uid in enumerate(uids):
            serial = core._cached_universal(uid).device.serial
            progress(RadioProgress(f"Checking CAT {index + 1}/{count} · {serial}", stage="check",
                                   index=index, total=count))
            inspected.append(_read(core, uid))
        before = tuple(inspected)
        result = None
        if reset:
            targets = tuple(replace(row, raw_low=row.physical_low, raw_high=row.physical_high,
                                    active=False, phase=None, anchor=None) for row in before)
        else:
            # NativeBridge preloads the numerical DLLs before its stdin reader.
            # Standalone/core-only callers without that reader can initialise here.
            planner = prepare_radio_planner()

            if any(row.raw_high != row.physical_high for row in before):
                raise ValueError("Reset the CAT first: the upper half of its DeviceID differs from the hardware one")
            boards = [planner.Board(row.uid, row.physical_low, row.physical_high, row.raw_low,
                            row.phase, row.anchor,
                            row.domain if not row.domain.startswith("UNKNOWN:") else f"UNKNOWN:{row.uid}")
                      for row in before]
            def calculated(line: str) -> None:
                done = getattr(line, "done", None)
                progress(line if done is None else RadioProgress(
                    str(line), stage="plan", total=count, done=done, goal=getattr(line, "goal", None)))

            progress(RadioProgress("Calculating the plan", stage="plan", total=count, done=0.0))
            result = planner.plan(boards, fixed=(), free_phases=True, progress=calculated)
            by_uid = {row.uid: row for row in before}
            targets = tuple(replace(by_uid[choice["name"]], raw_low=choice["raw_low"],
                                    raw_high=choice["raw_high"], phase=choice["phase"],
                                    anchor=choice["anchor"],
                                    active=(choice["raw_low"], choice["raw_high"]) !=
                                    (by_uid[choice["name"]].physical_low, by_uid[choice["name"]].physical_high))
                            for choice in result["choices"])
        if tuple(row.uid for row in targets) != uids:
            raise ValueError("The plan does not match the selected CATs; nothing was written")
        # A CAT that already is what it should be is neither written nor waited for.
        pairs = [(old, new) for old, new in zip(before, targets, strict=True)
                 if _configuration(old) != _configuration(new) or not _settled(new, old.sync)]
        if pairs:
            # Search may take time and its result depends on the whole SELECTED
            # set: revalidate all of it before the first write. A reset depends
            # on nothing but the CAT itself. Changes/disappearance elsewhere
            # cannot invalidate either.
            # The calculation stays shown as finished while the CATs are read again.
            progress(RadioProgress("Checking again before writing", stage="check" if reset else "plan",
                                   total=count, done=None if reset else 1.0))
            for row in before if not reset else [old for old, _ in pairs]:
                actual = _read(core, row.uid)
                if _configuration(actual) != _configuration(row) or actual.domain != row.domain:
                    raise RuntimeError(f"{row.serial}: the settings changed during the calculation; nothing was written")
        writing = {new.uid for _, new in pairs}
        for uid in uids:
            if uid not in writing:
                progress(RadioProgress(core._cached_universal(uid).device.serial, stage="same",
                                       total=len(pairs), uid=uid))
        # Written in the order the user sees in the list.
        pairs.sort(key=lambda pair: requested.index(pair[1].uid))
        restarts = [_restarts(old, new) for old, new in pairs]
        work = _Work(progress, RESTART_SHARE * sum(restarts) + VERIFY_SHARE * len(pairs), len(pairs))
        touched: list[RadioSettings] = []
        unverified: list[RadioSettings] = []

        def verified(target: RadioSettings) -> None:
            unverified.remove(target)
            work.add(VERIFY_SHARE)
            # The text is the serial the CAT has now.
            work.say(_serial(target), "verified", len(pairs), target.uid,
                     step=VERIFY_SHARE if unverified else 0.0)

        def look_back() -> None:
            # SYNC of a CAT written earlier locks while the next one is written.
            for target in tuple(unverified):
                if _verified(core, target):
                    verified(target)

        try:
            for index, (old, target) in enumerate(pairs):
                text = f"{'Resetting' if reset else 'Writing'} {index + 1}/{len(pairs)} · {target.serial}"
                left = restarts[index]

                def restarted() -> None:
                    nonlocal left
                    if left > 1:
                        left -= 1
                        work.add(RESTART_SHARE)
                    look_back()
                    work.say(text, "write", index, target.uid, step=RESTART_SHARE)

                work.say(text, "write", index, target.uid, step=RESTART_SHARE)
                touched.append(old)
                _write(core, target, restarted)
                work.add(RESTART_SHARE * left)
                unverified.append(target)
                work.say(_serial(target), "written", index + 1, target.uid, step=VERIFY_SHARE)
                look_back()
            if unverified:
                work.say("Checking the saved settings" if reset else "Checking the written settings",
                         "verify", len(pairs), step=VERIFY_SHARE)
                _verify(core, tuple(unverified), verified)
        except Exception as error:
            back = _Work(progress, len(touched), len(touched))
            back.say("Restoring the previous settings", "restore", 0, step=1)
            failures = []
            for number, old in enumerate(reversed(touched), 1):
                try:
                    _write(core, old)
                    _verify(core, (old,))
                except Exception as rollback_error:
                    failures.append(f"{old.serial}: {rollback_error}")
                back.add(1)
                back.say("Restoring the previous settings", "restore", number, step=1)
            if failures:
                raise RuntimeError("The operation failed. Could not restore: "
                                   + "; ".join(failures)) from error
            raise RuntimeError(f"The operation failed; the previous settings were restored. {error}") from error
        changed_ids = sum((a.raw_low, a.raw_high) != (b.raw_low, b.raw_high)
                          for a, b in zip(before, targets, strict=True))
        if result is not None and core.audit is not None:
            core.audit.event("radio.plan.applied", result=result, selected_uids=uids)
        progress(RadioProgress("Done", stage="done", index=len(pairs), total=len(pairs), done=1.0))
        return {"count": len(targets), "written": len(pairs), "changed_ids": changed_ids, "reset": reset}
