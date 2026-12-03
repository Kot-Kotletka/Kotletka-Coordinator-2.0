#!/usr/bin/env python3
"""Offline optimizer tests; no USB access is performed."""

from __future__ import annotations

import random
from types import SimpleNamespace
from unittest.mock import patch

from watchman_channels import channels_from_watchman_id, raw_to_watchman_id
from watchman_coordinator import (
    SCOPE_MANAGED_ONLY,
    SCOPE_WITH_FIXED,
    FixedRadio,
    ManagedRadio,
    _PLAN_CACHE,
    _ReplacementEvaluator,
    _channel_mask,
    _pair_metrics,
    _pair_metrics_cached,
    _phase_overlap_weight_us,
    _plan_score,
    _retry_robust_non_regression,
    _incremental_key,
    _incremental_keys,
    _score_details,
    _sync_score_details,
    discover_radios,
    multi_role_usb_sof_layout,
    optimize,
    optimize_scope,
    usb_sof_role_phases,
)
from watchman_manager_cli import HidDevice, ManagerState


def clear_optimizer_caches() -> None:
    _PLAN_CACHE.clear()
    _pair_metrics_cached.cache_clear()
    _channel_mask.cache_clear()


def test_release_phase_grid_rejects_more_than_two_roles() -> None:
    assert usb_sof_role_phases(1) == (0,)
    assert usb_sof_role_phases(2) == (750, 0)
    for role_count in (0, 3, 15):
        try:
            usb_sof_role_phases(role_count)
        except ValueError as error:
            assert "must be 1 or 2" in str(error)
        else:
            raise AssertionError(f"unsupported role count {role_count} was accepted")


def fake_radio(index: int, low: int, high: int) -> ManagedRadio:
    watchman_id = raw_to_watchman_id(low, high)
    device = HidDevice(
        index=index,
        path=f"fake-{index}",
        serial=f"{watchman_id:010X}-DYX",
        product="Kotletka Dongle",
        version=1,
        usage_page=0xFF00,
        usage=1,
        input_report_bytes=64,
        output_report_bytes=64,
        feature_report_bytes=64,
    )
    state = ManagerState(
        device_index=index,
        physical_low=low,
        physical_high=high,
        effective_low=low,
        effective_high=high,
        derived_id=watchman_id,
        watchman_id=f"{watchman_id:010X}",
        protocol="4.0",
        config_active=False,
        txpower_dbm=8,
        fem_rxen_pin=22,
        fem_txen_pin=24,
        flags=0x7E,
        flash_state=0,
        flash_error=0,
        volatile_mode=True,
        reset_on_set=True,
    )
    from watchman_channels import identity_candidates

    return ManagedRadio(device=device, state=state, candidates=identity_candidates(low, high))


