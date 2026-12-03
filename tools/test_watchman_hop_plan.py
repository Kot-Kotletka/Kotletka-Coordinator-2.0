"""Offline tests. Does not instantiate WindowsBackend or touch USB."""
from __future__ import annotations

import itertools
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import watchman_hop_plan as planner
import watchman_manager_cli as manager
from test_watchman_manager_cli import device, unified_cat_report, hop_counters_report


def sample():
    return [
        {"serial": "A", "channels": [5, 16, 27, 38, 49, 60, 71], "phase": 0,
         "locked": True, "anchor_locked": True, "anchor": 0},
        {"serial": "B", "channels": [5, 16, 27, 38, 49, 60, 71], "phase": 0,
         "locked": True, "anchor_locked": True, "anchor": 0},
        {"serial": "C", "channels": [6, 17, 28, 39, 50, 61, 72], "phase": 750,
         "locked": True, "anchor_locked": True, "anchor": 0},
    ]


def test_planner_matches_exhaustive_relative_search():
    rows = sample()
    result = planner.plan_anchors(rows)
    expected = min(tuple(sum(planner.pair_cost(rows[i], rows[j], h[i], h[j])[k]
                             for i, j in itertools.combinations(range(3), 2)) for k in range(6))
                   for tail in itertools.product(range(7), repeat=2) for h in [(0,) + tail])
    assert result["planned"] == list(expected)
    assert result["planned"] < result["baseline"]
    assert result == planner.plan_anchors(list(reversed(rows)))
    assert rows == sample()


def test_pair_score_is_symmetric_and_rotation_invariant():
    a, b, c = sample()
    for left, right in ((a, b), (a, c), (c, a)):
        for i in range(7):
            for j in range(7):
                cost = planner.pair_cost(left, right, i, j)
                assert cost == planner.pair_cost(right, left, j, i)
                assert cost == planner.pair_cost(left, right, (i + 3) % 7, (j + 3) % 7)


def test_bad_or_unlocked_snapshot_is_rejected():
    for patch in ({"anchor": 7}, {"locked": False}, {"anchor_after": 3},
                  {"channels": [5] * 7}, {"phase": 500}, {"anchor_locked": False}):
        rows = sample()
        rows[0].update(patch)
        try:
            planner.plan_anchors(rows)
        except ValueError:
            pass
        else:
            raise AssertionError(patch)


def state():
    report = bytearray(unified_cat_report())
    report[40] = 1
    report[42:44] = (750).to_bytes(2, "little")
    return manager.parse_unified_control(device(), bytes(report))


def plan_state(code=0):
    report = bytearray(hop_counters_report())
    report[8], report[53] = 1, code
    return manager.parse_hop_counters(device(), bytes(report))


def capability(bits=3):
    report = bytearray(64)
    report[:3] = bytes((255, 0xa9, 60))
    report[3:7] = b"WMPW"
    report[15:19] = bytes((1, 3, 21, bits))
    return bytes(report)


def test_exact_wire_capability_readback_and_preserving_legacy_calls():
    for kwargs, before, after, encoded in (
            ({"hop_anchor": 2}, plan_state(), plan_state(10), 750 | (10 << 11)),
            ({"clear_hop_plan": True}, plan_state(10), plan_state(), 750 | (15 << 11))):
        api = SimpleNamespace(feature_transaction=mock.Mock(return_value=capability()),
                              enumerate_watchman=mock.Mock(side_effect=AssertionError("unexpected fleet read")))
        after_boot = replace(state(), boot_cookie=state().boot_cookie + 1)
        with mock.patch.object(manager, "read_unified_control", side_effect=(state(), state(), after_boot)), \
                mock.patch.object(manager, "read_hop_counters", side_effect=(before, after)), \
                mock.patch.object(manager, "read_manager_state", return_value=SimpleNamespace(physical_uid="1234")):
            got = manager.set_unified_persistent_sync(api, device(), 750, **kwargs)
        assert got == after_boot
        api.feature_transaction.assert_any_call(device(), 0xa9)
        api.feature_transaction.assert_any_call(device(), manager.CMD_UNIFIED,
                                               bytes((3, 1, encoded & 255, encoded >> 8)), read_response=False)
    # A regular existing GUI call leaves the explicit plan intact, no write.
    api.feature_transaction.reset_mock()
    with mock.patch.object(manager, "read_unified_control", return_value=state()), \
            mock.patch.object(manager, "read_hop_counters") as hops:
        assert manager.set_unified_persistent_sync(api, device(), 750) == state()
        hops.assert_not_called()
    api.feature_transaction.assert_not_called()


