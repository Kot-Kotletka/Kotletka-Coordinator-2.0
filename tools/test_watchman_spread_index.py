"""Exact screening vs exhaustive scores; offline only."""
import random

import numpy as np
import pytest

import watchman_channels as channels
import watchman_spread_plan as sp
from watchman_spread_index import ChannelIndex


def test_interval_index_and_tail_bits():
    rng = np.random.default_rng(24)
    values = rng.integers(0, 81, size=(1033, 7), dtype=np.int16)
    index = ChannelIndex(values, 80)
    assert index.rows(index.all).tolist() == list(range(len(values)))
    for _ in range(20):
        allowed = rng.random((2, 7, 81)) > .35
        masks = index.matching(allowed, [index.all] * 14)
        for phase in range(2):
            for anchor in range(7):
                want = np.ones(len(values), dtype=bool)
                for tick in range(7):
                    want &= allowed[phase, tick, values[:, (anchor + tick) % 7]]
                assert index.rows(masks[phase * 7 + anchor]).tolist() == np.flatnonzero(want).tolist()
    assert index.rows(0).size == 0
    assert index.rows((1 << 1032) | 1).tolist() == [0, 1032]


@pytest.mark.parametrize("trial", range(32))
def test_screening_preserves_exact_best_option_and_tie_break(trial):
    rng = random.Random(140 + trial)
    found = sp._ranked(sp._enumerate(0x48, np.array([0x1234, 0x5678], np.uint32), 0), 23)
    count = len(found["channels"])
    options = sp._Options(found["padded"], found["grade"], found["gaps"],
                          (np.arange(count) % 13 == 0).astype(np.int8),
                          (np.arange(count) != 7).astype(np.int8),
                          (found["upper"] != 0x1234).astype(np.int8))
    others = [{"channels": channels.channels_from_watchman_id(rng.getrandbits(40)),
               "phase": rng.choice((0, 750, None)) if trial % 3 else rng.choice((0, 750)),
               "anchor": rng.randrange(7), "group": rng.choice(("usb", "usb", "other"))}
              for _ in range(trial % 9)]
    if trial == 31:
        others *= 7
    phases = (0, 750) if trial % 4 else (750,)
    far = (0, 2, 12, sp.PAD)[trial % 4]
    clear = min(trial % 5, far + 1)
    tables = sp._Tables(phases, "usb", others, far)
    decided = sp._decided(options, tables, clear, far, trial % 7, 0)
    ordinary = sp._best(decided, options, len(phases), count)
    alive = ChannelIndex(found["channels"], 80).screen(options, tables, clear, far, sp.PAD)
    assert sp._best(decided, options, len(phases), count, alive) == ordinary


def test_impossible_critical_block_uses_exact_scorer_not_relaxed_constraints():
    values = np.array([[2, 13, 24, 35, 46, 57, 68]], np.int16)
    others = [{"channels": values[0], "phase": 0, "anchor": anchor, "group": "usb"} for anchor in range(7)]
    options = sp._Options(values + sp.PAD, sp.grade(values, 23), np.sort(sp.consecutive_gaps(values)),
                          np.zeros(1, np.int8), np.zeros(1, np.int8), np.zeros(1, np.int8))
    tables = sp._Tables((0,), "usb", others, 12)
    assert ChannelIndex(values, 80).screen(options, tables, 3, 12, sp.PAD) is None
