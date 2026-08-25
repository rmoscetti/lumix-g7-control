"""
Lumix G7 Vision — EXIF reader tests

Exercises ``lumix_g7.analysis.exif`` with both a real JPEG sample, when
available, and a synthetic JPEG without EXIF metadata. The tests verify that
focal length is read from valid EXIF data and that missing metadata is reported
as ``None`` rather than replaced with an inferred value.

Pillow remains optional: tests that require it are skipped cleanly when the
dependency is not installed.

Author: Roberto Moscetti
Version: 0.2.0
"""

import tempfile
import unittest
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # Pillow is optional for EXIF-related functionality.
    Image = None

from lumix_g7.analysis.exif import focal_length_mm_from_jpeg

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_JPEG = FIXTURES_DIR / "g7_sample_20mm.JPG"


class FocalLengthTests(unittest.TestCase):
    """Regression tests for JPEG focal-length extraction and missing metadata."""
    @unittest.skipIf(Image is None, "Pillow not installed")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_real_jpeg_focal_length(self):
        self.assertAlmostEqual(focal_length_mm_from_jpeg(SAMPLE_JPEG), 20.0)

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_jpeg_without_exif_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain.jpg"
            Image.new("RGB", (8, 8)).save(plain, format="JPEG")
            self.assertIsNone(focal_length_mm_from_jpeg(plain))


if __name__ == "__main__":
    unittest.main()