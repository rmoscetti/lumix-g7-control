"""
Lumix G7 Vision — Sharpness tests

Exercises ``lumix_g7.analysis.sharpness`` with synthetic RAW mosaics so the
green-site sharpness metric can be verified independently of camera hardware
and RAW decoding. The suite covers uniform fields, known contrast patterns,
scale invariance, ROI isolation, CFA-phase preservation, and invalid inputs.

The metric is treated as a comparative local-contrast measure on the two green
CFA sites, not as an absolute image-quality or MTF estimate. A real RAW sample
is used only for an optional smoke test when the analysis backend and fixture
are available.

Author: Roberto Moscetti
Version: 0.2.1
"""

import unittest
from pathlib import Path

try:
    import numpy as np
except ImportError:  # NumPy is optional outside the analysis feature set.
    np = None

from lumix_g7.analysis.raw import RawCfaSite, RawFrame, RawMetadata
from lumix_g7.analysis.sharpness import SharpnessMetrics, sharpness_from_frame
from lumix_g7.roi import AnalysisRoi, map_roi

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_RAW = FIXTURES_DIR / "g7_sample_20mm.RW2"

SITES_BGGR = [
    (0, 0, 2, "B", "B"),
    (0, 1, 3, "G", "G1"),
    (1, 0, 1, "G", "G2"),
    (1, 1, 0, "R", "R"),
]


def _frame(values, *, black=(0, 0, 0, 0), white_level=400):
    mosaic = np.array(values, dtype=np.uint16)
    height, width = mosaic.shape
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
            for (row, col, index, code, label) in SITES_BGGR
        ),
        black_level_per_channel=black,
        white_level=white_level,
        camera_white_level_per_channel=None,
        backend_name="rawpy",
        backend_version="0.0.0",
    )
    return RawFrame(metadata=metadata, mosaic=mosaic)