def main() -> None:
    # Opposite 0/750-us roles reduce initial-uplink overlap, but real tracker
    # retries still occupy the second half of the scheduler interval.  The
    # optimizer must therefore retain a non-zero RF conflict floor.
    assert _phase_overlap_weight_us(0, 0) == 750
    assert _phase_overlap_weight_us(0, 750) > 0

    # The same two channel sets can have very different temporal peaks solely
    # because of hopping order.  The order-aware score must distinguish them
    # while the static set score remains identical.
    sequence_a = (2, 12, 22, 32, 42, 52, 62)
    aligned_b = (3, 13, 23, 33, 43, 53, 63)
    spread_b = (3, 23, 43, 63, 13, 33, 53)
    aligned_metrics = _pair_metrics(sequence_a, aligned_b)
    spread_metrics = _pair_metrics(sequence_a, spread_b)
    assert (
        aligned_metrics.temporal_peak_distance_1_slots
        > spread_metrics.temporal_peak_distance_1_slots
    )
    aligned_score = _score_details((sequence_a, aligned_b), 0)
    spread_score = _score_details((sequence_a, spread_b), 0)
    assert aligned_score.adjacent_interference == spread_score.adjacent_interference
    assert (
        aligned_score.temporal_peak_adjacent_interference
        > spread_score.temporal_peak_adjacent_interference
    )
    assert (
        aligned_score.maximum_pair_temporal_distance_1_slots
        > spread_score.maximum_pair_temporal_distance_1_slots
    )

    # This is the exact live pattern that motivated the audit: the static sets
    # are unique, but relative shift +1 lines up both 36/35 and 26/25.  The
    # temporal metric must expose two simultaneous distance-1 collisions.
    live_bad = (36, 57, 69, 6, 26, 15, 47)
    live_neighbor = (2, 35, 63, 54, 20, 25, 78)
    live_metrics = _pair_metrics(live_bad, live_neighbor)
    assert live_metrics.temporal_peak_exact_slots == 0
    assert live_metrics.temporal_peak_distance_1_slots == 2

    # Batched occupancy scoring is an exact acceleration, not a changed
    # heuristic.  Compare every candidate against the scalar reference over
    # deterministic random occupancy vectors.
    equivalence_radio = fake_radio(90, 0x12345678, 0xABCDEF01)
    equivalence_rng = random.Random(0xC001D00D)
    for _ in range(12):
        occupancy = [0] * 81
        for channel in range(2, 81):
            occupancy[channel] = equivalence_rng.randrange(5)
        batched = _incremental_keys(
            equivalence_radio.candidates,
            occupancy,
            equivalence_radio.state.effective_low,
            equivalence_radio.state.effective_high,
        )
        scalar = [
            _incremental_key(
                candidate,
                occupancy,
                equivalence_radio.state.effective_low,
                equivalence_radio.state.effective_high,
            )
            for candidate in equivalence_radio.candidates
        ]
        assert batched == scalar

    # Delta replacement scoring must remain field-for-field identical to a
    # complete static + temporal + SYNC recomputation.
    equivalence_radios = [
        fake_radio(
            100 + index,
            0x20304050 + index * 0x01011111,
            0xBCD00000 + index * 0x101,
        )
        for index in range(7)
    ]
    replacement_managed = [
        radio.candidates[equivalence_rng.randrange(560)].channels
        for radio in equivalence_radios[:5]
    ]
    replacement_fixed = [
        radio.candidates[equivalence_rng.randrange(560)].channels
        for radio in equivalence_radios[5:]
    ]
    replacement_roles = (0, 1, 0, 1, 0)
    replacement_phases = usb_sof_role_phases(2)
    for target in range(len(replacement_managed)):
        evaluator = _ReplacementEvaluator(
            replacement_managed,
            replacement_fixed,
            replacement_roles,
            replacement_phases,
            target,
        )
        for _ in range(8):
            replacement = equivalence_radios[target].candidates[
                equivalence_rng.randrange(560)
            ].channels
            changed_count = equivalence_rng.randrange(6)
            delta_details, delta_sync = evaluator.evaluate(
                replacement,
                changed_count,
            )
            complete_managed = replacement_managed.copy()
            complete_managed[target] = replacement
            assert delta_details == _score_details(
                [*replacement_fixed, *complete_managed],
                changed_count,
            )
            assert delta_sync == _sync_score_details(
                complete_managed,
                replacement_roles,
                replacement_phases,
                replacement_fixed,
            )

    radios = [
        fake_radio(index, 0x10203040 + index * 0x01011111, 0xABC00000 + index * 0x101)
        for index in range(8)
    ]
    # A universal RX-only shadow is still a concrete HID receiver.  Discovery
    # must retain the device handle so Coordinator 2 can refresh and address
    # that selected row without failing ManagedRadio construction.
    shadow_api = SimpleNamespace(
        enumerate_watchman=lambda: [radios[0].device],
    )
    shadow_control = SimpleNamespace(role=1)
    with (
        patch(
            "watchman_coordinator._read_manager_state_retry",
            return_value=radios[0].state,
        ),
        patch(
            "watchman_coordinator._read_unified_control_optional",
            return_value=shadow_control,
        ),
    ):
        discovered_shadows, discovered_fixed, shadow_warnings = discover_radios(
            shadow_api,
        )
    assert len(discovered_shadows) == 1
    assert discovered_shadows[0].device is radios[0].device
    assert discovered_shadows[0].rx_only_shadow is True
    assert discovered_fixed == []
    assert shadow_warnings == []

    # Starting only part of an already synchronized timing domain creates a
    # second epoch even though every local PLL can still report LOCKED.  The

    # ABI-1.7 uses only the two stock-proven scheduler roles.  The weighted
    # max-cut must split the strongest channel conflicts and stay stable when
    # Windows enumerates the same radios in a different order.
    sync_radios = radios[:4]
    sync_radios[0].state.radio_channels = (2, 12, 22, 32, 42, 52, 62)
    sync_radios[1].state.radio_channels = (2, 12, 22, 32, 42, 52, 62)
    sync_radios[2].state.radio_channels = (8, 18, 28, 38, 48, 58, 68)
    sync_radios[3].state.radio_channels = (8, 18, 28, 38, 48, 58, 68)

    role_layout = multi_role_usb_sof_layout(sync_radios, role_count=2)
    reversed_layout = multi_role_usb_sof_layout(
        list(reversed(sync_radios)), role_count=2
    )
    roles = {item.radio.physical_uid: item.role for item in role_layout}
    assert roles == {
        item.radio.physical_uid: item.role for item in reversed_layout
    }
    assert roles[sync_radios[0].physical_uid] != roles[sync_radios[1].physical_uid]
    assert roles[sync_radios[2].physical_uid] != roles[sync_radios[3].physical_uid]
    assert {item.phase_us for item in role_layout} <= {0, 750}

    # The automatic cut prioritizes the worst remaining pair before aggregate
    # interference; one very bad pair must not be hidden by a lower total.
    measured_sequences = (
        (41, 19, 53, 71, 32, 8, 61),
        (4, 67, 74, 30, 45, 21, 52),
        (2, 35, 63, 54, 20, 25, 78),
        (50, 23, 59, 37, 9, 28, 76),
        (36, 57, 69, 6, 26, 15, 47),
        (39, 65, 17, 12, 56, 34, 73),
    )
    tie_break_radios = radios[:6]
    for radio, sequence in zip(tie_break_radios, measured_sequences):
        radio.state.radio_channels = sequence
    tie_break_layout = multi_role_usb_sof_layout(tie_break_radios, role_count=2)
    tie_break_roles = {
        item.radio.device.index: item.role
        for item in tie_break_layout
    }
    assert tie_break_roles == {0: 0, 1: 1, 2: 1, 3: 1, 4: 0, 5: 0}
    previous_roles = (0, 0, 1, 1, 0, 1)
    improved_roles = tuple(tie_break_roles[index] for index in range(6))
    assert (
        _sync_score_details(measured_sequences, improved_roles, usb_sof_role_phases(2))
        .maximum_pair_phase_weighted_conflict
        < _sync_score_details(measured_sequences, previous_roles, usb_sof_role_phases(2))
        .maximum_pair_phase_weighted_conflict
    )

    clear_optimizer_caches()
    first = optimize(radios, [], restarts=24)
    clear_optimizer_caches()
    second = optimize(list(reversed(radios)), [], restarts=24)
    assert first.assignments == second.assignments
    cached_second = optimize(radios, [], restarts=24)
    assert cached_second is second
    assert first.optimized.exact_pairs == 0
    assert _retry_robust_non_regression(first.optimized, first.baseline)
    assert (
        first.optimized.exact_pairs,
        first.optimized.adjacent_interference,
    ) <= (
        first.baseline.exact_pairs,
        first.baseline.adjacent_interference,
    )
    for assignment in first.assignments:
        assert channels_from_watchman_id(assignment.planned_watchman_id) == assignment.channels

    # Reopening the coordinator on an already optimized installation must not
    # run the exponential exact-cover solver merely to rediscover the installed
    # collision-free layout.  The lower-bound histogram is itself the proof.
    installed_radios = []
    assignment_by_uid = {
        assignment.physical_uid: assignment for assignment in first.assignments
    }
    for index, radio in enumerate(radios):
        assignment = assignment_by_uid[radio.physical_uid]
        installed = fake_radio(
            index,
            radio.state.physical_low,
            radio.state.physical_high,
        )
        installed.state.effective_low = assignment.raw_low
        installed.state.effective_high = assignment.raw_high
        installed.state.derived_id = raw_to_watchman_id(
            assignment.raw_low, assignment.raw_high,
        )
        installed.state.watchman_id = f"{installed.state.derived_id:010X}"
        installed_radios.append(installed)
    clear_optimizer_caches()
    with patch(
        "watchman_coordinator._collision_free_selection",
        side_effect=AssertionError("exact-cover solver should be skipped"),
    ):
        repeated = optimize(installed_radios, [], restarts=24)
    assert repeated.optimized.exact_pairs == repeated.exact_lower_bound == 0

    # Regression from the six-dongle live layout: a 64-restart coordinate
    # refinement used to replace the current phase-aware score with a worse
    # result (maximum per-radio conflict 51_000 -> 54_000).  No optimizer run
    # may return a layout that is lexicographically worse than the installed
    # DeviceID/role baseline under the same objective.
    live_specs = (
        (0xD754103B, 0x0D7B09BD, 0xD7544AF9),
        (0x1860A9F9, 0x7571B748, 0x186053A8),
        (0x3C156A67, 0x9789A861, 0x3C154999),
        (0x60F01DD1, 0x9E60D5E7, 0x60F0C99A),
        (0x1C47E3AC, 0xBA866C9D, 0x1C479666),
        (0xA71E718D, 0xC751BF4A, 0xA71EFDB7),
    )
    live_radios = []
    for index, (physical_low, physical_high, effective_low) in enumerate(live_specs):
        radio = fake_radio(index, physical_low, physical_high)
        radio.state.effective_low = effective_low
        radio.state.effective_high = physical_high
        radio.state.derived_id = raw_to_watchman_id(effective_low, physical_high)
        radio.state.watchman_id = f"{radio.state.derived_id:010X}"
        live_radios.append(radio)
    guarded_plan = optimize(
        live_radios,
        [],
        sync_role_count=2,
        restarts=64,
    )
    assert _plan_score(
        guarded_plan.optimized,
        guarded_plan.optimized_sync,
    ) <= _plan_score(
        guarded_plan.baseline,
        guarded_plan.baseline_sync,
    )

    fixed_a_id = 0x123456789A
    fixed_b_id = 0x0FEDCBA987
    fixed_a = [
        FixedRadio(
            serial=f"{fixed_a_id:010X}-1YX",
            product="Stock Watchman",
            watchman_id=fixed_a_id,
            channels=channels_from_watchman_id(fixed_a_id),
        )
    ]
    fixed_b = [
        FixedRadio(
            serial=f"{fixed_b_id:010X}-2YX",
            product="Stock Watchman",
            watchman_id=fixed_b_id,
            channels=channels_from_watchman_id(fixed_b_id),
        )
    ]
    batch_a = optimize_scope(
        radios[:3], fixed_a, scope=SCOPE_MANAGED_ONLY, restarts=8
    )
    batch_b = optimize_scope(
        radios[:3], fixed_b, scope=SCOPE_MANAGED_ONLY, restarts=8
    )
    assert batch_a.assignments == batch_b.assignments
    assert batch_a.seed == batch_b.seed
    assert batch_a.fixed_radios == ()

    complete = optimize_scope(
        radios[:3], fixed_a, scope=SCOPE_WITH_FIXED, restarts=8
    )
    assert complete.fixed_radios == tuple(fixed_a)
    assert complete.seed != batch_a.seed


    saturated = [
        fake_radio(index, 0x10203040 + index * 0x01011111, 0xABC00000 + index * 0x101)
        for index in range(11)
    ]
    eleven = optimize(saturated, [], restarts=8, max_sweeps=12)
    used = [channel for assignment in eleven.assignments for channel in assignment.channels]
    assert eleven.exact_lower_bound == 0
    assert eleven.exact_optimal
    assert eleven.optimized.exact_pairs == 0
    assert len(used) == 77
    assert len(set(used)) == 77

    # Counts above the 11-link/77-slot saturation point remain supported.  A
    # collision is then mathematically unavoidable; the coordinator must
    # expose the proof-valid lower bound and still return one assignment per
    # radio rather than assuming a fixed device count.
    overloaded = [
        fake_radio(index, 0x10203040 + index * 0x01011111, 0xABC00000 + index * 0x101)
        for index in range(12)
    ]
    twelve = optimize(overloaded, [], restarts=4, max_sweeps=8)
    assert len(twelve.assignments) == 12
    assert twelve.exact_lower_bound == 7
    assert twelve.optimized.exact_pairs == twelve.exact_lower_bound
    assert twelve.exact_optimal

    # The exact seed is one generic occupancy-layer construction, not a
    # special 11/12-device branch.  It reaches the proof-valid lower bound for
    # small, saturated and larger arbitrary groups alike.
    for radio_count in (2, 7, 11, 12, 20):
        scalable = [
            fake_radio(
                index,
                0x30405060 + index * 0x01011111,
                0xCDE00000 + index * 0x101,
            )
            for index in range(radio_count)
        ]
        clear_optimizer_caches()
        scalable_plan = optimize(
            scalable,
            [],
            sync_role_count=1,
            restarts=1,
            max_sweeps=1,
        )
        assert len(scalable_plan.assignments) == radio_count
        assert scalable_plan.exact_optimal
        assert (
            scalable_plan.optimized.exact_pairs
            == scalable_plan.exact_lower_bound
        )
    print(
        "PASS: deterministic optimizer; "
        "hopping-order temporal peak scoring; "
        "with-fixed and managed-only scopes; "
        f"exact {first.baseline.exact_pairs}->{first.optimized.exact_pairs}; "
        f"adjacent {first.baseline.adjacent_interference}->{first.optimized.adjacent_interference}; "
        "11 radios use all 77 generator-reachable channels with proven zero exact collisions; "
        "2..20 radios share one exact layered solver; 12 radios prove 7 exact pairs"
    )


if __name__ == "__main__":
    main()
