"""Checks of watchman_spread_plan against the audited scalar generator and the earlier meeting model."""
import inspect
import hashlib
import json
import random
import sys
import unittest
from unittest import mock
from pathlib import Path

import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import watchman_channels as wc  # noqa: E402
import watchman_hop_plan as old  # noqa: E402
import watchman_spread_plan as sp  # noqa: E402

BOARDS = (("DEAD996B066E", "E3F01EAD996B066E", 0, 5), ("E07B812DFD01", "DA68A07B812DFD01", 750, 6),
          ("E8D9A83A5CE8", "C07328D9A83A5CE8", 0, 6), ("EC779AF7E04E", "25B7EC779AF7E04E", 750, 6))


def boards(space_phase=True):
    return [sp.Board(name, int(uid[8:], 16), int(uid[:8], 16), phase=phase if space_phase else None, anchor=anchor)
            for name, uid, phase, anchor in BOARDS]


def by_hand(channels, floor=sp.FLOOR_MHZ):
    """The grade of one channel list, written out without arrays."""
    gaps = [abs(channels[hop] - channels[(hop + 1) % 7]) for hop in range(7)]
    return (int(min(gaps) < floor),)


class Generator(unittest.TestCase):
    def test_array_generator_is_the_scalar_one(self):
        generator = random.Random(1)
        ids = [generator.getrandbits(40) for _ in range(4000)] + [0, 7, (0xF8 << 32) | 0xF8, 1 << 39]
        states = []
        for value in ids:
            radio = wc.radio_id_from_watchman_id(value).to_bytes(5, "big")
            states.append(int.from_bytes(radio[1:], "big") ^ radio[0])
        got = sp.channels_array(np.array(states, dtype=np.uint32))
        for value, row in zip(ids, got):
            self.assertEqual(tuple(int(item) for item in row), wc.channels_from_watchman_id(value), hex(value))

    def test_suffix_space_is_identity_candidates(self):
        board = boards()[0]
        item = sp.pool(board, space="suffix", size=560)
        mine = {(sp.raw_low_of(board, upper, index), tuple(int(v) for v in channels))
                for upper, index, channels in zip(item.upper, item.index, item.channels)}
        theirs = {(c.raw_low, tuple(c.channels)) for c in wc.identity_candidates(board.physical_low, board.physical_high)}
        self.assertEqual(mine, theirs)
        self.assertEqual(item.largest_gap_mhz, max(min(abs(c[h]-c[(h+1)%7]) for h in range(7)) for _, c in theirs))
        self.assertEqual(int(item.gaps[0, 0]), item.largest_gap_mhz)

    def test_wide_identity_goes_through_the_firmware_translation(self):
        board = boards()[1]
        generator = random.Random(2)
        uppers = sp.wide_uppers()
        for _ in range(300):
            upper, index = int(uppers[generator.randrange(uppers.size)]), generator.randrange(wc.LOOKUP_COUNT)
            raw_low = sp.raw_low_of(board, upper, index)
            identity = sp.identity_of(board, raw_low)
            self.assertEqual(wc.lookup_index(raw_low), index)
            self.assertEqual(raw_low >> 16, upper)
            state = ((upper << 16) | wc.WATCHMAN_SUFFIX_TABLE[index]) ^ sp.first_byte(board.physical_high)
            self.assertEqual(tuple(int(v) for v in sp.channels_array(np.array([state]))[0]), identity["channels"])
            text = identity["watchman_id"]
            self.assertEqual(text[:2], f"{board.physical_high & 0xCF:02X}")
            for byte in (text[2:4], text[4:6]):
                self.assertNotIn(int(byte, 16), sp.AVOIDED_ADDRESS_BYTES)

    def test_catalogue_all_classes_and_exhaustive_subsets(self):
        # Counts and order come from full 35,562,240-ID enumeration per class,
        # not a selected shortlist. Compare complete subsets with fresh enumeration.
        counts = (628203, 635808, 646494, 646062, 645707, 630715, 641592, 636845)
        uppers = sp.wide_uppers()[::4096]
        for first, count in zip(sp.CATALOG_CLASSES, counts):
            found = sp._catalog_identities(first)
            self.assertEqual(len(found["upper"]), count)
            self.assertFalse(found["grade"].any())
            self.assertEqual(len(np.unique(found["address"])), count)
            subset = np.isin(found["upper"], uppers)
            expected = sp._ranked(sp._enumerate(first, uppers, sp.FLOOR_MHZ), sp.FLOOR_MHZ)
            for key in ("upper", "index", "channels", "gaps"):
                self.assertTrue(np.array_equal(found[key][subset], expected[key]), (first, key))
            # Full catalogue order must retain the exhaustive scorer's tie-break.
            reranked = sp._ranked(found, sp.FLOOR_MHZ)
            self.assertTrue(np.array_equal(found["address"], reranked["address"]))

    def test_corrupt_catalogue_fails_before_search_not_silently_rebuilt(self):
        with mock.patch.object(sp, "_CATALOG", None), \
                mock.patch.object(Path, "read_bytes", return_value=b"damaged"), \
                mock.patch.object(sp, "_enumerate", side_effect=AssertionError("no slow fallback")):
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                sp._catalog_identities(0)

    def test_default_pool_does_not_enumerate_at_runtime(self):
        with mock.patch.object(sp, "_ENUMERATED", sp.OrderedDict()), \
                mock.patch.object(sp, "_enumerate", side_effect=AssertionError("runtime enumeration")):
            found = sp._identities(boards()[0], "base", sp.FLOOR_MHZ)
            self.assertEqual(found["searched"], 35_562_240)


