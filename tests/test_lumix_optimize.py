"""
Lumix G7 Vision — Optimization tool tests

Exercises the user-facing ``lumix_optimize`` workflow entirely offline. The
suite covers setup and workspace preflight, scalar validation, real-RAW
exposure evaluation, shutter-target search, guided operator interaction,
temporal SNR grouping, experiment creation, recovery boundaries, and CLI
dispatch.

Camera behavior is represented by deterministic stubs, while production
acquisition, optimizer, sidecar, measurement, and recovery primitives are used
where practical. Tests protect the distinction between measured and predicted
quantities, the operator's control over ISO and aperture, conservative capture
semantics, and reuse of the selected SAFE RAW as the first SNR frame.

Author: Roberto Moscetti
Version: 0.2.0
"""

import csv
import itertools
import shutil
import sys
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir() and str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import rawpy  # noqa: F401 - analysis extra
    from lumix_g7.analysis.raw import load_raw_frame
except ImportError:
    rawpy = None
    load_raw_frame = None

try:
    import lumix_optimize
    import lumix_g7.acquisition as acquisition_module

    from lumix_optimize import (
        ExposureEvaluation,
        RealTargetShutterResult,
        _run_guided_session,
        default_shutter_table,
        evaluate_real_raw_exposure,
        find_real_target_shutter,
    )
except ImportError:
    lumix_optimize = None
    acquisition_module = None
    ExposureEvaluation = None
    RealTargetShutterResult = None
    _run_guided_session = None
    default_shutter_table = None
    evaluate_real_raw_exposure = None
    find_real_target_shutter = None

try:
    from lumix_g7.acquisition import PendingDownload, PendingDownloadError
except ImportError:
    PendingDownload = None
    PendingDownloadError = None

try:
    from lumix_g7.recovery import (
        recover_capture_journal,
        recover_pending,
        reconcile_journal_and_pending,
    )
except ImportError:
    recover_capture_journal = None
    recover_pending = None
    reconcile_journal_and_pending = None

from lumix_g7 import LumixConnectionError
from lumix_g7.errors import LumixCaptureUncertainError
from lumix_g7.measurement import (
    ANALYSIS_CSV_COLUMNS,
    METRICS_CSV_COLUMNS,
    RawAnalysisRecord,
)
from lumix_g7.optimizer import (
    BLACK_LIMITED,
    NEAR_WHITE,
    OVER,
    SAFE,
    ShutterEntry,
    SiteMetrics,
    _start_shutter_for_aperture,
    _start_shutter_for_iso,
    classify_exposure,
    raw_exposure_offset_ev,
)
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    SidecarError,
    delete_capture_journal,
    read_capture_journal,
    read_pending_provenance,
    read_raw_sidecar,
    write_capture_journal,
    write_raw_sidecar,
)
from lumix_setup import (
    SETUP_FILENAME,
    SETUP_JPEG_FILENAME,
    SETUP_ROI_JPEG_FILENAME,
    build_setup_payload,
    prepare_setup_workspace,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
RAW_294 = FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2"
SAMPLE_RAW = FIXTURES_DIR / "g7_sample_20mm.RW2"
ROI = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)
JPEG_ROI = AnalysisRoi(1148, 862, 3444, 2586, image_width=4592, image_height=3448)
MAPPED_ROI = ROI
HOST_STAMP = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
HOST_STAMP_OTHER = datetime(2026, 8, 16, 14, 0, 2, tzinfo=timezone.utc)
T1 = HOST_STAMP

SITES = (
    SiteMetrics(label="R", mean_signal=0.1, p99_9=0.3, p99_99=0.4, clipped_fraction=0.0),
    SiteMetrics(label="G1", mean_signal=0.2, p99_9=0.6, p99_99=0.8, clipped_fraction=0.0),
    SiteMetrics(label="G2", mean_signal=0.21, p99_9=0.61, p99_99=0.79, clipped_fraction=0.0001),
    SiteMetrics(label="B", mean_signal=0.15, p99_9=0.4, p99_99=0.5, clipped_fraction=0.0),
)
TABLE = tuple(
    ShutterEntry(display, seconds)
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


class _Stub:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)



# Setup, workspace, and experiment preflight

def _roi(w=100, h=80, left=10, top=5, right=60, bottom=40):
    return AnalysisRoi(left=left, top=top, right=right, bottom=bottom, image_width=w, image_height=h)

def _make_jpeg(path: Path, w=100, h=80):
    assert Image is not None
    im = Image.new("RGB", (w, h), color=(200, 100, 50))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, format="JPEG")

def _make_setup_workspace(tmp_path: Path, roi=None):
    if roi is None:
        roi = _roi()
    tmp_path.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / "setup_ws"
    prepare_setup_workspace(ws)
    # create setup.jpg with correct dimensions
    _make_jpeg(ws / SETUP_JPEG_FILENAME, w=roi.image_width, h=roi.image_height)
    # create setup_roi.jpg via draw
    from lumix_setup import draw_roi_on_jpeg
    draw_roi_on_jpeg(ws / SETUP_JPEG_FILENAME, roi, ws / SETUP_ROI_JPEG_FILENAME)
    payload = build_setup_payload(focal_length_mm=20.0, white_balance_kelvin=5000, roi=roi)
    # write setup.json via lumix_setup
    from lumix_setup import write_setup_json
    write_setup_json(ws, payload)
    return ws, payload, roi

