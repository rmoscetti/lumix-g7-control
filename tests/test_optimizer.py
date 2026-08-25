"""
Lumix G7 Vision — Optimizer tests

Tests for the pure exposure-optimization logic, including exposure
classification, RAW_EV computation, shutter-table handling, and discrete
target-shutter search. Deterministic stubs and explicit state sequences are
used throughout; no camera hardware or photographic simulator is involved.

Author: Roberto Moscetti
Version: 0.2.0
"""

import unittest

from lumix_g7.optimizer import (
    BLACK_LIMITED,
    FOUND,
    NEAR_WHITE,
    NO_SAFE,
    OVER,
    SAFE,
    TARGET,
    ShutterEntry,
    SiteMetrics,
    build_shutter_table,
    classify_exposure,
    find_target_shutter,
    nearest_shutter_index,
    raw_exposure_offset_ev,
    raw_exposure_target_level,
)


def site(label, mean, p99_9, p99_99, clipped=0.0):
    return SiteMetrics(label, mean, p99_9, p99_99, clipped)


def entry(display, seconds):
    return ShutterEntry(display, seconds)


class ClassifyExposureTests(unittest.TestCase):
    """Verify classification from the four CFA-site exposure summaries."""
    def test_four_states(self):
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.0, 0.0, 0.0),
                    site("G1", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            BLACK_LIMITED,
        )
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            SAFE,
        )
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 1.0),
                )
            ),
            NEAR_WHITE,
        )
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 1.0, 1.0),
                )
            ),
            OVER,
        )

    def test_g1_g2_independent(self):
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.0, 0.0, 0.0),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            BLACK_LIMITED,
        )
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 1.0, 1.0),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            OVER,
        )

    def test_g1_over_while_others_safe(self):
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.4, 1.0, 1.0),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            OVER,
        )

    def test_clipped_but_safe(self):
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.1, 0.2, 0.3, clipped=0.3),
                    site("G1", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            SAFE,
        )

    def test_black_precedes_over(self):
        self.assertEqual(
            classify_exposure(
                (
                    site("R", 0.0, 0.0, 0.0),
                    site("G1", 0.1, 1.0, 1.0),
                    site("G2", 0.1, 0.2, 0.3),
                    site("B", 0.1, 0.2, 0.3),
                )
            ),
            BLACK_LIMITED,
        )

    def test_empty_sites_raises(self):
        with self.assertRaises(ValueError):
            classify_exposure([])


class RawExposureOffsetEvTests(unittest.TestCase):
    """Verify RAW_EV from the brighter green-site high-percentile signal."""
    def green_sites(self, g1, g2):
        return (
            site("R", 0.1, 0.2, 0.3),
            site("G1", 0.1, 0.2, g1),
            site("G2", 0.1, 0.2, g2),
            site("B", 0.1, 0.2, 0.3),
        )

    def test_target_level_gives_zero(self):
        target = raw_exposure_target_level()
        self.assertEqual(raw_exposure_offset_ev(self.green_sites(target, target)), 0.0)

    def test_white_level_gives_plus_half(self):
        self.assertAlmostEqual(
            raw_exposure_offset_ev(self.green_sites(0.9, 1.0)), 0.5
        )

    def test_half_target_gives_minus_one(self):
        target = raw_exposure_target_level()
        self.assertAlmostEqual(
            raw_exposure_offset_ev(self.green_sites(target / 2, target / 2)), -1.0
        )

    def test_uses_max_of_g1_g2(self):
        self.assertAlmostEqual(
            raw_exposure_offset_ev(self.green_sites(0.5, 0.8991)), 0.347, places=3
        )
        self.assertAlmostEqual(
            raw_exposure_offset_ev(self.green_sites(0.8991, 0.5)), 0.347, places=3
        )

    def test_non_positive_level_raises(self):
        with self.assertRaises(ValueError):
            raw_exposure_offset_ev(self.green_sites(0.0, 0.0))
        with self.assertRaises(ValueError):
            raw_exposure_offset_ev(self.green_sites(-0.5, -0.5))

    def test_missing_green_site_raises(self):
        with self.assertRaises(ValueError):
            raw_exposure_offset_ev(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G1", 0.1, 0.2, 0.4),
                    site("B", 0.1, 0.2, 0.3),
                )
            )
        with self.assertRaises(ValueError):
            raw_exposure_offset_ev(
                (
                    site("R", 0.1, 0.2, 0.3),
                    site("G2", 0.1, 0.2, 0.4),
                    site("B", 0.1, 0.2, 0.3),
                )
            )
        with self.assertRaises(ValueError):
            raw_exposure_offset_ev(
                (site("R", 0.1, 0.2, 0.3), site("B", 0.1, 0.2, 0.3))
            )

    def test_classifier_unchanged(self):
        target = raw_exposure_target_level()
        self.assertEqual(
            classify_exposure(self.green_sites(target, target)), SAFE
        )
        self.assertEqual(
            classify_exposure(self.green_sites(0.9, 1.0)), NEAR_WHITE
        )