class Grade(unittest.TestCase):
    def test_nothing_in_the_plan_names_a_channel(self):
        # The owner's rule: the air changes, so no channel is preferred or left out for what occupies it.
        self.assertEqual(sorted(inspect.signature(sp.plan).parameters),
                         sorted(["boards", "fixed", "space", "clear", "far", "floor", "keep", "freeze", "starts",
                                 "max_sweeps", "seed", "free_phases", "progress"]))
        self.assertEqual(sorted(inspect.signature(sp.grade).parameters), ["channels", "floor"])

    def test_grade_is_the_same_wherever_the_list_sits_in_the_band(self):
        lists = np.array([(22, 40, 12, 62, 27, 65, 50), (14, 56, 27, 67, 37, 70, 44), (40, 12, 62, 22, 51, 27, 70)])
        self.assertEqual(sp.grade(lists, sp.FLOOR_MHZ).tolist(), [[1], [0], [0]])
        self.assertEqual([tuple(int(v) for v in row) for row in sp.grade(lists, sp.FLOOR_MHZ)],
                         [by_hand(tuple(int(v) for v in item)) for item in lists])
        for shift in range(-10, 11):
            self.assertEqual(sp.grade(lists + shift, sp.FLOOR_MHZ).tolist(), [[1], [0], [0]])

    def test_one_board_alone_gets_its_largest_gaps(self):
        board = boards()[2]
        candidates = wc.identity_candidates(board.physical_low, board.physical_high)

        def worth(channels):
            return by_hand(channels) + tuple(-gap for gap in sorted(
                abs(channels[hop] - channels[(hop + 1) % 7]) for hop in range(7)))
        result = sp.plan([board], space="suffix", starts=2)
        self.assertEqual(result["grades_added_up"], result["grades_best_possible"])
        choice = result["choices"][0]
        self.assertEqual(worth(tuple(choice["channels"])), min(worth(tuple(c.channels)) for c in candidates))
        self.assertEqual(choice["closest_consecutive_mhz"], choice["largest_possible_gap_mhz"])


class Meetings(unittest.TestCase):
    def test_counts_are_those_of_the_earlier_model(self):
        generator = random.Random(3)
        for _ in range(400):
            radios = []
            for name in ("a", "b"):
                channels = wc.channels_from_watchman_id(generator.getrandbits(40))
                locked = generator.random() < 0.8
                radios.append(sp.Radio(name, channels, generator.choice(sp.PHASES) if locked else None,
                                        generator.randrange(7) if locked else None))
            first, second = radios
            costs = sp.option_costs(np.array([first.channels]), (first.phase,), "usb",
                                    [{"channels": second.channels, "phase": second.phase, "anchor": second.anchor,
                                      "group": "usb"}], 2)
            anchor = first.anchor or 0
            if first.phase is not None and second.phase is not None:
                want = old.pair_cost({"channels": first.channels, "phase": first.phase},
                                    {"channels": second.channels, "phase": second.phase},
                                    first.anchor, second.anchor)
                got = tuple(int(costs[key][0, 0, anchor, d]) for key in ("same", "next") for d in range(3))
                self.assertEqual(got, want)
                self.assertEqual(int(costs["held"][0, 0]), len(set(first.channels) & set(second.channels)))
            else:
                for d in range(3):
                    self.assertEqual(int(costs["free"][0, d]),
                                     sum(abs(a-b)==d for a in first.channels for b in second.channels))

    def test_other_usb_controller_has_no_common_tick(self):
        channels = (4, 29, 75, 37, 65, 20, 53)
        other = {"channels": channels, "phase": 0, "anchor": 0, "group": "hub2"}
        costs = sp.option_costs(np.array([channels]), (0,), "usb", [other], 2)
        self.assertEqual(int(costs["same"].sum()), 0)
        self.assertEqual(int(costs["free"][0, 0]), 7)


