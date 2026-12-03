#!/usr/bin/env python3
"""SOF phases, hop anchors and identities for the selected dongles, for the steadiest links.

Offline only: nothing here talks to a device.  Only the selected dongles are planned
(the owner, 2026-10-21): a dongle without a tracker sends nothing, and one that gets a
tracker is selected together with the others.

What the plan rests on, measured on the bench:

1. Two SOF phases.  Seven pairs, 2026-10-21, eight windows of 600 s in the order
   A-B-B-A-B-A-A-B (Watchman Custom Firmware, docs/PHASE_AB_20261021_RU.md): phases 0 and
   750 us lost 0.139 % of the IMU samples, everybody in phase 0 lost 15.3 %.  So the split
   is a rule, not a score: the dongles of one SOF clock are divided between the two phases
   as evenly as their number allows, and every one of them gets a phase and an anchor.  A
   dongle left without a hop plan drifts to whatever hop position it boots into; on
   2026-10-21 one did, landed 1 MHz from another of its phase in the same tick, and both
   received nothing on that hop for two minutes.
2. Nobody of the same phase closer than ``clear`` (3) MHz in a tick they share: the case
   above, and Nordic's selectivity for the 1 Mbit/s mode the link uses (nRF52840 PS, RADIO,
   RX selectivity): 2 MHz -19 dB, 3 MHz -38 dB, 6 MHz and more -50 dB.
3. A tracker loses an IMU sample when two ticks in a row fail
   (analysis/link_review_20261011).  The ticks of a dongle that still meet somebody -- of
   its phase closer than ``near``, of the other phase closer than ``clear`` -- are kept
   apart instead of next to each other in its hop cycle.
4. Nothing is looked at past ``near`` (6) MHz.  The selectivity table is flat there, and a
   tracker that repeated every packet on one hop kept doing so with nobody within 11 MHz of
   that tick (DEAD996B066E, 2026-10-21): what was left was the pair, not the neighbour.

A new identity needs the tracker paired again; a new anchor or phase restarts the link,
and a fresh link sometimes ran at half its packets for minutes (2026-10-21).  So a dongle
takes a new identity only for a radio address another one has, a meeting closer than
``clear`` in a shared tick or a consecutive gap under the floor, and keeps its anchor and phase unless the change removes
a meeting or a pair of neighbouring risky ticks.

What is decided, most important first (the columns of the score, ``levels()``):

   0. no two dongles on one radio address;
   1. meetings of the same phase in a shared tick at 0, 1, 2 MHz;
   2. a consecutive hop gap under the floor (23 MHz, one Wi-Fi channel cannot cover two
      hops in a row); only a present identity can have one, the catalogue has none;
   3. a new identity;
   4. meetings of the other phase in overlapping ticks at 0, 1, 2 MHz, and of a dongle on
      another SOF clock one MHz further (it is on any of its channels one tick in seven;
      that weighting is a judgement, kept from watchman_spread_plan);
   5. neighbouring ticks of a dongle that are both risky;
   6. a changed anchor or phase;
   7. the same phase at 3, 4, 5 MHz;
   8. the other phase and other clocks at 3, 4, 5 MHz;
   9. consecutive hop gaps as large as they go (it decides between new identities only);
  10. a new identity outside the board's own upper half of the low raw word.

The score of the plan is the columns of every dongle added up; a meeting counts for both
dongles.  The identities, their channels and the raw DeviceID words come from
watchman_spread_plan (Valve's table, the shipped catalogue of every identity that keeps the
floor, the audited translation); this module only searches:

* phases and anchors with the identities fixed (``_Engine``): every balanced split of each
  SOF clock (seeded splits when a clock has more than ``SPLIT_LIMIT``), anchors settled by
  descents from the present anchors and from seeded ones, each followed by the best of the
  seven common shifts of the clock's anchors (a common shift changes no meeting, only who
  stays on the present anchor), then phases swapped between pairs.  Every two dongles are looked up once for every phase and anchor of both, so a
  plan is scored by table look-ups, and a move is taken only when the plan's score drops.
* identities (``_Scorer``): a dongle looks through the catalogue only when its present
  identity cannot be free of points 0-2 where the others are, and keeps the identity found
  only when the plan's score drops.

Both orders are run, identities first and phases first, and the better plan is kept.  The
result is a local optimum of the score: arithmetic on the channel generator, whose gain
has to be measured on the air.
"""

from __future__ import annotations

import itertools
import random
from math import comb
from typing import Callable, Iterable, Sequence

import numpy as np

import watchman_spread_plan as spread
from watchman_channels import CHANNEL_MAX, radio_id_from_watchman_id
from watchman_spread_plan import FLOOR_MHZ, HOPS, PHASES, SPACES, Board, Radio

CLEAR_MHZ = 3       # point 2: no meeting closer than this in a shared tick
NEAR_MHZ = 6        # point 4: nothing is looked at from here on
SPLIT_LIMIT = 512   # splits of one clock tried one by one; past it, seeded ones
SPLIT_SAMPLES = 48
ORDERS = ("identities first", "phases first")
_TICK = np.arange(HOPS)
_AT = (_TICK[:, None] + _TICK[None, :]) % HOPS      # [anchor, tick] -> hop
_BITS = 1 << _TICK
# Risky ticks as bits -> how many of them are risky together with the next tick (the last wraps).
_NEIGHBOURING = np.array([bin(mask & ((mask >> 1) | ((mask & 1) << (HOPS - 1)))).count("1")
                          for mask in range(1 << HOPS)], np.int32)

__all__ = ["Board", "Radio", "levels", "plan", "describe", "CLEAR_MHZ", "NEAR_MHZ"]


def __getattr__(name: str):
    # The coordinator's cold-start check reads the catalogue watchman_spread_plan loaded.
    if name == "_CATALOG":
        return spread._CATALOG
    raise AttributeError(name)


def levels(clear: int = CLEAR_MHZ, near: int = NEAR_MHZ) -> tuple[str, ...]:
    """The names of the score columns, in their order."""
    return (("address",) + tuple(f"same_{mhz}" for mhz in range(clear)) + ("floor", "new_identity")
            + tuple(f"other_{mhz}" for mhz in range(clear)) + ("neighbouring_risky_ticks", "relink")
            + tuple(f"same_{mhz}" for mhz in range(clear, near))
            + tuple(f"other_{mhz}" for mhz in range(clear, near))
            + tuple(f"gap_{rank}" for rank in range(HOPS)) + ("foreign_upper",))


