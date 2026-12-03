"""Checks of watchman_stable_plan: its two counts of the score against each other, the rules, a brute force."""
import inspect
import itertools
import random
import sys
import unittest
from pathlib import Path

import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import watchman_spread_plan as sp  # noqa: E402
import watchman_stable_plan as st  # noqa: E402

GROUP = "USB-8438"
# The seven test pairs as Codex's final read-back found them, 2026-10-21 08:46 UTC:
# name, raw high, physical low, present low, phase, anchor (5ECA0208FEC9CFC2 had no hop plan).
BENCH = (("5ECA0208FEC9CFC2", 0x5ECA0208, 0xFEC9CFC2, 0xFEC9CFC2, 750, None),
         ("E3F01EAD996B066E", 0xE3F01EAD, 0x996B066E, 0xF5B47AF9, 750, 5),
         ("DA68A07B812DFD01", 0xDA68A07B, 0x812DFD01, 0x6E5CDCCC, 0, 0),
         ("C07328D9A83A5CE8", 0xC07328D9, 0xA83A5CE8, 0xEF9393A9, 750, 2),
         ("25B7EC779AF7E04E", 0x25B7EC77, 0x9AF7E04E, 0xE9695BE2, 750, 0),
         ("39B7B2F7C224B301", 0x39B7B2F7, 0xC224B301, 0xBDD52492, 0, 4),
         ("8C84F3027BE11270", 0x8C84F302, 0x7BE11270, 0x388F8BE3, 0, 5))
UNPLANNED = "5ECA0208FEC9CFC2"

# Public identity inputs of the failing fourteen-board Q4 case, bench_plus7 seed 7,
# 2026-10-26. Kept here so the regression does not depend on ignored bench artifacts.
SWAP_REGRESSION_14 = (
    ("25B7EC779AF7E04E", 0x9AF7E04E, 0x25B7EC77, 0xE9695BE2),
    ("39B7B2F7C224B301", 0xC224B301, 0x39B7B2F7, 0xBDD52492),
    ("5ECA0208FEC9CFC2", 0xFEC9CFC2, 0x5ECA0208, 0x4EA9015F),
    ("8C84F3027BE11270", 0x7BE11270, 0x8C84F302, 0x388F8BE3),
    ("C07328D9A83A5CE8", 0xA83A5CE8, 0xC07328D9, 0xEF9393A9),
    ("DA68A07B812DFD01", 0x812DFD01, 0xDA68A07B, 0x6E5CDCCC),
    ("E3F01EAD996B066E", 0x996B066E, 0xE3F01EAD, 0xF5B47AF9),
    ("virtual_07_07AD84C0BD2C0FFF", 0xBD2C0FFF, 0x07AD84C0, 0xBD2C0FFF),
    ("virtual_08_F2AC99C03239C7C6", 0x3239C7C6, 0xF2AC99C0, 0x3239C7C6),
    ("virtual_09_2E22B188328FD334", 0x328FD334, 0x2E22B188, 0x328FD334),
    ("virtual_10_7F1DF840CFC8C8B0", 0xCFC8C8B0, 0x7F1DF840, 0xCFC8C8B0),
    ("virtual_11_2D1E7AC830058FFF", 0x30058FFF, 0x2D1E7AC8, 0x30058FFF),
    ("virtual_12_16D3EFC090A7EEA1", 0x90A7EEA1, 0x16D3EFC0, 0x90A7EEA1),
    ("virtual_13_83D9958049CAFEA1", 0x49CAFEA1, 0x83D99580, 0x49CAFEA1),
)


def bench(group=GROUP):
    return [st.Board(name, low, high, present, phase, anchor, group)
            for name, high, low, present, phase, anchor in BENCH]


def planner(boards, fixed=(), space="suffix", keep=(), freeze=()):
    boards = sorted(boards, key=lambda board: board.name)
    return st._Planner(boards, fixed, space, st.CLEAR_MHZ, st.NEAR_MHZ, sp.FLOOR_MHZ, frozenset(keep),
                       frozenset(freeze), 4, 40, 7, None)


def random_state(search, generator, catalogue=True):
    state = {}
    for board in search.boards:
        which = 1 if catalogue and len(search.sets[board.name]) > 1 and generator.random() < 0.5 else 0
        row = generator.randrange(len(search.sets[board.name][which]["channels"]))
        state[board.name] = (which, row, generator.randrange(sp.HOPS), generator.choice(sp.PHASES))
    return state