class Search(unittest.TestCase):
    def others(self, generator):
        found = []
        for _ in range(generator.randrange(1, 7)):
            locked = generator.random() < 0.8
            found.append({"channels": wc.channels_from_watchman_id(generator.getrandbits(40)),
                          "phase": generator.choice(sp.PHASES) if locked else None,
                          "anchor": generator.randrange(7) if locked else None,
                          "group": generator.choice(("usb", "usb", "usb", "hub2"))})
        return found

    def test_tables_count_what_option_costs_counts(self):
        generator = random.Random(4)
        for _ in range(60):
            channels = np.array([wc.channels_from_watchman_id(generator.getrandbits(40)) for _ in range(5)])
            others, padded = self.others(generator), channels + sp.PAD
            want, tables = sp.option_costs(channels, sp.PHASES, "usb", others, 12), sp._Tables(sp.PHASES, "usb", others, 12)
            every = np.arange(2 * 7 * 5)
            for mhz in range(13):
                for name, table in (("same", tables.same), ("next", tables.next)):
                    got = sp._tick_sum(table[..., mhz], padded)
                    self.assertEqual(got.reshape(2, 7, 5).transpose(0, 2, 1).tolist(), want[name][..., mhz].tolist())
                    self.assertEqual(sp._tick_sum(table[..., mhz], padded, every // 35, (every // 5) % 7, every % 5).tolist(),
                                     got.tolist())
                for name, table in (("free", tables.free), ("held", tables.held)):
                    self.assertEqual(table[padded, mhz].sum(axis=1).tolist(), want[name][:, mhz].tolist())

    def test_best_option_is_the_smallest_row_of_all(self):
        generator = random.Random(5)
        for trial in range(12):
            board = boards()[trial % 4]
            item = sp.pool(board, space="suffix", size=560)
            count = len(item.channels)
            options = sp._Options((item.channels + sp.PAD).astype(np.int16), item.grade, item.gaps,
                                  (np.arange(count) % 97 == 3).astype(np.int8), np.ones(count, np.int8),
                                  np.zeros(count, np.int8))
            # Few radios: many options meet nobody.  Many: none does, the blocks are gone through column by column.
            others = self.others(generator) * (1 if trial < 6 else 6)
            tables = sp._Tables(sp.PHASES, "usb", others, 12)
            decided = sp._decided(options, tables, 3, 12, 2)
            every = np.arange(2 * 7 * count)
            rows = np.stack([sp._values([leaf], every, options, count) for leaf in sp._leaves(decided)], axis=1)
            want = int(np.lexsort(rows.T[::-1])[0])
            row, option = sp._best(decided, options, 2, count)
            self.assertEqual(row, tuple(int(value) for value in rows[want]))
            self.assertEqual(row, tuple(int(value) for value in rows[option]))


class Plans(unittest.TestCase):
    def test_wide_plan_is_identical_to_pre_acceleration_six_cat_result(self):
        # Real saved inputs, offline only. Golden was generated by native54's
        # unaccelerated complete search (four starts, full-band objective).
        inputs = (("25B7EC779AF7E04E", 993158056, 750, 4),
                  ("39B7B2F7C224B301", 3177473755, 750, 0),
                  ("8C84F3027BE11270", 284049526, 0, 4),
                  ("C07328D9A83A5CE8", 4075133923, 0, 4),
                  ("DA68A07B812DFD01", 3055609329, 750, 3),
                  ("E3F01EAD996B066E", 2573928046, 0, 4))
        fleet = [sp.Board(uid, int(uid[8:], 16), int(uid[:8], 16), raw, phase, anchor, "USB-8438")
                 for uid, raw, phase, anchor in inputs]
        result = sp.plan(fleet, free_phases=True)
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(digest, "9c7b21f0f284b8238b7526a3de8d560f12b3b4fd0b54f309eec867b5ff4d25f1")

    def test_free_phases_are_choices_even_if_a_phase_was_observed(self):
        rows = [sp.Board(b.name, b.physical_low, b.physical_high, phase=0, anchor=0) for b in boards()[:2]]
        fixed = sp.plan(rows, space="suffix", starts=1)
        free = sp.plan(rows, space="suffix", starts=1, free_phases=True)
        self.assertEqual({c["phase"] for c in fixed["choices"]}, {0})
        self.assertEqual({c["phase"] for c in free["choices"]}, {0, 750})
        self.assertTrue(any(c["changes_phase"] for c in free["choices"]))

    def test_full_band_counts_do_not_stop_at_twelve_mhz(self):
        rows = [sp.Radio("a", (2, 13, 24, 35, 46, 57, 68), 0, 0),
                sp.Radio("b", (24, 35, 46, 57, 68, 2, 13), 0, 0)]
        counts = sp.closeness(rows, far=sp.PAD)
        self.assertEqual(counts["nearest_same_tick_mhz"], 22)
        self.assertEqual(sum(counts["same_tick_by_mhz"]), 7)

    def test_plan_is_repeatable_and_leaves_frozen_boards(self):
        fixed = [sp.Radio("033DA3198E-CAT", wc.channels_from_watchman_id("033DA3198E"))]
        settings = dict(space="suffix", freeze=["E07B812DFD01"], keep=["EC779AF7E04E"], starts=3)
        first = sp.plan(boards(), fixed, **settings)
        self.assertEqual(first, sp.plan(boards(), fixed, **settings))
        by_name = {choice["name"]: choice for choice in first["choices"]}
        frozen = by_name["E07B812DFD01"]
        self.assertFalse(frozen["changes_identity"] or frozen["changes_anchor"])
        self.assertEqual(frozen["device_id"], "DA68A07B812DFD01")
        self.assertFalse(by_name["EC779AF7E04E"]["changes_identity"])
        self.assertEqual(len({choice["watchman_id"] for choice in first["choices"]}), 4)
        for name in ("DEAD996B066E", "E8D9A83A5CE8"):
            choice = by_name[name]
            self.assertEqual(tuple(choice["channels"]), wc.channels_from_watchman_id(choice["watchman_id"]))
            self.assertEqual(choice["raw_high"], int(dict((n, u) for n, u, *_ in BOARDS)[name][:8], 16))
        self.assertTrue(first["clear_reached"])
        self.assertEqual(first["grades_added_up"], [sum(by_hand(choice["channels"])[0] for choice in first["choices"])])
        near = first["closeness_after"]
        self.assertEqual(sum(near["same_tick_by_mhz"][:3]) + sum(near["neighbour_tick_by_mhz"][:3]), 0)

    def test_a_planned_fleet_planned_again_stays(self):
        settings = dict(space="suffix", starts=1)
        first = sp.plan(boards(), **settings)
        again = [sp.Board(c["name"], board.physical_low, board.physical_high, raw_low=c["raw_low"], phase=c["phase"],
                          anchor=c["anchor"]) for c, board in zip(first["choices"], boards())]
        second = sp.plan(again, **settings)
        for choice, before in zip(second["choices"], first["choices"]):
            self.assertFalse(choice["changes_identity"] or choice["changes_anchor"] or choice["changes_phase"])
            self.assertEqual(choice["device_id"], before["device_id"])

    def test_free_phase_and_two_boards_never_share_an_identity(self):
        twins = [sp.Board("one", 0x812DFD01, 0xDA68A07B), sp.Board("two", 0x812DFD01, 0xDA68A07B)]
        result = sp.plan(twins, space="suffix", starts=2)
        self.assertTrue(result["clear_reached"])
        self.assertEqual(result["meetings_closer_than_clear"], [0] * 6)
        first, second = result["choices"]
        self.assertNotEqual(first["watchman_id"], second["watchman_id"])
        self.assertIn(first["phase"], sp.PHASES)
        self.assertEqual(result["closeness_after"]["same_tick_by_mhz"][0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