def _shares(group: str, other: dict) -> bool:
    """A radio of this SOF clock with a phase and an anchor: its ticks are ours."""
    return other["phase"] is not None and other["anchor"] is not None and other["group"] == group


def _ticks(radio: dict) -> np.ndarray:
    """Its channel at ticks 0..6: tick t is on hop anchor + t."""
    return np.asarray(radio["channels"], dtype=np.intp)[(radio["anchor"] + _TICK) % HOPS]


def _meets(ours: np.ndarray, phase: int, theirs: np.ndarray, their_phase: int,
           near: int, clear: int) -> np.ndarray:
    """At which of our ticks (channels at ticks, (..., 7)) a radio of our clock makes the tick risky.

    Phase 750 runs half a tick late: its tick t overlaps ticks t and t + 1 of phase 0.
    """
    if phase == their_phase:
        return np.abs(ours - theirs) < near
    beside = np.roll(theirs, 1 if phase == 0 else -1, axis=-1)
    return (np.abs(ours - theirs) < clear) | (np.abs(ours - beside) < clear)


def _histogram(distance: np.ndarray, near: int) -> np.ndarray:
    """(..., k) distances -> (..., near): how many are 0, 1, ..., near - 1 MHz."""
    distance = np.abs(distance)
    return np.stack([(distance == mhz).sum(axis=-1) for mhz in range(near)], axis=-1)


def _pair(ours: np.ndarray, phase: int, theirs: np.ndarray, their_phase: int,
          near: int, clear: int) -> tuple[np.ndarray, np.ndarray]:
    """Two radios of one clock, channels at ticks for every anchor ((A, 7) and (B, 7)).

    Returns their meetings by MHz, (A, B, 2 * near), the same phase in the first ``near``
    columns and the other phase in the rest, and our ticks they make risky, (A, B) bits.
    """
    counts = np.zeros((ours.shape[0], theirs.shape[0], 2 * near), np.int16)
    mine = ours[:, None, :]
    if phase == their_phase:
        distance = mine - theirs[None]
        counts[..., :near] = _histogram(distance, near)
    else:
        beside = np.roll(theirs, 1 if phase == 0 else -1, axis=-1)
        distance = np.concatenate([mine - theirs[None], mine - beside[None]], axis=-1)
        counts[..., near:] = _histogram(distance, near)
    risky = _meets(mine, phase, theirs[None], their_phase, near, clear)
    return counts, (risky * _BITS).sum(axis=-1).astype(np.int16)


# ---------------------------------------------------------------- one dongle among the others

class _Scorer:
    """Where the others are, as one dongle of one phase sees them, and the score of its options.

    The columns of ``levels()`` for one dongle; the neighbouring risky ticks of the dongles of
    its clock are counted for all of them, so that its best option is best for the plan.
    Tables are indexed by channel + ``near``: ``same`` and ``other`` [tick, row, MHz] for
    radios of this clock, ``free`` [row, MHz] for radios of another one.
    """

    def __init__(self, phase: int, group: str, present: tuple, others: Sequence[dict],
                 peers: Sequence[tuple], used: np.ndarray, near: int, clear: int, own_only: bool = False):
        self.phase, self.present, self.near, self.clear = phase, present, near, clear
        self.peers, self.used, self.own_only = peers, used, own_only
        width = CHANNEL_MAX + 1 + 2 * near
        offsets = np.arange(1 - near, near)
        distance = np.abs(offsets)[None, :]
        self.same = np.zeros((HOPS, width, near), np.int16)
        self.other = np.zeros_like(self.same)
        self.free = np.zeros((width, near), np.int16)
        for radio in others:
            theirs = np.asarray(radio["channels"], np.intp) + near
            if not _shares(group, radio):
                np.add.at(self.free, (theirs[:, None] + offsets, distance), 1)
                continue
            at = theirs[(radio["anchor"] + _TICK) % HOPS]
            if radio["phase"] == phase:
                np.add.at(self.same, (_TICK[:, None], at[:, None] + offsets, distance), 1)
            else:
                for where in (at, np.roll(at, 1 if phase == 0 else -1)):
                    np.add.at(self.other, (_TICK[:, None], where[:, None] + offsets, distance), 1)
        # [tick, row]: a meeting of point 1 there, one of point 4 there, and a risky tick there;
        # [row]: a radio of another clock close enough for point 4.
        self.blocked = self.same[:, :, :clear].sum(axis=2) > 0
        self.crossed = self.other[:, :, :clear].sum(axis=2) > 0
        self.loose = self.free[:, :clear - 1].sum(axis=1) > 0
        self.risky = (self.same.sum(axis=2) > 0) | (self.other[:, :, :clear].sum(axis=2) > 0)
        # Anything counted at all, up to ``near``: a row free of it ties on every column before the gaps.
        self.heard = (self.same.sum(axis=2) > 0) | (self.other.sum(axis=2) > 0)
        self.heard_free = self.free[:, :near - 1].sum(axis=1) > 0
        self.order = (self._address, self._same_close, self._floor, self._new_identity, self._other_close,
                      self._neighbouring, self._relink, self._same_far, self._other_far, self._gaps,
                      self._foreign)

    # Each column function returns a list of (m,) arrays for the options (rows, anchors).

    def _tick_sum(self, table: np.ndarray, ticks: np.ndarray, distances: range) -> np.ndarray:
        wanted = np.array(distances, dtype=np.intp)[None, :]
        total = np.zeros((ticks.shape[0], len(distances)), np.int32)
        for tick in range(HOPS):
            total += table[tick][ticks[:, tick, None] + self.near, wanted]
        return total

    def _free_sum(self, chosen: dict, rows: np.ndarray, distances: range) -> np.ndarray:
        wanted = np.array(distances, dtype=np.intp)[None, :]
        total = np.zeros((rows.size, len(distances)), np.int32)
        if not len(distances):
            return total
        hops = chosen["channels"][rows].astype(np.intp) + self.near
        for hop in range(HOPS):
            total += self.free[hops[:, hop, None], wanted]
        return total

    def _address(self, chosen, rows, anchors, ticks):
        return [np.isin(chosen["address"][rows], self.used).astype(np.int32)]

    def _same_close(self, chosen, rows, anchors, ticks):
        found = self._tick_sum(self.same, ticks, range(self.clear))
        return [found[:, mhz] for mhz in range(self.clear)]

    def _floor(self, chosen, rows, anchors, ticks):
        return [chosen["grade"][rows, 0].astype(np.int32)]

    def _new_identity(self, chosen, rows, anchors, ticks):
        return [chosen["other"][rows].astype(np.int32)]

    def _other_close(self, chosen, rows, anchors, ticks):
        found = self._tick_sum(self.other, ticks, range(self.clear))
        free = self._free_sum(chosen, rows, range(self.clear - 1))
        return [found[:, 0]] + [found[:, mhz] + free[:, mhz - 1] for mhz in range(1, self.clear)]

    def _neighbouring(self, chosen, rows, anchors, ticks):
        total = _NEIGHBOURING[(self.risky[_TICK, ticks + self.near] * _BITS).sum(axis=1)]
        if not self.own_only:
            for theirs, their_phase, base in self.peers:
                risky = base | _meets(theirs[None, :], their_phase, ticks, self.phase, self.near, self.clear)
                total = total + _NEIGHBOURING[(risky * _BITS).sum(axis=1)]
        return [total]

    def _relink(self, chosen, rows, anchors, ticks):
        phase, anchor = self.present
        if phase is None or anchor is None:
            return [np.ones(rows.size, np.int32)]
        return [((anchors != anchor) | (self.phase != phase)).astype(np.int32)]

    def _same_far(self, chosen, rows, anchors, ticks):
        found = self._tick_sum(self.same, ticks, range(self.clear, self.near))
        return [found[:, column] for column in range(found.shape[1])]

    def _other_far(self, chosen, rows, anchors, ticks):
        found = self._tick_sum(self.other, ticks, range(self.clear, self.near))
        free = self._free_sum(chosen, rows, range(self.clear - 1, self.near - 1))
        return [found[:, column] + free[:, column] for column in range(found.shape[1])]

    def _gaps(self, chosen, rows, anchors, ticks):
        gaps = chosen["gaps"][rows].astype(np.int32)
        return [-gaps[:, rank] for rank in range(HOPS)]

    def _foreign(self, chosen, rows, anchors, ticks):
        return [chosen["foreign"][rows].astype(np.int32)]

    def best(self, chosen: dict, rows: np.ndarray, anchors: np.ndarray) -> tuple[int, int]:
        """Of these options, the smallest by every column in order; ties to the first given."""
        ticks = _at_ticks(chosen["channels"], rows, anchors)
        for column in self.order:
            if rows.size == 1:
                break
            values = column(chosen, rows, anchors, ticks)
            for position in range(len(values)):
                keep = values[position] == values[position].min()
                if not keep.all():
                    rows, anchors, ticks = rows[keep], anchors[keep], ticks[keep]
                    values = [value[keep] if later > position else value for later, value in enumerate(values)]
                if rows.size == 1:
                    break
        return int(rows[0]), int(anchors[0])

    def score(self, chosen: dict, row: int, anchor: int) -> tuple[int, ...]:
        rows, anchors = np.array([row]), np.array([anchor])
        ticks = _at_ticks(chosen["channels"], rows, anchors)
        return tuple(int(value[0]) for column in self.order for value in column(chosen, rows, anchors, ticks))