class SharpnessSyntheticTests(unittest.TestCase):
    """Verify the comparative sharpness metric on deterministic synthetic mosaics."""
    @unittest.skipIf(np is None, "numpy not installed")
    def test_uniform_image_sharpness_zero(self):
        frame = _frame(np.full((6, 6), 100, dtype=np.uint16))
        result = sharpness_from_frame(frame)
        self.assertEqual(result.sharpness_G1, 0.0)
        self.assertEqual(result.sharpness_G2, 0.0)
        self.assertEqual(result.sharpness_mean, 0.0)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_known_contrast_pattern_sharpness_positive(self):
        mosaic = np.zeros((4, 4), dtype=np.uint16)
        # The contrast pattern is placed only on the G1 sensor phase.
        mosaic[0, 1] = 200
        mosaic[2, 1] = 0
        mosaic[0, 3] = 0
        mosaic[2, 3] = 200
        # G2 remains spatially uniform and should therefore contribute zero sharpness.
        mosaic[1, 0] = 100
        mosaic[1, 2] = 100
        mosaic[3, 0] = 100
        mosaic[3, 2] = 100
        frame = _frame(mosaic, white_level=400)
        result = sharpness_from_frame(frame)
        # The expected ratio comes from normalized local contrast divided by
        # mean absolute signal in the G1 view.
        self.assertAlmostEqual(result.sharpness_G1, 0.5 / 0.25)
        self.assertEqual(result.sharpness_G2, 0.0)
        self.assertAlmostEqual(result.sharpness_mean, 1.0)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_scaling_by_two_leaves_sharpness_invariant(self):
        def with_amplitude(a):
            mosaic = np.zeros((4, 4), dtype=np.uint16)
            mosaic[0, 1] = a
            mosaic[0, 3] = 0
            mosaic[2, 1] = 0
            mosaic[2, 3] = a
            mosaic[1, 0] = 100
            mosaic[1, 2] = 100
            mosaic[3, 0] = 100
            mosaic[3, 2] = 100
            return sharpness_from_frame(_frame(mosaic, white_level=400))

        base = with_amplitude(200)
        doubled = with_amplitude(400)
        self.assertAlmostEqual(base.sharpness_G1, 2.0)
        self.assertAlmostEqual(doubled.sharpness_G1, base.sharpness_G1, places=9)
        self.assertAlmostEqual(doubled.sharpness_mean, base.sharpness_mean, places=9)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_geometrically_sharper_pattern_scores_higher(self):
        # The two patterns have comparable mean signal but different local contrast,
        # so the sharper geometry should receive the higher score.
        ramp = np.zeros((4, 4), dtype=np.uint16)
        ramp[0, 1] = 0
        ramp[0, 3] = 100
        ramp[2, 1] = 200
        ramp[2, 3] = 100
        # The checkerboard introduces a stronger local transition than the ramp.
        checker = np.zeros((4, 4), dtype=np.uint16)
        checker[0, 1] = 200
        checker[2, 1] = 0
        checker[0, 3] = 0
        checker[2, 3] = 200
        for mosaic in (ramp, checker):
            mosaic[1, 0] = 100
            mosaic[1, 2] = 100
            mosaic[3, 0] = 100
            mosaic[3, 2] = 100
        soft = sharpness_from_frame(_frame(ramp, white_level=400))
        sharp = sharpness_from_frame(_frame(checker, white_level=400))
        self.assertAlmostEqual(soft.sharpness_G1, 1.0)
        self.assertAlmostEqual(sharp.sharpness_G1, 2.0)
        self.assertGreater(sharp.sharpness_G1, soft.sharpness_G1)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_g1_g2_stay_distinct(self):
        mosaic = np.zeros((4, 4), dtype=np.uint16)
        mosaic[0, 1] = 200
        mosaic[0, 3] = 0
        mosaic[2, 1] = 0
        mosaic[2, 3] = 200
        mosaic[1, 0] = 100
        mosaic[1, 2] = 100
        mosaic[3, 0] = 100
        mosaic[3, 2] = 100
        frame = _frame(mosaic, white_level=400)
        result = sharpness_from_frame(frame)
        # G1 and G2 remain independent measurements even though they share color.
        self.assertAlmostEqual(result.sharpness_G1, 2.0)
        self.assertEqual(result.sharpness_G2, 0.0)
        self.assertAlmostEqual(result.sharpness_mean, 1.0)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_roi_excludes_strong_external_edge(self):
        mosaic = np.full((6, 6), 100, dtype=np.uint16)
        mosaic[:, :4] = 400
        frame = _frame(mosaic, white_level=400)
        full = sharpness_from_frame(frame)
        roi = AnalysisRoi(4, 0, 6, 6, image_width=6, image_height=6)
        inside = sharpness_from_frame(frame, roi=roi)
        self.assertGreater(full.sharpness_G1, 0.0)
        self.assertEqual(inside.sharpness_G1, 0.0)
        self.assertEqual(inside.sharpness_G2, 0.0)
        self.assertEqual(inside.sharpness_mean, 0.0)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_odd_coordinates_keep_cfa(self):
        # A coordinate-encoded gradient makes any CFA-phase error observable when
        # the ROI starts on odd coordinates.
        y, x = np.mgrid[0:6, 0:6]
        mosaic = 50 * (y + 1) ** 2 + x
        frame = _frame(mosaic, white_level=4095)
        roi = AnalysisRoi(1, 1, 5, 5, image_width=6, image_height=6)
        result = sharpness_from_frame(frame, roi=roi)
        # The expected values come from the original full-mosaic G1/G2 phases,
        # demonstrating that ROI slicing must not re-anchor the Bayer pattern.
        self.assertAlmostEqual(result.sharpness_G1, 401 / 852)
        self.assertAlmostEqual(result.sharpness_G2, 301 / 503)
        self.assertAlmostEqual(result.sharpness_mean, (401 / 852 + 301 / 503) / 2)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_roi_too_small_raises_clear_error(self):
        frame = _frame(np.full((6, 6), 100, dtype=np.uint16))
        for roi in (
            AnalysisRoi(0, 0, 1, 1, image_width=6, image_height=6),
            AnalysisRoi(0, 0, 2, 2, image_width=6, image_height=6),
        ):
            with self.assertRaisesRegex(ValueError, "too small"):
                sharpness_from_frame(frame, roi=roi)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_zero_signal_raises_clear_error(self):
        frame = _frame(np.zeros((6, 6), dtype=np.uint16), white_level=400)
        with self.assertRaisesRegex(ValueError, "zero mean absolute signal"):
            sharpness_from_frame(frame)


class SharpnessRealFileTests(unittest.TestCase):
    """Smoke-test full-frame and ROI sharpness on a real RAW when available."""

    @unittest.skipIf(
        np is None or not SAMPLE_RAW.is_file(),
        "analysis extra or sample RAW not available",
    )
    def test_smoke_real_raw(self):
        from lumix_g7.analysis.raw import load_raw_frame

        frame = load_raw_frame(SAMPLE_RAW)
        full = sharpness_from_frame(frame)
        for value in (full.sharpness_G1, full.sharpness_G2, full.sharpness_mean):
            self.assertTrue(np.isfinite(value))
            self.assertGreaterEqual(value, 0.0)
        jpeg_roi = AnalysisRoi(
            1148, 862, 3444, 2586, image_width=4592, image_height=3448
        )
        raw_roi = map_roi(
            jpeg_roi,
            frame.metadata.visible_width,
            frame.metadata.visible_height,
        )
        inside = sharpness_from_frame(frame, roi=raw_roi)
        for value in (
            inside.sharpness_G1,
            inside.sharpness_G2,
            inside.sharpness_mean,
        ):
            self.assertTrue(np.isfinite(value))
            self.assertGreaterEqual(value, 0.0)
        self.assertEqual(SharpnessMetrics, type(inside))


if __name__ == "__main__":
    unittest.main()