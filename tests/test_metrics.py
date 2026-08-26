"""
Lumix G7 Vision — Metrics tests

Tests for RAW CFA metrics, normalization, exposure analysis, temporal SNR,
ROI-restricted measurements, and optimizer-facing metric adapters. Most cases
use deterministic synthetic frames, with one real Panasonic G7 RW2 fixture
providing an integration smoke test for RAW decoding and ROI geometry.

Author: Roberto Moscetti
Version: 0.2.1
"""

import unittest
from pathlib import Path

try:
    import numpy as np
except ImportError:  # NumPy is optional outside the analysis feature set.
    np = None

from lumix_g7.analysis.metrics import (
    SiteExposureMetrics,
    SiteSignalStatistics,
    SiteStatistics,
    SiteTemporalSnr,
    black_level_for_site,
    black_subtracted_site,
    camera_white_level_for_site,
    cfa_site_view,
    frame_exposure_metrics,
    frame_signal_statistics,
    frame_statistics,
    frame_temporal_snr,
    normalization_white_level_for_site,
    normalized_site,
    site_exposure_metrics,
    site_metrics_from_frame,
    site_signal_statistics,
    site_statistics,
    site_temporal_snr,
)
from lumix_g7.analysis.raw import RawCfaSite, RawFrame, RawMetadata
from lumix_g7.optimizer import OVER, SAFE, classify_exposure
from lumix_g7.roi import AnalysisRoi, map_roi

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_RAW = FIXTURES_DIR / "g7_sample_20mm.RW2"

# Synthetic CFA layouts store both spatial position and backend color index.
# Distinct green indices model backends that expose G1/G2 separately, while
# other fixtures below cover the common three-index case where both greens
# share one backend channel identity.
SITES = {
    "RGGB": [
        (0, 0, 0, "R", "R"),
        (0, 1, 1, "G", "G1"),
        (1, 0, 3, "G", "G2"),
        (1, 1, 2, "B", "B"),
    ],
    "BGGR": [
        (0, 0, 2, "B", "B"),
        (0, 1, 3, "G", "G1"),
        (1, 0, 1, "G", "G2"),
        (1, 1, 0, "R", "R"),
    ],
    "GRBG": [
        (0, 0, 1, "G", "G1"),
        (0, 1, 0, "R", "R"),
        (1, 0, 2, "B", "B"),
        (1, 1, 3, "G", "G2"),
    ],
    "GBRG": [
        (0, 0, 1, "G", "G1"),
        (0, 1, 2, "B", "B"),
        (1, 0, 0, "R", "R"),
        (1, 1, 3, "G", "G2"),
    ],
}

# Three-index backend case: both green sites share index 1 and remain
# distinguishable only through their sensor position.
SITES_SAME_INDEX = [
    (0, 0, 0, "R", "R"),
    (0, 1, 1, "G", "G1"),
    (1, 0, 1, "G", "G2"),
    (1, 1, 2, "B", "B"),
]


def _make_frame(
    sites,
    *,
    shape=(4, 6),
    values=None,
    black=(10, 20, 30, 40),
    camera_white=(100, 200, 300, 400),
    white_level=4095,
):
    height, width = shape
    if values is None:
        mosaic = np.arange(height * width, dtype=np.uint16).reshape(height, width)
    else:
        mosaic = np.array(values, dtype=np.uint16)
    metadata = RawMetadata(
        path="synthetic.RW2",
        raw_width=width,
        raw_height=height,
        visible_width=width,
        visible_height=height,
        top_margin=0,
        left_margin=0,
        cfa_sites=tuple(
            RawCfaSite(row, col, index, code, label)
            for (row, col, index, code, label) in sites
        ),
        black_level_per_channel=black,
        white_level=white_level,
        camera_white_level_per_channel=camera_white,
        backend_name="rawpy",
        backend_version="0.0.0",
    )
    return RawFrame(metadata=metadata, mosaic=mosaic)


def _site_of(frame, label):
    return next(s for s in frame.metadata.cfa_sites if s.label == label)