class ShutterTableTests(unittest.TestCase):
    """Verify filtering, ordering, deduplication, and optional shutter caps."""
    ENTRIES = [
        entry("4000", 1 / 4000),
        entry("500", 1 / 500),
        entry("2", 1 / 2),
        entry("1", 1.0),
        entry("3.2s", 3.2),
        entry("4s", 4.0),
        entry("8s", 8.0),
    ]

    def test_general_table_keeps_all_supported_shutters(self):
        table = build_shutter_table(self.ENTRIES)
        self.assertEqual(
            [e.seconds for e in table],
            [0.00025, 0.002, 0.5, 1.0, 3.2, 4.0, 8.0],
        )
        self.assertEqual(table[-1].display, "8s")

    def test_general_table_does_not_assume_3_2s(self):
        entries = [
            entry("2", 1 / 2),
            entry("1", 1.0),
            entry("2s", 2.0),
            entry("3s", 3.0),
            entry("4s", 4.0),
        ]
        table = build_shutter_table(entries)
        self.assertEqual([e.seconds for e in table], [0.5, 1.0, 2.0, 3.0, 4.0])
        self.assertEqual(table[-1].display, "4s")

    def test_explicit_max_shutter_respected(self):
        table = build_shutter_table(self.ENTRIES, max_shutter_seconds=1.5)
        self.assertEqual([e.seconds for e in table], [0.00025, 0.002, 0.5, 1.0])

    def test_max_shutter_is_exclusive(self):
        table = build_shutter_table(
            [entry("1/2", 0.5), entry("1", 1.0), entry("1.3s", 1.3)],
            max_shutter_seconds=1.0,
        )
        self.assertEqual([e.seconds for e in table], [0.5])

    def test_explicit_max_allows_values_beyond_4_seconds(self):
        table = build_shutter_table(
            [entry("3.2s", 3.2), entry("4s", 4.0), entry("8s", 8.0)],
            max_shutter_seconds=8.0,
        )
        self.assertEqual([e.seconds for e in table], [3.2, 4.0])

    def test_sorted_and_deduped(self):
        entries = [
            entry("2", 1.0),
            entry("1", 0.5),
            entry("1/2", 0.5),
            entry("3.2s", 3.2),
        ]
        table = build_shutter_table(entries)
        self.assertEqual([e.seconds for e in table], [0.5, 1.0, 3.2])
        self.assertEqual(table[0].display, "1")

    def test_non_positive_seconds_excluded(self):
        table = build_shutter_table(
            [
                entry("bulb", 0.0),
                entry("1/2", 0.5),
                entry("1", 1.0),
            ]
        )
        self.assertEqual([e.seconds for e in table], [0.5, 1.0])


