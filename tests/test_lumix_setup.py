"""
Lumix G7 Vision — Setup tool tests

Exercises the offline contract of ``lumix_setup``, including workspace safety,
setup payload validation, JSON persistence, ROI finalization, camera-setting
verification, autofocus positioning, setup JPEG acquisition, operator prompts,
and command-line dispatch.

The suite protects a strict separation between setup and experiment creation:
the tool may prepare and validate the setup artifacts, but it must not create
manifests or acquire experiment RAW data directly. Filesystem operations are
tested conservatively so invalid inputs, symlinks, and failed finalization do
not silently modify existing artifacts.

Author: Roberto Moscetti
Version: 0.2.0
"""

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir() and str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from lumix_g7.roi import AnalysisRoi

from lumix_setup import (
    FOCUS_CENTER_X,
    FOCUS_CENTER_Y,
    FOCUS_CONFIRMATION_TOLERANCE,
    SETUP_FILENAME,
    SETUP_JPEG_FILENAME,
    SETUP_ROI_JPEG_FILENAME,
    acquire_setup_jpeg,
    build_setup_payload,
    center_and_autofocus_once,
    ensure_raw_jpeg_quality,
    finalize_setup_workspace,
    main,
    prepare_setup_workspace,
    read_setup_json,
    run_setup,
    set_and_verify_white_balance_temperature,
    write_setup_json,
)

from lumix_g7 import (
    WHITE_BALANCE_TEMPERATURE_MAX,
    WHITE_BALANCE_TEMPERATURE_MIN,
    WHITE_BALANCE_TEMPERATURE_STEP,
)

try:
    from PIL import Image  # type: ignore
except ImportError:
    Image = None  # type: ignore

# Shared filesystem and image fixtures

def _roi(w=100, h=80, left=10, top=5, right=60, bottom=40):
    return AnalysisRoi(left=left, top=top, right=right, bottom=bottom, image_width=w, image_height=h)

def _make_jpeg(path: Path, w=100, h=80, color=(200, 100, 50)):
    assert Image is not None
    im = Image.new("RGB", (w, h), color)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="JPEG")

class PrepareTests(unittest.TestCase):
    """Verify creation and validation of an empty setup workspace."""
    def test_prepare_missing_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "setup_ws"
            result = prepare_setup_workspace(workspace)
            self.assertEqual(result, workspace)
            self.assertTrue(workspace.is_dir())
            self.assertEqual(list(workspace.iterdir()), [])

    def test_prepare_missing_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "nope" / "ws"
            with self.assertRaises(RuntimeError):
                prepare_setup_workspace(workspace)
            self.assertFalse(workspace.exists())
            # Setup preparation must not create missing parent directories implicitly.
            self.assertFalse((Path(tmp) / "nope").exists())

    def test_prepare_existing_empty_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            workspace.mkdir()
            result = prepare_setup_workspace(workspace)
            self.assertEqual(result, workspace)
            self.assertTrue(workspace.is_dir())

    def test_prepare_non_empty_rejected_byte_preserving(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            workspace.mkdir()
            keep = workspace / "keep.jpg"
            keep.write_bytes(b"keep")
            with self.assertRaises(RuntimeError):
                prepare_setup_workspace(workspace)
            self.assertTrue(keep.is_file())
            self.assertEqual(keep.read_bytes(), b"keep")

    def test_prepare_file_instead_of_dir_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            workspace.write_text("file")
            with self.assertRaises(RuntimeError):
                prepare_setup_workspace(workspace)

    def test_prepare_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with self.assertRaises(RuntimeError):
                prepare_setup_workspace(link)

    def test_prepare_non_path_rejected(self):
        with self.assertRaises(TypeError):
            prepare_setup_workspace("not-a-path")  # type: ignore[arg-type]

class BuildPayloadTests(unittest.TestCase):
    """Verify the canonical setup payload and strict scalar validation."""
    def test_exact_shape(self):
        roi = _roi()
        payload = build_setup_payload(focal_length_mm=12.5, white_balance_kelvin=5000, roi=roi)
        self.assertEqual(sorted(payload.keys()), ["focal_length_mm", "roi", "white_balance_kelvin"])
        self.assertIsInstance(payload["focal_length_mm"], float)
        self.assertEqual(payload["focal_length_mm"], 12.5)
        self.assertEqual(payload["white_balance_kelvin"], 5000)
        self.assertEqual(payload["roi"], roi.to_dict())

    def test_focal_converted_to_float(self):
        roi = _roi()
        payload = build_setup_payload(focal_length_mm=20, white_balance_kelvin=5000, roi=roi)
        self.assertIsInstance(payload["focal_length_mm"], float)

    def test_focal_invalid(self):
        roi = _roi()
        for bad in [True, 0, -1, float("nan"), float("inf"), "20", None]:
            with self.subTest(bad=bad):
                with self.assertRaises((TypeError, ValueError)):
                    build_setup_payload(focal_length_mm=bad, white_balance_kelvin=5000, roi=roi)  # type: ignore[arg-type]

    def test_wb_invalid(self):
        roi = _roi()
        for bad in [True, 2499, 10001, 5050, "5000", 5000.0, None]:
            with self.subTest(bad=bad):
                with self.assertRaises((TypeError, ValueError)):
                    build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=bad, roi=roi)  # type: ignore[arg-type]
        # valid boundaries
        for good in [WHITE_BALANCE_TEMPERATURE_MIN, WHITE_BALANCE_TEMPERATURE_MAX, 2500, 5000, 10000]:
            build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=good, roi=roi)

    def test_wb_step(self):
        roi = _roi()
        with self.assertRaises(ValueError):
            build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=2550, roi=roi)

    def test_roi_wrong_type(self):
        with self.assertRaises(TypeError):
            build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi={"left": 0})  # type: ignore[arg-type]

class WriteReadTests(unittest.TestCase):
    """Verify deterministic JSON persistence without silent repair or overwrite."""
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi()
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            out = write_setup_json(ws, payload)
            self.assertEqual(out, ws / SETUP_FILENAME)
            self.assertTrue((ws / SETUP_FILENAME).is_file())
            # Atomic persistence must leave no temporary file after success.
            self.assertFalse((ws / (SETUP_FILENAME + ".tmp")).exists())
            # The on-disk representation is deterministic and suitable for review.
            text = (ws / SETUP_FILENAME).read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n"))
            data = json.loads(text)
            self.assertEqual(data, payload)
            # Sorted keys make the serialized payload stable across runs.
            self.assertLess(text.index("focal_length_mm"), text.index("roi"))
            # Setup provenance must remain portable and independent of workspace location.
            self.assertNotIn(str(ws), text)
            # Reading returns the same canonical payload that was written.
            back = read_setup_json(ws)
            self.assertEqual(back, payload)
            self.assertIsInstance(back["focal_length_mm"], float)

    def test_pre_existing_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi()
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            write_setup_json(ws, payload)
            before = (ws / SETUP_FILENAME).read_bytes()
            with self.assertRaises(RuntimeError):
                write_setup_json(ws, payload)
            self.assertEqual((ws / SETUP_FILENAME).read_bytes(), before)
            self.assertFalse((ws / (SETUP_FILENAME + ".tmp")).exists())

    def test_malformed_unknown_missing_rejected_on_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi()
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            # unknown key
            bad = dict(payload)
            bad["extra"] = 1
            with self.assertRaises((ValueError, RuntimeError)):
                write_setup_json(ws, bad)
            # missing key
            bad2 = dict(payload)
            del bad2["roi"]
            with self.assertRaises((ValueError, RuntimeError)):
                write_setup_json(ws, bad2)
            # now write valid then corrupt file and read
            write_setup_json(ws, payload)
            # corrupt JSON with unknown key via direct write
            ws2 = Path(tmp) / "ws2"
            prepare_setup_workspace(ws2)
            # manually write malformed json
            (ws2 / SETUP_FILENAME).write_text(json.dumps({"focal_length_mm": 20.0}), encoding="utf-8")
            with self.assertRaises((ValueError, RuntimeError)):
                read_setup_json(ws2)
            # unknown key on disk
            (ws2 / SETUP_FILENAME).write_text(json.dumps({**payload, "extra": 1}, sort_keys=True), encoding="utf-8")
            with self.assertRaises((ValueError, RuntimeError)):
                read_setup_json(ws2)

    def test_symlink_workspace_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            prepare_setup_workspace(real)
            link = Path(tmp) / "link"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            roi = _roi()
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            with self.assertRaises(RuntimeError):
                write_setup_json(link, payload)
            with self.assertRaises(RuntimeError):
                read_setup_json(link)

    def test_symlink_json_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi()
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            # create a symlink where setup.json would be
            link = ws / SETUP_FILENAME
            target = Path(tmp) / "target.json"
            target.write_text("{}", encoding="utf-8")
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with self.assertRaises(RuntimeError):
                write_setup_json(ws, payload)
            # also read should reject symlink
            with self.assertRaises(RuntimeError):
                read_setup_json(ws)

    def test_workspace_must_exist_for_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "missing"
            roi = _roi()
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            with self.assertRaises(RuntimeError):
                write_setup_json(ws, payload)