def adjacent_by_hand(risky):
    return sum(risky[tick] and risky[(tick + 1) % sp.HOPS] for tick in range(sp.HOPS))


class Score(unittest.TestCase):
    def test_neighbouring_table_counts_pairs_of_risky_ticks(self):
        for mask in range(1 << sp.HOPS):
            self.assertEqual(st._NEIGHBOURING[mask], adjacent_by_hand([(mask >> tick) & 1 for tick in range(sp.HOPS)]))

    def test_engine_counts_what_the_dongles_count(self):
        # Two clocks, and fixed radios of both kinds: one that shares the ticks, one that does not.
        boards = bench() + [st.Board(f"other{number}", 0x1234567 * (number + 3) & 0xFFFFFFFF,
                                     0x0ABC0000 + number, phase=None, anchor=None, group="USB-OTHER")
                            for number in range(3)]
        fixed = (st.Radio("fixed_shared", (20, 60, 9, 44, 75, 30, 52), 750, 3, GROUP),
                 st.Radio("fixed_free", (2, 40, 70, 12, 50, 26, 63)))
        search = planner(boards, fixed)
        generator = random.Random(11)
        for _ in range(60):
            state = random_state(search, generator)
            self.assertEqual(search.worth(state), search.worth_by_dongle(state))

    def test_engine_with_one_identity_changed_is_the_engine_built_anew(self):
        search = planner(bench())
        generator = random.Random(5)
        for _ in range(10):
            state = random_state(search, generator)
            identities, phases, anchors = search.arrays(state)
            engine = st._Engine(search, identities)
            number = generator.randrange(len(search.boards))
            name = search.boards[number].name
            identity = (1, generator.randrange(len(search.sets[name][1]["channels"])))
            changed = identities[:number] + (identity,) + identities[number + 1:]
            self.assertEqual(engine.changed(number, identity).worth(phases[None], anchors[None]),
                             st._Engine(search, changed).worth(phases[None], anchors[None]))

    def test_the_screened_catalogue_search_finds_what_the_whole_one_finds(self):
        generator = random.Random(9)
        for space, rounds in (("suffix", 8), ("base", 1)):
            search = planner(bench(), space=space)
            for _ in range(rounds):
                state = random_state(search, generator, catalogue=False)
                name = generator.choice([board.name for board in search.boards])
                scorer = search.scorer(name, state, state[name][3])
                chosen = search.sets[name][1]
                every = np.arange(len(chosen["channels"]))
                picks = [scorer.best(chosen, every, np.full(every.size, anchor)) for anchor in range(sp.HOPS)]
                whole = min(picks, key=lambda pick: (scorer.score(chosen, *pick), pick[1], pick[0]))
                self.assertEqual(search.search(scorer, chosen), whole, (space, name))
        # Alone, every identity meets nobody: the gaps decide at once.
        for space in sp.SPACES:
            search = planner([st.Board("alone", 0x12345678, 0x1234, phase=0, anchor=3)], space=space)
            state = search.initial()
            scorer = search.scorer("alone", state, 0)
            chosen = search.sets["alone"][1]
            every = np.arange(len(chosen["channels"]))
            picks = [scorer.best(chosen, every, np.full(every.size, anchor)) for anchor in range(sp.HOPS)]
            whole = min(picks, key=lambda pick: (scorer.score(chosen, *pick), pick[1], pick[0]))
            self.assertEqual(search.search(scorer, chosen), whole, space)

    def test_a_common_shift_of_the_anchors_changes_only_the_relinks(self):
        search = planner(bench())
        generator = random.Random(2)
        relink = st.levels().index("relink")
        for _ in range(10):
            identities, phases, anchors = search.arrays(random_state(search, generator))
            engine = st._Engine(search, identities)
            base = engine.worth(phases[None], anchors[None])[0]
            for shift in range(1, sp.HOPS):
                moved = engine.worth(phases[None], ((anchors + shift) % sp.HOPS)[None])[0]
                self.assertEqual(moved[:relink] + moved[relink + 1:], base[:relink] + base[relink + 1:])

    def test_a_meeting_counts_for_both_dongles(self):
        one = st.Board("one", 0x11111111, 0x22222222, phase=0, anchor=0)
        two = st.Board("two", 0x33333333, 0x44444444, phase=0, anchor=0)
        search = planner([one, two])
        state = search.initial()
        columns = st.levels()
        worth = dict(zip(columns, search.worth(state)))
        meetings = [sum(abs(a - b) == mhz for a, b in zip(*(search.engine(search.arrays(state)[0]).channels)))
                    for mhz in range(st.NEAR_MHZ)]
        for mhz in range(st.NEAR_MHZ):
            self.assertEqual(worth[f"same_{mhz}"], 2 * meetings[mhz])


