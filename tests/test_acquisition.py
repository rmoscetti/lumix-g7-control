"""
Lumix G7 Vision — Acquisition tests

Exercises the software-only behavior of ``lumix_g7.acquisition`` with emphasis
on focal-length measurement, temporary JPEG handling, picture-quality
restoration, media selection, and failure cleanup.

Real camera access is replaced by small stubs. Tests that need actual JPEG
metadata use an existing sample file when available, while optional dependencies
are detected at runtime so the suite can skip unsupported cases cleanly.

Author: Roberto Moscetti
Version: 0.2.0
"""

import contextlib
import glob
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir():
    sys.path.insert(0, str(TOOLS_DIR))

try:
    import rawpy  # noqa: F401 - analysis extra

    from lumix_g7.acquisition import (
        FocalLengthMeasurement,
        JPEG_ONLY_QUALITY,
        _TEMP_PREFIX,
        measure_focal_length,
        select_cam_jpeg,
        select_cam_raw,
    )
except ImportError:
    rawpy = None
    FocalLengthMeasurement = None
    JPEG_ONLY_QUALITY = None
    _TEMP_PREFIX = None
    measure_focal_length = None
    select_cam_jpeg = None
    select_cam_raw = None

from lumix_g7.models import (
    CameraMediaItem,
    CameraResource,
    PictureQualitySetting,
)

try:
    import numpy as np

    from lumix_g7.analysis.raw import RawCfaSite, RawFrame, RawMetadata
except ImportError:  # analysis extra not installed
    np = None
    RawCfaSite = None
    RawFrame = None
    RawMetadata = None

try:
    from PIL import Image
except ImportError:  # operator extra not installed
    Image = None

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_JPEG = FIXTURES_DIR / "g7_sample_20mm.JPG"

CAM_ORG = "http-get:*:image/jpeg:DLNA.ORG_PN=JPEG_LRG;PANASONIC.COM_PN=CAM_ORG"
CAM_RAW = "http-get:*:application/octet-stream;PANASONIC.COM_PN=CAM_RAW"

_URI_TEMPLATE = "http://camera/{item_id}/P1000200.JPG"


def _item(item_id, *protocol_infos):
    resources = tuple(
        CameraResource(_URI_TEMPLATE.format(item_id=item_id), protocol, None, {})
        for protocol in protocol_infos
    )
    return CameraMediaItem(
        item_id=item_id,
        parent_id=None,
        title=None,
        kind="item",
        upnp_class="object.item",
        resources=resources,
    )


def _quality(value, includes_raw, includes_jpeg):
    return PictureQualitySetting(
        name="quality",
        raw_value=value,
        received_at=None,
        includes_raw=includes_raw,
        includes_jpeg=includes_jpeg,
        jpeg_quality=None,
    )


class _CaptureResult:
    def __init__(self, result):
        self.result = result


class _DownloadResult:
    def __init__(self, uri, destination, bytes_transferred):
        self.uri = uri
        self.destination = destination
        self.bytes_transferred = bytes_transferred


class _StubCamera:
    """Minimal in-memory stand-in for the camera API used by these tests.

    It records calls and state changes so assertions can verify acquisition
    behavior without opening a network connection or touching real hardware.
    """

    def __init__(self, new_items=(), jpeg_bytes=None, download_error=None):
        self.new_items = new_items
        self.jpeg_bytes = jpeg_bytes
        self.download_error = download_error
        self.capture_calls = 0
        self.downloaded_uris = []
        self.quality_history = []
        self._quality = _quality("raw_fine", True, True)

    def media_mode(self):
        return contextlib.nullcontext()

    def get_media_list(self):
        return ()

    def get_picture_quality(self):
        return self._quality

    def set_picture_quality(self, value):
        self.quality_history.append(value)
        self._quality = _quality(
            value, "raw" in value, "raw" not in value or value == "raw"
        )

    def capture(self):
        self.capture_calls += 1
        return _CaptureResult("CAPTURE_ACCEPTED")

    def discover_new_media(self, baseline, *, poll_interval=1.0, discovery_timeout=30.0):
        return self.new_items

    def download_media(self, uri, destination):
        self.downloaded_uris.append(uri)
        if self.download_error is not None:
            raise self.download_error
        Path(destination).write_bytes(self.jpeg_bytes)
        return _DownloadResult(uri, str(destination), len(self.jpeg_bytes))


class _RestoreFailsCamera(_StubCamera):
    """Camera stub used to exercise failures during quality restoration."""

    def set_picture_quality(self, value):
        super().set_picture_quality(value)
        if value != JPEG_ONLY_QUALITY:
            raise RuntimeError("restore boom")


