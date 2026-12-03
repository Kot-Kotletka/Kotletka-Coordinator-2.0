#!/usr/bin/env python3
"""Dongle identities, phases and hop anchors chosen from every identity a board can take.

Offline only: nothing here talks to a device.

Nothing here knows the air.  No channel is preferred or left out because of what
occupies it: that changes from room to room and from hour to hour, and a plan is written
once (the owner's rule, 2026-10-11).  Only what holds wherever the interference sits is
used: how wide an interferer is, and where our own pairs are.

What costs IMU samples (analysis/link_review_20261011): a tracker loses a sample when
two ticks in a row fail.  The plan works on two causes of that.

1. One wide interferer covering two hops that follow each other.  Then both ticks fail
   together.  It cannot happen when consecutive hops are further apart than the
   interferer is wide: ``floor`` MHz, 23 by default, one 20 MHz Wi-Fi channel wherever
   it is.  Past the floor the gaps are made as large as they go, which covers wider
   interferers and networks that overlap.
2. Another pair of our own close in frequency in the same tick, or in the neighbouring
   tick of the other phase group.  Measured: a neighbour 1 MHz away in the same tick
   costs about a quarter of the ticks of that hop.  Nordic's selectivity for the
   1 Mbit/s mode the link uses (nRF52840 PS, RADIO, RX selectivity): an interferer
   2 MHz away may be 19 dB stronger than the wanted signal, 3 MHz away 38 dB, 6 MHz or
   more 50 dB.  Hence ``clear`` of 3.

What no choice of identity does anything about: two hops in a row inside two different
busy bands.  They fail independently, and where the bands are is the air's business.
Counted over every placement of two 20 MHz bands, the mean number of consecutive hop
pairs they cover is the same for every hop order that keeps the floor
(analysis/link_review_20261011/spread/two_bands.py).  An option that preferred hops
between Wi-Fi channels 1, 6 and 11 was tried on 2026-10-11, lost 2 to 4 times fewer
samples in one room, and was taken out again: it is a bet on the room.

Where the identities come from.  The firmware turns the two raw DEVICEADDR words into
the five-byte Watchman ID (tools/watchman_channels.py): bytes 1 and 2 are the upper half
of the low word, bytes 3 and 4 come from Valve's table of 560 values selected by the
lower half.  watchman_channels.identity_candidates changes only the lower half: 560
channel sets per board.  SET_RAW_ID stores any two words (wm_unified.c,
stage_device_id_change), so the upper half is free as well: 65536 x 560 identities per
board.  ``space="base"`` searches them all; ``space="suffix"`` keeps to the 560.  The
high word is never changed, so the first ID byte stays the board's own.

On the air the ID is the ESB address of pipe 1, sent in the order byte 4, 3, 2, 1, 0
(recovered/dongle/src/nrf_esb_init.c).  Bytes 4 and 3, the first after the preamble,
stay inside Valve's table, which holds no 0x00, 0xFF, 0x55 or 0xAA.  For the two bytes
opened here the same four values are left out; that is this module's own caution, taken
from Nordic's remark that an address must not continue the preamble.

What is decided, most important first:

  a. no two pairs closer than ``clear`` MHz in a tick they share;
  b. none of a board's consecutive gaps under the floor;
  c. the pairs further apart still, nearer meetings first, up to ``far`` MHz;
  d. the gaps between consecutive hops as large as they go.

Every board chooses among all its identities that keep the floor (about half a million
in the wide space). The complete default-floor catalogue is generated at build time,
checked by SHA-256, and shipped with the application. Channels are regenerated at
runtime. A bit-set interval index discards only provably inferior candidates; it
does not sample the pool, lower the number of starts, or change the objective.

A radio with no common tick with ours (another USB host controller, or not locked) is on
any one of its channels one tick in seven; it is counted like a locked radio 1 MHz
further away.  That weighting is a judgement, not a measurement.  List only radios that
transmit: a dongle without a tracker sends nothing.

The search changes one board at a time to its best identity, anchor and phase against
all the others until a whole pass changes nothing.  It does so first from the present
state, then several times from nothing, adding the boards one by one in a seeded order.
The result is a local optimum, not a proven one, and it is arithmetic on the channel
generator: what it gains on the air has to be measured.
"""

from __future__ import annotations

import hashlib
import io
import json
import random
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

import numpy as np
from watchman_spread_index import ChannelIndex

from watchman_channels import (
    CHANNEL_BUCKET_WIDTH,
    CHANNEL_MAX,
    CHANNEL_MIN,
    LOOKUP_COUNT,
    WATCHMAN_SUFFIX_TABLE,
    channels_from_watchman_id,
    format_watchman_id,
    lookup_index,
    radio_id_from_watchman_id,
    raw_to_watchman_id,
)

HOPS = 7
PHASES = (0, 750)
AVOIDED_ADDRESS_BYTES = (0x00, 0xFF, 0x55, 0xAA)
FLOOR_MHZ = 23            # two hops this far apart do not fit into one 20 MHz Wi-Fi channel (22 MHz for 802.11b)
SPACES = ("base", "suffix")
PAD = CHANNEL_MAX - CHANNEL_MIN
WIDTH = 81 + 2 * PAD
_TICKS = (np.arange(HOPS)[:, None] + np.arange(HOPS)[None, :]) % HOPS  # [anchor, tick] -> hop
CATALOG_CLASSES = (0x00, 0x08, 0x40, 0x48, 0x80, 0x88, 0xC0, 0xC8)
CATALOG_PATH = Path(__file__).with_name("watchman_spread_catalog.npz")
# Reproduce with build_watchman_spread_catalog.py and the pinned release Python.
CATALOG_SHA256 = "403c7dc575956ea3f95c36c0fc5899e2a05e09a32f1e3fba70f57a269efda3b8"
_CATALOG: dict[str, np.ndarray] | None = None