class NearestShutterIndexTests(unittest.TestCase):
    """Verify nearest supported shutter selection in the discrete table."""
    TABLE = [
        entry("1/4", 0.25),
        entry("1/2", 0.5),
        entry("1", 1.0),
        entry("2", 2.0),
        entry("3.2s", 3.2),
    ]

    def test_nearest_shutter_index(self):
        self.assertEqual(nearest_shutter_index(self.TABLE, 0.55), 1)
        self.assertEqual(nearest_shutter_index(self.TABLE, 0.9), 2)
        self.assertEqual(nearest_shutter_index(self.TABLE, 3.4), 4)

    def test_nearest_empty_table_raises(self):
        with self.assertRaises(ValueError):
            nearest_shutter_index([], 0.5)


TARGET_TABLE = tuple(
    entry(display, seconds)
    for display, seconds in (
        ("1/8", 0.125),
        ("1/4", 0.25),
        ("1/2", 0.5),
        ("1", 1.0),
        ("1.3s", 1.3),
        ("1.6s", 1.6),
        ("2s", 2.0),
        ("2.5s", 2.5),
        ("3.2s", 3.2),
    )
)


def run_target_search(
    ev_by_index,
    start_index=None,
    table=TARGET_TABLE,
    max_shutter_seconds=4.0,
):
    calls = []

    def evaluate(index):
        calls.append(index)
        return ev_by_index[index]

    result = find_target_shutter(
        evaluate,
        table,
        start_index=start_index,
        max_shutter_seconds=max_shutter_seconds,
    )
    return result, calls


