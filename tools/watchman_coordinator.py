#!/usr/bin/env python3
"""Discover, optimize, and configure Watchman Manager dongles on Windows.

The coordinator identifies compatible dongles through the private 0xA2 feature
report, keeps their immutable physical FICR UID as the stable key, computes the
exact seven-channel plan for all 560 conservative identities per dongle, and
can apply the selected raw DEVICEADDR values through manager protocol v4/v6.

No profile file is required.  The same set of physical UIDs produces the same
plan, independently of USB hub, port, or Windows HID enumeration order.
"""

from __future__ import annotations

import functools
import hashlib
import heapq
import itertools
import random
import re
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterable, Sequence

from watchman_channels import (  # noqa: E402
    CHANNEL_BUCKET_WIDTH,
    CHANNEL_COUNT,
    CHANNEL_MAX,
    CHANNEL_MIN,
    GENERATED_CHANNEL_MAX,
    IdentityCandidate,
    channels_from_watchman_id,
    format_watchman_id,
    identity_candidates,
    lookup_index,
    radio_id_from_watchman_id,
)
from watchman_manager_cli import (  # noqa: E402
    CMD_RESET_RAW_ID,
    CMD_SET_RAW_ID,
    HidDevice,
    ManagerState,
    UnifiedControlState,
    UNIFIED_ROLE_PRIMARY,
    WindowsHid,
    read_manager_state,
    read_unified_control,
    wait_for_manager_reenumeration,
)


SERIAL_ID_RE = re.compile(r"^([0-9A-Fa-f]{10})-")
LEAKAGE_WEIGHTS = {1: 64, 2: 16, 3: 4, 4: 1}
SCOPE_WITH_FIXED = "with-fixed"
SCOPE_MANAGED_ONLY = "managed-only"
OPTIMIZATION_SCOPES = (SCOPE_WITH_FIXED, SCOPE_MANAGED_ONLY)
USB_SOF_ROLE_PHASE_US = (750, 0)
USB_SOF_CYCLE_US = 1500
USB_SOF_HALF_CYCLE_US = USB_SOF_CYCLE_US // 2
# A 750-us role separation removes the overlap between the first nominal
# uplinks, but the real captures also contain retries near 880 and 1333 us.
# Those retries can overlap the opposite role, so 0/750 must never be scored
# as perfect RF isolation.  This floor is deliberately conservative: it is a
# ranking weight, not a claim that a retry occupies exactly 250 us.
USB_SOF_RETRY_OVERLAP_FLOOR_US = 250
SYNC_CONFLICT_WEIGHTS = {0: 4096, 1: 256, 2: 32, 3: 4}
_LEAKAGE_WEIGHT_TABLE = tuple(LEAKAGE_WEIGHTS.get(distance, 0) for distance in range(81))
_SYNC_CONFLICT_WEIGHT_TABLE = tuple(
    SYNC_CONFLICT_WEIGHTS.get(distance, 0) for distance in range(81)
)
_PAIR_METRIC_CACHE_SIZE = 131_072
_PLAN_CACHE_SIZE = 8

@dataclass(frozen=True)
class FixedRadio:
    serial: str
    product: str
    watchman_id: int
    channels: tuple[int, ...]


@dataclass(frozen=True)
class ManagedRadio:
    device: HidDevice
    state: ManagerState
    candidates: tuple[IdentityCandidate, ...]
    rx_only_shadow: bool = False
    unified: UnifiedControlState | None = None

    @property
    def physical_uid(self) -> str:
        return self.state.physical_uid


@dataclass(frozen=True)
class UsbSyncAssignment:
    radio: ManagedRadio
    role: int
    phase_us: int
    conflict_weight_same_role: int
    conflict_weight_phase_aware: int = 0


@dataclass(frozen=True)
class SyncScoreDetails:
    role_count: int
    phases_us: tuple[int, ...]
    maximum_pair_phase_weighted_conflict: int
    maximum_radio_phase_weighted_conflict: int
    phase_weighted_conflict: int
    maximum_pair_phase_weighted_aggregate: int
    maximum_radio_phase_weighted_aggregate: int
    phase_weighted_aggregate: int


@dataclass(frozen=True, slots=True)
class PairMetrics:
    """Exact reusable RF metrics for one unordered pair of hop sequences."""

    exact_pairs: int
    distance_1_pairs: int
    distance_2_pairs: int
    distance_3_pairs: int
    distance_4_pairs: int
    adjacent_interference: int
    temporal_peak_exact_slots: int
    temporal_peak_distance_1_slots: int
    temporal_peak_adjacent_interference: int
    sync_worst: int
    sync_aggregate: int


@dataclass(frozen=True, order=True)
class PlanScore:
    exact_pairs: int
    temporal_peak_exact_slots: int
    maximum_pair_temporal_distance_1_slots: int
    maximum_radio_temporal_distance_1_slots: int
    temporal_peak_distance_1_slots: int
    maximum_pair_distance_1_pairs: int
    maximum_radio_distance_1_pairs: int
    distance_1_pairs: int
    maximum_pair_temporal_adjacent_interference: int
    maximum_radio_temporal_adjacent_interference: int
    temporal_peak_adjacent_interference: int
    maximum_pair_adjacent_interference: int
    maximum_radio_adjacent_interference: int
    adjacent_interference: int
    maximum_pair_phase_weighted_conflict: int
    maximum_radio_phase_weighted_conflict: int
    phase_weighted_conflict: int
    maximum_pair_phase_weighted_aggregate: int
    maximum_radio_phase_weighted_aggregate: int
    phase_weighted_aggregate: int
    changed_count: int


@dataclass(frozen=True)
class ScoreDetails:
    exact_pairs: int
    distance_1_pairs: int
    distance_2_pairs: int
    distance_3_pairs: int
    distance_4_pairs: int
    adjacent_interference: int
    maximum_pair_distance_1_pairs: int
    maximum_radio_distance_1_pairs: int
    maximum_pair_adjacent_interference: int
    maximum_radio_adjacent_interference: int
    temporal_peak_exact_slots: int
    temporal_peak_distance_1_slots: int
    maximum_pair_temporal_distance_1_slots: int
    maximum_radio_temporal_distance_1_slots: int
    temporal_peak_adjacent_interference: int
    maximum_pair_temporal_adjacent_interference: int
    maximum_radio_temporal_adjacent_interference: int
    changed_count: int
    occupied_channels: int
    maximum_channel_occupancy: int


@dataclass(frozen=True)
class Assignment:
    physical_uid: str
    original_serial: str
    current_watchman_id: str
    planned_watchman_id: str
    raw_low: int
    raw_high: int
    table_index: int
    channels: tuple[int, ...]
    sync_role: int
    sync_phase_us: int
    changes_identity: bool


@dataclass(frozen=True)
class OptimizationPlan:
    baseline: ScoreDetails
    optimized: ScoreDetails
    exact_lower_bound: int
    exact_optimal: bool
    assignments: tuple[Assignment, ...]
    fixed_radios: tuple[FixedRadio, ...]
    seed: int
    sync_role_count: int
    sync_phases_us: tuple[int, ...]
    baseline_sync: SyncScoreDetails
    optimized_sync: SyncScoreDetails


_PLAN_CACHE: OrderedDict[tuple[object, ...], OptimizationPlan] = OrderedDict()


def parse_serial_watchman_id(serial: str) -> int | None:
    match = SERIAL_ID_RE.match(serial.strip())
    return int(match.group(1), 16) if match else None


def _read_manager_state_retry(
    api: WindowsHid,
    device: HidDevice,
    *,
    attempts: int = 4,
    delay_seconds: float = 0.04,
) -> ManagerState:
    """Do not turn one transient control-transfer failure into a fixed radio."""
    last_error: OSError | ValueError | None = None
    for attempt in range(attempts):
        try:
            return read_manager_state(api, device)
        except (OSError, ValueError) as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(delay_seconds)
    assert last_error is not None
    raise last_error


def _read_unified_control_optional(
    api: WindowsHid,
    device: HidDevice,
) -> UnifiedControlState | None:
    """Detect the universal ABI without turning unsupported 0xC2 into noise."""

    for attempt in range(3):
        try:
            return read_unified_control(api, device)
        except (OSError, ValueError):
            if attempt < 2:
                time.sleep(0.02)
    return None


def is_supported_coordinator_receiver(device: HidDevice) -> bool:
    """Exclude the removed relay personality before private feature queries."""
    return not (
        device.serial.upper().endswith("-DOG")
        or (device.vid, device.pid) == (0x1209, 0x000A)
    )


def discover_radios(
    api: WindowsHid,
) -> tuple[list[ManagedRadio], list[FixedRadio], list[str]]:
    """Classify every present Valve Watchman HID collection."""
    managed: list[ManagedRadio] = []
    fixed: list[FixedRadio] = []
    warnings: list[str] = []

    for device in api.enumerate_watchman():
        if not is_supported_coordinator_receiver(device):
            continue
        try:
            state = _read_manager_state_retry(api, device)
        except ValueError as error:
            watchman_id = parse_serial_watchman_id(device.serial)
            if watchman_id is None:
                warnings.append(
                    f"[{device.index}] {device.product or 'Watchman'} {device.serial or '-'}: "
                    f"the manager is unavailable and the DeviceID is not recognised ({error})"
                )
                continue
            fixed.append(
                FixedRadio(
                    serial=device.serial,
                    product=device.product,
                    watchman_id=watchman_id,
                    channels=channels_from_watchman_id(watchman_id),
                )
            )
            continue
        except OSError as error:
            # A stock Watchman radio may reject the private manager report at
            # transport level.  Keep it in the plan as a fixed blocker when
            # its normal USB serial still exposes a valid radio DeviceID, but
            # do not hide the I/O failure from the operator.
            watchman_id = parse_serial_watchman_id(device.serial)
            warnings.append(
                f"[{device.index}] {device.product or 'Watchman'} {device.serial or '-'}: "
                f"manager report read error ({error})"
            )
            if watchman_id is not None:
                fixed.append(
                    FixedRadio(
                        serial=device.serial,
                        product=device.product,
                        watchman_id=watchman_id,
                        channels=channels_from_watchman_id(watchman_id),
                    )
                )
            continue

        unified = _read_unified_control_optional(api, device)

        # Only a CAT may be a managed participant. An unsupported personality
        # must not be displayed as STOCK or accidentally receive CAT commands.
        if unified is not None and unified.role != UNIFIED_ROLE_PRIMARY:
            continue

        if not (state.volatile_mode or state.persistent_mode) or not state.reset_on_set:
            warnings.append(
                f"[{device.index}] {device.serial}: protocol={state.protocol} is not "
                "a supported manager protocol v4/v6; the device was skipped"
            )
            fixed.append(
                FixedRadio(
                    serial=device.serial,
                    product=device.product,
                    watchman_id=state.derived_id,
                    channels=channels_from_watchman_id(state.derived_id),
                )
            )
            continue

        expected_channels = channels_from_watchman_id(state.derived_id)
        expected_radio_id = format_watchman_id(
            radio_id_from_watchman_id(state.derived_id)
        )
        if state.radio_watchman_id and state.radio_watchman_id != expected_radio_id:
            warnings.append(
                f"[{device.index}] {device.serial}: live radio ID={state.radio_watchman_id}, "
                f"expected radio ID={expected_radio_id}; the device was left fixed"
            )
            fixed.append(
                FixedRadio(
                    serial=device.serial,
                    product=device.product,
                    watchman_id=state.derived_id,
                    channels=state.radio_channels or expected_channels,
                )
            )
            continue
        if state.radio_channels and tuple(state.radio_channels) != expected_channels:
            warnings.append(
                f"[{device.index}] {device.serial}: live radio channels="
                f"{' '.join(f'{channel:02d}' for channel in state.radio_channels)}, "
                f"expected={' '.join(f'{channel:02d}' for channel in expected_channels)}; "
                "the device was left fixed"
            )
            fixed.append(
                FixedRadio(
                    serial=device.serial,
                    product=device.product,
                    watchman_id=state.derived_id,
                    channels=tuple(state.radio_channels),
                )
            )
            continue

        managed.append(
            ManagedRadio(
                device=device,
                state=state,
                candidates=identity_candidates(state.physical_low, state.physical_high),
                rx_only_shadow=False,
                unified=unified,
            )
        )

    managed.sort(key=lambda item: item.physical_uid)
    fixed.sort(key=lambda item: (item.watchman_id, item.serial))
    return managed, fixed, warnings