# ---------------------------------------------------------------- the generator, on arrays

def _lfsr(state: np.ndarray) -> np.ndarray:
    return (state >> np.uint32(1)) ^ (np.uint32(0xD0000001) * (state & np.uint32(1)))


def channels_array(states: np.ndarray) -> np.ndarray:
    """watchman_channels.channels_from_radio_id for many LFSR start states at once.

    ``states`` are the 32-bit values the firmware seeds the generator with: ID bytes 1 to
    4 as one big-endian number, exclusive-or the masked first byte.  Rows of the result
    are the seven channels in hop order.
    """
    state = np.array(states, dtype=np.uint32).reshape(-1)
    state[state == 0] = 1
    channels = np.empty((state.size, HOPS), dtype=np.int16)
    for bucket in range(HOPS):
        state = _lfsr(state)
        channels[:, bucket] = (state % np.uint32(CHANNEL_BUCKET_WIDTH)).astype(np.int16) \
            + (bucket * CHANNEL_BUCKET_WIDTH + CHANNEL_MIN)
        for _ in range(3):
            state = _lfsr(state)
    for index in range(1, HOPS):
        difference = (channels[:, index] - channels[:, index - 1]) & 0xFF
        low = difference < 5
        channels[low, index] = (channels[low, index] + 5 - difference[low]) & 0xFF
    channels[:, -1] = np.minimum(channels[:, -1], CHANNEL_MAX)
    rows = np.arange(state.size)
    for index in range(HOPS - 1, 1, -1):
        state = _lfsr(state)
        other = (state % np.uint32(index + 1)).astype(np.intp)
        picked = channels[rows, other].copy()
        channels[rows, other] = channels[:, index]
        channels[:, index] = picked
        for _ in range(3):
            state = _lfsr(state)
    return channels


def consecutive_gaps(channels: np.ndarray) -> np.ndarray:
    """MHz between each hop and the next, the last wrapping to the first; per row."""
    channels = np.asarray(channels, dtype=np.int16)
    return np.abs(channels - np.roll(channels, -1, axis=-1))


def grade(channels: np.ndarray, floor: int) -> np.ndarray:
    """Per channel list, smaller is better: 1 when a consecutive gap is under the floor.

    It looks at the gaps only: a list moved up or down the band has the same grade.
    """
    channels = np.asarray(channels, dtype=np.int16)
    return (consecutive_gaps(channels).min(axis=-1) < floor).astype(np.int32)[..., None]


# ---------------------------------------------------------------- identities of one board