def _at_ticks(channels: np.ndarray, rows: np.ndarray, anchors: np.ndarray) -> np.ndarray:
    """(m, 7): the channel of each option at ticks 0..6."""
    return channels[rows[:, None], (anchors[:, None] + _TICK) % HOPS].astype(np.intp)


# ---------------------------------------------------------------- the plan for any phases and anchors

class _Engine:
    """The plan's score for any phases and anchors, the identities fixed.

    ``meetings[i, j, phase of i, anchor of i, phase of j, anchor of j]`` counts the meetings of
    dongles i and j of one clock by MHz (the same phase in the first ``near`` columns, the
    other phase in the rest), ``risky`` the ticks of i that j makes risky, one bit per tick.
    ``alone`` and ``alone_risky`` hold what the fixed radios add, the rest depends on the
    identities only.  Phases are indices into PHASES.  It counts what _Scorer counts.
    """

    def __init__(self, planner: "_Planner", identities: tuple):
        boards, near = planner.boards, planner.near
        count = len(boards)
        self.planner, self.identities, self.near, self.clear = planner, identities, near, planner.clear
        self.meetings = np.zeros((count, count, 2, HOPS, 2, HOPS, 2 * near), np.int16)
        self.risky = np.zeros((count, count, 2, HOPS, 2, HOPS), np.int16)
        self.alone = np.zeros((count, 2, HOPS, 2 * near), np.int32)
        self.alone_risky = np.zeros((count, 2, HOPS), np.int16)
        self.channels = [planner.sets[board.name][which]["channels"][row].astype(np.intp)
                         for board, (which, row) in zip(boards, identities)]
        for first in range(count):
            self._fill(first, range(first + 1, count))
        self._constants()
        self.first, self.second = (index.reshape(-1) for index in np.meshgrid(range(count), range(count),
                                                                                 indexing="ij"))
        self.present_phase = np.array([-1 if board.phase is None else PHASES.index(board.phase)
                                       for board in boards])
        self.present_anchor = np.array([-1 if board.anchor is None else board.anchor for board in boards])

    def _fill(self, first: int, others: Iterable[int] | None = None) -> None:
        """The entries of ``first`` against the others, both ways, and against the fixed radios."""
        planner, near, clear, boards = self.planner, self.near, self.clear, self.planner.boards
        mine = self.channels[first]
        others = [number for number in (range(len(boards)) if others is None else others) if number != first]
        for second in others:
            theirs = self.channels[second]
            if boards[first].group != boards[second].group:
                continue
            for one, two in itertools.product(range(2), repeat=2):
                counts, risky = _pair(mine[_AT], PHASES[one], theirs[_AT], PHASES[two], near, clear)
                self.meetings[first, second, one, :, two] = counts
                self.risky[first, second, one, :, two] = risky
                counts, risky = _pair(theirs[_AT], PHASES[two], mine[_AT], PHASES[one], near, clear)
                self.meetings[second, first, two, :, one] = counts
                self.risky[second, first, two, :, one] = risky
        self.alone[first], self.alone_risky[first] = 0, 0
        for radio in planner.still:
            if _shares(boards[first].group, radio):
                for one in range(2):
                    counts, risky = _pair(mine[_AT], PHASES[one], _ticks(radio)[None], radio["phase"], near, clear)
                    self.alone[first, one] += counts[:, 0]
                    self.alone_risky[first, one] |= risky[:, 0]

    def _constants(self) -> None:
        """Everything that depends on the identities only, added up."""
        planner, boards, near = self.planner, self.planner.boards, self.near
        chosen = [planner.sets[board.name][which] for board, (which, _) in zip(boards, self.identities)]
        rows = [row for _, row in self.identities]
        free = np.zeros(near, np.int64)
        for first, board in enumerate(boards):
            mine = self.channels[first]
            for second, other in enumerate(boards):
                if second != first and other.group != board.group:
                    free += _histogram(mine[:, None] - self.channels[second][None, :], near).sum(axis=0)
            for radio in planner.still:
                if not _shares(board.group, radio):
                    free += _histogram(mine[:, None] - np.asarray(radio["channels"])[None, :], near).sum(axis=0)
        addresses = [(spread.first_byte(board.physical_high), int(chosen[number]["address"][rows[number]]))
                     for number, board in enumerate(boards)]
        self.taken = sum(addresses.count(address) > 1 for address in addresses)
        self.floor = sum(int(chosen[number]["grade"][rows[number], 0]) for number in range(len(boards)))
        self.new = sum(int(chosen[number]["other"][rows[number]]) for number in range(len(boards)))
        self.gaps = [-sum(int(chosen[number]["gaps"][rows[number], rank]) for number in range(len(boards)))
                     for rank in range(HOPS)]
        self.foreign = sum(int(chosen[number]["foreign"][rows[number]]) for number in range(len(boards)))
        self.free_meetings = free

    def changed(self, number: int, identity: tuple) -> "_Engine":
        """The same plan with dongle ``number`` on another identity."""
        engine = object.__new__(_Engine)
        engine.__dict__.update(self.__dict__)
        engine.identities = self.identities[:number] + (identity,) + self.identities[number + 1:]
        for name in ("meetings", "risky", "alone", "alone_risky"):
            setattr(engine, name, getattr(self, name).copy())
        engine.channels = list(self.channels)
        which, row = identity
        engine.channels[number] = self.planner.sets[self.planner.boards[number].name][which]["channels"][row] \
            .astype(np.intp)
        engine._fill(number)
        engine._constants()
        return engine

    def worth(self, phases: np.ndarray, anchors: np.ndarray) -> list[tuple[int, ...]]:
        """(m, n) phase indices and anchors -> the plan's score of each of the m."""
        first, second, near, clear = self.first, self.second, self.near, self.clear
        count = len(self.channels)
        everyone = np.arange(count)
        index = (first, second, phases[:, first], anchors[:, first], phases[:, second], anchors[:, second])
        totals = self.meetings[index].sum(axis=1, dtype=np.int64) \
            + self.alone[everyone, phases, anchors].sum(axis=1)
        risky = np.bitwise_or.reduce(self.risky[index].reshape(len(phases), count, count), axis=2) \
            | self.alone_risky[everyone, phases, anchors]
        neighbouring = _NEIGHBOURING[risky].sum(axis=1)
        relink = ((phases != self.present_phase) | (anchors != self.present_anchor)).sum(axis=1)
        same, other = totals[:, :near], totals[:, near:].copy()
        other[:, 1:] += self.free_meetings[:near - 1]
        size = len(phases)
        columns = np.column_stack([np.full(size, self.taken), same[:, :clear], np.full(size, self.floor),
                                   np.full(size, self.new), other[:, :clear], neighbouring, relink,
                                   same[:, clear:], other[:, clear:], np.tile(self.gaps, (size, 1)),
                                   np.full(size, self.foreign)])
        return [tuple(row) for row in columns.tolist()]