def discover_radios_stable(
    api: WindowsHid,
    *,
    attempts: int = 5,
    required_consecutive: int = 2,
    delay_seconds: float = 0.10,
) -> tuple[list[ManagedRadio], list[FixedRadio], list[str]]:
    """Require a stable USB/manager snapshot before planning or logging."""
    previous: tuple[
        tuple[tuple[str, str, bool], ...],
        tuple[tuple[object, ...], ...],
    ] | None = None
    consecutive = 0
    all_warnings: list[str] = []
    latest: tuple[list[ManagedRadio], list[FixedRadio], list[str]] | None = None
    for attempt in range(attempts):
        latest = discover_radios(api)
        managed, fixed, warnings = latest
        for warning in warnings:
            if warning not in all_warnings:
                all_warnings.append(warning)
        snapshot = (
            tuple(
                sorted(
                    (
                        radio.physical_uid,
                        radio.state.watchman_id,
                        radio.rx_only_shadow,
                    )
                    for radio in managed
                )
            ),
            tuple(
                sorted(
                    (radio.serial, radio.watchman_id, tuple(radio.channels))
                    for radio in fixed
                )
            ),
        )
        if snapshot == previous:
            consecutive += 1
        else:
            previous = snapshot
            consecutive = 1
        if consecutive >= required_consecutive:
            return managed, fixed, all_warnings
        if attempt + 1 < attempts:
            time.sleep(delay_seconds)
    assert latest is not None
    raise RuntimeError(
        "Watchman USB set did not remain stable across consecutive scans; "
        "check hub power/cables and close other Manager tools"
    )


def _channel_histogram(channel_sets: Iterable[Sequence[int]]) -> list[int]:
    occupancy = [0] * (CHANNEL_MAX + 1)
    for channels in channel_sets:
        for channel in channels:
            occupancy[channel] += 1
    return occupancy


@functools.lru_cache(maxsize=16_384)
def _channel_mask(channels: tuple[int, ...]) -> int:
    mask = 0
    for channel in channels:
        if not 2 <= channel <= CHANNEL_MAX:
            raise ValueError(f"Watchman channel is outside 2..{CHANNEL_MAX}: {channel}")
        mask |= 1 << (channel - 2)
    return mask


@functools.lru_cache(maxsize=_PAIR_METRIC_CACHE_SIZE)
def _pair_metrics_cached(
    left: tuple[int, ...],
    right: tuple[int, ...],
) -> PairMetrics:
    """Calculate every static/temporal/SYNC metric once for an unordered pair."""

    left_mask = _channel_mask(left)
    right_mask = _channel_mask(right)
    exact_pairs = (left_mask & right_mask).bit_count()
    distances = [0, 0, 0, 0, 0]
    for distance in range(1, 5):
        distances[distance] = (
            ((left_mask << distance) & right_mask).bit_count()
            + ((right_mask << distance) & left_mask).bit_count()
        )
    adjacent_interference = sum(
        distances[distance] * _LEAKAGE_WEIGHT_TABLE[distance]
        for distance in range(1, 5)
    )

    peak_exact = 0
    peak_distance_1 = 0
    peak_adjacent = 0
    sync_worst = 0
    sync_aggregate = 0
    sequence_length = len(left)
    for shift in range(sequence_length):
        exact = 0
        distance_1 = 0
        adjacent = 0
        sync_score = 0
        for slot, left_channel in enumerate(left):
            distance = abs(left_channel - right[(slot + shift) % sequence_length])
            if distance == 0:
                exact += 1
            elif distance == 1:
                distance_1 += 1
            adjacent += _LEAKAGE_WEIGHT_TABLE[distance]
            sync_score += _SYNC_CONFLICT_WEIGHT_TABLE[distance]
        peak_exact = max(peak_exact, exact)
        peak_distance_1 = max(peak_distance_1, distance_1)
        peak_adjacent = max(peak_adjacent, adjacent)
        sync_worst = max(sync_worst, sync_score)
        sync_aggregate += sync_score

    return PairMetrics(
        exact_pairs=exact_pairs,
        distance_1_pairs=distances[1],
        distance_2_pairs=distances[2],
        distance_3_pairs=distances[3],
        distance_4_pairs=distances[4],
        adjacent_interference=adjacent_interference,
        temporal_peak_exact_slots=peak_exact,
        temporal_peak_distance_1_slots=peak_distance_1,
        temporal_peak_adjacent_interference=peak_adjacent,
        sync_worst=sync_worst,
        sync_aggregate=sync_aggregate,
    )


def _pair_metrics(left: Sequence[int], right: Sequence[int]) -> PairMetrics:
    left_tuple = tuple(left)
    right_tuple = tuple(right)
    if len(left_tuple) != len(right_tuple) or not left_tuple:
        raise ValueError("Watchman hopping sequences must have equal non-zero length")
    if right_tuple < left_tuple:
        left_tuple, right_tuple = right_tuple, left_tuple
    return _pair_metrics_cached(left_tuple, right_tuple)


def usb_sof_role_phases(role_count: int) -> tuple[int, ...]:
    """Return the release ABI phase grid for one or two scheduler roles."""

    if role_count == 1:
        return (0,)
    if role_count == 2:
        return USB_SOF_ROLE_PHASE_US
    raise ValueError("USB SOF role count must be 1 or 2")


def _phase_overlap_weight_us(first_phase: int, second_phase: int) -> int:
    """Conservative continuous overlap weight on the 1500-us scheduler ring.

    Zero separation receives the full 750-unit weight.  Separation reduces
    initial-uplink overlap, but never below the retry floor: hardware traces
    show retransmissions near 880/1333 us, where the opposite 750-us role can
    still be receiving.  Intermediate experimental phases receive the same
    conservative proportional ranking; this is not a packet-boundary claim.
    """
    distance = abs(first_phase - second_phase) % USB_SOF_CYCLE_US
    distance = min(distance, USB_SOF_CYCLE_US - distance)
    return max(
        USB_SOF_RETRY_OVERLAP_FLOOR_US,
        USB_SOF_HALF_CYCLE_US - distance,
    )


def _sequence_pair_sync_profile(
    first: Sequence[int],
    second: Sequence[int],
) -> tuple[int, int]:
    """Return worst and all-offset RF conflict for one pair of hop sequences."""
    if len(first) != 7 or len(second) != 7:
        raise ValueError("Watchman sync scoring requires two seven-hop sequences")
    metrics = _pair_metrics(first, second)
    return metrics.sync_worst, metrics.sync_aggregate


def _sync_score_details(
    managed_sequences: Sequence[Sequence[int]],
    roles: Sequence[int],
    phases_us: Sequence[int],
    fixed_sequences: Sequence[Sequence[int]] = (),
) -> SyncScoreDetails:
    """Score phase-aware managed pairs plus worst-phase managed/fixed pairs.

    Fixed Watchman radios do not share our SOF phase, so their overlap weight
    is conservatively the full half-cycle value.  Fixed/fixed pairs are
    omitted because neither DeviceID nor role assignment can change them.
    """
    managed_sequences = tuple(tuple(sequence) for sequence in managed_sequences)
    fixed_sequences = tuple(tuple(sequence) for sequence in fixed_sequences)
    phases_us = tuple(phases_us)
    if len(managed_sequences) != len(roles):
        raise ValueError("one USB SOF role is required for every managed sequence")
    if not phases_us:
        raise ValueError("USB SOF phase grid must not be empty")
    if any(role < 0 or role >= len(phases_us) for role in roles):
        raise ValueError("USB SOF role is outside the selected phase grid")

    sequences = managed_sequences + fixed_sequences
    managed_count = len(managed_sequences)
    local_worst = [0] * len(sequences)
    local_aggregate = [0] * len(sequences)
    total_worst = 0
    total_aggregate = 0
    maximum_pair_worst = 0
    maximum_pair_aggregate = 0

    for left in range(len(sequences)):
        for right in range(left + 1, len(sequences)):
            if left >= managed_count and right >= managed_count:
                continue
            worst, aggregate = _sequence_pair_sync_profile(
                sequences[left], sequences[right]
            )
            if left < managed_count and right < managed_count:
                scale = _phase_overlap_weight_us(
                    phases_us[roles[left]], phases_us[roles[right]]
                )
            else:
                scale = USB_SOF_HALF_CYCLE_US
            weighted_worst = worst * scale
            weighted_aggregate = aggregate * scale
            total_worst += weighted_worst
            total_aggregate += weighted_aggregate
            local_worst[left] += weighted_worst
            local_worst[right] += weighted_worst
            local_aggregate[left] += weighted_aggregate
            local_aggregate[right] += weighted_aggregate
            maximum_pair_worst = max(maximum_pair_worst, weighted_worst)
            maximum_pair_aggregate = max(
                maximum_pair_aggregate, weighted_aggregate
            )

    return SyncScoreDetails(
        role_count=len(phases_us),
        phases_us=phases_us,
        maximum_pair_phase_weighted_conflict=maximum_pair_worst,
        maximum_radio_phase_weighted_conflict=max(local_worst, default=0),
        phase_weighted_conflict=total_worst,
        maximum_pair_phase_weighted_aggregate=maximum_pair_aggregate,
        maximum_radio_phase_weighted_aggregate=max(local_aggregate, default=0),
        phase_weighted_aggregate=total_aggregate,
    )