class FinalizeTests(unittest.TestCase):
    """Verify final setup artifacts and failure-safe finalization behavior."""
    @unittest.skipIf(Image is None, "Pillow not available")
    def test_successful_finalize(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            # Finalization operates on a real JPEG so geometry is verified from the file.
            roi = _roi(w=100, h=80)
            jpg = ws / SETUP_JPEG_FILENAME
            _make_jpeg(jpg, w=100, h=80)
            before_bytes = jpg.read_bytes()
            payload = finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            # Finalization must never rewrite the original setup photograph.
            self.assertEqual(jpg.read_bytes(), before_bytes)
            self.assertTrue((ws / SETUP_ROI_JPEG_FILENAME).is_file())
            self.assertTrue((ws / SETUP_FILENAME).is_file())
            self.assertEqual(payload, read_setup_json(ws))
            # The generated ROI preview must remain a valid readable JPEG.
            with Image.open(ws / SETUP_ROI_JPEG_FILENAME) as im:
                self.assertEqual(im.size, (100, 80))
            # A completed setup workspace has a deliberately small fixed artifact set.
            names = sorted(p.name for p in ws.iterdir())
            self.assertEqual(names, sorted([SETUP_FILENAME, SETUP_JPEG_FILENAME, SETUP_ROI_JPEG_FILENAME]))
            self.assertFalse((ws / (SETUP_FILENAME + ".tmp")).exists())

    @unittest.skipIf(Image is None, "Pillow not available")
    def test_dimension_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            jpg = ws / SETUP_JPEG_FILENAME
            _make_jpeg(jpg, w=50, h=50)  # mismatch
            before = jpg.read_bytes()
            with self.assertRaises((ValueError, RuntimeError)):
                finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            self.assertEqual(jpg.read_bytes(), before)
            self.assertFalse((ws / SETUP_ROI_JPEG_FILENAME).exists())
            self.assertFalse((ws / SETUP_FILENAME).exists())

    @unittest.skipIf(Image is None, "Pillow not available")
    def test_pre_existing_roi_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            jpg = ws / SETUP_JPEG_FILENAME
            _make_jpeg(jpg, w=100, h=80)
            roi_jpg = ws / SETUP_ROI_JPEG_FILENAME
            roi_jpg.write_bytes(b"pre")
            before_jpg = jpg.read_bytes()
            before_roi = roi_jpg.read_bytes()
            with self.assertRaises(RuntimeError):
                finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            self.assertEqual(jpg.read_bytes(), before_jpg)
            self.assertEqual(roi_jpg.read_bytes(), before_roi)
            self.assertFalse((ws / SETUP_FILENAME).exists())

    def test_missing_setup_jpg(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi()
            with self.assertRaises(RuntimeError):
                finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)

    @unittest.skipIf(Image is None, "Pillow not available")
    def test_setup_json_already_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            jpg = ws / SETUP_JPEG_FILENAME
            _make_jpeg(jpg, w=100, h=80)
            payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            write_setup_json(ws, payload)
            with self.assertRaises(RuntimeError):
                finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            # roi jpg not created
            self.assertFalse((ws / SETUP_ROI_JPEG_FILENAME).exists())

    @unittest.skipIf(Image is None, "Pillow not available")
    def test_annotation_failure_no_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            jpg = ws / SETUP_JPEG_FILENAME
            _make_jpeg(jpg, w=100, h=80)
            before = jpg.read_bytes()
            # monkey-patch draw_roi_on_jpeg to fail
            import lumix_setup
            orig = lumix_setup.draw_roi_on_jpeg
            def failing(*args, **kwargs):
                raise RuntimeError("draw boom")
            lumix_setup.draw_roi_on_jpeg = failing
            try:
                with self.assertRaises(RuntimeError):
                    finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
            finally:
                lumix_setup.draw_roi_on_jpeg = orig
            self.assertFalse((ws / SETUP_FILENAME).exists())
            self.assertFalse((ws / SETUP_ROI_JPEG_FILENAME).exists())
            self.assertEqual(jpg.read_bytes(), before)

class StrictRoiValidationTests(unittest.TestCase):
    """Verify exact ROI schema, types, and normalized-coordinate consistency."""
    def _valid_payload(self):
        roi = _roi(w=100, h=80)
        return build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)

    def _assert_write_rejects(self, bad_payload):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            with self.assertRaises((ValueError, TypeError, RuntimeError)):
                write_setup_json(ws, bad_payload)
            self.assertFalse((ws / SETUP_FILENAME).exists())
            self.assertFalse((ws / (SETUP_FILENAME + ".tmp")).exists())

    def _assert_read_rejects_preserves_bytes(self, bad_payload):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            text = json.dumps(bad_payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
            (ws / SETUP_FILENAME).write_text(text, encoding="utf-8")
            before = (ws / SETUP_FILENAME).read_bytes()
            with self.assertRaises((ValueError, TypeError, RuntimeError)):
                read_setup_json(ws)
            self.assertEqual((ws / SETUP_FILENAME).read_bytes(), before)
            self.assertFalse((ws / (SETUP_FILENAME + ".tmp")).exists())

    def test_missing_normalized_field(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))  # deep copy
        del bad["roi"]["left_norm"]
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_incorrect_normalized_value(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        # canonical left_norm is left/image_width = 10/100 = 0.1
        bad["roi"]["left_norm"] = 0.9
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_normalized_bool(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        bad["roi"]["left_norm"] = True
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_normalized_nan_inf(self):
        for val in [float("nan"), float("inf"), float("-inf")]:
            with self.subTest(val=val):
                payload = self._valid_payload()
                bad = json.loads(json.dumps(payload))
                # json cannot store nan/inf directly, so inject via direct dict (write will attempt json dump of canonical? but our validator should reject before dump)
                # For write path, bad contains Python float nan/inf; validator should reject.
                bad["roi"]["left_norm"] = val
                self._assert_write_rejects(bad)
                # For read path, JSON with nan/inf is not valid JSON; skip read check for nan/inf
                # Instead test that reading a file with a string NaN is rejected elsewhere; here we just ensure write rejects.

    def test_pixel_coordinate_float(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        bad["roi"]["left"] = 10.0
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_pixel_coordinate_bool(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        bad["roi"]["left"] = True
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_missing_pixel_key(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        del bad["roi"]["left"]
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_unknown_roi_key(self):
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        bad["roi"]["extra"] = 1
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_pixel_float_integral_still_rejected(self):
        # 100.0 is mathematically integral but must be rejected
        payload = self._valid_payload()
        bad = json.loads(json.dumps(payload))
        bad["roi"]["image_width"] = 100.0
        self._assert_write_rejects(bad)
        self._assert_read_rejects_preserves_bytes(bad)

    def test_no_silent_repair_of_missing_norm(self):
        # Ensure missing normalized fields are not synthesized
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            payload = self._valid_payload()
            bad = json.loads(json.dumps(payload))
            del bad["roi"]["right_norm"]
            del bad["roi"]["bottom_norm"]
            # write must not succeed and must not create a repaired file
            with self.assertRaises((ValueError, TypeError, RuntimeError)):
                write_setup_json(ws, bad)
            self.assertFalse((ws / SETUP_FILENAME).exists())

class StrictFinalizeOrderingTests(unittest.TestCase):
    """Verify validation order before filesystem-dependent finalization checks."""
    @unittest.skipIf(Image is None, "Pillow not available")
    def test_finalize_rejects_payload_before_setup_jpg_check(self):
        # Scalar payload validation precedes checks that depend on setup.jpg, so
        # malformed scientific metadata is reported independently of filesystem state.
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            # Do NOT create setup.jpg; use invalid focal -> should still be rejected as payload error, not setup.jpg missing
            with self.assertRaises((TypeError, ValueError)):
                finalize_setup_workspace(ws, focal_length_mm=-5.0, white_balance_kelvin=5000, roi=roi)
            self.assertFalse((ws / SETUP_ROI_JPEG_FILENAME).exists())
            self.assertFalse((ws / SETUP_FILENAME).exists())
            # Also ensure valid payload with missing setup.jpg gives setup.jpg error, not silent
            with self.assertRaises(RuntimeError):
                finalize_setup_workspace(ws, focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)

class ManifestCompatibilityTests(unittest.TestCase):
    """Verify that canonical setup payloads transfer unchanged into experiments."""
    def test_manifest_compatibility(self):
        # The experiment layer must accept the canonical setup payload without rewriting it.
        from lumix_g7.experiment import create_experiment, read_manifest

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            # need a real JPEG for finalize path, but we can also directly build payload
            payload = build_setup_payload(focal_length_mm=12.34, white_balance_kelvin=5000, roi=roi)
            # Use payload to create experiment in separate root
            exp_root = Path(tmp) / "exp"
            create_experiment(
                exp_root,
                acquisition={"iso": 320, "aperture": 8.0, "shutter_seconds": 0.001},
                setup=payload,
            )
            manifest = read_manifest(exp_root)
            self.assertEqual(manifest["setup"], payload)

    @unittest.skipIf(Image is None, "Pillow not available")
    def test_finalize_payload_manifest_compatible(self):
        from lumix_g7.experiment import create_experiment, read_manifest

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_setup_workspace(ws)
            roi = _roi(w=100, h=80)
            jpg = ws / SETUP_JPEG_FILENAME
            _make_jpeg(jpg, w=100, h=80)
            payload = finalize_setup_workspace(ws, focal_length_mm=12.34, white_balance_kelvin=5000, roi=roi)
            exp_root = Path(tmp) / "exp2"
            create_experiment(
                exp_root,
                acquisition={"iso": 200, "aperture": 5.6, "shutter_seconds": 0.01},
                setup=payload,
            )
            self.assertEqual(read_manifest(exp_root)["setup"], payload)

    def test_malformed_roi_also_rejected_by_manifest(self):
        from lumix_g7.experiment import ExperimentError, create_experiment

        malformed_cases = []

        base = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=_roi(w=100, h=80))

        # A missing normalized
        bad = json.loads(json.dumps(base))
        del bad["roi"]["left_norm"]
        malformed_cases.append(bad)

        # B incorrect normalized
        bad = json.loads(json.dumps(base))
        bad["roi"]["left_norm"] = 0.9
        malformed_cases.append(bad)

        # C normalized bool
        bad = json.loads(json.dumps(base))
        bad["roi"]["left_norm"] = True
        malformed_cases.append(bad)

        # E pixel float
        bad = json.loads(json.dumps(base))
        bad["roi"]["left"] = 10.0
        malformed_cases.append(bad)

        # F pixel bool
        bad = json.loads(json.dumps(base))
        bad["roi"]["left"] = True
        malformed_cases.append(bad)

        # G missing pixel key
        bad = json.loads(json.dumps(base))
        del bad["roi"]["left"]
        malformed_cases.append(bad)

        # H unknown ROI key
        bad = json.loads(json.dumps(base))
        bad["roi"]["extra"] = 1
        malformed_cases.append(bad)

        for bad_payload in malformed_cases:
            with self.subTest(bad_payload=bad_payload):
                # lumix_setup must reject
                with tempfile.TemporaryDirectory() as tmp:
                    ws = Path(tmp) / "ws"
                    prepare_setup_workspace(ws)
                    with self.assertRaises((ValueError, TypeError, RuntimeError)):
                        write_setup_json(ws, bad_payload)
                # Manifest V1 must also reject when used as setup
                with tempfile.TemporaryDirectory() as tmp:
                    exp_root = Path(tmp) / "exp"
                    with self.assertRaises(ExperimentError):
                        create_experiment(
                            exp_root,
                            acquisition={"iso": 320, "aperture": 8.0, "shutter_seconds": 0.001},
                            setup=bad_payload,
                        )

    def test_valid_payloads_transfer_through_manifest(self):
        from lumix_g7.experiment import create_experiment, read_manifest

        # Exercise representative canonical setup payloads across geometry and settings.
        rois = [
            _roi(w=100, h=80, left=0, top=0, right=100, bottom=80),
            _roi(w=200, h=200, left=10, top=20, right=150, bottom=180),
            _roi(w=4592, h=3448, left=100, top=100, right=1000, bottom=800),
        ]
        for roi in rois:
            for focal in [12.0, 25.5, 100.0]:
                for wb in [2500, 5000, 10000]:
                    payload = build_setup_payload(focal_length_mm=focal, white_balance_kelvin=wb, roi=roi)
                    with self.subTest(roi=roi, focal=focal, wb=wb):
                        with tempfile.TemporaryDirectory() as tmp:
                            exp_root = Path(tmp) / "exp"
                            create_experiment(
                                exp_root,
                                acquisition={"iso": 200, "aperture": 5.6, "shutter_seconds": 0.01},
                                setup=payload,
                            )
                            self.assertEqual(read_manifest(exp_root)["setup"], payload)


class EnsureRawJpegTests(unittest.TestCase):
    """Verify RAW+JPEG quality enforcement and post-write readback."""
    def _quality(self, raw_value, includes_raw, includes_jpeg):
        from types import SimpleNamespace
        return SimpleNamespace(raw_value=raw_value, includes_raw=includes_raw, includes_jpeg=includes_jpeg)

    def test_already_raw_fine_zero_writes(self):
        q = self._quality("raw_fine", True, True)
        calls = {"get": 0, "set": []}
        class Cam:
            def get_picture_quality(self):
                calls["get"] += 1
                return q
            def set_picture_quality(self, v):
                calls["set"].append(v)
        result = ensure_raw_jpeg_quality(Cam())
        self.assertIs(result, q)
        self.assertEqual(calls["get"], 1)
        self.assertEqual(calls["set"], [])

    def test_already_raw_standard_zero_writes(self):
        q = self._quality("raw_standard", True, True)
        calls = {"get": 0, "set": []}
        class Cam:
            def get_picture_quality(self):
                calls["get"] += 1
                return q
            def set_picture_quality(self, v):
                calls["set"].append(v)
        result = ensure_raw_jpeg_quality(Cam())
        self.assertIs(result, q)
        self.assertEqual(calls["get"], 1)
        self.assertEqual(calls["set"], [])

    def test_jpeg_only_to_raw_fine(self):
        first = self._quality("fine", False, True)
        verified = self._quality("raw_fine", True, True)
        seq = [first, verified]
        calls = {"get": 0, "set": []}
        class Cam:
            def get_picture_quality(self):
                calls["get"] += 1
                return seq[calls["get"]-1]
            def set_picture_quality(self, v):
                calls["set"].append(v)
        result = ensure_raw_jpeg_quality(Cam())
        self.assertIs(result, verified)
        self.assertEqual(calls["set"], ["raw_fine"])
        self.assertEqual(calls["get"], 2)

    def test_raw_only_to_raw_fine(self):
        first = self._quality("raw", True, False)
        verified = self._quality("raw_fine", True, True)
        seq = [first, verified]
        calls = {"get": 0, "set": []}
        class Cam:
            def get_picture_quality(self):
                calls["get"] += 1
                return seq[calls["get"]-1]
            def set_picture_quality(self, v):
                calls["set"].append(v)
        result = ensure_raw_jpeg_quality(Cam())
        self.assertIs(result, verified)
        self.assertEqual(calls["set"], ["raw_fine"])
        self.assertEqual(calls["get"], 2)

    def test_verification_failure(self):
        first = self._quality("fine", False, True)
        bad = self._quality("raw_fine", True, False)  # includes_jpeg False
        seq = [first, bad]
        calls = {"get": 0, "set": []}
        class Cam:
            def get_picture_quality(self):
                calls["get"] += 1
                return seq[calls["get"]-1]
            def set_picture_quality(self, v):
                calls["set"].append(v)
        with self.assertRaises(RuntimeError):
            ensure_raw_jpeg_quality(Cam())
        self.assertEqual(calls["set"], ["raw_fine"])
        self.assertEqual(calls["get"], 2)

    def test_verification_wrong_raw_value(self):
        first = self._quality("fine", False, True)
        bad = self._quality("raw_standard", True, True)
        seq = [first, bad]
        calls = {"get": 0, "set": []}
        class Cam:
            def get_picture_quality(self):
                calls["get"] += 1
                return seq[calls["get"]-1]
            def set_picture_quality(self, v):
                calls["set"].append(v)
        with self.assertRaises(RuntimeError):
            ensure_raw_jpeg_quality(Cam())
        self.assertEqual(calls["set"], ["raw_fine"])


class WhiteBalanceTests(unittest.TestCase):
    """Verify Kelvin white-balance validation, setting, and camera readback."""
    def _menu_item(self, option2):
        from types import SimpleNamespace
        return SimpleNamespace(attributes={"option2": option2} if option2 is not None else {})

    def _menu(self, option2):
        from types import SimpleNamespace
        item = self._menu_item(option2)
        m = SimpleNamespace()
        m.find = lambda vid, _it=item: _it if vid == "menu_item_id_whitebalance_color_temp" else None
        return m

    def test_successful_5000(self):
        calls = {"set": [], "get": 0, "menu": 0}
        class Cam:
            def set_white_balance_temperature(self, k):
                calls["set"].append(k)
            def get_setting(self, name):
                calls["get"] += 1
                self._name = name  # noqa
                from types import SimpleNamespace
                return SimpleNamespace(raw_value="color_temp")
            def get_current_menu(self):
                calls["menu"] += 1
                return self._menu
        cam = Cam()
        cam._menu = self._menu("5000")
        result = set_and_verify_white_balance_temperature(cam, 5000)
        self.assertEqual(result, 5000)
        self.assertEqual(calls["set"], [5000])
        self.assertEqual(calls["get"], 1)
        self.assertEqual(calls["menu"], 1)

    def test_invalid_kelvin_before_camera_call(self):
        for bad in [True, 2499, 10001, 5050, 5000.0]:
            with self.subTest(bad=bad):
                class Cam:
                    def set_white_balance_temperature(self, k):
                        raise AssertionError("should not be called")
                    def get_setting(self, n):
                        raise AssertionError("should not be called")
                    def get_current_menu(self):
                        raise AssertionError("should not be called")
                with self.assertRaises((TypeError, ValueError)):
                    set_and_verify_white_balance_temperature(Cam(), bad)  # type: ignore

    def test_setter_failure_propagates(self):
        err = RuntimeError("setter boom")
        calls = {"set": 0, "get": 0, "menu": 0}
        class Cam:
            def set_white_balance_temperature(self, k):
                calls["set"] += 1
                raise err
            def get_setting(self, n):
                calls["get"] += 1
                raise AssertionError
            def get_current_menu(self):
                calls["menu"] += 1
                raise AssertionError
        with self.assertRaises(RuntimeError) as cm:
            set_and_verify_white_balance_temperature(Cam(), 5000)
        self.assertIs(cm.exception, err)
        self.assertEqual(calls["set"], 1)
        self.assertEqual(calls["get"], 0)
        self.assertEqual(calls["menu"], 0)

    def test_wrong_mode(self):
        class Cam:
            def set_white_balance_temperature(self, k): pass
            def get_setting(self, n):
                from types import SimpleNamespace
                return SimpleNamespace(raw_value="daylight")
            def get_current_menu(self):
                raise AssertionError("should not be called after mode failure")
        with self.assertRaises(RuntimeError):
            set_and_verify_white_balance_temperature(Cam(), 5000)

    def test_menu_missing(self):
        class Cam:
            def set_white_balance_temperature(self, k): pass
            def get_setting(self, n):
                from types import SimpleNamespace
                return SimpleNamespace(raw_value="color_temp")
            def get_current_menu(self):
                from types import SimpleNamespace
                m = SimpleNamespace()
                m.find = lambda vid: None
                return m
        with self.assertRaises(RuntimeError):
            set_and_verify_white_balance_temperature(Cam(), 5000)

    def test_option2_missing(self):
        class Cam:
            def set_white_balance_temperature(self, k): pass
            def get_setting(self, n):
                from types import SimpleNamespace
                return SimpleNamespace(raw_value="color_temp")
            def get_current_menu(self):
                from types import SimpleNamespace
                it = SimpleNamespace(attributes={})
                m = SimpleNamespace()
                m.find = lambda vid: it
                return m
        with self.assertRaises(RuntimeError):
            set_and_verify_white_balance_temperature(Cam(), 5000)

    def test_option2_malformed(self):
        class Cam:
            def set_white_balance_temperature(self, k): pass
            def get_setting(self, n):
                from types import SimpleNamespace
                return SimpleNamespace(raw_value="color_temp")
            def get_current_menu(self):
                from types import SimpleNamespace
                it = SimpleNamespace(attributes={"option2": "five-thousand"})
                m = SimpleNamespace()
                m.find = lambda vid: it
                return m
        with self.assertRaises(RuntimeError):
            set_and_verify_white_balance_temperature(Cam(), 5000)

    def test_different_kelvin(self):
        class Cam:
            def set_white_balance_temperature(self, k): pass
            def get_setting(self, n):
                from types import SimpleNamespace
                return SimpleNamespace(raw_value="color_temp")
            def get_current_menu(self):
                from types import SimpleNamespace
                it = SimpleNamespace(attributes={"option2": "5100"})
                m = SimpleNamespace()
                m.find = lambda vid: it
                return m
        with self.assertRaises(RuntimeError):
            set_and_verify_white_balance_temperature(Cam(), 5000)


class FocusTests(unittest.TestCase):
    """Verify centered AF-area placement before one-shot autofocus."""
    def _pos(self, cx, cy):
        from types import SimpleNamespace
        return SimpleNamespace(confirmed_x=cx, confirmed_y=cy)

    def test_exact_center_success(self):
        calls = {"pos": [], "af": 0}
        pos = self._pos(500, 500)
        class Cam:
            def set_focus_position(self, x, y):
                calls["pos"].append((x, y))
                return pos
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
        result = center_and_autofocus_once(Cam())
        self.assertIs(result, pos)
        self.assertEqual(calls["pos"], [(500, 500)])
        self.assertEqual(calls["af"], 1)

    def test_plus_minus_one_accepted(self):
        calls = {"af": 0}
        pos = self._pos(499, 501)
        class Cam:
            def set_focus_position(self, x, y):
                return pos
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
        result = center_and_autofocus_once(Cam())
        self.assertIs(result, pos)
        self.assertEqual(calls["af"], 1)

    def test_missing_confirmed(self):
        for cx, cy in [(None, 500), (500, None), (None, None)]:
            with self.subTest(cx=cx, cy=cy):
                calls = {"af": 0}
                class Cam:
                    def set_focus_position(self, x, y):
                        return self._pos
                    def trigger_one_shot_autofocus(self):
                        calls["af"] += 1
                cam = Cam()
                cam._pos = self._pos(cx, cy)
                with self.assertRaises(RuntimeError):
                    center_and_autofocus_once(cam)
                self.assertEqual(calls["af"], 0)

    def test_outside_tolerance(self):
        for cx, cy in [(498, 500), (500, 502), (703, 721), (502, 500)]:
            with self.subTest(cx=cx, cy=cy):
                calls = {"af": 0}
                class Cam:
                    def set_focus_position(self, x, y):
                        return self._pos
                    def trigger_one_shot_autofocus(self):
                        calls["af"] += 1
                cam = Cam()
                cam._pos = self._pos(cx, cy)
                with self.assertRaises(RuntimeError):
                    center_and_autofocus_once(cam)
                self.assertEqual(calls["af"], 0)

    def test_set_focus_failure(self):
        err = RuntimeError("focus boom")
        calls = {"af": 0}
        class Cam:
            def set_focus_position(self, x, y):
                raise err
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
        with self.assertRaises(RuntimeError) as cm:
            center_and_autofocus_once(Cam())
        self.assertIs(cm.exception, err)
        self.assertEqual(calls["af"], 0)

    def test_autofocus_failure(self):
        err = RuntimeError("af boom")
        calls = {"pos": 0, "af": 0}
        pos = self._pos(500, 500)
        class Cam:
            def set_focus_position(self, x, y):
                calls["pos"] += 1
                return pos
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
                raise err
        with self.assertRaises(RuntimeError) as cm:
            center_and_autofocus_once(Cam())
        self.assertIs(cm.exception, err)
        self.assertEqual(calls["pos"], 1)
        self.assertEqual(calls["af"], 1)

    def test_constants(self):
        self.assertEqual(FOCUS_CENTER_X, 500)
        self.assertEqual(FOCUS_CENTER_Y, 500)
        self.assertEqual(FOCUS_CONFIRMATION_TOLERANCE, 1)


class TypeAnnotationTests(unittest.TestCase):
    """Protect the public type-annotation contract of setup helper functions."""
    def test_public_signatures(self):
        import typing
        import lumix_setup
        from lumix_g7 import FocusPosition, LumixCamera, PictureQualitySetting
        hints_q = typing.get_type_hints(lumix_setup.ensure_raw_jpeg_quality)
        hints_wb = typing.get_type_hints(lumix_setup.set_and_verify_white_balance_temperature)
        hints_af = typing.get_type_hints(lumix_setup.center_and_autofocus_once)
        self.assertIs(hints_q["camera"], LumixCamera)
        self.assertIs(hints_q["return"], PictureQualitySetting)
        self.assertIs(hints_wb["camera"], LumixCamera)
        self.assertIs(hints_wb["kelvin"], int)
        self.assertIs(hints_wb["return"], int)
        self.assertIs(hints_af["camera"], LumixCamera)
        self.assertIs(hints_af["return"], FocusPosition)


class StrictFocusConfirmationTests(unittest.TestCase):
    """Reject malformed focus-position confirmations before autofocus runs."""
    def _pos(self, cx, cy):
        from types import SimpleNamespace
        return SimpleNamespace(confirmed_x=cx, confirmed_y=cy)

    def test_malformed_float_confirmation(self):
        calls = {"af": 0}
        class Cam:
            def set_focus_position(self, x, y):
                return self._pos
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
        cam = Cam()
        cam._pos = self._pos(501.9, 500)
        with self.assertRaises(RuntimeError):
            center_and_autofocus_once(cam)
        self.assertEqual(calls["af"], 0)

    def test_malformed_string_confirmation(self):
        calls = {"af": 0}
        class Cam:
            def set_focus_position(self, x, y):
                return self._pos
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
        cam = Cam()
        cam._pos = self._pos("500", 500)
        with self.assertRaises(RuntimeError):
            center_and_autofocus_once(cam)
        self.assertEqual(calls["af"], 0)

    def test_malformed_bool_confirmation(self):
        calls = {"af": 0}
        class Cam:
            def set_focus_position(self, x, y):
                return self._pos
            def trigger_one_shot_autofocus(self):
                calls["af"] += 1
        cam = Cam()
        cam._pos = self._pos(True, 500)
        with self.assertRaises(RuntimeError):
            center_and_autofocus_once(cam)
        self.assertEqual(calls["af"], 0)

    def test_valid_integer_boundaries_still_pass(self):
        for cx, cy in [(499, 501), (501, 499), (499, 499), (501, 501)]:
            with self.subTest(cx=cx, cy=cy):
                calls = {"af": 0}
                pos = self._pos(cx, cy)
                class Cam:
                    def set_focus_position(self, x, y):
                        return pos
                    def trigger_one_shot_autofocus(self):
                        calls["af"] += 1
                result = center_and_autofocus_once(Cam())
                self.assertIs(result, pos)
                self.assertEqual(calls["af"], 1)


class AcquireSetupJpegSuccessTests(unittest.TestCase):
    """Verify the successful setup-JPEG acquisition sequence."""
    def test_ordered_success(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            order = []

            def fake_ensure(camera):
                order.append("quality_initial" if not order else "quality_final" if "focal" in order else "quality_initial")
                # Distinguish initial vs final by order length
                if order.count("quality_initial") == 1 and "wb" not in order:
                    order[-1] = "quality_initial"
                elif "focal" in order:
                    order[-1] = "quality_final"
                return mock.MagicMock()

            # More deterministic: we track via side_effect list
            call_order = []

            def ensure_side(camera):
                if not call_order:
                    call_order.append("quality_initial")
                else:
                    call_order.append("quality_final")
                return mock.MagicMock()

            def wb_side(camera, kelvin):
                call_order.append("wb")
                self.assertEqual(kelvin, 5000)

            def focus_side(camera):
                call_order.append("focus")

            def focal_side(camera, destination, download_attempts=3, poll_interval=2.0, discovery_timeout=30.0):
                call_order.append("focal")
                self.assertEqual(destination, ws / SETUP_JPEG_FILENAME)
                # create file at destination
                destination.write_bytes(b"jpeg-bytes")
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=destination)

            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", side_effect=ensure_side), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", side_effect=wb_side), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", side_effect=focus_side), \
                 mock.patch.object(lumix_setup, "measure_focal_length", side_effect=focal_side):
                from types import SimpleNamespace
                cam = SimpleNamespace()
                result = acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertEqual(result.focal_length_mm, 20.0)
                self.assertEqual(result.item_id, "901")
                self.assertEqual(result.local_path, ws / SETUP_JPEG_FILENAME)
                self.assertEqual(call_order, ["quality_initial", "wb", "focus", "focal", "quality_final"])
                self.assertTrue((ws / SETUP_JPEG_FILENAME).is_file())
                self.assertEqual((ws / SETUP_JPEG_FILENAME).read_bytes(), b"jpeg-bytes")
                # Acquisition alone must not finalize ROI or setup metadata.
                self.assertFalse((ws / SETUP_FILENAME).exists())
                self.assertFalse((ws / SETUP_ROI_JPEG_FILENAME).exists())

            # The setup JPEG comes from one delegated focal-length acquisition.
            self.assertEqual(call_order.count("focal"), 1)
            self.assertEqual(call_order.count("wb"), 1)
            self.assertEqual(call_order.count("focus"), 1)
            self.assertEqual(call_order.count("quality_initial"), 1)
            self.assertEqual(call_order.count("quality_final"), 1)


class AcquireSetupJpegPreconditionTests(unittest.TestCase):
    """Verify preconditions are checked before any camera operation."""
    def test_invalid_kelvin_zero_camera_calls(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality") as m_q, \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature") as m_wb, \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once") as m_f, \
                 mock.patch.object(lumix_setup, "measure_focal_length") as m_foc:
                cam = mock.MagicMock()
                with self.assertRaises((TypeError, ValueError)):
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5050)
                m_q.assert_not_called()
                m_wb.assert_not_called()
                m_f.assert_not_called()
                m_foc.assert_not_called()
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_non_empty_workspace_zero_camera_calls(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "keep").write_bytes(b"keep")
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality") as m_q, \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature") as m_wb, \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once") as m_f, \
                 mock.patch.object(lumix_setup, "measure_focal_length") as m_foc:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                m_q.assert_not_called()
                m_wb.assert_not_called()
                m_f.assert_not_called()
                m_foc.assert_not_called()
                self.assertEqual((ws / "keep").read_bytes(), b"keep")

    def test_missing_parent_no_recursive_creation(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "nope" / "ws"
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality") as m_q:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                m_q.assert_not_called()
                self.assertFalse(ws.exists())
                self.assertFalse((Path(tmp) / "nope").exists())


class AcquireSetupJpegFailureTests(unittest.TestCase):
    """Verify failure propagation and cleanup at each setup-acquisition stage."""
    def test_initial_quality_failure(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            err = RuntimeError("quality boom")
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", side_effect=[err]) as m_q, \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature") as m_wb, \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once") as m_f, \
                 mock.patch.object(lumix_setup, "measure_focal_length") as m_foc:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError) as cm:
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertIs(cm.exception, err)
                m_wb.assert_not_called()
                m_f.assert_not_called()
                m_foc.assert_not_called()
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_wb_failure(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            err = RuntimeError("wb boom")
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", side_effect=err) as m_wb, \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once") as m_f, \
                 mock.patch.object(lumix_setup, "measure_focal_length") as m_foc:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError) as cm:
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertIs(cm.exception, err)
                m_f.assert_not_called()
                m_foc.assert_not_called()
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_focus_failure(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            err = RuntimeError("focus boom")
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", return_value=5000), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", side_effect=err) as m_f, \
                 mock.patch.object(lumix_setup, "measure_focal_length") as m_foc:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError) as cm:
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertIs(cm.exception, err)
                m_foc.assert_not_called()
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_focal_failure_no_final_quality(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            err = RuntimeError("focal boom")
            # ensure initial quality succeeds, final should not be called if focal fails
            mock_q = mock.MagicMock()
            # first call succeeds, second should not happen if focal fails? Actually acquire does: ensure, wb, focus, focal, then final ensure. If focal raises, final ensure not called.
            call_count = {"q": 0}
            def fake_q(camera):
                call_count["q"] += 1
                return mock.MagicMock()
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", side_effect=fake_q) as m_q, \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", return_value=5000), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "measure_focal_length", side_effect=err) as m_foc:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError) as cm:
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertIs(cm.exception, err)
                self.assertEqual(m_foc.call_count, 1)
                self.assertEqual(call_count["q"], 1)  # only initial
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_final_quality_failure_cleans_setup_jpg(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            err = RuntimeError("final quality boom")
            def fake_focal(camera, destination, **kw):
                destination.write_bytes(b"jpeg")
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=destination)
            # ensure side effect: first call succeeds, second raises
            q_calls = []
            def fake_q(camera):
                if not q_calls:
                    q_calls.append(1)
                    return mock.MagicMock()
                raise err
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", side_effect=fake_q), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", return_value=5000), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "measure_focal_length", side_effect=fake_focal):
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError) as cm:
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertIs(cm.exception, err)
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())