# ---------------------------------------------------------------- the search

class PlanProgress(str):
    """A progress line that also says what share of the search is finished.

    ``done`` is that share and ``goal`` the share after the step that starts now.
    A round that turns out not to be needed moves the next ``done`` ahead.
    """

    done: float
    goal: float

    def __new__(cls, text: str, done: float, goal: float) -> "PlanProgress":
        line = super().__new__(cls, text)
        line.done, line.goal = done, goal
        return line


# What the parts of the search cost, measured against one pass over the
# identities of every dongle. Used for progress only.
ROUNDS = 4
SPLIT_SHARE, SWAP_SHARE = 0.4, 0.05
ORDER_SHARE = ROUNDS * (SPLIT_SHARE + 1.0) + ROUNDS * (SWAP_SHARE + 1.0)
WHOLE_SHARE = 1.0 + len(ORDERS) * ORDER_SHARE


class _Planner:
    def __init__(self, boards: Sequence[Board], fixed: Sequence[Radio], space: str, clear: int, near: int,
                 floor: int, keep: frozenset, freeze: frozenset, starts: int, max_sweeps: int, seed: int,
                 progress: Callable[[str], None] | None):
        self.boards, self.fixed, self.space = list(boards), list(fixed), space
        self.clear, self.near, self.floor = clear, near, floor
        self.keep, self.freeze, self.starts, self.max_sweeps = keep, freeze, starts, max_sweeps
        self.seed, self.progress = seed, progress
        self.finished, self.step = 0.0, 0.0
        self.by_name = {board.name: board for board in self.boards}
        self.position = {board.name: number for number, board in enumerate(self.boards)}
        self.present = {board.name: spread.identity_of(board, board.present_low) for board in self.boards}
        self.sets: dict[str, list[dict]] = {}
        for board in self.boards:
            before = self.present[board.name]
            own = spread._ranked({"upper": np.array([board.present_low >> 16], np.uint32),
                                  "index": np.array([before["table_index"]], np.int32),
                                  "channels": np.array([before["channels"]], np.int16)}, floor)
            self.sets[board.name] = [self._marked(board, own, own)]
        self.hops: dict[int, np.ndarray] = {}
        for board in self.boards:
            # Loaded up front as watchman_spread_plan does (the coordinator's cold start relies on it);
            # searched only when the present identity is not enough.
            self.catalogue(board)
        self.groups: dict[str, list[Board]] = {}
        for board in self.boards:
            self.groups.setdefault(board.group, []).append(board)
        self.still = [{"name": item.name, "channels": item.channels, "phase": item.phase, "anchor": item.anchor,
                       "group": item.group, "address": None} for item in self.fixed]
        self.engines: dict[tuple, _Engine] = {}
        self.candidates: dict[tuple, tuple] = {}
        self.order_used = None

    def _say(self, text: str) -> None:
        if self.progress is not None:
            self.progress(PlanProgress(text, min(1.0, self.finished / WHOLE_SHARE),
                                       min(1.0, (self.finished + self.step) / WHOLE_SHARE)))

    def _begin(self, text: str, step: float) -> None:
        """The step before this one is finished."""
        self.finished += self.step
        self.step = step
        self._say(text)

    def _reach(self, share: float) -> None:
        """Everything up to here is finished, rounds that were not needed included."""
        self.finished, self.step = share, 0.0

    @staticmethod
    def _marked(board: Board, found: dict, own: dict) -> dict:
        """The arrays of one identity set with what marks an identity as new or foreign."""
        other = (found["upper"] != own["upper"][0]) | (found["index"] != own["index"][0])
        return {"channels": found["channels"], "grade": found["grade"], "gaps": found["gaps"],
                "address": found["address"], "upper": found["upper"], "index": found["index"],
                "other": other.astype(np.int8),
                "foreign": (other & (found["upper"] != (board.physical_low >> 16))).astype(np.int8)}

    def catalogue(self, board: Board) -> dict | None:
        """Every identity the board may take, loaded on first use; None when its identity stays."""
        if board.name in self.keep:
            return None
        if len(self.sets[board.name]) == 1:
            self._say(f"Finding allowed IDs: {board.name}")
            found = spread._identities(board, self.space, self.floor, self.progress)
            self.sets[board.name].append(self._marked(board, found, self.sets[board.name][0]))
            self.sets[board.name][1]["searched"] = found["searched"]
        return self.sets[board.name][1]

    # -- a state is name -> (identity set, row, anchor, phase in us); the engine takes arrays

    def arrays(self, state: dict) -> tuple[tuple, np.ndarray, np.ndarray]:
        identities = tuple(state[board.name][:2] for board in self.boards)
        phases = np.array([PHASES.index(state[board.name][3]) for board in self.boards], np.intp)
        anchors = np.array([state[board.name][2] for board in self.boards], np.intp)
        return identities, phases, anchors

    def state_of(self, identities: tuple, phases: np.ndarray, anchors: np.ndarray) -> dict:
        return {board.name: (identities[number][0], identities[number][1], int(anchors[number]),
                             PHASES[int(phases[number])]) for number, board in enumerate(self.boards)}

    def engine(self, identities: tuple, near: _Engine | None = None) -> _Engine:
        if identities not in self.engines:
            if len(self.engines) >= 16:
                self.engines.pop(next(iter(self.engines)))
            differ = [] if near is None else [number for number, (one, two)
                                              in enumerate(zip(near.identities, identities)) if one != two]
            self.engines[identities] = (near.changed(differ[0], identities[differ[0]]) if len(differ) == 1
                                        else _Engine(self, identities))
        return self.engines[identities]

    def worth(self, state: dict) -> tuple[int, ...]:
        """The plan's score."""
        identities, phases, anchors = self.arrays(state)
        return self.engine(identities).worth(phases[None], anchors[None])[0]

    def worth_by_dongle(self, state: dict) -> tuple[int, ...]:
        """worth() counted a second way, dongle by dongle with _Scorer; for the tests."""
        rows = [self.scorer(name, state, where[3], own_only=True).score(self.sets[name][where[0]], where[1], where[2])
                for name, where in state.items()]
        return tuple(sum(column) for column in zip(*rows))

    def descend(self, engine: _Engine, phases: np.ndarray, anchors: np.ndarray,
                numbers: Sequence[int]) -> tuple[np.ndarray, tuple]:
        """Each dongle in turn takes the anchor that lowers the plan's score most, until none does."""
        anchors = anchors.copy()
        trial_phases = np.repeat(phases[None], HOPS, axis=0)
        current = engine.worth(phases[None], anchors[None])[0]
        for _ in range(self.max_sweeps):
            changed = False
            for number in numbers:
                trials = np.repeat(anchors[None], HOPS, axis=0)
                trials[:, number] = _TICK
                values = engine.worth(trial_phases, trials)
                best = min(range(HOPS), key=values.__getitem__)
                if values[best] < current:
                    anchors[number], current, changed = best, values[best], True
            if not changed:
                break
        return anchors, current

    def shifted(self, engine: _Engine, phases: np.ndarray, anchors: np.ndarray,
                numbers: Sequence[int]) -> tuple[np.ndarray, tuple]:
        """The best of the seven common shifts of these anchors.

        Moving every anchor of a clock by one step changes no meeting among its dongles, only
        which of them stay on their present anchors and where frozen and fixed radios fall.
        """
        numbers = list(numbers)
        candidates = np.repeat(anchors[None], HOPS, axis=0)
        candidates[:, numbers] = (anchors[numbers][None, :] + _TICK[:, None]) % HOPS
        values = engine.worth(np.repeat(phases[None], HOPS, axis=0), candidates)
        best = min(range(HOPS), key=values.__getitem__)
        return candidates[best], values[best]

    def movable(self, group: Sequence[Board]) -> list[int]:
        return [self.position[board.name] for board in group if board.name not in self.freeze]

    def splits(self, group: Sequence[Board], generator: random.Random) -> list[dict]:
        """Every phase assignment of this clock with |n0 - n750| <= 1, frozen phases kept."""
        movable = [board.name for board in group if board.name not in self.freeze]
        held = {board.name: board.phase for board in group if board.name in self.freeze}
        allowed = {len(group) // 2, (len(group) + 1) // 2}
        held_zero = sum(phase == 0 for phase in held.values())
        sizes = [size for size in range(len(movable) + 1) if held_zero + size in allowed]
        if not sizes:
            raise ValueError("frozen phases leave no even split of their SOF clock")
        if sum(comb(len(movable), size) for size in sizes) <= SPLIT_LIMIT:
            chosen = [frozenset(combo) for size in sizes for combo in itertools.combinations(movable, size)]
        else:
            present = frozenset(self._nearest_split(movable, sizes))
            chosen, seen = [present], {present}
            while len(chosen) < SPLIT_SAMPLES:
                combo = frozenset(generator.sample(movable, generator.choice(sizes)))
                if combo not in seen:
                    seen.add(combo)
                    chosen.append(combo)
        return [{**held, **{name: 0 if name in zero else 750 for name in movable}} for zero in chosen]

    def _nearest_split(self, movable: Sequence[str], sizes: Sequence[int]) -> list[str]:
        """Phase-0 dongles of the even split that moves the fewest present phases."""
        now_zero = [name for name in movable if self.by_name[name].phase == 0]
        rest = [name for name in movable if name not in now_zero]
        size = min(sizes, key=lambda value: abs(value - len(now_zero)))
        return (now_zero + rest)[:size]

    def settle_group(self, group: Sequence[Board], state: dict, generator: random.Random) -> dict:
        """The best split of this clock and its anchors, the identities as they are in ``state``."""
        identities, phases_now, anchors_now = self.arrays(state)
        engine = self.engine(identities)
        numbers = self.movable(group)
        assignments = self.splits(group, generator)
        best = None
        for number, assignment in enumerate(assignments):
            if number % 16 == 0:
                self._begin(f"Calculating the plan: phase split {number + 1}/{len(assignments)}",
                            SPLIT_SHARE / len(self.groups) * min(16, len(assignments) - number) / len(assignments))
            phases = phases_now.copy()
            for name, phase in assignment.items():
                phases[self.position[name]] = PHASES.index(phase)
            for start in range(self.starts):
                anchors = anchors_now.copy()
                order = list(numbers)
                for item in numbers:
                    present = self.boards[item].anchor
                    if start:
                        anchors[item] = generator.randrange(HOPS)
                    elif present is not None:
                        anchors[item] = present
                if start:
                    generator.shuffle(order)
                anchors, _ = self.descend(engine, phases, anchors, order)
                anchors, value = self.shifted(engine, phases, anchors, numbers)
                if best is None or value < best[0]:
                    best = (value, phases.copy(), anchors)
        return self.state_of(identities, best[1], best[2])

    def polish(self, state: dict) -> dict:
        identities, phases, anchors = self.arrays(state)
        engine = self.engine(identities)
        for group in self.groups.values():
            anchors, _ = self.shifted(engine, phases, anchors, self.movable(group))
        numbers = [number for group in self.groups.values() for number in self.movable(group)]
        anchors, _ = self.descend(engine, phases, anchors, numbers)
        return self.state_of(identities, phases, anchors)

    def swap(self, state: dict) -> dict:
        """Exchange the phases of two dongles of one clock (or move one in an odd clock) while it helps."""
        identities, phases, anchors = self.arrays(state)
        engine = self.engine(identities)
        current = engine.worth(phases[None], anchors[None])[0]
        for _ in range(self.max_sweeps):
            changed = False
            for group in self.groups.values():
                numbers = self.movable(group)
                members = [self.position[board.name] for board in group]
                moves = [(one, two) for one, two in itertools.combinations(numbers, 2) if phases[one] != phases[two]]
                if len(group) % 2:
                    larger = int(np.bincount(phases[members], minlength=2).argmax())
                    moves += [(number,) for number in numbers if phases[number] == larger]
                for move in moves:
                    trial = phases.copy()
                    trial[list(move)] = 1 - trial[list(move)]
                    # Earlier accepted moves can make a cached pair same-phase,
                    # or turn an odd clock's cached majority into its minority.
                    # Include frozen members when checking the current trial.
                    if abs(2 * int(trial[members].sum()) - len(members)) > 1:
                        continue
                    # The moved dongles take their best anchors together, then the clock settles.
                    grid = np.array(list(itertools.product(range(HOPS), repeat=len(move))))
                    candidates = np.repeat(anchors[None], len(grid), axis=0)
                    candidates[:, list(move)] = grid
                    values = engine.worth(np.repeat(trial[None], len(grid), axis=0), candidates)
                    start = candidates[min(range(len(grid)), key=values.__getitem__)]
                    settled, value = self.descend(engine, trial, start, numbers)
                    if value < current:
                        phases, anchors, current, changed = trial, settled, value, True
            if not changed:
                break
        return self.state_of(identities, phases, anchors)

    # -- identities

    def scorer(self, name: str, state: dict, phase: int, own_only: bool = False) -> _Scorer:
        board = self.by_name[name]
        radios = {}
        for other, (which, row, anchor, their_phase) in state.items():
            item = self.by_name[other]
            radios[other] = {"name": other, "channels": self.sets[other][which]["channels"][row],
                             "phase": their_phase, "anchor": anchor, "group": item.group,
                             "address": (spread.first_byte(item.physical_high),
                                         int(self.sets[other][which]["address"][row]))}
        others = [radio for other, radio in radios.items() if other != name] + self.still
        first = spread.first_byte(board.physical_high)
        used = np.array([radio["address"][1] for radio in others
                         if radio["address"] and radio["address"][0] == first], np.int64)
        peers = []
        if not own_only:
            for other, radio in radios.items():
                if other == name or not _shares(board.group, radio):
                    continue
                theirs = _ticks(radio)
                base = np.zeros(HOPS, bool)
                for third in list(radios.values()) + self.still:
                    if third["name"] in (name, other) or not _shares(board.group, third):
                        continue
                    base |= _meets(theirs, radio["phase"], _ticks(third), third["phase"], self.near, self.clear)
                peers.append((theirs, radio["phase"], base))
        return _Scorer(phase, board.group, (board.phase, board.anchor), others, peers, used,
                       self.near, self.clear, own_only)

    def search(self, scorer: _Scorer, chosen: dict) -> tuple[int, int]:
        """The catalogue's best identity and anchor for this dongle, by every column in order.

        One anchor at a time keeps the arrays to the size of the catalogue.  The columns up to
        the other phase closer than ``clear`` are applied first, each on its own, as best()
        would apply them, so the identities they rule out go before the rest is looked at.
        An identity that meets nobody within ``near`` makes no tick risky, its own or another
        dongle's, and has zero in every meeting column: such identities tie on every column
        before the gaps, so when there are any the gaps and the upper half decide at once.
        """
        key = id(chosen["channels"])
        if key not in self.hops:
            self.hops[key] = np.ascontiguousarray(chosen["channels"].T + self.near).astype(np.int16)
        hops = self.hops[key]
        free = ~np.isin(chosen["address"], scorer.used)
        picks = []
        for anchor in range(HOPS):
            clear = free.copy()
            for hop in range(HOPS):
                clear &= ~scorer.blocked[(hop - anchor) % HOPS][hops[hop]]
            screened = bool(clear.any())
            rows = np.flatnonzero(clear if screened else free if free.any() else np.ones(free.size, bool))
            if screened:
                # Address and same phase are zero here: floor, new identity, then the other phase.
                for column in (chosen["grade"][:, 0], chosen["other"]):
                    values = column[rows]
                    rows = rows[values == values.min()]
                quiet = np.ones(rows.size, bool)
                for hop in range(HOPS):
                    at = hops[hop][rows]
                    quiet &= ~scorer.heard[(hop - anchor) % HOPS][at] & ~scorer.heard_free[at]
                if quiet.any():
                    rows = rows[quiet]
                    for rank in range(HOPS):
                        values = chosen["gaps"][rows, rank]
                        rows = rows[values == values.max()]
                    values = chosen["foreign"][rows]
                    picks.append((int(rows[values == values.min()][0]), anchor))
                    continue
                calm = np.ones(rows.size, bool)
                for hop in range(HOPS):
                    at = hops[hop][rows]
                    calm &= ~scorer.crossed[(hop - anchor) % HOPS][at] & ~scorer.loose[at]
                if calm.any():
                    rows = rows[calm]
            picks.append(scorer.best(chosen, rows, np.full(rows.size, anchor, np.intp)))
        return min(picks, key=lambda pick: (scorer.score(chosen, *pick), pick[1], pick[0]))

    def candidate(self, name: str, state: dict) -> tuple:
        """The identity and anchor this dongle would take with its phase kept, by its own score.

        The catalogue is searched only when the present identity cannot be free of the columns
        before ``new_identity`` (no catalogue identity can beat it otherwise), or when the
        dongle already holds a catalogue identity.
        """
        which, _, _, phase = state[name]
        # The answer depends on the others and on this dongle's set and phase only.
        key = (name, which, phase, tuple(where for other, where in sorted(state.items()) if other != name))
        if key not in self.candidates:
            self.candidates[key] = self._candidate(name, state)
        return self.candidates[key]

    def _candidate(self, name: str, state: dict) -> tuple:
        which, _, _, phase = state[name]
        scorer = self.scorer(name, state, phase)
        own = self.sets[name][0]
        row, anchor = scorer.best(own, np.zeros(HOPS, np.intp), _TICK)
        found = [(scorer.score(own, row, anchor), (0, row, anchor, phase))]
        if any(found[0][0][:2 + self.clear]) or which == 1:
            chosen = self.catalogue(self.by_name[name])
            if chosen is not None:
                row, anchor = self.search(scorer, chosen)
                found.append((scorer.score(chosen, row, anchor), (1, row, anchor, phase)))
        return min(found)[1]

    def identities(self, state: dict) -> tuple[dict, bool]:
        """Each dongle that may change identity takes the candidate when the plan's score drops."""
        moved = False
        current = self.worth(state)
        for board in self.boards:
            self._begin(f"Calculating the plan: ID {board.name}", 1.0 / len(self.boards))
            if board.name in self.keep:
                continue
            where = self.candidate(board.name, state)
            if where == state[board.name]:
                continue
            trial = dict(state)
            trial[board.name] = where
            identities, phases, anchors = self.arrays(trial)
            value = self.engine(identities, self.engine(self.arrays(state)[0])).worth(phases[None], anchors[None])[0]
            if value < current:
                state, current, moved = trial, value, True
        return state, moved

    # -- the whole search

    def initial(self) -> dict:
        """Present identities, anchors and phases; a missing phase evens out its clock, a missing anchor is 0."""
        state = {}
        for group in self.groups.values():
            count = {phase: sum(board.phase == phase for board in group) for phase in PHASES}
            for board in group:
                phase = board.phase
                if phase is None:
                    phase = min(PHASES, key=lambda value: count[value])
                    count[phase] += 1
                state[board.name] = (0, 0, 0 if board.anchor is None else board.anchor, phase)
        return state

    def run(self) -> dict:
        best = None
        for number, order in enumerate(ORDERS):
            generator = random.Random(self.seed)
            self._reach(1.0 + number * ORDER_SHARE if number else 0.0)
            self._say(f"Calculating the plan: {order}")
            state = self.initial()
            if order == ORDERS[0]:
                state = self.identities(state)[0]
            for _ in range(ROUNDS):
                for group in self.groups.values():
                    state = self.settle_group(group, state, generator)
                state, moved = self.identities(state)
                if not moved:
                    break
            self._reach(1.0 + number * ORDER_SHARE + ROUNDS * (SPLIT_SHARE + 1.0))
            for _ in range(ROUNDS):
                self._begin("Calculating the plan: phase swaps", SWAP_SHARE)
                state = self.polish(self.swap(state))
                state, moved = self.identities(state)
                if not moved:
                    break
            value = self.worth(state)
            if best is None or value < best[0]:
                best = (value, state, order)
        self.order_used = best[2]
        self._reach(WHOLE_SHARE)
        self._say("Calculating the plan: done")
        return best[1]


# ---------------------------------------------------------------- the plan

def plan(boards: Sequence[Board], fixed: Sequence[Radio] = (), *, space: str = "base", clear: int = CLEAR_MHZ,
         near: int = NEAR_MHZ, floor: int = FLOOR_MHZ, keep: Iterable[str] = (), freeze: Iterable[str] = (),
         starts: int = 4, max_sweeps: int = 40, seed: int = 20261021, free_phases: bool = True,
         far: int | None = None, progress: Callable[[str], None] | None = None) -> dict:
    """Identity, phase and anchor for every selected dongle.

    ``keep``   dongles whose identity stays (phase and anchor are still chosen).
    ``freeze`` dongles left exactly as they are; they need their present phase and anchor.
    ``starts`` descents per split: the first from the present anchors, the others seeded.
    ``free_phases`` and ``far`` are accepted for the coordinator's call of
    watchman_spread_plan.plan: phases are always chosen (point 1), and ``near`` is the limit.
    """
    del free_phases, far
    boards = sorted(boards, key=lambda board: board.name)
    if not 1 <= len(boards) <= 64:
        raise ValueError("choose 1..64 CAT receivers")
    if space not in SPACES:
        raise ValueError(f"space must be one of {SPACES}")
    if not (1 <= clear <= near <= spread.PAD and 0 <= floor <= spread.PAD):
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
                or (board.anchor is not None and (type(board.anchor) is not int or not 0 <= board.anchor < HOPS))):
            raise ValueError("invalid CAT identity, timing domain or anchor")
        if board.phase not in PHASES + (None,):
            raise ValueError(f"{board.name}: phase must be 0, 750 or unknown")
        if board.name in freeze and (board.phase is None or board.anchor is None):
            raise ValueError(f"{board.name}: a frozen board needs its present phase and anchor")

    planner = _Planner(boards, fixed, space, clear, near, floor, keep, freeze, starts, max_sweeps, seed, progress)
    state = planner.run()
    return _result(planner, state)