def _optimize_role_indices(
    sequences: Sequence[Sequence[int]],
    role_count: int,
    *,
    seed: int = 0,
) -> tuple[int, ...]:
    """Deterministically color hop sequences onto a balanced phase grid."""
    sequences = tuple(tuple(sequence) for sequence in sequences)
    count = len(sequences)
    phases = usb_sof_role_phases(role_count)
    if count == 0:
        return ()
    if role_count > count:
        raise ValueError(
            f"cannot assign {role_count} occupied roles to only {count} dongles"
        )
    if role_count == 1:
        return (0,) * count

    pair_profiles = [[(0, 0)] * count for _ in range(count)]
    for left in range(count):
        for right in range(left + 1, count):
            profile = _sequence_pair_sync_profile(sequences[left], sequences[right])
            pair_profiles[left][right] = profile
            pair_profiles[right][left] = profile
    phase_scales = [
        [
            _phase_overlap_weight_us(phases[left], phases[right])
            for right in range(role_count)
        ]
        for left in range(role_count)
    ]

    minimum_count = count // role_count
    maximum_count = minimum_count + int(count % role_count != 0)

    def balanced(roles: Sequence[int]) -> bool:
        counts = [roles.count(role) for role in range(role_count)]
        return min(counts) >= minimum_count and max(counts) <= maximum_count

    def canonical(roles: Sequence[int]) -> tuple[int, ...]:
        # Rotating every phase by the same amount is physically equivalent.
        # Normalize the first UID to role zero for deterministic tie-breaking.
        offset = roles[0]
        return tuple((role - offset) % role_count for role in roles)

    def key(roles: Sequence[int]) -> tuple[object, ...]:
        local_worst = [0] * count
        local_aggregate = [0] * count
        total_worst = 0
        total_aggregate = 0
        maximum_pair_worst = 0
        maximum_pair_aggregate = 0
        for left in range(count):
            for right in range(left + 1, count):
                scale = phase_scales[roles[left]][roles[right]]
                worst, aggregate = pair_profiles[left][right]
                weighted_worst = worst * scale
                weighted_aggregate = aggregate * scale
                total_worst += weighted_worst
                total_aggregate += weighted_aggregate
                local_worst[left] += weighted_worst
                local_worst[right] += weighted_worst
                local_aggregate[left] += weighted_aggregate
                local_aggregate[right] += weighted_aggregate
                maximum_pair_worst = max(maximum_pair_worst, weighted_worst)
                maximum_pair_aggregate = max(
                    maximum_pair_aggregate, weighted_aggregate
                )
        return (
            maximum_pair_worst,
            max(local_worst, default=0),
            total_worst,
            maximum_pair_aggregate,
            max(local_aggregate, default=0),
            total_aggregate,
            canonical(roles),
        )

    search_size = role_count ** (count - 1)
    if search_size <= 250_000:
        best_roles: tuple[int, ...] | None = None
        best_key: tuple[object, ...] | None = None
        for tail in itertools.product(range(role_count), repeat=count - 1):
            roles = (0,) + tail
            if not balanced(roles):
                continue
            candidate_key = key(roles)
            if best_key is None or candidate_key < best_key:
                best_key = candidate_key
                best_roles = roles
        if best_roles is None:
            raise AssertionError("balanced USB SOF role search found no layout")
        return best_roles

    # Larger arbitrary groups use deterministic multi-start balanced swaps.
    role_bag = tuple(
        role
        for role in range(role_count)
        for _ in range(
            maximum_count if role < count % role_count else minimum_count
        )
    )
    if len(role_bag) != count:
        raise AssertionError("invalid balanced USB SOF role capacity")
    rng = random.Random(seed ^ (role_count << 48) ^ count)
    starts = [role_bag]
    for _ in range(max(32, role_count * 8)):
        shuffled = list(role_bag)
        rng.shuffle(shuffled)
        starts.append(tuple(shuffled))

    best_roles = None
    best_key = None
    for start in starts:
        roles = list(canonical(start))
        while True:
            current_key = key(roles)
            best_swap: tuple[tuple[object, ...], int, int] | None = None
            for left in range(count):
                for right in range(left + 1, count):
                    if roles[left] == roles[right]:
                        continue
                    candidate = roles.copy()
                    candidate[left], candidate[right] = candidate[right], candidate[left]
                    candidate = list(canonical(candidate))
                    candidate_key = key(candidate)
                    if candidate_key < current_key and (
                        best_swap is None or candidate_key < best_swap[0]
                    ):
                        best_swap = (candidate_key, left, right)
            if best_swap is None:
                break
            left, right = best_swap[1], best_swap[2]
            roles[left], roles[right] = roles[right], roles[left]
            roles = list(canonical(roles))
        candidate_roles = canonical(roles)
        candidate_key = key(candidate_roles)
        if best_key is None or candidate_key < best_key:
            best_key = candidate_key
            best_roles = candidate_roles
    assert best_roles is not None
    return best_roles


def _role_layout_seed(
    physical_uids: Sequence[str],
    role_count: int,
) -> int:
    material = b"role-layout-v2\0" + b"|".join(
        uid.encode("ascii") for uid in sorted(physical_uids)
    )
    material += b"\0" + bytes([role_count])
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "little")