class RetainedContractTests(unittest.TestCase):
    """Verify that the retained setup JPEG is a safe regular file at the expected path."""
    def test_wrong_local_path(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_focal(camera, destination, **kw):
                # A retained file reported at a different path violates the acquisition contract.
                destination.write_bytes(b"jpeg")
                from types import SimpleNamespace
                other = destination.parent / "other.jpg"
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=other)
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", return_value=5000), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "measure_focal_length", side_effect=fake_focal):
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_file_missing_after_focal(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_focal(camera, destination, **kw):
                # Reporting the expected path is insufficient when no regular file exists there.
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=destination)
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", return_value=5000), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "measure_focal_length", side_effect=fake_focal):
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_symlink_removed(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            # External symlink targets must remain untouched by cleanup.
            target = Path(tmp) / "target.jpg"
            target.write_bytes(b"target-bytes")
            def fake_focal(camera, destination, **kw):
                # A symlink cannot be accepted as the retained setup JPEG.
                if destination.exists() or destination.is_symlink():
                    destination.unlink(missing_ok=True)
                destination.symlink_to(target)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=destination)
            # Need to make ensure second quality fail to trigger cleanup? Actually symlink check happens before final quality, in acquire
            with mock.patch.object(lumix_setup, "ensure_raw_jpeg_quality", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "set_and_verify_white_balance_temperature", return_value=5000), \
                 mock.patch.object(lumix_setup, "center_and_autofocus_once", return_value=mock.MagicMock()), \
                 mock.patch.object(lumix_setup, "measure_focal_length", side_effect=fake_focal):
                cam = mock.MagicMock()
                try:
                    acquire_setup_jpeg(cam, ws, white_balance_kelvin=5000)
                except RuntimeError:
                    pass
                else:
                    self.fail("should have raised")
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())
                self.assertFalse((ws / SETUP_JPEG_FILENAME).is_symlink())
                self.assertEqual(target.read_bytes(), b"target-bytes")
                # skip on unsupported platforms already handled by try
                if os.name == "nt":
                    # Windows symlink may require privilege, but we already created; check
                    pass