def _result(planner: _Planner, state: dict) -> dict:
    choices = []
    for board in planner.boards:
        which, row, anchor, phase = state[board.name]
        chosen, before = planner.sets[board.name][which], planner.present[board.name]
        same = not chosen["other"][row]
        raw_low = board.present_low if same else spread.raw_low_of(board, chosen["upper"][row], chosen["index"][row])
        identity = spread.identity_of(board, raw_low)
        if tuple(identity["channels"]) != tuple(int(value) for value in chosen["channels"][row]):
            raise AssertionError(f"{board.name}: array generator and firmware translation disagree")
        searched = planner.sets[board.name][1] if len(planner.sets[board.name]) > 1 else None
        choices.append({
            "name": board.name, "raw_low": identity["raw_low"], "raw_high": identity["raw_high"],
            "device_id": identity["device_id"], "watchman_id": identity["watchman_id"],
            "table_index": identity["table_index"], "channels": list(identity["channels"]),
            "phase": phase, "anchor": anchor, "group": board.group,
            "consecutive_gaps_mhz": identity["gaps"], "closest_consecutive_mhz": min(identity["gaps"]),
            "closest_consecutive_before_mhz": min(before["gaps"]),
            "largest_possible_gap_mhz": None if searched is None else int(searched["gaps"][:, 0].max()),
            "identities_searched": 1 if searched is None else searched["searched"],
            "changes_identity": identity["raw_low"] != board.present_low,
            "changes_upper_half": (identity["raw_low"] >> 16) != (board.physical_low >> 16),
            "changes_anchor": board.anchor is None or anchor != board.anchor,
            "changes_phase": board.phase is None or phase != board.phase})
    if len({radio_id_from_watchman_id(int(choice["watchman_id"], 16)) for choice in choices}) != len(choices):
        raise AssertionError("two boards were given one radio address")
    for group in planner.groups.values():
        count = [sum(state[board.name][3] == phase for board in group) for phase in PHASES]
        if abs(count[0] - count[1]) > 1:
            raise AssertionError(f"uneven SOF split {count}")
    radios = [Radio(choice["name"], tuple(choice["channels"]), choice["phase"], choice["anchor"], choice["group"])
              for choice in choices]
    before = [Radio(board.name, tuple(planner.present[board.name]["channels"]), board.phase, board.anchor,
                    board.group) for board in planner.boards]
    worth = planner.worth(state)
    names = levels(planner.clear, planner.near)
    return {"method": "watchman_stable_plan", "space": planner.space, "clear_mhz": planner.clear,
            "near_mhz": planner.near, "floor_mhz": planner.floor,
            "score_columns": list(names), "score": [int(value) for value in worth],
            "clear_reached": not any(worth[1:1 + planner.clear]),
            "phase_split": {group: [sum(state[board.name][3] == phase for board in members) for phase in PHASES]
                            for group, members in planner.groups.items()},
            "new_identities": sum(choice["changes_identity"] for choice in choices),
            "relinks": sum(choice["changes_anchor"] or choice["changes_phase"] or choice["changes_identity"]
                           for choice in choices),
            "neighbouring_risky_ticks": int(worth[names.index("neighbouring_risky_ticks")]),
            "search_order": planner.order_used, "seed": planner.seed,
            "kept": sorted(planner.keep - planner.freeze), "frozen": sorted(planner.freeze),
            "starts": planner.starts, "closeness_before": spread.closeness(before, planner.fixed, planner.near - 1),
            "closeness_after": spread.closeness(radios, planner.fixed, planner.near - 1), "choices": choices,
            "fixed": [{"name": item.name, "channels": list(item.channels), "phase": item.phase,
                       "anchor": item.anchor, "group": item.group} for item in planner.fixed],
            "notice": "Planning only: arithmetic on the channel generator. A new identity needs the tracker "
                      "paired again, a new anchor or phase restarts the link; the gain has to be measured."}