def _score_details(
    channel_sets: Sequence[Sequence[int]],
    changed_count: int,
) -> ScoreDetails:
    sequences = tuple(tuple(channels) for channels in channel_sets)
    occupancy = _channel_histogram(sequences)
    exact = sum(count * (count - 1) // 2 for count in occupancy)
    distances = {distance: 0 for distance in LEAKAGE_WEIGHTS}
    radio_distance_1 = [0] * len(sequences)
    radio_adjacent = [0] * len(sequences)
    radio_temporal_distance_1 = [0] * len(sequences)
    radio_temporal_adjacent = [0] * len(sequences)
    maximum_pair_distance_1 = 0
    maximum_pair_adjacent = 0
    temporal_peak_exact = 0
    temporal_peak_distance_1 = 0
    temporal_peak_adjacent = 0
    maximum_pair_temporal_distance_1 = 0
    maximum_pair_temporal_adjacent = 0
    for left_index, left in enumerate(sequences):
        for right_index in range(left_index + 1, len(sequences)):
            right = sequences[right_index]
            pair_metrics = _pair_metrics(left, right)
            pair_distances = {
                1: pair_metrics.distance_1_pairs,
                2: pair_metrics.distance_2_pairs,
                3: pair_metrics.distance_3_pairs,
                4: pair_metrics.distance_4_pairs,
            }
            for distance, count in pair_distances.items():
                distances[distance] += count
            pair_distance_1 = pair_metrics.distance_1_pairs
            pair_adjacent_score = pair_metrics.adjacent_interference
            radio_distance_1[left_index] += pair_distance_1
            radio_distance_1[right_index] += pair_distance_1
            radio_adjacent[left_index] += pair_adjacent_score
            radio_adjacent[right_index] += pair_adjacent_score
            maximum_pair_distance_1 = max(
                maximum_pair_distance_1, pair_distance_1
            )
            maximum_pair_adjacent = max(
                maximum_pair_adjacent, pair_adjacent_score
            )
            pair_exact = pair_metrics.temporal_peak_exact_slots
            pair_temporal_distance_1 = pair_metrics.temporal_peak_distance_1_slots
            pair_temporal_adjacent = (
                pair_metrics.temporal_peak_adjacent_interference
            )
            radio_temporal_distance_1[left_index] += pair_temporal_distance_1
            radio_temporal_distance_1[right_index] += pair_temporal_distance_1
            radio_temporal_adjacent[left_index] += pair_temporal_adjacent
            radio_temporal_adjacent[right_index] += pair_temporal_adjacent
            temporal_peak_exact += pair_exact
            temporal_peak_distance_1 += pair_temporal_distance_1
            temporal_peak_adjacent += pair_temporal_adjacent
            maximum_pair_temporal_distance_1 = max(
                maximum_pair_temporal_distance_1,
                pair_temporal_distance_1,
            )
            maximum_pair_temporal_adjacent = max(
                maximum_pair_temporal_adjacent,
                pair_temporal_adjacent,
            )
    adjacent = sum(distances[d] * LEAKAGE_WEIGHTS[d] for d in LEAKAGE_WEIGHTS)
    return ScoreDetails(
        exact_pairs=exact,
        distance_1_pairs=distances[1],
        distance_2_pairs=distances[2],
        distance_3_pairs=distances[3],
        distance_4_pairs=distances[4],
        adjacent_interference=adjacent,
        maximum_pair_distance_1_pairs=maximum_pair_distance_1,
        maximum_radio_distance_1_pairs=max(radio_distance_1, default=0),
        maximum_pair_adjacent_interference=maximum_pair_adjacent,
        maximum_radio_adjacent_interference=max(radio_adjacent, default=0),
        temporal_peak_exact_slots=temporal_peak_exact,
        temporal_peak_distance_1_slots=temporal_peak_distance_1,
        maximum_pair_temporal_distance_1_slots=(
            maximum_pair_temporal_distance_1
        ),
        maximum_radio_temporal_distance_1_slots=max(
            radio_temporal_distance_1, default=0
        ),
        temporal_peak_adjacent_interference=temporal_peak_adjacent,
        maximum_pair_temporal_adjacent_interference=(
            maximum_pair_temporal_adjacent
        ),
        maximum_radio_temporal_adjacent_interference=max(
            radio_temporal_adjacent, default=0
        ),
        changed_count=changed_count,
        occupied_channels=sum(1 for count in occupancy if count),
        maximum_channel_occupancy=max(occupancy, default=0),
    )


def _plan_score(
    details: ScoreDetails,
    sync: SyncScoreDetails,
) -> PlanScore:
    return PlanScore(
        exact_pairs=details.exact_pairs,
        temporal_peak_exact_slots=details.temporal_peak_exact_slots,
        maximum_pair_temporal_distance_1_slots=(
            details.maximum_pair_temporal_distance_1_slots
        ),
        maximum_radio_temporal_distance_1_slots=(
            details.maximum_radio_temporal_distance_1_slots
        ),
        temporal_peak_distance_1_slots=details.temporal_peak_distance_1_slots,
        maximum_pair_distance_1_pairs=details.maximum_pair_distance_1_pairs,
        maximum_radio_distance_1_pairs=details.maximum_radio_distance_1_pairs,
        distance_1_pairs=details.distance_1_pairs,
        maximum_pair_temporal_adjacent_interference=(
            details.maximum_pair_temporal_adjacent_interference
        ),
        maximum_radio_temporal_adjacent_interference=(
            details.maximum_radio_temporal_adjacent_interference
        ),
        temporal_peak_adjacent_interference=(
            details.temporal_peak_adjacent_interference
        ),
        maximum_pair_adjacent_interference=(
            details.maximum_pair_adjacent_interference
        ),
        maximum_radio_adjacent_interference=(
            details.maximum_radio_adjacent_interference
        ),
        adjacent_interference=details.adjacent_interference,
        maximum_pair_phase_weighted_conflict=(
            sync.maximum_pair_phase_weighted_conflict
        ),
        maximum_radio_phase_weighted_conflict=(
            sync.maximum_radio_phase_weighted_conflict
        ),
        phase_weighted_conflict=sync.phase_weighted_conflict,
        maximum_pair_phase_weighted_aggregate=(
            sync.maximum_pair_phase_weighted_aggregate
        ),
        maximum_radio_phase_weighted_aggregate=(
            sync.maximum_radio_phase_weighted_aggregate
        ),
        phase_weighted_aggregate=sync.phase_weighted_aggregate,
        changed_count=details.changed_count,
    )


def _details_score_prefix(details: ScoreDetails) -> tuple[int, ...]:
    """Return every pre-SYNC PlanScore field in exact comparison order."""

    return (
        details.exact_pairs,
        details.temporal_peak_exact_slots,
        details.maximum_pair_temporal_distance_1_slots,
        details.maximum_radio_temporal_distance_1_slots,
        details.temporal_peak_distance_1_slots,
        details.maximum_pair_distance_1_pairs,
        details.maximum_radio_distance_1_pairs,
        details.distance_1_pairs,
        details.maximum_pair_temporal_adjacent_interference,
        details.maximum_radio_temporal_adjacent_interference,
        details.temporal_peak_adjacent_interference,
        details.maximum_pair_adjacent_interference,
        details.maximum_radio_adjacent_interference,
        details.adjacent_interference,
    )


class _ReplacementEvaluator:
    """Evaluate one-radio candidate replacements by exact pairwise deltas.

    The complete objective is a sum/max reduction over unordered radio pairs.
    During coordinate refinement only one managed sequence changes, so all
    pairs not touching that radio are invariant.  Preserve the reference
    ``_score_details``/``_sync_score_details`` semantics while reducing one
    candidate evaluation from O(N^2) pair visits to O(N).
    """

    def __init__(
        self,
        managed_sequences: Sequence[Sequence[int]],
        fixed_sequences: Sequence[Sequence[int]],
        roles: Sequence[int],
        phases_us: Sequence[int],
        target_index: int,
    ) -> None:
        self.managed = tuple(tuple(sequence) for sequence in managed_sequences)
        self.fixed = tuple(tuple(sequence) for sequence in fixed_sequences)
        self.sequences = self.managed + self.fixed
        self.managed_count = len(self.managed)
        self.target = target_index
        self.roles = tuple(roles)
        self.phases = tuple(phases_us)
        if not 0 <= target_index < self.managed_count:
            raise ValueError("replacement target must be a managed radio")
        if len(self.roles) != self.managed_count:
            raise ValueError("one USB SOF role is required for every managed radio")

        count = len(self.sequences)
        self.pairs: dict[tuple[int, int], PairMetrics] = {}
        self.exact_pairs = 0
        self.distances = [0, 0, 0, 0, 0]
        self.adjacent = 0
        self.temporal_exact = 0
        self.temporal_distance_1 = 0
        self.temporal_adjacent = 0
        self.radio_distance_1 = [0] * count
        self.radio_adjacent = [0] * count
        self.radio_temporal_distance_1 = [0] * count
        self.radio_temporal_adjacent = [0] * count
        self.unaffected_max_pair_distance_1 = 0
        self.unaffected_max_pair_adjacent = 0
        self.unaffected_max_pair_temporal_distance_1 = 0
        self.unaffected_max_pair_temporal_adjacent = 0

        self.sync_total_worst = 0
        self.sync_total_aggregate = 0
        self.sync_local_worst = [0] * count
        self.sync_local_aggregate = [0] * count
        self.unaffected_max_pair_sync_worst = 0
        self.unaffected_max_pair_sync_aggregate = 0

        for left in range(count):
            for right in range(left + 1, count):
                metrics = _pair_metrics(self.sequences[left], self.sequences[right])
                self.pairs[(left, right)] = metrics
                self.exact_pairs += metrics.exact_pairs
                self.distances[1] += metrics.distance_1_pairs
                self.distances[2] += metrics.distance_2_pairs
                self.distances[3] += metrics.distance_3_pairs
                self.distances[4] += metrics.distance_4_pairs
                self.adjacent += metrics.adjacent_interference
                self.temporal_exact += metrics.temporal_peak_exact_slots
                self.temporal_distance_1 += metrics.temporal_peak_distance_1_slots
                self.temporal_adjacent += metrics.temporal_peak_adjacent_interference
                self.radio_distance_1[left] += metrics.distance_1_pairs
                self.radio_distance_1[right] += metrics.distance_1_pairs
                self.radio_adjacent[left] += metrics.adjacent_interference
                self.radio_adjacent[right] += metrics.adjacent_interference
                self.radio_temporal_distance_1[left] += (
                    metrics.temporal_peak_distance_1_slots
                )
                self.radio_temporal_distance_1[right] += (
                    metrics.temporal_peak_distance_1_slots
                )
                self.radio_temporal_adjacent[left] += (
                    metrics.temporal_peak_adjacent_interference
                )
                self.radio_temporal_adjacent[right] += (
                    metrics.temporal_peak_adjacent_interference
                )

                if self.target not in (left, right):
                    self.unaffected_max_pair_distance_1 = max(
                        self.unaffected_max_pair_distance_1,
                        metrics.distance_1_pairs,
                    )
                    self.unaffected_max_pair_adjacent = max(
                        self.unaffected_max_pair_adjacent,
                        metrics.adjacent_interference,
                    )
                    self.unaffected_max_pair_temporal_distance_1 = max(
                        self.unaffected_max_pair_temporal_distance_1,
                        metrics.temporal_peak_distance_1_slots,
                    )
                    self.unaffected_max_pair_temporal_adjacent = max(
                        self.unaffected_max_pair_temporal_adjacent,
                        metrics.temporal_peak_adjacent_interference,
                    )

                if left >= self.managed_count and right >= self.managed_count:
                    continue
                scale = self._sync_scale(left, right)
                weighted_worst = metrics.sync_worst * scale
                weighted_aggregate = metrics.sync_aggregate * scale
                self.sync_total_worst += weighted_worst
                self.sync_total_aggregate += weighted_aggregate
                self.sync_local_worst[left] += weighted_worst
                self.sync_local_worst[right] += weighted_worst
                self.sync_local_aggregate[left] += weighted_aggregate
                self.sync_local_aggregate[right] += weighted_aggregate
                if self.target not in (left, right):
                    self.unaffected_max_pair_sync_worst = max(
                        self.unaffected_max_pair_sync_worst,
                        weighted_worst,
                    )
                    self.unaffected_max_pair_sync_aggregate = max(
                        self.unaffected_max_pair_sync_aggregate,
                        weighted_aggregate,
                    )

        self.occupancy = _channel_histogram(self.sequences)
        self.occupancy_without_target = self.occupancy.copy()
        for channel in self.sequences[self.target]:
            self.occupancy_without_target[channel] -= 1
        removed_exact = 0
        for other in range(count):
            if other == self.target:
                continue
            removed_exact += self.pairs[
                (min(self.target, other), max(self.target, other))
            ].exact_pairs
        self.exact_without_target = self.exact_pairs - removed_exact

    def _sync_scale(self, left: int, right: int) -> int:
        if left < self.managed_count and right < self.managed_count:
            return _phase_overlap_weight_us(
                self.phases[self.roles[left]],
                self.phases[self.roles[right]],
            )
        return USB_SOF_HALF_CYCLE_US

    def replacement_exact_pairs(self, replacement: Sequence[int]) -> int:
        """Return the first PlanScore field without temporal/SYNC work."""

        return self.exact_without_target + sum(
            self.occupancy_without_target[channel] for channel in replacement
        )

    def evaluate(
        self,
        replacement: Sequence[int],
        changed_count: int,
    ) -> tuple[ScoreDetails, SyncScoreDetails]:
        replacement = tuple(replacement)
        count = len(self.sequences)
        target = self.target

        exact_pairs = self.exact_pairs
        distances = self.distances.copy()
        adjacent = self.adjacent
        temporal_exact = self.temporal_exact
        temporal_distance_1 = self.temporal_distance_1
        temporal_adjacent = self.temporal_adjacent
        radio_distance_1 = self.radio_distance_1.copy()
        radio_adjacent = self.radio_adjacent.copy()
        radio_temporal_distance_1 = self.radio_temporal_distance_1.copy()
        radio_temporal_adjacent = self.radio_temporal_adjacent.copy()
        max_pair_distance_1 = self.unaffected_max_pair_distance_1
        max_pair_adjacent = self.unaffected_max_pair_adjacent
        max_pair_temporal_distance_1 = (
            self.unaffected_max_pair_temporal_distance_1
        )
        max_pair_temporal_adjacent = self.unaffected_max_pair_temporal_adjacent

        sync_total_worst = self.sync_total_worst
        sync_total_aggregate = self.sync_total_aggregate
        sync_local_worst = self.sync_local_worst.copy()
        sync_local_aggregate = self.sync_local_aggregate.copy()
        max_pair_sync_worst = self.unaffected_max_pair_sync_worst
        max_pair_sync_aggregate = self.unaffected_max_pair_sync_aggregate

        for other in range(count):
            if other == target:
                continue
            pair_key = (min(target, other), max(target, other))
            old = self.pairs[pair_key]
            new = _pair_metrics(replacement, self.sequences[other])

            exact_pairs += new.exact_pairs - old.exact_pairs
            for distance, field in (
                (1, "distance_1_pairs"),
                (2, "distance_2_pairs"),
                (3, "distance_3_pairs"),
                (4, "distance_4_pairs"),
            ):
                distances[distance] += getattr(new, field) - getattr(old, field)
            adjacent += new.adjacent_interference - old.adjacent_interference
            temporal_exact += (
                new.temporal_peak_exact_slots - old.temporal_peak_exact_slots
            )
            temporal_distance_1 += (
                new.temporal_peak_distance_1_slots
                - old.temporal_peak_distance_1_slots
            )
            temporal_adjacent += (
                new.temporal_peak_adjacent_interference
                - old.temporal_peak_adjacent_interference
            )

            delta_distance_1 = new.distance_1_pairs - old.distance_1_pairs
            delta_adjacent = new.adjacent_interference - old.adjacent_interference
            delta_temporal_distance_1 = (
                new.temporal_peak_distance_1_slots
                - old.temporal_peak_distance_1_slots
            )
            delta_temporal_adjacent = (
                new.temporal_peak_adjacent_interference
                - old.temporal_peak_adjacent_interference
            )
            for radio in (target, other):
                radio_distance_1[radio] += delta_distance_1
                radio_adjacent[radio] += delta_adjacent
                radio_temporal_distance_1[radio] += delta_temporal_distance_1
                radio_temporal_adjacent[radio] += delta_temporal_adjacent

            max_pair_distance_1 = max(
                max_pair_distance_1,
                new.distance_1_pairs,
            )
            max_pair_adjacent = max(
                max_pair_adjacent,
                new.adjacent_interference,
            )
            max_pair_temporal_distance_1 = max(
                max_pair_temporal_distance_1,
                new.temporal_peak_distance_1_slots,
            )
            max_pair_temporal_adjacent = max(
                max_pair_temporal_adjacent,
                new.temporal_peak_adjacent_interference,
            )

            scale = self._sync_scale(target, other)
            old_worst = old.sync_worst * scale
            new_worst = new.sync_worst * scale
            old_aggregate = old.sync_aggregate * scale
            new_aggregate = new.sync_aggregate * scale
            delta_worst = new_worst - old_worst
            delta_aggregate = new_aggregate - old_aggregate
            sync_total_worst += delta_worst
            sync_total_aggregate += delta_aggregate
            for radio in (target, other):
                sync_local_worst[radio] += delta_worst
                sync_local_aggregate[radio] += delta_aggregate
            max_pair_sync_worst = max(max_pair_sync_worst, new_worst)
            max_pair_sync_aggregate = max(
                max_pair_sync_aggregate,
                new_aggregate,
            )

        occupancy = self.occupancy_without_target.copy()
        for channel in replacement:
            occupancy[channel] += 1

        details = ScoreDetails(
            exact_pairs=exact_pairs,
            distance_1_pairs=distances[1],
            distance_2_pairs=distances[2],
            distance_3_pairs=distances[3],
            distance_4_pairs=distances[4],
            adjacent_interference=adjacent,
            maximum_pair_distance_1_pairs=max_pair_distance_1,
            maximum_radio_distance_1_pairs=max(radio_distance_1, default=0),
            maximum_pair_adjacent_interference=max_pair_adjacent,
            maximum_radio_adjacent_interference=max(radio_adjacent, default=0),
            temporal_peak_exact_slots=temporal_exact,
            temporal_peak_distance_1_slots=temporal_distance_1,
            maximum_pair_temporal_distance_1_slots=(
                max_pair_temporal_distance_1
            ),
            maximum_radio_temporal_distance_1_slots=max(
                radio_temporal_distance_1,
                default=0,
            ),
            temporal_peak_adjacent_interference=temporal_adjacent,
            maximum_pair_temporal_adjacent_interference=(
                max_pair_temporal_adjacent
            ),
            maximum_radio_temporal_adjacent_interference=max(
                radio_temporal_adjacent,
                default=0,
            ),
            changed_count=changed_count,
            occupied_channels=sum(1 for value in occupancy if value),
            maximum_channel_occupancy=max(occupancy, default=0),
        )
        sync = SyncScoreDetails(
            role_count=len(self.phases),
            phases_us=self.phases,
            maximum_pair_phase_weighted_conflict=max_pair_sync_worst,
            maximum_radio_phase_weighted_conflict=max(
                sync_local_worst,
                default=0,
            ),
            phase_weighted_conflict=sync_total_worst,
            maximum_pair_phase_weighted_aggregate=max_pair_sync_aggregate,
            maximum_radio_phase_weighted_aggregate=max(
                sync_local_aggregate,
                default=0,
            ),
            phase_weighted_aggregate=sync_total_aggregate,
        )
        return details, sync


def _retry_robust_non_regression(
    candidate: ScoreDetails,
    baseline: ScoreDetails,
) -> bool:
    """Require a Pareto-safe RF layout when exact collisions are unchanged.

    Lexicographic scoring alone may improve one early number while silently
    worsening total distance-1/adjacent exposure.  That happened in the live
    six-dongle plan.  Exact collisions remain the absolute priority; once
    their count is equal, every retry-relevant distance metric must be no
    worse than the installed layout.
    """

    if candidate.exact_pairs != baseline.exact_pairs:
        return candidate.exact_pairs < baseline.exact_pairs
    fields = (
        "temporal_peak_exact_slots",
        "maximum_pair_temporal_distance_1_slots",
        "maximum_radio_temporal_distance_1_slots",
        "temporal_peak_distance_1_slots",
        "maximum_pair_distance_1_pairs",
        "maximum_radio_distance_1_pairs",
        "distance_1_pairs",
        "maximum_pair_temporal_adjacent_interference",
        "maximum_radio_temporal_adjacent_interference",
        "temporal_peak_adjacent_interference",
        "maximum_pair_adjacent_interference",
        "maximum_radio_adjacent_interference",
        "adjacent_interference",
    )
    return all(
        getattr(candidate, field) <= getattr(baseline, field)
        for field in fields
    )


def _incremental_key(
    candidate: IdentityCandidate,
    occupancy: Sequence[int],
    current_low: int,
    current_high: int,
) -> tuple[int, int, int, int]:
    exact = sum(occupancy[channel] for channel in candidate.channels)
    distance_1 = 0
    adjacent = 0
    for channel in candidate.channels:
        for distance, weight in LEAKAGE_WEIGHTS.items():
            if channel - distance >= 2:
                adjacent += occupancy[channel - distance] * weight
                if distance == 1:
                    distance_1 += occupancy[channel - distance]
            if channel + distance <= CHANNEL_MAX:
                adjacent += occupancy[channel + distance] * weight
                if distance == 1:
                    distance_1 += occupancy[channel + distance]
    changed = int(candidate.raw_low != current_low or candidate.raw_high != current_high)
    raw_distance = abs((candidate.raw_low & 0xFFFF) - (current_low & 0xFFFF))
    return exact, distance_1, adjacent, changed * 65536 + raw_distance


def _incremental_keys(
    candidates: Sequence[IdentityCandidate],
    occupancy: Sequence[int],
    current_low: int,
    current_high: int,
) -> list[tuple[int, int, int, int]]:
    """Vector-friendly exact equivalent of ``_incremental_key`` for a domain.

    A coordinate sweep evaluates all 560 candidates against one unchanged
    occupancy vector.  Build the per-channel costs once instead of repeating
    the same eight neighbor lookups for every candidate channel.
    """

    distance_1_cost = [0] * (CHANNEL_MAX + 1)
    adjacent_cost = [0] * (CHANNEL_MAX + 1)
    for channel in range(2, CHANNEL_MAX + 1):
        for distance, weight in LEAKAGE_WEIGHTS.items():
            lower = channel - distance
            if lower >= 2:
                count = occupancy[lower]
                adjacent_cost[channel] += count * weight
                if distance == 1:
                    distance_1_cost[channel] += count
            upper = channel + distance
            if upper <= CHANNEL_MAX:
                count = occupancy[upper]
                adjacent_cost[channel] += count * weight
                if distance == 1:
                    distance_1_cost[channel] += count

    keys: list[tuple[int, int, int, int]] = []
    for candidate in candidates:
        exact = 0
        distance_1 = 0
        adjacent = 0
        for channel in candidate.channels:
            exact += occupancy[channel]
            distance_1 += distance_1_cost[channel]
            adjacent += adjacent_cost[channel]
        changed = int(
            candidate.raw_low != current_low or candidate.raw_high != current_high
        )
        raw_distance = abs(
            (candidate.raw_low & 0xFFFF) - (current_low & 0xFFFF)
        )
        keys.append(
            (exact, distance_1, adjacent, changed * 65536 + raw_distance)
        )
    return keys


def _stable_seed(
    managed: Sequence[ManagedRadio],
    fixed: Sequence[FixedRadio],
    sync_role_count: int,
) -> int:
    # Keep an explicit algorithm-version prefix so future scoring changes can
    # intentionally produce a new deterministic layout.
    # Preserve the shipped v4 restart stream.  The optimized implementation
    # evaluates the same deterministic randomized starts, so acceleration
    # cannot silently trade search coverage for a different RNG trajectory.
    material = b"spread-v4-role-aware\0"
    material += f"roles={sync_role_count}".encode("ascii") + b"\0"
    material += b"|".join(item.physical_uid.encode("ascii") for item in managed)
    material += b"\0"
    material += b"|".join(f"{item.watchman_id:010X}".encode("ascii") for item in fixed)
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "little")


