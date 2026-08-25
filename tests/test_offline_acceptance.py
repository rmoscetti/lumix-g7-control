"""
Lumix G7 Vision — Offline acceptance test

Exercises the complete software-only handoff across the four user-facing tools:
``lumix_setup``, ``lumix_optimize``, ``lumix_acquire``, and ``lumix_offline``.
The test uses one temporary workspace and deterministic stubs so the complete
workflow can be validated without camera hardware.

Unlike the focused unit and integration tests, this module checks the contract
between tools: setup artifacts must feed optimization, the selected acquisition
settings must become experiment configuration, interrupted acquisition must
recover and resume on the original frozen timeline, and the completed
experiment must remain valid for offline analysis and manifest rebuilding.

Author: Roberto Moscetti
Version: 0.2.0
"""

import csv
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir():
    import sys
    sys.path.insert(0, str(TOOLS_DIR))

from lumix_g7.experiment import read_manifest, validate_experiment, series_slot_status
from lumix_g7.roi import AnalysisRoi

import lumix_setup
import lumix_optimize
import lumix_acquire
import lumix_offline

from lumix_g7.acquisition import PendingDownloadError
from lumix_g7.errors import LumixConnectionError

try:
    from PIL import Image
except ImportError:
    Image = None

T0 = datetime(2026, 8, 21, 11, 0, tzinfo=timezone.utc)

