"""
Lumix G7 Vision — RAW decoder tests

Exercises ``lumix_g7.analysis.raw`` with synthetic backend objects so RAW-frame
construction, CFA interpretation, metadata extraction, buffer ownership, and
error handling can be verified without camera hardware or real decoder I/O.

The tests deliberately separate visible CFA geometry from backend channel
indices and from the full-sensor pattern. Real RAW samples are used only for
optional smoke checks of acquisition and focal-length metadata when the analysis
backend and sample files are available.

Author: Roberto Moscetti
Version: 0.2.1
"""

import importlib.metadata
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from lumix_g7.analysis import raw as raw_module
from lumix_g7.analysis.raw import (
    UnsupportedCfaError,
    load_raw_frame,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

try:
    import numpy as np
except ImportError:  # NumPy is optional outside the analysis feature set.
    np = None

_VALUES = [[100, 101], [102, 103]]


class _Sizes:
    def __init__(
        self, *, raw_width, raw_height, width, height, top_margin, left_margin
    ):
        self.raw_width = raw_width
        self.raw_height = raw_height
        self.width = width
        self.height = height
        self.top_margin = top_margin
        self.left_margin = left_margin


class _FakeRaw:
    def __init__(
        self,
        *,
        visible,
        colors_visible,
        color_desc,
        num_colors,
        raw_width,
        raw_height,
        width,
        height,
        top_margin=0,
        left_margin=0,
        black_level_per_channel=(15, 16, 16, 15),
        white_level=1023,
        camera_white_level_per_channel=None,
        pattern=None,
    ):
        self.sizes = _Sizes(
            raw_width=raw_width,
            raw_height=raw_height,
            width=width,
            height=height,
            top_margin=top_margin,
            left_margin=left_margin,
        )
        self.raw_image_visible = visible
        self.raw_colors_visible = colors_visible
        self.color_desc = color_desc
        self.num_colors = num_colors
        self.black_level_per_channel = black_level_per_channel
        self.white_level = white_level
        self.camera_white_level_per_channel = camera_white_level_per_channel
        self.raw_pattern = pattern
        self.closed = False

    def close(self):
        self.closed = True


def _color_tile(pattern, desc="RGBG"):
    index = {}
    for i, ch in enumerate(desc):
        if ch not in index:
            index[ch] = i
    return [[index[pattern[2 * r + c]] for c in range(2)] for r in range(2)]


def _repeat(tile, height, width):
    return [[tile[r % 2][c % 2] for c in range(width)] for r in range(height)]


def _build(
    pattern, *, desc="RGBG", height=8, width=12, values=_VALUES, num_colors=4, **kwargs
):
    colors = _repeat(_color_tile(pattern, desc), height, width)
    mosaic = _repeat(values, height, width)
    fake = _FakeRaw(
        visible=mosaic,
        colors_visible=colors,
        color_desc=desc.encode("latin-1"),
        num_colors=num_colors,
        raw_width=width,
        raw_height=height,
        width=width,
        height=height,
        **kwargs,
    )
    return raw_module._build_frame("sample.RW2", fake), fake


def _labels(metadata):
    return {(s.row_offset, s.col_offset): s.label for s in metadata.cfa_sites}


class CoreIndependenceTests(unittest.TestCase):
    """Verify that importing the core package does not require analysis backends."""
    def test_core_import_works_without_analysis_backend(self):
        # Re-importing inside a blocked dependency context proves that the core
        # package does not import the optional analysis stack as a side effect.
        for name in ("lumix_g7", "lumix_g7.analysis", "lumix_g7.analysis.raw"):
            sys.modules.pop(name, None)
        with patch.dict(sys.modules, {"rawpy": None, "numpy": None}):
            import lumix_g7
            from lumix_g7 import LumixCamera

            self.assertTrue(callable(LumixCamera))
            self.assertNotIn("lumix_g7.analysis", sys.modules)

    def test_analysis_modules_import_without_loading_backend(self):
        with patch.dict(sys.modules, {"rawpy": None, "numpy": None}):
            import lumix_g7.analysis
            import lumix_g7.analysis.raw

            self.assertIsNotNone(lumix_g7.analysis.raw.load_raw_frame)


class MissingDependencyTests(unittest.TestCase):
    """Verify clear failures when optional RAW-analysis dependencies are unavailable."""
    def test_loader_raises_clear_import_error_when_rawpy_missing(self):
        with patch.dict(sys.modules, {"rawpy": None}):
            with self.assertRaises(ImportError) as context:
                load_raw_frame("sample.RW2")
            self.assertIn("lumix-g7-vision[analysis]", str(context.exception))

    def test_builder_raises_clear_import_error_when_numpy_missing(self):
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 4, 4),
            colors_visible=_repeat(_color_tile("RGGB"), 4, 4),
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=4,
            raw_height=4,
            width=4,
            height=4,
        )
        with patch.dict(sys.modules, {"numpy": None}):
            with self.assertRaises(ImportError) as context:
                raw_module._build_frame("sample.RW2", fake)
            self.assertIn("lumix-g7-vision[analysis]", str(context.exception))


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class OwnershipTests(unittest.TestCase):
    """Verify that decoded mosaics outlive and are independent of backend buffers."""
    def test_owned_mosaic_is_independent_from_backend(self):
        source = [[100 + (r + c) % 7 for c in range(6)] for r in range(4)]
        if np is not None:
            source = np.array(source, dtype=np.uint16)
        colors = _repeat(_color_tile("RGGB"), 4, 6)
        fake = _FakeRaw(
            visible=source,
            colors_visible=colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=6,
            raw_height=4,
            width=6,
            height=4,
        )
        frame = raw_module._build_frame("sample.RW2", fake)

        expected = [[100 + (r + c) % 7 for c in range(6)] for r in range(4)]
        self.assertEqual(frame.mosaic.tolist(), expected)
        if np is not None:
            self.assertIs(np.uint16, frame.mosaic.dtype.type)
            self.assertFalse(np.shares_memory(frame.mosaic, source))
            source[0, 0] = 0
            self.assertEqual(int(frame.mosaic[0, 0]), expected[0][0])

        fake.close()
        self.assertEqual(frame.mosaic.tolist(), expected)

    def test_load_raw_frame_closes_backend_after_build(self):
        _, fake = _build("RGGB")
        module = types.SimpleNamespace(imread=lambda path: fake)
        with patch.dict(sys.modules, {"rawpy": module}):
            frame = load_raw_frame("sample.RW2")
        self.assertTrue(fake.closed)
        self.assertEqual(frame.metadata.path, "sample.RW2")
        self.assertEqual(frame.mosaic.tolist(), _repeat(_VALUES, 8, 12))


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class VisibleCfaTests(unittest.TestCase):
    """Verify CFA phase from the visible color map rather than the full RAW pattern."""
    def test_visible_cfa_follows_visible_colors_not_raw_pattern(self):
        # Cropping by odd top/left margins changes the visible Bayer phase, so
        # analysis must trust ``raw_colors_visible`` rather than the full RAW tile.
        full_colors = _repeat(_color_tile("RGGB"), 8, 12)
        full_values = _repeat(_VALUES, 8, 12)
        top, left = 1, 1
        visible_colors = [row[left : left + 10] for row in full_colors[top : top + 6]]
        visible_values = [row[left : left + 10] for row in full_values[top : top + 6]]
        fake = _FakeRaw(
            visible=visible_values,
            colors_visible=visible_colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=12,
            raw_height=8,
            width=10,
            height=6,
            top_margin=top,
            left_margin=left,
            pattern=_color_tile("RGGB"),
        )
        frame = raw_module._build_frame("sample.RW2", fake)

        self.assertEqual(
            _labels(frame.metadata),
            {(0, 0): "B", (0, 1): "G1", (1, 0): "G2", (1, 1): "R"},
        )
        self.assertEqual(frame.metadata.raw_width, 12)
        self.assertEqual(frame.metadata.raw_height, 8)
        self.assertEqual(frame.metadata.visible_width, 10)
        self.assertEqual(frame.metadata.visible_height, 6)
        self.assertEqual(frame.metadata.top_margin, 1)
        self.assertEqual(frame.metadata.left_margin, 1)
        self.assertEqual(frame.mosaic.tolist(), visible_values)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class CfaMappingTests(unittest.TestCase):
    """Verify Bayer-site labels, spatial offsets, and backend channel identities."""
    def _assert_mapping(self, pattern, expected, desc="RGBG"):
        frame, _ = _build(pattern, desc=desc)
        self.assertEqual(_labels(frame.metadata), expected)

    def test_mapping_rggb(self):
        self._assert_mapping("RGGB", {(0, 0): "R", (0, 1): "G1", (1, 0): "G2", (1, 1): "B"})

    def test_mapping_bggr(self):
        self._assert_mapping("BGGR", {(0, 0): "B", (0, 1): "G1", (1, 0): "G2", (1, 1): "R"})

    def test_mapping_grbg(self):
        self._assert_mapping("GRBG", {(0, 0): "G1", (0, 1): "R", (1, 0): "B", (1, 1): "G2"})

    def test_mapping_gbrg(self):
        self._assert_mapping("GBRG", {(0, 0): "G1", (0, 1): "B", (1, 0): "R", (1, 1): "G2"})

    def test_sites_record_backend_color_index_and_code(self):
        # Backend color codes and indices are retained independently of the
        # analysis labels assigned to the four visible Bayer sites.
        frame, _ = _build("RGGB", desc="RGBG")
        sites = {s.label: s for s in frame.metadata.cfa_sites}
        self.assertEqual(sites["R"].backend_color_index, 0)
        self.assertEqual(sites["R"].color_code, "R")
        self.assertEqual(sites["B"].backend_color_index, 2)
        self.assertEqual(sites["B"].color_code, "B")
        self.assertEqual(sites["G1"].color_code, "G")
        self.assertEqual(sites["G2"].color_code, "G")

    def test_g1_g2_with_same_backend_color_index(self):
        # When both greens share one backend index, sensor position alone must
        # still preserve distinct G1 and G2 analysis identities.
        frame, _ = _build("RGGB", desc="RGB", num_colors=3)
        g1 = next(s for s in frame.metadata.cfa_sites if s.label == "G1")
        g2 = next(s for s in frame.metadata.cfa_sites if s.label == "G2")
        self.assertEqual((g1.row_offset, g1.col_offset), (0, 1))
        self.assertEqual((g2.row_offset, g2.col_offset), (1, 0))
        self.assertEqual(g1.backend_color_index, 1)
        self.assertEqual(g2.backend_color_index, 1)

    def test_g1_g2_order_with_distinct_backend_indices(self):
        # With distinct backend green indices, G1/G2 labels still follow spatial
        # ordering rather than numeric channel-index ordering.
        colors = _repeat([[0, 1], [3, 2]], 4, 4)
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 4, 4),
            colors_visible=colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=4,
            raw_height=4,
            width=4,
            height=4,
        )
        frame = raw_module._build_frame("sample.RW2", fake)
        g1 = next(s for s in frame.metadata.cfa_sites if s.label == "G1")
        g2 = next(s for s in frame.metadata.cfa_sites if s.label == "G2")
        self.assertEqual((g1.row_offset, g1.col_offset), (0, 1))
        self.assertEqual(g1.backend_color_index, 1)
        self.assertEqual((g2.row_offset, g2.col_offset), (1, 0))
        self.assertEqual(g2.backend_color_index, 3)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class LevelPreservationTests(unittest.TestCase):
    """Verify preservation of RAW mosaic values and decoder-reported sensor levels."""
    def test_black_white_levels_preserved(self):
        frame, _ = _build(
            "RGGB",
            black_level_per_channel=(15, 16, 16, 15),
            white_level=1023,
            camera_white_level_per_channel=(1019, 1023, 1023, 1019),
        )
        metadata = frame.metadata
        self.assertEqual(metadata.black_level_per_channel, (15, 16, 16, 15))
        self.assertEqual(metadata.white_level, 1023)
        self.assertEqual(
            metadata.camera_white_level_per_channel, (1019, 1023, 1023, 1019)
        )
        # Decoding preserves sensor samples verbatim; scientific normalization is
        # performed later by the metrics layer.
        self.assertEqual(frame.mosaic.tolist(), _repeat(_VALUES, 8, 12))

    def test_camera_white_level_optional_none(self):
        frame, _ = _build("RGGB", camera_white_level_per_channel=None)
        self.assertIsNone(frame.metadata.camera_white_level_per_channel)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class FocalLengthMetadataTests(unittest.TestCase):
    """Verify focal-length extraction and conservative handling of invalid metadata."""
    def _frame_with_other(self, other):
        frame, fake = _build("RGGB")
        fake.other = other
        return raw_module._build_frame("sample.RW2", fake), fake

    def test_focal_length_read_from_backend_other(self):
        frame, _ = self._frame_with_other(
            types.SimpleNamespace(focal_length=18.0)
        )
        self.assertEqual(frame.metadata.focal_length_mm, 18.0)

    def test_zero_focal_length_becomes_none(self):
        frame, _ = self._frame_with_other(
            types.SimpleNamespace(focal_length=0.0)
        )
        self.assertIsNone(frame.metadata.focal_length_mm)

    def test_missing_backend_other_becomes_none(self):
        frame, _ = _build("RGGB")
        self.assertIsNone(frame.metadata.focal_length_mm)

    def test_non_numeric_focal_length_becomes_none(self):
        frame, _ = self._frame_with_other(
            types.SimpleNamespace(focal_length="n/a")
        )
        self.assertIsNone(frame.metadata.focal_length_mm)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class AcquisitionMetadataTests(unittest.TestCase):
    """Verify extraction of ISO, shutter, aperture, focal length, and camera time."""
    def test_iso_shutter_aperture_read(self):
        frame, fake = _build("RGGB")
        fake.other = types.SimpleNamespace(
            iso_speed=320.0,
            shutter_speed=1.3,
            aperture=8.0,
            focal_length=18.0,
        )
        frame = raw_module._build_frame("sample.RW2", fake)
        metadata = frame.metadata
        self.assertEqual(metadata.iso_speed, 320.0)
        self.assertEqual(metadata.shutter_speed, 1.3)
        self.assertEqual(metadata.aperture, 8.0)
        self.assertEqual(metadata.focal_length_mm, 18.0)

    def test_camera_timestamp_read(self):
        frame, fake = _build("RGGB")
        stamp = datetime(2026, 8, 16, 11, 14, 26)
        fake.other = types.SimpleNamespace(timestamp=stamp)
        frame = raw_module._build_frame("sample.RW2", fake)
        self.assertEqual(frame.metadata.camera_timestamp, stamp)

    def test_missing_values_become_none(self):
        frame, _ = _build("RGGB")
        metadata = frame.metadata
        self.assertIsNone(metadata.iso_speed)
        self.assertIsNone(metadata.shutter_speed)
        self.assertIsNone(metadata.aperture)
        self.assertIsNone(metadata.camera_timestamp)

    def test_invalid_values_become_none(self):
        frame, fake = _build("RGGB")
        fake.other = types.SimpleNamespace(
            iso_speed=0,
            shutter_speed="n/a",
            aperture=None,
            timestamp="2026:08:16",
        )
        frame = raw_module._build_frame("sample.RW2", fake)
        metadata = frame.metadata
        self.assertIsNone(metadata.iso_speed)
        self.assertIsNone(metadata.shutter_speed)
        self.assertIsNone(metadata.aperture)
        self.assertIsNone(metadata.camera_timestamp)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class RealFileFocalLengthTests(unittest.TestCase):
    """Smoke-test focal-length metadata on known RAW samples when available."""
    SAMPLES = (
        (FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2", 18.0),
        (FIXTURES_DIR / "g7_sample_20mm.RW2", 20.0),
    )

    def test_real_files_focal_length(self):
        missing = [str(path) for path, _ in self.SAMPLES if not path.is_file()]
        if missing:
            self.skipTest(f"sample RAWs not available: {missing}")
        try:
            import rawpy  # noqa: F401
        except ImportError:
            self.skipTest("analysis extra not installed")
        for path, expected in self.SAMPLES:
            frame = load_raw_frame(path)
            self.assertEqual(frame.metadata.focal_length_mm, expected, path)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class RealFileAcquisitionTests(unittest.TestCase):
    """Smoke-test acquisition metadata on known RAW samples when available."""
    SAMPLES = (
        # Expected acquisition metadata for known RAW fixtures.
        (FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2", 320.0, 1.0, 8.0, 18.0),
        (FIXTURES_DIR / "g7_sample_20mm.RW2", 800.0, 0.0007692307692307692, 5.0, 20.0),
    )

    def test_real_files_acquisition_metadata(self):
        missing = [str(path) for path, *_ in self.SAMPLES if not path.is_file()]
        if missing:
            self.skipTest(f"sample RAWs not available: {missing}")
        try:
            import rawpy  # noqa: F401
        except ImportError:
            self.skipTest("analysis extra not installed")
        for path, iso, shutter, aperture, focal in self.SAMPLES:
            metadata = load_raw_frame(path).metadata
            self.assertEqual(metadata.iso_speed, iso, path)
            self.assertAlmostEqual(metadata.shutter_speed, shutter, places=6, msg=path)
            self.assertEqual(metadata.aperture, aperture, path)
            self.assertEqual(metadata.focal_length_mm, focal, path)
            self.assertIsInstance(metadata.camera_timestamp, datetime, path)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class UnsupportedCfaTests(unittest.TestCase):
    """Verify rejection of unsupported or internally inconsistent CFA layouts."""
    def test_wrong_color_counts_fail(self):
        colors = _repeat(_color_tile("RRGB"), 4, 4)
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 4, 4),
            colors_visible=colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=4,
            raw_height=4,
            width=4,
            height=4,
        )
        with self.assertRaises(UnsupportedCfaError) as context:
            raw_module._build_frame("sample.RW2", fake)
        self.assertIn("Bayer", str(context.exception))

    def test_correct_counts_but_invalid_bayer_geometry_fails(self):
        # Correct color counts alone do not define a valid Bayer pattern; red and
        # blue must occupy opposite corners of one of the four standard layouts.
        colors = _repeat([[0, 1], [2, 1]], 4, 4)
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 4, 4),
            colors_visible=colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=4,
            raw_height=4,
            width=4,
            height=4,
        )
        with self.assertRaises(UnsupportedCfaError) as context:
            raw_module._build_frame("sample.RW2", fake)
        self.assertIn("Bayer", str(context.exception))

    def test_non_periodic_layout_fails(self):
        colors = [[(r + c) % 4 for c in range(8)] for r in range(8)]
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 8, 8),
            colors_visible=colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=8,
            raw_height=8,
            width=8,
            height=8,
        )
        with self.assertRaises(UnsupportedCfaError):
            raw_module._build_frame("sample.RW2", fake)

    def test_color_index_outside_description_fails(self):
        # An index absent from ``color_desc`` cannot be assigned a speculative color.
        colors = _repeat([[0, 1], [1, 4]], 4, 4)
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 4, 4),
            colors_visible=colors,
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=4,
            raw_height=4,
            width=4,
            height=4,
        )
        with self.assertRaises(UnsupportedCfaError):
            raw_module._build_frame("sample.RW2", fake)

    def test_missing_visible_color_map_fails(self):
        _, fake = _build("RGGB")
        fake.raw_colors_visible = None
        with self.assertRaises(UnsupportedCfaError):
            raw_module._build_frame("sample.RW2", fake)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class ShapeValidationTests(unittest.TestCase):
    """Verify controlled failures for incompatible mosaic and visible-CFA shapes."""
    def test_mosaic_not_2d_fails(self):
        fake = _FakeRaw(
            visible=[100, 101, 102, 103],
            colors_visible=_repeat(_color_tile("RGGB"), 2, 2),
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=2,
            raw_height=2,
            width=2,
            height=2,
        )
        with self.assertRaises(ValueError):
            raw_module._build_frame("sample.RW2", fake)

    def test_mosaic_shape_mismatch_with_visible_size_fails(self):
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 6, 10),
            colors_visible=_repeat(_color_tile("RGGB"), 6, 10),
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=12,
            raw_height=8,
            width=12,
            height=8,
        )
        with self.assertRaises(ValueError):
            raw_module._build_frame("sample.RW2", fake)

    def test_colors_shape_mismatch_with_mosaic_fails(self):
        fake = _FakeRaw(
            visible=_repeat(_VALUES, 8, 12),
            colors_visible=_repeat(_color_tile("RGGB"), 4, 4),
            color_desc=b"RGBG",
            num_colors=4,
            raw_width=12,
            raw_height=8,
            width=12,
            height=8,
        )
        with self.assertRaises(ValueError):
            raw_module._build_frame("sample.RW2", fake)

    def test_cfa_map_too_small_for_bayer_tile_fails(self):
        # A visible CFA map smaller than one complete 2x2 Bayer tile cannot
        # establish all four sensor phases and must fail explicitly.
        for height, width in ((1, 8), (8, 1)):
            with self.subTest(shape=(height, width)):
                fake = _FakeRaw(
                    visible=_repeat(_VALUES, height, width),
                    colors_visible=_repeat(_color_tile("RGGB"), height, width),
                    color_desc=b"RGBG",
                    num_colors=4,
                    raw_width=width,
                    raw_height=height,
                    width=width,
                    height=height,
                )
                with self.assertRaises(UnsupportedCfaError):
                    raw_module._build_frame("sample.RW2", fake)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class BackendVersionTests(unittest.TestCase):
    """Verify decoder backend identity and optional version provenance."""
    def test_load_raw_frame_reports_simulated_backend_version(self):
        _, fake = _build("RGGB")
        module = types.SimpleNamespace(imread=lambda path: fake)
        with patch.dict(sys.modules, {"rawpy": module}):
            with patch(
                "lumix_g7.analysis.raw._backend_version", return_value="0.27.0"
            ):
                frame = load_raw_frame("sample.RW2")
        self.assertEqual(frame.metadata.backend_name, "rawpy")
        self.assertEqual(frame.metadata.backend_version, "0.27.0")

    def test_backend_version_falls_back_to_none(self):
        with patch(
            "importlib.metadata.version",
            side_effect=importlib.metadata.PackageNotFoundError,
        ):
            self.assertIsNone(raw_module._backend_version())


if __name__ == "__main__":
    unittest.main()
