"""
Lumix G7 Vision — ROI tests

Exercises ``lumix_g7.roi`` and the setup-tool JPEG annotation helper entirely
offline. The suite verifies ROI geometry, normalized coordinates, JSON
round-tripping, mapping between image dimensions, and creation of an annotated
preview without modifying the original setup photograph.

The tests treat ROI coordinates as half-open image bounds and preserve geometry
through normalized coordinates when mapping between JPEG and visible RAW
dimensions. Real JPEG data are used only for the optional annotation smoke test.

Author: Roberto Moscetti
Version: 0.2.1
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir():
    sys.path.insert(0, str(TOOLS_DIR))

try:
    from PIL import Image

    from lumix_setup import draw_roi_on_jpeg
except ImportError:
    Image = None
    draw_roi_on_jpeg = None

from lumix_g7.roi import AnalysisRoi, map_roi

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_JPEG = FIXTURES_DIR / "g7_sample_20mm.JPG"


class AnalysisRoiTests(unittest.TestCase):
    """Verify valid ROI geometry, normalized coordinates, and serialization."""
    def test_valid_roi_accepted(self):
        roi = AnalysisRoi(
            left=100, top=50, right=800, bottom=600,
            image_width=1600, image_height=1200,
        )
        self.assertEqual((roi.left, roi.top, roi.right, roi.bottom), (100, 50, 800, 600))
        self.assertEqual((roi.image_width, roi.image_height), (1600, 1200))

    def test_empty_roi_rejected(self):
        with self.assertRaises(ValueError):
            AnalysisRoi(100, 50, 100, 600, 1600, 1200)
        with self.assertRaises(ValueError):
            AnalysisRoi(100, 50, 800, 50, 1600, 1200)

    def test_roi_outside_image_rejected(self):
        with self.assertRaises(ValueError):
            AnalysisRoi(-1, 50, 800, 600, 1600, 1200)
        with self.assertRaises(ValueError):
            AnalysisRoi(100, 50, 1601, 600, 1600, 1200)
        with self.assertRaises(ValueError):
            AnalysisRoi(100, 50, 800, 1201, 1600, 1200)

    def test_normalized_coordinates(self):
        roi = AnalysisRoi(0, 0, 800, 600, 1600, 1200)
        self.assertEqual(
            (roi.left_norm, roi.top_norm, roi.right_norm, roi.bottom_norm),
            (0.0, 0.0, 0.5, 0.5),
        )
        full = AnalysisRoi(0, 0, 1600, 1200, 1600, 1200)
        self.assertEqual(
            (full.left_norm, full.top_norm, full.right_norm, full.bottom_norm),
            (0.0, 0.0, 1.0, 1.0),
        )

    def test_dict_round_trip(self):
        roi = AnalysisRoi(1152, 864, 3456, 2592, 4608, 3456)
        data = roi.to_dict()
        restored = AnalysisRoi.from_dict(json.loads(json.dumps(data)))
        self.assertEqual(restored, roi)
        self.assertIn("left_norm", data)
        self.assertIn("bottom_norm", data)


class MapRoiTests(unittest.TestCase):
    """Verify geometry-preserving ROI transfer between image dimensions."""
    def test_map_jpeg_roi_to_visible_raw(self):
        # Mapping uses normalized geometry, so equivalent regions survive the
        # small dimension difference between the JPEG and visible RAW image.
        roi = AnalysisRoi(1148, 862, 3444, 2586, 4592, 3448)
        mapped = map_roi(roi, 4608, 3464)
        self.assertEqual(
            (mapped.left, mapped.top, mapped.right, mapped.bottom),
            (1152, 866, 3456, 2598),
        )
        self.assertEqual((mapped.image_width, mapped.image_height), (4608, 3464))

    def test_map_full_roi_maps_to_full_target(self):
        roi = AnalysisRoi(0, 0, 4592, 3448, 4592, 3448)
        mapped = map_roi(roi, 4608, 3464)
        self.assertEqual(
            (mapped.left, mapped.top, mapped.right, mapped.bottom),
            (0, 0, 4608, 3464),
        )

    def test_map_preserves_normalized_geometry(self):
        roi = AnalysisRoi(100, 50, 300, 250, 400, 300)
        mapped = map_roi(roi, 800, 600)
        self.assertEqual(
            (mapped.left_norm, mapped.top_norm, mapped.right_norm, mapped.bottom_norm),
            (roi.left_norm, roi.top_norm, roi.right_norm, roi.bottom_norm),
        )
        self.assertEqual((mapped.left, mapped.top), (200, 100))

    def test_map_rejects_non_positive_target(self):
        roi = AnalysisRoi(0, 0, 10, 10, 100, 100)
        with self.assertRaises(ValueError):
            map_roi(roi, 0, 100)


@unittest.skipUnless(
    Image is not None and draw_roi_on_jpeg is not None and SAMPLE_JPEG.is_file(),
    "operator extra or sample JPEG not available",
)
class JpegAnnotationTests(unittest.TestCase):
    """Verify creation of a readable ROI preview while preserving the source JPEG."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.input_path = self.work / "input.jpg"
        shutil.copy2(SAMPLE_JPEG, self.input_path)
        self.roi = AnalysisRoi(
            1148, 862, 3444, 2586,
            image_width=4592, image_height=3448,
        )

    def test_annotated_jpeg_produced_and_original_unchanged(self):
        original = self.input_path.read_bytes()
        output = self.work / "annotated.jpg"
        draw_roi_on_jpeg(self.input_path, self.roi, output)
        self.assertTrue(output.is_file())
        with Image.open(output) as annotated:
            self.assertEqual(annotated.size, (4592, 3448))
        self.assertEqual(self.input_path.read_bytes(), original)

    def test_refuses_to_overwrite_the_original(self):
        original = self.input_path.read_bytes()
        with self.assertRaises(ValueError):
            draw_roi_on_jpeg(self.input_path, self.roi, self.input_path)
        self.assertEqual(self.input_path.read_bytes(), original)

    def test_dimension_mismatch_rejected(self):
        bad_roi = AnalysisRoi(0, 0, 10, 10, image_width=100, image_height=100)
        output = self.work / "bad.jpg"
        with self.assertRaises(ValueError):
            draw_roi_on_jpeg(self.input_path, bad_roi, output)


if __name__ == "__main__":
    unittest.main()