def _uniform_frame(sites, values_by_label, shape=(4, 6)):
    mosaic = np.zeros(shape, dtype=np.uint16)
    for row, col, _index, _code, label in sites:
        mosaic[row::2, col::2] = values_by_label[label]
    return _make_frame(sites, values=mosaic)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class CfaSiteViewTests(unittest.TestCase):
    """Verify CFA-site extraction across Bayer layouts without losing sensor phase."""
    def test_extraction_for_all_four_bayer_patterns(self):
        for pattern, sites in SITES.items():
            with self.subTest(pattern=pattern):
                frame = _make_frame(sites, shape=(4, 6))
                mosaic = frame.mosaic
                seen = []
                for label in ("R", "G1", "G2", "B"):
                    site = _site_of(frame, label)
                    view = cfa_site_view(frame, label)
                    self.assertEqual(
                        view.tolist(),
                        [
                            [int(v) for v in row_slice]
                            for row_slice in mosaic[site.row_offset::2, site.col_offset::2]
                        ],
                    )
                    seen.extend(view.ravel().tolist())
                # The four CFA-site views must partition the visible mosaic exactly.
                self.assertEqual(sorted(seen), list(range(mosaic.size)))

    def test_g1_g2_with_same_backend_index_are_spatially_distinct(self):
        frame = _make_frame(SITES_SAME_INDEX, shape=(4, 6))
        g1 = cfa_site_view(frame, "G1")
        g2 = cfa_site_view(frame, "G2")
        self.assertEqual(g1.tolist(), frame.mosaic[0::2, 1::2].tolist())
        self.assertEqual(g2.tolist(), frame.mosaic[1::2, 0::2].tolist())
        self.assertNotEqual(g1.tolist(), g2.tolist())

    def test_g1_g2_with_distinct_backend_indices_are_spatially_distinct(self):
        frame = _make_frame(SITES["RGGB"], shape=(4, 6))
        g1 = cfa_site_view(frame, "G1")
        g2 = cfa_site_view(frame, "G2")
        self.assertEqual(g1.tolist(), frame.mosaic[0::2, 1::2].tolist())
        self.assertEqual(g2.tolist(), frame.mosaic[1::2, 0::2].tolist())
        self.assertNotEqual(g1.tolist(), g2.tolist())

    def test_views_share_memory_with_mosaic(self):
        frame = _make_frame(SITES["BGGR"], shape=(4, 6))
        for label in ("R", "G1", "G2", "B"):
            self.assertTrue(np.shares_memory(cfa_site_view(frame, label), frame.mosaic))


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class BackendLevelMappingTests(unittest.TestCase):
    """Verify black and white levels are addressed by backend channel identity."""
    def test_black_mapping_follows_backend_color_index(self):
        # BGGR deliberately breaks any accidental equivalence between analysis
        # label order and backend channel-index order.
        frame = _make_frame(SITES["BGGR"], black=(10, 20, 30, 40))
        self.assertEqual(black_level_for_site(frame, "R"), 10)
        self.assertEqual(black_level_for_site(frame, "G1"), 40)
        self.assertEqual(black_level_for_site(frame, "G2"), 20)
        self.assertEqual(black_level_for_site(frame, "B"), 30)

    def test_camera_white_mapping_follows_backend_color_index(self):
        frame = _make_frame(SITES["BGGR"], camera_white=(100, 200, 300, 400))
        self.assertEqual(camera_white_level_for_site(frame, "R"), 100)
        self.assertEqual(camera_white_level_for_site(frame, "G1"), 400)
        self.assertEqual(camera_white_level_for_site(frame, "G2"), 200)
        self.assertEqual(camera_white_level_for_site(frame, "B"), 300)

    def test_camera_white_none_returns_none_for_every_site(self):
        frame = _make_frame(SITES["BGGR"], camera_white=None)
        for label in ("R", "G1", "G2", "B"):
            self.assertIsNone(camera_white_level_for_site(frame, label))


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class ErrorTests(unittest.TestCase):
    """Verify malformed labels and backend metadata fail explicitly."""
    def test_unknown_label_raises_value_error(self):
        frame = _make_frame(SITES["BGGR"])
        with self.assertRaises(ValueError):
            cfa_site_view(frame, "X")
        with self.assertRaises(ValueError):
            black_level_for_site(frame, "X")
        with self.assertRaises(ValueError):
            camera_white_level_for_site(frame, "X")

    def test_valid_label_not_present_raises_value_error(self):
        only_r = [site for site in SITES["BGGR"] if site[4] == "R"]
        frame = _make_frame(only_r)
        with self.assertRaises(ValueError):
            cfa_site_view(frame, "G1")

    def test_black_index_out_of_range_raises_value_error(self):
        frame = _make_frame(SITES["BGGR"], black=(10, 20))
        with self.assertRaises(ValueError):
            black_level_for_site(frame, "G1")

    def test_camera_white_index_out_of_range_raises_value_error(self):
        frame = _make_frame(SITES["BGGR"], camera_white=(100,))
        with self.assertRaises(ValueError):
            camera_white_level_for_site(frame, "G1")


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class StatisticsTests(unittest.TestCase):
    """Verify descriptive statistics on unmodified RAW mosaic samples."""
    def test_site_statistics_exact_values_including_zero(self):
        # mosaic [[0,1,2,3],[4,5,6,7]]; B at (0,0) -> pixels 0,2 (only
        # row 0 contributes at parity row 0 of a 2-row mosaic).
        frame = _make_frame(SITES["BGGR"], shape=(2, 4))
        stats = site_statistics(frame, "B")
        self.assertEqual(stats.label, "B")
        self.assertEqual(stats.count, 2)
        self.assertEqual(stats.minimum, 0)
        self.assertEqual(stats.maximum, 2)
        self.assertAlmostEqual(stats.mean, 1.0)

    def test_frame_statistics_order_and_coverage(self):
        frame = _make_frame(SITES["BGGR"], shape=(4, 6))
        stats = frame_statistics(frame)
        self.assertEqual([s.label for s in stats], ["R", "G1", "G2", "B"])
        for s in stats:
            self.assertIsInstance(s, SiteStatistics)
        self.assertEqual(sum(s.count for s in stats), frame.mosaic.size)
        # Zero-valued RAW samples are valid data and must participate in statistics.
        by_label = {s.label: s for s in stats}
        self.assertEqual(by_label["B"].minimum, 0)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class BlackSubtractedSignalTests(unittest.TestCase):
    """Verify signed black subtraction without modifying the original mosaic."""
    def test_signal_values_exact_on_deterministic_mosaic(self):
        # mosaic [[0,1,2,3],[4,5,6,7]], BGGR tile 2 3 / 1 0,
        # black=(10,20,30,40): mapping via backend_color_index gives
        # R->10, G1->40, G2->20, B->30 (NOT the label order R,G1,G2,B).
        frame = _make_frame(SITES["BGGR"], shape=(2, 4), black=(10, 20, 30, 40))
        expected = {
            "R": [-5.0, -3.0],
            "G1": [-39.0, -37.0],
            "G2": [-16.0, -14.0],
            "B": [-30.0, -28.0],
        }
        for label, values in expected.items():
            with self.subTest(label=label):
                self.assertEqual(black_subtracted_site(frame, label).ravel().tolist(), values)

    def test_raw_zero_with_positive_black_is_negative_black(self):
        # Signed conversion must happen before subtraction so under-black values
        # remain physically interpretable instead of wrapping in uint16.
        frame = _make_frame(SITES["BGGR"], shape=(2, 4), black=(10, 20, 30, 40))
        b = black_subtracted_site(frame, "B").ravel()
        self.assertEqual(b.tolist()[0], -30.0)
        self.assertNotEqual(b.tolist()[0], 65506)  # 65536 - 30

    def test_raw_equals_black_yields_zero_and_positive_above(self):
        # B=30 (black 30) -> 0.0; G1=41 (black 40), G2=21 (black 20),
        # R=11 (black 10) -> 1.0 each.
        frame = _make_frame(
            SITES["BGGR"],
            shape=(2, 2),
            values=[[30, 41], [21, 11]],
            black=(10, 20, 30, 40),
        )
        expected = {"R": 1.0, "G1": 1.0, "G2": 1.0, "B": 0.0}
        for label, value in expected.items():
            with self.subTest(label=label):
                self.assertEqual(black_subtracted_site(frame, label).ravel().tolist(), [value])

    def test_result_is_float64_and_mosaic_unchanged(self):
        frame = _make_frame(SITES["BGGR"], shape=(2, 4), black=(10, 20, 30, 40))
        before = frame.mosaic.tolist()
        dtype = frame.mosaic.dtype
        signal = black_subtracted_site(frame, "B")
        self.assertIsInstance(signal, np.ndarray)
        self.assertEqual(signal.dtype, np.float64)
        self.assertEqual(frame.mosaic.tolist(), before)
        self.assertEqual(frame.mosaic.dtype, dtype)

    def test_signal_statistics_exact(self):
        frame = _make_frame(SITES["BGGR"], shape=(2, 4), black=(10, 20, 30, 40))
        stats = site_signal_statistics(frame, "B")
        self.assertIsInstance(stats, SiteSignalStatistics)
        self.assertEqual(stats.label, "B")
        self.assertEqual(stats.black_level, 30)
        self.assertEqual(stats.count, 2)
        self.assertEqual(stats.minimum, -30.0)
        self.assertEqual(stats.maximum, -28.0)
        self.assertAlmostEqual(stats.mean, -29.0)

    def test_g1_g2_with_distinct_backend_indices(self):
        # Channel levels follow backend indices, while sample extraction remains
        # tied to each green site's spatial position.
        frame = _make_frame(SITES["RGGB"], shape=(2, 4), black=(10, 20, 30, 40))
        self.assertEqual(site_signal_statistics(frame, "G1").black_level, 20)
        self.assertEqual(site_signal_statistics(frame, "G2").black_level, 40)
        self.assertEqual(black_subtracted_site(frame, "G1").ravel().tolist(), [-19.0, -17.0])
        self.assertEqual(black_subtracted_site(frame, "G2").ravel().tolist(), [-36.0, -34.0])

    def test_g1_g2_with_same_backend_index(self):
        frame = _make_frame(SITES_SAME_INDEX, shape=(2, 4), black=(10, 20, 30, 40))
        self.assertEqual(site_signal_statistics(frame, "G1").black_level, 20)
        self.assertEqual(site_signal_statistics(frame, "G2").black_level, 20)
        self.assertEqual(black_subtracted_site(frame, "G1").ravel().tolist(), [-19.0, -17.0])
        self.assertEqual(black_subtracted_site(frame, "G2").ravel().tolist(), [-16.0, -14.0])

    def test_frame_signal_statistics_order_and_coverage(self):
        frame = _make_frame(SITES["BGGR"], shape=(2, 4), black=(10, 20, 30, 40))
        stats = frame_signal_statistics(frame)
        self.assertEqual([s.label for s in stats], ["R", "G1", "G2", "B"])
        self.assertEqual(sum(s.count for s in stats), frame.mosaic.size)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class NormalizedSignalTests(unittest.TestCase):
    """Verify per-site normalization and white-level selection policy."""
    def test_white_level_selection_with_camera_white(self):
        # BGGR tile 2 3 / 1 0, camera_white=(100,200,300,400) via
        # backend_color_index: R->100, G1->400, G2->200, B->300.
        frame = _make_frame(SITES["BGGR"], camera_white=(100, 200, 300, 400))
        expected = {"R": 100, "G1": 400, "G2": 200, "B": 300}
        for label, white in expected.items():
            with self.subTest(label=label):
                self.assertEqual(normalization_white_level_for_site(frame, label), white)

    def test_white_level_fallback_to_global_when_camera_white_none(self):
        frame = _make_frame(SITES["BGGR"], camera_white=None, white_level=4095)
        for label in ("R", "G1", "G2", "B"):
            with self.subTest(label=label):
                self.assertEqual(normalization_white_level_for_site(frame, label), 4095)

    def test_camera_white_out_of_range_raises_no_fallback(self):
        frame = _make_frame(SITES["BGGR"], camera_white=(100,), white_level=4095)
        with self.assertRaises(ValueError):
            normalization_white_level_for_site(frame, "G1")
        with self.assertRaises(ValueError):
            normalized_site(frame, "G1")

    def test_span_not_positive_raises(self):
        # A non-positive normalization span is invalid sensor metadata.
        frame = _make_frame(SITES["BGGR"], camera_white=(5, 200, 300, 400))
        with self.assertRaises(ValueError):
            normalized_site(frame, "R")
        # camera white equal to black -> zero span.
        frame = _make_frame(SITES["BGGR"], camera_white=(10, 200, 300, 400))
        with self.assertRaises(ValueError):
            normalized_site(frame, "R")
        # The same constraint applies when normalization falls back to global white.
        frame = _make_frame(SITES["BGGR"], camera_white=None, white_level=10)
        with self.assertRaises(ValueError):
            normalized_site(frame, "R")

    def test_normalized_regimes_on_deterministic_mosaic(self):
        # BGGR, black=(10,20,30,40), camera_white=(100,200,300,400):
        # B(0,0): (300, 0)  -> (==white -> 1.0, <black -> negative)
        # G1(0,1): (401, 40) -> (>white, ==black -> 0.0)
        # G2(1,0): (201, 1)  -> (>white, <black)
        # R(1,1): (101, 10)  -> (>white, ==black -> 0.0)
        frame = _make_frame(
            SITES["BGGR"],
            shape=(2, 4),
            values=[[300, 401, 0, 40], [201, 101, 1, 10]],
            black=(10, 20, 30, 40),
            camera_white=(100, 200, 300, 400),
        )
        expected = {
            "B": [(300 - 30) / 270, (0 - 30) / 270],
            "G1": [(401 - 40) / 360, 0.0],
            "G2": [(201 - 20) / 180, (1 - 20) / 180],
            "R": [(101 - 10) / 90, 0.0],
        }
        for label, values in expected.items():
            with self.subTest(label=label):
                self.assertEqual(normalized_site(frame, label).ravel().tolist(), values)
        self.assertLess(normalized_site(frame, "B").ravel().tolist()[1], 0.0)
        self.assertGreater(normalized_site(frame, "G2").ravel().tolist()[0], 1.0)

    def test_result_is_float64_and_mosaic_unchanged(self):
        frame = _make_frame(SITES["BGGR"], camera_white=(100, 200, 300, 400))
        before = frame.mosaic.tolist()
        dtype = frame.mosaic.dtype
        signal = normalized_site(frame, "B")
        self.assertEqual(signal.dtype, np.float64)
        self.assertEqual(frame.mosaic.tolist(), before)
        self.assertEqual(frame.mosaic.dtype, dtype)

    def test_g1_g2_with_distinct_backend_indices(self):
        # RGGB: G1 index 1 -> camera white 200; G2 index 3 -> camera
        # white 400; extraction remains position-driven.
        frame = _make_frame(SITES["RGGB"], shape=(2, 4), camera_white=(100, 200, 300, 400))
        self.assertEqual(normalization_white_level_for_site(frame, "G1"), 200)
        self.assertEqual(normalization_white_level_for_site(frame, "G2"), 400)
        self.assertEqual(
            normalized_site(frame, "G1").ravel().tolist(),
            [(1 - 20) / 180, (3 - 20) / 180],
        )
        self.assertEqual(
            normalized_site(frame, "G2").ravel().tolist(),
            [(4 - 40) / 360, (6 - 40) / 360],
        )


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class ExposureMetricsTests(unittest.TestCase):
    """Verify clipping, percentiles, and headroom in unclamped normalized space."""
    def _exposure_frame(self, b_values, *, white=400, black=(0, 0, 0, 0)):
        # BGGR, 2x8 mosaic: B pixels on row 0 at columns 0, 2, 4, 6.
        # Global white (no camera white) so normalized = raw / white.
        row0 = [b_values[0], 0, b_values[1], 0, b_values[2], 0, b_values[3], 0]
        return _make_frame(
            SITES["BGGR"],
            shape=(2, 8),
            values=[row0, [0] * 8],
            black=black,
            camera_white=None,
            white_level=white,
        )

    def test_raw_equal_to_white_counts_as_clipped(self):
        # A sample exactly at the selected white level is already clipped.
        frame = self._exposure_frame([400, 0, 150, 0])
        metrics = site_exposure_metrics(frame, "B")
        self.assertEqual(metrics.clipped_count, 1)
        self.assertEqual(normalized_site(frame, "B").ravel().tolist()[0], 1.0)

    def test_raw_above_white_counts_as_clipped(self):
        # B normalized: [1.25 (>white), ...] -> 1 clipped.
        frame = self._exposure_frame([500, 0, 150, 0])
        metrics = site_exposure_metrics(frame, "B")
        self.assertEqual(metrics.clipped_count, 1)
        self.assertGreater(normalized_site(frame, "B").ravel().tolist()[0], 1.0)

    def test_raw_below_white_not_clipped(self):
        # B normalized: [0.375 (<white), 0.0, 0.0, 0.0] -> nothing clipped.
        frame = self._exposure_frame([150, 0, 0, 0])
        metrics = site_exposure_metrics(frame, "B")
        self.assertEqual(metrics.clipped_count, 0)
        self.assertEqual(metrics.clipped_fraction, 0.0)

    def test_clipped_count_and_fraction_exact(self):
        # B normalized: [1.0, 0.375, 1.25, 0.0] -> 2 of 4 clipped.
        frame = self._exposure_frame([400, 150, 500, 0])
        metrics = site_exposure_metrics(frame, "B")
        self.assertEqual(metrics.count, 4)
        self.assertEqual(metrics.clipped_count, 2)
        self.assertEqual(metrics.clipped_fraction, 0.5)

    def test_percentiles_on_known_array(self):
        frame = self._exposure_frame([100, 200, 300, 500])
        signal = np.array([0.25, 0.5, 0.75, 1.25], dtype=np.float64)
        metrics = site_exposure_metrics(frame, "B")
        expected = np.percentile(signal, (99.0, 99.9, 99.99))
        self.assertEqual(metrics.p99, float(expected[0]))
        self.assertEqual(metrics.p99_9, float(expected[1]))
        self.assertEqual(metrics.p99_99, float(expected[2]))

    def test_headroom_is_one_minus_p99_9(self):
        frame = self._exposure_frame([100, 200, 300, 500])
        metrics = site_exposure_metrics(frame, "B")
        self.assertEqual(metrics.headroom_p99_9, 1.0 - metrics.p99_9)

    def test_headroom_positive_zero_negative(self):
        positive = site_exposure_metrics(self._exposure_frame([100, 200, 300, 360]), "B")
        self.assertGreater(positive.headroom_p99_9, 0.0)
        zero = site_exposure_metrics(self._exposure_frame([400, 400, 400, 400]), "B")
        self.assertEqual(zero.headroom_p99_9, 0.0)
        negative = site_exposure_metrics(self._exposure_frame([100, 200, 300, 500]), "B")
        self.assertLess(negative.headroom_p99_9, 0.0)

    def test_negative_normalized_values_included_in_percentiles(self):
        # black_level_per_channel is backend-indexed; in BGGR, B is
        # backend index 2, so the B black 40 sits at tuple position 2.
        # B raw values [0, 400, 100, 200], white 400 ->
        # normalized [-40/360, 1.0, 60/360, 160/360].
        raw = [0, 400, 100, 200]
        signal = np.array([(value - 40) / 360 for value in raw], dtype=np.float64)
        frame = self._exposure_frame(raw, black=(0, 0, 40, 0))
        metrics = site_exposure_metrics(frame, "B")
        self.assertEqual(metrics.count, 4)
        expected = np.percentile(signal, (99.0, 99.9, 99.99))
        self.assertEqual(metrics.p99, float(expected[0]))
        self.assertEqual(metrics.p99_9, float(expected[1]))
        self.assertEqual(metrics.p99_99, float(expected[2]))
        self.assertLess(metrics.p99_9, 1.0)

    def test_bggr_backend_mapping_through_normalized(self):
        # BGGR camera white (100,200,300,400): B white 300 -> value 300
        # maps to exactly 1.0 and counts clipped; G1 white 400 -> value
        # 400 maps to 1.0 and counts clipped.
        frame = _make_frame(
            SITES["BGGR"],
            shape=(2, 4),
            values=[[300, 400, 0, 40], [0, 0, 0, 0]],
            black=(10, 20, 30, 40),
            camera_white=(100, 200, 300, 400),
        )
        b = site_exposure_metrics(frame, "B")
        g1 = site_exposure_metrics(frame, "G1")
        self.assertEqual(b.clipped_count, 1)
        self.assertEqual(g1.clipped_count, 1)

    def test_frame_exposure_metrics_order(self):
        frame = self._exposure_frame([400, 150, 500, 0])
        result = frame_exposure_metrics(frame)
        self.assertEqual(
            tuple(metrics.label for metrics in result), ("R", "G1", "G2", "B")
        )
        self.assertEqual(sum(metrics.count for metrics in result), 16)

    def test_site_exposure_metrics_is_frozen_dataclass(self):
        metrics = SiteExposureMetrics(
            label="R",
            count=4,
            clipped_count=1,
            clipped_fraction=0.25,
            p99=0.9,
            p99_9=0.95,
            p99_99=0.99,
            headroom_p99_9=0.05,
        )
        self.assertEqual(metrics.label, "R")
        with self.assertRaises(AttributeError):
            metrics.clipped_count = 2


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class TemporalSnrTests(unittest.TestCase):
    """Verify temporal SNR from repeated measurements of identical sensor sites.

    The tests distinguish temporal variation from static spatial texture and
    enforce compatible geometry and normalization across all repeated frames.
    """
    # BGGR 2x4 geometry: B pixels at (0,0) and (0,2); G1 at (0,1), (0,3);
    # G2 at (1,0), (1,2); R at (1,1), (1,3). Black 0 and white_level 1000
    # so the normalized values are the raw values divided by 1000.
    SITES_BGGR = SITES["BGGR"]

    def _frame(self, b0, b1, *, white_level=1000):
        return _make_frame(
            self.SITES_BGGR,
            shape=(2, 4),
            values=[[b0, 300, b1, 300], [300, 300, 300, 300]],
            black=(0, 0, 0, 0),
            camera_white=None,
            white_level=white_level,
        )

    def test_fewer_than_two_frames_raises(self):
        with self.assertRaises(ValueError):
            site_temporal_snr([], "B")
        frame = self._frame(100, 100)
        with self.assertRaises(ValueError):
            site_temporal_snr([frame], "B")

    def test_known_signal_and_noise_exact_values(self):
        # B normalized per frame: f1 0.1/0.1, f2 0.3/0.3, f3 0.5/0.5.
        # mu_p = 0.3; var_p (ddof=1) = 0.04; noise = 0.2; SNR = 1.5.
        frames = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        metrics = site_temporal_snr(frames, "B")
        self.assertEqual(metrics.label, "B")
        self.assertEqual(metrics.frame_count, 3)
        self.assertEqual(metrics.signal_mean, 0.3)
        self.assertEqual(metrics.temporal_noise, 0.2)
        self.assertAlmostEqual(metrics.snr_linear, 1.5, places=12)
        self.assertAlmostEqual(metrics.snr_db, 20 * np.log10(1.5), places=12)
        self.assertEqual(metrics.valid_count, 2)
        self.assertEqual(metrics.excluded_clipped_count, 0)

    def test_snr_db_is_20_log10_snr_linear(self):
        frames = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        metrics = site_temporal_snr(frames, "B")
        self.assertAlmostEqual(metrics.snr_db, 20 * np.log10(metrics.snr_linear), places=12)

    def test_spatial_texture_does_not_add_temporal_noise(self):
        # Static spatial texture does not contribute to temporal noise.
        frame = self._frame(100, 900)
        metrics = site_temporal_snr([frame, frame], "B")
        self.assertEqual(metrics.temporal_noise, 0.0)
        self.assertEqual(metrics.snr_linear, float("inf"))
        self.assertEqual(metrics.snr_db, float("inf"))
        self.assertEqual(metrics.signal_mean, 0.5)

    def test_frame_to_frame_variation_increases_noise(self):
        still = [self._frame(300, 300)] * 3
        moving = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        self.assertEqual(site_temporal_snr(still, "B").temporal_noise, 0.0)
        self.assertGreater(site_temporal_snr(moving, "B").temporal_noise, 0.0)

    def test_clipped_in_any_frame_excluded(self):
        # A coordinate clipped in any replica is excluded from the complete
        # temporal stack so clipping cannot suppress apparent variance.
        frames = [
            self._frame(1000, 100),
            self._frame(1000, 300),
            self._frame(1000, 500),
        ]
        metrics = site_temporal_snr(frames, "B")
        self.assertEqual(metrics.valid_count, 1)
        self.assertEqual(metrics.excluded_clipped_count, 1)
        self.assertEqual(metrics.signal_mean, 0.3)
        self.assertEqual(metrics.temporal_noise, 0.2)
        self.assertAlmostEqual(metrics.snr_linear, 1.5, places=12)

    def test_all_clipped_raises(self):
        frames = [self._frame(1000, 1000)] * 3
        with self.assertRaises(ValueError):
            site_temporal_snr(frames, "B")

    def test_non_positive_signal_mean_raises(self):
        frames = [self._frame(0, 0)] * 3
        with self.assertRaises(ValueError):
            site_temporal_snr(frames, "B")

    def test_zero_noise_gives_inf_snr(self):
        metrics = site_temporal_snr([self._frame(300, 300)] * 3, "B")
        self.assertEqual(metrics.temporal_noise, 0.0)
        self.assertEqual(metrics.snr_linear, float("inf"))
        self.assertEqual(metrics.snr_db, float("inf"))

    def test_incompatible_mosaic_shape_raises(self):
        other = _make_frame(
            self.SITES_BGGR,
            shape=(4, 6),
            black=(0, 0, 0, 0),
            camera_white=None,
            white_level=1000,
        )
        with self.assertRaises(ValueError):
            site_temporal_snr([self._frame(100, 100), other], "B")

    def test_incompatible_site_position_raises(self):
        other = _make_frame(
            SITES["RGGB"],
            shape=(2, 4),
            black=(0, 0, 0, 0),
            camera_white=None,
            white_level=1000,
        )
        with self.assertRaises(ValueError):
            site_temporal_snr([self._frame(100, 100), other], "B")

    def test_different_black_level_between_frames_raises(self):
        other = _make_frame(
            self.SITES_BGGR,
            shape=(2, 4),
            values=[[300, 300, 300, 300], [300, 300, 300, 300]],
            black=(0, 0, 10, 0),
            camera_white=None,
            white_level=1000,
        )
        with self.assertRaises(ValueError):
            site_temporal_snr([self._frame(100, 100), other], "B")

    def test_different_white_level_between_frames_raises(self):
        other = _make_frame(
            self.SITES_BGGR,
            shape=(2, 4),
            values=[[300, 300, 300, 300], [300, 300, 300, 300]],
            black=(0, 0, 0, 0),
            camera_white=None,
            white_level=2000,
        )
        with self.assertRaises(ValueError):
            site_temporal_snr([self._frame(100, 100), other], "B")

    def test_identical_scales_give_unchanged_result(self):
        frames = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        metrics = site_temporal_snr(frames, "B")
        same_black = [
            _make_frame(
                self.SITES_BGGR,
                shape=(2, 4),
                values=[[100, 300, 100, 300], [300, 300, 300, 300]],
                black=(0, 0, 0, 0),
                camera_white=None,
                white_level=1000,
            ),
            _make_frame(
                self.SITES_BGGR,
                shape=(2, 4),
                values=[[300, 300, 300, 300], [300, 300, 300, 300]],
                black=(0, 0, 0, 0),
                camera_white=None,
                white_level=1000,
            ),
            _make_frame(
                self.SITES_BGGR,
                shape=(2, 4),
                values=[[500, 300, 500, 300], [300, 300, 300, 300]],
                black=(0, 0, 0, 0),
                camera_white=None,
                white_level=1000,
            ),
        ]
        repeated = site_temporal_snr(same_black, "B")
        self.assertEqual(repeated.signal_mean, metrics.signal_mean)
        self.assertEqual(repeated.temporal_noise, metrics.temporal_noise)
        self.assertEqual(repeated.snr_linear, metrics.snr_linear)

    def test_roi_mismatch_raises(self):
        roi = AnalysisRoi(0, 0, 2, 2, image_width=8, image_height=8)
        frames = [self._frame(100, 100), self._frame(300, 300)]
        with self.assertRaises(ValueError):
            site_temporal_snr(frames, "B", roi=roi)

    def test_roi_limits_the_signal_and_counts(self):
        # ROI covering only the B pixel at (0,0): one valid pixel.
        roi = AnalysisRoi(0, 0, 1, 1, image_width=4, image_height=2)
        frames = [self._frame(100, 300), self._frame(300, 500), self._frame(500, 700)]
        metrics = site_temporal_snr(frames, "B", roi=roi)
        self.assertEqual(metrics.valid_count, 1)
        self.assertEqual(metrics.signal_mean, 0.3)
        self.assertEqual(metrics.temporal_noise, 0.2)

    def test_sites_kept_separate(self):
        frames = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        g1 = site_temporal_snr(frames, "G1")
        g2 = site_temporal_snr(frames, "G2")
        b = site_temporal_snr(frames, "B")
        self.assertEqual(g1.temporal_noise, 0.0)
        self.assertEqual(g2.temporal_noise, 0.0)
        self.assertAlmostEqual(b.snr_linear, 1.5, places=12)

    def test_frame_temporal_snr_order(self):
        frames = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        result = frame_temporal_snr(frames)
        self.assertEqual(
            tuple(metrics.label for metrics in result), ("R", "G1", "G2", "B")
        )
        self.assertAlmostEqual(result[3].snr_linear, 1.5, places=12)

    def test_input_frames_not_modified(self):
        frames = [self._frame(100, 100), self._frame(300, 300), self._frame(500, 500)]
        before = [frame.mosaic.tolist() for frame in frames]
        site_temporal_snr(frames, "B")
        self.assertEqual([frame.mosaic.tolist() for frame in frames], before)

    def test_site_temporal_snr_is_frozen_dataclass(self):
        metrics = SiteTemporalSnr(
            label="B",
            frame_count=3,
            signal_mean=0.3,
            temporal_noise=0.2,
            snr_linear=1.5,
            snr_db=3.5,
            valid_count=2,
            excluded_clipped_count=0,
        )
        self.assertEqual(metrics.label, "B")
        with self.assertRaises(AttributeError):
            metrics.signal_mean = 1.0


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class SiteMetricsAdapterTests(unittest.TestCase):
    """Verify conversion from RAW metrics into the optimizer's four-site model."""
    # The default synthetic levels make every CFA site share the same
    # normalized SAFE signal despite different black and white levels.

    SAFE_VALUES = {"R": 50, "G1": 100, "G2": 200, "B": 150}

    def test_returns_exactly_r_g1_g2_b(self):
        frame = _uniform_frame(SITES["RGGB"], self.SAFE_VALUES)
        self.assertEqual(
            [m.label for m in site_metrics_from_frame(frame)],
            ["R", "G1", "G2", "B"],
        )

    def test_mean_signal_matches_black_white_normalization(self):
        frame = _uniform_frame(SITES["RGGB"], self.SAFE_VALUES)
        for metrics in site_metrics_from_frame(frame):
            expected = float(normalized_site(frame, metrics.label).mean())
            self.assertAlmostEqual(metrics.mean_signal, expected)
            self.assertAlmostEqual(metrics.mean_signal, 4 / 9)

    def test_percentiles_and_clipping_coincide_with_exposure_metrics(self):
        frame = _make_frame(SITES["RGGB"])
        exposure = {m.label: m for m in frame_exposure_metrics(frame)}
        for metrics in site_metrics_from_frame(frame):
            self.assertEqual(metrics.p99_9, exposure[metrics.label].p99_9)
            self.assertEqual(metrics.p99_99, exposure[metrics.label].p99_99)
            self.assertEqual(
                metrics.clipped_fraction, exposure[metrics.label].clipped_fraction
            )

    def test_safe_frame_classified_safe(self):
        frame = _uniform_frame(SITES["RGGB"], self.SAFE_VALUES)
        self.assertEqual(
            classify_exposure(site_metrics_from_frame(frame)), SAFE
        )

    def test_saturated_site_classified_over(self):
        values = dict(self.SAFE_VALUES, G1=320)
        frame = _uniform_frame(SITES["RGGB"], values)
        self.assertEqual(
            classify_exposure(site_metrics_from_frame(frame)), OVER
        )

    def test_g1_g2_independent(self):
        values = dict(self.SAFE_VALUES, G2=500)
        frame = _uniform_frame(SITES["RGGB"], values)
        metrics = {m.label: m for m in site_metrics_from_frame(frame)}
        self.assertEqual(classify_exposure(tuple(metrics.values())), OVER)
        self.assertGreaterEqual(metrics["G2"].p99_9, 1.0)
        self.assertLess(metrics["G1"].p99_9, 1.0)

        values = dict(self.SAFE_VALUES, G1=320)
        frame = _uniform_frame(SITES["RGGB"], values)
        metrics = {m.label: m for m in site_metrics_from_frame(frame)}
        self.assertEqual(classify_exposure(tuple(metrics.values())), OVER)
        self.assertGreaterEqual(metrics["G1"].p99_9, 1.0)
        self.assertLess(metrics["G2"].p99_9, 1.0)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class RoiMetricsTests(unittest.TestCase):
    """Verify ROI-restricted metrics while preserving full-mosaic CFA identity."""
    # The paired scenes place identical saturation either outside or inside
    # the ROI, separating local analysis from full-frame exposure state.

    ROI = AnalysisRoi(4, 4, 6, 6, 8, 8)

    def _scene(self, saturated_rows):
        mosaic = np.full((8, 8), 100, dtype=np.uint16)
        mosaic[saturated_rows, :] = 400
        return _make_frame(
            SITES["BGGR"],
            shape=(8, 8),
            values=mosaic,
            black=(0, 0, 0, 0),
            camera_white=None,
            white_level=400,
        )

    def test_roi_none_equals_full_frame(self):
        frame = self._scene(slice(0, 4))
        self.assertEqual(
            site_metrics_from_frame(frame),
            site_metrics_from_frame(frame, roi=None),
        )

    def test_saturation_outside_roi_does_not_change_roi_metrics(self):
        frame = self._scene(slice(0, 4))
        roi_metrics = site_metrics_from_frame(frame, roi=self.ROI)
        for metrics in roi_metrics:
            self.assertLess(metrics.p99_9, 1.0)
            self.assertEqual(metrics.clipped_fraction, 0.0)
            self.assertAlmostEqual(metrics.mean_signal, 0.25)
        self.assertEqual(classify_exposure(roi_metrics), SAFE)

    def test_same_saturation_still_affects_full_frame(self):
        frame = self._scene(slice(0, 4))
        full_metrics = site_metrics_from_frame(frame)
        self.assertEqual(classify_exposure(full_metrics), OVER)
        for metrics in full_metrics:
            self.assertGreaterEqual(metrics.p99_9, 1.0)

    def test_saturation_inside_roi_is_detected(self):
        frame = self._scene(slice(4, 8))
        roi_metrics = site_metrics_from_frame(frame, roi=self.ROI)
        self.assertEqual(classify_exposure(roi_metrics), OVER)
        for metrics in roi_metrics:
            self.assertGreaterEqual(metrics.p99_9, 1.0)
            self.assertGreater(metrics.clipped_fraction, 0.0)

    def test_roi_with_wrong_dimensions_rejected(self):
        frame = self._scene(slice(0, 4))
        wrong = AnalysisRoi(0, 0, 2, 2, 4, 4)
        with self.assertRaises(ValueError):
            site_metrics_from_frame(frame, roi=wrong)
        with self.assertRaises(ValueError):
            cfa_site_view(frame, "B", roi=wrong)
        with self.assertRaises(ValueError):
            black_subtracted_site(frame, "B", roi=wrong)
        with self.assertRaises(ValueError):
            normalized_site(frame, "B", roi=wrong)
        with self.assertRaises(ValueError):
            site_exposure_metrics(frame, "B", roi=wrong)

    def _encoded_frame(self):
        # Encode coordinates directly in pixel values so CFA-phase mistakes are visible.
        y, x = np.mgrid[0:6, 0:6]
        return _make_frame(
            SITES["BGGR"],
            shape=(6, 6),
            values=y * 100 + x,
            black=(0, 0, 0, 0),
            camera_white=None,
            white_level=4095,
        )

    def _roi_samples(self, frame, roi):
        return {
            label: black_subtracted_site(frame, label, roi=roi).ravel().tolist()
            for label in ("R", "G1", "G2", "B")
        }

    def test_cfa_identity_with_odd_left(self):
        roi = AnalysisRoi(1, 0, 5, 4, 6, 6)
        samples = self._roi_samples(self._encoded_frame(), roi)
        self.assertEqual(samples["B"], [2, 4, 202, 204])
        self.assertEqual(samples["G1"], [1, 3, 201, 203])
        self.assertEqual(samples["G2"], [102, 104, 302, 304])
        self.assertEqual(samples["R"], [101, 103, 301, 303])

    def test_cfa_identity_with_odd_top(self):
        roi = AnalysisRoi(0, 1, 4, 5, 6, 6)
        samples = self._roi_samples(self._encoded_frame(), roi)
        self.assertEqual(samples["B"], [200, 202, 400, 402])
        self.assertEqual(samples["G1"], [201, 203, 401, 403])
        self.assertEqual(samples["G2"], [100, 102, 300, 302])
        self.assertEqual(samples["R"], [101, 103, 301, 303])

    def test_cfa_identity_with_both_odd(self):
        roi = AnalysisRoi(1, 1, 5, 5, 6, 6)
        samples = self._roi_samples(self._encoded_frame(), roi)
        self.assertEqual(samples["B"], [202, 204, 402, 404])
        self.assertEqual(samples["G1"], [201, 203, 401, 403])
        self.assertEqual(samples["G2"], [102, 104, 302, 304])
        self.assertEqual(samples["R"], [101, 103, 301, 303])