class Bench(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = st.plan(bench())
        cls.by_name = {choice["name"]: choice for choice in cls.result["choices"]}

    def test_every_dongle_gets_a_phase_and_an_anchor_and_the_split_is_even(self):
        self.assertEqual(sorted(self.by_name), sorted(name for name, *_ in BENCH))
        for choice in self.result["choices"]:
            self.assertIn(choice["phase"], sp.PHASES)
            self.assertIn(choice["anchor"], range(sp.HOPS))
        count = [sum(choice["phase"] == phase for choice in self.result["choices"]) for phase in sp.PHASES]
        self.assertLessEqual(abs(count[0] - count[1]), 1)

    def test_nothing_closer_than_clear_in_a_shared_tick(self):
        radios = [st.Radio(choice["name"], tuple(choice["channels"]), choice["phase"], choice["anchor"], GROUP)
                  for choice in self.result["choices"]]
        near = sp.closeness(radios, far=st.NEAR_MHZ - 1)
        self.assertEqual(near["same_tick_by_mhz"][:st.CLEAR_MHZ], [0] * st.CLEAR_MHZ)
        self.assertEqual(near["neighbour_tick_by_mhz"][:st.CLEAR_MHZ], [0] * st.CLEAR_MHZ)
        self.assertTrue(self.result["clear_reached"])
        self.assertEqual(self.result["neighbouring_risky_ticks"], 0)

    def test_only_the_dongle_below_the_floor_changes(self):
        # 5ECA0208FEC9CFC2 has a consecutive gap of 11 MHz and no anchor; the others keep everything.
        choice = self.by_name[UNPLANNED]
        self.assertTrue(choice["changes_identity"])
        self.assertGreaterEqual(choice["closest_consecutive_mhz"], sp.FLOOR_MHZ)
        for name, high, low, present, phase, anchor in BENCH:
            if name != UNPLANNED:
                self.assertEqual((self.by_name[name]["raw_low"], self.by_name[name]["phase"],
                                  self.by_name[name]["anchor"]), (present, phase, anchor), name)
        self.assertEqual((self.result["new_identities"], self.result["relinks"]), (1, 1))

    def test_the_plan_does_not_depend_on_the_order_of_the_boards(self):
        again = st.plan(list(reversed(bench())))
        self.assertEqual(again["choices"], self.result["choices"])
        self.assertEqual(again["score"], self.result["score"])

    def test_a_kept_identity_still_gets_an_anchor(self):
        result = st.plan(bench(), keep=[UNPLANNED])
        choice = next(choice for choice in result["choices"] if choice["name"] == UNPLANNED)
        self.assertFalse(choice["changes_identity"])
        self.assertIn(choice["anchor"], range(sp.HOPS))
        self.assertEqual(result["new_identities"], 0)
        # Every balanced split with every anchor (57,648,010 plans, 2026-10-21) gives the same
        # score; its best plan keeps two dongles on their present phase and anchor.
        self.assertEqual(result["relinks"], 5)

    def test_frozen_dongles_are_left_as_they_are(self):
        frozen = ["E3F01EAD996B066E", "DA68A07B812DFD01"]
        result = st.plan(bench(), freeze=frozen)
        rows = {name: (present, phase, anchor) for name, high, low, present, phase, anchor in BENCH}
        for choice in result["choices"]:
            if choice["name"] in frozen:
                self.assertEqual((choice["raw_low"], choice["phase"], choice["anchor"]), rows[choice["name"]])


class BruteForce(unittest.TestCase):
    def test_small_clocks_reach_the_best_plan_there_is(self):
        generator = random.Random(3)
        known = [board for board in bench() if board.name != UNPLANNED]
        for size in (2, 3, 4):
            for _ in range(4):
                boards = [st.Board(board.name, board.physical_low, board.physical_high, board.raw_low,
                                   generator.choice(sp.PHASES + (None,)), generator.choice([None, *range(sp.HOPS)]),
                                   GROUP) for board in generator.sample(known, size)]
                names = [board.name for board in boards]
                result = st.plan(boards, keep=names)
                search = planner(boards, keep=names)
                identities = tuple((0, 0) for _ in search.boards)
                engine = st._Engine(search, identities)
                best = None
                for phases in itertools.product(range(2), repeat=size):
                    if abs(2 * sum(phases) - size) > 1:
                        continue
                    anchors = np.array(list(itertools.product(range(sp.HOPS), repeat=size)))
                    values = engine.worth(np.repeat(np.array([phases]), len(anchors), axis=0), anchors)
                    best = min(values) if best is None else min(best, min(values))
                self.assertEqual(tuple(result["score"]), best, names)


class BalancedSwaps(unittest.TestCase):
    def check_trials(self, groups, frozen=()):
        boards = [st.Board(f"{group}{i}", 0x12345678 + i, 0x1234, phase=phase * 750,
                           anchor=0, group=group)
                  for group, phases in groups.items() for i, phase in enumerate(phases)]
        search = planner(boards, keep=[board.name for board in boards], freeze=frozen)
        search.max_sweeps = 1
        members = [[search.position[board.name] for board in group] for group in search.groups.values()]
        weights = np.arange(1, len(boards) + 1)

        class PhaseScores:
            def worth(engine, phases, anchors):
                del anchors
                # A simple score forces accepted moves; validity is checked BEFORE
                # scoring, not only on the final plan. Both old cached-pair and
                # cached-singleton bugs propose an unbalanced trial here.
                for indices in members:
                    imbalance = np.abs(2 * phases[:, indices].sum(axis=1) - len(indices))
                    self.assertTrue(np.all(imbalance <= 1), phases[0].tolist())
                return [(int(value),) for value in (phases * weights).sum(axis=1)]

        engine = PhaseScores()
        search.engine = lambda identities: engine
        search.descend = lambda current, phases, anchors, numbers: (
            anchors, current.worth(phases[None], anchors[None])[0])
        before = search.initial()
        after = search.swap(before)
        initial_score = engine.worth(search.arrays(before)[1][None], None)[0]
        final_score = engine.worth(search.arrays(after)[1][None], None)[0]
        self.assertLess(final_score, initial_score, "the test must exercise accepted moves")
        for name in frozen:
            self.assertEqual(before[name], after[name])

    def test_cached_pair_moves_preserve_seven_plus_seven_in_every_trial(self):
        self.check_trials({"clock": [0] * 7 + [1] * 7})

    def test_cached_single_moves_preserve_the_current_majority(self):
        # Pair swaps all increase this score; two cached single moves would
        # remove both original majority members and reach 3+0.
        self.check_trials({"clock": [1, 1, 0]})

    def test_each_clock_includes_frozen_members_in_its_balance(self):
        self.check_trials({"even": [0, 0, 1, 1], "odd": [0, 0, 1]}, frozen=("even0", "odd0"))

    def test_real_fourteen_board_regression_keeps_seven_plus_seven(self):
        boards = [st.Board(name, low, high, present, group="ONE_SOF")
                  for name, low, high, present in SWAP_REGRESSION_14]
        result = st.plan(boards, seed=20261026 + 7)
        self.assertEqual(result["phase_split"], {"ONE_SOF": [7, 7]})
        self.assertEqual(len(result["choices"]), 14)
        self.assertTrue(result["clear_reached"])

    def test_original_identity_priority_is_unchanged(self):
        self.assertEqual(st.levels()[:9], ("address", "same_0", "same_1", "same_2", "floor",
                                           "new_identity", "other_0", "other_1", "other_2"))


class Coordinator(unittest.TestCase):
    def test_the_coordinators_call_works(self):
        # watchman_coordinator2_radio: planner.plan(boards, fixed=(), free_phases=True, progress=progress),
        # and its cold-start check with one offline board.
        for space in sp.SPACES:
            result = st.plan([st.Board("offline", 0x12345678, 0x1234)], space=space, starts=1, max_sweeps=1,
                             free_phases=True, progress=lambda text: None)
            self.assertEqual(len(result["choices"]), 1)
            for key in ("name", "raw_low", "raw_high", "phase", "anchor"):
                self.assertIn(key, result["choices"][0])
        self.assertIsNotNone(st._CATALOG)

    def test_nothing_in_the_plan_names_a_channel(self):
        # The owner's rule: the air changes, so no channel is preferred or left out for what occupies it.
        self.assertEqual(sorted(inspect.signature(st.plan).parameters),
                         sorted(["boards", "fixed", "space", "clear", "near", "floor", "keep", "freeze", "starts",
                                 "max_sweeps", "seed", "free_phases", "far", "progress"]))


if __name__ == "__main__":
    unittest.main()