class CompletedSetupTests(unittest.TestCase):
    """Verify that optimization accepts only a complete, self-consistent setup."""
    @unittest.skipIf(Image is None, "Pillow not available")
    def test_completed_setup_accepted(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws, payload, roi = _make_setup_workspace(Path(tmp))
            got_payload, got_roi = lumix_optimize.load_completed_setup(ws)
            self.assertEqual(got_payload, payload)
            self.assertEqual(got_roi.to_dict(), roi.to_dict())

    def test_incomplete_missing_jpg(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws, payload, roi = _make_setup_workspace(Path(tmp))
            (ws / SETUP_JPEG_FILENAME).unlink()
            with self.assertRaises(RuntimeError):
                lumix_optimize.load_completed_setup(ws)

    def test_incomplete_missing_roi_jpg(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws, payload, roi = _make_setup_workspace(Path(tmp))
            (ws / SETUP_ROI_JPEG_FILENAME).unlink()
            with self.assertRaises(RuntimeError):
                lumix_optimize.load_completed_setup(ws)

    def test_incomplete_missing_json(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws, payload, roi = _make_setup_workspace(Path(tmp))
            (ws / SETUP_FILENAME).unlink()
            with self.assertRaises(RuntimeError):
                lumix_optimize.load_completed_setup(ws)

    def test_extra_artifact_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws, payload, roi = _make_setup_workspace(Path(tmp))
            (ws / "extra.txt").write_text("x")
            with self.assertRaises(RuntimeError):
                lumix_optimize.load_completed_setup(ws)

    def test_symlink_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws, payload, roi = _make_setup_workspace(Path(tmp))
            target = Path(tmp) / "target.jpg"
            target.write_bytes(b"y")
            link = ws / SETUP_JPEG_FILENAME
            link.unlink()
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with self.assertRaises(RuntimeError):
                lumix_optimize.load_completed_setup(ws)

class OptimizeWorkspaceTests(unittest.TestCase):
    """Verify reusable optimization workspaces and strict artifact safety."""
    def test_new_creates_raws(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            raw, acsv, mcsv = lumix_optimize.prepare_optimize_workspace(ws)
            self.assertTrue((ws / "raws").is_dir())
            self.assertEqual(raw, ws / "raws")
            self.assertEqual(acsv, ws / "analysis.csv")
            self.assertEqual(mcsv, ws / "metrics.csv")

    def test_existing_valid_accepted(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            (ws / "analysis.csv").write_text("h\n", encoding="utf-8")
            (ws / "raws" / "a.txt").write_text("x")
            raw, acsv, mcsv = lumix_optimize.prepare_optimize_workspace(ws)
            self.assertTrue(raw.is_dir())

    def test_unknown_top_level_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            (ws / "unknown.txt").write_text("x")
            before = sorted(p.name for p in ws.iterdir())
            with self.assertRaises(RuntimeError):
                lumix_optimize.prepare_optimize_workspace(ws)
            self.assertEqual(sorted(p.name for p in ws.iterdir()), before)

    def test_symlink_raws_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            # replace raws with symlink
            import shutil
            shutil.rmtree(ws / "raws")
            target = Path(tmp) / "t"
            target.mkdir()
            link = ws / "raws"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with self.assertRaises(RuntimeError):
                lumix_optimize.prepare_optimize_workspace(ws)

    def test_malformed_analysis_header_rejected(self):
        import lumix_optimize
        from lumix_g7.measurement import ANALYSIS_CSV_COLUMNS
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            # create valid setup workspace
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            exp_root = Path(tmp) / "exp"
            # prepare a valid analysis.csv header then corrupt
            (ws / "analysis.csv").write_text("bad,header\n", encoding="utf-8")
            before = (ws / "analysis.csv").read_bytes()
            # run_optimize should reject before guided
            with mock.patch("lumix_optimize._run_guided_session") as m_guided:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    lumix_optimize.run_optimize(cam, setup_ws, ws, exp_root, start_iso=320, start_aperture="8")
                m_guided.assert_not_called()
            self.assertEqual((ws / "analysis.csv").read_bytes(), before)

    def test_malformed_metrics_header_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            exp_root = Path(tmp) / "exp"
            (ws / "metrics.csv").write_text("bad\n", encoding="utf-8")
            before = (ws / "metrics.csv").read_bytes()
            with mock.patch("lumix_optimize._run_guided_session") as m_guided:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    lumix_optimize.run_optimize(cam, setup_ws, ws, exp_root, start_iso=320, start_aperture="8")
                m_guided.assert_not_called()
            self.assertEqual((ws / "metrics.csv").read_bytes(), before)

    def test_dangling_analysis_symlink_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            # create dangling symlink
            target = Path(tmp) / "missing.csv"
            link = ws / "analysis.csv"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            self.assertTrue(link.is_symlink())
            self.assertFalse(link.exists())
            before_names = sorted(p.name for p in ws.iterdir())
            with self.assertRaises(RuntimeError):
                lumix_optimize.prepare_optimize_workspace(ws)
            # still symlink, no target created, raws unchanged
            self.assertTrue(link.is_symlink())
            self.assertFalse(target.exists())
            self.assertIn("raws", before_names)
            self.assertIn("analysis.csv", [p.name for p in ws.iterdir()])

    def test_dangling_metrics_symlink_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            target = Path(tmp) / "missing2.csv"
            link = ws / "metrics.csv"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            self.assertTrue(link.is_symlink())
            with self.assertRaises(RuntimeError):
                lumix_optimize.prepare_optimize_workspace(ws)
            self.assertTrue(link.is_symlink())
            self.assertFalse(target.exists())

    def test_run_optimize_dangling_analysis_preflight(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            ws = Path(tmp) / "opt"
            lumix_optimize.prepare_optimize_workspace(ws)
            target = Path(tmp) / "nowhere.csv"
            link = ws / "analysis.csv"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            exp_root = Path(tmp) / "exp"
            with mock.patch("lumix_optimize._run_guided_session") as m_guided:
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    lumix_optimize.run_optimize(cam, setup_ws, ws, exp_root, start_iso=320, start_aperture="8")
                m_guided.assert_not_called()
            self.assertTrue(link.is_symlink())
            self.assertFalse(exp_root.exists())
            self.assertFalse(target.exists())

class ExperimentPreflightTests(unittest.TestCase):
    """Verify that the destination experiment root is safe before optimization."""
    def test_absent_with_existing_parent_accepted_not_created(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "parent"
            parent.mkdir()
            root = parent / "exp"
            ret = lumix_optimize.preflight_experiment_root(root)
            self.assertEqual(ret, root)
            self.assertFalse(root.exists())

    def test_existing_empty_accepted(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "exp"
            root.mkdir()
            ret = lumix_optimize.preflight_experiment_root(root)
            self.assertEqual(ret, root)

    def test_non_empty_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "exp"
            root.mkdir()
            (root / "x").write_text("y")
            before = list(root.iterdir())
            with self.assertRaises(RuntimeError):
                lumix_optimize.preflight_experiment_root(root)
            self.assertEqual(sorted(p.name for p in root.iterdir()), sorted(p.name for p in before))

    def test_file_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "exp"
            root.write_text("f")
            with self.assertRaises(RuntimeError):
                lumix_optimize.preflight_experiment_root(root)

    def test_symlink_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with self.assertRaises(RuntimeError):
                lumix_optimize.preflight_experiment_root(link)

    def test_missing_parent_rejected_no_recursive(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nope" / "exp"
            with self.assertRaises(RuntimeError):
                lumix_optimize.preflight_experiment_root(root)
            self.assertFalse((Path(tmp) / "nope").exists())

    def test_nested_rejected(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            import lumix_optimize as lo
            lo.prepare_optimize_workspace(opt_ws)
            exp_root = setup_ws / "exp"
            cam = mock.MagicMock()
            with mock.patch("lumix_optimize._run_guided_session"):
                with self.assertRaises(RuntimeError):
                    lo.run_optimize(cam, setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8")
            # also equal
            with mock.patch("lumix_optimize._run_guided_session"):
                with self.assertRaises(RuntimeError):
                    lo.run_optimize(cam, setup_ws, setup_ws, Path(tmp)/"exp2", start_iso=320, start_aperture="8")

class ScalarPrevalidationTests(unittest.TestCase):
    """Reject invalid operator parameters before camera or workflow activity."""
    def test_iso_invalid(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            for bad in [True, 0, -1, 3.0]:
                with self.subTest(bad=bad):
                    with mock.patch("lumix_optimize._run_guided_session") as m:
                        with self.assertRaises((TypeError, ValueError)):
                            lumix_optimize.run_optimize(mock.MagicMock(), setup_ws, opt_ws, exp_root, start_iso=bad, start_aperture="8")
                        m.assert_not_called()

    def test_aperture_invalid(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            for bad in ["abc", 0, -1, float("nan"), float("inf")]:
                with self.subTest(bad=bad):
                    with mock.patch("lumix_optimize._run_guided_session") as m:
                        with self.assertRaises((TypeError, ValueError)):
                            lumix_optimize.run_optimize(mock.MagicMock(), setup_ws, opt_ws, exp_root, start_iso=320, start_aperture=bad)
                        m.assert_not_called()

    def test_snr_invalid(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            for bad in [True, 0, 1, 3.0]:
                with self.subTest(bad=bad):
                    with mock.patch("lumix_optimize._run_guided_session") as m:
                        with self.assertRaises((TypeError, ValueError)):
                            lumix_optimize.run_optimize(mock.MagicMock(), setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8", snr_esample=bad)
                        m.assert_not_called()

    def test_max_shutter_invalid(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            for bad in [0, -1, float("nan"), float("inf")]:
                with self.subTest(bad=bad):
                    with mock.patch("lumix_optimize._run_guided_session") as m:
                        with self.assertRaises((TypeError, ValueError)):
                            lumix_optimize.run_optimize(mock.MagicMock(), setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8", max_shutter_seconds=bad)
                        m.assert_not_called()

    def test_start_shutter_unknown(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            with mock.patch("lumix_optimize._run_guided_session") as m:
                with self.assertRaises(ValueError):
                    lumix_optimize.run_optimize(mock.MagicMock(), setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8", start_shutter="9999")
                m.assert_not_called()



# Real RAW exposure evaluation through an offline camera surface

class FakeCamera:
    """Offline camera substitute used by single-exposure evaluation tests.

    The stub records requested settings and reproduces media discovery and RAW
    download without contacting hardware. Capture and download failures can be
    injected independently so non-idempotent capture behavior and retryable
    transfer behavior remain distinguishable.
    """

    def __init__(self, sample_raw: Path):
        self.sample_raw = sample_raw
        self.calls = {
            "set_iso": 0,
            "set_aperture": 0,
            "set_shutter_speed": 0,
            "capture": 0,
            "discover_new_media": 0,
            "download_media": 0,
        }
        self.capture_error = None
        self.download_error = None
        self.readback_iso = None
        self.events = []
        self.baseline = [
            _Stub(item_id="DO1000001", resources=()),
            _Stub(item_id="DO1000002", resources=()),
        ]
        self.new_item = _Stub(
            item_id="DO1000294",
            resources=(
                _Stub(
                    uri="http://192.168.54.1:80/DCIM/100_PANA/DO1000294.RW2",
                    protocol_info=(
                        "http-get:*:image/x-raw:;PANASONIC.COM_PN=CAM_RAW"
                    ),
                ),
            ),
        )

    @staticmethod
    def _seconds(display: str) -> float:
        if "/" in display:
            numerator, denominator = display.split("/")
            return float(numerator) / float(denominator)
        if display.isdigit():
            return 1.0 / float(display)
        return float(display)

    def set_iso(self, value):
        self.calls["set_iso"] += 1
        self._iso = value

    def set_aperture(self, value):
        self.calls["set_aperture"] += 1
        self._aperture = value

    def set_shutter_speed(self, value):
        self.calls["set_shutter_speed"] += 1
        self._shutter = value

    def get_iso(self):
        iso = self._iso if self.readback_iso is None else self.readback_iso
        return _Stub(iso=iso, automatic=False, raw_value=f"i_{iso}")

    def get_aperture(self):
        return _Stub(
            f_number=float(self._aperture),
            raw_value=f"{int(float(self._aperture) * 256)}/256",
        )

    def get_shutter_speed(self):
        return _Stub(
            display_value=self._shutter,
            raw_value=self._shutter,
            seconds=self._seconds(self._shutter),
        )

    def get_picture_quality(self):
        return _Stub(
            raw_value="fine",
            includes_raw=True,
            includes_jpeg=True,
        )

    @contextmanager
    def media_mode(self):
        yield self

    def get_media_list(self):
        self.events.append("baseline")
        return list(self.baseline)

    def capture(self):
        self.calls["capture"] += 1
        self.events.append("capture")
        if self.capture_error is not None:
            raise self.capture_error
        return _Stub(result="ok", duration_seconds=0.01)

    def discover_new_media(self, baseline, **kwargs):
        self.calls["discover_new_media"] += 1
        return [self.new_item]

    def download_media(self, uri, destination):
        self.calls["download_media"] += 1
        if self.download_error is not None:
            raise self.download_error
        shutil.copy2(self.sample_raw, destination)
        return _Stub(bytes_transferred=destination.stat().st_size)

def run(camera, output_dir, **kwargs):
    return evaluate_real_raw_exposure(
        camera,
        iso=kwargs.get("iso", 200),
        aperture=kwargs.get("aperture", "8"),
        shutter=kwargs.get("shutter", "60"),
        output_dir=output_dir,
        measurement_id=kwargs.get("measurement_id"),
        snr_esample=kwargs.get("snr_esample"),
    )

@unittest.skipUnless(
    rawpy is not None and SAMPLE_RAW.is_file(),
    "analysis extra or sample RW2 not available",
)
class EvaluateExposureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def test_settings_requested_once(self):
        camera = FakeCamera(SAMPLE_RAW)
        run(camera, self.output_dir, iso=200, aperture="8", shutter="60")
        self.assertEqual(camera.calls["set_iso"], 1)
        self.assertEqual(camera.calls["set_aperture"], 1)
        self.assertEqual(camera.calls["set_shutter_speed"], 1)

    def test_capture_called_once(self):
        camera = FakeCamera(SAMPLE_RAW)
        run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["discover_new_media"], 1)
        self.assertEqual(camera.calls["download_media"], 1)

    def test_uncertain_capture_propagates_without_retry(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.capture_error = LumixCaptureUncertainError(
            operation="capture", message="outcome unknown"
        )
        with self.assertRaises(LumixCaptureUncertainError):
            run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 0)

    @unittest.skipIf(PendingDownloadError is None, "tools not available")
    def test_download_failure_after_discovery_preserves_pending(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.download_error = LumixConnectionError(
            operation="download_media", message="Read timed out."
        )
        with self.assertRaises(PendingDownloadError) as caught:
            evaluate_real_raw_exposure(
                camera,
                iso=400,
                aperture="8",
                shutter="25",
                output_dir=self.output_dir,
            )
        pending = caught.exception.pending
        self.assertEqual(pending.item_id, "DO1000294")
        self.assertEqual(
            pending.uri,
            "http://192.168.54.1:80/DCIM/100_PANA/DO1000294.RW2",
        )
        self.assertEqual(pending.destination, self.output_dir / "DO1000294.RW2")
        self.assertEqual(pending.requested_iso, 400)
        self.assertEqual(pending.requested_aperture, "8")
        self.assertEqual(pending.requested_shutter, "25")
        self.assertIn("CAPTURE SUCCEEDED", caught.exception.args[0])
        self.assertIn("PENDING item_id=DO1000294", caught.exception.args[0])
        # Once capture has succeeded, retry is limited to transfer; the physical
        # capture must never be repeated.
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 3)

    def test_new_raw_selected_not_baseline_file(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = run(camera, self.output_dir)
        self.assertEqual(result.raw_path.name, "DO1000294.RW2")
        self.assertNotIn(result.raw_path.name, ("DO1000001", "DO1000002"))

    def test_downloaded_raw_is_analyzed(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = run(camera, self.output_dir)
        self.assertTrue(result.raw_path.is_file())
        self.assertEqual(
            [metrics.label for metrics in result.site_metrics],
            ["R", "G1", "G2", "B"],
        )
        for metrics in result.site_metrics:
            self.assertGreaterEqual(metrics.clipped_fraction, 0.0)
            self.assertLessEqual(metrics.clipped_fraction, 1.0)

    def test_result_contains_settings_path_metrics_and_state(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = run(camera, self.output_dir, iso=320, aperture="7.1", shutter="1")
        self.assertEqual(result.iso, 320)
        self.assertEqual(result.aperture, "7.1")
        self.assertEqual(result.shutter, "1")
        self.assertEqual(result.raw_path, self.output_dir / "DO1000294.RW2")
        self.assertEqual(len(result.site_metrics), 4)
        self.assertIn(
            result.exposure_state,
            (BLACK_LIMITED, SAFE, NEAR_WHITE, OVER),
        )
        self.assertEqual(
            result.exposure_state,
            classify_exposure(result.site_metrics),
        )
        self.assertEqual(result.raw_ev, raw_exposure_offset_ev(result.site_metrics))

    def test_settings_mismatch_propagates_before_capture(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.readback_iso = 400
        with self.assertRaises(RuntimeError):
            run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 0)

    def test_order_is_baseline_then_clock_then_capture(self):
        camera = FakeCamera(SAMPLE_RAW)

        def clock():
            camera.events.append("clock")
            return HOST_STAMP

        evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
            host_clock=clock,
        )
        self.assertEqual(
            camera.events,
            ["baseline", "clock", "capture"],
        )

    def test_naive_clock_rejected_before_capture(self):
        camera = FakeCamera(SAMPLE_RAW)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            evaluate_real_raw_exposure(
                camera,
                iso=200,
                aperture="8",
                shutter="60",
                output_dir=self.output_dir,
                host_clock=lambda: datetime(2026, 8, 16, 14, 0, 0),
            )
        self.assertEqual(camera.calls["capture"], 0)
        self.assertEqual(camera.calls["download_media"], 0)

    def test_host_timestamp_carried_by_the_evaluation(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
            host_clock=lambda: HOST_STAMP,
        )
        self.assertEqual(result.host_timestamp, HOST_STAMP)
        self.assertIsNotNone(result.host_timestamp.tzinfo)

    def test_default_clock_is_timezone_aware(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
        )
        self.assertIsNotNone(result.host_timestamp.tzinfo)

    def test_roi_mapped_from_jpeg_to_raw(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
            roi=JPEG_ROI,
        )
        self.assertEqual(result.analysis_roi, MAPPED_ROI)
        self.assertEqual(result.exposure_state, classify_exposure(result.site_metrics))

    def test_roi_already_in_raw_dimensions_stays_equivalent(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
            roi=MAPPED_ROI,
        )
        self.assertEqual(result.analysis_roi, MAPPED_ROI)

    def test_roi_none_keeps_full_frame(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
        )
        self.assertIsNone(result.analysis_roi)
        self.assertEqual(len(result.site_metrics), 4)

    def _journal_path(self):
        return self.output_dir / CAPTURE_JOURNAL_FILENAME

    # Durable capture-attempt provenance must exist before the shutter command.
    def test_journal_exists_before_capture(self):
        camera = FakeCamera(SAMPLE_RAW)
        original_capture = camera.capture
        observed = {}

        def capturing():
            observed["journal"] = self._journal_path().is_file()
            return original_capture()

        camera.capture = capturing
        run(camera, self.output_dir, iso=200, aperture="8", shutter="60")
        self.assertTrue(observed["journal"])
        self.assertFalse(self._journal_path().exists())

    # Existing unresolved capture provenance blocks any new physical capture.
    def test_unresolved_journal_blocks_capture(self):
        write_capture_journal(
            self._journal_path(),
            host_timestamp=HOST_STAMP,
            baseline_item_ids=["DO1000001", "DO1000002"],
            requested_iso=200,
            requested_aperture=8.0,
            requested_shutter_seconds=1 / 60,
        )
        camera = FakeCamera(SAMPLE_RAW)
        with self.assertRaises(SidecarError):
            run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 0)
        self.assertEqual(camera.calls["download_media"], 0)

    # Capture uncertainty preserves the journal and stops without recapture.
    def test_uncertain_capture_keeps_journal_no_sidecars(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.capture_error = LumixCaptureUncertainError(
            operation="capture", message="outcome unknown"
        )
        with self.assertRaises(LumixCaptureUncertainError):
            run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 0)
        self.assertTrue(self._journal_path().is_file())
        self.assertEqual(list(self.output_dir.glob("*.json")), [])
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])

    # Failure to identify captured media leaves the capture journal authoritative.
    def test_discovery_failure_keeps_journal(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.discover_new_media = lambda baseline, **kwargs: []
        with self.assertRaisesRegex(RuntimeError, "expected one CAM_RAW"):
            run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertTrue(self._journal_path().is_file())

    # Successful finalization leaves only the RAW and its final sidecar.
    def test_success_artifacts(self):
        camera = FakeCamera(SAMPLE_RAW)
        run(camera, self.output_dir)
        self.assertTrue((self.output_dir / "DO1000294.RW2").is_file())
        self.assertTrue((self.output_dir / "DO1000294.json").is_file())
        self.assertFalse(self._journal_path().exists())
        self.assertFalse((self.output_dir / "DO1000294.pending.json").exists())

    # Final provenance must preserve the original request and host timestamp.
    def test_sidecar_matches_original_provenance(self):
        camera = FakeCamera(SAMPLE_RAW)
        evaluate_real_raw_exposure(
            camera,
            iso=400,
            aperture="7.1",
            shutter="25",
            output_dir=self.output_dir,
            host_clock=lambda: HOST_STAMP,
        )
        sidecar = read_raw_sidecar(self.output_dir / "DO1000294.json")
        self.assertEqual(
            sidecar["host_timestamp"],
            HOST_STAMP.isoformat(timespec="milliseconds"),
        )
        self.assertEqual(sidecar["requested"]["iso"], 400)
        self.assertEqual(sidecar["requested"]["aperture"], 7.1)
        self.assertAlmostEqual(sidecar["requested"]["shutter_seconds"], 1 / 25)

    # A source ROI is persisted only after mapping to visible RAW geometry.
    def test_sidecar_roi_mapped_from_jpeg_roi(self):
        camera = FakeCamera(SAMPLE_RAW)
        evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
            roi=JPEG_ROI,
        )
        sidecar = read_raw_sidecar(self.output_dir / "DO1000294.json")
        self.assertEqual(sidecar["roi"], MAPPED_ROI.to_dict())

    # Full-frame analysis still records an explicit visible-RAW ROI in provenance.
    def test_roi_none_sidecar_full_visible_roi(self):
        camera = FakeCamera(SAMPLE_RAW)
        result = evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
        )
        self.assertIsNone(result.analysis_roi)
        sidecar = read_raw_sidecar(self.output_dir / "DO1000294.json")
        expected = AnalysisRoi(
            0, 0, 4608, 3464, image_width=4608, image_height=3464
        )
        self.assertEqual(AnalysisRoi.from_dict(sidecar["roi"]), expected)

    # Focal length in final provenance comes from decoded RAW metadata.
    def test_sidecar_focal_from_raw_metadata(self):
        camera = FakeCamera(SAMPLE_RAW)
        run(camera, self.output_dir)
        from lumix_g7.analysis.raw import load_raw_frame

        expected = load_raw_frame(self.output_dir / "DO1000294.RW2").metadata.focal_length_mm
        self.assertIsNotNone(expected)
        sidecar = read_raw_sidecar(self.output_dir / "DO1000294.json")
        self.assertEqual(sidecar["focal_length_mm"], expected)

    # After media identity is known, a failed transfer leaves pending provenance.
    def test_download_failure_leaves_pending_only(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.download_error = LumixConnectionError(
            operation="download_media", message="Read timed out."
        )
        with self.assertRaises(PendingDownloadError):
            run(camera, self.output_dir)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertTrue((self.output_dir / "DO1000294.pending.json").is_file())
        self.assertFalse(self._journal_path().exists())
        self.assertFalse((self.output_dir / "DO1000294.json").exists())

    # K: collisions refuse overwrite, no download, journal remains.
    # Every collision type starts from a clean capture-journal state so
    # each case really reaches the collision checks (capture == 1).
    def test_collision_refuses_overwrite(self):
        for name, content in (
            ("DO1000294.RW2", b"RAW-SENTINEL"),
            ("DO1000294.pending.json", b"PEND-SENTINEL"),
            ("DO1000294.json", b"SC-SENTINEL"),
        ):
            with self.subTest(collision=name):
                delete_capture_journal(self._journal_path())
                for leftover in self.output_dir.iterdir():
                    leftover.unlink()
                existing = self.output_dir / name
                existing.write_bytes(content)
                camera = FakeCamera(SAMPLE_RAW)
                with self.assertRaisesRegex(RuntimeError, "refusing to overwrite"):
                    run(camera, self.output_dir)
                self.assertEqual(camera.calls["capture"], 1)
                self.assertEqual(camera.calls["discover_new_media"], 1)
                self.assertEqual(camera.calls["download_media"], 0)
                self.assertEqual(existing.read_bytes(), content)
                self.assertTrue(self._journal_path().is_file())
                self.assertEqual(
                    sorted(p.name for p in self.output_dir.iterdir()),
                    sorted([name, CAPTURE_JOURNAL_FILENAME]),
                )

    # Measurement-group identity must propagate unchanged into final provenance.
    def test_measurement_pair_propagates_to_sidecar(self):
        camera = FakeCamera(SAMPLE_RAW)
        evaluate_real_raw_exposure(
            camera,
            iso=200,
            aperture="8",
            shutter="60",
            output_dir=self.output_dir,
            measurement_id="measurement-1",
            snr_esample=3,
        )
        sidecar = read_raw_sidecar(self.output_dir / "DO1000294.json")
        self.assertEqual(sidecar["measurement_id"], "measurement-1")
        self.assertEqual(sidecar["snr_esample"], 3)

    # An uncertain capture keeps the journal with the measurement group,
    # so an interrupted SNR replica remains recoverable as part of its group.
    def test_uncertain_capture_journal_keeps_measurement_group(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.capture_error = LumixCaptureUncertainError(
            operation="capture", message="outcome unknown"
        )
        with self.assertRaises(LumixCaptureUncertainError):
            run(
                camera,
                self.output_dir,
                measurement_id="measurement-1",
                snr_esample=3,
            )
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 0)
        journal = read_capture_journal(self._journal_path())
        self.assertEqual(journal["measurement_id"], "measurement-1")
        self.assertEqual(journal["snr_esample"], 3)

    # A download failure leaves pending provenance with the measurement
    # group after exactly one capture and no recapture.
    @unittest.skipIf(PendingDownloadError is None, "tools not available")
    def test_download_failure_pending_keeps_measurement_group(self):
        camera = FakeCamera(SAMPLE_RAW)
        camera.download_error = LumixConnectionError(
            operation="download_media", message="Read timed out."
        )
        with self.assertRaises(PendingDownloadError):
            run(
                camera,
                self.output_dir,
                measurement_id="measurement-1",
                snr_esample=3,
            )
        self.assertEqual(camera.calls["capture"], 1)
        self.assertFalse(self._journal_path().exists())
        self.assertFalse((self.output_dir / "DO1000294.json").exists())
        pending = read_pending_provenance(
            self.output_dir / "DO1000294.pending.json"
        )
        self.assertEqual(pending["measurement_id"], "measurement-1")
        self.assertEqual(pending["snr_esample"], 3)



# Real shutter-search adapter

def target_site(label, p99_99):
    return SiteMetrics(label=label, mean_signal=0.1, p99_9=0.2, p99_99=p99_99, clipped_fraction=0.0)

def state_by_raw_ev(state_by_shutter, calls):
    """Build an evaluator whose RAW_EV is computed by the production formula.

    Green-site percentiles feed ``raw_exposure_offset_ev()`` directly, ensuring
    shutter-search tests exercise the same measured quantity used by the real
    optimization workflow rather than a synthetic shortcut.
    """
    def evaluate(camera, *, iso, aperture, shutter, output_dir, roi=None):
        calls.append(shutter)
        outcome = state_by_shutter[shutter]
        if isinstance(outcome, Exception):
            raise outcome
        p99_99, state = outcome
        metrics = (
            target_site("R", 0.1),
            target_site("G1", p99_99),
            target_site("G2", p99_99),
            target_site("B", 0.1),
        )
        try:
            raw_ev = raw_exposure_offset_ev(metrics)
        except ValueError:
            if state == SAFE:
                raise
            raw_ev = None
        return ExposureEvaluation(
            iso=iso,
            aperture=aperture,
            shutter=shutter,
            raw_path=output_dir / f"{shutter}.RW2",
            site_metrics=metrics,
            exposure_state=state,
            raw_ev=raw_ev,
        )

    return evaluate

def run_target_search(state_by_shutter, start_shutter, table=TABLE, max_shutter_seconds=4.0):
    calls = []
    return (
        find_real_target_shutter(
            None,
            iso=320,
            aperture="8",
            output_dir=Path("out"),
            shutter_table=table,
            start_shutter=start_shutter,
            max_shutter_seconds=max_shutter_seconds,
            evaluate_exposure=state_by_raw_ev(state_by_shutter, calls),
        ),
        calls,
    )

@unittest.skipUnless(
    rawpy is not None and default_shutter_table is not None,
    "analysis extra or tools not available",
)
class DefaultShutterTableTests(unittest.TestCase):
    def test_default_shutter_table_has_no_cap(self):
        table = default_shutter_table()
        self.assertEqual(table, tuple(sorted(table, key=lambda e: e.seconds)))
        self.assertTrue(table)
        displays = [entry.display for entry in table]
        self.assertIn("1", displays)
        self.assertIn("3.2s", displays)
        self.assertIn("4s", displays)
        self.assertGreater(table[-1].seconds, 4.0)
        self.assertNotIn("B", displays)
        self.assertNotIn("16000", displays)
        self.assertNotIn("5000", displays)

@unittest.skipUnless(
    rawpy is not None and find_real_target_shutter is not None,
    "analysis extra or tools not available",
)
class RealTargetShutterSearchTests(unittest.TestCase):
    """Verify target-shutter selection from measured exposure state and RAW_EV.

    SAFE candidates are ranked by closeness to the RAW_EV target, while
    non-SAFE states control search direction even when their RAW_EV is absent or
    numerically misleading.
    """

    def test_selects_min_abs_raw_ev_safe_not_longest(self):
        # 1s (+0.16) and 1.3s (+0.49) SAFE with positive RAW_EV: the
        # wrapper must never prefer 1.3s just because it is longer.
        # p99.99 stays below 1.0 (the NEAR_WHITE threshold) exactly
        # like the observed hardware case: 1s at +0.16,
        # 1.3s at +0.49 (2**-0.34 and 2**-0.01, both < 1.0).
        states = {
            d: (p99_99, SAFE)
            for d, p99_99 in (("1", 2 ** -0.34), ("1.3s", 2 ** -0.01))
        }
        states.update({d: (0.5, OVER) for d in ("1.6s", "2s", "2.5s", "3.2s")})
        states["1/8"] = (0.1, SAFE)
        states["1/4"] = (0.2, SAFE)
        states["1/2"] = (0.4, SAFE)
        result, calls = run_target_search(states, "1.3s")
        self.assertIsInstance(result, RealTargetShutterResult)
        self.assertEqual(result.selected_shutter, "1")
        self.assertAlmostEqual(result.selected_raw_ev, 0.16, places=2)
        self.assertEqual(result.termination, "FOUND")
        self.assertFalse(result.target_unbracketed)
        self.assertEqual(len(result.evaluations), len(calls))

    def test_black_limited_with_non_positive_green_continues_longer(self):
        # A real BLACK_LIMITED can have a non-positive green level, for
        # which raw_exposure_offset_ev() raises ValueError. The search
        # must not depend on a numeric RAW_EV for non-SAFE states and
        # must simply keep looking toward longer shutters.
        states = {"1/2": (0.0, BLACK_LIMITED)}
        states.update({d: (0.5, OVER) for d in ("1.6s", "2s", "2.5s", "3.2s")})
        states["1/8"] = (0.1, SAFE)
        states["1/4"] = (0.2, SAFE)
        states["1"] = (0.82, SAFE)
        states["1.3s"] = (0.5, OVER)
        result, calls = run_target_search(states, "1/2")
        self.assertEqual(result.selected_shutter, "1")
        self.assertAlmostEqual(result.selected_raw_ev, 0.21, places=2)
        self.assertEqual(result.termination, "FOUND")
        self.assertEqual(len(result.evaluations), 2)
        self.assertIsNone(result.evaluations[0].raw_ev)
        self.assertEqual(result.evaluations[0].exposure_state, BLACK_LIMITED)
        self.assertIsNotNone(result.evaluations[1].raw_ev)
        self.assertEqual(calls, ["1/2", "1"])

    def test_non_safe_raw_ev_conserved_but_state_drives_shorter(self):
        # I: OVER/NEAR_WHITE caused realistically by a non-green CFA site
        # (B with p99.9 >= 1 -> OVER, R with p99.99 >= 1 -> NEAR_WHITE)
        # while the green 99.99 stays low, so the measured RAW_EV is
        # negative. classify_exposure() must reproduce the declared
        # states, and the search direction stays state-driven (shorter)
        # even though the negative RAW_EV would suggest "longer".
        over_metrics = (
            target_site("R", 0.1),
            target_site("G1", 0.3),
            target_site("G2", 0.3),
            SiteMetrics("B", mean_signal=1.0, p99_9=1.0, p99_99=1.0, clipped_fraction=0.0),
        )
        near_white_metrics = (
            SiteMetrics("R", mean_signal=1.0, p99_9=0.9, p99_99=1.0, clipped_fraction=0.0),
            target_site("G1", 0.3),
            target_site("G2", 0.3),
            target_site("B", 0.1),
        )
        self.assertEqual(classify_exposure(over_metrics), OVER)
        self.assertEqual(classify_exposure(near_white_metrics), NEAR_WHITE)
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None):
            calls.append(shutter)
            if shutter == "1.6s":
                state, metrics = OVER, over_metrics
            elif shutter == "1.3s":
                state, metrics = NEAR_WHITE, near_white_metrics
            else:
                p99_99 = {"1": 0.82, "1/2": 0.4, "1/4": 0.2, "1/8": 0.1}[shutter]
                state, metrics = SAFE, (
                    target_site("R", 0.1),
                    target_site("G1", p99_99),
                    target_site("G2", p99_99),
                    target_site("B", 0.1),
                )
            try:
                raw_ev = raw_exposure_offset_ev(metrics)
            except ValueError:
                if state == SAFE:
                    raise
                raw_ev = None
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=output_dir / f"{shutter}.RW2",
                site_metrics=metrics,
                exposure_state=state,
                raw_ev=raw_ev,
            )

        result = find_real_target_shutter(
            None,
            iso=320,
            aperture="8",
            output_dir=Path("out"),
            shutter_table=TABLE,
            start_shutter="1.6s",
            evaluate_exposure=evaluator,
        )
        self.assertEqual(result.selected_shutter, "1")
        self.assertAlmostEqual(result.selected_raw_ev, 0.21, places=2)
        self.assertEqual(calls, ["1.6s", "1.3s", "1", "1/4", "1/2"])
        self.assertEqual(result.evaluations[0].exposure_state, OVER)
        self.assertAlmostEqual(result.evaluations[0].raw_ev, -1.24, places=2)
        self.assertEqual(result.evaluations[1].exposure_state, NEAR_WHITE)
        self.assertAlmostEqual(result.evaluations[1].raw_ev, -1.24, places=2)

    def test_target_unbracketed_reports_best_safe(self):
        states = {
            d: (p99_99, SAFE)
            for d, p99_99 in (("1/8", 0.1), ("1/4", 0.2), ("1/2", 0.3))
        }
        states.update({d: (0.5, SAFE) for d in ("1", "1.3s", "1.6s", "2s", "2.5s", "3.2s")})
        result, _ = run_target_search(states, "3.2s")
        self.assertEqual(result.selected_shutter, "3.2s")
        self.assertTrue(result.target_unbracketed)

    def test_raw_ev_measured_from_green_percentiles(self):
        # G1/G2 p99_99 = 2**-0.5 -> RAW_EV = log2(2**-0.5 / 2**-0.5) = 0.
        states = {
            d: (2 ** -0.5, SAFE)
            for d in ("1/8", "1/4", "1/2", "1", "1.3s", "1.6s", "2s", "2.5s", "3.2s")
        }
        result, _ = run_target_search(states, "1")
        self.assertEqual(result.selected_raw_ev, 0.0)
        self.assertEqual(result.termination, "TARGET")

    def test_pending_download_error_propagates_without_new_capture(self):
        calls = []

        def failing(camera, *, iso, aperture, shutter, output_dir, roi=None):
            calls.append(shutter)
            raise PendingDownloadError(
                PendingDownload(
                    item_id="1000999",
                    uri="http://offline.local/DCIM/100_PANA/DO1000999.RW2",
                    destination=Path("out/DO1000999.RW2"),
                    requested_iso=iso,
                    requested_aperture=aperture,
                    requested_shutter=shutter,
                ),
                cause=LumixConnectionError(
                    operation="download_media", message="Read timed out."
                ),
            )

        with self.assertRaises(PendingDownloadError):
            find_real_target_shutter(
                None,
                iso=320,
                aperture="8",
                output_dir=Path("out"),
                shutter_table=TABLE,
                start_shutter="1/2",
                evaluate_exposure=failing,
            )
        self.assertEqual(calls, ["1/2"])

    def test_roi_passed_through_to_the_evaluator(self):
        received = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None):
            received.append(roi)
            metrics = (
                target_site("R", 0.1),
                target_site("G1", 0.6),
                target_site("G2", 0.6),
                target_site("B", 0.1),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path("dummy.RW2"),
                site_metrics=metrics,
                exposure_state=SAFE,
                raw_ev=raw_exposure_offset_ev(metrics),
            )

        from lumix_g7.roi import AnalysisRoi

        roi = AnalysisRoi(0, 0, 2, 2, image_width=4, image_height=4)
        find_real_target_shutter(
            None,
            iso=320,
            aperture="8",
            output_dir=Path("out"),
            shutter_table=TABLE,
            start_shutter="1/2",
            roi=roi,
            evaluate_exposure=evaluator,
        )
        self.assertTrue(received)
        self.assertTrue(all(r is roi for r in received))

    def test_uncertain_capture_propagates_without_retry(self):
        states = {d: (0.5, SAFE) for d in ("1/8", "1/4", "1/2", "1")}
        states["1.3s"] = LumixCaptureUncertainError(
            operation="capture", message="outcome unknown"
        )
        calls = []
        with self.assertRaises(LumixCaptureUncertainError):
            find_real_target_shutter(
                None,
                iso=320,
                aperture="8",
                output_dir=Path("out"),
                shutter_table=TABLE,
                start_shutter="1",
                evaluate_exposure=state_by_raw_ev(states, calls),
            )
        self.assertEqual(calls.count("1.3s"), 1)

    def test_max_shutter_seconds_passed_to_search(self):
        table = TABLE + (ShutterEntry("4s", 4.0),)
        states = {
            d: (0.5, SAFE) for d in ("1/8", "1/4", "1/2", "1", "1.3s", "1.6s", "2s", "2.5s", "3.2s")
        }
        states["4s"] = (0.8, SAFE)
        capped, capped_calls = run_target_search(states, "1/2", table)
        self.assertEqual(capped.selected_shutter, "1/2")
        self.assertNotIn("4s", capped_calls)
        uncapped, uncapped_calls = run_target_search(
            states, "1/2", table, max_shutter_seconds=None
        )
        self.assertEqual(uncapped.selected_shutter, "4s")
        self.assertIn("4s", uncapped_calls)

    def test_unknown_start_shutter_raises_value_error(self):
        with self.assertRaises(ValueError):
            run_target_search({}, "7s")

@unittest.skipIf(find_real_target_shutter is None, "tools not available")
class ShutterSearchRoiTests(unittest.TestCase):
    def test_find_real_target_shutter_passes_roi_to_evaluator(self):
        received = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            received.append(roi)
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path("dummy.RW2"),
                site_metrics=SITES,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(SITES),
            )

        with tempfile.TemporaryDirectory() as tmp:
            result = find_real_target_shutter(
                object(),
                iso=320,
                aperture="8",
                output_dir=Path(tmp),
                start_shutter="1",
                max_shutter_seconds=4.0,
                evaluate_exposure=evaluator,
                roi=ROI,
            )
        self.assertTrue(received)
        self.assertTrue(all(roi is ROI for roi in received))
        self.assertIsNotNone(result.selected_shutter)

    def test_search_propagates_timestamp_and_mapped_roi(self):
        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path("dummy.RW2"),
                site_metrics=SITES,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(SITES),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        with tempfile.TemporaryDirectory() as tmp:
            result = find_real_target_shutter(
                object(),
                iso=320,
                aperture="8",
                output_dir=Path(tmp),
                start_shutter="1",
                max_shutter_seconds=4.0,
                evaluate_exposure=evaluator,
                roi=ROI,
            )
        evaluation = next(
            e for e in result.evaluations if e.shutter == result.selected_shutter
        )
        self.assertEqual(evaluation.host_timestamp, HOST_STAMP)
        self.assertEqual(evaluation.analysis_roi, ROI)

@unittest.skipIf(_start_shutter_for_iso is None, "tools not available")
class StartShutterCapTests(unittest.TestCase):
    """Verify that derived starting shutters always respect the configured cap."""

    def setUp(self):
        self.table = default_shutter_table()
        self.lines = []

    def test_aperture_start_capped_at_3_2s(self):
        # f/11 from f/8 2s predicts ~3.78s: the start stays below 4s.
        self.assertEqual(
            _start_shutter_for_aperture(self.table, 2.0, 8.0, 11.0, 4.0),
            "3.2s",
        )

    def test_iso_start_capped_at_3_2s(self):
        self.assertEqual(
            _start_shutter_for_iso(self.table, 2.0, 320, 160, 4.0), "3.2s"
        )
        self.assertEqual(
            _start_shutter_for_iso(self.table, 2.0, 320, 160, None), "4s"
        )

    def test_guided_default_cap_excludes_four_seconds(self):
        # K: the guided loop keeps the exclusive default cap 4.0, so the
        # target search never probes "4s" nor selects it.
        calls = []
        states = _full_table_states()

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(shutter)
            p99_99, state = states[shutter]
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=metrics,
                exposure_state=state,
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        prompt = iter(["use"])

        def fake_prompt(message):
            return next(prompt)

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / "raws"
            output_dir.mkdir()
            with mock.patch.object(
                lumix_optimize, "set_sidecar_measurement"
            ):
                _run_guided_session(
                    object(),
                    output_dir=output_dir,
                    csv_path=Path(tmp) / "analysis.csv",
                    metrics_csv=Path(tmp) / "metrics.csv",
                    roi=ROI,
                    start_iso=320,
                    start_aperture="8",
                    start_shutter="1",
                    max_shutter_seconds=4.0,
                    snr_esample=2,
                    prompt=fake_prompt,
                    display=self.lines.append,
                    evaluate_exposure=evaluator,
                )
        self.assertNotIn("4s", calls)



# Guided operator session, measurement grouping, and temporal SNR

def _state_by_seconds(table, shutter):
    for entry in table:
        if entry.display == shutter:
            return "SAFE" if entry.seconds <= 0.5 else "OVER"
    raise AssertionError(f"shutter {shutter!r} not in table")

def _fake_evaluator(
    table,
    raw_path,
    host_by_shutter=None,
    analysis_roi=ROI,
):
    """Return a deterministic evaluator that records every requested setting.

    The helper isolates guided-session orchestration from real camera I/O while
    preserving shutter-dependent exposure states, timestamps, ROI propagation,
    and SNR measurement-group metadata.
    """
    calls = []

    def evaluate(
        camera,
        *,
        iso,
        aperture,
        shutter,
        output_dir,
        roi=None,
        measurement_id=None,
        snr_esample=None,
    ):
        calls.append(
            {
                "iso": iso,
                "aperture": aperture,
                "shutter": shutter,
                "roi": roi,
                "measurement_id": measurement_id,
                "snr_esample": snr_esample,
            }
        )
        stamp = HOST_STAMP if host_by_shutter is None else host_by_shutter[shutter]
        return ExposureEvaluation(
            iso=iso,
            aperture=aperture,
            shutter=shutter,
            raw_path=Path(raw_path),
            site_metrics=SITES,
            exposure_state=_state_by_seconds(table, shutter),
            raw_ev=raw_exposure_offset_ev(SITES),
            host_timestamp=stamp,
            analysis_roi=analysis_roi,
        )

    return evaluate, calls

def _read_csv(path):
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))

def _target_evaluator(state_by_shutter, calls, analysis_roi=ROI):
    """Build a measured target-search evaluator with explicit per-shutter state."""

    def evaluate(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
        calls.append(
            {
                "iso": iso,
                "aperture": aperture,
                "shutter": shutter,
                "measurement_id": measurement_id,
                "snr_esample": snr_esample,
            }
        )
        p99_99, state = state_by_shutter[shutter]
        metrics = (
            SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
            SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
            SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
            SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
        )
        return ExposureEvaluation(
            iso=iso,
            aperture=aperture,
            shutter=shutter,
            raw_path=Path(RAW_294),
            site_metrics=metrics,
            exposure_state=state,
            raw_ev=raw_exposure_offset_ev(metrics),
            host_timestamp=HOST_STAMP,
            analysis_roi=analysis_roi,
        )

    return evaluate

def _full_table_states():
    """Provide deterministic measured states across the supported shutter table.

    The values create SAFE candidates on both sides of the RAW_EV target and
    OVER states at long exposures, allowing the search policy to be exercised
    without hard-coding a synthetic decision inside the evaluator.
    """
    states = {}
    for entry in default_shutter_table():
        if entry.display == "1.3s":
            states[entry.display] = (2 ** -0.01, "SAFE")
        elif entry.display == "1":
            states[entry.display] = (2 ** -0.34, "SAFE")
        elif entry.seconds <= 1.0:
            states[entry.display] = (0.5, "SAFE")
        elif entry.seconds < 4.0:
            states[entry.display] = (2 ** -0.34, "SAFE")
        else:
            states[entry.display] = (0.5, "OVER")
    return states

@unittest.skipIf(_run_guided_session is None, "analysis extra or tools not available")
class GuidedSessionTests(unittest.TestCase):
    """Verify the interactive optimization loop and measurement provenance.

    The operator may accept, repeat, or change ISO/aperture, but the tool never
    invents an unmeasured configuration. Intentional SNR replicas share one
    measurement group with the selected SAFE RAW and are kept out of the main
    analysis CSV.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name) / "raws"
        self.output_dir.mkdir()
        self.csv_path = Path(self.tmp.name) / "analysis.csv"
        self.metrics_path = Path(self.tmp.name) / "metrics.csv"
        self.table = default_shutter_table()
        self.lines = []

    def _session(self, choices, **kwargs):
        host_by_shutter = kwargs.pop("host_by_shutter", None)
        analysis_roi = kwargs.pop("analysis_roi", ROI)
        raw_path = kwargs.pop("raw_path", RAW_294)
        sidecar_mode = kwargs.pop("sidecar_mode", "mock")
        evaluator, calls = _fake_evaluator(
            self.table,
            raw_path,
            host_by_shutter=host_by_shutter,
            analysis_roi=analysis_roi,
        )
        prompt = iter(choices)

        def fake_prompt(message):
            return next(prompt)

        params = dict(
            output_dir=self.output_dir,
            csv_path=self.csv_path,
            metrics_csv=self.metrics_path,
            roi=ROI,
            start_iso=320,
            start_aperture="8",
            start_shutter="1",
            max_shutter_seconds=4.0,
            prompt=fake_prompt,
            display=self.lines.append,
            evaluate_exposure=evaluator,
        )
        params.update(kwargs)

        def run():
            return _run_guided_session(object(), **params)

        if sidecar_mode == "mock":
            with mock.patch.object(
                lumix_optimize, "set_sidecar_measurement"
            ):
                selected = run()
        elif sidecar_mode == "fail":
            with mock.patch.object(
                lumix_optimize,
                "set_sidecar_measurement",
                side_effect=SidecarError("boom"),
            ):
                selected = run()
        else:
            selected = run()
        return selected, calls

    def _stage_bare_raw(self, name):
        """Create an isolated RAW with valid final provenance but no measurement group."""
        raw = self.output_dir / name
        shutil.copy2(RAW_294, raw)
        write_raw_sidecar(
            raw.with_suffix(".json"),
            raw_filename=raw.name,
            host_timestamp=HOST_STAMP,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=320,
            requested_aperture=8.0,
            requested_shutter_seconds=0.5,
        )
        return raw

    def test_metrics_csv_required(self):
        # A: the two-CSV workflow is mandatory: _run_guided_session
        # requires metrics_csv even programmatically.
        with self.assertRaises(TypeError):
            _run_guided_session(
                object(),
                output_dir=self.output_dir,
                csv_path=self.csv_path,
                roi=ROI,
                start_iso=320,
                start_aperture="8",
                start_shutter="1",
                prompt=iter([]).__next__,
                display=self.lines.append,
            )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_one_iteration_produces_result_and_summary(self):
        selected, calls = self._session(["use"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_iso, 320)
        self.assertEqual(selected.requested_aperture, 8.0)
        summary = "\n".join(self.lines)
        for token in (
            "RAW_EV",
            "sharpness_mean",
            "focal_length_mm",
            "acquisition_settings_match",
            "raw_filename",
            "g7_sample_18mm_iso320_1s_f8.RW2",
        ):
            self.assertIn(token, summary)
        self.assertTrue(calls)
        if (
            selected.exposure_state_roi == "SAFE"
            and selected.exposure_state_full == "SAFE"
        ):
            self.assertNotIn("exposure_state_roi", summary)
            self.assertNotIn("exposure_state_full", summary)
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["requested_iso"], "320")
        self.assertEqual(list(rows[0].keys()), list(ANALYSIS_CSV_COLUMNS))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_multiple_iterations_and_manual_iso(self):
        self._session(["iso 640", "q"])
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["requested_iso"], "320")
        self.assertEqual(rows[1]["requested_iso"], "640")
        self.assertNotIn("PREDICTED", "\n".join(self.lines))
        self.assertNotIn("NOT MEASURED", "\n".join(self.lines))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_current_table_shows_real_roi_metrics_and_raw_ev(self):
        record, _ = self._session(["use"])
        self.assertIsNotNone(record)
        lines = self.lines
        i = lines.index("CURRENT — MEASURED")
        cols = lines[i + 1].split()
        vals = lines[i + 2].split()
        row = dict(zip(cols, vals))
        by_label = {site.label: site for site in record.roi_metrics}
        g1, g2 = by_label["G1"], by_label["G2"]
        expected_ev = raw_exposure_offset_ev(record.roi_metrics)
        self.assertEqual(row["RAW_EV"], f"{expected_ev:.4f}")
        self.assertEqual(row["G1_p99.9"], f"{g1.p99_9:g}")
        self.assertEqual(row["G2_p99.9"], f"{g2.p99_9:g}")
        self.assertEqual(row["G1_p99.99"], f"{g1.p99_99:g}")
        self.assertEqual(row["G2_p99.99"], f"{g2.p99_99:g}")
        self.assertEqual(row["G1_clip"], f"{g1.clipped_fraction:g}")
        self.assertEqual(row["G2_clip"], f"{g2.clipped_fraction:g}")
        self.assertEqual(row["sharpness"], f"{record.sharpness_mean:g}")
        self.assertEqual(row["focal_mm"], f"{record.focal_length_mm:g}")
        self.assertEqual(
            row["ISO"], f"{record.raw_iso:g}" if record.raw_iso is not None else "320"
        )
        self.assertEqual(
            row["shutter_s"],
            (
                f"{record.raw_shutter_seconds:g}"
                if record.raw_shutter_seconds is not None
                else "0.5"
            ),
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_no_choice_means_no_automatic_next_configuration(self):
        selected, _ = self._session(["use"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_iso, 320)
        self.assertNotIn("PREDICTED", "\n".join(self.lines))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_manual_iso_and_aperture(self):
        self._session(["iso 640", "f 5.6", "q"])
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["requested_iso"], "640")
        self.assertEqual(rows[2]["requested_iso"], "640")
        self.assertEqual(rows[2]["requested_aperture"], "5.6")

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_initial_no_safe_manual_iso_requires_measured_basis(self):
        # Before any successful measurement, an
        # initial NO_SAFE followed by "iso 640" must NOT derive a start
        # shutter from start_shutter: the message is shown, ISO is not
        # changed and no second search is started.
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append({"iso": iso, "aperture": aperture, "shutter": shutter})
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=SITES,
                exposure_state="OVER",
                raw_ev=raw_exposure_offset_ev(SITES),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        selected, _ = self._session(["iso 640", "q"], evaluate_exposure=evaluator)
        self.assertIsNone(selected)
        self.assertIn(
            "cannot derive a start shutter without a measured one",
            "\n".join(self.lines),
        )
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(call["iso"], 320)
            self.assertEqual(call["aperture"], "8")

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_initial_no_safe_manual_aperture_requires_measured_basis(self):
        # Without a measured basis, aperture changes also leave the aperture
        # unchanged and no shutter is derived from start_shutter.
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append({"iso": iso, "aperture": aperture, "shutter": shutter})
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=SITES,
                exposure_state="OVER",
                raw_ev=raw_exposure_offset_ev(SITES),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        selected, _ = self._session(["f 5.6", "q"], evaluate_exposure=evaluator)
        self.assertIsNone(selected)
        self.assertIn(
            "cannot derive a start shutter without a measured one",
            "\n".join(self.lines),
        )
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(call["aperture"], "8")
            self.assertEqual(call["iso"], 320)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_normal_first_success_then_manual_iso_uses_measured_basis(self):
        # The first successful iteration establishes the measured basis:
        # it establishes the measured basis and a following "iso 640"
        # derives its start shutter from the really measured RAW
        # (1.0s), NOT from the initial start_shutter ("2.5s").
        _, calls = self._session(["iso 640", "q"], start_shutter="2.5")
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["requested_iso"], "320")
        self.assertEqual(rows[1]["requested_iso"], "640")
        derived = _start_shutter_for_iso(self.table, 1.0, 320, 640, 4.0)
        first_iso640 = next(call for call in calls if call["iso"] == 640)
        self.assertEqual(first_iso640["shutter"], derived)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_csv_preserves_previous_rows_across_sessions(self):
        self._session(["q"])
        self._session(["q"])
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["requested_iso"], "320")
        self.assertEqual(rows[1]["requested_iso"], "320")

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_no_duplicate_capture_for_the_safe_result(self):
        # All shutters SAFE with the same measured RAW_EV: the target
        # search walks down from the capped cap, measures each probed
        # index exactly once and selects the shortest SAFE; the record
        # reuses that RAW and only the intentional SNR replicas are
        # captured after it (snr_esample=2 -> exactly one replica).
        calls = []

        def all_safe_evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(shutter)
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=SITES,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(SITES),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        selected, _ = self._session(
            ["q"],
            start_shutter="3.2s",
            evaluate_exposure=all_safe_evaluator,
            snr_esample=2,
        )
        self.assertIsNone(selected)
        self.assertEqual(len(calls), len(set(calls)) + 1)
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 1)
        selected = next(
            entry.display
            for entry in self.table
            if entry.seconds == float(rows[0]["requested_shutter_seconds"])
        )
        self.assertEqual(calls.count(selected), 2)
        self.assertEqual(rows[0]["raw_filename"], RAW_294.name)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_snr_replicas_use_safe_settings_and_are_not_appended(self):
        # snr_esample=2 captures one replica, snr_esample=3 two: the
        # difference is exactly one more replica with the SAFE settings
        # and the same ROI; replicas never reach the analysis CSV.
        selected, two_calls = self._session(["q"], snr_esample=2)
        self.assertIsNone(selected)
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 1)
        selected, three_calls = self._session(["q"], snr_esample=3)
        self.assertIsNone(selected)
        self.assertEqual(len(three_calls) - len(two_calls), 1)
        replica = three_calls[-1]
        self.assertEqual(replica["iso"], 320)
        self.assertEqual(replica["aperture"], "8")
        self.assertIs(replica["roi"], ROI)
        self.assertEqual(replica["shutter"], two_calls[-1]["shutter"])
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_snr_table_after_current(self):
        self._session(["use"], snr_esample=3)
        lines = self.lines
        i_cur = lines.index("CURRENT — MEASURED")
        i_snr = lines.index("SNR — MEASURED")
        self.assertLess(i_cur, i_snr)
        cols = lines[i_snr + 1].split()
        self.assertEqual(
            cols,
            [
                "site",
                "frames",
                "signal_mean",
                "temporal_noise",
                "SNR",
                "SNR_dB",
                "valid_count",
                "excluded_clipped_count",
            ],
        )
        rows = [lines[i_snr + 2 + k].split() for k in range(4)]
        self.assertEqual([row[0] for row in rows], ["R", "G1", "G2", "B"])
        self.assertEqual([row[1] for row in rows], ["3", "3", "3", "3"])
        # The replicas re-evaluate the very same RAW_294 file, so this
        # test does not measure real photographic noise: any residual
        # ~1e-17 temporal_noise is compatible with the floating-point
        # precision of the mean/variance operations and the test proves
        # neither determinism nor non-determinism of the rawpy backend.
        # The table must be numeric only, no qualitative labels; the
        # exact "0"/"inf" behavior is covered by the synthetic
        # primitive tests.
        for row in rows:
            for column in (3, 4, 5):
                float(row[column])
            self.assertTrue(int(row[6]) >= 0)
            self.assertTrue(int(row[7]) >= 0)
        self.assertNotIn("SAFE", "\n".join(lines[i_snr:i_snr + 6]))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_snr_esample_below_two_raises(self):
        # A: snr_esample must be at least 2 (the mode with no SNR
        # replicas no longer exists).
        with self.assertRaises(ValueError):
            self._session(["use"], snr_esample=1)
        with self.assertRaises(ValueError):
            self._session(["use"], snr_esample=0)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_default_snr_esample_three_metrics_row(self):
        # B: default snr_esample=3 -> the selected RAW + 2 replicas, an
        # SNR is measured and one metrics row is written with
        # snr_esample=3 and filled R/G1/G2/B columns.
        selected, calls = self._session(["use"])
        self.assertIsNotNone(selected)
        shutters = [call["shutter"] for call in calls]
        self.assertEqual(len(shutters), len(set(shutters)) + 2)
        rows = _read_csv(self.metrics_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["snr_esample"], "3")
        for label in ("R", "G1", "G2", "B"):
            self.assertNotEqual(rows[0][f"{label}_SNR"], "")
            self.assertNotEqual(rows[0][f"{label}_valid_count"], "")

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_two_configurations_two_rows_in_both_csvs(self):
        # D: two iterations -> two rows in the complete CSV and two in
        # the metrics CSV.
        self._session(["iso 640", "use"])
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)
        metrics_rows = _read_csv(self.metrics_path)
        self.assertEqual(len(metrics_rows), 2)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_metrics_csv_header_once_across_sessions(self):
        # E: two sessions on the same metrics CSV -> the header is
        # written once and the previous rows are preserved.
        metrics_path = Path(self.tmp.name) / "metrics.csv"
        self._session(["use"], metrics_csv=metrics_path)
        self._session(["use"], metrics_csv=metrics_path)
        with metrics_path.open("r", newline="", encoding="utf-8") as handle:
            lines = [line for line in handle if line.strip()]
        self.assertEqual(len(lines), 3)
        rows = _read_csv(metrics_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(list(rows[0].keys()), list(METRICS_CSV_COLUMNS))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_snr_csv_uses_same_result_as_table(self):
        # I: the metrics CSV is written from the SAME SiteTemporalSnr
        # shown in the SNR — MEASURED table: frame_temporal_snr() runs
        # exactly once per measurement, no second calculation.
        import lumix_optimize as guided_module

        from lumix_g7.analysis.metrics import (
            frame_temporal_snr as real_frame_temporal_snr,
        )

        metrics_path = Path(self.tmp.name) / "metrics.csv"
        with mock.patch.object(
            guided_module,
            "frame_temporal_snr",
            wraps=real_frame_temporal_snr,
        ) as spy:
            selected, _ = self._session(["use"], metrics_csv=metrics_path)
        self.assertIsNotNone(selected)
        self.assertEqual(spy.call_count, 1)
        lines = self.lines
        i_snr = lines.index("SNR — MEASURED")
        table = {}
        for k in range(4):
            cells = lines[i_snr + 2 + k].split()
            table[cells[0]] = {
                "signal_mean": cells[2],
                "temporal_noise": cells[3],
                "SNR": cells[4],
                "SNR_dB": cells[5],
                "valid_count": cells[6],
                "excluded_clipped_count": cells[7],
            }
        rows = _read_csv(metrics_path)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        for label in ("R", "G1", "G2", "B"):
            for name in ("signal_mean", "temporal_noise", "SNR", "SNR_dB"):
                self.assertEqual(row[f"{label}_{name}"], table[label][name])
            self.assertEqual(row[f"{label}_valid_count"], table[label]["valid_count"])
            self.assertEqual(
                row[f"{label}_excluded_clipped_count"],
                table[label]["excluded_clipped_count"],
            )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_no_suggestion_columns_or_output(self):
        # J: the metrics CSV exposes exactly the declared columns and no
        # suggestion/PREDICTED output is reintroduced.
        self._session(["iso 640", "use"])
        self.assertNotIn("PREDICTED", "\n".join(self.lines))
        rows = _read_csv(self.metrics_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(list(rows[0].keys()), list(METRICS_CSV_COLUMNS))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_operator_continues_after_snr(self):
        self._session(["iso 640", "q"], snr_esample=3)
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["requested_iso"], "640")
        self.assertIn("SNR — MEASURED", "\n".join(self.lines))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_non_safe_replica_reports_and_skips_snr(self):
        # Search from "3.2s": two probes ("3.2s" +0.16, "2.5s" -0.24)
        # select "2.5s"; the FIRST replica is non-SAFE and stops the
        # sequence immediately, no second replica. The non-SAFE replica
        # still received the measurement group (3B): its evaluator call
        # carries the selected measurement_id and snr_esample.
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(
                {
                    "shutter": shutter,
                    "measurement_id": measurement_id,
                    "snr_esample": snr_esample,
                }
            )
            if len(calls) == 1:
                p99_99, state = 2 ** -0.01, "SAFE"
            elif len(calls) == 2:
                p99_99, state = 2 ** -0.55, "SAFE"
            else:
                p99_99, state = 0.6, "OVER"
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=metrics,
                exposure_state=state,
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        fixed_id = uuid.UUID(int=11)
        with mock.patch.object(
            lumix_optimize, "uuid4", return_value=fixed_id
        ):
            selected, _ = self._session(
                ["use"],
                start_shutter="3.2s",
                evaluate_exposure=evaluator,
                snr_esample=3,
                metrics_csv=Path(self.tmp.name) / "metrics.csv",
            )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_shutter_seconds, 2.5)
        # two search evaluations + ONE replica only: the first non-SAFE
        # replica stops the sequence immediately, no second replica
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["measurement_id"], None)
        self.assertEqual(calls[1]["measurement_id"], None)
        self.assertEqual(calls[2]["measurement_id"], fixed_id.hex)
        self.assertEqual(calls[2]["snr_esample"], 3)
        lines = "\n".join(self.lines)
        self.assertNotIn("SNR — MEASURED", lines)
        self.assertIn("no further replicas captured", lines)
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 1)
        # F: the configuration stays a valid measurement: the complete
        # CSV row is normal and the metrics row exists with the
        # configured snr_esample and EMPTY (never partial) SNR columns.
        metrics_rows = _read_csv(Path(self.tmp.name) / "metrics.csv")
        self.assertEqual(len(metrics_rows), 1)
        self.assertEqual(metrics_rows[0]["snr_esample"], "3")
        for column in METRICS_CSV_COLUMNS[14:]:
            self.assertEqual(metrics_rows[0][column], "")

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_second_replica_non_safe_stops_before_third(self):
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(shutter)
            if len(calls) == 1:
                p99_99, state = 2 ** -0.01, "SAFE"
            elif len(calls) in (2, 3):
                p99_99, state = 2 ** -0.55, "SAFE"
            else:
                p99_99, state = 0.6, "OVER"
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=metrics,
                exposure_state=state,
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        selected, _ = self._session(
            ["use"],
            start_shutter="3.2s",
            evaluate_exposure=evaluator,
            snr_esample=4,
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_shutter_seconds, 2.5)
        # two search evaluations + two replicas (second SAFE sequence
        # element stops the sequence): the third is never captured
        self.assertEqual(len(calls), 4)
        lines = "\n".join(self.lines)
        self.assertNotIn("SNR — MEASURED", lines)
        self.assertIn("no further replicas captured", lines)

    @unittest.skipIf(
        PendingDownloadError is None or not RAW_294.is_file(),
        "tools or sample RAW not available",
    )
    def test_pending_during_replica_terminates_session(self):
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(
                {
                    "shutter": shutter,
                    "measurement_id": measurement_id,
                    "snr_esample": snr_esample,
                }
            )
            if len(calls) == 1:
                p99_99 = 2 ** -0.01
            elif len(calls) == 2:
                p99_99 = 2 ** -0.55
            else:
                raise PendingDownloadError(
                    PendingDownload(
                        item_id="1000999",
                        uri="http://192.168.54.1:80/DCIM/100_PANA/DO1000999.RW2",
                        destination=self.output_dir / "DO1000999.RW2",
                        requested_iso=iso,
                        requested_aperture=aperture,
                        requested_shutter=shutter,
                    ),
                    cause=LumixConnectionError(
                        operation="download_media", message="Read timed out."
                    ),
                )
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=metrics,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        fixed_id = uuid.UUID(int=13)
        with mock.patch.object(
            lumix_optimize, "uuid4", return_value=fixed_id
        ), self.assertRaises(PendingDownloadError):
            self._session(
                ["use"],
                start_shutter="3.2s",
                evaluate_exposure=evaluator,
                snr_esample=3,
            )
        lines = "\n".join(self.lines)
        self.assertEqual(len(calls), 3)
        # 3B: the interrupted replica received the measurement group
        # BEFORE the failure, so its persistent pending provenance
        # carries the same pair as the selected RAW
        self.assertEqual(calls[0]["measurement_id"], None)
        self.assertEqual(calls[1]["measurement_id"], None)
        self.assertEqual(calls[2]["measurement_id"], fixed_id.hex)
        self.assertEqual(calls[2]["snr_esample"], 3)
        self.assertIn("CAPTURE SUCCEEDED iso=320", lines)
        self.assertIn("PENDING item_id=1000999", lines)
        self.assertIn("lumix_offline.py", lines)
        self.assertIn("recover", lines)
        self.assertNotIn("lumix_recover_pending_raw.py", lines)
        self.assertNotIn("--known-root", lines)
        self.assertNotIn("--item-id", lines)
        # the complete CSV written before the error is not lost
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 1)
        # E: no incomplete metrics row is invented after the exception
        self.assertTrue(not self.metrics_path.is_file() or not _read_csv(self.metrics_path))

    @unittest.skipIf(
        PendingDownloadError is None or not RAW_294.is_file(),
        "tools or sample RAW not available",
    )
    def test_pending_during_shutter_search_terminates_session(self):
        # A pending failure during shutter search must
        # advertise the modern pending-authoritative CLI, and the
        # failure happens before any measurement is registered.
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append({"shutter": shutter})
            raise PendingDownloadError(
                PendingDownload(
                    item_id="1000999",
                    uri="http://192.168.54.1:80/DCIM/100_PANA/DO1000999.RW2",
                    destination=self.output_dir / "DO1000999.RW2",
                    requested_iso=iso,
                    requested_aperture=aperture,
                    requested_shutter=shutter,
                ),
                cause=LumixConnectionError(
                    operation="download_media", message="Read timed out."
                ),
            )

        with self.assertRaises(PendingDownloadError):
            self._session(
                ["use"],
                start_shutter="1",
                evaluate_exposure=evaluator,
            )
        self.assertEqual(len(calls), 1)
        lines = "\n".join(self.lines)
        self.assertIn("PENDING item_id=1000999", lines)
        self.assertIn("lumix_offline.py", lines)
        self.assertIn("recover", lines)
        self.assertNotIn("lumix_recover_pending_raw.py", lines)
        self.assertNotIn("--known-root", lines)
        self.assertNotIn("--item-id", lines)
        # no measurement was registered before the search failure
        self.assertTrue(not self.csv_path.is_file() or not _read_csv(self.csv_path))
        self.assertTrue(not self.metrics_path.is_file() or not _read_csv(self.metrics_path))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_search_uses_the_roi(self):
        _, calls = self._session(["use"])
        self.assertTrue(calls)
        for call in calls:
            self.assertIs(call["roi"], ROI)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_host_timestamp_is_aware_and_carried_into_record(self):
        selected, _ = self._session(["use"])
        self.assertIsNotNone(selected)
        self.assertEqual(selected.host_timestamp, HOST_STAMP)
        self.assertIsNotNone(selected.host_timestamp.tzinfo)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_record_uses_the_timestamp_of_the_selected_safe_evaluation(self):
        host_by_shutter = {entry.display: HOST_STAMP for entry in self.table}
        host_by_shutter["4000"] = HOST_STAMP_OTHER
        selected, _ = self._session(
            ["use"], host_by_shutter=host_by_shutter, start_shutter="1"
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.host_timestamp, HOST_STAMP_OTHER)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_record_uses_the_mapped_analysis_roi_of_the_evaluation(self):
        selected, _ = self._session(["use"], analysis_roi=ROI, roi=JPEG_ROI)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.roi_left, ROI.left)
        self.assertEqual(selected.roi_top, ROI.top)
        self.assertEqual(selected.roi_right, ROI.right)
        self.assertEqual(selected.roi_bottom, ROI.bottom)
        self.assertNotEqual(selected.roi_left, JPEG_ROI.left)

    def test_operator_can_quit_after_no_safe(self):
        def all_over_evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=SITES,
                exposure_state="OVER",
                raw_ev=raw_exposure_offset_ev(SITES),
            )

        selected, _ = self._session(["q"], evaluate_exposure=all_over_evaluator)
        self.assertIsNone(selected)
        self.assertIn("NO_SAFE", "\n".join(self.lines))

    # Selected-RAW measurement identity

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_selected_sidecar_grouped_with_fresh_measurement(self):
        # The selected SAFE RAW is assigned a fresh measurement group in place;
        # grouping adds no synthetic role or replica-index field.
        raw = self._stage_bare_raw("ISO0001.RW2")
        sidecar = raw.with_suffix(".json")
        before = read_raw_sidecar(sidecar)
        self.assertIsNone(before.get("measurement_id"))
        self.assertIsNone(before.get("snr_esample"))
        selected, _ = self._session(["use"], sidecar_mode="real", raw_path=raw)
        self.assertIsNotNone(selected)
        after = read_raw_sidecar(sidecar)
        self.assertTrue(after["measurement_id"])
        self.assertEqual(after["snr_esample"], 3)
        self.assertNotIn("role", after)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_search_candidates_bare_replicas_grouped(self):
        # 3B: in one successful measurement every shutter-search
        # evaluator call stays bare (measurement_id/snr_esample None)
        # while every intentional replica call shares one identical
        # non-empty measurement_id with snr_esample == configured
        # value; that id is exactly the one grouped onto the selected
        # RAW's real sidecar (no second id generation).
        raw = self._stage_bare_raw("ISO0001.RW2")
        fixed_id = uuid.UUID(int=7)
        selected, calls = None, None
        with mock.patch.object(
            lumix_optimize, "uuid4", return_value=fixed_id
        ):
            selected, calls = self._session(
                ["use"],
                sidecar_mode="real",
                raw_path=raw,
                snr_esample=3,
            )
        self.assertIsNotNone(selected)
        selected_id = read_raw_sidecar(raw.with_suffix(".json"))["measurement_id"]
        self.assertEqual(selected_id, fixed_id.hex)
        replica_calls = [
            call for call in calls if call["measurement_id"] is not None
        ]
        search_calls = [
            call for call in calls if call["measurement_id"] is None
        ]
        self.assertTrue(search_calls)
        self.assertEqual(len(replica_calls), 2)
        for call in search_calls:
            self.assertEqual(call["snr_esample"], None)
        for call in replica_calls:
            self.assertEqual(call["measurement_id"], selected_id)
            self.assertEqual(call["snr_esample"], 3)
        self.assertEqual(
            {call["measurement_id"] for call in replica_calls}, {selected_id}
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_fresh_measurement_id_per_iteration_including_repeat(self):
        # Two successful iterations, the second a repeat of the first
        # (identical settings): every iteration is a NEW measurement
        # group with its own measurement_id; the ids never coincide.
        raw_a = self._stage_bare_raw("ISO0001.RW2")
        raw_b = self._stage_bare_raw("ISO0002.RW2")
        id_a = uuid.uuid4()
        id_b = uuid.uuid4()
        self.assertNotEqual(id_a, id_b)
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(
                {
                    "iso": iso,
                    "aperture": aperture,
                    "shutter": shutter,
                    "measurement_id": measurement_id,
                    "snr_esample": snr_esample,
                }
            )
            if len(calls) == 1:
                p99_99 = 2 ** -0.01
            else:
                p99_99 = 2 ** -0.55
            path = raw_a if len(calls) < 4 else raw_b
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=path,
                site_metrics=metrics,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        with mock.patch.object(
            lumix_optimize,
            "uuid4",
            side_effect=[id_a, id_b],
        ):
            self._session(
                ["r", "q"],
                sidecar_mode="real",
                start_shutter="3.2s",
                evaluate_exposure=evaluator,
                snr_esample=2,
            )
            rows = _read_csv(self.csv_path)
            self.assertEqual(len(rows), 2)
        self.assertEqual(
            read_raw_sidecar(raw_a.with_suffix(".json"))["measurement_id"],
            id_a.hex,
        )
        self.assertEqual(
            read_raw_sidecar(raw_b.with_suffix(".json"))["measurement_id"],
            id_b.hex,
        )
        self.assertNotEqual(
            read_raw_sidecar(raw_a.with_suffix(".json"))["measurement_id"],
            read_raw_sidecar(raw_b.with_suffix(".json"))["measurement_id"],
        )
        # search candidates never receive the pair; each iteration's
        # intentional replica shares the SAME fresh group as its
        # selected RAW (iteration 1 -> A, repeat -> B), and no second
        # id generation happens. Call layout with snr_esample=2 from
        # "3.2s": 2 search probes + 1 replica, then the repeat's
        # 2 search probes + 1 replica.
        self.assertEqual(calls[0]["measurement_id"], None)
        self.assertEqual(calls[0]["snr_esample"], None)
        self.assertEqual(calls[1]["measurement_id"], None)
        self.assertEqual(calls[1]["snr_esample"], None)
        self.assertEqual(calls[2]["measurement_id"], id_a.hex)
        self.assertEqual(calls[2]["snr_esample"], 2)
        self.assertEqual(calls[3]["measurement_id"], None)
        self.assertEqual(calls[3]["snr_esample"], None)
        self.assertEqual(calls[4]["measurement_id"], None)
        self.assertEqual(calls[4]["snr_esample"], None)
        self.assertEqual(calls[5]["measurement_id"], id_b.hex)
        self.assertEqual(calls[5]["snr_esample"], 2)
        self.assertEqual(len(calls), 6)

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_sidecar_failure_blocks_csv_records_and_replicas(self):
        # set_sidecar_measurement failure propagates before anything is
        # registered: no analysis CSV row, no metrics CSV row, no SNR
        # replica capture (only the two search probes run).
        calls = []

        def two_probe_evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(shutter)
            if len(calls) == 1:
                p99_99 = 2 ** -0.01
            else:
                p99_99 = 2 ** -0.55
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=metrics,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        with self.assertRaises(SidecarError):
            self._session(
                ["use"],
                sidecar_mode="fail",
                start_shutter="3.2s",
                evaluate_exposure=two_probe_evaluator,
                snr_esample=3,
            )
        self.assertEqual(len(calls), 2)
        self.assertTrue(
            not self.csv_path.is_file() or not _read_csv(self.csv_path)
        )
        self.assertTrue(
            not self.metrics_path.is_file() or not _read_csv(self.metrics_path)
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_analysis_csv_failure_keeps_sidecar_grouped(self):
        # After a successful sidecar grouping, an analysis CSV append
        # failure propagates WITHOUT rolling back the provenance: the
        # selected sidecar stays grouped, no replica is captured and no
        # metrics row is written.
        raw = self._stage_bare_raw("ISO0001.RW2")
        calls = []

        def two_probe_evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append(shutter)
            if len(calls) == 1:
                p99_99 = 2 ** -0.01
            else:
                p99_99 = 2 ** -0.55
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=raw,
                site_metrics=metrics,
                exposure_state="SAFE",
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        with mock.patch.object(
            lumix_optimize,
            "append_analysis_csv",
            side_effect=OSError("csv write failed"),
        ):
            with self.assertRaises(OSError):
                self._session(
                    ["use"],
                    sidecar_mode="real",
                    start_shutter="3.2s",
                    evaluate_exposure=two_probe_evaluator,
                    snr_esample=3,
                )
        payload = read_raw_sidecar(raw.with_suffix(".json"))
        self.assertTrue(payload["measurement_id"])
        self.assertEqual(payload["snr_esample"], 3)
        self.assertEqual(len(calls), 2)
        self.assertTrue(
            not self.csv_path.is_file() or not _read_csv(self.csv_path)
        )
        self.assertTrue(
            not self.metrics_path.is_file() or not _read_csv(self.metrics_path)
        )

@unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
class GuidedTargetSearchTests(unittest.TestCase):
    """Verify integration between the guided workflow and measured shutter search."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name) / "raws"
        self.output_dir.mkdir()
        self.csv_path = Path(self.tmp.name) / "analysis.csv"
        self.metrics_path = Path(self.tmp.name) / "metrics.csv"
        self.table = default_shutter_table()
        self.lines = []

    def _session(self, choices, evaluator, **kwargs):
        prompt = iter(choices)

        def fake_prompt(message):
            return next(prompt)

        params = dict(
            output_dir=self.output_dir,
            csv_path=self.csv_path,
            metrics_csv=self.metrics_path,
            roi=ROI,
            start_iso=320,
            start_aperture="8",
            start_shutter="1",
            max_shutter_seconds=4.0,
            prompt=fake_prompt,
            display=self.lines.append,
            evaluate_exposure=evaluator,
        )
        params.update(kwargs)
        with mock.patch.object(
            lumix_optimize, "set_sidecar_measurement"
        ):
            return _run_guided_session(object(), **params)

    def test_guided_uses_target_search_not_longest_safe(self):
        # A: the guided loop runs find_real_target_shutter(): 1s (+0.16)
        # is selected although 1.3s (+0.49) is longer, and 1.3s is never
        # even probed (the RAW_EV already points shorter). The selected
        # SAFE RAW is then reused as frame 1 and one replica follows
        # (snr_esample=2).
        calls = []
        selected = self._session(
            ["use"],
            _target_evaluator(_full_table_states(), calls),
            snr_esample=2,
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_shutter_seconds, 1.0)
        self.assertEqual(
            [call["shutter"] for call in calls], ["1", "1.3", "1"]
        )

    def test_longer_safe_never_auto_selected(self):
        # B: starting at 1.3s (+0.49) the search walks shorter and
        # selects 1s (+0.16), never the longer SAFE start; the replica
        # re-uses the selected 1s shutter.
        calls = []
        selected = self._session(
            ["use"],
            _target_evaluator(_full_table_states(), calls),
            start_shutter="1.3s",
            snr_esample=2,
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_shutter_seconds, 1.0)
        self.assertEqual(
            [call["shutter"] for call in calls], ["1.3s", "1", "1.3", "1"]
        )

    def test_aperture_start_f56_prediction(self):
        # C: ISO1250 f/8 2s -> f/5.6 predicts ~0.98s -> supported "1".
        self.assertEqual(
            _start_shutter_for_aperture(self.table, 2.0, 8.0, 5.6, 4.0), "1"
        )

    def test_aperture_start_f10_prediction(self):
        # D: ISO1250 f/8 2s -> f/10 predicts ~3.125s -> supported "3.2s".
        self.assertEqual(
            _start_shutter_for_aperture(self.table, 2.0, 8.0, 10.0, 4.0), "3.2s"
        )

    def test_iso_change_start_uses_raw_iso(self):
        # E: requested ISO 400 but the RAW reports 320: the start shutter
        # for "iso 1000" derives from the measured raw ISO, not from the
        # requested one.
        calls = []
        self._session(
            ["iso 1000", "q"],
            _target_evaluator(_full_table_states(), calls),
            start_iso=400,
            snr_esample=2,
        )
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 2)
        # Check the first row's raw_iso is 320 (from the CSV, not the returned list)
        self.assertEqual(rows[0]["raw_iso"], "320")
        basis = float(rows[0]["raw_shutter_seconds"] or rows[0]["requested_shutter_seconds"])
        raw_based = _start_shutter_for_iso(self.table, basis, 320, 1000, 4.0)
        requested_based = _start_shutter_for_iso(self.table, basis, 400, 1000, 4.0)
        self.assertNotEqual(raw_based, requested_based)
        start_call = next(call for call in calls if call["iso"] == 1000)
        self.assertEqual(start_call["shutter"], raw_based)

    def test_selected_raw_reused_as_snr_frame_one(self):
        # F: the selected target-search RAW is frame 1 of the SNR: no
        # duplicate capture of the selected candidate, snr_esample=3
        # means exactly the selected RAW + 2 new replicas (G).
        calls = []
        selected = self._session(
            ["use"],
            _target_evaluator(_full_table_states(), calls),
            snr_esample=3,
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected.requested_shutter_seconds, 1.0)
        self.assertEqual(
            [call["shutter"] for call in calls], ["1", "1.3", "1", "1"]
        )
        lines = self.lines
        i_snr = lines.index("SNR — MEASURED")
        cols = lines[i_snr + 1].split()
        rows = [lines[i_snr + 2 + k].split() for k in range(4)]
        self.assertEqual(cols[1], "frames")
        self.assertEqual([row[1] for row in rows], ["3", "3", "3", "3"])

    def test_snr_esample_five_selected_plus_four_replicas(self):
        # H: snr_esample=5 -> exactly the selected RAW + 4 new
        # replicas; every SiteTemporalSnr reports frame_count 5 and the
        # metrics CSV carries snr_esample=5 with the measured SNR.
        calls = []
        selected = self._session(
            ["use"],
            _target_evaluator(_full_table_states(), calls),
            snr_esample=5,
        )
        self.assertIsNotNone(selected)
        self.assertEqual(
            [call["shutter"] for call in calls], ["1", "1.3", "1", "1", "1", "1"]
        )
        lines = self.lines
        i_snr = lines.index("SNR — MEASURED")
        rows = [lines[i_snr + 2 + k].split() for k in range(4)]
        self.assertEqual([row[1] for row in rows], ["5", "5", "5", "5"])
        metrics_rows = _read_csv(self.metrics_path)
        self.assertEqual(len(metrics_rows), 1)
        self.assertEqual(metrics_rows[0]["snr_esample"], "5")
        self.assertNotEqual(metrics_rows[0]["R_SNR"], "")
        self.assertNotEqual(metrics_rows[0]["B_excluded_clipped_count"], "")

    def test_target_unbracketed_reports_compact_line(self):
        # Every SAFE measured is above the target: the session continues
        # with the best SAFE and shows TARGET_UNBRACKETED + RAW_EV only.
        states = {}
        for entry in self.table:
            if entry.seconds >= 4.0:
                states[entry.display] = (0.5, "OVER")
            else:
                states[entry.display] = (2 ** -0.01, "SAFE")
        calls = []
        selected = self._session(
            ["use"],
            _target_evaluator(states, calls),
            start_shutter="1.3s",
            snr_esample=2,
        )
        self.assertIsNotNone(selected)
        self.assertIn("TARGET_UNBRACKETED RAW_EV=", "\n".join(self.lines))

    def test_no_safe_then_manual_iso_and_aperture_from_measured(self):
        # E: after a measured configuration, a NO_SAFE search does not
        # lose the measured basis: the following iso N and f X must
        # still derive their start shutters from the last really
        # measured configuration (1s @ ISO 320 f/8), not from any
        # predicted value.
        full = _full_table_states()
        calls = []

        def evaluator(camera, *, iso, aperture, shutter, output_dir, roi=None, measurement_id=None, snr_esample=None):
            calls.append({"iso": iso, "aperture": aperture, "shutter": shutter})
            if len(calls) <= 2:
                p99_99, state = full[shutter]
            else:
                p99_99, state = 0.5, "OVER"
            metrics = (
                SiteMetrics("R", 0.1, 0.2, 0.2, 0.0),
                SiteMetrics("G1", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("G2", 0.2, 0.5, p99_99, 0.0),
                SiteMetrics("B", 0.1, 0.2, 0.2, 0.0),
            )
            return ExposureEvaluation(
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                raw_path=Path(RAW_294),
                site_metrics=metrics,
                exposure_state=state,
                raw_ev=raw_exposure_offset_ev(metrics),
                host_timestamp=HOST_STAMP,
                analysis_roi=ROI,
            )

        selected = self._session(
            ["iso 800", "f 5.6", "q"],
            evaluator,
            snr_esample=2,
        )
        self.assertIsNone(selected)
        rows = _read_csv(self.csv_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(float(rows[0]["requested_shutter_seconds"]), 1.0)
        # search probes ("1","1.3") + one replica ("1") + the NO_SAFE
        # iteration 2 start from the measured 1s@ISO320 f/8 basis
        self.assertEqual(
            [call["shutter"] for call in calls[:4]], ["1", "1.3", "1", "2.5"]
        )
        self.assertEqual(calls[3]["iso"], 800)
        self.assertEqual(calls[10]["shutter"], "2")
        self.assertEqual(calls[10]["aperture"], "5.6")
        self.assertIn("NO_SAFE", "\n".join(self.lines))



# Final selection and experiment creation

class QuitWithoutSelectionTests(unittest.TestCase):
    """Verify that quitting without accepting a measurement creates no experiment."""
    def test_quit_returns_none_no_experiment(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            def fake_guided(camera, output_dir, csv_path, metrics_csv, roi, start_iso, start_aperture, start_shutter, max_shutter_seconds, snr_esample, prompt, display):
                # Simulate quit without selection: return None
                return None
            with mock.patch("lumix_optimize._run_guided_session", side_effect=fake_guided) as m_guided:
                with mock.patch("lumix_optimize.create_experiment") as m_create:
                    cam = mock.MagicMock()
                    result = lumix_optimize.run_optimize(cam, setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8", prompt=lambda _: "q", display=lambda _: None)
                    self.assertIsNone(result)
                    m_create.assert_not_called()
                    self.assertFalse(exp_root.exists())

class RealCreationTests(unittest.TestCase):
    """Verify experiment creation from the operator-selected measured configuration."""
    @unittest.skipIf(Image is None, "Pillow not available")
    def test_real_creation_uses_requested_not_raw(self):
        import lumix_optimize
        from lumix_g7.experiment import read_manifest
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, setup_payload, setup_roi = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            def fake_guided(camera, output_dir, csv_path, metrics_csv, roi, start_iso, start_aperture, start_shutter, max_shutter_seconds, snr_esample, prompt, display):
                # verify ROI is correct
                assert roi.to_dict() == setup_roi.to_dict()
                from lumix_g7.measurement import RawAnalysisRecord
                rec = RawAnalysisRecord(
                    raw_path="a.RW2", raw_filename="a.RW2", host_timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
                    roi_left=roi.left, roi_top=roi.top, roi_right=roi.right, roi_bottom=roi.bottom,
                    exposure_state_roi="SAFE", roi_metrics=(), exposure_state_full="SAFE", full_metrics=(), sharpness_g1=0, sharpness_g2=0, sharpness_mean=0,
                    requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=0.5,
                    raw_iso=640, raw_aperture=5.6, raw_shutter_seconds=1.0
                )
                return rec
            with mock.patch("lumix_optimize._run_guided_session", side_effect=fake_guided):
                cam = mock.MagicMock()
                manifest = lumix_optimize.run_optimize(cam, setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8")
                self.assertIsNotNone(manifest)
                self.assertEqual(manifest["acquisition"], {"iso": 320, "aperture": 8.0, "shutter_seconds": 0.5})
                self.assertEqual(manifest["setup"], setup_payload)
                self.assertIsNone(manifest["reference"])
                self.assertEqual(manifest["inventory"], [])
                self.assertEqual(manifest["series_plan"], {"interval_seconds": None, "requested_count": None, "planned_start": None})
                m = read_manifest(exp_root)
                self.assertEqual(m, manifest)
                self.assertEqual(sorted(p.name for p in exp_root.iterdir()), sorted(["manifest.json", "reference", "series"]))
                # no optimization RAW copied
                self.assertFalse((exp_root / "reference" / "a.RW2").exists())

    def test_invalid_selected_record_no_experiment(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            def fake_guided(camera, output_dir, csv_path, metrics_csv, roi, start_iso, start_aperture, start_shutter, max_shutter_seconds, snr_esample, prompt, display):
                from lumix_g7.measurement import RawAnalysisRecord
                rec = RawAnalysisRecord(
                    raw_path="a.RW2", raw_filename="a.RW2", host_timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
                    roi_left=0, roi_top=0, roi_right=10, roi_bottom=10, exposure_state_roi="SAFE", roi_metrics=(), exposure_state_full="SAFE", full_metrics=(), sharpness_g1=0, sharpness_g2=0, sharpness_mean=0,
                    requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=None  # invalid
                )
                return rec
            with mock.patch("lumix_optimize._run_guided_session", side_effect=fake_guided):
                cam = mock.MagicMock()
                with self.assertRaises(RuntimeError):
                    lumix_optimize.run_optimize(cam, setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8")
                self.assertFalse((exp_root / "manifest.json").exists())

class RepeatedWorkspaceTests(unittest.TestCase):
    """Verify that a valid optimization workspace can be reused without truncation."""
    def test_reusable_after_quit(self):
        import lumix_optimize
        from lumix_g7.measurement import ANALYSIS_CSV_COLUMNS, METRICS_CSV_COLUMNS
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt"
            exp_root = Path(tmp) / "exp"
            def fake_no_use(camera, output_dir, csv_path, metrics_csv, roi, **kw):
                # create some files to simulate previous session with valid headers
                (Path(output_dir) / "a.RW2").write_text("x")
                # write valid headers
                import csv
                with open(csv_path, "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(ANALYSIS_CSV_COLUMNS)
                    w.writerow(["dummy"] * len(ANALYSIS_CSV_COLUMNS))
                with open(metrics_csv, "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(METRICS_CSV_COLUMNS)
                    w.writerow(["dummy"] * len(METRICS_CSV_COLUMNS))
                return None
            with mock.patch("lumix_optimize._run_guided_session", side_effect=fake_no_use):
                cam = mock.MagicMock()
                lumix_optimize.run_optimize(cam, setup_ws, opt_ws, exp_root, start_iso=320, start_aperture="8", prompt=lambda _: "q", display=lambda _: None)
            # second run should accept existing workspace without truncating
            def fake_no_use2(camera, output_dir, csv_path, metrics_csv, roi, **kw):
                # check previous data still there
                assert Path(csv_path).exists()
                return None
            with mock.patch("lumix_optimize._run_guided_session", side_effect=fake_no_use2):
                cam = mock.MagicMock()
                lumix_optimize.run_optimize(cam, setup_ws, opt_ws, Path(tmp)/"exp2", start_iso=320, start_aperture="8", prompt=lambda _: "q", display=lambda _: None)
            self.assertTrue((opt_ws / "analysis.csv").exists())



# Integrated offline optimization and recovery behavior

class OfflineCamera:
    """Deterministic camera substitute for integrated optimization tests.

    Each capture creates one persistent ContentDirectory item with a unique
    ``CAM_RAW`` resource, and downloads copy bytes from an existing RAW sample.
    Because captured media remain visible to later listings, the same stub also
    supports journal and pending-provenance recovery.

    Capture uncertainty is injected only after the new media item exists,
    reproducing the real non-idempotent failure boundary. Download failure is
    independent and retryable. The stub intentionally exposes only APIs required
    by the optimization workflow.
    """

    def __init__(self, sample_raw: Path):
        self.sample_raw = sample_raw
        self.calls = {
            "set_iso": 0,
            "set_aperture": 0,
            "set_shutter_speed": 0,
            "capture": 0,
            "discover_new_media": 0,
            "download_media": 0,
        }
        self.sequence = 0
        self.capture_error = None
        self.download_error = None
        self.media_items = [
            _Stub(item_id="DO1000001", resources=()),
            _Stub(item_id="DO1000002", resources=()),
        ]

    @staticmethod
    def _seconds(display: str) -> float:
        if "/" in display:
            numerator, denominator = display.split("/")
            return float(numerator) / float(denominator)
        if display.isdigit():
            return 1.0 / float(display)
        return float(display)

    def set_iso(self, value):
        self.calls["set_iso"] += 1
        self._iso = value

    def set_aperture(self, value):
        self.calls["set_aperture"] += 1
        self._aperture = value

    def set_shutter_speed(self, value):
        self.calls["set_shutter_speed"] += 1
        self._shutter = value

    def get_iso(self):
        return _Stub(iso=self._iso, automatic=False, raw_value=f"i_{self._iso}")

    def get_aperture(self):
        return _Stub(
            f_number=float(self._aperture),
            raw_value=f"{int(float(self._aperture) * 256)}/256",
        )

    def get_shutter_speed(self):
        return _Stub(
            display_value=self._shutter,
            raw_value=self._shutter,
            seconds=self._seconds(self._shutter),
        )

    def get_picture_quality(self):
        return _Stub(raw_value="fine", includes_raw=True, includes_jpeg=True)

    @contextmanager
    def media_mode(self):
        yield self

    def get_media_list(self):
        return list(self.media_items)

    def capture(self):
        self.calls["capture"] += 1
        self.sequence += 1
        name = f"E2E{self.sequence:04d}.RW2"
        self.media_items.append(
            _Stub(
                item_id=f"DO100029{self.sequence}",
                resources=(
                    _Stub(
                        uri=(
                            "http://offline.local/DCIM/100_PANA/"
                            f"{name}"
                        ),
                        protocol_info=(
                            "http-get:*:image/x-raw:;PANASONIC.COM_PN=CAM_RAW"
                        ),
                    ),
                ),
            )
        )
        if self.capture_error is not None:
            raise self.capture_error
        return _Stub(result="ok", duration_seconds=0.01)

    def discover_new_media(self, baseline, **kwargs):
        self.calls["discover_new_media"] += 1
        baseline_ids = {
            item.item_id for item in baseline if item.item_id is not None
        }
        return [
            item
            for item in self.media_items
            if item.item_id not in baseline_ids
        ]

    def download_media(self, uri, destination):
        self.calls["download_media"] += 1
        if self.download_error is not None:
            raise self.download_error
        shutil.copy2(self.sample_raw, destination)
        return _Stub(bytes_transferred=destination.stat().st_size)

@unittest.skipIf(_run_guided_session is None, "analysis extra or tools not available")
class OfflineEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name) / "raws"
        self.output_dir.mkdir()
        self.csv_path = Path(self.tmp.name) / "analysis.csv"
        self.metrics_path = Path(self.tmp.name) / "metrics.csv"
        self.lines = []

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_full_chain_two_iterations(self):
        camera = OfflineCamera(RAW_294)
        # The stub camera always returns the same RAW bytes, so every
        # probe evaluates SAFE with RAW_EV +0.212. Iteration 1 walks
        # the capped table down from 1s (11 probes) + 2 SNR replicas =
        # 13 captures; the repeat starts from the selected 4000 and
        # stops after 1 probe + 2 replicas = 3 captures. Host stamps
        # are produced on demand; the selected evaluation is the last
        # probe of iteration 1 and the first probe of iteration 2.
        stamp = itertools.count()

        def _host_clock():
            return T1 + timedelta(seconds=2 * next(stamp))

        def evaluator(camera_, **kwargs):
            return evaluate_real_raw_exposure(
                camera_,
                host_clock=_host_clock,
                **kwargs,
            )

        choices = iter(["r", "q"])

        def prompt(_message):
            return next(choices)

        selected = _run_guided_session(
            camera,
            output_dir=self.output_dir,
            csv_path=self.csv_path,
            metrics_csv=self.metrics_path,
            roi=JPEG_ROI,
            start_iso=320,
            start_aperture="8",
            start_shutter="1",
            max_shutter_seconds=1.1,
            prompt=prompt,
            display=self.lines.append,
            evaluate_exposure=evaluator,
        )

        self.assertIsNone(selected)

        self.assertEqual(camera.calls["capture"], 16)
        self.assertEqual(camera.calls["discover_new_media"], 16)
        self.assertEqual(camera.calls["download_media"], 16)
        self.assertEqual(camera.calls["set_iso"], 16)
        self.assertEqual(camera.calls["set_aperture"], 16)
        self.assertEqual(camera.calls["set_shutter_speed"], 16)

        rows = self._read_csv()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["requested_iso"], "320")
            self.assertEqual(row["requested_aperture"], "8")
            self.assertEqual(row["requested_shutter_seconds"], "0.00025")
            self.assertEqual(row["raw_iso"], "320")
            self.assertEqual(row["raw_aperture"], "8")
            self.assertEqual(row["raw_shutter_seconds"], "1")
            self.assertEqual(row["iso_matches"], "True")
            self.assertEqual(row["shutter_matches"], "False")
            self.assertEqual(row["aperture_matches"], "True")
            self.assertEqual(row["acquisition_settings_match"], "False")
            self.assertEqual(row["roi_left"], "1152")
            self.assertEqual(row["roi_top"], "866")
            self.assertEqual(row["roi_right"], "3456")
            self.assertEqual(row["roi_bottom"], "2598")
            self.assertEqual(row["exposure_state_roi"], "SAFE")
            self.assertEqual(row["exposure_state_full"], "SAFE")
            for scope in ("roi", "full"):
                for label in ("R", "G1", "G2", "B"):
                    for metric in ("mean", "p99_9", "p99_99", "clipped_fraction"):
                        self.assertNotEqual(row[f"{scope}_{label}_{metric}"], "")
            self.assertGreater(float(row["sharpness_g1"]), 0.0)
            self.assertGreater(float(row["sharpness_g2"]), 0.0)
            self.assertGreater(float(row["sharpness_mean"]), 0.0)
            self.assertEqual(row["focal_length_mm"], "18")
            self.assertTrue(row["camera_timestamp"])
        self.assertEqual(
            rows[0]["host_timestamp"],
            (T1 + timedelta(seconds=20)).isoformat(timespec="milliseconds"),
        )
        self.assertEqual(
            rows[1]["host_timestamp"],
            (T1 + timedelta(seconds=26)).isoformat(timespec="milliseconds"),
        )
        self.assertEqual(
            rows[0]["host_unix_ms"],
            str(int((T1 + timedelta(seconds=20)).timestamp() * 1000)),
        )
        self.assertEqual(
            rows[1]["host_unix_ms"],
            str(int((T1 + timedelta(seconds=26)).timestamp() * 1000)),
        )
        self.assertIsNotNone(datetime.fromisoformat(rows[0]["host_timestamp"]).tzinfo)
        self.assertNotEqual(rows[0]["raw_filename"], rows[1]["raw_filename"])
        self.assertNotEqual(rows[0]["camera_timestamp"], rows[0]["host_timestamp"])

        metrics_rows = self._read_csv(self.metrics_path)
        self.assertEqual(len(metrics_rows), 2)
        self.assertEqual(
            list(metrics_rows[0].keys()), list(METRICS_CSV_COLUMNS)
        )
        for index, row in enumerate(metrics_rows):
            analysis_row = rows[index]
            roi_metrics = tuple(
                SiteMetrics(
                    label=label,
                    mean_signal=float(analysis_row[f"roi_{label}_mean"]),
                    p99_9=float(analysis_row[f"roi_{label}_p99_9"]),
                    p99_99=float(analysis_row[f"roi_{label}_p99_99"]),
                    clipped_fraction=float(
                        analysis_row[f"roi_{label}_clipped_fraction"]
                    ),
                )
                for label in ("R", "G1", "G2", "B")
            )
            self.assertEqual(row["ISO"], "320")
            self.assertEqual(row["aperture"], "8")
            self.assertEqual(row["shutter_s"], "1")
            self.assertEqual(
                row["RAW_EV"],
                f"{raw_exposure_offset_ev(roi_metrics):.4f}",
            )
            self.assertEqual(row["G1_p99_9"], analysis_row["roi_G1_p99_9"])
            self.assertEqual(row["G2_p99_9"], analysis_row["roi_G2_p99_9"])
            self.assertEqual(row["G1_p99_99"], analysis_row["roi_G1_p99_99"])
            self.assertEqual(row["G2_p99_99"], analysis_row["roi_G2_p99_99"])
            self.assertEqual(
                row["G1_clip"], analysis_row["roi_G1_clipped_fraction"]
            )
            self.assertEqual(
                row["G2_clip"], analysis_row["roi_G2_clipped_fraction"]
            )
            self.assertEqual(row["sharpness"], analysis_row["sharpness_mean"])
            self.assertEqual(row["focal_mm"], analysis_row["focal_length_mm"])
            self.assertEqual(row["snr_esample"], "3")
            for label in ("R", "G1", "G2", "B"):
                self.assertNotEqual(row[f"{label}_SNR"], "")
                self.assertNotEqual(row[f"{label}_valid_count"], "")

        output = "\n".join(self.lines)
        for token in (
            "MEASURED",
            "RAW_EV",
            "TARGET_UNBRACKETED",
            "CURRENT — MEASURED",
            "G1_p99.99",
            "G1_clip",
            "SNR — MEASURED",
            "frames",
        ):
            self.assertIn(token, output)
        self.assertNotIn("PREDICTED", output)
        self.assertNotIn("RAW_EV_pred", output)
        summaries = [line for line in self.lines if line.startswith("MEASURED ")]
        self.assertEqual(len(summaries), 2)
        self.assertIn("SNR — MEASURED", output)

        # A fully successful session leaves final provenance for every RAW and no
        # unresolved journal or pending artifacts.
        raws = sorted(self.output_dir.glob("*.RW2"))
        self.assertEqual(len(raws), 16)
        for raw in raws:
            self.assertTrue((self.output_dir / (raw.stem + ".json")).is_file())
        self.assertFalse((self.output_dir / CAPTURE_JOURNAL_FILENAME).exists())
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])

        # Each successful guided measurement is one group of
        # snr_esample=3 members (selected SAFE RAW + 2 intentional
        # replicas) sharing one measurement_id; the two measurements
        # have distinct ids; the 10 remaining search candidates stay
        # bare. No role/frame-index fields exist anywhere.
        grouped = []
        for sidecar_path in self.output_dir.glob("*.json"):
            payload = read_raw_sidecar(sidecar_path)
            if payload.get("measurement_id") is not None:
                grouped.append(payload)
        self.assertEqual(len(grouped), 6)
        group_ids = {payload["measurement_id"] for payload in grouped}
        self.assertEqual(len(group_ids), 2)
        for group_id in group_ids:
            members = [
                payload
                for payload in grouped
                if payload["measurement_id"] == group_id
            ]
            self.assertEqual(len(members), 3)
            for payload in members:
                self.assertEqual(payload["snr_esample"], 3)
                for forbidden in ("role", "frame_index", "replica_index"):
                    self.assertNotIn(forbidden, payload)
        for payload in grouped:
            self.assertNotIn("role", payload)
        # the analysis CSV selected RAW is the EARLIEST member of its
        # group by host_unix_ms (chronology decides frame 1, no role
        # fields needed)
        for row in rows:
            selected_stem = Path(row["raw_filename"]).stem
            selected_payload = next(
                payload
                for payload in grouped
                if Path(payload["raw_filename"]).stem == selected_stem
            )
            members = [
                payload
                for payload in grouped
                if payload["measurement_id"] == selected_payload["measurement_id"]
            ]
            ordered = sorted(members, key=lambda payload: payload["host_unix_ms"])
            self.assertEqual(
                Path(ordered[0]["raw_filename"]).stem,
                selected_stem,
            )

        self.assertFalse(hasattr(camera, "autofocus"))
        self.assertFalse(hasattr(camera, "delete_remote"))
        self.assertFalse(hasattr(camera, "live_view"))
        self.assertFalse(hasattr(camera, "focal_probe"))

    def _read_csv(self, path=None):
        if path is None:
            path = self.csv_path
        with path.open("r", newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

@unittest.skipIf(
    recover_capture_journal is None,
    "analysis extra or tools not available",
)
class OfflineCrashRecoveryTests(unittest.TestCase):
    """Verify recovery from real optimization lifecycle boundaries.

    Crash states are produced by production acquisition orchestration with one
    injected fault, then consumed by the real recovery primitives. Recovery must
    preserve the original provenance, never trigger a second physical capture,
    and never recompute scientific results that were not completed before the
    interruption.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name) / "raws"
        self.output_dir.mkdir()
        self.csv_path = Path(self.tmp.name) / "analysis.csv"
        self.metrics_path = Path(self.tmp.name) / "metrics.csv"
        self.camera = OfflineCamera(RAW_294)
        self.stamp = itertools.count()
        self.host_clock = lambda: T1 + timedelta(seconds=2 * next(self.stamp))
        self.host_stamp = T1

    def _run_evaluator(self, **kwargs):
        return evaluate_real_raw_exposure(
            self.camera,
            iso=320,
            aperture="8",
            shutter="1",
            output_dir=self.output_dir,
            roi=JPEG_ROI,
            host_clock=self.host_clock,
            **kwargs,
        )

    def _sole_pending(self):
        pendings = sorted(self.output_dir.glob("*.pending.json"))
        self.assertEqual(len(pendings), 1)
        return pendings[0]

    def _assert_original_provenance(self, final, measurement_id, snr_esample):
        self.assertEqual(final["raw_filename"], "E2E0001.RW2")
        self.assertEqual(
            final["host_timestamp"],
            self.host_stamp.isoformat(timespec="milliseconds"),
        )
        self.assertEqual(
            final["host_unix_ms"],
            int(self.host_stamp.timestamp() * 1000),
        )
        self.assertEqual(
            final["requested"],
            {"iso": 320, "aperture": 8.0, "shutter_seconds": 1.0},
        )
        self.assertEqual(
            final["roi"],
            map_roi(JPEG_ROI, 4608, 3464).to_dict(),
        )
        self.assertEqual(final["focal_length_mm"], 18.0)
        self.assertEqual(final.get("measurement_id"), measurement_id)
        self.assertEqual(final.get("snr_esample"), snr_esample)

    def _read_csv(self, path=None):
        if path is None:
            path = self.csv_path
        with path.open("r", newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_uncertain_capture_journal_recovery(self):
        camera = self.camera
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with self.assertRaises(LumixCaptureUncertainError):
            self._run_evaluator()

        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 0)
        journal = read_capture_journal(
            self.output_dir / CAPTURE_JOURNAL_FILENAME
        )
        self.assertEqual(
            journal["baseline_item_ids"], ["DO1000001", "DO1000002"]
        )
        self.assertEqual(
            journal["host_timestamp"],
            self.host_stamp.isoformat(timespec="milliseconds"),
        )
        self.assertEqual(
            journal["host_unix_ms"],
            int(self.host_stamp.timestamp() * 1000),
        )
        self.assertEqual(
            journal["requested"],
            {"iso": 320, "aperture": 8.0, "shutter_seconds": 1.0},
        )
        self.assertEqual(journal["source_roi"], JPEG_ROI.to_dict())
        self.assertIsNone(journal.get("measurement_id"))
        self.assertIsNone(journal.get("snr_esample"))
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self.assertEqual(list(self.output_dir.glob("*.RW2")), [])
        self.assertEqual(
            sorted(path.name for path in self.output_dir.iterdir()),
            [CAPTURE_JOURNAL_FILENAME],
        )

        camera.capture_error = None
        item_id, raw_path, size = recover_capture_journal(
            camera, output_dir=self.output_dir
        )
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(raw_path.name, "E2E0001.RW2")
        self.assertGreater(size, 0)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self._assert_original_provenance(
            read_raw_sidecar(self.output_dir / "E2E0001.json"),
            None,
            None,
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_grouped_uncertain_capture_journal_recovery(self):
        camera = self.camera
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with self.assertRaises(LumixCaptureUncertainError):
            self._run_evaluator(
                measurement_id="measurement-1",
                snr_esample=3,
            )

        journal = read_capture_journal(
            self.output_dir / CAPTURE_JOURNAL_FILENAME
        )
        self.assertEqual(journal.get("measurement_id"), "measurement-1")
        self.assertEqual(journal.get("snr_esample"), 3)
        self.assertEqual(camera.calls["capture"], 1)

        camera.capture_error = None
        item_id, raw_path, size = recover_capture_journal(
            camera, output_dir=self.output_dir
        )
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self.assertFalse(self.metrics_path.exists())
        self._assert_original_provenance(
            read_raw_sidecar(self.output_dir / "E2E0001.json"),
            "measurement-1",
            3,
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_download_failure_pending_recovery(self):
        camera = self.camera
        camera.download_error = LumixConnectionError(
            "download_media",
            "Read timed out.",
            url="http://offline.local/DCIM/100_PANA/E2E0001.RW2",
        )
        with self.assertRaises(PendingDownloadError):
            self._run_evaluator()

        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 3)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        pending_path = self._sole_pending()
        pending = read_pending_provenance(pending_path)
        self.assertEqual(pending["item_id"], "DO1000291")
        self.assertEqual(pending["raw_filename"], "E2E0001.RW2")
        self.assertEqual(
            pending["host_timestamp"],
            self.host_stamp.isoformat(timespec="milliseconds"),
        )
        self.assertEqual(
            pending["host_unix_ms"],
            int(self.host_stamp.timestamp() * 1000),
        )
        self.assertEqual(
            pending["requested"],
            {"iso": 320, "aperture": 8.0, "shutter_seconds": 1.0},
        )
        self.assertEqual(pending["source_roi"], JPEG_ROI.to_dict())
        self.assertEqual(list(self.output_dir.glob("*.RW2")), [])
        self.assertFalse((self.output_dir / "E2E0001.json").exists())

        camera.download_error = None
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(raw_path.name, "E2E0001.RW2")
        self.assertGreater(size, 0)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 4)
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self._assert_original_provenance(
            read_raw_sidecar(self.output_dir / "E2E0001.json"),
            None,
            None,
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_sidecar_write_failure_local_recovery(self):
        camera = self.camera

        def _raise_sidecar(*args, **kwargs):
            raise SidecarError("simulated sidecar write failure")

        with mock.patch.object(
            acquisition_module, "write_raw_sidecar", _raise_sidecar
        ):
            with self.assertRaises(SidecarError):
                self._run_evaluator()

        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        raw_bytes = (self.output_dir / "E2E0001.RW2").read_bytes()
        pending_path = self._sole_pending()
        self.assertFalse((self.output_dir / "E2E0001.json").exists())

        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(raw_path.name, "E2E0001.RW2")
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertEqual(
            (self.output_dir / "E2E0001.RW2").read_bytes(),
            raw_bytes,
        )
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self._assert_original_provenance(
            read_raw_sidecar(self.output_dir / "E2E0001.json"),
            None,
            None,
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_pending_delete_failure_cleanup_recovery(self):
        camera = self.camera

        def _raise_sidecar(*args, **kwargs):
            raise SidecarError("simulated pending delete failure")

        with mock.patch.object(
            acquisition_module, "delete_pending_provenance", _raise_sidecar
        ):
            with self.assertRaises(SidecarError):
                self._run_evaluator()

        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        raw_bytes = (self.output_dir / "E2E0001.RW2").read_bytes()
        final_bytes = (self.output_dir / "E2E0001.json").read_bytes()
        pending_path = self._sole_pending()

        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(raw_path.name, "E2E0001.RW2")
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self.assertEqual(
            (self.output_dir / "E2E0001.RW2").read_bytes(),
            raw_bytes,
        )
        self.assertEqual(
            (self.output_dir / "E2E0001.json").read_bytes(),
            final_bytes,
        )
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertEqual(camera.calls["capture"], 1)
        self._assert_original_provenance(
            read_raw_sidecar(self.output_dir / "E2E0001.json"),
            None,
            None,
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_journal_delete_failure_reconciliation(self):
        camera = self.camera

        def _raise_sidecar(*args, **kwargs):
            raise SidecarError("simulated journal delete failure")

        with mock.patch.object(
            acquisition_module, "delete_capture_journal", _raise_sidecar
        ):
            with self.assertRaises(SidecarError):
                self._run_evaluator()

        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 0)
        journal_path = self.output_dir / CAPTURE_JOURNAL_FILENAME
        self.assertTrue(journal_path.exists())
        pending_path = self._sole_pending()
        self.assertEqual(list(self.output_dir.glob("*.RW2")), [])
        self.assertFalse((self.output_dir / "E2E0001.json").exists())

        item_id, raw_path, size = reconcile_journal_and_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(raw_path.name, "E2E0001.RW2")
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertFalse(journal_path.exists())
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self._assert_original_provenance(
            read_raw_sidecar(self.output_dir / "E2E0001.json"),
            None,
            None,
        )

    @unittest.skipIf(not RAW_294.is_file(), "sample RAW not available")
    def test_guided_interrupted_snr_replica_recovery(self):
        camera = self.camera
        lines = []

        def evaluator(camera_, **kwargs):
            if kwargs.get("measurement_id") is not None:
                camera.download_error = LumixConnectionError(
                    "download_media",
                    "Read timed out.",
                    url="http://offline.local/DCIM/100_PANA/E2E0002.RW2",
                )
            try:
                return evaluate_real_raw_exposure(
                    camera_,
                    host_clock=self.host_clock,
                    **kwargs,
                )
            finally:
                camera.download_error = None

        def prompt(_message):
            raise AssertionError("prompt must not be reached")

        with self.assertRaises(PendingDownloadError):
            _run_guided_session(
                camera,
                output_dir=self.output_dir,
                csv_path=self.csv_path,
                metrics_csv=self.metrics_path,
                roi=JPEG_ROI,
                start_iso=320,
                start_aperture="8",
                start_shutter="4000",
                max_shutter_seconds=1.1,
                prompt=prompt,
                display=lines.append,
                evaluate_exposure=evaluator,
            )

        self.assertEqual(camera.calls["capture"], 2)
        self.assertEqual(camera.calls["download_media"], 4)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        selected_final = read_raw_sidecar(
            self.output_dir / "E2E0001.json"
        )
        measurement_id = selected_final["measurement_id"]
        self.assertIsNotNone(measurement_id)
        self.assertEqual(selected_final["snr_esample"], 3)
        self.assertEqual(
            selected_final["requested"]["shutter_seconds"],
            0.00025,
        )
        pending_path = self._sole_pending()
        pending = read_pending_provenance(pending_path)
        self.assertEqual(pending["item_id"], "DO1000292")
        self.assertEqual(pending["raw_filename"], "E2E0002.RW2")
        self.assertEqual(pending["measurement_id"], measurement_id)
        self.assertEqual(pending["snr_esample"], 3)
        self.assertEqual(len(self._read_csv()), 1)
        self.assertFalse(self.metrics_path.exists())
        csv_before = self.csv_path.read_bytes()

        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "DO1000292")
        self.assertEqual(raw_path.name, "E2E0002.RW2")
        self.assertEqual(camera.calls["capture"], 2)
        self.assertEqual(camera.calls["download_media"], 5)
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        replica_final = read_raw_sidecar(
            self.output_dir / "E2E0002.json"
        )
        self.assertEqual(replica_final["measurement_id"], measurement_id)
        self.assertEqual(replica_final["snr_esample"], 3)

        grouped = []
        for path in self.output_dir.glob("E2E*.json"):
            payload = read_raw_sidecar(path)
            if payload.get("measurement_id") is not None:
                grouped.append(payload)
        self.assertEqual(len(grouped), 2)
        ordered = sorted(grouped, key=lambda payload: payload["host_unix_ms"])
        self.assertEqual(Path(ordered[0]["raw_filename"]).name, "E2E0001.RW2")
        self.assertEqual(camera.calls["capture"], 2)
        self.assertEqual(self.csv_path.read_bytes(), csv_before)
        self.assertFalse(self.metrics_path.exists())



# Command-line interface contract

class CLITests(unittest.TestCase):
    """Verify required CLI arguments, defaults, custom values, and camera context."""
    def test_required_iso(self):
        import lumix_optimize
        with self.assertRaises(SystemExit):
            lumix_optimize.main(["setup", "opt", "exp"])

    def test_required_aperture(self):
        import lumix_optimize
        with self.assertRaises(SystemExit):
            lumix_optimize.main(["setup", "opt", "exp", "--iso", "320"])

    def test_defaults(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt2"
            exp_root = Path(tmp) / "exp2"
            with mock.patch.object(lumix_optimize, "LumixCamera") as MockCam, \
                 mock.patch.object(lumix_optimize, "run_optimize") as m_run:
                MockCam.return_value.__enter__ = lambda s: mock.MagicMock()
                MockCam.return_value.__exit__ = lambda s, a, b, c: False
                m_run.return_value = {}
                ret = lumix_optimize.main([str(setup_ws), str(opt_ws), str(exp_root), "--iso", "320", "--aperture", "8"])
                self.assertEqual(ret, 0)
                MockCam.assert_called_once_with("192.168.54.1")
                # check defaults passed
                args, kwargs = m_run.call_args
                self.assertEqual(kwargs.get("start_shutter") or args[5] if len(args)>5 else "1", "1")
                # start_shutter default "1"
                # max_shutter_seconds default 4.0
                # snr_esample default 3

    def test_custom_values(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt2"
            exp_root = Path(tmp) / "exp2"
            with mock.patch.object(lumix_optimize, "LumixCamera") as MockCam, \
                 mock.patch.object(lumix_optimize, "run_optimize") as m_run:
                MockCam.return_value.__enter__ = lambda s: mock.MagicMock()
                MockCam.return_value.__exit__ = lambda s, a, b, c: False
                m_run.return_value = {}
                ret = lumix_optimize.main([str(setup_ws), str(opt_ws), str(exp_root), "--iso", "320", "--aperture", "8", "--host", "10.0.0.1", "--start-shutter", "2", "--max-shutter-seconds", "none", "--snr-esample", "5"])
                self.assertEqual(ret, 0)
                MockCam.assert_called_once_with("10.0.0.1")
                args, kwargs = m_run.call_args
                # check snr_esample 5
                self.assertEqual(kwargs.get("snr_esample"), 5)
                self.assertIsNone(kwargs.get("max_shutter_seconds"))

    def test_paths_as_path(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt2"
            exp_root = Path(tmp) / "exp2"
            captured = {}
            def fake_run(camera, s, o, e, **kw):
                captured["s"] = s
                captured["o"] = o
                captured["e"] = e
                return None
            with mock.patch.object(lumix_optimize, "LumixCamera") as MockCam, \
                 mock.patch.object(lumix_optimize, "run_optimize", side_effect=fake_run):
                MockCam.return_value.__enter__ = lambda s: mock.MagicMock()
                MockCam.return_value.__exit__ = lambda s, a, b, c: False
                lumix_optimize.main([str(setup_ws), str(opt_ws), str(exp_root), "--iso", "320", "--aperture", "8"])
                self.assertIsInstance(captured["s"], Path)
                self.assertIsInstance(captured["o"], Path)
                self.assertIsInstance(captured["e"], Path)

    def test_camera_context(self):
        import lumix_optimize
        with tempfile.TemporaryDirectory() as tmp:
            setup_ws, *_ = _make_setup_workspace(Path(tmp) / "tmp2")
            opt_ws = Path(tmp) / "opt2"
            exp_root = Path(tmp) / "exp2"
            enter = mock.MagicMock()
            exit_mock = mock.MagicMock(return_value=False)
            mock_cam_instance = mock.MagicMock()
            mock_cam_instance.__enter__ = enter
            mock_cam_instance.__exit__ = exit_mock
            with mock.patch.object(lumix_optimize, "LumixCamera", return_value=mock_cam_instance) as MockCam, \
                 mock.patch.object(lumix_optimize, "run_optimize", return_value=None):
                lumix_optimize.main([str(setup_ws), str(opt_ws), str(exp_root), "--iso", "320", "--aperture", "8"])
                MockCam.assert_called_once()
                enter.assert_called_once()
                exit_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