def _optimization_cache_key(
    managed: Sequence[ManagedRadio],
    fixed: Sequence[FixedRadio],
    *,
    sync_role_count: int,
    restarts: int,
    max_sweeps: int,
) -> tuple[object, ...]:
    return (
        "spread-v6-release-two-phase",
        sync_role_count,
        restarts,
        max_sweeps,
        tuple(
            (
                radio.physical_uid,
                radio.state.physical_low,
                radio.state.physical_high,
                radio.state.effective_low,
                radio.state.effective_high,
                radio.state.derived_id,
                radio.state.watchman_id,
                radio.device.serial,
                radio.rx_only_shadow,
            )
            for radio in managed
        ),
        tuple(
            (
                radio.serial,
                radio.product,
                radio.watchman_id,
                radio.channels,
            )
            for radio in fixed
        ),
    )


def _exact_pair_lower_bound(fixed_occupancy: Sequence[int], managed_count: int) -> int:
    """Return a proof-valid lower bound for exact channel collisions.

    Every legal identity contributes exactly one channel to each of Valve's
    seven 11-frequency buckets.  Relax only the coupling between those seven
    choices, then water-fill ``managed_count`` additions independently inside
    every bucket.  This is stronger than distributing 7*N anonymous slots
    over the complete 77-frequency domain, remains valid for arbitrary fixed
    occupancy, and applies unchanged to every managed-radio count.

    A real assignment cannot beat this convex relaxed optimum.  When the
    optimizer reaches it, the exact-collision result is proven globally
    optimal even if lower-priority order/adjacency costs can still improve.
    """
    generated_occupancy = list(
        fixed_occupancy[CHANNEL_MIN : GENERATED_CHANNEL_MAX + 1]
    )
    if len(generated_occupancy) != CHANNEL_COUNT * CHANNEL_BUCKET_WIDTH:
        raise ValueError("fixed occupancy must cover channels 0..80")
    exact = sum(
        count * (count - 1) // 2
        for count in fixed_occupancy[CHANNEL_MIN : CHANNEL_MAX + 1]
    )
    for bucket in range(CHANNEL_COUNT):
        start = bucket * CHANNEL_BUCKET_WIDTH
        occupancy = generated_occupancy[
            start : start + CHANNEL_BUCKET_WIDTH
        ]
        heapq.heapify(occupancy)
        for _ in range(managed_count):
            count = heapq.heappop(occupancy)
            exact += count
            heapq.heappush(occupancy, count + 1)
    return exact