def _fake_frame():
    """Build a tiny valid ``RawFrame`` for tests that need decoded RAW metadata.

    The synthetic mosaic is intentionally small but preserves a valid 2x2 Bayer
    layout and realistic metadata structure.
    """
    mosaic = np.array(
        [
            [10, 20, 30, 40],
            [50, 60, 70, 80],
            [90, 100, 110, 120],
            [130, 140, 150, 160],
        ],
        dtype=np.uint16,
    )
    sites = (
        RawCfaSite(0, 0, 0, "R", "R"),
        RawCfaSite(0, 1, 1, "G", "G1"),
        RawCfaSite(1, 0, 1, "G", "G2"),
        RawCfaSite(1, 1, 2, "B", "B"),
    )
    metadata = RawMetadata(
        path="fake.RW2",
        raw_width=4,
        raw_height=4,
        visible_width=4,
        visible_height=4,
        top_margin=0,
        left_margin=0,
        cfa_sites=sites,
        black_level_per_channel=(16, 16, 16, 16),
        white_level=255,
        camera_white_level_per_channel=None,
        backend_name="test",
        backend_version=None,
        focal_length_mm=20.0,
        iso_speed=320.0,
        shutter_speed=0.001,
        aperture=8.0,
    )
    return RawFrame(metadata=metadata, mosaic=mosaic)


def _import_fresh(module_name):
    """Import a module after removing its cached entries from ``sys.modules``.

    A fresh import is useful when testing optional-dependency behavior because
    an already imported module could otherwise hide what happens at import time.
    """
    for cached in list(sys.modules):
        if cached == module_name or cached.startswith(module_name + "."):
            del sys.modules[cached]
    return importlib.import_module(module_name)


def _import_with_rawpy_blocked(module_name):
    """Import a module while deliberately making ``rawpy`` unavailable.

    This verifies that acquisition code does not acquire an accidental hard
    dependency on the optional RAW-analysis backend.
    """
    saved = sys.modules.get("rawpy")
    sys.modules["rawpy"] = None  # makes ``import rawpy`` raise ImportError
    try:
        return _import_fresh(module_name)
    finally:
        if saved is None:
            sys.modules.pop("rawpy", None)
        else:
            sys.modules["rawpy"] = saved


def _temp_dirs_before():
    """Snapshot focal-probe temporary directories for leak detection."""
    prefix = _TEMP_PREFIX if _TEMP_PREFIX else "lumix_focal_probe_"
    return set(glob.glob(os.path.join(tempfile.gettempdir(), prefix + "*")))


class AcquisitionMediaSelectionTests(unittest.TestCase):
    @unittest.skipIf(select_cam_raw is None, "tools not available")
    def test_select_cam_raw_accepts_exact_semicolon_component(self):
        item = _item("raw", CAM_RAW)

        selected_item, selected_resource = select_cam_raw((item,), 7)

        self.assertIs(selected_item, item)
        self.assertEqual(selected_resource.protocol_info, CAM_RAW)

    @unittest.skipIf(select_cam_raw is None, "tools not available")
    def test_select_cam_raw_rejects_lookalike_only_resources(self):
        item = _item(
            "lookalikes",
            "http-get:*:application/octet-stream;PANASONIC.COM_PN=CAM_RAW_PREVIEW",
            "http-get:*:application/octet-stream;PANASONIC.COM_PN=XCAM_RAW",
        )

        with self.assertRaisesRegex(
            RuntimeError, "FRAME 8: expected one CAM_RAW, found 0"
        ):
            select_cam_raw((item,), 8)