class OfflineAcceptanceTests(unittest.TestCase):
    """Verify the complete four-tool workflow through one offline experiment."""
    def test_setup_optimize_acquire_offline_end_to_end(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        setup_ws = base / "setup"
        optimize_ws = base / "optimize"
        experiment_root = base / "experiment"
        if Image is None:
            self.skipTest("Pillow not available")
        # Setup is exercised through its operator-facing workflow while only the
        # physical JPEG acquisition boundary is replaced by a deterministic stub.
        setup_ws.mkdir()
        focal = 20.0
        wb = 5000
        roi = AnalysisRoi(0, 0, 50, 40, image_width=100, image_height=80)
        # The stub produces the retained setup JPEG and the focal-length result
        # that a real camera acquisition would provide.
        from lumix_g7.acquisition import FocalLengthMeasurement
        def fake_acquire_setup_jpeg(camera, workspace, white_balance_kelvin, **kwargs):
            jpg = workspace / "setup.jpg"
            Image.new("RGB", (100, 80), color="blue").save(jpg, format="JPEG")
            return FocalLengthMeasurement(focal_length_mm=focal, item_id="1000001", local_path=jpg)
        # Operator confirmation and ROI selection remain part of the real setup flow.
        inputs = iter(["READY", "0 0 50 40", "y"])
        def fake_input(prompt=""):
            return next(inputs)
        # The camera object is present only to satisfy the public setup interface.
        dummy_cam = mock.MagicMock()
        with mock.patch.object(lumix_setup, "acquire_setup_jpeg", side_effect=fake_acquire_setup_jpeg):
            payload = lumix_setup.run_setup(dummy_cam, setup_ws, white_balance_kelvin=wb, input_fn=fake_input, output_fn=lambda x: None)
        self.assertTrue((setup_ws / "setup.jpg").is_file())
        self.assertTrue((setup_ws / "setup_roi.jpg").is_file())
        self.assertTrue((setup_ws / "setup.json").is_file())
        self.assertEqual(payload["focal_length_mm"], focal)
        self.assertEqual(payload["white_balance_kelvin"], wb)
        self.assertEqual(payload["roi"], roi.to_dict())
        self.assertFalse((setup_ws / "manifest.json").exists())
        # Optimization is exercised through ``run_optimize`` while the interactive
        # measurement loop is replaced by one deterministic selected measurement.
        # The guided-session stub creates the same minimal artifacts expected from
        # a successful measured configuration and returns that measured record.
        from lumix_optimize import ExposureEvaluation
        from lumix_g7.optimizer import SiteMetrics
        fake_sites = tuple(SiteMetrics(label=l, mean_signal=0.5, p99_9=0.8, p99_99=0.9, clipped_fraction=0.0) for l in ("R","G1","G2","B"))
        from lumix_g7.measurement import RawAnalysisRecord
        from lumix_g7.sidecar import write_raw_sidecar, set_sidecar_measurement
        import uuid
        def fake_guided(camera, output_dir, csv_path, metrics_csv, roi, start_iso, start_aperture, start_shutter, max_shutter_seconds, snr_esample, prompt, display, evaluate_exposure=None):
            # Optimization RAW artifacts remain inside the optimization workspace.
            selected_raw = output_dir / "DO1000001.RW2"
            selected_raw.write_bytes(b"fake raw")
            write_raw_sidecar(selected_raw.with_suffix(".json"), raw_filename=selected_raw.name, host_timestamp=T0, roi=AnalysisRoi(0,0,100,80,image_width=100,image_height=80), focal_length_mm=focal, requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=1/60)
            mid = uuid.uuid4().hex
            set_sidecar_measurement(selected_raw.with_suffix(".json"), mid, 2)
            rec = RawAnalysisRecord(raw_path=str(selected_raw), raw_filename=selected_raw.name, requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=1/60, raw_iso=320.0, raw_aperture=8.0, raw_shutter_seconds=1/60, focal_length_mm=focal, camera_timestamp=T0, host_timestamp=T0, iso_matches=True, shutter_matches=True, aperture_matches=True, acquisition_settings_match=True, roi_left=0, roi_top=0, roi_right=100, roi_bottom=80, exposure_state_roi="SAFE", roi_metrics=fake_sites, exposure_state_full="SAFE", full_metrics=fake_sites, sharpness_g1=1.0, sharpness_g2=1.0, sharpness_mean=1.0)
            lumix_optimize.append_analysis_csv(csv_path, rec)
            lumix_optimize.append_metrics_csv(metrics_csv, rec, 2, None)
            return rec
        # Camera behavior is outside this acceptance boundary because the guided
        # measurement loop is already covered by dedicated tests.
        dummy_cam2 = mock.MagicMock()
        with mock.patch.object(lumix_optimize, "_run_guided_session", side_effect=fake_guided):
            manifest = lumix_optimize.run_optimize(dummy_cam2, setup_ws, optimize_ws, experiment_root, start_iso=320, start_aperture="8", start_shutter="60", max_shutter_seconds=4.0, snr_esample=2, prompt=lambda _: "use", display=lambda x: None)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest["setup"], payload)
        self.assertEqual(manifest["setup"]["focal_length_mm"], focal)
        # Experiment acquisition settings come from the operator-selected request,
        # not from unrelated RAW metadata or optimization workspace state.
        self.assertEqual(manifest["acquisition"]["iso"], 320)
        self.assertEqual(manifest["acquisition"]["aperture"], 8.0)
        self.assertAlmostEqual(manifest["acquisition"]["shutter_seconds"], 1/60, places=6)
        self.assertTrue((experiment_root / "manifest.json").is_file())
        self.assertTrue((experiment_root / "reference").is_dir())
        self.assertTrue((experiment_root / "series").is_dir())
        self.assertFalse((experiment_root / "DO1000001.RW2").exists())
        self.assertFalse((experiment_root / "analysis.csv").exists())
        # Acquisition uses a persistent media stub so interruption, recovery, and
        # resume exercise the real experiment and provenance machinery.
        class AcquireCamera:
            def __init__(self):
                self.capture_calls = 0
                self.download_calls = 0
                self.media_items = []
                self._seq = 0
                self._fail_remaining = 0
            def media_mode(self):
                import contextlib
                return contextlib.nullcontext()
            def get_media_list(self):
                return list(self.media_items)
            def get_picture_quality(self):
                from lumix_g7.models import PictureQualitySetting
                return PictureQualitySetting(name="quality", raw_value="raw_fine", received_at=T0, includes_raw=True, includes_jpeg=True, jpeg_quality=None)
            def set_picture_quality(self, v):
                pass
            def get_iso(self):
                from lumix_g7.models import IsoSetting
                return IsoSetting(name="iso", raw_value="320", received_at=T0, iso=320, automatic=False)
            def get_aperture(self):
                from lumix_g7.models import ApertureSetting
                return ApertureSetting(name="aperture", raw_value="8", received_at=T0, f_number=8.0)
            def get_shutter_speed(self):
                from lumix_g7.models import ShutterSpeedSetting
                return ShutterSpeedSetting(name="shutter", raw_value="60", received_at=T0, display_value="60", seconds=1/60, bulb=False)
            def get_setting(self, name):
                from lumix_g7.models import SettingValue
                if name == "whitebalance":
                    return SettingValue(name="whitebalance", raw_value="color_temp", received_at=T0)
                return SettingValue(name=name, raw_value="dummy", received_at=T0)
            def get_current_menu(self):
                from lumix_g7.models import MenuInfo, MenuItem
                item = MenuItem(item_id="menu_item_id_whitebalance_color_temp", attributes={"option2": str(wb)}, children=())
                return MenuInfo(info_type="menu", model=None, version=None, date=None, items=(item,), raw_response="", received_at=T0)
            def capture(self):
                self.capture_calls += 1
                self._seq += 1
                from lumix_g7.models import CameraMediaItem, CameraResource, CommandResult
                res = CameraResource(f"http://cam/DCIM/100_PANA/DO1000{self._seq:03d}.RW2", "http-get:*:image/x-raw:;PANASONIC.COM_PN=CAM_RAW", None, {})
                item = CameraMediaItem(item_id=f"1000{self._seq:03d}", parent_id=None, title=None, kind="item", upnp_class="object.item", resources=(res,))
                self.media_items.append(item)
                return CommandResult(operation="capture", result="ok", raw_response="ok", http_status=200, duration_seconds=0.1, received_at=T0)
            def discover_new_media(self, baseline, **kwargs):
                baseline_ids = {i.item_id for i in baseline}
                return [i for i in self.media_items if i.item_id not in baseline_ids]
            def download_media(self, uri, dest):
                self.download_calls += 1
                if self._seq == 3 and self._fail_remaining > 0:
                    self._fail_remaining -= 1
                    raise LumixConnectionError(operation="download_media", message="injected download failure")
                Path(dest).write_bytes(b"fake raw")
                from lumix_g7.models import MediaDownloadResult
                return MediaDownloadResult(uri=uri, destination=str(dest), bytes_transferred=len(b"fake raw"), http_status=200, content_length=None, duration_seconds=0.1, received_at=T0)
        class MutableClock:
            def __init__(self, start):
                self.current = start
            def __call__(self):
                return self.current
            def advance(self, seconds):
                self.current += timedelta(seconds=seconds)
        fake_frame = mock.Mock(metadata=mock.Mock(visible_width=100, visible_height=80, focal_length_mm=focal, iso_speed=320.0, shutter_speed=1/60, aperture=8.0))
        with mock.patch("lumix_g7.analysis.raw.load_raw_frame", return_value=fake_frame), mock.patch("lumix_g7.recovery.load_raw_frame", return_value=fake_frame), mock.patch("lumix_acquire.load_raw_frame", return_value=fake_frame):
            cam = AcquireCamera()
            clock = MutableClock(T0)
            # Freezing the planning clock makes the absolute series timeline deterministic.
            with mock.patch("lumix_g7.experiment._now", return_value=T0):
                # Operator readiness prompts remain in the real acquisition workflow.
                prompts = iter(["REFERENCE READY", "SAMPLES READY"])
                def fake_prompt(msg=""):
                    try:
                        return next(prompts)
                    except StopIteration:
                        return ""
                cam._fail_remaining = 3
                with self.assertRaises(PendingDownloadError):
                    lumix_acquire.run_start(cam, root=experiment_root, acquisition_minutes=3, step_minutes=1, start_delay_minutes=0, prompt=fake_prompt, display=lambda x: None, clock=clock, sleep=lambda s: clock.advance(s), settle_seconds=0.0)
                # A failed download after successful capture leaves durable unresolved provenance.
                statuses = series_slot_status(experiment_root, now=clock.current)
                # Advance simulated wall time without replanning so one empty elapsed
                # slot becomes derived ``MISSED`` while the following slot remains future.
                planned = read_manifest(experiment_root)
                planned_start = datetime.fromisoformat(planned["series_plan"]["planned_start"])
                clock.current = planned_start + timedelta(seconds=179)
                statuses = series_slot_status(experiment_root, now=clock.current)
                self.assertEqual(statuses[0]["status"], "COMPLETE")
                self.assertEqual(statuses[1]["status"], "UNRESOLVED")
                self.assertEqual(statuses[2]["status"], "MISSED")
                self.assertEqual(statuses[3]["status"], "FUTURE")
                before_capture = cam.capture_calls
                before_planned = planned_start
                # Resume must recover the unresolved capture, preserve the frozen plan,
                # skip elapsed empty slots, and capture only the remaining future slot.
                with mock.patch("time.sleep", lambda s: clock.advance(s)):
                    lumix_acquire.resume_series(cam, root=experiment_root, clock=clock, sleep=lambda s: clock.advance(s), settle_seconds=0.0)
                statuses = series_slot_status(experiment_root, now=clock.current)
                self.assertEqual([s["status"] for s in statuses], ["COMPLETE", "COMPLETE", "MISSED", "COMPLETE"])
                self.assertEqual([s["series_index"] for s in statuses], [0,1,2,3])
                after_manifest = read_manifest(experiment_root)
                self.assertEqual(after_manifest["series_plan"]["planned_start"], planned["series_plan"]["planned_start"])
                self.assertEqual(cam.capture_calls - before_capture, 1)
                # Offline services must validate and analyze the completed experiment
                # without constructing or contacting a camera.
                with mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("camera must not be used")):
                    lumix_offline.validate_service(experiment_root)
                def fake_analyze(path, roi, ts, **kwargs):
                    from lumix_g7.measurement import RawAnalysisRecord
                    from lumix_g7.optimizer import SiteMetrics
                    sites = tuple(SiteMetrics(label=l, mean_signal=0.5, p99_9=0.8, p99_99=0.9, clipped_fraction=0.0) for l in ("R","G1","G2","B"))
                    return RawAnalysisRecord(raw_path=str(path), raw_filename=Path(path).name, requested_iso=kwargs.get("requested_iso", 320), requested_aperture=kwargs.get("requested_aperture", 8.0), requested_shutter_seconds=kwargs.get("requested_shutter_seconds", 1/60), raw_iso=320.0, raw_aperture=8.0, raw_shutter_seconds=1/60, focal_length_mm=focal, camera_timestamp=T0, host_timestamp=ts, iso_matches=True, shutter_matches=True, aperture_matches=True, acquisition_settings_match=True, roi_left=roi.left, roi_top=roi.top, roi_right=roi.right, roi_bottom=roi.bottom, exposure_state_roi="SAFE", roi_metrics=sites, exposure_state_full="SAFE", full_metrics=sites, sharpness_g1=1.0, sharpness_g2=1.0, sharpness_mean=1.0)
                with mock.patch.object(lumix_offline, "analyze_raw_record", side_effect=fake_analyze), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.5), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=lambda rec: [rec.raw_filename, rec.raw_path] + [""]*55):
                    result = lumix_offline.analyze_experiment(experiment_root)
                self.assertEqual(result["series_frames"], 3)
                with (experiment_root / "analysis.csv").open(newline="", encoding="utf-8") as f:
                    rows = list(csv.reader(f))
                self.assertEqual(len(rows), 4)
                self.assertEqual([r[0] for r in rows[1:]], ["0","1","3"])
                self.assertEqual(rows[0][:3], ["series_index","planned_time","RAW_EV"])
                self.assertEqual(len(rows[0]), len(lumix_offline.EXPERIMENT_ANALYSIS_CSV_COLUMNS))
                self.assertNotIn("2", [r[0] for r in rows[1:]])
                self.assertFalse(any("reference" in r[4] for r in rows[1:]))
                self.assertTrue(all(r[4].startswith("series/") for r in rows[1:]))
                self.assertFalse(list((experiment_root).glob(".analysis-*.tmp")))
                m = read_manifest(experiment_root)
                stale = dict(m)
                stale["reference"] = None
                stale["inventory"] = []
                from lumix_g7.experiment import write_manifest
                write_manifest(experiment_root, stale)
                rebuilt = lumix_offline.rebuild_manifest_service(experiment_root)
                self.assertEqual(rebuilt["reference"], m["reference"])
                self.assertEqual(rebuilt["inventory"], m["inventory"])
                self.assertEqual(rebuilt["setup"], m["setup"])
                self.assertEqual(rebuilt["acquisition"], m["acquisition"])
                self.assertEqual(rebuilt["series_plan"], m["series_plan"])
                with (experiment_root / "analysis.csv").open(newline="", encoding="utf-8") as f:
                    rows2 = list(csv.reader(f))
                self.assertEqual(rows, rows2)
                lumix_offline.validate_service(experiment_root)