@unittest.skipUnless(
    np is not None and SAMPLE_RAW.is_file(),
    "analysis extra or sample RW2 not available",
)
class RealFileRoiSmokeTests(unittest.TestCase):
    """Smoke-test JPEG-to-RAW ROI mapping and metrics on a real sample when available."""
    def test_real_pair_geometry_mapping_and_metrics(self):
        from lumix_g7.analysis.raw import load_raw_frame

        frame = load_raw_frame(SAMPLE_RAW)
        self.assertEqual(
            (frame.metadata.visible_width, frame.metadata.visible_height),
            (4608, 3464),
        )
        jpeg_roi = AnalysisRoi(1148, 862, 3444, 2586, 4592, 3448)
        raw_roi = map_roi(jpeg_roi, 4608, 3464)
        self.assertEqual(
            (raw_roi.left, raw_roi.top, raw_roi.right, raw_roi.bottom),
            (1152, 866, 3456, 2598),
        )
        full = site_metrics_from_frame(frame)
        partial = site_metrics_from_frame(frame, roi=raw_roi)
        self.assertEqual([m.label for m in full], ["R", "G1", "G2", "B"])
        self.assertEqual([m.label for m in partial], ["R", "G1", "G2", "B"])
        with self.assertRaises(ValueError):
            site_metrics_from_frame(frame, roi=jpeg_roi)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class ModuleImportTests(unittest.TestCase):
    """Protect the public API exposed by ``lumix_g7.analysis.metrics``."""
    def test_public_api_exposed(self):
        import lumix_g7.analysis.metrics as metrics

        for name in (
            "cfa_site_view",
            "black_level_for_site",
            "camera_white_level_for_site",
            "site_statistics",
            "frame_statistics",
            "SiteStatistics",
            "black_subtracted_site",
            "site_signal_statistics",
            "frame_signal_statistics",
            "SiteSignalStatistics",
            "normalization_white_level_for_site",
            "normalized_site",
            "SiteExposureMetrics",
            "site_exposure_metrics",
            "frame_exposure_metrics",
            "site_metrics_from_frame",
            "SiteTemporalSnr",
            "site_temporal_snr",
            "frame_temporal_snr",
        ):
            self.assertTrue(hasattr(metrics, name))


if __name__ == "__main__":
    unittest.main()