_SUFFIXES = np.array(WATCHMAN_SUFFIX_TABLE, dtype=np.uint32)
_INDEX_START = (np.arange(LOOKUP_COUNT, dtype=np.int64) * 65536 + LOOKUP_COUNT - 1) // LOOKUP_COUNT
_INDEX_END = np.minimum(((np.arange(LOOKUP_COUNT, dtype=np.int64) + 1) * 65536 + LOOKUP_COUNT - 1)
                        // LOOKUP_COUNT - 1, 0xFFFF)


def first_byte(raw_high: int) -> int:
    """The first ID byte as the radio uses it: two bits masked by the conversion, three by the pipes."""
    return raw_high & 0xCF & 0xF8


def _enumerate(first: int, uppers: np.ndarray, floor: int,
               progress: Callable[[str], None] | None = None) -> dict[str, np.ndarray]:
    """Every identity with these upper halves whose smallest consecutive gap reaches ``floor``."""
    kept = {"upper": [], "index": [], "channels": []}
    for begin in range(0, uppers.size, 2048):
        if progress is not None:
            progress(f"Finding allowed IDs: {begin * 100 // uppers.size}%")
        upper = uppers[begin:begin + 2048].astype(np.uint32)
        states = ((upper[:, None] << np.uint32(16)) | _SUFFIXES[None, :]) ^ np.uint32(first)
        channels = channels_array(states)
        where = np.flatnonzero(consecutive_gaps(channels).min(axis=1) >= floor)
        kept["upper"].append(upper[where // LOOKUP_COUNT])
        kept["index"].append((where % LOOKUP_COUNT).astype(np.int32))
        kept["channels"].append(channels[where])
    return {key: np.concatenate(parts) for key, parts in kept.items()}


_ENUMERATED: OrderedDict[tuple, dict[str, np.ndarray]] = OrderedDict()


def _catalog_identities(first: int) -> dict:
    """Load the complete default-floor space, never a sampled/room-specific pool."""
    global _CATALOG
    if _CATALOG is None:
        payload = CATALOG_PATH.read_bytes()
        if hashlib.sha256(payload).hexdigest() != CATALOG_SHA256:
            raise RuntimeError("Watchman ID catalogue failed SHA-256")
        with np.load(io.BytesIO(payload), allow_pickle=False) as archive:
            expected = {f"first_{value:02x}" for value in CATALOG_CLASSES}
            if set(archive.files) != expected:
                raise RuntimeError("Watchman ID catalogue has incomplete address classes")
            _CATALOG = {key: archive[key] for key in expected}
    packed = _CATALOG[f"first_{first:02x}"]
    if packed.dtype != np.dtype("<u4") or packed.ndim != 1 or not packed.size:
        raise RuntimeError("Watchman ID catalogue has invalid records")
    upper, index = packed >> np.uint32(10), (packed & np.uint32(1023)).astype(np.int32)
    states = ((upper << np.uint32(16)) | _SUFFIXES[index]) ^ np.uint32(first)
    channels = channels_array(states)
    return _prepared(upper, index, channels, FLOOR_MHZ)


def wide_uppers() -> np.ndarray:
    """Upper halves of the low raw word whose two address bytes avoid the four values."""
    byte = np.array([value for value in range(256) if value not in AVOIDED_ADDRESS_BYTES], dtype=np.uint32)
    return ((byte[:, None] << np.uint32(8)) | byte[None, :]).reshape(-1)


@dataclass(frozen=True)
class Board:
    """A dongle the planner may change, or one it only has to stay clear of."""

    name: str
    physical_low: int
    physical_high: int
    raw_low: int | None = None      # present identity; None means the physical one
    phase: int | None = None        # 0 or 750; None lets the planner choose
    anchor: int | None = None       # present anchor
    group: str = "usb"              # dongles of one USB host controller share the SOF clock

    @property
    def present_low(self) -> int:
        return self.physical_low if self.raw_low is None else self.raw_low


@dataclass(frozen=True)
class Radio:
    """A radio that is not planned: channels in hop order; phase and anchor when it is locked."""

    name: str
    channels: tuple[int, ...]
    phase: int | None = None
    anchor: int | None = None
    group: str = "usb"


@dataclass
class Pool:
    """Identities one board may take, the best by themselves first."""

    upper: np.ndarray       # upper half of the low raw word
    index: np.ndarray       # entry of Valve's table
    channels: np.ndarray    # (n, 7) in hop order
    grade: np.ndarray       # grade() of each
    gaps: np.ndarray        # (n, 7) consecutive gaps, ascending
    largest_gap_mhz: int    # the largest smallest-gap this board can have in the searched space
    searched: int           # identities looked at


def _identities(board: Board, space: str, floor: int,
                progress: Callable[[str], None] | None = None) -> dict:
    """Every identity this board may take in the space, the best by themselves first.

    In the wide space identities with a consecutive gap under the floor are left out.
    """
    if space not in SPACES:
        raise ValueError(f"space must be one of {SPACES}")
    first = first_byte(board.physical_high)
    if space == "suffix":
        found = _ranked(_enumerate(first, np.array([board.physical_low >> 16]), 0), floor)
        found["searched"] = LOOKUP_COUNT
    else:
        key = (first, floor)
        if key not in _ENUMERATED:
            # A long-running backend must not retain pools for arbitrary floors.
            while len(_ENUMERATED) >= 8:
                _ENUMERATED.popitem(last=False)
            _ENUMERATED[key] = (_catalog_identities(first) if floor == FLOOR_MHZ
                                else _ranked(_enumerate(first, wide_uppers(), floor, progress), floor))
            _ENUMERATED[key]["searched"] = wide_uppers().size * LOOKUP_COUNT
        _ENUMERATED.move_to_end(key)
        found = _ENUMERATED[key]
    if not found["upper"].size:
        raise ValueError(f"{board.name}: no identity keeps a floor of {floor} MHz")
    return found


def pool(board: Board, *, space: str = "base", size: int = 250, floor: int = FLOOR_MHZ) -> Pool:
    """The ``size`` identities of this board that are best by themselves, best first.

    Order: grade(), then the smallest consecutive gap, the next one and so on, the
    larger the better.
    """
    found = _identities(board, space, floor)
    return Pool(found["upper"][:size].astype(np.uint32), found["index"][:size], found["channels"][:size],
                found["grade"][:size], found["gaps"][:size], int(found["gaps"][:, 0].max()), found["searched"])


def _ranked(found: dict[str, np.ndarray], floor: int) -> dict:
    """These identities with what the search needs of them, the best by themselves first."""
    marks = grade(found["channels"], floor)
    gaps = np.sort(consecutive_gaps(found["channels"]), axis=1)
    keys = [marks[:, column] for column in range(marks.shape[1])] \
        + [-gaps[:, column].astype(np.int32) for column in range(HOPS)] + [found["upper"], found["index"]]
    order = np.lexsort(keys[::-1])
    return _prepared(found["upper"][order].astype(np.uint32), found["index"][order],
                     found["channels"][order], floor)


def _prepared(upper: np.ndarray, index: np.ndarray, channels: np.ndarray, floor: int) -> dict:
    """Search arrays in their already-ranked catalogue/enumeration order."""
    return {"upper": upper, "index": index, "channels": channels, "grade": grade(channels, floor).astype(np.int16),
            "gaps": np.sort(consecutive_gaps(channels), axis=1), "padded": (channels + PAD).astype(np.int16),
            "address": (upper.astype(np.int64) << 16) | _SUFFIXES[index].astype(np.int64)}


def raw_low_of(board: Board, upper: int, index: int) -> int:
    """The low raw word: this upper half, and the lower half nearest the board's own that selects ``index``."""
    low = min(max(board.physical_low & 0xFFFF, int(_INDEX_START[index])), int(_INDEX_END[index]))
    return (int(upper) << 16) | low


def identity_of(board: Board, raw_low: int) -> dict:
    """Everything a plan says about one identity, through the audited scalar generator."""
    watchman_id = raw_to_watchman_id(raw_low, board.physical_high)
    channels = channels_from_watchman_id(watchman_id)
    return {"raw_low": raw_low, "raw_high": board.physical_high,
            "device_id": f"{board.physical_high:08X}{raw_low:08X}",
            "watchman_id": format_watchman_id(watchman_id), "table_index": lookup_index(raw_low),
            "radio_id": radio_id_from_watchman_id(watchman_id), "channels": channels,
            "gaps": [abs(channels[hop] - channels[(hop + 1) % HOPS]) for hop in range(HOPS)]}


# ---------------------------------------------------------------- pairs against each other

def _histogram(distance: np.ndarray, far: int) -> np.ndarray:
    """(..., n) distances -> (..., far + 1): how many of them are 0, 1, ..., far MHz."""
    return np.stack([(distance == mhz).sum(axis=-1) for mhz in range(far + 1)], axis=-1).astype(np.int32)


def _share_tick(phase: int | None, group: str, other) -> bool:
    return phase is not None and other["phase"] is not None and other["anchor"] is not None \
        and group == other["group"]


def option_costs(channels: np.ndarray, phases: Sequence[int], group: str, others: Sequence[dict],
                 far: int) -> dict[str, np.ndarray]:
    """Meetings of every (identity, anchor, phase) of one board with the other radios.

    ``same``  [phase, identity, anchor, MHz]: ticks shared with a radio of the same phase.
    ``next``  the same for a radio of the other phase, whose tick overlaps two of ours.
    ``free``  [identity, MHz]: channel pairs with a radio that has no common tick with us.
    ``held``  [identity, MHz]: channel pairs with a locked radio at whatever tick, the
              meetings that would appear if one of the two lost the lock.
    """
    channels = np.asarray(channels, dtype=np.int16)
    ticks = channels[:, _TICKS]                                   # identity, anchor, tick
    shape = (len(phases), channels.shape[0], HOPS, far + 1)
    same, nxt = np.zeros(shape, np.int32), np.zeros(shape, np.int32)
    free = np.zeros((channels.shape[0], far + 1), np.int32)
    held = np.zeros((channels.shape[0], far + 1), np.int32)
    for other in others:
        theirs = np.asarray(other["channels"], dtype=np.int16)
        every = _histogram(np.abs(channels[:, :, None] - theirs[None, None, :]).reshape(len(channels), -1), far)
        if not any(_share_tick(phase, group, other) for phase in phases):
            free += every
            continue
        held += every
        at = theirs[(other["anchor"] + np.arange(HOPS)) % HOPS]
        for position, phase in enumerate(phases):
            if phase == other["phase"]:
                same[position] += _histogram(np.abs(ticks - at), far)
            else:
                # Phase 750 runs half a tick late: its tick t overlaps ticks t and t + 1 of phase 0.
                beside = np.roll(at, 1 if phase == 0 else -1)
                nxt[position] += _histogram(np.concatenate([np.abs(ticks - at), np.abs(ticks - beside)], axis=-1), far)
    return {"same": same, "next": nxt, "free": free, "held": held}


class _Tables:
    """Where the other radios are, as one board sees them: how many at each distance.

    ``same`` and ``next`` [phase of ours, tick, channel row, MHz]; ``free`` and ``held``
    [channel row, MHz].  The counts of option_costs, laid out so that any number of
    identities can be looked up in them.
    """

    def __init__(self, phases: Sequence[int], group: str, others: Sequence[dict], far: int):
        if far > PAD:
            raise ValueError(f"far may not exceed {PAD} MHz")
        self.same = np.zeros((len(phases), HOPS, WIDTH, far + 1), np.int16)
        self.next = np.zeros_like(self.same)
        self.free = np.zeros((WIDTH, far + 1), np.int16)
        # The final tie-break always inspects held distances 0 and 1, even
        # when a caller requests only distance 0 for the primary histograms.
        self.held = np.zeros((WIDTH, max(2, far + 1)), np.int16)
        offsets = np.arange(-far, far + 1)
        held_offsets = np.arange(-max(1, far), max(1, far) + 1)
        distance, ticks = np.abs(offsets)[None, :], np.arange(HOPS)
        for other in others:
            theirs = np.asarray(other["channels"], dtype=np.intp) + PAD
            shares = other["phase"] is not None and other["anchor"] is not None and other["group"] == group
            if shares:
                np.add.at(self.held, (theirs[:, None] + held_offsets, np.abs(held_offsets)[None, :]), 1)
            else:
                np.add.at(self.free, (theirs[:, None] + offsets, distance), 1)
            if not shares:
                continue
            at = theirs[(other["anchor"] + ticks) % HOPS]
            for position, phase in enumerate(phases):
                if phase == other["phase"]:
                    np.add.at(self.same[position], (ticks[:, None], at[:, None] + offsets, distance), 1)
                else:
                    # Phase 750 runs half a tick late: its tick t overlaps ticks t and t + 1 of phase 0.
                    for where in (at, np.roll(at, 1 if phase == 0 else -1)):
                        np.add.at(self.next[position], (ticks[:, None], where[:, None] + offsets, distance), 1)


@dataclass
class _Options:
    """The identities one board chooses among in one visit of the search."""

    padded: np.ndarray    # (n, 7) table rows of the channels in hop order
    grade: np.ndarray     # (n, k)
    gaps: np.ndarray      # (n, 7) ascending
    taken: np.ndarray     # (n,) 1: another board holds this radio address
    other: np.ndarray     # (n,) 1: not the board's present identity
    foreign: np.ndarray   # (n,) 1: the upper half is not the board's own


def _tick_sum(table: np.ndarray, padded: np.ndarray, position=None, anchor=None, rows=None) -> np.ndarray:
    """A [phase, tick, channel row] table summed over the seven ticks of an option.

    Without ``rows``: for every (phase, anchor, identity), flat in that order.
    """
    if rows is None:
        total = np.zeros((table.shape[0], HOPS, len(padded)), np.int16)
        for position in range(table.shape[0]):
            for anchor in range(HOPS):
                for tick in range(HOPS):
                    total[position, anchor] += table[position, tick][padded[:, (anchor + tick) % HOPS]]
        return total.reshape(-1)
    total = np.zeros(rows.size, np.int16)
    for tick in range(HOPS):
        total += table[position, tick, padded[rows, (anchor + tick) % HOPS]]
    return total


def _decided(options: _Options, tables: _Tables, clear: int, far: int, anchor: int | None,
             phase_position: int = -1) -> list:
    """What is decided, in its order.

    A leaf is ("id", f) with f(rows) per identity, ("tick", table) summed over the ticks
    of an option, or ("anchor", a).  A list is a block of meeting counts, which are
    mostly zero: the search first looks for options where the whole block is zero.
    """
    def identity(values: np.ndarray) -> tuple:
        return ("id", lambda rows: values[rows])

    def by_channel(table: np.ndarray, mhz: int) -> tuple:
        return ("id", lambda rows: table[options.padded[rows], mhz].sum(axis=-1, dtype=np.int32))

    def meetings(distances: Iterable[int]) -> list:
        blocks = []
        for mhz in distances:
            block = [("tick", tables.same[..., mhz]), ("tick", tables.next[..., mhz])]
            if mhz:
                block.append(by_channel(tables.free, mhz - 1))
            blocks.append(block)
        return blocks

    near = min(clear, far + 1)
    return ([identity(options.taken), meetings(range(near))]
            + [identity(options.grade[:, column]) for column in range(options.grade.shape[1])]
            # Beyond the critical 0..clear-1 range, optimise the worst
            # simultaneous distance before the next one, across the WHOLE
            # frequency band. Retry-window spacing is the next criterion.
            + [[("tick", tables.same[..., mhz]) for mhz in range(near, far + 1)]]
            + [[by_channel(tables.free, mhz) for mhz in range(max(0, near - 1), far + 1)]]
            + [[("tick", tables.next[..., mhz]) for mhz in range(near, far + 1)]]
            + [identity(-options.gaps[:, column].astype(np.int32)) for column in range(HOPS)]
            + [by_channel(tables.held, 0), by_channel(tables.held, 1), identity(options.other),
               ("anchor", -1 if anchor is None else anchor), ("phase", phase_position),
               identity(options.foreign)])


def _leaves(item) -> list:
    return [item] if isinstance(item, tuple) else [leaf for child in item for leaf in _leaves(child)]


def _values(leaves: Sequence[tuple], alive: np.ndarray, options: _Options, count: int) -> np.ndarray:
    """These columns added up, for the options ``alive`` (flat over phase, anchor, identity)."""
    rows, many = alive % count, alive.size > 2 * count
    total = np.zeros(alive.size, np.int32)
    tables = [data for kind, data in leaves if kind == "tick"]
    if tables:
        table = tables[0] if len(tables) == 1 else np.sum(tables, axis=0, dtype=np.int16)
        if many:
            total += _tick_sum(table, options.padded)[alive]
        else:
            total += _tick_sum(table, options.padded, alive // (HOPS * count), (alive // count) % HOPS, rows)
    for kind, data in leaves:
        if kind == "id":
            total += data(slice(None))[rows] if many else data(rows)
        elif kind == "anchor":
            total += (alive // count) % HOPS != data
        elif kind == "phase":
            total += alive // (count * HOPS) != data
    return total


def _narrow(item, alive: np.ndarray, options: _Options, count: int) -> np.ndarray:
    """Of ``alive``, the options that are smallest by this column or block of columns."""
    leaves = _leaves(item)
    if alive.size == 1 or not leaves:
        return alive
    values = _values(leaves, alive, options, count)
    if isinstance(item, tuple):
        return alive[values == values.min()]
    if values.min() == 0:  # some options meet nobody in the whole block
        return alive[values == 0]
    for child in item:
        alive = _narrow(child, alive, options, count)
    return alive


def _row(decided: list, option: int, options: _Options, count: int) -> tuple[int, ...]:
    # One option needs seven scalar lookups, not hundreds of one-element
    # survivor arrays and seven Python additions per histogram column.
    position, rest = divmod(option, HOPS * count)
    anchor, row = divmod(rest, count)
    ticks = np.arange(HOPS)
    channels = options.padded[row, (ticks + anchor) % HOPS]
    values = []
    for kind, data in _leaves(decided):
        if kind == "tick":
            value = data[position, ticks, channels].sum(dtype=np.int32)
        elif kind == "id":
            value = data(row)
        elif kind == "anchor":
            value = anchor != data
        elif kind == "phase":
            value = position != data
        else:
            raise AssertionError(f"unknown score column: {kind}")
        values.append(int(value))
    return tuple(values)


def _best(decided: list, options: _Options, phases: int, count: int,
          alive: np.ndarray | None = None) -> tuple[tuple[int, ...], int]:
    """The option that is smallest by everything decided, in its order: its row and its flat index."""
    if alive is None:
        alive = np.arange(phases * HOPS * count)
    for item in decided:
        alive = _narrow(item, alive, options, count)
    return _row(decided, int(alive[0]), options, count), int(alive[0])


# ---------------------------------------------------------------- the plan

def plan(boards: Sequence[Board], fixed: Sequence[Radio] = (), *, space: str = "base", clear: int = 3,
         far: int = PAD, floor: int = FLOOR_MHZ, keep: Iterable[str] = (), freeze: Iterable[str] = (),
         starts: int = 4, max_sweeps: int = 40, seed: int = 20261011,
         free_phases: bool = False, progress: Callable[[str], None] | None = None) -> dict:
    """Identity, anchor and phase for every board.

    ``keep``   boards whose identity stays (anchor and a free phase may still be chosen).
    ``freeze`` boards left exactly as they are; they need their present phase and anchor.
    ``starts`` the first search starts from the present state, the others from nothing.
    ``free_phases`` retains the observed phase as the baseline, but searches both phases.
    """
    boards = sorted(boards, key=lambda board: board.name)
    if not 1 <= len(boards) <= 64:
        raise ValueError("choose 1..64 CAT receivers")
    if not (0 <= clear <= far + 1 and 0 <= far <= PAD and 0 <= floor <= PAD):
        raise ValueError("invalid frequency-distance limits")
    if not 1 <= starts <= 16 or not 1 <= max_sweeps <= 100:
        raise ValueError("invalid search budget")
    names = [board.name for board in boards]
    if len(set(names)) != len(names) or set(names) & {radio.name for radio in fixed}:
        raise ValueError("every radio needs its own name")
    freeze = frozenset(freeze)
    keep = frozenset(keep) | freeze
    if keep - set(names):
        raise ValueError(f"keep or freeze names unknown boards: {sorted(keep - set(names))}")
    for board in boards:
        if (not board.name or not board.group
                or any(type(value) is not int or not 0 <= value <= 0xFFFFFFFF
                       for value in (board.physical_low, board.physical_high, board.present_low))
                or (board.anchor is not None and
                    (type(board.anchor) is not int or not 0 <= board.anchor < HOPS))):
            raise ValueError("invalid CAT identity, timing domain or anchor")
        if board.phase not in PHASES + (None,):
            raise ValueError(f"{board.name}: phase must be 0, 750 or free")
        if board.name in freeze and (board.phase is None or board.anchor is None):
            raise ValueError(f"{board.name}: a frozen board needs its present phase and anchor")

    # Per board: its present identity alone, then (unless it is kept) everything it may take.
    present = {board.name: identity_of(board, board.present_low) for board in boards}
    sets, marks = {}, {}
    for board in boards:
        if progress is not None:
            progress(f"Preparing the ID space: {board.name}")
        before = present[board.name]
        own = _ranked({"upper": np.array([board.present_low >> 16], np.uint32),
                       "index": np.array([before["table_index"]], np.int32),
                       "channels": np.array([before["channels"]], np.int16)}, floor)
        sets[board.name] = [own] if board.name in keep else [own, _identities(board, space, floor, progress)]
        marks[board.name] = [
            (((chosen["upper"] != own["upper"][0]) | (chosen["index"] != own["index"][0])).astype(np.int8),
             (chosen["upper"] != (board.physical_low >> 16)).astype(np.int8)) for chosen in sets[board.name]]

    def radio(board: Board, where: tuple[int, int, int, int]) -> dict:
        which, row, anchor, phase = where
        chosen = sets[board.name][which]
        return {"channels": chosen["channels"][row], "phase": phase, "anchor": anchor, "group": board.group,
                "address": (first_byte(board.physical_high), int(chosen["address"][row]))}

    still = [{"channels": item.channels, "phase": item.phase, "anchor": item.anchor, "group": item.group,
              "address": None} for item in fixed]

    def visit(board: Board, state: dict, search: bool = True) -> tuple:
        """The row of this board as it is in ``state``, its best row against the others there, and where that is."""
        others = [radio(other, state[other.name]) for other in boards
                  if other.name != board.name and other.name in state] + still
        phases = ((board.phase,) if board.phase is not None
                  and (not free_phases or board.name in freeze) else PHASES)
        tables = _Tables(phases, board.group, others, far)
        used = np.array([other["address"][1] for other in others
                         if other["address"] and other["address"][0] == first_byte(board.physical_high)], np.int64)
        now, found = None, []
        for which, chosen in enumerate(sets[board.name]):
            count = len(chosen["channels"])
            options = _Options(chosen["padded"], chosen["grade"], chosen["gaps"],
                               np.isin(chosen["address"], used).astype(np.int8), *marks[board.name][which])
            decided = _decided(options, tables, clear, far, board.anchor,
                               phases.index(board.phase) if board.phase in phases else -1)
            if board.name in state and state[board.name][0] == which:
                _, row, anchor, phase = state[board.name]
                now = _row(decided, (phases.index(phase) * HOPS + anchor) * count + row, options, count)
            if search:
                alive = None
                if count >= 10000:
                    if "index_by_channel" not in chosen:
                        chosen["index_by_channel"] = ChannelIndex(chosen["channels"], CHANNEL_MAX)
                    alive = chosen["index_by_channel"].screen(options, tables, clear, far, PAD)
                best, option = _best(decided, options, len(phases), count, alive)
                position, rest = divmod(option, HOPS * count)
                found.append((best, which, rest % count, rest // count, phases[position]))
        if not search:
            return now, None, None
        best, which, row, anchor, phase = min(found)
        return now, best, (which, row, anchor, phase)

    def settle(state: dict, order: Sequence[Board]) -> int:
        for sweep in range(1, max_sweeps + 1):
            if progress is not None:
                progress(f"Calculating the plan: search {start + 1}/{starts}, pass {sweep}")
            changed = False
            for board in order:
                now, best, where = visit(board, state)
                if now is None or best < now:
                    state[board.name], changed = where, True
            if not changed:
                return sweep
        return max_sweeps

    def worth(state: dict) -> tuple[int, ...]:
        rows = [visit(board, state, search=False)[0] for board in boards]
        return tuple(sum(column) for column in zip(*rows))

    generator = random.Random(seed)
    movable = [board for board in boards if board.name not in freeze]
    state, best_worth, sweeps = None, None, 0
    for start in range(max(1, starts)):
        trial = {board.name: (0, 0, board.anchor, board.phase) for board in boards if board.name in freeze}
        order = list(movable)
        if start == 0:
            trial.update({board.name: (0, 0, board.anchor or 0, board.phase if board.phase is not None else PHASES[0])
                          for board in movable})
        else:
            generator.shuffle(order)
        sweeps += settle(trial, order)
        value = worth(trial)
        if best_worth is None or value < best_worth:
            state, best_worth = trial, value

    choices, total, bound = [], [], []
    for board in boards:
        which, row, anchor, phase = state[board.name]
        chosen, before = sets[board.name][which], present[board.name]
        same = which == 0 or (int(chosen["upper"][row]) == board.present_low >> 16
                              and int(chosen["index"][row]) == before["table_index"])
        raw_low = board.present_low if same else raw_low_of(board, chosen["upper"][row], chosen["index"][row])
        identity = identity_of(board, raw_low)
        if tuple(identity["channels"]) != tuple(int(value) for value in chosen["channels"][row]):
            raise AssertionError(f"{board.name}: array generator and firmware translation disagree")
        total.append(chosen["grade"][row])
        bound.append(min(tuple(int(value) for value in item["grade"][0]) for item in sets[board.name]))
        choices.append({
            "name": board.name, "raw_low": identity["raw_low"], "raw_high": identity["raw_high"],
            "device_id": identity["device_id"], "watchman_id": identity["watchman_id"],
            "table_index": identity["table_index"], "channels": list(identity["channels"]),
            "phase": phase, "anchor": anchor, "group": board.group,
            "consecutive_gaps_mhz": identity["gaps"], "closest_consecutive_mhz": min(identity["gaps"]),
            "closest_consecutive_before_mhz": min(before["gaps"]),
            "largest_possible_gap_mhz": None if board.name in keep else int(sets[board.name][1]["gaps"][:, 0].max()),
            "identities_searched": 1 if board.name in keep else sets[board.name][1]["searched"],
            "changes_identity": identity["raw_low"] != board.present_low,
            "changes_upper_half": (identity["raw_low"] >> 16) != (board.physical_low >> 16),
            "changes_anchor": board.anchor is not None and anchor != board.anchor,
            "changes_phase": board.phase is not None and phase != board.phase})
    if len({radio_id_from_watchman_id(int(choice["watchman_id"], 16)) for choice in choices}) != len(choices):
        raise AssertionError("two boards were given one radio address")
    radios = [Radio(choice["name"], tuple(choice["channels"]), choice["phase"], choice["anchor"], choice["group"])
              for choice in choices]
    before = [Radio(board.name, tuple(present[board.name]["channels"]), board.phase, board.anchor, board.group)
              for board in boards]
    near, unavoidable = closeness(radios, fixed, far), closeness([r for r in radios if r.name in freeze], fixed, far)
    excess = [near[key][mhz] - unavoidable[key][mhz]
              for mhz in range(min(clear, far + 1)) for key in ("same_tick_by_mhz", "neighbour_tick_by_mhz")]
    return {"method": "watchman_spread_plan", "space": space, "clear_mhz": clear, "clear_reached": not any(excess),
            "meetings_closer_than_clear": excess, "far_mhz": far, "floor_mhz": floor,
            "grade_columns": ["consecutive gap under the floor"],
            "grades_added_up": [int(value) for value in np.sum(total, axis=0)],
            "grades_best_possible": [int(value) for value in np.sum(bound, axis=0)],
            "kept": sorted(keep - freeze), "frozen": sorted(freeze),
            "starts": starts, "sweeps": sweeps, "seed": seed,
            "closeness_before": closeness(before, fixed, far), "closeness_after": near,
            "closeness_frozen": unavoidable, "choices": choices,
            "fixed": [{"name": item.name, "channels": list(item.channels), "phase": item.phase,
                       "anchor": item.anchor, "group": item.group} for item in fixed],
            "notice": "Planning only: arithmetic on the channel generator. A new identity needs the tracker "
                      "paired again; the gain has to be measured on the bench."}


def closeness(radios: Sequence[Radio], fixed: Sequence[Radio] = (), far: int = 12) -> dict:
    """How near the radios come to each other: per distance, meetings in a hop cycle."""
    same, nxt, free = [0] * (far + 1), [0] * (far + 1), [0] * (far + 1)
    everyone = list(radios) + list(fixed)
    for first_index, first in enumerate(everyone):
        for second in everyone[first_index + 1:]:
            if first in fixed and second in fixed:
                continue
            other = {"channels": second.channels, "phase": second.phase, "anchor": second.anchor,
                     "group": second.group}
            locked = first.phase is not None and first.anchor is not None
            costs = option_costs(np.array([first.channels]), (first.phase,) if locked else (None,), first.group,
                                 [other], far)
            anchor = first.anchor if locked else 0
            for mhz in range(far + 1):
                same[mhz] += int(costs["same"][0, 0, anchor, mhz])
                nxt[mhz] += int(costs["next"][0, 0, anchor, mhz])
                free[mhz] += int(costs["free"][0, mhz])

    def nearest(counts: list[int]) -> int | None:
        return next((mhz for mhz, count in enumerate(counts) if count), None)

    return {"same_tick_by_mhz": same, "neighbour_tick_by_mhz": nxt, "no_common_tick_by_mhz": free,
            "nearest_same_tick_mhz": nearest(same), "nearest_neighbour_tick_mhz": nearest(nxt),
            "nearest_no_common_tick_mhz": nearest(free),
            "note": f"None: nothing within {far} MHz"}


# ---------------------------------------------------------------- command line

def load_fleet(path: Path) -> tuple[list[Board], list[Radio]]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    boards = []
    for row in data.get("managed", []):
        physical, device = row["physical_uid"], row.get("device_id") or row["physical_uid"]
        if device[:8].upper() != physical[:8].upper():
            raise ValueError(f"{row['name']}: the high raw word differs from the board's own")
        boards.append(Board(name=row["name"], physical_high=int(physical[:8], 16),
                            physical_low=int(physical[8:], 16), raw_low=int(device[8:], 16),
                            phase=row.get("phase"), anchor=row.get("anchor"), group=row.get("group", "usb")))
    fixed = []
    for row in data.get("fixed", []):
        if isinstance(row, str):  # known only by its USB serial, e.g. 033DA3198E-CAT: taken as free running
            fixed.append(Radio(row, channels_from_watchman_id(row.split("-")[0])))
        else:
            fixed.append(Radio(row["name"], tuple(row["channels"]), row.get("phase"), row.get("anchor"),
                               row.get("group", "usb")))
    return boards, fixed


def describe(result: dict) -> str:
    lines = []
    for choice in result["choices"]:
        marks = [text for text, flag in (("new identity", choice["changes_identity"]),
                                         ("new anchor", choice["changes_anchor"]),
                                         ("new phase", choice["changes_phase"])) if flag]
        lines.append(f"{choice['name']}  {choice['watchman_id']}  phase {choice['phase']:>3} anchor {choice['anchor']}"
                     f"  channels {choice['channels']}  gaps {choice['consecutive_gaps_mhz']}"
                     f"  closest {choice['closest_consecutive_before_mhz']} -> {choice['closest_consecutive_mhz']}"
                     f" (largest possible {choice['largest_possible_gap_mhz']})"
                     f"  {', '.join(marks) or 'unchanged'}")
    lines.append(f"clear of each other by {result['clear_mhz']} MHz: {result['clear_reached']} "
                 f"(meetings closer than that, same and neighbour tick per MHz: {result['meetings_closer_than_clear']}); "
                 f"{result['grade_columns']} over all boards {result['grades_added_up']}, "
                 f"with every board at its best {result['grades_best_possible']}")
    for label in ("closeness_before", "closeness_after"):
        item = result[label]
        lines.append(f"{label}: nearest same tick {item['nearest_same_tick_mhz']} MHz, neighbour tick "
                     f"{item['nearest_neighbour_tick_mhz']} MHz, no common tick {item['nearest_no_common_tick_mhz']} MHz")
        lines.append(f"    same tick by MHz      {item['same_tick_by_mhz']}")
        lines.append(f"    neighbour tick by MHz {item['neighbour_tick_by_mhz']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    import argparse  # CLI only; excluded from the packaged Coordinator runtime.

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fleet", type=Path, required=True,
                        help='JSON: {"managed": [{"name", "physical_uid", "device_id", "phase", "anchor", "group"}], '
                             '"fixed": ["033DA3198E-CAT", {"name", "channels", "phase", "anchor", "group"}]}')
    parser.add_argument("--space", choices=SPACES, default="base")
    parser.add_argument("--clear", type=int, default=3, help="no two pairs closer than this in a shared tick")
    parser.add_argument("--floor", type=int, default=FLOOR_MHZ, help="consecutive hops at least this far apart")
    parser.add_argument("--far", type=int, default=PAD)
    parser.add_argument("--keep", nargs="*", default=[], help="boards whose identity stays")
    parser.add_argument("--freeze", nargs="*", default=[], help="boards left exactly as they are")
    parser.add_argument("--starts", type=int, default=4)
    parser.add_argument("--free-phases", action="store_true")
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args(argv)
    boards, fixed = load_fleet(arguments.fleet)
    result = plan(boards, fixed, space=arguments.space, clear=arguments.clear, floor=arguments.floor,
                  far=arguments.far, keep=arguments.keep, freeze=arguments.freeze, starts=arguments.starts,
                  free_phases=arguments.free_phases)
    if arguments.output:
        arguments.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(describe(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