def _saturated_exact_cover_selection(
    managed: Sequence[ManagedRadio],
    fixed_occupancy: Sequence[int],
    *,
    node_budget: int,
) -> tuple[list[int] | None, int, bool]:
    """Solve the fully saturated collision-free case as exact cover.

    Eleven Watchman links need 77 distinct frequencies.  With the real Valve
    DeviceID mask their combined candidate domains also contain exactly 77
    usable frequencies, so every usable frequency must occur once.  Treating
    both each dongle and each frequency as an exact-cover column is much
    stronger than ordinary pairwise forward checking at this saturation
    point.

    The third return value says whether the saturated formulation applied.
    Rows and columns are represented as Python integer bitsets; precomputed
    row-conflict masks keep the depth-first search inexpensive.
    """
    radio_count = len(managed)
    if radio_count == 0:
        return [], 0, True

    fixed_channels = {
        channel
        for channel in range(2, CHANNEL_MAX + 1)
        if fixed_occupancy[channel]
    }
    usable_candidates: list[list[tuple[int, tuple[int, ...]]]] = []
    channel_union: set[int] = set()
    for radio in managed:
        domain: list[tuple[int, tuple[int, ...]]] = []
        for candidate_index, candidate in enumerate(radio.candidates):
            channels = tuple(dict.fromkeys(candidate.channels))
            if len(channels) != 7 or fixed_channels.intersection(channels):
                continue
            domain.append((candidate_index, channels))
            channel_union.update(channels)
        if not domain:
            return None, 0, True
        usable_candidates.append(domain)

    required_channel_count = radio_count * 7
    # Exact cover is valid without optional columns only when a collision-free
    # result must consume the complete union.  Less saturated cases continue
    # through the general set-packing solver below.
    if len(channel_union) != required_channel_count:
        return None, 0, False

    ordered_channels = sorted(channel_union)
    channel_columns = {
        channel: radio_count + offset
        for offset, channel in enumerate(ordered_channels)
    }
    column_count = radio_count + len(ordered_channels)
    column_rows = [0] * column_count
    row_columns: list[tuple[int, ...]] = []
    row_radio: list[int] = []
    row_candidate: list[int] = []

    for radio_index, domain in enumerate(usable_candidates):
        for candidate_index, channels in domain:
            columns = (radio_index,) + tuple(
                channel_columns[channel] for channel in channels
            )
            row_index = len(row_columns)
            row_bit = 1 << row_index
            row_columns.append(columns)
            row_radio.append(radio_index)
            row_candidate.append(candidate_index)
            for column in columns:
                column_rows[column] |= row_bit

    if any(rows == 0 for rows in column_rows):
        return None, 0, True

    row_column_masks: list[int] = []
    row_conflicts: list[int] = []
    for columns in row_columns:
        column_mask = 0
        conflict_rows = 0
        for column in columns:
            column_mask |= 1 << column
            conflict_rows |= column_rows[column]
        row_column_masks.append(column_mask)
        row_conflicts.append(conflict_rows)

    nodes = 0
    selected_rows: list[int] = []
    solution_rows: list[int] | None = None

    def visit(available_rows: int, uncovered_columns: int) -> bool:
        nonlocal nodes, solution_rows
        nodes += 1
        if uncovered_columns == 0:
            solution_rows = selected_rows.copy()
            return True
        if nodes >= node_budget:
            return False

        # Algorithm X: branch on the uncovered column with the fewest
        # currently compatible rows.  A zero-sized column proves this branch
        # impossible immediately.
        remaining_columns = uncovered_columns
        best_rows = 0
        best_size = len(row_columns) + 1
        while remaining_columns:
            column_bit = remaining_columns & -remaining_columns
            column = column_bit.bit_length() - 1
            remaining_columns -= column_bit
            compatible_rows = column_rows[column] & available_rows
            size = compatible_rows.bit_count()
            if size == 0:
                return False
            if size < best_size:
                best_rows = compatible_rows
                best_size = size
                if size == 1:
                    break

        # Least-constraining-value ordering changes only traversal order, not
        # the exact-cover solution space.  The old numeric row order explored
        # millions of dead nodes in the 77-slot saturated case before finding
        # a valid assignment.  Prefer rows that leave the largest minimum and
        # total support over every still-uncovered column.
        ordered_rows: list[tuple[tuple[int, int, int], int]] = []
        use_lcv = not selected_rows and best_size > 8
        while best_rows:
            row_bit = best_rows & -best_rows
            row_index = row_bit.bit_length() - 1
            best_rows -= row_bit
            if not use_lcv:
                ordered_rows.append(((0, 0, row_index), row_index))
                continue
            next_available = available_rows & ~row_conflicts[row_index]
            next_uncovered = uncovered_columns & ~row_column_masks[row_index]
            support_floor = len(row_columns) + 1
            support_total = 0
            viable = True
            remaining = next_uncovered
            while remaining:
                column_bit = remaining & -remaining
                column = column_bit.bit_length() - 1
                remaining -= column_bit
                support = (column_rows[column] & next_available).bit_count()
                if support == 0:
                    viable = False
                    break
                support_floor = min(support_floor, support)
                support_total += support
            if viable:
                ordered_rows.append(
                    ((-support_floor, -support_total, row_index), row_index)
                )
        if use_lcv:
            ordered_rows.sort()

        for _, row_index in ordered_rows:
            selected_rows.append(row_index)
            if visit(
                available_rows & ~row_conflicts[row_index],
                uncovered_columns & ~row_column_masks[row_index],
            ):
                return True
            selected_rows.pop()
            if nodes >= node_budget:
                return False
        return False

    all_rows = (1 << len(row_columns)) - 1
    all_columns = (1 << column_count) - 1
    visit(all_rows, all_columns)
    if solution_rows is None:
        return None, nodes, True

    solution = [-1] * radio_count
    for row_index in solution_rows:
        solution[row_radio[row_index]] = row_candidate[row_index]
    if any(candidate_index < 0 for candidate_index in solution):
        raise AssertionError("incomplete exact-cover solution")
    return solution, nodes, True


def _collision_free_selection(
    managed: Sequence[ManagedRadio],
    fixed_occupancy: Sequence[int],
    *,
    node_budget: int,
) -> tuple[list[int] | None, int]:
    """Find assignments that add no exact collisions to fixed radios.

    This is a multiple-choice set-packing problem.  Domains are represented as
    560-bit Python integers, while per-channel bitsets make forward checking
    inexpensive.  MRV chooses the most constrained dongle and a
    least-constraining-value score orders its candidates.  The routine is only
    called when the relaxed lower bound says zero additional collisions are
    possible by channel count.
    """
    count = len(managed)
    if count == 0:
        return [], 0

    saturated_solution, saturated_nodes, saturated_applied = (
        _saturated_exact_cover_selection(
            managed,
            fixed_occupancy,
            node_budget=node_budget,
        )
    )
    if saturated_applied:
        return saturated_solution, saturated_nodes

    candidate_channels = [
        [candidate.channels for candidate in radio.candidates] for radio in managed
    ]
    channel_domains: list[list[int]] = []
    initial_domains: dict[int, int] = {}
    fixed_channels = [
        channel for channel in range(2, CHANNEL_MAX + 1) if fixed_occupancy[channel]
    ]

    for radio_index, radio in enumerate(managed):
        per_channel = [0] * (CHANNEL_MAX + 1)
        for candidate_index, candidate in enumerate(radio.candidates):
            bit = 1 << candidate_index
            for channel in candidate.channels:
                per_channel[channel] |= bit
        channel_domains.append(per_channel)

        domain = (1 << len(radio.candidates)) - 1
        blocked = 0
        for channel in fixed_channels:
            blocked |= per_channel[channel]
        domain &= ~blocked
        if not domain:
            return None, 0
        initial_domains[radio_index] = domain

    nodes = 0
    solution: list[int] | None = None
    selected: dict[int, int] = {}
    occupancy = list(fixed_occupancy)

    def compatible_domain(radio_index: int, domain: int, channels: Sequence[int]) -> int:
        blocked = 0
        per_channel = channel_domains[radio_index]
        for channel in channels:
            blocked |= per_channel[channel]
        return domain & ~blocked

    def visit(domains: dict[int, int]) -> bool:
        nonlocal nodes, solution
        nodes += 1
        if not domains:
            solution = [selected[index] for index in range(count)]
            return True
        if nodes >= node_budget:
            return False

        radio_index = min(
            domains,
            key=lambda index: (domains[index].bit_count(), managed[index].physical_uid),
        )
        other_indices = [index for index in domains if index != radio_index]
        domain_bits = domains[radio_index]
        ordered: list[tuple[tuple[float, int, int, int, int, int], int]] = []

        while domain_bits:
            bit = domain_bits & -domain_bits
            candidate_index = bit.bit_length() - 1
            domain_bits -= bit
            channels = candidate_channels[radio_index][candidate_index]
            support_sizes: list[int] = []
            for other_index in other_indices:
                support = compatible_domain(
                    other_index, domains[other_index], channels
                ).bit_count()
                if support == 0:
                    break
                support_sizes.append(support)
            else:
                # Minimizing the reciprocal-pressure estimate worked much
                # better near the 11x7 saturation point than a plain greedy
                # sum: a nearly empty future domain is penalized sharply.
                pressure = sum(1.0 / size for size in support_sizes)
                incremental = _incremental_key(
                    managed[radio_index].candidates[candidate_index],
                    occupancy,
                    managed[radio_index].state.effective_low,
                    managed[radio_index].state.effective_high,
                )
                order_key = (
                    pressure,
                    -sum(support_sizes),
                    incremental[1],
                    incremental[2],
                    managed[radio_index].candidates[candidate_index].watchman_id,
                )
                ordered.append((order_key, candidate_index))

        ordered.sort()
        for _, candidate_index in ordered:
            channels = candidate_channels[radio_index][candidate_index]
            next_domains: dict[int, int] = {}
            for other_index in other_indices:
                compatible = compatible_domain(
                    other_index, domains[other_index], channels
                )
                if not compatible:
                    break
                next_domains[other_index] = compatible
            else:
                selected[radio_index] = candidate_index
                for channel in channels:
                    occupancy[channel] += 1
                if visit(next_domains):
                    return True
                for channel in channels:
                    occupancy[channel] -= 1
                del selected[radio_index]
            if nodes >= node_budget:
                return False
        return False

    visit(initial_domains)
    return solution, nodes