class TargetShutterSearchTests(unittest.TestCase):
    """Verify discrete search toward the measured RAW_EV target.

    Search direction is driven by measured exposure state and SAFE RAW_EV values.
    Final selection is restricted to measured SAFE candidates, with ties resolved
    conservatively in favor of the shorter shutter. No candidate is evaluated
    more than once.
    """

    def test_does_not_prefer_longer_safe_shutter(self):
        # When multiple SAFE measurements lie above the target, selection is
        # based on minimum absolute RAW_EV rather than on exposure duration.
        ev = {
            0: (SAFE, -0.3),
            1: (SAFE, -0.2),
            2: (SAFE, 0.16),
            3: (SAFE, 0.49),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=3)
        self.assertEqual(result.selected_index, 2)
        self.assertEqual(result.selected_raw_ev, 0.16)
        self.assertEqual(result.termination, FOUND)
        self.assertFalse(result.target_unbracketed)
        self.assertEqual(calls, [3, 2, 1])

    def test_negative_safe_searches_longer(self):
        ev = {
            0: (SAFE, -0.5),
            1: (SAFE, -0.1),
            2: (SAFE, 0.2),
            3: (OVER, 0.0),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=0)
        self.assertEqual(result.selected_index, 1)
        self.assertEqual(result.selected_raw_ev, -0.1)
        self.assertEqual(calls, [0, 1, 2])

    def test_positive_safe_searches_shorter(self):
        ev = {
            0: (OVER, 0.0),
            1: (SAFE, -0.05),
            2: (SAFE, 0.3),
            3: (OVER, 0.0),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=2)
        self.assertEqual(result.selected_index, 1)
        self.assertEqual(result.selected_raw_ev, -0.05)
        self.assertEqual(calls, [2, 1])

    def test_adjacent_bracketed_target_picks_min_abs_safe(self):
        # Adjacent SAFE measurements on opposite sides of the target form a
        # bracket; the candidate with the smaller absolute RAW_EV is selected.
        ev = {
            0: (BLACK_LIMITED, -9.0),
            1: (BLACK_LIMITED, -9.0),
            2: (BLACK_LIMITED, -9.0),
            3: (SAFE, -0.02),
            4: (SAFE, 0.03),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=8)
        self.assertEqual(result.selected_index, 3)
        self.assertEqual(result.selected_raw_ev, -0.02)
        self.assertFalse(result.target_unbracketed)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(calls[0], 8)
        self.assertIn(4, calls)

    def test_near_white_and_over_never_final_and_search_shorter(self):
        ev = {
            0: (BLACK_LIMITED, -9.0),
            1: (SAFE, -0.3),
            2: (SAFE, -0.1),
            3: (NEAR_WHITE, 0.5),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=8)
        self.assertEqual(result.selected_index, 2)
        self.assertEqual(result.selected_raw_ev, -0.1)
        self.assertEqual(result.termination, FOUND)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(calls[0], 8)

    def test_black_limited_searches_longer(self):
        ev = {
            0: (BLACK_LIMITED, -9.0),
            1: (BLACK_LIMITED, -9.0),
            2: (SAFE, -0.05),
            3: (SAFE, 0.2),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=0)
        self.assertEqual(result.selected_index, 2)
        self.assertEqual(result.selected_raw_ev, -0.05)
        self.assertEqual(calls, [0, 1, 2, 4, 3])

    def test_unbracketed_by_cap_selects_best_safe(self):
        # If every measured SAFE candidate remains below target, the search
        # returns the closest measured SAFE value and marks the target unbracketed.
        ev = {
            index: (SAFE, -0.9 + 0.1 * index) for index in range(9)
        }
        result, calls = run_target_search(ev)
        self.assertEqual(result.selected_index, 8)
        self.assertAlmostEqual(result.selected_raw_ev, -0.1)
        self.assertEqual(result.termination, FOUND)
        self.assertTrue(result.target_unbracketed)
        self.assertEqual(calls, [8])

    def test_exact_zero_target_terminates(self):
        ev = {
            0: (BLACK_LIMITED, -9.0),
            1: (SAFE, -0.2),
            2: (SAFE, 0.0),
            3: (SAFE, 0.3),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=8)
        self.assertEqual(result.selected_index, 2)
        self.assertEqual(result.selected_raw_ev, 0.0)
        self.assertEqual(result.termination, TARGET)
        self.assertFalse(result.target_unbracketed)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(calls[0], 8)

    def test_no_safe_at_all_returns_no_safe(self):
        ev = {
            index: (OVER, 0.0) for index in range(9)
        }
        result, calls = run_target_search(ev, start_index=8)
        self.assertIsNone(result.selected_index)
        self.assertIsNone(result.selected_raw_ev)
        self.assertEqual(result.termination, NO_SAFE)
        self.assertEqual(calls, [8, 7, 6, 4, 0])

    def test_no_index_evaluated_more_than_once(self):
        ev = {
            0: (SAFE, -0.5),
            1: (SAFE, -0.1),
            2: (SAFE, 0.2),
            3: (OVER, 0.0),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=0)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(result.evaluations, tuple(calls))

    def test_cap_keeps_four_seconds_excluded(self):
        table = TARGET_TABLE + (entry("4s", 4.0),)
        ev = {
            index: (SAFE, -1.0 + 0.1 * index) for index in range(10)
        }
        result, calls = run_target_search(ev, table=table)
        self.assertNotIn(9, calls)
        self.assertEqual(result.selected_index, 8)
        self.assertTrue(result.target_unbracketed)
        uncapped, _ = run_target_search(
            ev, table=table, max_shutter_seconds=None
        )
        self.assertEqual(uncapped.selected_index, 9)

    def test_unknown_start_index_out_of_capped_range_raises(self):
        ev = {index: (SAFE, 0.0) for index in range(9)}
        with self.assertRaises(ValueError):
            run_target_search(ev, start_index=8, max_shutter_seconds=1.0)

    def test_empty_table_raises(self):
        with self.assertRaises(ValueError):
            find_target_shutter(
                lambda index: (SAFE, 0.0),
                (),
            )

    def test_tie_prefers_shorter_shutter(self):
        ev = {
            0: (BLACK_LIMITED, -9.0),
            1: (SAFE, 0.1),
            2: (SAFE, 0.1),
            3: (OVER, 0.0),
            4: (OVER, 0.0),
            5: (OVER, 0.0),
            6: (OVER, 0.0),
            7: (OVER, 0.0),
            8: (OVER, 0.0),
        }
        result, calls = run_target_search(ev, start_index=2)
        self.assertEqual(result.selected_index, 1)
        self.assertEqual(calls, [2, 1, 0])


if __name__ == "__main__":
    unittest.main()
