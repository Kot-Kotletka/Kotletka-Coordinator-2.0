#!/usr/bin/env python3
"""Experimental CAT hop plans. Offline planning; explicit one-device writes.

No Wi-Fi/noise fitting, DeviceID, TX power, role or pairing changes. Firmware
does not promise a seamless hop slip: use a single hardware canary first.
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path


def validate_snapshot(rows: list[dict]) -> list[dict]:
    if not 1 <= len(rows) <= 8:
        raise ValueError("this exact experimental planner supports 1..8 CATs")
    seen = set()
    for row in rows:
        serial = row.get("serial")
        channels = row.get("channels", [])
        anchor = row.get("anchor")
        if not isinstance(serial, str) or not serial or serial in seen:
            raise ValueError("snapshot needs unique receiver identities")
        seen.add(serial)
        if (len(channels) != 7 or len(set(channels)) != 7
                or any(type(c) is not int or not 2 <= c <= 80 for c in channels)):
            raise ValueError("snapshot needs seven distinct valid frequencies per CAT")
        if (row.get("phase") not in (0, 750) or not row.get("locked")
                or not row.get("anchor_locked") or type(anchor) is not int
                or not 0 <= anchor < 7 or row.get("anchor_after", anchor) != anchor):
            raise ValueError("snapshot must have stable, locked 0/750 hop anchors")
    return sorted(rows, key=lambda r: r["serial"])


def pair_cost(a: dict, b: dict, ha: int, hb: int) -> tuple[int, ...]:
    """Frequency-overlap proxy, not a measured RF probability or airtime model."""
    score = [0] * 6
    same = a["phase"] == b["phase"]
    offsets = (0,) if same else ((0, -1) if a["phase"] == 0 else (0, 1))
    base = 0 if same else 3
    for tick in range(7):
        fa = a["channels"][(ha + tick) % 7]
        for offset in offsets:
            distance = abs(fa - b["channels"][(hb + tick + offset) % 7])
            if distance <= 2:
                score[base + distance] += 1
    return tuple(score)


def plan_anchors(rows: list[dict]) -> dict:
    rows = validate_snapshot(rows)
    current = tuple(r["anchor"] for r in rows)
    pairs = list(itertools.combinations(range(len(rows)), 2))
    costs = {(i, j): [[pair_cost(rows[i], rows[j], a, b) for b in range(7)] for a in range(7)]
             for i, j in pairs}

    def score(anchors):
        return tuple(sum(costs[i, j][anchors[i]][anchors[j]][k] for i, j in pairs) for k in range(6))

    baseline = score(current)
    best, best_anchors = baseline + (0,), current
    visited = 0

    def visit(prefix, subtotal):
        nonlocal best, best_anchors, visited
        if subtotal > best[:6]:
            return  # All remaining pair costs are nonnegative.
        i = len(prefix)
        if i == len(rows):
            visited += 1
            candidate = subtotal + (sum(a != b for a, b in zip(prefix, current)),)
            if candidate < best:
                best, best_anchors = candidate, tuple(prefix)
            return
        # A common cyclic rotation cannot change any pair cost. Anchor the
        # first CAT to its observed value; enumerate every relative assignment.
        choices = (current[0],) if i == 0 else (current[i], *(h for h in range(7) if h != current[i]))
        for h in choices:
            added = tuple(sum(costs[j, i][prefix[j]][h][k] for j in range(i)) for k in range(6))
            visit(prefix + [h], tuple(a + b for a, b in zip(subtotal, added)))

    visit([], (0,) * 6)
    return {"schema": "cat-hop-plan-1", "experimental": True,
            "objective": ["same_phase_exact", "same_phase_1MHz", "same_phase_2MHz",
                          "cross_phase_exact", "cross_phase_1MHz", "cross_phase_2MHz"],
            "baseline": list(baseline), "planned": list(best[:6]),
            "improvement_predicted": best[:6] < baseline, "leaves_checked": visited,
            "notice": "RF-overlap proxy only; no device is changed by planning; hardware A/B required",
            "receivers": [{"serial": r["serial"], "usb": r.get("usb"), "channels": r["channels"],
                           "phase": r["phase"], "previous_anchor": r["anchor"], "anchor": h}
                          for r, h in zip(rows, best_anchors)]}


def set_selected(tool, backend, serial: str, *, anchor: int | None, clear: bool):
    """Uses fleet identity/protection before sending any custom command."""
    from watchman_manager_cli import read_unified_control, set_unified_persistent_sync

    if (anchor is None) == (not clear) or (anchor is not None and (type(anchor) is not int or not 0 <= anchor < 7)):
        raise ValueError("choose exactly one anchor 0..6 or --clear")
    serial = serial.upper()
    tool.require_allowed(serial)
    # A consecutive invocation can start while Windows is still rebuilding
    # the composite device after a reset. Absence in one PnP snapshot is not
    # a missing dongle; use the same bounded readiness path as DFU operations.
    found = tool.wait(
        f"{serial} selected application readiness",
        lambda: tool.find_application(serial), tool.application_timeout,
    )
    device, info = found
    if info.role != "CAT" or not info.capabilities & 2:
        raise RuntimeError("selected receiver must be CAT with hop-plan capability")
    hid = backend.manager_hid(device)
    state = read_unified_control(backend.api, hid)
    if state.config_quarantined or state.flash_state or state.flash_error:
        raise RuntimeError("receiver configuration is not healthy/idle")
    phase = state.persistent_sync_phase_us if state.persistent_sync else None
    if anchor is not None and phase is None:
        raise RuntimeError("enable the existing 0/750 AUTO configuration before assigning an anchor")
    if not tool.execute:
        return {"serial": serial, "dry_run": True, "anchor": anchor, "clear": clear,
                "phase_preserved": phase, "warning": "applying resets this CAT and may interrupt its tracker"}
    result = set_unified_persistent_sync(backend.api, hid, phase, hop_anchor=anchor, clear_hop_plan=clear)
    # Reacquire the composite USB device and its physical identity before
    # updating the fleet record; never derive saved settings from the request.
    ready_device, ready_info = tool.wait(
        f"{serial} to finish application enumeration",
        lambda: tool.find_application(serial), tool.application_timeout,
    )
    expected = 0 if clear else 8 | anchor
    if ready_info.hop_plan_code != expected:
        raise RuntimeError("hop-plan readback changed after USB enumeration")
    tool.remember(serial, ready_device, ready_info)
    tool.state.save()
    return {"serial": serial, "dry_run": False, "stored_code": ready_info.hop_plan_code,
            "phase_preserved": result.persistent_sync_phase_us,
            "notice": "record verified, NOT proof of tracker reacquisition or applied anchor"}


def main(argv=None):
    # The packaged Coordinator backend imports plan_anchors from this module
    # and its release gate forbids argparse, so the CLI parser stays local.
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="offline only: derive anchors from a saved hop snapshot")
    plan.add_argument("--snapshot", type=Path, required=True)
    plan.add_argument("--output", type=Path)
    write = sub.add_parser("set", help="one explicitly allowed CAT; dry-run by default")
    write.add_argument("--serial", required=True)
    write.add_argument("--allow", nargs="+", required=True)
    choice = write.add_mutually_exclusive_group(required=True)
    choice.add_argument("--anchor", type=int, choices=range(7))
    choice.add_argument("--clear", action="store_true")
    write.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "plan":
        rows = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
        result = plan_anchors(rows)
        if args.output:
            args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    else:
        from watchman_fleet_flash import DEFAULT_STATE, FleetState, FleetTool, WindowsBackend
        backend = WindowsBackend()
        tool = FleetTool(backend, FleetState.load(DEFAULT_STATE), allow=args.allow, execute=args.execute)
        result = set_selected(tool, backend, args.serial, anchor=args.anchor, clear=args.clear)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