def describe(result: dict) -> str:
    lines = []
    for choice in result["choices"]:
        marks = [text for text, flag in (("new identity", choice["changes_identity"]),
                                         ("new anchor", choice["changes_anchor"]),
                                         ("new phase", choice["changes_phase"])) if flag]
        lines.append(f"{choice['name']}  {choice['watchman_id']}  phase {choice['phase']:>3} anchor {choice['anchor']}"
                     f"  channels {choice['channels']}  closest gap {choice['closest_consecutive_before_mhz']}"
                     f" -> {choice['closest_consecutive_mhz']}  {', '.join(marks) or 'unchanged'}")
    lines.append(f"phase split {result['phase_split']}; new identities {result['new_identities']}, "
                 f"relinks {result['relinks']}, neighbouring risky ticks {result['neighbouring_risky_ticks']}")
    lines.append("score " + ", ".join(f"{name} {value}" for name, value in zip(result["score_columns"], result["score"])
                                      if value and not name.startswith("gap_")))
    for label in ("closeness_before", "closeness_after"):
        item = result[label]
        lines.append(f"{label}: same tick by MHz {item['same_tick_by_mhz']}, "
                     f"neighbour tick by MHz {item['neighbour_tick_by_mhz']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fleet", type=Path, required=True, help="the --fleet JSON of watchman_spread_plan")
    parser.add_argument("--space", choices=SPACES, default="base")
    parser.add_argument("--keep", nargs="*", default=[], help="dongles whose identity stays")
    parser.add_argument("--freeze", nargs="*", default=[], help="dongles left exactly as they are")
    parser.add_argument("--starts", type=int, default=4)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args(argv)
    boards, fixed = spread.load_fleet(arguments.fleet)
    result = plan(boards, fixed, space=arguments.space, keep=arguments.keep, freeze=arguments.freeze,
                  starts=arguments.starts)
    if arguments.output:
        arguments.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(describe(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