def test_old_firmware_and_dog_rejected_before_setting():
    for current, caps, reported in ((state(), 1, True), (replace(state(), role=1), 3, True), (state(), 3, False)):
        api = SimpleNamespace(feature_transaction=mock.Mock(return_value=capability(caps)))
        with mock.patch.object(manager, "read_unified_control", return_value=current), \
                mock.patch.object(manager, "read_hop_counters", return_value=replace(plan_state(), hop_plan_reported=reported)):
            try:
                manager.set_unified_persistent_sync(api, device(), 750, hop_anchor=3)
            except (RuntimeError, ValueError):
                pass
            else:
                raise AssertionError("unsafe host command accepted")
        assert all(c.args[1] == 0xa9 for c in api.feature_transaction.call_args_list)


def test_old_report_padding_is_not_a_hop_plan():
    report = bytearray(hop_counters_report())
    report[53:] = bytes((0xa5,)) * 11
    parsed = manager.parse_hop_counters(device(), bytes(report))
    assert parsed.hop_plan_code == 0 and not parsed.hop_plan_reported


def test_extended_report_survives_stock_63_byte_transfer_and_checks_length():
    report = bytearray(hop_counters_report())
    report[8], report[53] = 1, 0x1a
    parsed = manager.parse_hop_counters(device(), bytes(report[:63]))
    assert (parsed.hop_plan_code, parsed.hop_plan_corrections, parsed.hop_plan_reported) == (10, 1, True)
    short = bytearray(report)
    short[2] = 50
    for broken in (bytes(report[:53]), bytes(short)):
        try:
            manager.parse_hop_counters(device(), broken)
        except ValueError:
            pass
        else:
            raise AssertionError("truncated plan extension accepted")


def test_selection_default_is_dry_run_and_allow_guard_is_first():
    info = SimpleNamespace(role="CAT", capabilities=3)
    tool = SimpleNamespace(require_allowed=mock.Mock(), find_application=mock.Mock(return_value=("usb", info)), execute=False,
                           application_timeout=12, wait=mock.Mock(side_effect=lambda _what, probe, _timeout: probe()))
    backend = SimpleNamespace(api="fake", manager_hid=mock.Mock(return_value=device()))
    with mock.patch.object(manager, "read_unified_control", return_value=state()), \
            mock.patch.object(manager, "set_unified_persistent_sync") as write:
        result = planner.set_selected(tool, backend, "SERIAL", anchor=2, clear=False)
        assert result["dry_run"]
        write.assert_not_called()
        tool.require_allowed.assert_called_once_with("SERIAL")
        tool.require_allowed.side_effect = RuntimeError("not allowed")
        tool.find_application.reset_mock()
        try:
            planner.set_selected(tool, backend, "PROTECTED", anchor=2, clear=False)
        except RuntimeError:
            pass
        tool.find_application.assert_not_called()


def test_selection_waits_for_enumerated_readback_and_saves_actual_code():
    for reported_code in (10, 0):
        info = SimpleNamespace(role="CAT", capabilities=3, hop_plan_code=reported_code)
        tool = SimpleNamespace(
            require_allowed=mock.Mock(), execute=True, application_timeout=12,
            find_application=mock.Mock(return_value=("usb", info)),
            wait=mock.Mock(side_effect=lambda _what, probe, _timeout: probe()),
            remember=mock.Mock(), state=SimpleNamespace(save=mock.Mock()),
        )
        backend = SimpleNamespace(api="fake", manager_hid=mock.Mock(return_value=device()))
        with mock.patch.object(manager, "read_unified_control", return_value=state()), \
                mock.patch.object(manager, "set_unified_persistent_sync", return_value=state()):
            if reported_code == 10:
                result = planner.set_selected(tool, backend, "SERIAL", anchor=2, clear=False)
                assert result["stored_code"] == 10
                tool.remember.assert_called_once_with("SERIAL", "usb", info)
                tool.state.save.assert_called_once()
            else:
                try:
                    planner.set_selected(tool, backend, "SERIAL", anchor=2, clear=False)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("changed post-enumeration readback accepted")
                tool.state.save.assert_not_called()
        assert tool.wait.call_count == 2


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
    print(f"PASS: {len(tests)} CAT hop-plan host tests")


if __name__ == "__main__":
    main()
