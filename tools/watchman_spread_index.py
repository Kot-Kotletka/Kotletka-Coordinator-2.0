"""Exact bit-set screening for the Watchman planner; no candidate sampling.

A bit denotes an identity. Prefix indexes answer "channel in this interval"
with XOR/AND on packed bits, instead of materialising millions of phase/anchor
rows. Only proven lexicographic ties survive screening. The planner's ordinary
scorer then decides between them, including its original deterministic tie-break.
"""
from __future__ import annotations

import numpy as np


def _bits(values: np.ndarray) -> int:
    return int.from_bytes(np.packbits(values, bitorder="little").tobytes(), "little")


class ChannelIndex:
    def __init__(self, channels: np.ndarray, channel_max: int):
        self.count, self.hops = channels.shape
        self.channel_max = channel_max
        self.all = (1 << self.count) - 1
        # prefix[col][end] means channel < end, including the empty prefix.
        self.prefix = [
            [0] + [_bits(channels[:, col] <= mhz) for mhz in range(channel_max + 1)]
            for col in range(self.hops)]

    def matching(self, allowed: np.ndarray, initial: list[int]) -> list[int]:
        """Intersect each phase/anchor mask with allowed[phase, tick, MHz]."""
        out, cache = [], {}
        for position in range(len(allowed)):
            for anchor in range(self.hops):
                mask = initial[position * self.hops + anchor]
                for col in range(self.hops):
                    if not mask:
                        break
                    values = allowed[position, (col - anchor) % self.hops]
                    key = col, values.tobytes()
                    if key not in cache:
                        changes = np.flatnonzero(np.diff(np.r_[False, values, False]))
                        found = 0
                        for lo, end in zip(changes[::2], changes[1::2]):
                            found |= self.prefix[col][int(end)] ^ self.prefix[col][int(lo)]
                        cache[key] = found
                    mask &= cache[key]
                out.append(mask)
        return out

    def rows(self, mask: int) -> np.ndarray:
        if mask.bit_count() < 1024:
            result = []
            while mask:
                low = mask & -mask
                result.append(low.bit_length() - 1)
                mask ^= low
            return np.array(result, np.intp)
        data = mask.to_bytes((self.count + 7) // 8, "little")
        return np.flatnonzero(np.unpackbits(np.frombuffer(data, np.uint8),
                                           bitorder="little")[:self.count])

    def field(self, masks: list[int], values: np.ndarray) -> list[int]:
        """Keep the global minimum of one per-identity score column."""
        union = 0
        for mask in masks:
            union |= mask
        minimum = values[self.rows(union)].min()
        keep = _bits(values == minimum)
        return [mask & keep for mask in masks]

    def flat(self, masks: list[int]) -> np.ndarray:
        return np.concatenate([self.rows(mask) + index * self.count
                               for index, mask in enumerate(masks)])

    def screen(self, options, tables, clear: int, far: int, pad: int) -> np.ndarray | None:
        """Keep an EXACT optimum-containing subset, or request the ordinary scorer.

        All meeting counts are nonnegative. If a block can be entirely zero,
        zero is its lexicographic minimum. A binary search skips zero prefixes
        of the distance histogram. At the first unavoidable nonzero column we
        stop: minimising its count and all later tie-breaks is the scorer's job.
        No assumption about measured RF interference is made here.
        """
        phases = len(tables.same)
        masks = self.field([self.all] * (phases * self.hops), options.taken)
        near = min(clear, far + 1)

        def matching(value, initial):
            if value.ndim == 1:
                value = np.broadcast_to(value, (phases, self.hops, tables.same.shape[2]))
            return self.matching(value[:, :, pad:pad + self.channel_max + 1] == 0, initial)

        critical = (tables.same[..., :near].sum(axis=-1)
                    + tables.next[..., :near].sum(axis=-1)
                    + tables.free[:, :max(0, near - 1)].sum(axis=-1)[None, None, :])
        candidate = matching(critical, masks)
        if not any(candidate):
            # A dense fleet can make zero critical conflicts impossible.
            # Do not relax the objective or silently pick an arbitrary plan.
            return None
        masks = candidate
        for column in options.grade.T:
            masks = self.field(masks, column)

        for table, begin in ((tables.same, near), (tables.free, max(0, near - 1)),
                             (tables.next, near)):
            if begin > far:
                continue
            sums = np.cumsum(table, axis=-1, dtype=np.int32)

            def choose(end):
                value = sums[..., end] - (sums[..., begin - 1] if begin else 0)
                return matching(value, masks)

            candidate = choose(far)
            if any(candidate):
                masks = candidate
                continue
            lo, hi = begin - 1, far
            while hi - lo > 1:
                mid = (lo + hi) // 2
                candidate = choose(mid)
                if any(candidate):
                    lo, masks = mid, candidate
                else:
                    hi = mid
            return self.flat(masks)

        # All meeting histograms tied at zero (e.g. the first board in a new
        # start). Narrow its gap scores without expanding 14 copies of each ID.
        for gap in options.gaps.T:
            masks = self.field(masks, -gap)
        return self.flat(masks)