def _layered_lower_bound_selection(
    managed: Sequence[ManagedRadio],
    fixed_occupancy: Sequence[int],
    *,
    exact_lower_bound: int,
    seed: int,
    node_budget: int,
    attempts: int = 8,
) -> list[int] | None:
    """Construct a proof-valid lower-bound seed for any managed-radio count.

    One Watchman identity consumes ``CHANNEL_COUNT`` distinct frequencies from
    the generator's 77-frequency domain.  Consequently a collision-free
    occupancy layer holds 77 / 7 = 11 radios.  Build as many complete layers
    as required plus one remainder layer, using the same generic set-packing
    solver for every layer.  Full layers cover all 77 frequencies; candidates
    in a partial layer remain mutually disjoint.  With no asymmetric fixed
    occupancy this reaches the relaxed convex lower bound for every N, not
    just the historically interesting 11/12-radio cases.

    Fixed radios are included when verifying the result.  If their asymmetric
    occupancy means the layered construction does not reach the global lower
    bound, return ``None`` and leave the normal multi-start optimizer in
    control.  Equality with ``exact_lower_bound`` is the proof; no heuristic
    seed is ever mislabeled as exact.
    """

    count = len(managed)
    if count == 0:
        return []
    generated_frequency_count = GENERATED_CHANNEL_MAX - CHANNEL_MIN + 1
    layer_capacity, remainder = divmod(
        generated_frequency_count,
        CHANNEL_COUNT,
    )
    if remainder or layer_capacity < 1:
        raise AssertionError("Watchman generator domain is not layer-aligned")

    empty_occupancy = [0] * (CHANNEL_MAX + 1)
    rng = random.Random(seed ^ 0x4C41594552534652)
    base_order = list(range(count))
    orders = [base_order]
    # A fixed-radio histogram is generally asymmetric and cannot itself be
    # decomposed into balanced managed layers.  Keep one inexpensive layered
    # seed, then defer to the full fixed-aware multi-start search.  Repeated
    # layer permutations are useful only for the symmetric managed-only case;
    # on an unreachable fixed lower bound they can exhaust millions of exact-
    # cover nodes without adding search coverage the legacy optimizer had.
    effective_attempts = 1 if any(fixed_occupancy) else attempts
    for _ in range(max(0, effective_attempts - 1)):
        shuffled = base_order.copy()
        rng.shuffle(shuffled)
        orders.append(shuffled)

    layer_count = (count + layer_capacity - 1) // layer_capacity
    per_layer_budget = max(100_000, node_budget // max(1, layer_count))
    for order in orders:
        selection = [-1] * count
        valid = True
        for start in range(0, count, layer_capacity):
            indices = order[start : start + layer_capacity]
            layer_solution, _ = _collision_free_selection(
                [managed[index] for index in indices],
                empty_occupancy,
                node_budget=per_layer_budget,
            )
            if layer_solution is None:
                valid = False
                break
            for radio_index, candidate_index in zip(
                indices, layer_solution, strict=True,
            ):
                selection[radio_index] = candidate_index
        if not valid or any(candidate_index < 0 for candidate_index in selection):
            continue

        occupancy = list(fixed_occupancy)
        for radio_index, candidate_index in enumerate(selection):
            for channel in managed[radio_index].candidates[candidate_index].channels:
                occupancy[channel] += 1
        exact_pairs = sum(count * (count - 1) // 2 for count in occupancy)
        if exact_pairs == exact_lower_bound:
            return selection
    return None


def optimize(
    managed: Sequence[ManagedRadio],
    fixed: Sequence[FixedRadio],
    *,
    sync_role_count: int = 2,
    restarts: int = 64,
    max_sweeps: int = 24,
) -> OptimizationPlan:
    if not managed:
        raise ValueError("there is no supported Watchman Manager v4/v6/v7/v8")
    if restarts < 1 or max_sweeps < 1:
        raise ValueError("restarts and max_sweeps must be positive")

    managed = tuple(sorted(managed, key=lambda item: item.physical_uid))
    if sync_role_count not in (1, 2) or sync_role_count > len(managed):
        raise ValueError(
            "sync_role_count must be 1 or 2 and cannot exceed the managed "
            "dongle count"
        )
    sync_phases = usb_sof_role_phases(sync_role_count)
    fixed = tuple(fixed)
    cache_key = _optimization_cache_key(
        managed,
        fixed,
        sync_role_count=sync_role_count,
        restarts=restarts,
        max_sweeps=max_sweeps,
    )
    cached_plan = _PLAN_CACHE.get(cache_key)
    if cached_plan is not None:
        _PLAN_CACHE.move_to_end(cache_key)
        return cached_plan
    fixed_sets = tuple(item.channels for item in fixed)
    fixed_occupancy = _channel_histogram(fixed_sets)
    seed = _stable_seed(managed, fixed, sync_role_count)
    role_seed = _role_layout_seed(
        [radio.physical_uid for radio in managed],
        sync_role_count,
    )
    rng = random.Random(seed)
    exact_lower_bound = _exact_pair_lower_bound(fixed_occupancy, len(managed))
    fixed_exact = sum(count * (count - 1) // 2 for count in fixed_occupancy)

    exact_seed_selection: list[int] | None = None
    # Most users optimize a stable installation more than once (for example
    # after reopening the coordinator).  If the identities already installed
    # on the dongles attain the proof-valid exact-collision lower bound, they
    # are already a valid exact seed.  Re-running the exponential exact-cover
    # search merely to rediscover that same fact dominated the whole command
    # for 11 receivers.  This check changes no objective and weakens no proof:
    # the histogram is evaluated against the very same lower bound used by the
    # solver below.
    current_seed_selection = [
        lookup_index(radio.state.effective_low) for radio in managed
    ]
    current_seed_occupancy = fixed_occupancy.copy()
    for radio, selected in zip(managed, current_seed_selection, strict=True):
        for channel in radio.candidates[selected].channels:
            current_seed_occupancy[channel] += 1
    current_seed_exact = sum(
        count * (count - 1) // 2 for count in current_seed_occupancy
    )
    if current_seed_exact == exact_lower_bound:
        exact_seed_selection = current_seed_selection

    solver_node_budget = max(
        3_000_000,
        min(6_000_000, restarts * 100_000),
    )
    if exact_seed_selection is None and exact_lower_bound == fixed_exact:
        exact_seed_selection, _ = _collision_free_selection(
            managed,
            fixed_occupancy,
            node_budget=solver_node_budget,
        )
    if exact_seed_selection is None:
        exact_seed_selection = _layered_lower_bound_selection(
            managed,
            fixed_occupancy,
            exact_lower_bound=exact_lower_bound,
            seed=seed,
            node_budget=solver_node_budget,
        )

    best_score: PlanScore | None = None
    best_details: ScoreDetails | None = None
    best_selection: list[int] | None = None
    best_roles: tuple[int, ...] | None = None
    best_sync_details: SyncScoreDetails | None = None
    best_tie: tuple[int, ...] | None = None

    for restart in range(restarts):
        selection: list[int | None] = [None] * len(managed)
        order = list(range(len(managed)))
        randomized_start = restart > (0 if exact_seed_selection is None else 1)
        if randomized_start:
            rng.shuffle(order)

        # A proven collision-free seed gets the first refinement run.  The
        # current state remains the next deterministic seed; all remaining
        # starts use randomized greedy construction.
        if restart == 0 and exact_seed_selection is not None:
            selection = list(exact_seed_selection)
        elif restart == (1 if exact_seed_selection is not None else 0):
            for index, radio in enumerate(managed):
                selection[index] = lookup_index(radio.state.effective_low)
        else:
            occupancy = fixed_occupancy.copy()
            for index in order:
                radio = managed[index]
                keys = _incremental_keys(
                    radio.candidates,
                    occupancy,
                    radio.state.effective_low,
                    radio.state.effective_high,
                )
                minimum = min(keys)
                choices = [candidate_index for candidate_index, key in enumerate(keys) if key == minimum]
                selected = rng.choice(choices)
                selection[index] = selected
                for channel in radio.candidates[selected].channels:
                    occupancy[channel] += 1

        for _ in range(max_sweeps):
            changed = False
            sweep_order = order.copy()
            if randomized_start:
                rng.shuffle(sweep_order)
            for index in sweep_order:
                occupancy = fixed_occupancy.copy()
                for other_index, selected in enumerate(selection):
                    if other_index == index or selected is None:
                        continue
                    for channel in managed[other_index].candidates[selected].channels:
                        occupancy[channel] += 1
                radio = managed[index]
                keys = _incremental_keys(
                    radio.candidates,
                    occupancy,
                    radio.state.effective_low,
                    radio.state.effective_high,
                )
                minimum = min(keys)
                choices = [candidate_index for candidate_index, key in enumerate(keys) if key == minimum]
                selected = choices[0] if not randomized_start else rng.choice(choices)
                if selection[index] != selected:
                    selection[index] = selected
                    changed = True
            if not changed:
                break

        final_selection = [int(value) for value in selection]
        managed_sets = [
            managed[index].candidates[selected].channels
            for index, selected in enumerate(final_selection)
        ]
        changed_count = sum(
            managed[index].candidates[selected].raw_low != managed[index].state.effective_low
            or managed[index].candidates[selected].raw_high != managed[index].state.effective_high
            for index, selected in enumerate(final_selection)
        )
        details = _score_details(
            [*fixed_sets, *managed_sets],
            changed_count,
        )
        # SYNC fields follow every RF-layout field in PlanScore.  A restart
        # with an already-worse RF prefix cannot win regardless of role
        # coloring, so avoid an expensive N-role solve for that restart.
        if (
            best_details is not None
            and _details_score_prefix(details) > _details_score_prefix(best_details)
        ):
            continue
        roles = _optimize_role_indices(
            managed_sets,
            sync_role_count,
            seed=role_seed,
        )
        sync_details = _sync_score_details(
            managed_sets,
            roles,
            sync_phases,
            fixed_sets,
        )
        score = _plan_score(details, sync_details)
        tie = tuple(
            managed[index].candidates[selected].watchman_id
            for index, selected in enumerate(final_selection)
        ) + roles
        if best_score is None or (score, tie) < (best_score, best_tie):
            best_score = score
            best_details = details
            best_selection = final_selection
            best_roles = roles
            best_sync_details = sync_details
            best_tie = tie

    assert (
        best_details is not None
        and best_selection is not None
        and best_roles is not None
        and best_sync_details is not None
    )

    # The static greedy construction above finds collision-free channel sets
    # efficiently.  Refine that result jointly: with roles fixed, every
    # DeviceID candidate is evaluated against the complete phase-aware score;
    # then roles are recolored for the new ordered hop sequences.  This keeps
    # the exact-collision proof as the primary objective while allowing the
    # selected N-role grid to influence both DeviceID and role assignment.
    #
    # Keep a separate incumbent snapshot.  A complete coordinate-descent
    # round is allowed to change several DeviceIDs and then recolor the roles;
    # without this guard, a later round could overwrite a better multi-start
    # solution even when its final phase-aware score regressed.
    refinement_best_key = (best_score, best_tie)
    refinement_best_selection = list(best_selection)
    refinement_best_roles = best_roles
    refinement_best_details = best_details
    refinement_best_sync_details = best_sync_details
    refinement_rounds = min(4, max_sweeps)
    for _ in range(refinement_rounds):
        managed_sets = [
            managed[index].candidates[selected].channels
            for index, selected in enumerate(best_selection)
        ]
        roles = best_roles
        for radio_index, radio in enumerate(managed):
            selected_before = best_selection[radio_index]
            candidate_best_index = selected_before
            candidate_best_key: tuple[PlanScore, tuple[int, ...]] | None = None
            evaluator = _ReplacementEvaluator(
                managed_sets,
                fixed_sets,
                roles,
                sync_phases,
                radio_index,
            )
            changed_flags = [
                int(
                    managed[index].candidates[selected].raw_low
                    != managed[index].state.effective_low
                    or managed[index].candidates[selected].raw_high
                    != managed[index].state.effective_high
                )
                for index, selected in enumerate(best_selection)
            ]
            base_changed_count = sum(changed_flags)
            candidate_exact_pairs = [
                evaluator.replacement_exact_pairs(candidate.channels)
                for candidate in radio.candidates
            ]
            minimum_candidate_exact = min(candidate_exact_pairs)
            for candidate_index, candidate in enumerate(radio.candidates):
                if candidate_exact_pairs[candidate_index] != minimum_candidate_exact:
                    continue
                candidate_changed = int(
                    candidate.raw_low != radio.state.effective_low
                    or candidate.raw_high != radio.state.effective_high
                )
                changed_count = (
                    base_changed_count
                    - changed_flags[radio_index]
                    + candidate_changed
                )
                details, sync_details = evaluator.evaluate(
                    candidate.channels,
                    changed_count,
                )
                identity_tie = tuple(
                    managed[index].candidates[
                        candidate_index if index == radio_index else best_selection[index]
                    ].watchman_id
                    for index in range(len(managed))
                )
                candidate_key = (_plan_score(details, sync_details), identity_tie)
                if candidate_best_key is None or candidate_key < candidate_best_key:
                    candidate_best_key = candidate_key
                    candidate_best_index = candidate_index
            if candidate_best_index != selected_before:
                best_selection[radio_index] = candidate_best_index
                managed_sets[radio_index] = radio.candidates[candidate_best_index].channels

        recolored_roles = _optimize_role_indices(
            managed_sets,
            sync_role_count,
            seed=role_seed,
        )
        best_roles = recolored_roles
        changed_count = sum(
            managed[index].candidates[selected].raw_low
            != managed[index].state.effective_low
            or managed[index].candidates[selected].raw_high
            != managed[index].state.effective_high
            for index, selected in enumerate(best_selection)
        )
        best_details = _score_details(
            [*fixed_sets, *managed_sets],
            changed_count,
        )
        best_sync_details = _sync_score_details(
            managed_sets,
            best_roles,
            sync_phases,
            fixed_sets,
        )
        candidate_tie = tuple(
            managed[index].candidates[selected].watchman_id
            for index, selected in enumerate(best_selection)
        ) + best_roles
        candidate_key = (
            _plan_score(best_details, best_sync_details),
            candidate_tie,
        )
        if candidate_key < refinement_best_key:
            refinement_best_key = candidate_key
            refinement_best_selection = list(best_selection)
            refinement_best_roles = best_roles
            refinement_best_details = best_details
            refinement_best_sync_details = best_sync_details
        else:
            # Reject the complete round atomically; never leave the optimizer
            # at a locally changed but globally worse DeviceID/role layout.
            break

    best_selection = refinement_best_selection
    best_roles = refinement_best_roles
    best_details = refinement_best_details
    best_sync_details = refinement_best_sync_details
    best_score, best_tie = refinement_best_key

    current_managed_sets = [channels_from_watchman_id(item.state.derived_id) for item in managed]
    baseline_roles = _optimize_role_indices(
        current_managed_sets,
        sync_role_count,
        seed=role_seed,
    )
    baseline = _score_details(
        [*fixed_sets, *current_managed_sets],
        0,
    )
    baseline_sync = _sync_score_details(
        current_managed_sets,
        baseline_roles,
        sync_phases,
        fixed_sets,
    )
    # Final invariant: an optimization request is never allowed to make the
    # currently installed layout worse under the exact same ordered,
    # phase-aware objective.  This also protects future refinement changes.
    baseline_selection = [
        lookup_index(radio.state.effective_low) for radio in managed
    ]
    baseline_tie = tuple(
        managed[index].candidates[selected].watchman_id
        for index, selected in enumerate(baseline_selection)
    ) + baseline_roles
    baseline_key = (_plan_score(baseline, baseline_sync), baseline_tie)
    optimized_key = (
        _plan_score(best_details, best_sync_details),
        tuple(
            managed[index].candidates[selected].watchman_id
            for index, selected in enumerate(best_selection)
        )
        + best_roles,
    )
    if (
        baseline_key < optimized_key
        or not _retry_robust_non_regression(best_details, baseline)
    ):
        best_selection = baseline_selection
        best_roles = baseline_roles
        best_details = baseline
        best_sync_details = baseline_sync
        best_score, best_tie = baseline_key
    assignments = []
    for index, selected in enumerate(best_selection):
        radio = managed[index]
        candidate = radio.candidates[selected]
        assignments.append(
            Assignment(
                physical_uid=radio.physical_uid,
                original_serial=radio.device.serial,
                current_watchman_id=radio.state.watchman_id,
                planned_watchman_id=candidate.watchman_id_text,
                raw_low=candidate.raw_low,
                raw_high=candidate.raw_high,
                table_index=candidate.table_index,
                channels=candidate.channels,
                sync_role=best_roles[index],
                sync_phase_us=sync_phases[best_roles[index]],
                changes_identity=(
                    candidate.raw_low != radio.state.effective_low
                    or candidate.raw_high != radio.state.effective_high
                ),
            )
        )
    plan = OptimizationPlan(
        baseline=baseline,
        optimized=best_details,
        exact_lower_bound=exact_lower_bound,
        exact_optimal=best_details.exact_pairs == exact_lower_bound,
        assignments=tuple(assignments),
        fixed_radios=fixed,
        seed=seed,
        sync_role_count=sync_role_count,
        sync_phases_us=sync_phases,
        baseline_sync=baseline_sync,
        optimized_sync=best_sync_details,
    )
    _PLAN_CACHE[cache_key] = plan
    _PLAN_CACHE.move_to_end(cache_key)
    while len(_PLAN_CACHE) > _PLAN_CACHE_SIZE:
        _PLAN_CACHE.popitem(last=False)
    return plan


def optimize_scope(
    managed: Sequence[ManagedRadio],
    fixed: Sequence[FixedRadio],
    *,
    scope: str,
    sync_role_count: int = 2,
    restarts: int = 64,
    max_sweeps: int = 24,
) -> OptimizationPlan:
    """Optimize either the complete radio environment or only our batch.

    In managed-only mode fixed radios are deliberately excluded before they
    reach the seed, lower-bound calculation, baseline, or optimizer.  Thus the
    same set of managed FICR UIDs receives the same result regardless of which
    stock Watchman radios happen to be connected.
    """
    if scope not in OPTIMIZATION_SCOPES:
        raise ValueError(f"unknown optimization scope: {scope}")
    considered_fixed: Sequence[FixedRadio] = (
        fixed if scope == SCOPE_WITH_FIXED else ()
    )
    return optimize(
        managed,
        considered_fixed,
        sync_role_count=sync_role_count,
        restarts=restarts,
        max_sweeps=max_sweeps,
    )


def _find_manager_by_uid(api: WindowsHid, physical_uid: str) -> tuple[HidDevice, ManagerState]:
    for device in api.enumerate_watchman():
        if not is_supported_coordinator_receiver(device):
            continue
        try:
            state = _read_manager_state_retry(api, device, attempts=3)
        except (OSError, ValueError):
            continue
        if state.physical_uid == physical_uid:
            return device, state
    raise RuntimeError(f"Watchman Manager UID={physical_uid} is no longer present")


def apply_plan(api: WindowsHid, plan: OptimizationPlan) -> list[ManagerState]:
    """Apply and verify every assignment, always keyed by immutable FICR UID."""
    results: list[ManagerState] = []
    for assignment in plan.assignments:
        device, state = _find_manager_by_uid(api, assignment.physical_uid)
        target_is_physical = (
            assignment.raw_low == state.physical_low
            and assignment.raw_high == state.physical_high
        )
        already_correct = (
            state.effective_low == assignment.raw_low
            and state.effective_high == assignment.raw_high
            and (
                (target_is_physical and not state.config_active)
                or (not target_is_physical and state.config_active)
            )
        )
        if already_correct:
            results.append(state)
            continue

        if target_is_physical:
            command = CMD_RESET_RAW_ID
            payload = b""
            expected_active = False
        else:
            command = CMD_SET_RAW_ID
            payload = struct.pack("<II", assignment.raw_low, assignment.raw_high)
            expected_active = True
        try:
            api.feature_transaction(device, command, payload, read_response=False)
        except OSError:
            # v4 resets inside SET_FEATURE; v6 resets after verified flash.
            pass
        verified = wait_for_manager_reenumeration(
            api,
            assignment.physical_uid,
            expected_config_active=expected_active,
            expected_low=assignment.raw_low,
            expected_high=assignment.raw_high,
        )
        if verified.derived_id != int(assignment.planned_watchman_id, 16):
            raise RuntimeError(
                f"UID={assignment.physical_uid}: firmware returned WatchmanID "
                f"{verified.watchman_id}, expected {assignment.planned_watchman_id}"
            )
        expected_radio_id = format_watchman_id(
            radio_id_from_watchman_id(assignment.planned_watchman_id)
        )
        if verified.radio_watchman_id and verified.radio_watchman_id != expected_radio_id:
            raise RuntimeError(
                f"UID={assignment.physical_uid}: live radio ID "
                f"{verified.radio_watchman_id}, expected {expected_radio_id}"
            )
        if verified.radio_channels and tuple(verified.radio_channels) != assignment.channels:
            raise RuntimeError(
                f"UID={assignment.physical_uid}: live radio channels "
                f"{verified.radio_channels}, expected {assignment.channels}"
            )
        results.append(verified)
    return results


def _managed_radio_channels(radio: ManagedRadio) -> tuple[int, ...]:
    channels = radio.state.radio_channels or channels_from_watchman_id(
        radio.state.derived_id
    )
    if len(channels) != 7:
        raise ValueError(
            f"UID={radio.physical_uid}: expected seven Watchman channels"
        )
    return tuple(channels)


def _sync_pair_conflict_profile(
    first: Sequence[int],
    second: Sequence[int],
) -> tuple[int, int]:
    """Return worst and all-offset RF conflict for one pair of hop sequences."""
    return _sequence_pair_sync_profile(first, second)


def multi_role_usb_sof_layout(
    managed: Sequence[ManagedRadio],
    *,
    role_count: int,
) -> tuple[UsbSyncAssignment, ...]:
    """Assign the release one/two-role grid using ordered-hop conflicts."""
    ordered = tuple(sorted(managed, key=lambda radio: radio.physical_uid))
    count = len(ordered)
    if count == 0:
        return ()
    channels = tuple(_managed_radio_channels(radio) for radio in ordered)
    phases = usb_sof_role_phases(role_count)
    if role_count > count:
        raise ValueError(
            f"cannot assign {role_count} occupied roles to only {count} dongles"
        )

    seed = _role_layout_seed(
        [radio.physical_uid for radio in ordered],
        role_count,
    )
    roles = _optimize_role_indices(channels, role_count, seed=seed)

    assignments = []
    for index, radio in enumerate(ordered):
        local_same_role = 0
        local_phase_aware = 0
        for other in range(count):
            if other == index:
                continue
            worst, _aggregate = _sync_pair_conflict_profile(
                channels[index], channels[other]
            )
            if roles[other] == roles[index]:
                local_same_role += worst
            local_phase_aware += worst * _phase_overlap_weight_us(
                phases[roles[index]], phases[roles[other]]
            )
        assignments.append(
            UsbSyncAssignment(
                radio=radio,
                role=roles[index],
                phase_us=phases[roles[index]],
                conflict_weight_same_role=local_same_role,
                conflict_weight_phase_aware=local_phase_aware,
            )
        )
    return tuple(assignments)