class RunSetupOperatorTests(unittest.TestCase):
    """Verify the operator-guided setup flow and ROI confirmation loop."""
    def _make_cam(self):
        return mock.MagicMock()

    def _fake_acquire(self, camera, workspace, white_balance_kelvin, **kwargs):
        jpg = workspace / SETUP_JPEG_FILENAME
        _make_jpeg(jpg, w=100, h=80)
        from types import SimpleNamespace
        return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)

    def test_ready_y_yes_and_normalized_input_proceed(self):
        import lumix_setup
        for readiness in ("y", "yes", "  YES  "):
            with self.subTest(readiness=readiness), tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp) / "ws"
                inputs = iter([readiness, "10 5 60 40", "y"])
                with mock.patch.object(
                    lumix_setup, "acquire_setup_jpeg", side_effect=self._fake_acquire
                ) as acquire:
                    payload = run_setup(
                        self._make_cam(),
                        ws,
                        white_balance_kelvin=5000,
                        input_fn=lambda _: next(inputs),
                        output_fn=lambda _: None,
                    )
                acquire.assert_called_once()
                self.assertEqual(payload["roi"]["left"], 10)

    def test_ready_n_no_and_empty_abort_exactly(self):
        import lumix_setup
        for readiness in ("n", "no", ""):
            with self.subTest(readiness=readiness), tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp) / "ws"
                with mock.patch.object(lumix_setup, "acquire_setup_jpeg") as acquire:
                    with self.assertRaises(RuntimeError) as raised:
                        run_setup(
                            self._make_cam(),
                            ws,
                            white_balance_kelvin=5000,
                            input_fn=lambda _: readiness,
                            output_fn=lambda _: None,
                        )
                self.assertEqual(str(raised.exception), "setup aborted by operator")
                acquire.assert_not_called()
                self.assertFalse((ws / SETUP_JPEG_FILENAME).exists())

    def test_invalid_ready_answer_reprompts_without_acquiring(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            outputs = []
            answers = iter(["later", "n"])
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg") as acquire:
                def input_fn(prompt):
                    acquire.assert_not_called()
                    return next(answers)

                with self.assertRaises(RuntimeError) as raised:
                    run_setup(
                        self._make_cam(),
                        Path(tmp) / "ws",
                        white_balance_kelvin=5000,
                        input_fn=input_fn,
                        output_fn=outputs.append,
                    )
            self.assertEqual(str(raised.exception), "setup aborted by operator")
            self.assertIn("Please answer y or n.", outputs)
            acquire.assert_not_called()

    def test_invalid_ready_answer_then_y_acquires_once(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            outputs = []
            answers = iter(["invalid", "y", "10 5 60 40", "y"])
            with mock.patch.object(
                lumix_setup, "acquire_setup_jpeg", side_effect=self._fake_acquire
            ) as acquire:
                payload = run_setup(
                    self._make_cam(),
                    ws,
                    white_balance_kelvin=5000,
                    input_fn=lambda _: next(answers),
                    output_fn=outputs.append,
                )
            self.assertEqual(payload["roi"]["left"], 10)
            self.assertIn("Please answer y or n.", outputs)
            acquire.assert_called_once()

    def test_ready_eof_aborts_exactly_without_acquiring(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg") as acquire:
                with self.assertRaises(RuntimeError) as raised:
                    run_setup(
                        self._make_cam(),
                        Path(tmp) / "ws",
                        white_balance_kelvin=5000,
                        input_fn=mock.Mock(side_effect=EOFError),
                        output_fn=lambda _: None,
                    )
            self.assertEqual(str(raised.exception), "setup aborted by operator")
            acquire.assert_not_called()

    def test_ready_valid_roi(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            # need real JPEG for finalize to succeed; we will patch acquire to create one
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                # prepare workspace already done by run_setup's acquire (which calls prepare)
                # Here our fake is called after readiness confirmation.
                jpg = workspace / SETUP_JPEG_FILENAME
                # create JPEG with correct dimensions
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            inputs = iter(["y", "10 5 60 40", "y"])
            def inp(prompt):
                return next(inputs)
            outputs = []
            def out(s):
                outputs.append(s)
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire) as m_acq:
                payload = run_setup(cam, ws, white_balance_kelvin=5000, input_fn=inp, output_fn=out)
                self.assertEqual(payload["focal_length_mm"], 20.0)
                self.assertEqual(payload["white_balance_kelvin"], 5000)
                m_acq.assert_called_once()
                self.assertTrue((ws / SETUP_FILENAME).is_file())
                self.assertTrue((ws / SETUP_ROI_JPEG_FILENAME).is_file())

    def test_malformed_roi_prompts_again(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                jpg = workspace / SETUP_JPEG_FILENAME
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            # Malformed operator input is rejected without aborting the ROI selection loop.
            inputs = iter(["y", "10 5 60", "10 5 60 40", "y"])
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire):
                payload = run_setup(cam, ws, white_balance_kelvin=5000, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual(payload["roi"]["left"], 10)

    def test_geometrically_invalid_roi_prompts_again(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                jpg = workspace / SETUP_JPEG_FILENAME
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            # Geometrically invalid coordinates are rejected before confirmation.
            inputs = iter(["y", "60 5 10 40", "10 5 60 40", "y"])
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire):
                payload = run_setup(cam, ws, white_balance_kelvin=5000, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual(payload["roi"]["left"], 10)

    def test_operator_answers_no_prompts_again(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                jpg = workspace / SETUP_JPEG_FILENAME
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            inputs = iter(["y", "10 5 60 40", "n", "10 5 60 40", "yes"])
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire):
                payload = run_setup(cam, ws, white_balance_kelvin=5000, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual(payload["roi"]["left"], 10)

    def test_accepted_roi_uses_real_dimensions(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                jpg = workspace / SETUP_JPEG_FILENAME
                # ROI dimensions must come from the acquired JPEG, not fixed assumptions.
                _make_jpeg(jpg, w=123, h=77)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            inputs = iter(["y", "0 0 123 77", "y"])
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire):
                payload = run_setup(cam, ws, white_balance_kelvin=5000, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual(payload["roi"]["image_width"], 123)
                self.assertEqual(payload["roi"]["image_height"], 77)

    def test_focal_passed_to_finalize(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                jpg = workspace / SETUP_JPEG_FILENAME
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=33.33, item_id="901", local_path=jpg)
            captured = {}
            orig_finalize = lumix_setup.finalize_setup_workspace
            def spy_finalize(workspace, focal_length_mm, white_balance_kelvin, roi):
                captured["focal"] = focal_length_mm
                captured["wb"] = white_balance_kelvin
                return orig_finalize(workspace, focal_length_mm=focal_length_mm, white_balance_kelvin=white_balance_kelvin, roi=roi)
            inputs = iter(["y", "10 5 60 40", "y"])
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire), \
                 mock.patch.object(lumix_setup, "finalize_setup_workspace", side_effect=spy_finalize):
                run_setup(cam, ws, white_balance_kelvin=5000, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual(captured["focal"], 33.33)

    def test_wb_passed_to_finalize(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                # The requested white balance must propagate consistently through acquisition.
                self.assertEqual(white_balance_kelvin, 6500)
                jpg = workspace / SETUP_JPEG_FILENAME
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            captured = {}
            orig_finalize = lumix_setup.finalize_setup_workspace
            def spy_finalize(workspace, focal_length_mm, white_balance_kelvin, roi):
                captured["wb"] = white_balance_kelvin
                return orig_finalize(workspace, focal_length_mm=focal_length_mm, white_balance_kelvin=white_balance_kelvin, roi=roi)
            inputs = iter(["y", "10 5 60 40", "y"])
            cam = self._make_cam()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire), \
                 mock.patch.object(lumix_setup, "finalize_setup_workspace", side_effect=spy_finalize):
                run_setup(cam, ws, white_balance_kelvin=6500, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual(captured["wb"], 6500)


class RealFinalizationIntegrationTests(unittest.TestCase):
    """Exercise operator flow with the real setup finalization path."""
    @unittest.skipIf(Image is None, "Pillow not available")
    def test_real_finalization(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            def fake_acquire(camera, workspace, white_balance_kelvin, **kw):
                jpg = workspace / SETUP_JPEG_FILENAME
                _make_jpeg(jpg, w=100, h=80)
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="901", local_path=jpg)
            # need to prepare workspace before run_setup? run_setup will do acquire which prepares
            inputs = iter(["y", "10 5 60 40", "y"])
            cam = mock.MagicMock()
            with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire):
                before_jpg_bytes = None
                # We need to capture setup.jpg bytes after acquire but before finalize — we can spy
                orig_finalize = lumix_setup.finalize_setup_workspace
                def spy_finalize(workspace, focal_length_mm, white_balance_kelvin, roi):
                    nonlocal before_jpg_bytes
                    before_jpg_bytes = (workspace / SETUP_JPEG_FILENAME).read_bytes()
                    return orig_finalize(workspace, focal_length_mm=focal_length_mm, white_balance_kelvin=white_balance_kelvin, roi=roi)
                with mock.patch.object(lumix_setup, "finalize_setup_workspace", side_effect=spy_finalize):
                    payload = run_setup(cam, ws, white_balance_kelvin=5000, input_fn=lambda _: next(inputs), output_fn=lambda _: None)
                self.assertEqual((ws / SETUP_JPEG_FILENAME).read_bytes(), before_jpg_bytes)
                self.assertTrue((ws / SETUP_ROI_JPEG_FILENAME).is_file())
                self.assertTrue((ws / SETUP_FILENAME).is_file())
                self.assertEqual(sorted(p.name for p in ws.iterdir()), sorted([SETUP_FILENAME, SETUP_JPEG_FILENAME, SETUP_ROI_JPEG_FILENAME]))
                self.assertEqual(read_setup_json(ws), payload)


class MainCLITests(unittest.TestCase):
    """Verify CLI defaults, custom arguments, and path conversion."""
    def test_main_defaults(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            with mock.patch("lumix_g7.LumixCamera") as MockCam, \
                 mock.patch.object(lumix_setup, "run_setup") as m_run:
                MockCam.return_value.__enter__ = lambda s: mock.MagicMock()
                MockCam.return_value.__exit__ = lambda s, a, b, c: False
                m_run.return_value = {}
                ret = main([str(ws)])
                self.assertEqual(ret, 0)
                MockCam.assert_called_once_with("192.168.54.1")
                m_run.assert_called_once()
                call_kwargs = m_run.call_args[1] if m_run.call_args[1] else {}
                # workspace is second positional arg
                called_ws = m_run.call_args[0][1] if len(m_run.call_args[0]) > 1 else call_kwargs.get("workspace")
                self.assertEqual(Path(called_ws), ws)
                self.assertEqual(call_kwargs.get("white_balance_kelvin", m_run.call_args[1].get("white_balance_kelvin")), 5000)

    def test_main_custom_args(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws2"
            with mock.patch("lumix_g7.LumixCamera") as MockCam, \
                 mock.patch.object(lumix_setup, "run_setup") as m_run:
                MockCam.return_value.__enter__ = lambda s: mock.MagicMock()
                MockCam.return_value.__exit__ = lambda s, a, b, c: False
                m_run.return_value = {}
                ret = main([str(ws), "--host", "10.0.0.1", "--white-balance-kelvin", "6500"])
                self.assertEqual(ret, 0)
                MockCam.assert_called_once_with("10.0.0.1")
                # check white_balance_kelvin propagated
                args, kwargs = m_run.call_args
                wb = kwargs.get("white_balance_kelvin") if "white_balance_kelvin" in kwargs else None
                # also handle case where wb is passed as kw
                if wb is None and len(args) >= 3:
                    wb = args[2]
                # fallback: inspect call
                self.assertTrue(any(str(6500) in str(c) for c in [args, kwargs]) or wb == 6500)

    def test_workspace_parsed_as_path(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws3"
            with mock.patch("lumix_g7.LumixCamera") as MockCam, \
                 mock.patch.object(lumix_setup, "run_setup") as m_run:
                MockCam.return_value.__enter__ = lambda s: mock.MagicMock()
                MockCam.return_value.__exit__ = lambda s, a, b, c: False
                m_run.return_value = {}
                main([str(ws)])
                called_ws = m_run.call_args[0][1]
                self.assertIsInstance(called_ws, Path)


class NoDirectCaptureTests(unittest.TestCase):
    """Protect the rule that setup delegates capture to the focal-length helper."""
    def test_no_direct_capture(self):
        text = Path(TOOLS_DIR / "lumix_setup.py").read_text(encoding="utf-8")
        # Setup must use the high-level focal-length acquisition helper rather than
        # duplicating low-level capture, discovery, or download logic.
        # Count occurrences of direct capture usage outside measure_focal_length context
        # Simple guard: file should not contain camera.capture() nor get_media_list/discover/download outside measure
        # But we allow those strings only inside measure_focal_length import context? For strict check, ensure acquire and run do not contain those.
        # Extract acquire_setup_jpeg and run_setup source via text search
        # We check that the only occurrence of "capture" is in comment or measure_focal_length
        # Simpler: ensure acquire_setup_jpeg body does not contain ".capture"
        import re
        # Find acquire function body
        m = re.search(r"def acquire_setup_jpeg.*?def run_setup", text, flags=re.S)
        self.assertIsNotNone(m)
        body = m.group(0)
        self.assertNotIn("get_media_list", body)
        self.assertNotIn("discover_new_media", body)
        self.assertNotIn("download_media", body)
        self.assertNotIn(".capture(", body)
        # Ensure measure_focal_length is present
        self.assertIn("measure_focal_length", body)

    def test_strict_camera_stub_without_capture(self):
        import lumix_setup
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            # Camera stub exposing only high-level primitives, no low-level media methods
            class StrictCam:
                def __init__(self):
                    self.calls = []
                def get_picture_quality(self):
                    from types import SimpleNamespace
                    return SimpleNamespace(raw_value="raw_fine", includes_raw=True, includes_jpeg=True)
                def set_picture_quality(self, v): pass
                def set_white_balance_temperature(self, k): pass
                def get_setting(self, n):
                    from types import SimpleNamespace
                    return SimpleNamespace(raw_value="color_temp")
                def get_current_menu(self):
                    from types import SimpleNamespace
                    it = SimpleNamespace(attributes={"option2": "5000"})
                    m = SimpleNamespace()
                    m.find = lambda vid: it
                    return m
                def set_focus_position(self, x, y):
                    from types import SimpleNamespace
                    return SimpleNamespace(confirmed_x=500, confirmed_y=500)
                def trigger_one_shot_autofocus(self): pass
                # No capture / get_media_list etc.
            # Patch measure to create file without needing low-level methods
            def fake_focal(camera, destination, **kw):
                destination.write_bytes(b"jpeg")
                from types import SimpleNamespace
                return SimpleNamespace(focal_length_mm=20.0, item_id="1", local_path=destination)
            with mock.patch.object(lumix_setup, "measure_focal_length", side_effect=fake_focal):
                result = acquire_setup_jpeg(StrictCam(), ws, white_balance_kelvin=5000)
                self.assertEqual(result.focal_length_mm, 20.0)


class ProductionContractTests(unittest.TestCase):
    """Protect the production boundary between setup and experiment management."""
    def test_no_experiment_creation(self):
        text = Path(TOOLS_DIR / "lumix_setup.py").read_text(encoding="utf-8")
        self.assertNotIn("create_experiment", text)
        self.assertNotIn("manifest.json", text)
        self.assertNotIn("reference/", text)
        self.assertNotIn("series/", text)
        self.assertNotIn("write_manifest", text)
        self.assertNotIn("plan_series", text)

    def test_no_roi_json(self):
        text = Path(TOOLS_DIR / "lumix_setup.py").read_text(encoding="utf-8")
        self.assertNotIn("write_roi_json", text)
        self.assertNotIn("roi.json", text)

    def test_no_acquisition_keys(self):
        # Protect the persisted setup schema rather than wording used in source documentation.
        payload = build_setup_payload(
            focal_length_mm=20.0,
            white_balance_kelvin=5000,
            roi=_roi(),
        )
        self.assertEqual(
            set(payload),
            {"focal_length_mm", "white_balance_kelvin", "roi"},
        )
        for key in ("iso", "aperture", "shutter_seconds"):
            self.assertNotIn(key, payload)

    def test_constants(self):
        import lumix_setup as m

        self.assertEqual(m.SETUP_FILENAME, "setup.json")
        self.assertEqual(m.SETUP_JPEG_FILENAME, "setup.jpg")
        self.assertEqual(m.SETUP_ROI_JPEG_FILENAME, "setup_roi.jpg")

    def test_module_ordering(self):
        text = Path(TOOLS_DIR / "lumix_setup.py").read_text(encoding="utf-8")
        pos_finalize = text.rfind("def finalize_setup_workspace(")
        pos_guard = text.rfind('if __name__ == "__main__":')
        self.assertNotEqual(pos_finalize, -1)
        self.assertNotEqual(pos_guard, -1)
        self.assertLess(pos_finalize, pos_guard, "finalize must be defined before __main__ guard")
        self.assertEqual(text.count('if __name__ == "__main__":'), 1)

if __name__ == "__main__":
    unittest.main()