class AcquisitionFocalLengthTests(unittest.TestCase):
    """Regression tests for focal-length acquisition and its cleanup guarantees."""
    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_one_capture_jpeg_only_and_restore(self):
        before = _temp_dirs_before()
        camera = _StubCamera(
            new_items=(
                _item("900", CAM_RAW),
                _item("901", CAM_ORG),
                _item("902", CAM_RAW),
            ),
            jpeg_bytes=SAMPLE_JPEG.read_bytes(),
        )
        result = measure_focal_length(camera)
        self.assertEqual(camera.capture_calls, 1)
        self.assertAlmostEqual(result.focal_length_mm, 20.0)
        self.assertEqual(result.item_id, "901")
        self.assertIsNone(result.local_path)
        # The probe temporarily switches to JPEG-only acquisition and must
        # restore the operator's previous quality setting afterward.
        self.assertEqual(camera.quality_history[0], JPEG_ONLY_QUALITY)
        self.assertEqual(camera.quality_history[-1], "raw_fine")
        # Focal-length probing needs EXIF only, so unrelated RAW resources must
        # never be downloaded as a side effect.
        self.assertEqual(len(camera.downloaded_uris), 1)
        self.assertEqual(camera.downloaded_uris[0], _URI_TEMPLATE.format(item_id="901"))
        self.assertEqual(type(result), FocalLengthMeasurement)
        # Temporary probe artifacts must disappear after a successful
        # non-retained measurement.
        self.assertEqual(_temp_dirs_before() - before, set())

    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    def test_missing_jpeg_raises_clear_error(self):
        camera = _StubCamera(new_items=())
        with self.assertRaisesRegex(RuntimeError, "expected one CAM_ORG"):
            measure_focal_length(camera)
        self.assertEqual(camera.capture_calls, 1)
        self.assertEqual(camera.quality_history[-1], "raw_fine")

    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    def test_download_error_still_restores_quality(self):
        camera = _StubCamera(
            new_items=(_item("901", CAM_ORG),),
            jpeg_bytes=SAMPLE_JPEG.read_bytes(),
            download_error=OSError("boom"),
        )
        with self.assertRaises(OSError):
            measure_focal_length(camera)
        self.assertEqual(camera.capture_calls, 1)
        self.assertEqual(camera.quality_history[0], JPEG_ONLY_QUALITY)
        self.assertEqual(camera.quality_history[-1], "raw_fine")

    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_missing_focal_length_raises_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain.jpg"
            Image.new("RGB", (8, 8)).save(plain, format="JPEG")
            camera = _StubCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=plain.read_bytes(),
            )
            with self.assertRaisesRegex(RuntimeError, "no EXIF FocalLength"):
                measure_focal_length(camera)
            self.assertEqual(camera.quality_history[-1], "raw_fine")

    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    @unittest.skipIf(select_cam_jpeg is None, "tools not available")
    def test_ambiguous_jpeg_raises_clear_error(self):
        with self.assertRaisesRegex(RuntimeError, "expected one CAM_ORG"):
            select_cam_jpeg((_item("a", CAM_ORG), _item("b", CAM_ORG)))

    def test_focal_tool_import_does_not_require_rawpy(self):
        module = _import_with_rawpy_blocked("lumix_g7.acquisition")
        self.assertTrue(callable(module.measure_focal_length))

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_body_failure_with_successful_restore_propagates_original_error(self):
        body_error = OSError("body boom")
        camera = _StubCamera(
            new_items=(_item("901", CAM_ORG),),
            jpeg_bytes=SAMPLE_JPEG.read_bytes(),
            download_error=body_error,
        )
        with self.assertRaises(OSError) as caught:
            measure_focal_length(camera)
        self.assertIs(caught.exception, body_error)
        self.assertEqual(camera.capture_calls, 1)
        self.assertEqual(camera.quality_history[0], JPEG_ONLY_QUALITY)
        self.assertEqual(camera.quality_history[-1], "raw_fine")

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_restore_failure_propagates_after_successful_body(self):
        camera = _RestoreFailsCamera(
            new_items=(_item("901", CAM_ORG),),
            jpeg_bytes=SAMPLE_JPEG.read_bytes(),
        )
        with self.assertRaisesRegex(RuntimeError, "restore boom"):
            measure_focal_length(camera)
        self.assertEqual(camera.capture_calls, 1)
        self.assertEqual(camera.quality_history[0], JPEG_ONLY_QUALITY)

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_restore_failure_does_not_mask_the_body_error(self):
        body_error = OSError("body boom")
        camera = _RestoreFailsCamera(
            new_items=(_item("901", CAM_ORG),),
            jpeg_bytes=SAMPLE_JPEG.read_bytes(),
            download_error=body_error,
        )
        with self.assertRaises(OSError) as caught:
            measure_focal_length(camera)
        self.assertIs(caught.exception, body_error)
        notes = getattr(caught.exception, "__notes__", ())
        self.assertTrue(any("restore boom" in note for note in notes))
        self.assertEqual(camera.capture_calls, 1)

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    def test_unrestorable_previous_quality_refuses_before_any_camera_change(self):
        camera = _StubCamera(new_items=())
        camera._quality = _quality("mpo_fine", True, True)
        with self.assertRaisesRegex(RuntimeError, "not restorable"):
            measure_focal_length(camera)
        self.assertEqual(camera.quality_history, [])
        self.assertEqual(camera.capture_calls, 0)

    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_retained_success(self):
        before = _temp_dirs_before()
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "setup.jpg"
            camera = _StubCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=SAMPLE_JPEG.read_bytes(),
            )
            result = measure_focal_length(camera, destination=destination)
            self.assertTrue(destination.is_file())
            self.assertEqual(destination.read_bytes(), SAMPLE_JPEG.read_bytes())
            self.assertEqual(result.local_path, destination)
            self.assertAlmostEqual(result.focal_length_mm, 20.0)
            self.assertEqual(result.item_id, "901")
            self.assertEqual(camera.capture_calls, 1)
            self.assertEqual(len(camera.downloaded_uris), 1)
            self.assertEqual(camera.downloaded_uris[0], _URI_TEMPLATE.format(item_id="901"))
            self.assertEqual(camera.quality_history[0], JPEG_ONLY_QUALITY)
            self.assertEqual(camera.quality_history[-1], "raw_fine")
            # When the caller provides a destination, the JPEG is retained
            # directly there and no temporary probe directory is needed.
            self.assertEqual(_temp_dirs_before() - before, set())

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_retained_pre_existing_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "setup.jpg"
            pre_bytes = b"pre-existing"
            destination.write_bytes(pre_bytes)
            camera = _StubCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=SAMPLE_JPEG.read_bytes(),
            )
            with self.assertRaisesRegex(RuntimeError, "overwrite"):
                measure_focal_length(camera, destination=destination)
            self.assertEqual(camera.capture_calls, 0)
            self.assertEqual(camera.downloaded_uris, [])
            self.assertEqual(camera.quality_history, [])
            self.assertEqual(destination.read_bytes(), pre_bytes)

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    def test_retained_missing_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "nope" / "setup.jpg"
            camera = _StubCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=b"fake",
            )
            with self.assertRaisesRegex(RuntimeError, "parent"):
                measure_focal_length(camera, destination=destination)
            self.assertEqual(camera.capture_calls, 0)
            self.assertEqual(camera.downloaded_uris, [])
            self.assertEqual(camera.quality_history, [])

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_retained_missing_exif_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain.jpg"
            Image.new("RGB", (8, 8)).save(plain, format="JPEG")
            plain_bytes = plain.read_bytes()
            # Use a separate temp dir for the retained destination.
            with tempfile.TemporaryDirectory() as out:
                destination = Path(out) / "setup.jpg"
                camera = _StubCamera(
                    new_items=(_item("901", CAM_ORG),),
                    jpeg_bytes=plain_bytes,
                )
                with self.assertRaisesRegex(RuntimeError, "no EXIF FocalLength"):
                    measure_focal_length(camera, destination=destination)
                self.assertFalse(destination.exists())
                self.assertEqual(camera.capture_calls, 1)
                self.assertEqual(camera.quality_history[-1], "raw_fine")

    @unittest.skipIf(measure_focal_length is None, "analysis extra or tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_retained_restore_failure_after_successful_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "setup.jpg"
            camera = _RestoreFailsCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=SAMPLE_JPEG.read_bytes(),
            )
            with self.assertRaisesRegex(RuntimeError, "restore boom"):
                measure_focal_length(camera, destination=destination)
            self.assertFalse(destination.exists())
            self.assertEqual(camera.capture_calls, 1)

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    @unittest.skipIf(not SAMPLE_JPEG.is_file(), "sample JPEG not available")
    def test_retained_body_and_restore_failure(self):
        body_error = OSError("body boom")
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "setup.jpg"
            camera = _RestoreFailsCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=SAMPLE_JPEG.read_bytes(),
                download_error=body_error,
            )
            with self.assertRaises(OSError) as caught:
                measure_focal_length(camera, destination=destination)
            self.assertIs(caught.exception, body_error)
            notes = getattr(caught.exception, "__notes__", ())
            self.assertTrue(any("restore boom" in note for note in notes))
            self.assertFalse(destination.exists())
            self.assertEqual(camera.capture_calls, 1)

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    def test_retained_symlink_destination_rejected_before_camera_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real.jpg"
            target.write_bytes(b"target")
            link = Path(tmp) / "link.jpg"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported on this platform")
            camera = _StubCamera(
                new_items=(_item("901", CAM_ORG),),
                jpeg_bytes=b"fake",
            )
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                measure_focal_length(camera, destination=link)
            self.assertEqual(camera.capture_calls, 0)
            self.assertEqual(camera.downloaded_uris, [])
            self.assertEqual(camera.quality_history, [])

    @unittest.skipIf(measure_focal_length is None, "tools not available")
    def test_retained_non_path_destination_rejected(self):
        camera = _StubCamera(new_items=())
        with self.assertRaises(TypeError):
            measure_focal_length(camera, destination="not-a-path")  # type: ignore[arg-type]
        self.assertEqual(camera.capture_calls, 0)


if __name__ == "__main__":
    unittest.main()
