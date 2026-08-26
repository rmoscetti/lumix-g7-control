"""
Lumix G7 Vision — Acquisition tool tests

Exercises the offline behavior of ``lumix_acquire`` from low-level slot
selection through complete start, resume, recovery, and long-running
time-series workflows. Real camera access is replaced by deterministic stubs,
while the production experiment, acquisition, recovery, and registration
primitives are used wherever practical.

The suite protects the frozen absolute timeline, conservative recovery rules,
explicit ``series_index`` ownership, read-only status inspection, and the rule
that uncertain or already successful physical captures are never repeated.
RAW decoding alone is commonly patched with a small fake frame so these tests
remain independent of external RAW samples.

Author: Roberto Moscetti
Version: 0.2.1
"""

import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir():
    import sys

    sys.path.insert(0, str(TOOLS_DIR))

try:
    import lumix_acquire
    from lumix_acquire import (
        acquire_reference,
        acquire_series_slot,
        next_future_series_slot,
        preflight_start_experiment,
        recover_series_provenance,
        resume_series,
        run_series,
        run_start,
        series_status_summary,
        verify_camera_experiment_settings,
        wait_until_planned_time,
    )
    from lumix_g7.acquisition import PendingDownloadError
    import lumix_g7.acquisition as capture_raw_module
    import lumix_g7.recovery as recover_module
except ImportError:
    lumix_acquire = None
    acquire_series_slot = None
    next_future_series_slot = None
    recover_series_provenance = None
    run_series = None
    wait_until_planned_time = None
    PendingDownloadError = None
    capture_raw_module = None
    recover_module = None
    resume_series = None
    series_status_summary = None
    preflight_start_experiment = None
    verify_camera_experiment_settings = None
    acquire_reference = None
    run_start = None

from lumix_g7.errors import LumixCaptureUncertainError, LumixConnectionError
import lumix_g7.experiment as lumix_g7_experiment
from lumix_g7.experiment import (
    ExperimentError,
    create_experiment,
    plan_series,
    read_manifest,
    rebuild_manifest_index,
    register_frame,
    series_slot_status,
)
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    SidecarError,
    read_capture_journal,
    read_pending_provenance,
    read_raw_sidecar,
    write_capture_journal,
    write_pending_provenance,
)

ACQUISITION = {"iso": 320, "aperture": 8.0, "shutter_seconds": 0.00025}
T0 = datetime(2026, 8, 19, 11, 41, 0, tzinfo=timezone(timedelta(hours=2)))
JPEG_ROI = AnalysisRoi(1148, 862, 3444, 2586, image_width=4592, image_height=3448)
RAW_VISIBLE_WIDTH = 4608
RAW_VISIBLE_HEIGHT = 3464
RAW_SENTINEL = b"LUMIX-SENTINEL\n"


class _Stub:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class AcquireCamera:
    """Deterministic offline substitute for the camera surface used by acquisition.

    Each successful ``capture()`` creates exactly one new persistent media item
    with a unique ``CAM_RAW`` resource. Downloads write sentinel bytes because
    RAW decoding is patched separately in these tests.

    Fault injection distinguishes uncertain capture from transfer failure. An
    uncertain capture first materializes the new media item and only then raises,
    reproducing the non-idempotent ambiguity the production code must preserve.
    """

    def __init__(
        self,
        *,
        iso=320,
        aperture=8.0,
        shutter_display="4000",
        includes_raw=True,
        includes_jpeg=True,
    ):
        self.iso = iso
        self.aperture = aperture
        self.shutter_display = shutter_display
        self.includes_raw = includes_raw
        self.includes_jpeg = includes_jpeg
        self.calls = {
            "capture": 0,
            "download_media": 0,
        }
        self.capture_error = None
        self.download_error = None
        self.sequence = 0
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

    def get_iso(self):
        return _Stub(iso=self.iso, automatic=False, raw_value=f"i_{self.iso}")

    def get_aperture(self):
        return _Stub(
            f_number=float(self.aperture),
            raw_value=f"{int(float(self.aperture) * 256)}/256",
        )

    def get_shutter_speed(self):
        return _Stub(
            display_value=self.shutter_display,
            raw_value=self.shutter_display,
            seconds=self._seconds(self.shutter_display),
        )

    def get_picture_quality(self):
        return _Stub(
            raw_value="fine",
            includes_raw=self.includes_raw,
            includes_jpeg=self.includes_jpeg,
        )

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
        destination.write_bytes(RAW_SENTINEL)
        return _Stub(bytes_transferred=len(RAW_SENTINEL))


class _FakeRawFrame:
    """Minimal decoded-RAW stand-in exposing only metadata needed by the tool."""

    metadata = _Stub(
        focal_length_mm=18.0,
        visible_width=RAW_VISIBLE_WIDTH,
        visible_height=RAW_VISIBLE_HEIGHT,
    )


def _full_visible_roi():
    return AnalysisRoi(
        left=0,
        top=0,
        right=RAW_VISIBLE_WIDTH,
        bottom=RAW_VISIBLE_HEIGHT,
        image_width=RAW_VISIBLE_WIDTH,
        image_height=RAW_VISIBLE_HEIGHT,
    )


class MutableClock:
    """Deterministic timezone-aware clock for scheduler tests.

    ``sleep()`` advances simulated time instead of delaying the test process,
    while ``advance()`` models elapsed processing time that was not spent in the
    scheduler's sleep function.
    """

    def __init__(self, current):
        self.current = current
        self.sleep_calls = []

    def __call__(self):
        return self.current

    def sleep(self, seconds):
        self.sleep_calls.append(seconds)
        self.current += timedelta(seconds=seconds)

    def advance(self, seconds):
        self.current += timedelta(seconds=seconds)


class ProcessingAcquireCamera(AcquireCamera):
    """Camera stub that advances simulated time after each successful download.

    This models acquisition, discovery, transfer, and local processing overhead
    without introducing real delays, allowing drift and overrun behavior to be
    tested against the frozen timeline.
    """

    def __init__(self, clock, processing_seconds):
        super().__init__()
        self.clock = clock
        self.processing_seconds = processing_seconds

    def download_media(self, uri, destination):
        result = super().download_media(uri, destination)
        self.clock.advance(self.processing_seconds)
        return result


def _entry(index, status):
    return {
        "series_index": index,
        "planned_time": T0 + timedelta(minutes=10 * index),
        "status": status,
        "raw_path": None,
    }


@unittest.skipIf(lumix_acquire is None, "tools not available")
class NextFutureSeriesSlotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _make_planned(self, start_delay_minutes=5):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=180,
            step_minutes=10,
            start_delay_minutes=start_delay_minutes,
        )

    # A: all FUTURE -> returns index 0
    def test_a_all_future_returns_first(self):
        statuses = [_entry(i, "FUTURE") for i in range(19)]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            result = next_future_series_slot(self.root)
        self.assertEqual(result, statuses[0])

    # B: COMPLETE + MISSED + FUTURE -> skips and returns earliest FUTURE
    def test_b_skips_complete_and_missed(self):
        statuses = [
            _entry(0, "COMPLETE"),
            _entry(1, "MISSED"),
            _entry(2, "FUTURE"),
            _entry(3, "FUTURE"),
        ]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            result = next_future_series_slot(self.root)
        self.assertEqual(result, statuses[2])

    # C: several FUTURE slots -> returns the first one only
    def test_c_several_future_returns_first(self):
        statuses = [_entry(i, "FUTURE") for i in range(5, 9)]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            result = next_future_series_slot(self.root)
        self.assertEqual(result["series_index"], 5)

    # D: UNRESOLVED before FUTURE -> raises
    def test_d_unresolved_before_future_raises(self):
        statuses = [
            _entry(0, "UNRESOLVED"),
            _entry(1, "FUTURE"),
        ]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            with self.assertRaisesRegex(RuntimeError, "unresolved.*recover"):
                next_future_series_slot(self.root)

    # E: UNRESOLVED after a FUTURE slot -> still raises; the whole
    # snapshot is checked before selection
    def test_e_unresolved_after_future_raises(self):
        statuses = [
            _entry(0, "FUTURE"),
            _entry(1, "UNRESOLVED"),
        ]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            with self.assertRaisesRegex(RuntimeError, "unresolved.*recover"):
                next_future_series_slot(self.root)

    # F: multiple UNRESOLVED -> raises and reports their indices
    def test_f_multiple_unresolved_reports_indices(self):
        statuses = [
            _entry(0, "COMPLETE"),
            _entry(1, "UNRESOLVED"),
            _entry(2, "MISSED"),
            _entry(3, "UNRESOLVED"),
            _entry(4, "FUTURE"),
        ]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            with self.assertRaises(RuntimeError) as ctx:
                next_future_series_slot(self.root)
        message = str(ctx.exception)
        self.assertIn("1", message)
        self.assertIn("3", message)

    # G: all COMPLETE -> returns None
    def test_g_all_complete_returns_none(self):
        statuses = [_entry(i, "COMPLETE") for i in range(19)]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            self.assertIsNone(next_future_series_slot(self.root))

    # H: COMPLETE + MISSED only -> returns None
    def test_h_complete_and_missed_returns_none(self):
        statuses = [
            _entry(0, "COMPLETE"),
            _entry(1, "MISSED"),
            _entry(2, "MISSED"),
        ]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ):
            self.assertIsNone(next_future_series_slot(self.root))

    # I: now is forwarded unchanged to series_slot_status()
    def test_i_now_forwarded_unchanged(self):
        statuses = [_entry(0, "FUTURE")]
        with mock.patch.object(
            lumix_acquire, "series_slot_status", return_value=statuses
        ) as status_call:
            next_future_series_slot(
                self.root, now=T0 + timedelta(minutes=90)
            )
        status_call.assert_called_once_with(
            self.root, now=T0 + timedelta(minutes=90)
        )

    # J: ExperimentError from series_slot_status() propagates unchanged
    def test_j_experiment_error_propagates(self):
        with mock.patch.object(
            lumix_acquire,
            "series_slot_status",
            side_effect=ExperimentError(
                "series_slot_status requires a materialized series_plan"
            ),
        ):
            with self.assertRaises(ExperimentError):
                next_future_series_slot(self.root)

    # Real-experiment smoke: official primitives produce a planned
    # experiment with future start; the selector returns slot 0 FUTURE
    def test_real_planned_experiment_returns_future_slot_zero(self):
        self._make_planned(start_delay_minutes=5)
        result = next_future_series_slot(self.root)
        self.assertIsNotNone(result)
        self.assertEqual(result["series_index"], 0)
        self.assertEqual(result["status"], "FUTURE")
        self.assertIsNone(result["raw_path"])
        self.assertIsNotNone(result["planned_time"].tzinfo)

    # Read-only regression: manifest bytes unchanged, no extra files,
    # no .tmp artifacts
    def test_real_planned_experiment_byte_identical(self):
        self._make_planned(start_delay_minutes=5)
        before = self._snapshot_bytes()
        result = next_future_series_slot(self.root)
        self.assertIsNotNone(result)
        self.assertEqual(self._snapshot_bytes(), before)
        self.assertFalse(list(self.root.rglob("*.tmp")))


@unittest.skipIf(lumix_acquire is None, "tools not available")
class WaitUntilPlannedTimeTests(unittest.TestCase):
    """Verify waiting against an absolute timezone-aware planned deadline."""

    def _clock(self, *values):
        values = list(values)
        calls = []

        def clock():
            calls.append(len(calls))
            return values.pop(0)

        clock.calls = calls
        return clock

    def _sleep(self):
        durations = []

        def sleeper(seconds):
            durations.append(seconds)

        sleeper.durations = durations
        return sleeper

    # A: naive planned_time rejected before clock/sleep
    def test_a_naive_planned_time_rejected(self):
        sleep = self._sleep()
        clock = self._clock(T0)
        with self.assertRaises(ValueError):
            wait_until_planned_time(
                datetime(2026, 8, 19, 11, 41, 0),
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(sleep.durations, [])
        self.assertEqual(clock.calls, [])

    # B: non-datetime planned_time rejected before clock/sleep
    def test_b_non_datetime_planned_time_rejected(self):
        sleep = self._sleep()
        clock = self._clock(T0)
        with self.assertRaises(ValueError):
            wait_until_planned_time(
                "2026-08-19T11:41:00.000+02:00",
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(sleep.durations, [])
        self.assertEqual(clock.calls, [])

    # C: naive clock result rejected with zero sleep
    def test_c_naive_clock_result_rejected(self):
        sleep = self._sleep()
        clock = self._clock(datetime(2026, 8, 19, 11, 41, 0))
        with self.assertRaises(ValueError):
            wait_until_planned_time(
                T0 + timedelta(minutes=1),
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(sleep.durations, [])

    # D: non-datetime clock result rejected with zero sleep
    def test_d_non_datetime_clock_result_rejected(self):
        sleep = self._sleep()
        clock = self._clock("2026-08-19T11:41:00.000+02:00")
        with self.assertRaises(ValueError):
            wait_until_planned_time(
                T0 + timedelta(minutes=1),
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(sleep.durations, [])

    # E: clock == planned_time -> returns immediately, zero sleep
    def test_e_clock_equals_planned_time_returns(self):
        sleep = self._sleep()
        planned = T0 + timedelta(minutes=10)
        result = wait_until_planned_time(
            planned,
            clock=self._clock(planned),
            sleep=sleep,
        )
        self.assertIsNone(result)
        self.assertEqual(sleep.durations, [])

    # F: clock > planned_time -> returns immediately, zero sleep
    def test_f_clock_past_planned_time_returns(self):
        sleep = self._sleep()
        result = wait_until_planned_time(
            T0,
            clock=self._clock(T0 + timedelta(minutes=1)),
            sleep=sleep,
        )
        self.assertIsNone(result)
        self.assertEqual(sleep.durations, [])

    # G: one future deadline -> sleeps approximately the remaining
    # duration, then returns when the deadline is reached
    def test_g_one_future_deadline(self):
        planned = T0 + timedelta(minutes=10)
        sleep = self._sleep()
        clock = self._clock(T0, planned)
        wait_until_planned_time(planned, clock=clock, sleep=sleep)
        self.assertEqual(len(sleep.durations), 1)
        self.assertAlmostEqual(sleep.durations[0], 600.0)

    # H: early wake -> sleep is recomputed against the absolute deadline
    # (10 then 3 seconds)
    def test_h_early_wake_recomputes_against_absolute_deadline(self):
        planned = T0 + timedelta(minutes=10)
        sleep = self._sleep()
        clock = self._clock(T0, T0 + timedelta(minutes=7), planned)
        wait_until_planned_time(planned, clock=clock, sleep=sleep)
        self.assertEqual(len(sleep.durations), 2)
        self.assertAlmostEqual(sleep.durations[0], 600.0)
        self.assertAlmostEqual(sleep.durations[1], 180.0)

    # I: oversleep -> one sleep of the original remaining, then return
    # with no compensating sleep
    def test_i_oversleep_returns_after_next_clock_read(self):
        planned = T0 + timedelta(minutes=10)
        sleep = self._sleep()
        clock = self._clock(T0, T0 + timedelta(minutes=12))
        wait_until_planned_time(planned, clock=clock, sleep=sleep)
        self.assertEqual(len(sleep.durations), 1)
        self.assertAlmostEqual(sleep.durations[0], 600.0)

    # J: no drift — the second sleep equals planned_time minus the NEWLY
    # observed clock, never the original interval or previous duration
    def test_j_second_sleep_uses_newly_observed_clock(self):
        planned = T0 + timedelta(minutes=10)
        sleep = self._sleep()
        clock = self._clock(
            T0,
            T0 + timedelta(minutes=7),
            T0 + timedelta(minutes=9, seconds=30),
            planned,
        )
        wait_until_planned_time(planned, clock=clock, sleep=sleep)
        self.assertEqual(len(sleep.durations), 3)
        self.assertAlmostEqual(sleep.durations[1], 180.0)
        self.assertAlmostEqual(sleep.durations[2], 30.0)

    # Smoke: defaults wired to the private _now() and time.sleep without
    # any real delay
    def test_defaults_wired_without_real_delay(self):
        planned = T0 + timedelta(minutes=1)
        with mock.patch.object(
            lumix_acquire,
            "_now",
            side_effect=[T0, planned],
        ):
            with mock.patch("time.sleep") as sleeper:
                wait_until_planned_time(planned)
        sleeper.assert_called_once()
        self.assertAlmostEqual(sleeper.call_args.args[0], 60.0)


@unittest.skipIf(lumix_acquire is None, "tools not available")
class AcquireSeriesSlotTests(unittest.TestCase):
    """Verify one definitive series-slot acquisition against real package primitives.

    The tests use the real capture staging, finalization, and registration
    functions with the offline camera stub. Only RAW decoding is replaced by a
    fake frame.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        self.camera = AcquireCamera()
        self._make_planned()

    def _make_planned(self, setup=None):
        create_experiment(self.root, acquisition=ACQUISITION, setup=setup)
        plan_series(
            self.root,
            acquisition_minutes=180,
            step_minutes=10,
            start_delay_minutes=5,
        )
        self.manifest_before = (self.root / "manifest.json").read_bytes()

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _acquire(self, series_index=0, **kwargs):
        with mock.patch.object(
            lumix_acquire,
            "load_raw_frame",
            return_value=_FakeRawFrame(),
        ):
            return acquire_series_slot(
                self.camera,
                root=self.root,
                series_index=series_index,
                settle_seconds=0,
                **kwargs,
            )

    def _series_files(self):
        return sorted(self.root.joinpath("series").rglob("*"))

    def _assert_no_artifacts(self):
        self.assertEqual(self.camera.calls["capture"], 0)
        self.assertEqual(self.camera.calls["download_media"], 0)
        self.assertEqual(self._series_files(), [])
        self.assertEqual((self.root / "manifest.json").read_bytes(), self.manifest_before)

    def _assert_registered_success(self, destination, series_index=0):
        manifest = read_manifest(self.root)
        self.assertEqual(len(manifest["inventory"]), 1)
        entry = manifest["inventory"][0]
        self.assertEqual(entry["path"], f"series/{destination.name}")
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(entry["host_unix_ms"], sidecar["host_unix_ms"])
        self.assertEqual(sidecar["series_index"], series_index)

    # A: setup.roi == None -> final sidecar ROI is the full visible RAW
    def test_a_no_setup_roi_final_roi_is_full_visible(self):
        destination = self._acquire(series_index=0)
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(sidecar["roi"], _full_visible_roi().to_dict())

    # B: setup.roi present -> final sidecar ROI == map_roi(setup ROI,
    # RAW visible dimensions)
    def test_b_setup_roi_is_mapped_onto_raw_visible_geometry(self):
        self.root = Path(self.tmp.name) / "roi_experiment"
        self._make_planned(
            setup={
                "focal_length_mm": None,
                "white_balance_kelvin": None,
                "roi": JPEG_ROI.to_dict(),
            }
        )
        destination = self._acquire(series_index=0)
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        expected = map_roi(JPEG_ROI, RAW_VISIBLE_WIDTH, RAW_VISIBLE_HEIGHT)
        self.assertEqual(sidecar["roi"], expected.to_dict())
        self.assertNotEqual(sidecar["roi"], JPEG_ROI.to_dict())

    # C: series_index=0 reaches journal/pending/final exactly
    def test_c_series_index_zero_reaches_final_exactly(self):
        destination = self._acquire(series_index=0)
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertEqual(self.camera.calls["download_media"], 1)
        self.assertTrue(destination.is_file())
        self.assertEqual(destination.parent, self.root / "series")
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(sidecar["series_index"], 0)
        self.assertNotIn("measurement_id", sidecar)
        self.assertNotIn("snr_esample", sidecar)
        self.assertFalse(list(self.root.joinpath("series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self._assert_registered_success(destination, series_index=0)

    # D: a positive valid index reaches final unchanged
    def test_d_positive_index_reaches_final_unchanged(self):
        destination = self._acquire(series_index=7)
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(sidecar["series_index"], 7)
        self.assertEqual(self.camera.calls["capture"], 1)

    # E: series_index == requested_count fails BEFORE camera work
    def test_e_index_equal_requested_count_fails_before_camera_work(self):
        with self.assertRaises(ValueError):
            self._acquire(series_index=19)
        self._assert_no_artifacts()

    # F: negative index fails BEFORE camera work
    def test_f_negative_index_fails_before_camera_work(self):
        with self.assertRaises(ValueError):
            self._acquire(series_index=-1)
        self._assert_no_artifacts()

    # G: bool index fails BEFORE camera work
    def test_g_bool_index_fails_before_camera_work(self):
        with self.assertRaises(ValueError):
            self._acquire(series_index=True)
        self._assert_no_artifacts()

    # H: ISO mismatch fails before baseline/journal/capture
    def test_h_iso_mismatch_fails_before_camera_work(self):
        self.camera.iso = 640
        with self.assertRaises(RuntimeError):
            self._acquire(series_index=0)
        self._assert_no_artifacts()

    # I: aperture mismatch fails before baseline/journal/capture
    def test_i_aperture_mismatch_fails_before_camera_work(self):
        self.camera.aperture = 5.6
        with self.assertRaises(RuntimeError):
            self._acquire(series_index=0)
        self._assert_no_artifacts()

    # J: shutter mismatch fails before baseline/journal/capture
    def test_j_shutter_mismatch_fails_before_camera_work(self):
        self.camera.shutter_display = "20"
        with self.assertRaises(RuntimeError):
            self._acquire(series_index=0)
        self._assert_no_artifacts()

    # K: RAW+JPEG not enabled fails before baseline/journal/capture
    def test_k_raw_jpeg_disabled_fails_before_camera_work(self):
        self.camera.includes_raw = False
        with self.assertRaises(RuntimeError):
            self._acquire(series_index=0)
        self._assert_no_artifacts()

    # L: aware host clock called exactly once; the exact timestamp is
    # persisted in the final sidecar
    def test_l_aware_host_clock_called_once_and_persisted(self):
        stamp = T0 + timedelta(minutes=4)
        calls = []

        def host_clock():
            calls.append(1)
            return stamp

        destination = self._acquire(series_index=0, host_clock=host_clock)
        self.assertEqual(len(calls), 1)
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(sidecar["host_unix_ms"], int(stamp.timestamp() * 1000))

    # M: naive host clock result fails before capture
    def test_m_naive_host_clock_fails_before_capture(self):
        def host_clock():
            return datetime(2026, 8, 19, 11, 45, 0)

        with self.assertRaises(ValueError):
            self._acquire(series_index=0, host_clock=host_clock)
        self.assertEqual(self.camera.calls["capture"], 0)
        self.assertEqual(self._series_files(), [])
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )

    # N: non-datetime host clock result fails before capture
    def test_n_non_datetime_host_clock_fails_before_capture(self):
        def host_clock():
            return "2026-08-19T11:45:00.000+02:00"

        with self.assertRaises(ValueError):
            self._acquire(series_index=0, host_clock=host_clock)
        self.assertEqual(self.camera.calls["capture"], 0)
        self.assertEqual(self._series_files(), [])

    # Uncertain capture: exactly one capture, journal remains with the
    # exact series_index, nothing else; no recovery, manifest untouched
    def test_uncertain_capture_leaves_journal_with_series_index(self):
        self.camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with self.assertRaises(LumixCaptureUncertainError):
            self._acquire(series_index=3)
        self.assertEqual(self.camera.calls["capture"], 1)
        journal = read_capture_journal(
            self.root / "series" / CAPTURE_JOURNAL_FILENAME
        )
        self.assertEqual(journal["series_index"], 3)
        self.assertFalse(list(self.root.joinpath("series").glob("*.pending.json")))
        self.assertFalse(list(self.root.joinpath("series").glob("*.RW2")))
        self.assertFalse((self.root / "series" / "E2E0001.json").exists())
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )
        self.assertEqual(read_manifest(self.root)["inventory"], [])

    # Download failure: capture once, pending remains with the exact
    # series_index, journal removed, no final; no recovery
    def test_download_failure_leaves_pending_with_series_index(self):
        self.camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with self.assertRaises(PendingDownloadError):
            self._acquire(series_index=4, download_attempts=1)
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        pending = read_pending_provenance(
            self.root / "series" / "E2E0001.pending.json"
        )
        self.assertEqual(pending["series_index"], 4)
        self.assertFalse(list(self.root.joinpath("series").glob("*.RW2")))
        self.assertFalse((self.root / "series" / "E2E0001.json").exists())
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )
        self.assertEqual(read_manifest(self.root)["inventory"], [])

    # Finalization failure: download succeeds, RAW remains, pending
    # remains with the exact series_index, no valid final, no second
    # capture
    def test_finalization_failure_keeps_raw_and_pending(self):
        with mock.patch.object(
            lumix_acquire,
            "load_raw_frame",
            return_value=_FakeRawFrame(),
        ), mock.patch.object(
            lumix_acquire,
            "finalize_download_with_sidecar",
            side_effect=RuntimeError("final sidecar write failed"),
        ):
            with self.assertRaises(RuntimeError):
                acquire_series_slot(
                    self.camera,
                    root=self.root,
                    series_index=5,
                    settle_seconds=0,
                )
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertEqual(self.camera.calls["download_media"], 1)
        raw_files = list(self.root.joinpath("series").glob("*.RW2"))
        self.assertEqual(len(raw_files), 1)
        pending = read_pending_provenance(
            self.root / "series" / "E2E0001.pending.json"
        )
        self.assertEqual(pending["series_index"], 5)
        self.assertFalse((self.root / "series" / "E2E0001.json").exists())
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )
        self.assertEqual(read_manifest(self.root)["inventory"], [])

    # Success with the REAL register_frame(): the completed frame is
    # registered exactly once in the manifest inventory
    def test_success_registers_exactly_one_inventory_entry(self):
        destination = self._acquire(series_index=0)
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertEqual(self.camera.calls["download_media"], 1)
        self.assertTrue(destination.is_file())
        self.assertTrue(destination.with_suffix(".json").is_file())
        self.assertFalse(list(self.root.joinpath("series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self._assert_registered_success(destination, series_index=0)

    # Registration happens ONLY after finalization: at the moment
    # register_frame is called, the RAW and the final sidecar exist while
    # the pending provenance and the capture journal are already gone
    def test_registration_happens_after_finalization(self):
        real_register = lumix_acquire.register_frame
        observed = {}

        def registering(root, raw_path):
            raw_path = Path(raw_path)
            observed["raw"] = raw_path.is_file()
            observed["sidecar"] = raw_path.with_suffix(".json").is_file()
            observed["pending"] = raw_path.with_suffix(".pending.json").exists()
            observed["journal"] = (
                Path(root) / "series" / CAPTURE_JOURNAL_FILENAME
            ).exists()
            return real_register(root, raw_path)

        with mock.patch.object(
            lumix_acquire, "register_frame", side_effect=registering
        ):
            destination = self._acquire(series_index=0)
        self.assertTrue(observed["raw"])
        self.assertTrue(observed["sidecar"])
        self.assertFalse(observed["pending"])
        self.assertFalse(observed["journal"])
        self._assert_registered_success(destination, series_index=0)

    # Registration failure is post-capture: the manifest atomic write
    # fails ONLY for manifest.json (sidecar writes pass through), the
    # ExperimentError propagates, but the completed RAW + final sidecar
    # stay authoritative; the slot stays COMPLETE, the next-slot selector
    # skips it, and a manual register_frame repairs the inventory with
    # zero recapture
    def test_registration_failure_preserves_local_truth_and_no_recapture(self):
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(dst).name == "manifest.json":
                raise OSError("simulated manifest write failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=failing_replace):
            with self.assertRaises(ExperimentError):
                self._acquire(series_index=0)
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertEqual(self.camera.calls["download_media"], 1)
        destination = self.root / "series" / "E2E0001.RW2"
        self.assertTrue(destination.is_file())
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(sidecar["series_index"], 0)
        self.assertFalse(list(self.root.joinpath("series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        # Stale inventory: local RAW + final sidecar still make the slot
        # COMPLETE and the selector must not reselect it
        planned_start = datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )
        statuses = series_slot_status(self.root, now=planned_start)
        self.assertEqual(statuses[0]["status"], "COMPLETE")
        self.assertEqual(statuses[0]["series_index"], 0)
        selected = next_future_series_slot(self.root, now=planned_start)
        self.assertIsNotNone(selected)
        self.assertNotEqual(selected["series_index"], 0)
        self.assertEqual(selected["series_index"], 1)

        # Manual registration repair needs no capture
        register_frame(self.root, destination)
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertEqual(self.camera.calls["download_media"], 1)
        manifest = read_manifest(self.root)
        self.assertEqual(len(manifest["inventory"]), 1)
        entry = manifest["inventory"][0]
        self.assertEqual(entry["path"], "series/E2E0001.RW2")
        self.assertEqual(entry["host_unix_ms"], sidecar["host_unix_ms"])

    # register_frame() idempotency: a second registration of the same
    # completed frame neither duplicates the inventory nor recaptures
    def test_second_registration_is_idempotent(self):
        destination = self._acquire(series_index=0)
        register_frame(self.root, destination)
        manifest = read_manifest(self.root)
        self.assertEqual(len(manifest["inventory"]), 1)
        self.assertEqual(self.camera.calls["capture"], 1)
        self.assertEqual(self.camera.calls["download_media"], 1)


    # A symlinked ``series`` directory is rejected before camera, clock, or
    # capture work begins, even when it resolves to a valid external directory.
    def test_symlink_escape_rejected_before_any_work(self):
        external = Path(self.tmp.name) / "external-series"
        external.mkdir()
        series_dir = self.root / "series"
        series_dir.rmdir()
        try:
            os.symlink(str(external), str(series_dir), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        host_calls = []

        def host_clock():
            host_calls.append(1)
            return T0 + timedelta(minutes=4)

        with self.assertRaises(RuntimeError):
            self._acquire(series_index=0, host_clock=host_clock)
        self.assertEqual(self.camera.calls["capture"], 0)
        self.assertEqual(self.camera.calls["download_media"], 0)
        self.assertEqual(host_calls, [])
        self.assertEqual(list(external.iterdir()), [])
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )
        self.assertEqual(read_manifest(self.root)["inventory"], [])

    # Direct-child invariant: a series/ symlink pointing INSIDE the
    # experiment root (not a direct child) is rejected too, before any
    # camera/clock/capture work
    def test_resolved_series_must_be_direct_child_of_resolved_root(self):
        series_dir = self.root / "series"
        series_dir.rmdir()
        try:
            os.symlink(
                str(self.root / "reference"),
                str(series_dir),
                target_is_directory=True,
            )
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        host_calls = []

        def host_clock():
            host_calls.append(1)
            return T0 + timedelta(minutes=4)

        with self.assertRaises(RuntimeError):
            self._acquire(series_index=0, host_clock=host_clock)
        self.assertEqual(self.camera.calls["capture"], 0)
        self.assertEqual(self.camera.calls["download_media"], 0)
        self.assertEqual(host_calls, [])
        self.assertEqual(
            (self.root / "manifest.json").read_bytes(),
            self.manifest_before,
        )
        self.assertEqual(read_manifest(self.root)["inventory"], [])


@unittest.skipIf(lumix_acquire is None, "tools not available")
class RunSeriesTests(unittest.TestCase):
    """Verify the normal select → wait → acquire loop on the frozen timeline.

    Focused mocks protect orchestration order, while real experiment primitives
    verify that completed and missed slots are skipped and overruns do not shift
    later deadlines.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"

    def _make_planned(self, start_delay_minutes=5):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=180,
            step_minutes=10,
            start_delay_minutes=start_delay_minutes,
        )

    # Basic composition: select slot 3 -> wait on its planned_time ->
    # acquire with series_index 3, then the loop re-selects and ends
    def test_basic_composition_select_wait_acquire(self):
        slot = _entry(3, "FUTURE")
        clock_calls = []

        def clock():
            clock_calls.append(1)
            return T0

        def sleeper(seconds):
            pass

        with mock.patch.object(
            lumix_acquire,
            "next_future_series_slot",
            side_effect=[slot, None],
        ) as selector, mock.patch.object(
            lumix_acquire, "wait_until_planned_time"
        ) as waiter, mock.patch.object(
            lumix_acquire, "acquire_series_slot"
        ) as acquirer:
            result = run_series(
                None,
                root=self.root,
                clock=clock,
                sleep=sleeper,
            )
        self.assertIsNone(result)
        self.assertEqual(selector.call_args_list, [
            mock.call(self.root, now=T0),
            mock.call(self.root, now=T0),
        ])
        waiter.assert_called_once_with(
            slot["planned_time"],
            clock=clock,
            sleep=sleeper,
        )
        acquirer.assert_called_once_with(
            None,
            root=self.root,
            series_index=3,
            host_clock=clock,
            settle_seconds=None,
            poll_interval=2.0,
            discovery_timeout=30.0,
            download_attempts=3,
        )

    # Once selected, a slot is not reclassified between waiting and capture;
    # orchestration remains select → wait → acquire → select.
    def test_selected_slot_not_reclassified_between_wait_and_capture(self):
        slot = _entry(3, "FUTURE")
        order = []
        select_count = {"value": 0}

        def selector(root, *, now):
            order.append("select")
            select_count["value"] += 1
            return slot if select_count["value"] == 1 else None

        with mock.patch.object(
            lumix_acquire, "next_future_series_slot", side_effect=selector
        ), mock.patch.object(
            lumix_acquire,
            "wait_until_planned_time",
            side_effect=lambda *args, **kwargs: order.append("wait"),
        ), mock.patch.object(
            lumix_acquire,
            "acquire_series_slot",
            side_effect=lambda *args, **kwargs: order.append("acquire"),
        ) as acquirer:
            run_series(None, root=self.root, clock=lambda: T0, sleep=lambda s: None)
        self.assertEqual(order, ["select", "wait", "acquire", "select"])
        self.assertEqual(acquirer.call_args.kwargs["series_index"], 3)

    # Sequential slots wait on their own absolute deadlines rather than on
    # delays accumulated from the previous acquisition.
    def test_multiple_normal_slots(self):
        slot0 = _entry(0, "FUTURE")
        slot1 = _entry(1, "FUTURE")
        deadlines = []
        acquired = []
        with mock.patch.object(
            lumix_acquire,
            "next_future_series_slot",
            side_effect=[slot0, slot1, None],
        ), mock.patch.object(
            lumix_acquire,
            "wait_until_planned_time",
            side_effect=lambda planned, **kwargs: deadlines.append(planned),
        ), mock.patch.object(
            lumix_acquire,
            "acquire_series_slot",
            side_effect=lambda camera, **kwargs: acquired.append(
                kwargs["series_index"]
            ),
        ):
            result = run_series(
                None, root=self.root, clock=lambda: T0, sleep=lambda s: None
            )
        self.assertIsNone(result)
        self.assertEqual(
            deadlines, [slot0["planned_time"], slot1["planned_time"]]
        )
        self.assertEqual(acquired, [0, 1])

    # Real status: slot 0 COMPLETE and slot 1 MISSED are skipped; only
    # the FUTURE slot 2 is acquired
    def test_complete_and_missed_skipped_real_status(self):
        self._make_planned()
        camera = AcquireCamera()
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            acquire_series_slot(
                camera, root=self.root, series_index=0, settle_seconds=0
            )
        planned_start = datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )
        slot2_time = planned_start + timedelta(minutes=20)
        values = iter(
            [
                planned_start + timedelta(minutes=13),
                slot2_time,
                slot2_time,
                planned_start + timedelta(minutes=181),
            ]
        )

        def clock():
            return next(values)

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            lumix_acquire,
            "acquire_series_slot",
            wraps=lumix_acquire.acquire_series_slot,
        ) as acquirer:
            result = run_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=lambda s: None,
                settle_seconds=0,
            )
        self.assertIsNone(result)
        indices = [call.kwargs["series_index"] for call in acquirer.call_args_list]
        self.assertEqual(indices, [2])
        self.assertEqual(camera.calls["capture"], 2)

    # After an overrun, elapsed empty slots are skipped and the next future
    # slot keeps its original deadline; completion time never becomes a new origin.
    def test_overrun_selects_next_future_never_missed(self):
        self._make_planned()
        camera = AcquireCamera()
        planned_start = datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )
        slot3_time = planned_start + timedelta(minutes=30)
        values = iter(
            [
                planned_start + timedelta(minutes=23),
                slot3_time,
                slot3_time,
                planned_start + timedelta(minutes=181),
            ]
        )

        def clock():
            return next(values)

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            lumix_acquire,
            "acquire_series_slot",
            wraps=lumix_acquire.acquire_series_slot,
        ) as acquirer:
            result = run_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=lambda s: None,
                settle_seconds=0,
            )
        self.assertIsNone(result)
        indices = [call.kwargs["series_index"] for call in acquirer.call_args_list]
        self.assertEqual(indices, [3])
        self.assertEqual(camera.calls["capture"], 1)

    # Unresolved durable provenance blocks the loop before any wait or new
    # physical capture can occur.
    def test_unresolved_stops_loop_before_wait_and_capture(self):
        self._make_planned()
        camera = AcquireCamera()
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(LumixCaptureUncertainError):
                acquire_series_slot(
                    camera, root=self.root, series_index=0, settle_seconds=0
                )
        with mock.patch.object(
            lumix_acquire, "wait_until_planned_time"
        ) as waiter, mock.patch.object(
            lumix_acquire, "acquire_series_slot"
        ) as acquirer:
            with self.assertRaises(RuntimeError):
                run_series(
                    camera,
                    root=self.root,
                    clock=lambda: T0,
                    sleep=lambda s: None,
                )
        waiter.assert_not_called()
        acquirer.assert_not_called()
        self.assertEqual(camera.calls["capture"], 1)

    # No FUTURE slot -> run_series returns None with no wait/acquisition
    def test_no_future_returns_none(self):
        with mock.patch.object(
            lumix_acquire, "next_future_series_slot", return_value=None
        ) as selector, mock.patch.object(
            lumix_acquire, "wait_until_planned_time"
        ) as waiter, mock.patch.object(
            lumix_acquire, "acquire_series_slot"
        ) as acquirer:
            result = run_series(
                None, root=self.root, clock=lambda: T0, sleep=lambda s: None
            )
        self.assertIsNone(result)
        selector.assert_called_once()
        waiter.assert_not_called()
        acquirer.assert_not_called()

    # An acquisition failure propagates and stops the loop: no other
    # slot is selected, no second acquisition attempt
    def test_acquisition_failure_stops_loop(self):
        slot0 = _entry(0, "FUTURE")
        with mock.patch.object(
            lumix_acquire,
            "next_future_series_slot",
            side_effect=[slot0, None],
        ) as selector, mock.patch.object(
            lumix_acquire, "wait_until_planned_time"
        ) as waiter, mock.patch.object(
            lumix_acquire,
            "acquire_series_slot",
            side_effect=RuntimeError("simulated acquisition failure"),
        ) as acquirer:
            with self.assertRaisesRegex(
                RuntimeError, "simulated acquisition failure"
            ):
                run_series(
                    None, root=self.root, clock=lambda: T0, sleep=lambda s: None
                )
        selector.assert_called_once()
        waiter.assert_called_once()
        acquirer.assert_called_once()

    # A waiting failure propagates and stops the loop: no acquisition,
    # no further selection
    def test_wait_failure_stops_loop(self):
        slot0 = _entry(0, "FUTURE")
        with mock.patch.object(
            lumix_acquire,
            "next_future_series_slot",
            side_effect=[slot0, None],
        ) as selector, mock.patch.object(
            lumix_acquire,
            "wait_until_planned_time",
            side_effect=RuntimeError("simulated wait failure"),
        ) as waiter, mock.patch.object(
            lumix_acquire, "acquire_series_slot"
        ) as acquirer:
            with self.assertRaisesRegex(RuntimeError, "simulated wait failure"):
                run_series(
                    None, root=self.root, clock=lambda: T0, sleep=lambda s: None
                )
        selector.assert_called_once()
        waiter.assert_called_once()
        acquirer.assert_not_called()

    # The same injected clock callable is used for the scheduler
    # snapshot, the waiting clock and the acquisition host clock
    def test_same_clock_instance_propagated(self):
        slot0 = _entry(0, "FUTURE")

        def clock():
            return T0

        with mock.patch.object(
            lumix_acquire,
            "next_future_series_slot",
            side_effect=[slot0, None],
        ), mock.patch.object(
            lumix_acquire, "wait_until_planned_time"
        ) as waiter, mock.patch.object(
            lumix_acquire, "acquire_series_slot"
        ) as acquirer:
            run_series(
                None, root=self.root, clock=clock, sleep=lambda s: None
            )
        self.assertIs(waiter.call_args.kwargs["clock"], clock)
        self.assertIs(acquirer.call_args.kwargs["host_clock"], clock)


@unittest.skipIf(lumix_acquire is None, "tools not available")
class IntegratedSeriesSessionTests(unittest.TestCase):
    """Exercise complete offline multi-slot sessions through the production stack.

    A deterministic clock and processing-aware camera prove that scheduling
    remains tied to the original absolute plan rather than accumulating delay
    from previous acquisitions.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"

    def _make_planned(self, acquisition_minutes=3, step_minutes=1,
                      start_delay_minutes=5):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=acquisition_minutes,
            step_minutes=step_minutes,
            start_delay_minutes=start_delay_minutes,
        )
        return datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )

    def _sidecars_sorted_by_host(self):
        return sorted(
            (self.root / "series").glob("*.json"),
            key=lambda path: read_raw_sidecar(path)["host_unix_ms"],
        )

    def test_normal_multi_slot_session_no_drift(self):
        planned_start = self._make_planned(3, 1, 5)
        clock = MutableClock(planned_start - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            result = run_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=clock.sleep,
                settle_seconds=0,
            )
        self.assertIsNone(result)
        self.assertEqual(camera.calls["capture"], 4)
        self.assertEqual(camera.calls["download_media"], 4)

        raws = list((self.root / "series").glob("*.RW2"))
        sidecars = list((self.root / "series").glob("*.json"))
        self.assertEqual(len(raws), 4)
        self.assertEqual(len(sidecars), 4)
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )

        ordered = self._sidecars_sorted_by_host()
        indices = [read_raw_sidecar(s)["series_index"] for s in ordered]
        self.assertEqual(indices, [0, 1, 2, 3])

        manifest = read_manifest(self.root)
        self.assertEqual(len(manifest["inventory"]), 4)
        self.assertEqual(
            {entry["path"] for entry in manifest["inventory"]},
            {f"series/{path.name}" for path in raws},
        )

        self.assertEqual(len(clock.sleep_calls), 4)
        for got, want in zip(clock.sleep_calls, [30, 43, 43, 43]):
            self.assertAlmostEqual(got, want, delta=1e-6)

        for i, sidecar in enumerate(ordered):
            expected_ms = int(
                (planned_start + timedelta(seconds=60 * i)).timestamp() * 1000
            )
            self.assertEqual(
                read_raw_sidecar(sidecar)["host_unix_ms"], expected_ms
            )

        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses], ["COMPLETE"] * 4
        )
        self.assertEqual(
            [entry["series_index"] for entry in statuses], [0, 1, 2, 3]
        )

    def test_overrun_resumes_at_next_future_slot(self):
        planned_start = self._make_planned(3, 1, 5)
        clock = MutableClock(planned_start - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=130)
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            result = run_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=clock.sleep,
                settle_seconds=0,
            )
        self.assertIsNone(result)
        self.assertEqual(camera.calls["capture"], 2)
        self.assertEqual(camera.calls["download_media"], 2)

        raws = list((self.root / "series").glob("*.RW2"))
        sidecars = list((self.root / "series").glob("*.json"))
        self.assertEqual(len(raws), 2)
        self.assertEqual(len(sidecars), 2)
        indices = sorted(read_raw_sidecar(s)["series_index"] for s in sidecars)
        self.assertEqual(indices, [0, 3])
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )

        manifest = read_manifest(self.root)
        self.assertEqual(len(manifest["inventory"]), 2)

        self.assertEqual(len(clock.sleep_calls), 2)
        self.assertAlmostEqual(clock.sleep_calls[0], 30, delta=1e-6)
        self.assertAlmostEqual(clock.sleep_calls[1], 50, delta=1e-6)

        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "COMPLETE"],
        )
        self.assertEqual(
            [entry["series_index"] for entry in statuses], [0, 1, 2, 3]
        )


@unittest.skipIf(lumix_acquire is None, "tools not available")
class ResumePolicyTests(unittest.TestCase):
    """Verify read-only resume selection on an already frozen series timeline.

    Inspection performs no writes, camera work, replanning, recovery, or
    recapture. Completed and missed slots remain historical facts, while only
    future slots are eligible for continuation.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"

    def _make_planned(self, acquisition_minutes=4, step_minutes=1,
                      start_delay_minutes=5):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=acquisition_minutes,
            step_minutes=step_minutes,
            start_delay_minutes=start_delay_minutes,
        )
        manifest = read_manifest(self.root)
        self.planned_start = datetime.fromisoformat(
            manifest["series_plan"]["planned_start"]
        )
        self.interval_seconds = manifest["series_plan"]["interval_seconds"]
        self.requested_count = manifest["series_plan"]["requested_count"]
        self.experiment_id = manifest["experiment_id"]
        return self.planned_start

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _acquire_real(self, series_index, camera, **kwargs):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            acquire_series_slot(
                camera,
                root=self.root,
                series_index=series_index,
                settle_seconds=0,
                **kwargs,
            )

    def _assert_frozen_plan_unchanged(self):
        manifest = read_manifest(self.root)
        self.assertEqual(manifest["experiment_id"], self.experiment_id)
        self.assertEqual(
            datetime.fromisoformat(manifest["series_plan"]["planned_start"]),
            self.planned_start,
        )
        self.assertEqual(
            manifest["series_plan"]["interval_seconds"], self.interval_seconds
        )
        self.assertEqual(
            manifest["series_plan"]["requested_count"], self.requested_count
        )

    def _assert_readonly_inspection(self, camera, snapshot_before):
        self.assertEqual(self._snapshot_bytes(), snapshot_before)
        self.assertEqual(dict(camera.calls), {"capture": 1, "download_media": 1})
        self._assert_frozen_plan_unchanged()
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_restart_with_complete_missed_future(self):
        T = self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        self._acquire_real(0, camera)
        restart = T + timedelta(seconds=150)
        snapshot = self._snapshot_bytes()
        with mock.patch(
            "lumix_g7.experiment.plan_series",
            side_effect=AssertionError("plan_series must not be called"),
        ):
            statuses = series_slot_status(self.root, now=restart)
            selected = next_future_series_slot(self.root, now=restart)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "FUTURE", "FUTURE"],
        )
        self.assertEqual(
            [entry["series_index"] for entry in statuses], [0, 1, 2, 3, 4]
        )
        self.assertIsNotNone(selected)
        self.assertEqual(selected["series_index"], 3)
        self.assertEqual(
            selected["planned_time"], T + timedelta(seconds=180)
        )
        self._assert_readonly_inspection(camera, snapshot)

    def test_restart_before_next_slot_does_not_shift(self):
        T = self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        self._acquire_real(0, camera)
        restart = T + timedelta(seconds=30)
        snapshot = self._snapshot_bytes()
        statuses = series_slot_status(self.root, now=restart)
        self.assertEqual(statuses[0]["status"], "COMPLETE")
        self.assertEqual(statuses[1]["status"], "FUTURE")
        selected = next_future_series_slot(self.root, now=restart)
        self.assertEqual(selected["series_index"], 1)
        self.assertEqual(
            selected["planned_time"], T + timedelta(seconds=60)
        )
        self._assert_readonly_inspection(camera, snapshot)

    def test_restart_after_multiple_missed_selects_slot_four(self):
        T = self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        self._acquire_real(0, camera)
        restart = T + timedelta(seconds=210)
        snapshot = self._snapshot_bytes()
        statuses = series_slot_status(self.root, now=restart)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "MISSED", "FUTURE"],
        )
        selected = next_future_series_slot(self.root, now=restart)
        self.assertIsNotNone(selected)
        self.assertEqual(selected["series_index"], 4)
        self.assertNotIn(selected["series_index"], [1, 2, 3])
        self.assertEqual(
            selected["planned_time"], T + timedelta(seconds=240)
        )
        self._assert_readonly_inspection(camera, snapshot)

    def test_restart_after_end_of_plan_returns_none(self):
        T = self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        self._acquire_real(0, camera)
        restart = T + timedelta(seconds=300)
        snapshot = self._snapshot_bytes()
        statuses = series_slot_status(self.root, now=restart)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "MISSED", "MISSED"],
        )
        self.assertIsNone(
            next_future_series_slot(self.root, now=restart)
        )
        self._assert_readonly_inspection(camera, snapshot)

    def test_unresolved_journal_blocks_resume_policy(self):
        self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(LumixCaptureUncertainError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=1,
                    settle_seconds=0,
                )
        journal_path = self.root / "series" / CAPTURE_JOURNAL_FILENAME
        journal_before = journal_path.read_bytes()
        snapshot = self._snapshot_bytes()
        statuses = series_slot_status(self.root, now=self.planned_start)
        self.assertEqual(statuses[1]["status"], "UNRESOLVED")
        with self.assertRaises(RuntimeError):
            next_future_series_slot(self.root, now=self.planned_start)
        self.assertEqual(journal_path.read_bytes(), journal_before)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 1, "download_media": 0})
        self.assertFalse(list(self.root.joinpath("series").glob("*.pending.json")))

    def test_unresolved_pending_blocks_resume_policy(self):
        self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=1,
                    settle_seconds=0,
                    download_attempts=1,
                )
        pending_path = self.root / "series" / "E2E0001.pending.json"
        pending_before = pending_path.read_bytes()
        snapshot = self._snapshot_bytes()
        statuses = series_slot_status(self.root, now=self.planned_start)
        self.assertEqual(statuses[1]["status"], "UNRESOLVED")
        with self.assertRaises(RuntimeError):
            next_future_series_slot(self.root, now=self.planned_start)
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 1, "download_media": 1})
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )

    def test_stale_inventory_keeps_complete_local_truth(self):
        T = self._make_planned(4, 1, 5)
        camera = AcquireCamera()
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(dst).name == "manifest.json":
                raise OSError("simulated manifest write failure")
            return real_replace(src, dst)

        with mock.patch(
            "os.replace", side_effect=failing_replace
        ), mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(ExperimentError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=0,
                    settle_seconds=0,
                )
        self.assertTrue((self.root / "series" / "E2E0001.RW2").is_file())
        self.assertTrue((self.root / "series" / "E2E0001.json").is_file())
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        restart = T + timedelta(seconds=30)
        snapshot = self._snapshot_bytes()
        statuses = series_slot_status(self.root, now=restart)
        self.assertEqual(statuses[0]["status"], "COMPLETE")
        selected = next_future_series_slot(self.root, now=restart)
        self.assertEqual(selected["series_index"], 1)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 1, "download_media": 1})
        self.assertEqual(read_manifest(self.root)["inventory"], [])


@unittest.skipIf(lumix_acquire is None, "tools not available")
class ResumeContinuationTests(unittest.TestCase):
    """Verify continuation of an interrupted experiment on its original timeline.

    Restarting later must continue from the first future slot, preserve every
    original planned deadline, and never recapture completed or missed slots.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"

    def _make_planned(self, acquisition_minutes, step_minutes=1,
                      start_delay_minutes=5):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=acquisition_minutes,
            step_minutes=step_minutes,
            start_delay_minutes=start_delay_minutes,
        )
        manifest = read_manifest(self.root)
        return (
            datetime.fromisoformat(manifest["series_plan"]["planned_start"]),
            manifest["series_plan"]["interval_seconds"],
            manifest["series_plan"]["requested_count"],
            manifest["experiment_id"],
        )

    def _acquire_slot_zero(self, camera, clock):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            acquire_series_slot(
                camera,
                root=self.root,
                series_index=0,
                host_clock=clock,
                settle_seconds=0,
            )

    def _resume(self, clock, camera, *, resume_statuses_at, **kwargs):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch(
            "lumix_g7.experiment.plan_series",
            side_effect=AssertionError("plan_series must not be called"),
        ):
            pre = series_slot_status(self.root, now=resume_statuses_at)
            result = run_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=clock.sleep,
                settle_seconds=0,
                **kwargs,
            )
        return pre, result

    def _sidecars_sorted_by_host(self):
        return sorted(
            (self.root / "series").glob("*.json"),
            key=lambda path: read_raw_sidecar(path)["host_unix_ms"],
        )

    def _assert_plan_frozen(self, expected):
        planned_start, interval, count, experiment_id = expected
        manifest = read_manifest(self.root)
        self.assertEqual(manifest["experiment_id"], experiment_id)
        self.assertEqual(
            datetime.fromisoformat(manifest["series_plan"]["planned_start"]),
            planned_start,
        )
        self.assertEqual(
            manifest["series_plan"]["interval_seconds"], interval
        )
        self.assertEqual(
            manifest["series_plan"]["requested_count"], count
        )

    def test_short_interruption_continues_without_missed(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        self._acquire_slot_zero(camera, clock)
        slot0_host_before = read_raw_sidecar(
            self.root / "series" / "E2E0001.json"
        )["host_unix_ms"]
        self.assertEqual(slot0_host_before, int((T - timedelta(seconds=30)).timestamp() * 1000))

        restart = T + timedelta(seconds=30)
        clock.advance(
            (restart - clock.current).total_seconds()
        )
        calls_before = dict(camera.calls)
        pre, result = self._resume(clock, camera, resume_statuses_at=restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["COMPLETE", "FUTURE", "FUTURE", "FUTURE"],
        )
        self.assertIsNone(result)

        self.assertEqual(
            {key: camera.calls[key] - calls_before[key]
             for key in ("capture", "download_media")},
            {"capture": 3, "download_media": 3},
        )
        self.assertEqual(
            [round(s, 6) for s in clock.sleep_calls], [30.0, 43.0, 43.0]
        )

        ordered = self._sidecars_sorted_by_host()
        self.assertEqual(
            [read_raw_sidecar(s)["series_index"] for s in ordered],
            [0, 1, 2, 3],
        )
        for i, sidecar in enumerate(ordered):
            expected_ms = int(
                (T + timedelta(seconds=60 * i)).timestamp() * 1000
            )
            if i == 0:
                self.assertEqual(
                    read_raw_sidecar(sidecar)["host_unix_ms"],
                    slot0_host_before,
                )
            else:
                self.assertEqual(
                    read_raw_sidecar(sidecar)["host_unix_ms"], expected_ms
                )

        raws = list((self.root / "series").glob("*.RW2"))
        sidecars = list((self.root / "series").glob("*.json"))
        self.assertEqual(len(raws), 4)
        self.assertEqual(len(sidecars), 4)
        self.assertEqual(len(read_manifest(self.root)["inventory"]), 4)
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses], ["COMPLETE"] * 4
        )
        self._assert_plan_frozen(plan)

    def test_restart_after_multiple_missed_preserves_deadlines(self):
        plan = self._make_planned(4, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        self._acquire_slot_zero(camera, clock)

        restart = T + timedelta(seconds=210)
        clock.advance((restart - clock.current).total_seconds())
        calls_before = dict(camera.calls)
        pre, result = self._resume(clock, camera, resume_statuses_at=restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["COMPLETE", "MISSED", "MISSED", "MISSED", "FUTURE"],
        )
        self.assertIsNone(result)

        self.assertEqual(
            {key: camera.calls[key] - calls_before[key]
             for key in ("capture", "download_media")},
            {"capture": 1, "download_media": 1},
        )
        self.assertEqual([round(s, 6) for s in clock.sleep_calls], [30.0])

        raws = list((self.root / "series").glob("*.RW2"))
        sidecars = list((self.root / "series").glob("*.json"))
        self.assertEqual(len(raws), 2)
        self.assertEqual(len(sidecars), 2)
        self.assertEqual(len(read_manifest(self.root)["inventory"]), 2)

        ordered = self._sidecars_sorted_by_host()
        self.assertEqual(
            [read_raw_sidecar(s)["series_index"] for s in ordered], [0, 4]
        )
        slot4_ms = int((T + timedelta(seconds=240)).timestamp() * 1000)
        self.assertEqual(
            read_raw_sidecar(ordered[1])["host_unix_ms"], slot4_ms
        )
        self.assertNotEqual(
            read_raw_sidecar(ordered[1])["host_unix_ms"],
            int((restart + timedelta(seconds=60)).timestamp() * 1000),
        )

        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "MISSED", "COMPLETE"],
        )
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self._assert_plan_frozen(plan)

    def test_restart_after_end_of_plan_does_nothing(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        self._acquire_slot_zero(camera, clock)

        restart = T + timedelta(seconds=300)
        clock.advance((restart - clock.current).total_seconds())
        calls_before = dict(camera.calls)
        pre, result = self._resume(clock, camera, resume_statuses_at=restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["COMPLETE", "MISSED", "MISSED", "MISSED"],
        )
        self.assertIsNone(result)

        self.assertEqual(
            {key: camera.calls[key] - calls_before[key]
             for key in ("capture", "download_media")},
            {"capture": 0, "download_media": 0},
        )
        self.assertEqual(clock.sleep_calls, [])
        raws = list((self.root / "series").glob("*.RW2"))
        sidecars = list((self.root / "series").glob("*.json"))
        self.assertEqual(len(raws), 1)
        self.assertEqual(len(sidecars), 1)
        self._assert_plan_frozen(plan)

    def test_stale_inventory_does_not_recapture_complete_slot(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(dst).name == "manifest.json":
                raise OSError("simulated manifest write failure")
            return real_replace(src, dst)

        with mock.patch(
            "os.replace", side_effect=failing_replace
        ), mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(ExperimentError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=0,
                    host_clock=clock,
                    settle_seconds=0,
                )
        self.assertTrue((self.root / "series" / "E2E0001.RW2").is_file())
        self.assertTrue((self.root / "series" / "E2E0001.json").is_file())
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        restart = T + timedelta(seconds=30)
        clock.advance((restart - clock.current).total_seconds())
        calls_before = dict(camera.calls)
        pre, result = self._resume(clock, camera, resume_statuses_at=restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["COMPLETE", "FUTURE", "FUTURE", "FUTURE"],
        )
        self.assertIsNone(result)

        self.assertEqual(
            {key: camera.calls[key] - calls_before[key]
             for key in ("capture", "download_media")},
            {"capture": 3, "download_media": 3},
        )
        self.assertEqual(
            [round(s, 6) for s in clock.sleep_calls],
            [30.0, 43.0, 43.0],
        )
        ordered = self._sidecars_sorted_by_host()
        self.assertEqual(
            [read_raw_sidecar(s)["series_index"] for s in ordered],
            [0, 1, 2, 3],
        )
        for i, sidecar in enumerate(ordered):
            if i == 0:
                continue
            expected_ms = int(
                (T + timedelta(seconds=60 * i)).timestamp() * 1000
            )
            self.assertEqual(
                read_raw_sidecar(sidecar)["host_unix_ms"], expected_ms
            )
        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses], ["COMPLETE"] * 4
        )
        self.assertEqual(
            [entry["path"] for entry in read_manifest(self.root)["inventory"]],
            ["series/E2E0002.RW2", "series/E2E0003.RW2", "series/E2E0004.RW2"],
        )
        self._assert_plan_frozen(plan)


class SimulatedProcessStop(Exception):
    """Test-only exception modelling a hard process stop before any durable
    capture-attempt provenance is written."""


@unittest.skipIf(lumix_acquire is None, "tools not available")
class RestartBoundaryTests(unittest.TestCase):
    """Verify restart behavior when a process stops before capture provenance exists.

    A stop during waiting or immediately before acquisition leaves no durable
    capture evidence. Once that slot's planned time passes, it is therefore
    derived as ``MISSED``; by contrast, a post-journal uncertain capture is
    ``UNRESOLVED`` because durable evidence exists.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"

    def _make_planned(self, acquisition_minutes, step_minutes=1,
                      start_delay_minutes=5):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=acquisition_minutes,
            step_minutes=step_minutes,
            start_delay_minutes=start_delay_minutes,
        )
        manifest = read_manifest(self.root)
        return (
            datetime.fromisoformat(manifest["series_plan"]["planned_start"]),
            manifest["series_plan"]["interval_seconds"],
            manifest["series_plan"]["requested_count"],
            manifest["experiment_id"],
        )

    def _plan_frozen(self, plan):
        T, interval, count, experiment_id = plan
        manifest = read_manifest(self.root)
        self.assertEqual(manifest["experiment_id"], experiment_id)
        self.assertEqual(
            datetime.fromisoformat(manifest["series_plan"]["planned_start"]), T
        )
        self.assertEqual(
            manifest["series_plan"]["interval_seconds"], interval
        )
        self.assertEqual(manifest["series_plan"]["requested_count"], count)

    def _no_provenance(self):
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))
        self.assertFalse(list((self.root / "series").glob("*.RW2")))
        self.assertFalse(list((self.root / "series").glob("*.json")))

    def _acquire_real(self, series_index, camera, clock):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            acquire_series_slot(
                camera,
                root=self.root,
                series_index=series_index,
                host_clock=clock,
                settle_seconds=0,
            )

    def _resume(self, clock, camera, restart):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch(
            "lumix_g7.experiment.plan_series",
            side_effect=AssertionError("plan_series must not be called"),
        ):
            pre = series_slot_status(self.root, now=restart)
            result = run_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=clock.sleep,
                settle_seconds=0,
            )
        return pre, result

    def _sidecars(self):
        return sorted(
            (self.root / "series").glob("*.json"),
            key=lambda path: read_raw_sidecar(path)["host_unix_ms"],
        )

    def test_interruption_during_wait_then_restart(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)

        def interrupted_sleep(seconds):
            raise SimulatedProcessStop()

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(SimulatedProcessStop):
                run_series(
                    camera,
                    root=self.root,
                    clock=clock,
                    sleep=interrupted_sleep,
                    settle_seconds=0,
                )

        self.assertEqual(camera.calls["capture"], 0)
        self.assertEqual(camera.calls["download_media"], 0)
        self._no_provenance()
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        restart = T + timedelta(seconds=30)
        clock2 = MutableClock(restart)
        camera2 = ProcessingAcquireCamera(clock2, processing_seconds=17)
        pre, result = self._resume(clock2, camera2, restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["MISSED", "FUTURE", "FUTURE", "FUTURE"],
        )
        self.assertIsNone(result)
        self.assertEqual(camera2.calls["capture"], 3)
        self.assertEqual(camera2.calls["download_media"], 3)
        self.assertEqual(
            [round(s, 6) for s in clock2.sleep_calls], [30.0, 43.0, 43.0]
        )

        ordered = self._sidecars()
        self.assertEqual(
            [read_raw_sidecar(s)["series_index"] for s in ordered], [1, 2, 3]
        )
        for i, sidecar in enumerate(ordered, start=1):
            expected_ms = int(
                (T + timedelta(seconds=60 * i)).timestamp() * 1000
            )
            self.assertEqual(
                read_raw_sidecar(sidecar)["host_unix_ms"], expected_ms
            )
            self.assertNotEqual(
                read_raw_sidecar(sidecar)["host_unix_ms"],
                int((restart + timedelta(seconds=60 * (i - 1))).timestamp() * 1000),
            )

        statuses = series_slot_status(self.root, now=clock2.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["MISSED", "COMPLETE", "COMPLETE", "COMPLETE"],
        )
        self._plan_frozen(plan)

    def test_stop_at_acquire_boundary_then_restart(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            lumix_acquire,
            "acquire_series_slot",
            side_effect=SimulatedProcessStop(),
        ):
            with self.assertRaises(SimulatedProcessStop):
                run_series(
                    camera,
                    root=self.root,
                    clock=clock,
                    sleep=clock.sleep,
                    settle_seconds=0,
                )

        self.assertEqual(camera.calls["capture"], 0)
        self.assertEqual(camera.calls["download_media"], 0)
        self.assertEqual(clock.current, T)
        self.assertEqual([round(s, 6) for s in clock.sleep_calls], [30.0])
        self._no_provenance()
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        restart = T + timedelta(seconds=30)
        pre = series_slot_status(self.root, now=restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["MISSED", "FUTURE", "FUTURE", "FUTURE"],
        )
        selected = next_future_series_slot(self.root, now=restart)
        self.assertEqual(selected["series_index"], 1)
        self.assertEqual(
            selected["planned_time"], T + timedelta(seconds=60)
        )

        clock2 = MutableClock(restart)
        camera2 = ProcessingAcquireCamera(clock2, processing_seconds=17)
        pre2, result = self._resume(clock2, camera2, restart)
        self.assertEqual(pre2, pre)
        self.assertIsNone(result)
        self.assertEqual(camera2.calls["capture"], 3)
        self.assertEqual(camera2.calls["download_media"], 3)
        statuses = series_slot_status(self.root, now=clock2.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["MISSED", "COMPLETE", "COMPLETE", "COMPLETE"],
        )
        self._plan_frozen(plan)

    def test_multiple_deadlines_pass_during_downtime(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        self._acquire_real(0, camera, clock)
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["path"], "series/E2E0001.RW2")
        self.assertEqual(
            inventory[0]["host_unix_ms"],
            read_raw_sidecar(self.root / "series" / "E2E0001.json")[
                "host_unix_ms"
            ],
        )

        clock.advance((T + timedelta(seconds=10) - clock.current).total_seconds())
        with mock.patch.object(
            lumix_acquire, "acquire_series_slot",
            side_effect=SimulatedProcessStop(),
        ):
            with self.assertRaises(SimulatedProcessStop):
                run_series(
                    camera,
                    root=self.root,
                    clock=clock,
                    sleep=clock.sleep,
                    settle_seconds=0,
                )
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))
        self.assertEqual(len(list((self.root / "series").glob("*.RW2"))), 1)
        self.assertEqual(len(read_manifest(self.root)["inventory"]), 1)

        restart = T + timedelta(seconds=150)
        clock.advance((restart - clock.current).total_seconds())
        calls_before = dict(camera.calls)
        pre, result = self._resume(clock, camera, restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["COMPLETE", "MISSED", "MISSED", "FUTURE"],
        )
        self.assertIsNone(result)
        delta = {
            key: camera.calls[key] - calls_before[key]
            for key in ("capture", "download_media")
        }
        self.assertEqual(delta, {"capture": 1, "download_media": 1})
        self.assertEqual(
            [round(s, 6) for s in clock.sleep_calls], [50.0, 30.0]
        )

        ordered = self._sidecars()
        self.assertEqual(
            [read_raw_sidecar(s)["series_index"] for s in ordered], [0, 3]
        )
        slot3_ms = int((T + timedelta(seconds=180)).timestamp() * 1000)
        self.assertEqual(
            read_raw_sidecar(ordered[1])["host_unix_ms"], slot3_ms
        )
        self.assertNotEqual(
            read_raw_sidecar(ordered[1])["host_unix_ms"],
            int((restart + timedelta(seconds=60)).timestamp() * 1000),
        )
        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "COMPLETE"],
        )
        self._plan_frozen(plan)

    def test_restart_after_end_of_plan_after_precapture_stop(self):
        plan = self._make_planned(3, 1, 5)
        T = plan[0]
        clock = MutableClock(T - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)
        self._acquire_real(0, camera, clock)

        clock.advance((T + timedelta(seconds=10) - clock.current).total_seconds())
        with mock.patch.object(
            lumix_acquire, "acquire_series_slot",
            side_effect=SimulatedProcessStop(),
        ):
            with self.assertRaises(SimulatedProcessStop):
                run_series(
                    camera,
                    root=self.root,
                    clock=clock,
                    sleep=clock.sleep,
                    settle_seconds=0,
                )
        self.assertFalse(
            (self.root / "series" / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertFalse(list((self.root / "series").glob("*.pending.json")))

        restart = T + timedelta(seconds=300)
        clock.advance((restart - clock.current).total_seconds())
        calls_before = dict(camera.calls)
        pre, result = self._resume(clock, camera, restart)
        self.assertEqual(
            [entry["status"] for entry in pre],
            ["COMPLETE", "MISSED", "MISSED", "MISSED"],
        )
        self.assertIsNone(result)
        delta = {
            key: camera.calls[key] - calls_before[key]
            for key in ("capture", "download_media")
        }
        self.assertEqual(delta, {"capture": 0, "download_media": 0})
        self.assertEqual(len(list((self.root / "series").glob("*.RW2"))), 1)
        self.assertEqual(len(list((self.root / "series").glob("*.json"))), 1)
        self._plan_frozen(plan)


@unittest.skipIf(lumix_acquire is None, "tools not available")
class RecoverSeriesProvenanceTests(unittest.TestCase):
    """Verify conservative dispatch of unresolved series provenance.

    Recovery first enforces series-directory containment, then uses the public
    slot-status calculation as a read-only ownership preflight. Ambiguous
    transient states are rejected rather than guessed, and exactly one existing
    recovery primitive handles an accepted state.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=3,
            step_minutes=1,
            start_delay_minutes=5,
        )

    @property
    def series_dir(self):
        return self.root / "series"

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _failed_download_pending(self, series_index, camera):
        camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=series_index,
                    host_clock=MutableClock(datetime.now().astimezone()),
                    settle_seconds=0,
                    download_attempts=1,
                )
        camera.download_error = None
        return next(self.series_dir.glob("*.pending.json"))

    def _uncertain_journal(self, series_index, camera):
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(LumixCaptureUncertainError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=series_index,
                    host_clock=MutableClock(datetime.now().astimezone()),
                    settle_seconds=0,
                )
        camera.capture_error = None
        return self.series_dir / CAPTURE_JOURNAL_FILENAME

    def _recover(self, camera, **kwargs):
        with mock.patch.object(
            recover_module,
            "load_raw_frame",
            return_value=_FakeRawFrame(),
        ):
            return recover_series_provenance(
                camera, root=self.root, **kwargs
            )

    def _assert_recovered_slot(self, pending, destination):
        self.assertTrue(destination.is_file())
        final = destination.with_suffix(".json")
        self.assertTrue(final.is_file())
        sidecar = read_raw_sidecar(final)
        self.assertEqual(sidecar["series_index"], pending["series_index"])
        self.assertEqual(
            datetime.fromisoformat(sidecar["host_timestamp"]),
            datetime.fromisoformat(pending["host_timestamp"]),
        )
        self.assertEqual(sidecar["requested"]["iso"], pending["requested"]["iso"])
        self.assertEqual(
            sidecar["requested"]["aperture"], pending["requested"]["aperture"]
        )
        self.assertEqual(
            sidecar["requested"]["shutter_seconds"],
            pending["requested"]["shutter_seconds"],
        )

    def test_no_transients_returns_none_no_delegate(self):
        camera = AcquireCamera()
        snapshot = self._snapshot_bytes()
        with mock.patch.object(
            lumix_acquire,
            "recover_pending",
            side_effect=AssertionError("must not dispatch"),
        ), mock.patch.object(
            lumix_acquire,
            "recover_capture_journal",
            side_effect=AssertionError("must not dispatch"),
        ), mock.patch.object(
            lumix_acquire,
            "reconcile_journal_and_pending",
            side_effect=AssertionError("must not dispatch"),
        ):
            result = recover_series_provenance(camera, root=self.root)
        self.assertIsNone(result)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 0, "download_media": 0})

    def test_missing_series_directory_raises(self):
        import shutil

        shutil.rmtree(self.series_dir)
        camera = AcquireCamera()
        with self.assertRaises(RuntimeError):
            recover_series_provenance(camera, root=self.root)
        self.assertEqual(dict(camera.calls), {"capture": 0, "download_media": 0})

    def test_symlinked_series_directory_raises_before_scan(self):
        external = Path(self.tmp.name) / "external"
        external.mkdir()
        marker = external / "marker.txt"
        marker.write_text("outside", encoding="utf-8")
        import shutil

        shutil.rmtree(self.series_dir)
        try:
            os.symlink(external, self.series_dir)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        camera = AcquireCamera()
        with mock.patch.object(
            lumix_acquire,
            "series_slot_status",
            side_effect=AssertionError("must not preflight"),
        ), mock.patch.object(
            lumix_acquire,
            "recover_pending",
            side_effect=AssertionError("must not dispatch"),
        ):
            with self.assertRaises(RuntimeError):
                recover_series_provenance(camera, root=self.root)
        self.assertEqual(marker.read_bytes(), b"outside")
        self.assertEqual(
            list(external.iterdir()), [marker]
        )
        self.assertEqual(dict(camera.calls), {"capture": 0, "download_media": 0})

    def test_bare_transient_without_index_blocked_by_real_preflight(self):
        camera = AcquireCamera()
        pending_path = self.series_dir / "E2E0001.pending.json"
        write_pending_provenance(
            pending_path,
            item_id="DO9999999",
            raw_filename="E2E0001.RW2",
            host_timestamp=datetime.now().astimezone(),
            source_roi=None,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        pending_before = pending_path.read_bytes()
        snapshot = self._snapshot_bytes()

        with self.assertRaises(ExperimentError):
            self._recover(camera)

        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 0, "download_media": 0})
        self.assertFalse(list(self.series_dir.glob("*.RW2")))

    def test_out_of_range_index_blocked_by_real_preflight(self):
        camera = AcquireCamera()
        pending_path = self._failed_download_pending(1, camera)
        pending = read_pending_provenance(pending_path)
        write_pending_provenance(
            pending_path,
            item_id=pending["item_id"],
            raw_filename=pending["raw_filename"],
            host_timestamp=datetime.fromisoformat(pending["host_timestamp"]),
            source_roi=(
                None if pending["source_roi"] is None
                else AnalysisRoi.from_dict(pending["source_roi"])
            ),
            requested_iso=pending["requested"]["iso"],
            requested_aperture=pending["requested"]["aperture"],
            requested_shutter_seconds=pending["requested"]["shutter_seconds"],
            series_index=99,
        )
        pending_before = pending_path.read_bytes()
        snapshot = self._snapshot_bytes()

        with self.assertRaises(ExperimentError):
            self._recover(camera)

        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 1, "download_media": 1})

    def test_complete_and_transient_same_slot_conflict_blocked(self):
        camera = AcquireCamera()
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            acquire_series_slot(
                camera,
                root=self.root,
                series_index=1,
                host_clock=MutableClock(datetime.now().astimezone()),
                settle_seconds=0,
            )
        raw_before = (self.series_dir / "E2E0001.RW2").read_bytes()
        final_before = (self.series_dir / "E2E0001.json").read_bytes()
        pending_path = self.series_dir / "E2E0002.pending.json"
        write_pending_provenance(
            pending_path,
            item_id="DO9999999",
            raw_filename="E2E0002.RW2",
            host_timestamp=datetime.now().astimezone(),
            source_roi=None,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
            series_index=1,
        )
        pending_before = pending_path.read_bytes()
        calls_before = dict(camera.calls)

        with self.assertRaises(ExperimentError):
            self._recover(camera)

        self.assertEqual((self.series_dir / "E2E0001.RW2").read_bytes(), raw_before)
        self.assertEqual((self.series_dir / "E2E0001.json").read_bytes(), final_before)
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertEqual(dict(camera.calls), calls_before)
        self.assertFalse((self.series_dir / "E2E0002.RW2").exists())

    def test_real_journal_plus_pending_crash_window(self):
        camera = AcquireCamera()
        journal_path = self.series_dir / CAPTURE_JOURNAL_FILENAME

        def failing_delete_journal(path):
            raise SidecarError("simulated journal delete failure")

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            capture_raw_module,
            "delete_capture_journal",
            side_effect=failing_delete_journal,
        ):
            with self.assertRaises(SidecarError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=1,
                    host_clock=MutableClock(datetime.now().astimezone()),
                    settle_seconds=0,
                )
        self.assertEqual(camera.calls["capture"], 1)
        self.assertTrue(journal_path.exists())
        pendings = list(self.series_dir.glob("*.pending.json"))
        self.assertEqual(len(pendings), 1)
        self.assertFalse(list(self.series_dir.glob("*.RW2")))

        recovered = self._recover(camera)

        self.assertEqual(camera.calls["capture"], 1)
        self.assertIsNotNone(recovered)
        item_id, destination, size = recovered
        self.assertEqual(size, len(RAW_SENTINEL))
        self.assertFalse(journal_path.exists())
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))
        self.assertTrue(destination.is_file())
        final = destination.with_suffix(".json")
        self.assertTrue(final.is_file())
        self.assertEqual(read_raw_sidecar(final)["series_index"], 1)
        self.assertEqual(read_manifest(self.root)["inventory"], [])

    def test_pending_only_dispatches_to_recover_pending(self):
        camera = AcquireCamera()
        pending_path = self._failed_download_pending(1, camera)
        pending = read_pending_provenance(pending_path)
        self.assertFalse(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        downloads_before = camera.calls["download_media"]

        recovered = self._recover(camera)

        self.assertIsNotNone(recovered)
        item_id, destination, size = recovered
        self.assertEqual(item_id, pending["item_id"])
        self.assertEqual(
            destination, self.series_dir / pending["raw_filename"]
        )
        self.assertEqual(size, len(RAW_SENTINEL))
        self.assertEqual(camera.calls["download_media"], downloads_before + 1)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertFalse(pending_path.exists())
        self._assert_recovered_slot(pending, destination)
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        status = series_slot_status(self.root)
        self.assertEqual(status[1]["status"], "COMPLETE")

    def test_pending_with_raw_already_local_no_camera_work(self):
        camera = AcquireCamera()
        pending_path = self._failed_download_pending(1, camera)
        pending = read_pending_provenance(pending_path)
        destination = self.series_dir / pending["raw_filename"]
        destination.write_bytes(RAW_SENTINEL)
        downloads_before = camera.calls["download_media"]

        recovered = self._recover(camera)

        self.assertIsNotNone(recovered)
        self.assertEqual(recovered[1], destination)
        self.assertEqual(camera.calls["download_media"], downloads_before)
        self.assertFalse(pending_path.exists())
        self._assert_recovered_slot(pending, destination)
        self.assertEqual(read_manifest(self.root)["inventory"], [])

    def test_journal_only_dispatches_to_recover_capture_journal(self):
        camera = AcquireCamera()
        journal_path = self._uncertain_journal(1, camera)
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))

        recovered = self._recover(camera)

        self.assertIsNotNone(recovered)
        item_id, destination, size = recovered
        self.assertEqual(item_id, "DO1000291")
        self.assertEqual(size, len(RAW_SENTINEL))
        self.assertFalse(journal_path.exists())
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))
        sidecar = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(sidecar["series_index"], 1)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertEqual(camera.calls["download_media"], 1)
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        status = series_slot_status(self.root)
        self.assertEqual(status[1]["status"], "COMPLETE")

    def test_multiple_pendings_block_no_heuristic(self):
        camera = AcquireCamera()
        first = self._failed_download_pending(1, camera)
        second = self._failed_download_pending(2, camera)
        first_before = first.read_bytes()
        second_before = second.read_bytes()
        snapshot = self._snapshot_bytes()

        with self.assertRaises(RuntimeError):
            self._recover(camera)

        self.assertEqual(first.read_bytes(), first_before)
        self.assertEqual(second.read_bytes(), second_before)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), {"capture": 2, "download_media": 2})

    def test_preflight_orders_before_delegate(self):
        camera = AcquireCamera()
        pending_path = self._failed_download_pending(1, camera)
        order = []
        real_status = lumix_acquire.series_slot_status

        def wrapped_status(root, **kwargs):
            order.append("series_slot_status")
            return real_status(root, **kwargs)

        def fake_delegate(cam, **kwargs):
            order.append("recover_pending")
            return ("DO1000291", kwargs["pending_path"].with_suffix(".RW2"), 1)

        with mock.patch.object(
            lumix_acquire, "series_slot_status", side_effect=wrapped_status
        ), mock.patch.object(
            lumix_acquire, "recover_pending", side_effect=fake_delegate
        ):
            result = recover_series_provenance(camera, root=self.root)

        self.assertEqual(order, ["series_slot_status", "recover_pending"])
        self.assertEqual(result, ("DO1000291", pending_path.with_suffix(".RW2"), 1))

    def test_preflight_exception_prevents_delegate(self):
        camera = AcquireCamera()
        self._failed_download_pending(1, camera)
        with mock.patch.object(
            lumix_acquire,
            "series_slot_status",
            side_effect=ExperimentError("blocked preflight"),
        ), mock.patch.object(
            lumix_acquire,
            "recover_pending",
            side_effect=AssertionError("must not dispatch"),
        ):
            with self.assertRaises(ExperimentError):
                recover_series_provenance(camera, root=self.root)


@unittest.skipIf(lumix_acquire is None, "tools not available")
class PostRecoveryManifestReconciliationTests(unittest.TestCase):
    """Verify that recovered local truth can repair a stale manifest index.

    Recovery may leave a completed RAW and final sidecar while the redundant
    inventory still lags. Slot status must already report that artifact as
    complete, after which ``rebuild_manifest_index()`` restores canonical
    inventory without camera work or recapture.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=3,
            step_minutes=1,
            start_delay_minutes=5,
        )

    @property
    def series_dir(self):
        return self.root / "series"

    @property
    def deterministic_now(self):
        return T0 + timedelta(hours=1)

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _static_fields(self, manifest):
        return {
            name: manifest[name]
            for name in (
                "manifest_version",
                "experiment_id",
                "created_at",
                "setup",
                "acquisition",
                "series_plan",
                "reference",
            )
        }

    def _failed_download_pending(self, series_index, camera, clock=None):
        camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=series_index,
                    host_clock=clock or MutableClock(datetime.now().astimezone()),
                    settle_seconds=0,
                    download_attempts=1,
                )
        camera.download_error = None
        return next(self.series_dir.glob("*.pending.json"))

    def _uncertain_journal(self, series_index, camera):
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(LumixCaptureUncertainError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=series_index,
                    host_clock=MutableClock(datetime.now().astimezone()),
                    settle_seconds=0,
                )
        camera.capture_error = None
        return self.series_dir / CAPTURE_JOURNAL_FILENAME

    def _recover(self, camera, **kwargs):
        with mock.patch.object(
            recover_module,
            "load_raw_frame",
            return_value=_FakeRawFrame(),
        ):
            return recover_series_provenance(
                camera, root=self.root, **kwargs
            )

    def _manifest_write_failure(self):
        manifest_path = self.root / "manifest.json"
        real_replace = os.replace

        def guarded_replace(src, dst):
            if Path(dst).resolve() == manifest_path.resolve():
                raise OSError("simulated manifest write failure")
            return real_replace(src, dst)

        return mock.patch("os.replace", side_effect=guarded_replace)

    def test_a_pending_recovery_complete_before_rebuild(self):
        camera = AcquireCamera()
        pending_path = self._failed_download_pending(1, camera)
        self.assertEqual(camera.calls["capture"], 1)
        self.assertFalse(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertFalse(list(self.series_dir.glob("*.RW2")))
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        recovered = self._recover(camera)

        self.assertIsNotNone(recovered)
        self.assertEqual(camera.calls["capture"], 1)
        raw = recovered[1]
        final = raw.with_suffix(".json")
        self.assertTrue(final.is_file())
        self.assertEqual(read_raw_sidecar(final)["series_index"], 1)
        self.assertFalse(pending_path.exists())
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        status = series_slot_status(self.root, now=self.deterministic_now)
        self.assertEqual(status[1]["status"], "COMPLETE")
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        calls_before = dict(camera.calls)
        rebuild_manifest_index(self.root)

        sidecar = read_raw_sidecar(final)
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["path"], f"series/{raw.name}")
        self.assertEqual(inventory[0]["host_unix_ms"], sidecar["host_unix_ms"])
        self.assertEqual(dict(camera.calls), calls_before)

    def test_a_static_manifest_identity_after_rebuild(self):
        camera = AcquireCamera()
        self._failed_download_pending(1, camera)
        self._recover(camera)
        before = self._static_fields(read_manifest(self.root))

        rebuild_manifest_index(self.root)

        after = self._static_fields(read_manifest(self.root))
        self.assertEqual(after, before)

    def test_b_journal_recovery_complete_before_rebuild(self):
        camera = AcquireCamera()
        journal_path = self._uncertain_journal(1, camera)

        recovered = self._recover(camera)

        self.assertIsNotNone(recovered)
        self.assertEqual(camera.calls["capture"], 1)
        raw = recovered[1]
        final = raw.with_suffix(".json")
        self.assertTrue(final.is_file())
        self.assertFalse(journal_path.exists())
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))
        self.assertEqual(read_manifest(self.root)["inventory"], [])

        status = series_slot_status(self.root, now=self.deterministic_now)
        self.assertEqual(status[1]["status"], "COMPLETE")

        calls_before = dict(camera.calls)
        rebuild_manifest_index(self.root)

        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["path"], f"series/{raw.name}")
        self.assertEqual(dict(camera.calls), calls_before)

    def test_c_no_transient_stale_inventory_repair(self):
        camera = AcquireCamera()
        self._failed_download_pending(0, camera)
        recovered = self._recover(camera)
        self.assertIsNotNone(recovered)
        raw = recovered[1]
        final = raw.with_suffix(".json")
        raw_before = raw.read_bytes()
        final_before = final.read_bytes()

        with self._manifest_write_failure():
            with self.assertRaises(ExperimentError):
                register_frame(self.root, raw)

        self.assertEqual(read_manifest(self.root)["inventory"], [])
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))
        self.assertFalse(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )

        snapshot = self._snapshot_bytes()
        with mock.patch.object(
            lumix_acquire,
            "recover_pending",
            side_effect=AssertionError("must not dispatch"),
        ):
            result = recover_series_provenance(camera, root=self.root)
        self.assertIsNone(result)
        self.assertEqual(self._snapshot_bytes(), snapshot)

        status = series_slot_status(self.root, now=self.deterministic_now)
        self.assertEqual(status[0]["status"], "COMPLETE")

        calls_before = dict(camera.calls)
        rebuild_manifest_index(self.root)

        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["path"], f"series/{raw.name}")
        self.assertEqual(
            inventory[0]["host_unix_ms"],
            read_raw_sidecar(final)["host_unix_ms"],
        )
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(final.read_bytes(), final_before)
        self.assertEqual(dict(camera.calls), calls_before)

    def test_d_canonical_order_after_recovering_older_frame(self):
        camera = AcquireCamera()
        later_clock = MutableClock(T0 + timedelta(seconds=120))
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            later_raw = acquire_series_slot(
                camera,
                root=self.root,
                series_index=2,
                host_clock=later_clock,
                settle_seconds=0,
            )
        later_sidecar = read_raw_sidecar(later_raw.with_suffix(".json"))
        inventory_before = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory_before), 1)
        self.assertEqual(
            inventory_before[0]["path"], f"series/{later_raw.name}"
        )
        self.assertEqual(
            inventory_before[0]["host_unix_ms"],
            later_sidecar["host_unix_ms"],
        )

        earlier_clock = MutableClock(T0 + timedelta(seconds=60))
        self._failed_download_pending(1, camera, clock=earlier_clock)
        recovered = self._recover(camera)
        self.assertIsNotNone(recovered)
        earlier_raw = recovered[1]
        earlier_sidecar = read_raw_sidecar(
            earlier_raw.with_suffix(".json")
        )
        self.assertLess(
            earlier_sidecar["host_unix_ms"],
            later_sidecar["host_unix_ms"],
        )

        statuses = series_slot_status(self.root, now=self.deterministic_now)
        self.assertEqual(statuses[1]["status"], "COMPLETE")
        self.assertEqual(statuses[2]["status"], "COMPLETE")
        self.assertEqual(
            read_manifest(self.root)["inventory"], inventory_before
        )

        calls_before = dict(camera.calls)
        rebuild_manifest_index(self.root)

        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(
            [entry["path"] for entry in inventory],
            [f"series/{earlier_raw.name}", f"series/{later_raw.name}"],
        )
        self.assertEqual(
            inventory[0]["host_unix_ms"], earlier_sidecar["host_unix_ms"]
        )
        self.assertEqual(
            inventory[1]["host_unix_ms"], later_sidecar["host_unix_ms"]
        )
        self.assertEqual(dict(camera.calls), calls_before)

    def test_d_rebuild_idempotency(self):
        camera = AcquireCamera()
        later_clock = MutableClock(T0 + timedelta(seconds=120))
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            acquire_series_slot(
                camera,
                root=self.root,
                series_index=2,
                host_clock=later_clock,
                settle_seconds=0,
            )
        earlier_clock = MutableClock(T0 + timedelta(seconds=60))
        self._failed_download_pending(1, camera, clock=earlier_clock)
        self._recover(camera)

        calls_before = dict(camera.calls)
        rebuild_manifest_index(self.root)
        manifest_path = self.root / "manifest.json"
        first_bytes = manifest_path.read_bytes()
        self.assertFalse(list(self.root.rglob("*.tmp")))

        rebuild_manifest_index(self.root)

        self.assertEqual(manifest_path.read_bytes(), first_bytes)
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.assertEqual(dict(camera.calls), calls_before)

    def test_e_manifest_write_failure_after_successful_recovery(self):
        camera = AcquireCamera()
        self._failed_download_pending(1, camera)
        recovered = self._recover(camera)
        self.assertIsNotNone(recovered)
        raw = recovered[1]
        final = raw.with_suffix(".json")
        raw_before = raw.read_bytes()
        final_before = final.read_bytes()
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        calls_before = dict(camera.calls)

        with self._manifest_write_failure():
            with self.assertRaises(ExperimentError):
                rebuild_manifest_index(self.root)

        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(final.read_bytes(), final_before)
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))
        self.assertFalse(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        self.assertFalse(list(self.root.glob("*.tmp")))
        self.assertEqual(dict(camera.calls), calls_before)

        status = series_slot_status(self.root, now=self.deterministic_now)
        self.assertEqual(status[1]["status"], "COMPLETE")

    def test_e_retry_rebuild_without_camera(self):
        camera = AcquireCamera()
        self._failed_download_pending(1, camera)
        recovered = self._recover(camera)
        self.assertIsNotNone(recovered)
        raw = recovered[1]
        raw_before = raw.read_bytes()

        with self._manifest_write_failure():
            with self.assertRaises(ExperimentError):
                rebuild_manifest_index(self.root)

        calls_before = dict(camera.calls)
        rebuild_manifest_index(self.root)

        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["path"], f"series/{raw.name}")
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(dict(camera.calls), calls_before)


@unittest.skipIf(lumix_acquire is None, "tools not available")
class ResumeSeriesIntegrationTests(unittest.TestCase):
    """Exercise real recovery, reindexing, and continuation orchestration.

    ``resume_series()`` must recover transient provenance, re-check slot state,
    rebuild the redundant manifest index, and continue on the original frozen
    schedule. Test transients are produced by real acquisition boundaries rather
    than handwritten provenance whenever possible.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=3,
            step_minutes=1,
            start_delay_minutes=0,
        )
        self.planned_start = datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )

    @property
    def series_dir(self):
        return self.root / "series"

    def _slot_time(self, index):
        return self.planned_start + timedelta(seconds=60 * index)

    def _complete_slot(self, camera, index):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            return acquire_series_slot(
                camera,
                root=self.root,
                series_index=index,
                host_clock=MutableClock(self._slot_time(index)),
                settle_seconds=0,
            )

    def _failed_download_pending(self, camera, index):
        camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=index,
                    host_clock=MutableClock(self._slot_time(index)),
                    settle_seconds=0,
                    download_attempts=1,
                )
        camera.download_error = None

    def _uncertain_journal(self, camera, index):
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(LumixCaptureUncertainError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=index,
                    host_clock=MutableClock(self._slot_time(index)),
                    settle_seconds=0,
                )
        camera.capture_error = None
        return self.series_dir / CAPTURE_JOURNAL_FILENAME

    def _resume_patches(self):
        return mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            recover_module, "load_raw_frame", return_value=_FakeRawFrame()
        )

    def _resume(self, camera, clock, sleep=None, **kwargs):
        raw_patch, recover_patch = self._resume_patches()
        with raw_patch, recover_patch:
            return resume_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=sleep,
                settle_seconds=0,
                **kwargs,
            )

    def _sidecar_indices(self):
        return sorted(
            read_raw_sidecar(path)["series_index"]
            for path in (self.series_dir).glob("*.json")
        )

    def _assert_no_transients(self):
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))
        self.assertFalse(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )

    def test_a_pending_recovery_then_real_continuation(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 1)

        statuses = series_slot_status(
            self.root, now=self._slot_time(1) + timedelta(seconds=30)
        )
        self.assertEqual(statuses[0]["status"], "COMPLETE")
        self.assertEqual(statuses[1]["status"], "UNRESOLVED")
        self.assertEqual(camera.calls["capture"], 2)
        self.assertEqual(len(list(self.series_dir.glob("*.pending.json"))), 1)

        clock = MutableClock(self._slot_time(1) + timedelta(seconds=30))
        frozen = {
            name: read_manifest(self.root)["series_plan"][name]
            for name in (
                "planned_start",
                "interval_seconds",
                "requested_count",
            )
        }
        frozen_id = read_manifest(self.root)["experiment_id"]
        with mock.patch.object(
            lumix_g7_experiment, "plan_series", side_effect=AssertionError(
                "plan_series must not be called"
            )
        ):
            self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(
            read_manifest(self.root)["experiment_id"], frozen_id
        )
        for name, value in frozen.items():
            self.assertEqual(
                read_manifest(self.root)["series_plan"][name], value
            )
        self.assertEqual(camera.calls["capture"], 4)
        self.assertEqual(camera.calls["download_media"], 5)
        self.assertEqual(self._sidecar_indices(), [0, 1, 2, 3])
        self.assertAlmostEqual(clock.sleep_calls[0], 30, delta=1e-6)
        self.assertAlmostEqual(clock.sleep_calls[1], 60, delta=1e-6)
        self.assertEqual(
            read_raw_sidecar(
                self.series_dir / "E2E0002.json"
            )["host_unix_ms"],
            int(self._slot_time(1).timestamp() * 1000),
        )
        self.assertEqual(
            read_raw_sidecar(
                self.series_dir / "E2E0003.json"
            )["host_unix_ms"],
            int(self._slot_time(2).timestamp() * 1000),
        )
        self.assertEqual(
            read_raw_sidecar(
                self.series_dir / "E2E0004.json"
            )["host_unix_ms"],
            int(self._slot_time(3).timestamp() * 1000),
        )
        self._assert_no_transients()
        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses], ["COMPLETE"] * 4
        )
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 4)
        self.assertEqual(
            [entry["path"] for entry in inventory],
            sorted(entry["path"] for entry in inventory),
        )

    def test_b_journal_recovery_then_continue(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        journal_path = self._uncertain_journal(camera, 1)
        self.assertEqual(camera.calls["capture"], 2)
        self.assertTrue(journal_path.exists())

        clock = MutableClock(self._slot_time(1) + timedelta(seconds=30))
        self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(camera.calls["capture"], 4)
        self.assertFalse(journal_path.exists())
        self._assert_no_transients()
        self.assertEqual(self._sidecar_indices(), [0, 1, 2, 3])
        self.assertEqual(
            read_raw_sidecar(self.series_dir / "E2E0002.json")[
                "series_index"
            ],
            1,
        )
        self.assertEqual(
            read_raw_sidecar(self.series_dir / "E2E0003.json")[
                "host_unix_ms"
            ],
            int(self._slot_time(2).timestamp() * 1000),
        )
        self.assertEqual(
            read_raw_sidecar(self.series_dir / "E2E0004.json")[
                "host_unix_ms"
            ],
            int(self._slot_time(3).timestamp() * 1000),
        )
        self.assertEqual(len(read_manifest(self.root)["inventory"]), 4)

    def test_c_raw_already_local_with_pending(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        with mock.patch.object(
            lumix_acquire,
            "finalize_download_with_sidecar",
            side_effect=RuntimeError("simulated finalization failure"),
        ), mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(RuntimeError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=1,
                    host_clock=MutableClock(self._slot_time(1)),
                    settle_seconds=0,
                )
        raw = self.series_dir / "E2E0002.RW2"
        self.assertTrue(raw.is_file())
        self.assertTrue((self.series_dir / "E2E0002.pending.json").exists())
        self.assertFalse((self.series_dir / "E2E0002.json").exists())
        self.assertFalse(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        downloads_before = camera.calls["download_media"]

        clock = MutableClock(self._slot_time(1) + timedelta(seconds=30))
        self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(
            camera.calls["download_media"], downloads_before + 2
        )
        self.assertEqual(camera.calls["capture"], 4)
        self._assert_no_transients()
        self.assertEqual(self._sidecar_indices(), [0, 1, 2, 3])
        self.assertEqual(
            read_raw_sidecar(self.series_dir / "E2E0002.json")[
                "series_index"
            ],
            1,
        )
        self.assertEqual(len(read_manifest(self.root)["inventory"]), 4)

    def test_d_real_journal_plus_pending_cleanup_window(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            capture_raw_module,
            "delete_capture_journal",
            side_effect=SidecarError("simulated journal delete failure"),
        ):
            with self.assertRaises(SidecarError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=1,
                    host_clock=MutableClock(self._slot_time(1)),
                    settle_seconds=0,
                )
        self.assertEqual(camera.calls["capture"], 2)
        self.assertTrue(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(
            len(list(self.series_dir.glob("*.pending.json"))), 1
        )
        self.assertFalse((self.series_dir / "E2E0002.RW2").exists())

        clock = MutableClock(self._slot_time(1) + timedelta(seconds=30))
        self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(camera.calls["capture"], 4)
        self._assert_no_transients()
        self.assertEqual(self._sidecar_indices(), [0, 1, 2, 3])
        self.assertTrue((self.series_dir / "E2E0002.RW2").is_file())
        self.assertEqual(
            read_raw_sidecar(self.series_dir / "E2E0002.json")[
                "series_index"
            ],
            1,
        )
        self.assertEqual(len(read_manifest(self.root)["inventory"]), 4)

    def test_e_downtime_crosses_a_planned_slot(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 1)

        clock = MutableClock(self._slot_time(2) + timedelta(seconds=30))
        self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(camera.calls["capture"], 3)
        self.assertEqual(len(self._sidecar_indices()), 3)
        self.assertEqual(self._sidecar_indices(), [0, 1, 3])
        self.assertEqual(len(clock.sleep_calls), 1)
        self.assertAlmostEqual(clock.sleep_calls[0], 30, delta=1e-6)
        self.assertEqual(
            read_raw_sidecar(self.series_dir / "E2E0003.json")[
                "host_unix_ms"
            ],
            int(self._slot_time(3).timestamp() * 1000),
        )
        restart_time = self._slot_time(2) + timedelta(seconds=30)
        self.assertNotEqual(
            read_raw_sidecar(self.series_dir / "E2E0003.json")[
                "host_unix_ms"
            ],
            int(
                (restart_time + timedelta(seconds=60)).timestamp() * 1000
            ),
        )
        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "COMPLETE", "MISSED", "COMPLETE"],
        )
        self._assert_no_transients()

    def test_f_no_transient_stale_inventory_then_resume(self):
        camera = AcquireCamera()
        self._failed_download_pending(camera, 0)
        with mock.patch.object(
            recover_module, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            recovered = recover_series_provenance(
                camera, root=self.root
            )
        self.assertIsNotNone(recovered)
        raw = recovered[1]
        manifest_path = self.root / "manifest.json"
        real_replace = os.replace

        def guarded_replace(src, dst):
            if Path(dst).resolve() == manifest_path.resolve():
                raise OSError("simulated manifest write failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=guarded_replace):
            with self.assertRaises(ExperimentError):
                register_frame(self.root, raw)
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        downloads_before = camera.calls["download_media"]

        clock = MutableClock(self._slot_time(1) - timedelta(seconds=30))
        self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(
            camera.calls["download_media"], downloads_before + 3
        )
        self.assertEqual(camera.calls["capture"], 4)
        self.assertEqual(self._sidecar_indices(), [0, 1, 2, 3])
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 4)
        self.assertEqual(
            [entry["host_unix_ms"] for entry in inventory],
            sorted(entry["host_unix_ms"] for entry in inventory),
        )
        self.assertEqual(inventory[0]["path"], f"series/{raw.name}")

    def test_g_recovery_failure_blocks_everything_after(self):
        class BlindRecoveryCamera(AcquireCamera):
            def get_media_list(self):
                return []

        camera = BlindRecoveryCamera()
        self._complete_slot(camera, 0)
        self._uncertain_journal(camera, 1)
        journal_path = self.series_dir / CAPTURE_JOURNAL_FILENAME
        journal_before = journal_path.read_bytes()
        calls_before = dict(camera.calls)

        with mock.patch.object(
            lumix_acquire,
            "rebuild_manifest_index",
            side_effect=AssertionError("rebuild must not be called"),
        ), mock.patch.object(
            lumix_acquire,
            "run_series",
            side_effect=AssertionError("run_series must not be called"),
        ):
            with self.assertRaisesRegex(RuntimeError, "found 0"):
                self._resume(
                    camera,
                    MutableClock(
                        self._slot_time(1) + timedelta(seconds=30)
                    ),
                )

        self.assertEqual(journal_path.read_bytes(), journal_before)
        self.assertEqual(dict(camera.calls), calls_before)

    def test_h_rebuild_failure_hard_stop_then_retry(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 1)
        manifest_path = self.root / "manifest.json"
        real_replace = os.replace

        def guarded_replace(src, dst):
            if Path(dst).resolve() == manifest_path.resolve():
                raise OSError("simulated manifest write failure")
            return real_replace(src, dst)

        clock = MutableClock(self._slot_time(1) + timedelta(seconds=30))
        with mock.patch("os.replace", side_effect=guarded_replace):
            with mock.patch.object(
                lumix_acquire,
                "run_series",
                side_effect=AssertionError("run_series must not be called"),
            ):
                with self.assertRaises(ExperimentError):
                    self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(camera.calls["capture"], 2)
        self.assertTrue((self.series_dir / "E2E0002.RW2").is_file())
        self.assertTrue((self.series_dir / "E2E0002.json").is_file())
        self._assert_no_transients()
        status = series_slot_status(
            self.root, now=self._slot_time(2)
        )
        self.assertEqual(status[1]["status"], "COMPLETE")
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["path"], "series/E2E0001.RW2")
        self.assertFalse(list(self.root.glob("*.tmp")))
        downloads_after_failure = camera.calls["download_media"]

        retry_clock = MutableClock(
            self._slot_time(1) + timedelta(seconds=30)
        )
        self._resume(camera, retry_clock, sleep=retry_clock.sleep)

        self.assertEqual(camera.calls["capture"], 4)
        self.assertEqual(
            camera.calls["download_media"], downloads_after_failure + 2
        )
        self.assertEqual(self._sidecar_indices(), [0, 1, 2, 3])
        self.assertEqual(
            len(list(self.series_dir.glob("E2E0002.RW2"))), 1
        )
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 4)
        self.assertEqual(
            [entry["host_unix_ms"] for entry in inventory],
            sorted(entry["host_unix_ms"] for entry in inventory),
        )

    def test_orchestration_order(self):
        camera = AcquireCamera()
        order = []
        real_recover = lumix_acquire.recover_series_provenance
        real_status = lumix_acquire.series_slot_status
        real_rebuild = lumix_acquire.rebuild_manifest_index

        def record_recover(cam, **kwargs):
            order.append("recover")
            return real_recover(cam, **kwargs)

        def record_status(root, **kwargs):
            order.append("status")
            return real_status(root, **kwargs)

        def record_rebuild(root):
            order.append("rebuild")
            return real_rebuild(root)

        def record_run(cam, **kwargs):
            order.append("run_series")
            return None

        with mock.patch.object(
            lumix_acquire,
            "recover_series_provenance",
            side_effect=record_recover,
        ), mock.patch.object(
            lumix_acquire, "series_slot_status", side_effect=record_status
        ), mock.patch.object(
            lumix_acquire, "rebuild_manifest_index", side_effect=record_rebuild
        ), mock.patch.object(
            lumix_acquire, "run_series", side_effect=record_run
        ):
            resume_series(
                camera,
                root=self.root,
                clock=MutableClock(
                    self._slot_time(1) - timedelta(seconds=30)
                ),
            )

        self.assertEqual(
            order, ["recover", "status", "rebuild", "run_series"]
        )


@unittest.skipIf(lumix_acquire is None, "tools not available")
class DerivedMissedStateTests(unittest.TestCase):
    """Verify that ``MISSED`` is derived from time and provenance, never stored.

    A passed slot is missed only when no completed or unresolved acquisition
    owns it. The status exists solely in read-time interpretation and must never
    be written into manifests, sidecars, journals, pending provenance, or a
    separate state file.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=3,
            step_minutes=1,
            start_delay_minutes=0,
        )
        self.planned_start = datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )

    @property
    def series_dir(self):
        return self.root / "series"

    def _slot_time(self, index):
        return self.planned_start + timedelta(seconds=60 * index)

    def _statuses(self, now):
        return series_slot_status(self.root, now=now)

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _complete_slot(self, camera, index):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            return acquire_series_slot(
                camera,
                root=self.root,
                series_index=index,
                host_clock=MutableClock(self._slot_time(index)),
                settle_seconds=0,
            )

    def _failed_download_pending(self, camera, index):
        camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=index,
                    host_clock=MutableClock(self._slot_time(index)),
                    settle_seconds=0,
                    download_attempts=1,
                )
        camera.download_error = None

    def _uncertain_journal(self, camera, index):
        camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(LumixCaptureUncertainError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=index,
                    host_clock=MutableClock(self._slot_time(index)),
                    settle_seconds=0,
                )
        camera.capture_error = None

    def _resume(self, camera, clock, sleep=None):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            recover_module, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            return resume_series(
                camera,
                root=self.root,
                clock=clock,
                sleep=sleep,
                settle_seconds=0,
            )

    def test_a_future_becomes_missed_only_by_time(self):
        before = self._statuses(self._slot_time(0) - timedelta(seconds=1))
        self.assertEqual(before[0]["status"], "FUTURE")
        snapshot = self._snapshot_bytes()

        after = self._statuses(self._slot_time(0))

        self.assertEqual(after[0]["status"], "MISSED")
        self.assertEqual(after[0]["series_index"], 0)
        self.assertIsNone(after[0]["raw_path"])
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_b_missed_is_not_stored_in_manifest(self):
        self._statuses(self._slot_time(2))

        manifest = read_manifest(self.root)
        self.assertEqual(
            set(manifest),
            {
                "manifest_version",
                "experiment_id",
                "created_at",
                "setup",
                "acquisition",
                "series_plan",
                "reference",
                "inventory",
            },
        )
        self.assertEqual(
            set(manifest["series_plan"]),
            {"interval_seconds", "requested_count", "planned_start"},
        )
        forbidden = {"status", "state", "missed", "missed_indices"}
        self.assertTrue(
            forbidden.isdisjoint(manifest)
            and forbidden.isdisjoint(manifest["series_plan"])
            and forbidden.isdisjoint(manifest["inventory"])
        )
        raw_text = (self.root / "manifest.json").read_text(encoding="utf-8")
        self.assertNotIn("MISSED", raw_text)
        self.assertNotIn("missed", raw_text)
        self.assertNotIn("FUTURE", raw_text)

    def test_c_missed_is_not_written_to_sidecars(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        final = self.series_dir / "E2E0001.json"
        before = final.read_bytes()

        statuses = self._statuses(self._slot_time(2) + timedelta(seconds=10))

        self.assertEqual(statuses[0]["status"], "COMPLETE")
        self.assertEqual(statuses[1]["status"], "MISSED")
        self.assertEqual(statuses[2]["status"], "MISSED")
        self.assertEqual(statuses[3]["status"], "FUTURE")
        self.assertEqual(final.read_bytes(), before)
        self.assertNotIn("status", read_raw_sidecar(final))
        self.assertNotIn("state", read_raw_sidecar(final))

    def test_d_complete_overrides_past_deadline(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 1)
        snapshot = self._snapshot_bytes()
        calls_before = dict(camera.calls)

        statuses = self._statuses(self._slot_time(3) + timedelta(seconds=30))

        self.assertEqual(statuses[1]["status"], "COMPLETE")
        self.assertEqual(statuses[1]["raw_path"], "series/E2E0001.RW2")
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), calls_before)

    def test_e_pending_overrides_past_deadline(self):
        camera = AcquireCamera()
        self._failed_download_pending(camera, 1)
        snapshot = self._snapshot_bytes()
        calls_before = dict(camera.calls)

        statuses = self._statuses(self._slot_time(3) + timedelta(seconds=30))

        self.assertEqual(statuses[1]["status"], "UNRESOLVED")
        self.assertIsNone(statuses[1]["raw_path"])
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), calls_before)

    def test_e_journal_overrides_past_deadline(self):
        camera = AcquireCamera()
        self._uncertain_journal(camera, 1)

        statuses = self._statuses(self._slot_time(3) + timedelta(seconds=30))

        self.assertEqual(statuses[1]["status"], "UNRESOLVED")
        self.assertIsNone(statuses[1]["raw_path"])
        self.assertTrue(
            (self.series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )

    def test_f_recovered_past_slot_becomes_complete_never_missed(self):
        camera = AcquireCamera()
        self._failed_download_pending(camera, 1)
        late_now = self._slot_time(3) + timedelta(seconds=30)
        before = self._statuses(late_now)
        self.assertEqual(before[1]["status"], "UNRESOLVED")

        with mock.patch.object(
            recover_module, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            recovered = recover_series_provenance(camera, root=self.root)

        self.assertIsNotNone(recovered)
        self.assertEqual(camera.calls["capture"], 1)
        after = self._statuses(late_now)
        self.assertEqual(after[1]["status"], "COMPLETE")
        self.assertEqual(after[1]["raw_path"], "series/E2E0001.RW2")
        self.assertFalse(list(self.series_dir.glob("*.pending.json")))

    def test_g_empty_past_slot_stays_missed_across_inspections(self):
        snapshot = self._snapshot_bytes()
        first = self._statuses(self._slot_time(2) + timedelta(seconds=5))
        self.assertEqual(first[0]["status"], "MISSED")
        self.assertEqual(self._snapshot_bytes(), snapshot)

        second = self._statuses(self._slot_time(4) + timedelta(seconds=5))

        self.assertEqual(second[0]["status"], "MISSED")
        self.assertEqual(self._snapshot_bytes(), snapshot)

    def test_h_missed_never_returns_to_future_when_clock_advances(self):
        snapshot = self._snapshot_bytes()
        self.assertEqual(
            self._statuses(self._slot_time(0) - timedelta(seconds=1))[0][
                "status"
            ],
            "FUTURE",
        )
        self.assertEqual(
            self._statuses(self._slot_time(0))[0]["status"], "MISSED"
        )
        self.assertEqual(
            self._statuses(self._slot_time(1))[0]["status"], "MISSED"
        )
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_i_multiple_empty_deadlines_derive_multiple_missed(self):
        statuses = self._statuses(self._slot_time(2) + timedelta(seconds=30))
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["MISSED", "MISSED", "MISSED", "FUTURE"],
        )
        self.assertEqual(
            [entry["series_index"] for entry in statuses], [0, 1, 2, 3]
        )
        self.assertEqual(
            [entry["planned_time"] for entry in statuses],
            [self._slot_time(i) for i in range(4)],
        )

    def test_j_resume_does_not_fill_missed_slots(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        plan_before = read_manifest(self.root)["series_plan"]

        clock = MutableClock(self._slot_time(2) + timedelta(seconds=30))
        self._resume(camera, clock, sleep=clock.sleep)

        self.assertEqual(camera.calls["capture"], 2)
        self.assertEqual(camera.calls["download_media"], 2)
        statuses = series_slot_status(self.root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "MISSED", "COMPLETE"],
        )
        self.assertEqual(self._sidecar_indices(), [0, 3])
        plan_after = read_manifest(self.root)["series_plan"]
        self.assertEqual(plan_after, plan_before)
        self.assertNotIn(2, self._sidecar_indices())

    def test_k_status_inspection_is_strictly_read_only(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 2)
        snapshot = self._snapshot_bytes()
        calls_before = dict(camera.calls)

        statuses = self._statuses(self._slot_time(2) + timedelta(seconds=10))

        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE", "MISSED", "UNRESOLVED", "FUTURE"],
        )
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), calls_before)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def _sidecar_indices(self):
        return sorted(
            read_raw_sidecar(path)["series_index"]
            for path in self.series_dir.glob("*.json")
        )


@unittest.skipIf(lumix_acquire is None, "tools not available")
class SeriesStatusSummaryTests(unittest.TestCase):
    """Verify the thin read-only aggregation returned by series status summary.

    The summary must reuse the authoritative slot-status derivation rather than
    introduce a second interpretation of the frozen timeline.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(
            self.root,
            acquisition_minutes=3,
            step_minutes=1,
            start_delay_minutes=0,
        )
        self.planned_start = datetime.fromisoformat(
            read_manifest(self.root)["series_plan"]["planned_start"]
        )

    @property
    def series_dir(self):
        return self.root / "series"

    def _slot_time(self, index):
        return self.planned_start + timedelta(seconds=60 * index)

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def _complete_slot(self, camera, index):
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            return acquire_series_slot(
                camera,
                root=self.root,
                series_index=index,
                host_clock=MutableClock(self._slot_time(index)),
                settle_seconds=0,
            )

    def _failed_download_pending(self, camera, index):
        camera.download_error = LumixConnectionError(
            operation="download_media",
            message="offline",
        )
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=index,
                    host_clock=MutableClock(self._slot_time(index)),
                    settle_seconds=0,
                    download_attempts=1,
                )
        camera.download_error = None

    def _assert_invariants(self, summary):
        self.assertEqual(
            sum(summary["counts"].values()), summary["total"]
        )
        self.assertEqual(summary["total"], len(summary["slots"]))

    def test_a_all_future_summary(self):
        summary = series_status_summary(
            self.root, now=self._slot_time(0) - timedelta(seconds=1)
        )

        self.assertEqual(
            set(summary), {"total", "counts", "slots"}
        )
        self.assertEqual(summary["total"], 4)
        self.assertEqual(
            summary["counts"],
            {
                "COMPLETE": 0,
                "MISSED": 0,
                "UNRESOLVED": 0,
                "FUTURE": 4,
            },
        )
        self.assertEqual(
            [slot["series_index"] for slot in summary["slots"]],
            [0, 1, 2, 3],
        )
        self.assertEqual(
            [slot["planned_time"] for slot in summary["slots"]],
            [self._slot_time(i) for i in range(4)],
        )
        self._assert_invariants(summary)

    def test_b_mixed_four_state_summary(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 2)

        summary = series_status_summary(
            self.root, now=self._slot_time(2) + timedelta(seconds=10)
        )

        self.assertEqual(
            summary["counts"],
            {
                "COMPLETE": 1,
                "MISSED": 1,
                "UNRESOLVED": 1,
                "FUTURE": 1,
            },
        )
        self.assertEqual(
            [slot["series_index"] for slot in summary["slots"]],
            [0, 1, 2, 3],
        )
        self.assertEqual(
            summary["slots"][0]["status"], "COMPLETE"
        )
        self.assertEqual(
            summary["slots"][0]["raw_path"], "series/E2E0001.RW2"
        )
        self.assertEqual(summary["slots"][1]["raw_path"], None)
        self.assertEqual(summary["slots"][2]["raw_path"], None)
        self.assertEqual(summary["slots"][3]["raw_path"], None)
        self._assert_invariants(summary)

    def test_c_strict_read_only(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 2)
        snapshot = self._snapshot_bytes()
        calls_before = dict(camera.calls)

        summary = series_status_summary(
            self.root, now=self._slot_time(2) + timedelta(seconds=10)
        )

        self.assertEqual(summary["counts"]["UNRESOLVED"], 1)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), calls_before)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_d_summary_reflects_derived_time_change(self):
        snapshot = self._snapshot_bytes()

        before = series_status_summary(
            self.root, now=self._slot_time(0) - timedelta(seconds=1)
        )
        self.assertEqual(before["counts"]["FUTURE"], 4)
        self.assertEqual(before["counts"]["MISSED"], 0)

        after = series_status_summary(
            self.root, now=self._slot_time(0)
        )
        self.assertEqual(after["counts"]["FUTURE"], 3)
        self.assertEqual(after["counts"]["MISSED"], 1)

        self.assertEqual(self._snapshot_bytes(), snapshot)

    def test_e_complete_session_summary(self):
        camera = AcquireCamera()
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            for index in range(4):
                acquire_series_slot(
                    camera,
                    root=self.root,
                    series_index=index,
                    host_clock=MutableClock(self._slot_time(index)),
                    settle_seconds=0,
                )
        calls_before = dict(camera.calls)

        summary = series_status_summary(
            self.root, now=self._slot_time(4) + timedelta(seconds=5)
        )

        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["counts"]["COMPLETE"], 4)
        self.assertEqual(summary["counts"]["MISSED"], 0)
        self.assertEqual(summary["counts"]["UNRESOLVED"], 0)
        self.assertEqual(summary["counts"]["FUTURE"], 0)
        for slot in summary["slots"]:
            self.assertIsNotNone(slot["raw_path"])
        self.assertEqual(
            [slot["series_index"] for slot in summary["slots"]],
            [0, 1, 2, 3],
        )
        self.assertEqual(dict(camera.calls), calls_before)
        self._assert_invariants(summary)

    def test_f_downtime_missed_summary(self):
        camera = AcquireCamera()
        self._complete_slot(camera, 0)
        self._failed_download_pending(camera, 1)
        with mock.patch.object(
            recover_module, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            recover_series_provenance(camera, root=self.root)
        self._complete_slot(camera, 3)

        summary = series_status_summary(
            self.root, now=self._slot_time(3) + timedelta(seconds=30)
        )

        self.assertEqual(summary["counts"]["COMPLETE"], 3)
        self.assertEqual(summary["counts"]["MISSED"], 1)
        self.assertEqual(summary["counts"]["UNRESOLVED"], 0)
        self.assertEqual(summary["counts"]["FUTURE"], 0)
        self.assertEqual(
            summary["slots"][2]["status"], "MISSED"
        )
        self.assertEqual(
            summary["slots"][2]["planned_time"], self._slot_time(2)
        )
        self.assertEqual(
            [slot["series_index"] for slot in summary["slots"]],
            [0, 1, 2, 3],
        )
        self._assert_invariants(summary)

    def test_g_unresolved_reported_not_auto_recovered(self):
        camera = AcquireCamera()
        self._failed_download_pending(camera, 1)
        pending_path = next(self.series_dir.glob("*.pending.json"))
        pending_before = pending_path.read_bytes()
        snapshot = self._snapshot_bytes()
        calls_before = dict(camera.calls)

        summary = series_status_summary(
            self.root, now=self._slot_time(1) + timedelta(seconds=30)
        )

        self.assertEqual(summary["counts"]["UNRESOLVED"], 1)
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertEqual(self._snapshot_bytes(), snapshot)
        self.assertEqual(dict(camera.calls), calls_before)

    def test_h_invalid_experiment_propagates(self):
        camera = AcquireCamera()
        self._failed_download_pending(camera, 1)
        pending_path = next(self.series_dir.glob("*.pending.json"))
        pending = read_pending_provenance(pending_path)
        pending["series_index"] = 7
        write_pending_provenance(
            pending_path,
            item_id=pending["item_id"],
            raw_filename=pending["raw_filename"],
            host_timestamp=datetime.fromisoformat(
                pending["host_timestamp"]
            ),
            source_roi=pending["source_roi"],
            requested_iso=pending["requested"]["iso"],
            requested_aperture=pending["requested"]["aperture"],
            requested_shutter_seconds=pending["requested"][
                "shutter_seconds"
            ],
            measurement_id=pending.get("measurement_id"),
            snr_esample=pending.get("snr_esample"),
            series_index=7,
        )
        snapshot = self._snapshot_bytes()

        with self.assertRaises(ExperimentError):
            series_status_summary(
                self.root, now=self._slot_time(2)
            )

        self.assertEqual(self._snapshot_bytes(), snapshot)

    def test_i_now_forwarded_exactly_once(self):
        status_call = mock.Mock(wraps=lumix_acquire.series_slot_status)

        with mock.patch.object(
            lumix_acquire, "series_slot_status", status_call
        ):
            series_status_summary(self.root, now=T0)

        status_call.assert_called_once_with(self.root, now=T0)


@unittest.skipIf(lumix_acquire is None, "tools not available")
class LongSeriesOfflineTests(unittest.TestCase):
    """Stress-test a 12-hour, 145-slot session entirely offline.

    The run traverses the real production stack with deterministic 17-second
    processing overhead per slot. Because that overhead remains below the
    five-minute interval, every original absolute deadline should remain
    achievable without scheduler drift.
    """

    def test_long_12h_5min_145_slots_normal_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "experiment"
        create_experiment(root, acquisition=ACQUISITION)
        plan_series(
            root,
            acquisition_minutes=720,
            step_minutes=5,
            start_delay_minutes=5,
        )
        plan = read_manifest(root)["series_plan"]
        self.assertEqual(plan["interval_seconds"], 300)
        self.assertEqual(plan["requested_count"], 145)
        planned_start = datetime.fromisoformat(plan["planned_start"])
        last_planned = planned_start + timedelta(seconds=144 * 300)
        self.assertEqual(
            last_planned, planned_start + timedelta(minutes=720)
        )

        frozen = {
            "experiment_id": read_manifest(root)["experiment_id"],
            "planned_start": plan["planned_start"],
            "interval_seconds": plan["interval_seconds"],
            "requested_count": plan["requested_count"],
        }

        clock = MutableClock(planned_start - timedelta(seconds=30))
        camera = ProcessingAcquireCamera(clock, processing_seconds=17)

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            result = run_series(
                camera,
                root=root,
                clock=clock,
                sleep=clock.sleep,
                settle_seconds=0,
            )

        self.assertIsNone(result)
        self.assertEqual(camera.calls["capture"], 145)
        self.assertEqual(camera.calls["download_media"], 145)

        series_dir = root / "series"
        raws = list(series_dir.glob("*.RW2"))
        finals = list(series_dir.glob("*.json"))
        self.assertEqual(len(raws), 145)
        self.assertEqual(len(finals), 145)
        self.assertFalse(list(series_dir.glob("*.pending.json")))
        self.assertFalse(
            (series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertFalse(list(root.rglob("*.tmp")))

        indices = sorted(
            read_raw_sidecar(path)["series_index"] for path in finals
        )
        self.assertEqual(indices, list(range(145)))
        self.assertEqual(len(set(indices)), 145)

        sidecars_by_index = {}
        for final in finals:
            sidecar = read_raw_sidecar(final)
            index = sidecar["series_index"]
            self.assertNotIn(index, sidecars_by_index)
            sidecars_by_index[index] = sidecar
            expected_ms = int(
                (
                    planned_start
                    + timedelta(seconds=index * 300)
                ).timestamp()
                * 1000
            )
            self.assertEqual(sidecar["host_unix_ms"], expected_ms)
        self.assertEqual(sorted(sidecars_by_index), list(range(145)))
        self.assertEqual(len(sidecars_by_index), 145)

        self.assertEqual(len(clock.sleep_calls), 145)
        self.assertAlmostEqual(clock.sleep_calls[0], 30, delta=1e-6)
        for call in clock.sleep_calls[1:]:
            self.assertAlmostEqual(call, 283, delta=1e-6)

        self.assertEqual(
            clock.current,
            last_planned + timedelta(seconds=17),
        )

        statuses = series_slot_status(root, now=clock.current)
        self.assertEqual(len(statuses), 145)
        self.assertEqual(
            [entry["series_index"] for entry in statuses],
            list(range(145)),
        )
        self.assertEqual(
            [entry["status"] for entry in statuses],
            ["COMPLETE"] * 145,
        )
        self.assertTrue(
            all(entry["raw_path"] is not None for entry in statuses)
        )

        calls_before = dict(camera.calls)
        summary = series_status_summary(root, now=clock.current)
        self.assertEqual(summary["total"], 145)
        self.assertEqual(
            summary["counts"],
            {
                "COMPLETE": 145,
                "MISSED": 0,
                "UNRESOLVED": 0,
                "FUTURE": 0,
            },
        )
        self.assertEqual(len(summary["slots"]), 145)
        self.assertEqual(
            sum(summary["counts"].values()), 145
        )
        self.assertEqual(dict(camera.calls), calls_before)

        manifest = read_manifest(root)
        inventory = manifest["inventory"]
        self.assertEqual(len(inventory), 145)
        self.assertEqual(
            {entry["path"] for entry in inventory},
            {f"series/{raw.name}" for raw in raws},
        )
        sidecar_by_path = {
            f"series/{read_raw_sidecar(final)['raw_filename']}":
            read_raw_sidecar(final)
            for final in finals
        }
        for entry in inventory:
            sidecar = sidecar_by_path[entry["path"]]
            self.assertEqual(entry["host_unix_ms"], sidecar["host_unix_ms"])
        host_values = [entry["host_unix_ms"] for entry in inventory]
        self.assertEqual(host_values, sorted(host_values))
        self.assertEqual(
            host_values,
            [
                int(
                    (
                        planned_start
                        + timedelta(seconds=index * 300)
                    ).timestamp()
                    * 1000
                )
                for index in range(145)
            ],
        )

        plan_after = read_manifest(root)["series_plan"]
        self.assertEqual(
            read_manifest(root)["experiment_id"], frozen["experiment_id"]
        )
        self.assertEqual(plan_after["planned_start"], frozen["planned_start"])
        self.assertEqual(
            plan_after["interval_seconds"], frozen["interval_seconds"]
        )
        self.assertEqual(
            plan_after["requested_count"], frozen["requested_count"]
        )


@unittest.skipIf(lumix_acquire is None, "tools not available")
class SeriesInterruptionRecoveryResumeTests(unittest.TestCase):
    """Stress-test one interruption followed by conservative recovery and resume.

    A real pending-download failure is followed by simulated downtime that
    crosses planned slots. Resume must recover the captured slot without
    recapture, leave elapsed empty slots as derived ``MISSED``, rebuild the
    index, and finish only the remaining future slots on the original grid.
    """

    def test_single_interruption_recovery_resume_finish(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "experiment"
        create_experiment(root, acquisition=ACQUISITION)
        plan_series(
            root,
            acquisition_minutes=40,
            step_minutes=5,
            start_delay_minutes=5,
        )
        plan = read_manifest(root)["series_plan"]
        self.assertEqual(plan["interval_seconds"], 300)
        self.assertEqual(plan["requested_count"], 9)
        planned_start = datetime.fromisoformat(plan["planned_start"])

        frozen = {
            "experiment_id": read_manifest(root)["experiment_id"],
            "planned_start": plan["planned_start"],
            "interval_seconds": plan["interval_seconds"],
            "requested_count": plan["requested_count"],
        }

        clock = MutableClock(planned_start - timedelta(seconds=30))

        class OneShotDownloadFailCamera(ProcessingAcquireCamera):
            def __init__(self, clk, processing_seconds):
                super().__init__(clk, processing_seconds)
                self.fail_on_call = 3

            def download_media(self, uri, destination):
                self.calls["download_media"] += 1
                if self.calls["download_media"] == self.fail_on_call:
                    raise LumixConnectionError(
                        operation="download_media",
                        message="offline",
                    )
                self.clock.advance(self.processing_seconds)
                destination.write_bytes(RAW_SENTINEL)
                return _Stub(bytes_transferred=len(RAW_SENTINEL))

        camera = OneShotDownloadFailCamera(clock, 17)

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            with self.assertRaises(PendingDownloadError):
                run_series(
                    camera,
                    root=root,
                    clock=clock,
                    sleep=clock.sleep,
                    settle_seconds=0,
                    download_attempts=1,
                )

        self.assertEqual(camera.calls["capture"], 3)
        self.assertEqual(camera.calls["download_media"], 3)

        series_dir = root / "series"
        self.assertTrue((series_dir / "E2E0001.json").is_file())
        self.assertTrue((series_dir / "E2E0002.json").is_file())
        pendings = list(series_dir.glob("*.pending.json"))
        self.assertEqual(len(pendings), 1)
        pending = read_pending_provenance(pendings[0])
        self.assertEqual(pending["series_index"], 2)
        self.assertEqual(
            datetime.fromisoformat(pending["host_timestamp"]),
            planned_start + timedelta(minutes=10),
        )
        self.assertFalse((series_dir / "E2E0003.json").exists())
        self.assertFalse(
            (series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(
            [entry["path"] for entry in read_manifest(root)["inventory"]],
            ["series/E2E0001.RW2", "series/E2E0002.RW2"],
        )

        restart_time = planned_start + timedelta(minutes=22)
        clock.advance(
            (restart_time - clock.current).total_seconds()
        )
        self.assertEqual(clock.current, restart_time)

        statuses = series_slot_status(root, now=restart_time)
        self.assertEqual(
            [entry["status"] for entry in statuses],
            [
                "COMPLETE",
                "COMPLETE",
                "UNRESOLVED",
                "MISSED",
                "MISSED",
                "FUTURE",
                "FUTURE",
                "FUTURE",
                "FUTURE",
            ],
        )

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            recover_module, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            resume_series(
                camera,
                root=root,
                clock=clock,
                sleep=clock.sleep,
                settle_seconds=0,
                download_attempts=1,
            )

        self.assertEqual(camera.calls["capture"], 7)
        self.assertEqual(camera.calls["download_media"], 8)

        sidecars_by_index = {}
        for final in series_dir.glob("*.json"):
            sidecar = read_raw_sidecar(final)
            index = sidecar["series_index"]
            self.assertNotIn(index, sidecars_by_index)
            sidecars_by_index[index] = sidecar
        self.assertEqual(
            sorted(sidecars_by_index), [0, 1, 2, 5, 6, 7, 8]
        )
        for index, sidecar in sidecars_by_index.items():
            self.assertEqual(
                sidecar["host_unix_ms"],
                int(
                    (
                        planned_start
                        + timedelta(seconds=index * 300)
                    ).timestamp()
                    * 1000
                ),
            )

        self.assertEqual(
            clock.sleep_calls,
            [30, 283, 283, 163, 283, 283, 283],
        )

        final_statuses = series_slot_status(root, now=clock.current)
        self.assertEqual(
            [entry["status"] for entry in final_statuses],
            [
                "COMPLETE",
                "COMPLETE",
                "COMPLETE",
                "MISSED",
                "MISSED",
                "COMPLETE",
                "COMPLETE",
                "COMPLETE",
                "COMPLETE",
            ],
        )

        summary = series_status_summary(root, now=clock.current)
        self.assertEqual(summary["total"], 9)
        self.assertEqual(
            summary["counts"],
            {
                "COMPLETE": 7,
                "MISSED": 2,
                "UNRESOLVED": 0,
                "FUTURE": 0,
            },
        )

        inventory = read_manifest(root)["inventory"]
        self.assertEqual(len(inventory), 7)
        self.assertEqual(
            {entry["path"] for entry in inventory},
            {
                "series/E2E0001.RW2",
                "series/E2E0002.RW2",
                "series/E2E0003.RW2",
                "series/E2E0004.RW2",
                "series/E2E0005.RW2",
                "series/E2E0006.RW2",
                "series/E2E0007.RW2",
            },
        )
        sidecar_by_path = {
            f"series/{read_raw_sidecar(final)['raw_filename']}":
            read_raw_sidecar(final)
            for final in series_dir.glob("*.json")
        }
        for entry in inventory:
            self.assertEqual(
                entry["host_unix_ms"],
                sidecar_by_path[entry["path"]]["host_unix_ms"],
            )
        self.assertEqual(
            len({entry["path"] for entry in inventory}), 7
        )

        self.assertFalse(list(series_dir.glob("*.pending.json")))
        self.assertFalse(
            (series_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertFalse(list(root.rglob("*.tmp")))

        plan_after = read_manifest(root)["series_plan"]
        self.assertEqual(
            read_manifest(root)["experiment_id"], frozen["experiment_id"]
        )
        self.assertEqual(plan_after["planned_start"], frozen["planned_start"])
        self.assertEqual(
            plan_after["interval_seconds"], frozen["interval_seconds"]
        )
        self.assertEqual(
            plan_after["requested_count"], frozen["requested_count"]
        )
"""Additional ACQ-A tests - minimal but covering required cases"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock
from datetime import datetime, timedelta, timezone
import os

@unittest.skipIf(preflight_start_experiment is None, "tools not available")
class AcqAPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "exp"
        create_experiment(self.root, acquisition=ACQUISITION)

    def test_A_fresh_accepted(self):
        manifest, ref = preflight_start_experiment(self.root)
        self.assertIsNone(ref)
        self.assertEqual(manifest["inventory"], [])
        self.assertIsNone(manifest["reference"])

    def test_B_planned_rejected(self):
        plan_series(self.root, acquisition_minutes=10, step_minutes=5, start_delay_minutes=0)
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(self.root)

    def test_C_inventory_non_empty_rejected(self):
        # manually create inventory
        manifest = read_manifest(self.root)
        # create a dummy RW2 and sidecar to make inventory valid? Actually for preflight we just need inventory != []
        # We can directly write manifest with inventory via internal file manipulation
        # Use write_manifest with inventory containing a valid path but file may not exist - still inventory != []
        # preflight checks inventory == [] before checking files, so it will reject regardless of file existence
        manifest["inventory"] = [{"path": "series/E2E0001.RW2", "host_unix_ms": 123}]
        from lumix_g7.experiment import write_manifest
        # Need to create the file so write_manifest's validation passes? write_manifest validates inventory entries are valid paths, which they are, so it will succeed
        # But it also checks that reference and series plan are valid, which they are
        # It does not check file existence for inventory, only path format
        write_manifest(self.root, manifest)
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(self.root)

    def test_D_series_non_empty_rejected(self):
        (self.root / "series" / "x.RW2").write_bytes(b"x")
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(self.root)

    def test_E_reference_none_with_artifact_rejected(self):
        (self.root / "reference" / "a.RW2").write_bytes(b"x")
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(self.root)

    def test_F_registered_reference_accepted(self):
        # create reference via acquire_reference
        cam = AcquireCamera()
        from lumix_g7.models import SettingValue, MenuInfo, MenuItem
        import datetime as dt
        cam.get_setting = lambda n: SettingValue(n, 'color_temp', dt.datetime.now(dt.timezone.utc))
        item = MenuItem('menu_item_id_whitebalance_color_temp', {'option2': '5000'}, ())
        cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            dest = acquire_reference(cam, root=self.root, settle_seconds=0)
        before = (self.root / "manifest.json").read_bytes()
        manifest, ref = preflight_start_experiment(self.root)
        self.assertEqual(ref, dest)
        self.assertEqual((self.root / "manifest.json").read_bytes(), before)

    def test_G_extra_artifact_rejected(self):
        cam = AcquireCamera()
        from lumix_g7.models import SettingValue, MenuInfo, MenuItem
        import datetime as dt
        cam.get_setting = lambda n: SettingValue(n, 'color_temp', dt.datetime.now(dt.timezone.utc))
        item = MenuItem('menu_item_id_whitebalance_color_temp', {'option2': '5000'}, ())
        cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            dest = acquire_reference(cam, root=self.root, settle_seconds=0)
        (self.root / "reference" / "extra.txt").write_text("x")
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(self.root)

    def test_H_symlink_rejected(self):
        link = Path(self.tmp.name) / "link_exp"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(link)

@unittest.skipIf(verify_camera_experiment_settings is None, "tools not available")
class VerifyCameraTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "exp"
        from lumix_g7.roi import AnalysisRoi
        setup = {"focal_length_mm": 18.0, "white_balance_kelvin": 5000, "roi": AnalysisRoi(0,0,100,100,image_width=100,image_height=100).to_dict()}
        create_experiment(self.root, acquisition=ACQUISITION, setup=setup)

    def _cam(self, iso=320, aperture=8.0, shutter="4000", includes_raw=True, includes_jpeg=True, kelvin="5000", mode="color_temp", menu_item=True):
        cam = AcquireCamera(iso=iso, aperture=aperture, shutter_display=shutter, includes_raw=includes_raw, includes_jpeg=includes_jpeg)
        from lumix_g7.models import SettingValue, MenuInfo, MenuItem
        import datetime as dt
        cam.get_setting = lambda n: SettingValue(n, mode, dt.datetime.now(dt.timezone.utc))
        if menu_item:
            item = MenuItem('menu_item_id_whitebalance_color_temp', {'option2': kelvin}, ())
            cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        else:
            cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (), '', dt.datetime.now(dt.timezone.utc))
        return cam

    def test_I_matching_succeeds(self):
        cam = self._cam()
        manifest = read_manifest(self.root)
        # need to set kelvin to match
        result = verify_camera_experiment_settings(cam, manifest)
        self.assertIsNotNone(result)

    def test_J_iso_mismatch(self):
        cam = self._cam(iso=640)
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_K_aperture_mismatch(self):
        cam = self._cam(aperture=5.6)
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_L_shutter_mismatch(self):
        cam = self._cam(shutter="20")
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_M_raw_only_rejects(self):
        cam = self._cam(includes_jpeg=False)
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_M1_jpeg_only_rejects(self):
        cam = self._cam(includes_raw=False)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, read_manifest(self.root))

    def test_N_wb_mode_rejects(self):
        cam = self._cam(mode="daylight")
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_O_menu_missing(self):
        cam = self._cam(menu_item=False)
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_P_malformed_option2(self):
        cam = self._cam(kelvin="bad")
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_P1_missing_option2_rejects(self):
        cam = self._cam()
        from lumix_g7.models import MenuInfo, MenuItem
        item = MenuItem("menu_item_id_whitebalance_color_temp", {}, ())
        cam.get_current_menu = lambda: MenuInfo("curmenu", None, None, None, (item,), "", T0)
        with self.assertRaisesRegex(RuntimeError, "option2"):
            verify_camera_experiment_settings(cam, read_manifest(self.root))

    def test_Q_different_kelvin(self):
        cam = self._cam(kelvin="5100")
        manifest = read_manifest(self.root)
        with self.assertRaises(RuntimeError):
            verify_camera_experiment_settings(cam, manifest)

    def test_R_none_skips(self):
        # setup WB None should skip
        root2 = Path(self.tmp.name) / "exp2"
        create_experiment(root2, acquisition=ACQUISITION, setup={"focal_length_mm": None, "white_balance_kelvin": None, "roi": None})
        cam = AcquireCamera()
        # cam without WB methods should still pass because WB is None skip
        # verify should not call get_setting
        manifest = read_manifest(root2)
        # patch to ensure not called
        cam.get_setting = lambda n: (_ for _ in ()).throw(AssertionError("should not be called"))
        cam.get_current_menu = lambda: (_ for _ in ()).throw(AssertionError("should not be called"))
        result = verify_camera_experiment_settings(cam, manifest)
        self.assertIsNotNone(result)

@unittest.skipIf(acquire_reference is None, "tools not available")
class AcquireReferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "exp"
        create_experiment(self.root, acquisition=ACQUISITION)

    def _wb_cam(self, iso=320, aperture=8.0, shutter="4000"):
        cam = AcquireCamera(iso=iso, aperture=aperture, shutter_display=shutter)
        from lumix_g7.models import SettingValue, MenuInfo, MenuItem
        import datetime as dt
        cam.get_setting = lambda n: SettingValue(n, 'color_temp', dt.datetime.now(dt.timezone.utc))
        item = MenuItem('menu_item_id_whitebalance_color_temp', {'option2': '5000'}, ())
        cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        return cam

    def test_success(self):
        cam = self._wb_cam()
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            dest = acquire_reference(cam, root=self.root, settle_seconds=0)
        self.assertEqual(cam.calls["capture"], 1)
        self.assertEqual(cam.calls["download_media"], 1)
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.parent, self.root / "reference")
        sidecar = read_raw_sidecar(dest.with_suffix(".json"))
        self.assertNotIn("series_index", sidecar)
        self.assertNotIn("measurement_id", sidecar)
        self.assertNotIn("snr_esample", sidecar)
        manifest = read_manifest(self.root)
        self.assertEqual(manifest["reference"], f"reference/{dest.name}")
        self.assertEqual(manifest["inventory"], [])
        self.assertEqual(manifest["series_plan"], {"interval_seconds": None, "requested_count": None, "planned_start": None})
        self.assertEqual(len(list((self.root / "series").iterdir())), 0)
        self.assertEqual(sorted(path.name for path in (self.root / "reference").iterdir()), [dest.name, dest.with_suffix(".json").name])
        self.assertFalse(list((self.root / "reference").glob("*.pending.json")))
        self.assertFalse((self.root / "reference" / CAPTURE_JOURNAL_FILENAME).exists())

    def test_verified_snapshot_is_used_once(self):
        root = Path(self.tmp.name) / "snapshot"
        create_experiment(root, acquisition=ACQUISITION, setup={"focal_length_mm": None, "white_balance_kelvin": None, "roi": None})
        cam = AcquireCamera()
        verified = {"iso": 320, "aperture": 8.0, "shutter_seconds": 0.00025, "shutter_display": "4000", "includes_raw": True, "includes_jpeg": True, "quality": "fine"}
        with mock.patch.object(lumix_acquire, "current_settings", side_effect=[verified, AssertionError("second readback")]) as readback, mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_acquire, "capture_and_stage_download", wraps=lumix_acquire.capture_and_stage_download) as capture:
            acquire_reference(cam, root=root, host_clock=lambda: T0)
        readback.assert_called_once_with(cam)
        self.assertEqual(capture.call_args.kwargs["requested_shutter"], "4000")
        self.assertEqual(capture.call_args.kwargs["settle_seconds"], 3.00025)

    def test_full_visible_roi(self):
        # setup ROI None
        root2 = Path(self.tmp.name) / "exp2"
        create_experiment(root2, acquisition=ACQUISITION, setup={"focal_length_mm": None, "white_balance_kelvin": None, "roi": None})
        cam = AcquireCamera()
        # for None WB, no need for WB
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            dest = acquire_reference(cam, root=root2, settle_seconds=0)
        sidecar = read_raw_sidecar(dest.with_suffix(".json"))
        # should be full visible
        self.assertEqual(sidecar["roi"]["image_width"], RAW_VISIBLE_WIDTH)
        self.assertEqual(sidecar["roi"]["left"], 0)

    def test_S_already_registered(self):
        cam = self._wb_cam()
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            dest = acquire_reference(cam, root=self.root, settle_seconds=0)
        cam2 = self._wb_cam()
        with self.assertRaises(RuntimeError):
            acquire_reference(cam2, root=self.root, settle_seconds=0)
        self.assertEqual(cam2.calls["capture"], 0)

@unittest.skipIf(run_start is None, "tools not available")
class RunStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "exp"
        create_experiment(self.root, acquisition=ACQUISITION)

    def _wb_cam(self):
        cam = AcquireCamera()
        from lumix_g7.models import SettingValue, MenuInfo, MenuItem
        import datetime as dt
        cam.get_setting = lambda n: SettingValue(n, 'color_temp', dt.datetime.now(dt.timezone.utc))
        item = MenuItem('menu_item_id_whitebalance_color_temp', {'option2': '5000'}, ())
        cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        return cam

    def _new_root(self, name):
        root = Path(self.tmp.name) / name
        create_experiment(root, acquisition=ACQUISITION)
        return root

    def _register_reference(self, root):
        camera = self._wb_cam()
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ):
            destination = acquire_reference(camera, root=root, settle_seconds=0)
        self.assertEqual(camera.calls["capture"], 1)
        return destination

    def _assert_unplanned(self, root):
        self.assertEqual(
            read_manifest(root)["series_plan"],
            {
                "interval_seconds": None,
                "requested_count": None,
                "planned_start": None,
            },
        )

    def test_reference_y_yes_and_normalized_input_capture_once(self):
        for index, answer in enumerate(("y", "  YES  ")):
            with self.subTest(answer=answer):
                root = self._new_root(f"reference-yes-{index}")
                camera = self._wb_cam()
                prompts = iter([answer, "n"])
                asked = []

                def prompt(question):
                    asked.append(question)
                    return next(prompts)

                with mock.patch.object(
                    lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
                ), mock.patch.object(
                    lumix_acquire,
                    "validate_experiment",
                    return_value=read_manifest(root),
                ), mock.patch.object(
                    lumix_acquire,
                    "acquire_reference",
                    wraps=lumix_acquire.acquire_reference,
                ) as reference_capture:
                    with self.assertRaises(RuntimeError) as raised:
                        run_start(
                            camera,
                            root=root,
                            acquisition_minutes=1,
                            step_minutes=1,
                            prompt=prompt,
                            display=lambda _: None,
                            settle_seconds=0,
                        )
                self.assertEqual(
                    str(raised.exception), "series start aborted by operator"
                )
                reference_capture.assert_called_once()
                self.assertEqual(camera.calls["capture"], 1)
                self.assertEqual(
                    asked,
                    [
                        "Is the reference target ready for capture? [y/N]: ",
                        "Are the experimental samples ready? [y/N]: ",
                    ],
                )

    def test_reference_n_no_and_empty_abort_exactly_without_capture(self):
        for index, answer in enumerate(("n", "no", "")):
            with self.subTest(answer=answer):
                root = self._new_root(f"reference-no-{index}")
                camera = self._wb_cam()
                with mock.patch.object(
                    lumix_acquire, "acquire_reference"
                ) as reference_capture:
                    with self.assertRaises(RuntimeError) as raised:
                        run_start(
                            camera,
                            root=root,
                            acquisition_minutes=1,
                            step_minutes=1,
                            prompt=lambda _: answer,
                            display=lambda _: None,
                            settle_seconds=0,
                        )
                self.assertEqual(
                    str(raised.exception),
                    "reference acquisition aborted by operator",
                )
                reference_capture.assert_not_called()
                self.assertEqual(camera.calls["capture"], 0)
                self.assertIsNone(read_manifest(root)["reference"])
                self._assert_unplanned(root)

    def test_invalid_reference_answer_reprompts_before_capture(self):
        root = self._new_root("reference-invalid-no")
        camera = self._wb_cam()
        answers = iter(["later", "n"])
        outputs = []
        with mock.patch.object(lumix_acquire, "acquire_reference") as reference_capture:
            def prompt(question):
                reference_capture.assert_not_called()
                self.assertEqual(
                    question, "Is the reference target ready for capture? [y/N]: "
                )
                return next(answers)

            with self.assertRaises(RuntimeError) as raised:
                run_start(
                    camera,
                    root=root,
                    acquisition_minutes=1,
                    step_minutes=1,
                    prompt=prompt,
                    display=outputs.append,
                    settle_seconds=0,
                )
        self.assertEqual(
            str(raised.exception), "reference acquisition aborted by operator"
        )
        self.assertIn("Please answer y or n.", outputs)
        reference_capture.assert_not_called()
        self.assertEqual(camera.calls["capture"], 0)

    def test_invalid_reference_answer_then_y_captures_once(self):
        root = self._new_root("reference-invalid-yes")
        camera = self._wb_cam()
        answers = iter(["later", "y", "n"])
        outputs = []
        reference_answers = {0, 1}
        prompt_count = {"value": 0}

        def prompt(question):
            if prompt_count["value"] in reference_answers:
                self.assertEqual(camera.calls["capture"], 0)
            prompt_count["value"] += 1
            return next(answers)

        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            lumix_acquire, "validate_experiment", return_value=read_manifest(root)
        ), mock.patch.object(
            lumix_acquire,
            "acquire_reference",
            wraps=lumix_acquire.acquire_reference,
        ) as reference_capture:
            with self.assertRaises(RuntimeError) as raised:
                run_start(
                    camera,
                    root=root,
                    acquisition_minutes=1,
                    step_minutes=1,
                    prompt=prompt,
                    display=outputs.append,
                    settle_seconds=0,
                )
        self.assertEqual(str(raised.exception), "series start aborted by operator")
        self.assertIn("Please answer y or n.", outputs)
        reference_capture.assert_called_once()
        self.assertEqual(camera.calls["capture"], 1)

    def test_reference_eof_aborts_exactly_without_capture(self):
        camera = self._wb_cam()
        with mock.patch.object(lumix_acquire, "acquire_reference") as reference_capture:
            with self.assertRaises(RuntimeError) as raised:
                run_start(
                    camera,
                    root=self.root,
                    acquisition_minutes=1,
                    step_minutes=1,
                    prompt=mock.Mock(side_effect=EOFError),
                    display=lambda _: None,
                    settle_seconds=0,
                )
        self.assertEqual(
            str(raised.exception), "reference acquisition aborted by operator"
        )
        reference_capture.assert_not_called()
        self.assertEqual(camera.calls["capture"], 0)

    def test_existing_reference_skips_reference_prompt_and_capture(self):
        destination = self._register_reference(self.root)
        camera = self._wb_cam()
        asked = []

        def prompt(question):
            asked.append(question)
            return "n"

        with mock.patch.object(
            lumix_acquire, "validate_experiment", return_value=read_manifest(self.root)
        ), mock.patch.object(lumix_acquire, "acquire_reference") as reference_capture:
            with self.assertRaises(RuntimeError) as raised:
                run_start(
                    camera,
                    root=self.root,
                    acquisition_minutes=1,
                    step_minutes=1,
                    prompt=prompt,
                    display=lambda _: None,
                    settle_seconds=0,
                )
        self.assertEqual(str(raised.exception), "series start aborted by operator")
        self.assertEqual(
            asked, ["Are the experimental samples ready? [y/N]: "]
        )
        reference_capture.assert_not_called()
        self.assertEqual(camera.calls["capture"], 0)
        self.assertEqual(read_manifest(self.root)["reference"], f"reference/{destination.name}")

    def test_samples_y_yes_and_normalized_input_permit_progress(self):
        for index, answer in enumerate(("y", "  YES  ")):
            with self.subTest(answer=answer):
                root = self._new_root(f"samples-yes-{index}")
                self._register_reference(root)
                camera = self._wb_cam()
                clock = MutableClock(T0)
                asked = []

                def prompt(question):
                    asked.append(question)
                    return answer

                with mock.patch.object(
                    lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
                ), mock.patch.object(
                    lumix_acquire,
                    "validate_experiment",
                    return_value=read_manifest(root),
                ), mock.patch.object(
                    lumix_acquire, "_now", return_value=T0
                ), mock.patch(
                    "lumix_g7.experiment._now", return_value=T0
                ):
                    result = run_start(
                        camera,
                        root=root,
                        acquisition_minutes=1,
                        step_minutes=1,
                        prompt=prompt,
                        display=lambda _: None,
                        settle_seconds=0,
                        clock=clock,
                        sleep=clock.sleep,
                    )
                self.assertIsNotNone(result)
                self.assertEqual(camera.calls["capture"], 2)
                self.assertEqual(
                    asked, ["Are the experimental samples ready? [y/N]: "]
                )
                self.assertEqual(
                    sorted(
                        read_raw_sidecar(path)["series_index"]
                        for path in (root / "series").glob("*.json")
                    ),
                    [0, 1],
                )

    def test_samples_n_no_and_empty_abort_preserving_reference(self):
        for index, answer in enumerate(("n", "no", "")):
            with self.subTest(answer=answer):
                root = self._new_root(f"samples-no-{index}")
                destination = self._register_reference(root)
                registered = read_manifest(root)["reference"]
                camera = self._wb_cam()
                with mock.patch.object(
                    lumix_acquire, "validate_experiment", return_value=read_manifest(root)
                ), mock.patch.object(lumix_acquire, "plan_series") as plan:
                    with self.assertRaises(RuntimeError) as raised:
                        run_start(
                            camera,
                            root=root,
                            acquisition_minutes=1,
                            step_minutes=1,
                            prompt=lambda _: answer,
                            display=lambda _: None,
                            settle_seconds=0,
                        )
                self.assertEqual(
                    str(raised.exception), "series start aborted by operator"
                )
                self.assertEqual(registered, f"reference/{destination.name}")
                self.assertEqual(read_manifest(root)["reference"], registered)
                self._assert_unplanned(root)
                plan.assert_not_called()
                self.assertEqual(camera.calls["capture"], 0)
                self.assertEqual(list((root / "series").iterdir()), [])

    def test_invalid_samples_answer_does_not_plan_before_later_no(self):
        root = self._new_root("samples-invalid-no")
        self._register_reference(root)
        camera = self._wb_cam()
        answers = iter(["later", "n"])
        outputs = []
        with mock.patch.object(
            lumix_acquire, "validate_experiment", return_value=read_manifest(root)
        ), mock.patch.object(lumix_acquire, "plan_series") as plan:
            def prompt(question):
                plan.assert_not_called()
                self.assertEqual(
                    question, "Are the experimental samples ready? [y/N]: "
                )
                return next(answers)

            with self.assertRaises(RuntimeError) as raised:
                run_start(
                    camera,
                    root=root,
                    acquisition_minutes=1,
                    step_minutes=1,
                    prompt=prompt,
                    display=outputs.append,
                    settle_seconds=0,
                )
        self.assertEqual(str(raised.exception), "series start aborted by operator")
        self.assertIn("Please answer y or n.", outputs)
        plan.assert_not_called()
        self.assertEqual(camera.calls["capture"], 0)

    def test_invalid_samples_answer_then_y_plans_once(self):
        root = self._new_root("samples-invalid-yes")
        self._register_reference(root)
        camera = self._wb_cam()
        clock = MutableClock(T0)
        answers = iter(["later", "y"])
        outputs = []
        with mock.patch.object(
            lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()
        ), mock.patch.object(
            lumix_acquire, "validate_experiment", return_value=read_manifest(root)
        ), mock.patch.object(
            lumix_acquire, "_now", return_value=T0
        ), mock.patch(
            "lumix_g7.experiment._now", return_value=T0
        ), mock.patch.object(
            lumix_acquire, "plan_series", wraps=lumix_acquire.plan_series
        ) as plan:
            result = run_start(
                camera,
                root=root,
                acquisition_minutes=1,
                step_minutes=1,
                prompt=lambda _: next(answers),
                display=outputs.append,
                settle_seconds=0,
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertIsNotNone(result)
        self.assertIn("Please answer y or n.", outputs)
        plan.assert_called_once()
        self.assertEqual(camera.calls["capture"], 2)

    def test_samples_eof_aborts_exactly_without_planning_or_capture(self):
        root = self._new_root("samples-eof")
        destination = self._register_reference(root)
        registered = read_manifest(root)["reference"]
        camera = self._wb_cam()
        asked: list[str] = []

        def prompt(question: str) -> str:
            asked.append(question)
            raise EOFError

        with mock.patch.object(
            lumix_acquire, "validate_experiment", return_value=read_manifest(root)
        ), mock.patch.object(lumix_acquire, "verify_camera_experiment_settings") as verify, mock.patch.object(
            lumix_acquire, "plan_series"
        ) as plan, mock.patch.object(lumix_acquire, "acquire_series_slot") as slot, mock.patch.object(
            lumix_acquire, "run_series"
        ) as series:
            with self.assertRaises(RuntimeError) as raised:
                run_start(
                    camera,
                    root=root,
                    acquisition_minutes=1,
                    step_minutes=1,
                    prompt=prompt,
                    display=lambda _: None,
                    settle_seconds=0,
                )
            self.assertEqual(str(raised.exception), "series start aborted by operator")
            self.assertIsInstance(raised.exception.__cause__, EOFError)
        self.assertEqual(registered, f"reference/{destination.name}")
        self.assertEqual(read_manifest(root)["reference"], registered)
        self._assert_unplanned(root)
        verify.assert_not_called()
        plan.assert_not_called()
        slot.assert_not_called()
        series.assert_not_called()
        self.assertEqual(camera.calls["capture"], 0)
        self.assertEqual(list((root / "series").iterdir()), [])
        self.assertEqual(asked, ["Are the experimental samples ready? [y/N]: "])

    def test_zero_delay_captures_slot0(self):
        cam = AcquireCamera()
        from lumix_g7.models import SettingValue, MenuInfo, MenuItem
        import datetime as dt
        cam.get_setting = lambda n: SettingValue(n, 'color_temp', dt.datetime.now(dt.timezone.utc))
        item = MenuItem('menu_item_id_whitebalance_color_temp', {'option2': '5000'}, ())
        cam.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        # Use Processing camera with clock for series
        # For this test, use MutableClock
        # We will test via run_start with start_delay 0
        root2 = Path(self.tmp.name) / "exp2"
        from lumix_g7.roi import AnalysisRoi
        setup = {"focal_length_mm": 18.0, "white_balance_kelvin": 5000, "roi": AnalysisRoi(0,0,100,100,image_width=100,image_height=100).to_dict()}
        create_experiment(root2, acquisition=ACQUISITION, setup=setup)
        cam2 = AcquireCamera()
        cam2.get_setting = lambda n: SettingValue(n, 'color_temp', dt.datetime.now(dt.timezone.utc))
        cam2.get_current_menu = lambda: MenuInfo('curmenu', None, None, None, (item,), '', dt.datetime.now(dt.timezone.utc))
        clock = MutableClock(T0)
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_acquire, "validate_experiment", return_value=read_manifest(root2)), mock.patch.object(lumix_acquire, "_now", return_value=T0), mock.patch("lumix_g7.experiment._now", return_value=T0):
            prompts = iter(["y", "y"])
            result = run_start(cam2, root=root2, acquisition_minutes=1, step_minutes=1, start_delay_minutes=0, prompt=lambda _: next(prompts), display=lambda _: None, settle_seconds=0, clock=clock, sleep=clock.sleep)
            # Should have 1 ref + 2 series
            self.assertEqual(len(list((root2 / "series").glob("*.RW2"))), 2)
            statuses = series_slot_status(root2)
            self.assertEqual([s["status"] for s in statuses], ["COMPLETE", "COMPLETE"])
            indices = sorted(read_raw_sidecar(p)["series_index"] for p in (root2 / "series").glob("*.json"))
            self.assertEqual(indices, [0, 1])
            self.assertEqual(datetime.fromisoformat(read_manifest(root2)["series_plan"]["planned_start"]), T0)


@unittest.skipIf(run_start is None, "tools not available")
class AcqAFix1BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "exp"
        self.setup = {"focal_length_mm": 18.0, "white_balance_kelvin": None, "roi": JPEG_ROI.to_dict()}
        create_experiment(self.root, acquisition=ACQUISITION, setup=self.setup)

    def _capture_reference(self, root=None, camera=None):
        root = self.root if root is None else root
        camera = AcquireCamera() if camera is None else camera
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            return acquire_reference(camera, root=root, host_clock=lambda: T0, settle_seconds=0)

    def _unplanned(self):
        return read_manifest(self.root)["series_plan"] == {"interval_seconds": None, "requested_count": None, "planned_start": None}

    def test_reference_roi_and_invalid_clock_boundaries(self):
        cam = AcquireCamera()
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()):
            destination = acquire_reference(cam, root=self.root, host_clock=lambda: T0, settle_seconds=0)
        self.assertEqual(read_raw_sidecar(destination.with_suffix(".json"))["roi"], map_roi(JPEG_ROI, RAW_VISIBLE_WIDTH, RAW_VISIBLE_HEIGHT).to_dict())
        for value in (datetime(2026, 8, 19, 11, 41), "not-a-datetime"):
            root = Path(self.tmp.name) / f"clock-{str(value).replace(':', '-')[:8]}"
            create_experiment(root, acquisition=ACQUISITION, setup=self.setup)
            bad_cam = AcquireCamera()
            with self.assertRaises(ValueError):
                acquire_reference(bad_cam, root=root, host_clock=lambda value=value: value, settle_seconds=0)
            self.assertEqual(bad_cam.calls["capture"], 0)
            self.assertFalse(list((root / "reference").iterdir()))
            self.assertIsNone(read_manifest(root)["reference"])

    def test_reference_uncertain_capture_boundary(self):
        cam = AcquireCamera()
        cam.capture_error = LumixCaptureUncertainError("capture", "uncertain")
        with self.assertRaises(LumixCaptureUncertainError):
            self._capture_reference(camera=cam)
        journal = read_capture_journal(self.root / "reference" / CAPTURE_JOURNAL_FILENAME)
        self.assertNotIn("series_index", journal)
        self.assertEqual(cam.calls["capture"], 1)
        self.assertFalse(list((self.root / "reference").glob("*.pending.json")))
        self.assertFalse(list((self.root / "reference").glob("*.RW2")))
        self.assertIsNone(read_manifest(self.root)["reference"])
        self.assertTrue(self._unplanned())
        self.assertFalse(list((self.root / "series").iterdir()))

    def test_reference_download_finalization_and_registration_boundaries(self):
        for name in ("download", "finalize", "register"):
            root = Path(self.tmp.name) / name
            create_experiment(root, acquisition=ACQUISITION, setup=self.setup)
            cam = AcquireCamera()
            patches = [mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame())]
            if name == "download":
                cam.download_error = LumixConnectionError("download", "offline")
                kwargs = {"download_attempts": 1}
            elif name == "finalize":
                patches.append(mock.patch.object(lumix_acquire, "finalize_download_with_sidecar", side_effect=RuntimeError("finalize failed")))
                kwargs = {}
            else:
                patches.append(mock.patch.object(lumix_acquire, "register_reference", side_effect=RuntimeError("register failed")))
                kwargs = {}
            with patches[0]:
                if len(patches) > 1:
                    with patches[1]:
                        with self.assertRaises(RuntimeError):
                            acquire_reference(cam, root=root, host_clock=lambda: T0, settle_seconds=0, **kwargs)
                else:
                    with self.assertRaises(PendingDownloadError):
                        acquire_reference(cam, root=root, host_clock=lambda: T0, settle_seconds=0, **kwargs)
            reference = root / "reference"
            self.assertEqual(cam.calls["capture"], 1)
            self.assertIsNone(read_manifest(root)["reference"])
            self.assertEqual(read_manifest(root)["series_plan"], {"interval_seconds": None, "requested_count": None, "planned_start": None})
            if name == "download":
                pending = list(reference.glob("*.pending.json"))
                self.assertEqual(len(pending), 1)
                self.assertNotIn("series_index", read_pending_provenance(pending[0]))
                self.assertFalse((reference / CAPTURE_JOURNAL_FILENAME).exists())
            elif name == "finalize":
                self.assertEqual(len(list(reference.glob("*.RW2"))), 1)
                self.assertEqual(len(list(reference.glob("*.pending.json"))), 1)
            else:
                self.assertEqual(len(list(reference.glob("*.RW2"))), 1)
                self.assertEqual(len(list(reference.glob("*.json"))), 1)
                self.assertFalse(list(reference.glob("*.pending.json")))
                self.assertFalse((reference / CAPTURE_JOURNAL_FILENAME).exists())

    def test_real_validate_reference_before_plan(self):
        class ValidationFrame:
            metadata = _Stub(iso_speed=320, shutter_speed=0.00025, aperture=8.0, focal_length_mm=18.0, visible_width=RAW_VISIBLE_WIDTH, visible_height=RAW_VISIBLE_HEIGHT)
        cam = AcquireCamera()
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_g7_experiment, "_load_raw_frame_for_validation", return_value=ValidationFrame()), mock.patch.object(lumix_acquire, "plan_series", side_effect=RuntimeError("validated")):
            prompts = iter(["y", "y"])
            with mock.patch.object(lumix_acquire, "_now", return_value=T0), mock.patch.object(lumix_g7_experiment, "_now", return_value=T0):
                with self.assertRaisesRegex(RuntimeError, "validated"):
                    run_start(cam, root=self.root, acquisition_minutes=1, step_minutes=1, prompt=lambda _: next(prompts), display=lambda _: None, settle_seconds=0, clock=MutableClock(T0), sleep=lambda _: None)
        self.assertIsNotNone(read_manifest(self.root)["reference"])

    def test_validation_failure_precedes_samples_and_plan(self):
        cam = AcquireCamera()
        sentinel = RuntimeError("validation failed")
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_acquire, "validate_experiment", side_effect=sentinel), mock.patch.object(lumix_acquire, "verify_camera_experiment_settings", wraps=lumix_acquire.verify_camera_experiment_settings) as verify, mock.patch.object(lumix_acquire, "plan_series") as plan, mock.patch.object(lumix_acquire, "acquire_series_slot") as slot, mock.patch.object(lumix_acquire, "run_series") as series:
            with self.assertRaisesRegex(RuntimeError, "validation failed"):
                run_start(cam, root=self.root, acquisition_minutes=1, step_minutes=1, prompt=lambda _: "y", display=lambda _: None, settle_seconds=0)
        self.assertIsNotNone(read_manifest(self.root)["reference"])
        self.assertEqual(verify.call_count, 1)
        plan.assert_not_called(); slot.assert_not_called(); series.assert_not_called()

    def test_second_verification_order_and_failure(self):
        events = []
        planned = read_manifest(self.root)
        planned["series_plan"] = {"interval_seconds": 60, "requested_count": 1, "planned_start": T0.isoformat()}
        with mock.patch.object(lumix_acquire, "acquire_reference", side_effect=lambda *a, **k: events.append("reference") or self.root / "reference" / "x.RW2"), mock.patch.object(lumix_acquire, "validate_experiment", side_effect=lambda root: events.append("validate")), mock.patch.object(lumix_acquire, "verify_camera_experiment_settings", side_effect=lambda *a: events.append("verify")), mock.patch.object(lumix_acquire, "plan_series", side_effect=lambda *a, **k: events.append("plan") or planned), mock.patch.object(lumix_acquire, "wait_until_planned_time", side_effect=lambda *a, **k: events.append("wait")), mock.patch.object(lumix_acquire, "acquire_series_slot", side_effect=lambda *a, **k: events.append("slot")), mock.patch.object(lumix_acquire, "run_series", side_effect=lambda *a, **k: events.append("series")):
            run_start(AcquireCamera(), root=self.root, acquisition_minutes=1, step_minutes=1, prompt=lambda _: "y", display=lambda _: None)
        self.assertEqual(events, ["reference", "validate", "verify", "plan", "wait", "slot", "series"])

        root = Path(self.tmp.name) / "verify-failure"
        create_experiment(root, acquisition=ACQUISITION, setup=self.setup)
        cam = AcquireCamera()
        original = lumix_acquire.verify_camera_experiment_settings
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_acquire, "validate_experiment", return_value=read_manifest(root)), mock.patch.object(lumix_acquire, "verify_camera_experiment_settings", side_effect=[original(cam, read_manifest(root)), RuntimeError("changed")]) as verify, mock.patch.object(lumix_acquire, "plan_series") as plan:
            with self.assertRaisesRegex(RuntimeError, "changed"):
                run_start(cam, root=root, acquisition_minutes=1, step_minutes=1, prompt=lambda _: "y", display=lambda _: None, settle_seconds=0)
        self.assertEqual(verify.call_count, 2)
        self.assertIsNotNone(read_manifest(root)["reference"])
        self.assertIsNone(read_manifest(root)["series_plan"]["planned_start"])
        plan.assert_not_called()

    def test_planning_failure_reuses_reference(self):
        cam = AcquireCamera()
        clock = MutableClock(T0)
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_acquire, "validate_experiment", return_value=read_manifest(self.root)), mock.patch.object(lumix_acquire, "_now", return_value=T0), mock.patch.object(lumix_g7_experiment, "_now", return_value=T0):
            prompts = iter(["y", "y"])
            with self.assertRaises(Exception):
                run_start(cam, root=self.root, acquisition_minutes=1, step_minutes=0.6, prompt=lambda _: next(prompts), display=lambda _: None, settle_seconds=0, clock=clock, sleep=clock.sleep)
            self.assertIsNotNone(read_manifest(self.root)["reference"])
            self.assertTrue(self._unplanned())
            prompts = iter(["y"])
            run_start(cam, root=self.root, acquisition_minutes=1, step_minutes=1, prompt=lambda message: self.fail("reference prompt repeated") if message == "Is the reference target ready for capture? [y/N]: " else next(prompts), display=lambda _: None, settle_seconds=0, clock=clock, sleep=clock.sleep)
        self.assertEqual(cam.calls["capture"], 3)

    def test_positive_delay_and_slot_zero_failures(self):
        cam = AcquireCamera()
        clock = MutableClock(T0)
        with mock.patch.object(lumix_acquire, "load_raw_frame", return_value=_FakeRawFrame()), mock.patch.object(lumix_acquire, "validate_experiment", return_value=read_manifest(self.root)), mock.patch.object(lumix_acquire, "_now", return_value=T0), mock.patch.object(lumix_g7_experiment, "_now", return_value=T0):
            prompts = iter(["y", "y"])
            run_start(cam, root=self.root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=1, prompt=lambda _: next(prompts), display=lambda _: None, settle_seconds=0, clock=clock, sleep=clock.sleep)
        self.assertEqual(clock.sleep_calls, [60.0, 60.0])
        self.assertEqual(sorted(read_raw_sidecar(p)["series_index"] for p in (self.root / "series").glob("*.json")), [0, 1])
        self.assertEqual(datetime.fromisoformat(read_manifest(self.root)["series_plan"]["planned_start"]), T0 + timedelta(minutes=1))

        for failure, target in ((RuntimeError("wait failed"), "wait_until_planned_time"), (RuntimeError("slot failed"), "acquire_series_slot")):
            root = Path(self.tmp.name) / target
            create_experiment(root, acquisition=ACQUISITION, setup=self.setup)
            wait_patch = mock.patch.object(lumix_acquire, "wait_until_planned_time", side_effect=failure if target == "wait_until_planned_time" else None)
            slot_patch = mock.patch.object(lumix_acquire, "acquire_series_slot", side_effect=failure if target == "acquire_series_slot" else None)
            with mock.patch.object(lumix_acquire, "acquire_reference", return_value=root / "reference" / "x.RW2"), mock.patch.object(lumix_acquire, "validate_experiment"), mock.patch.object(lumix_acquire, "verify_camera_experiment_settings"), mock.patch.object(lumix_acquire, "plan_series", return_value={**read_manifest(root), "series_plan": {"interval_seconds": 60, "requested_count": 1, "planned_start": T0.isoformat()}}), wait_patch, slot_patch as slot, mock.patch.object(lumix_acquire, "run_series") as series:
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    run_start(AcquireCamera(), root=root, acquisition_minutes=1, step_minutes=1, prompt=lambda _: "y", display=lambda _: None)
            if target == "wait_until_planned_time":
                slot.assert_not_called()
            else:
                self.assertEqual(slot.call_count, 1)
                self.assertEqual(slot.call_args.kwargs["series_index"], 0)
            series.assert_not_called()

    def test_reference_and_series_symlinks_are_rejected(self):
        for name in ("reference", "series"):
            root = Path(self.tmp.name) / name
            create_experiment(root, acquisition=ACQUISITION)
            target = Path(self.tmp.name) / f"{name}-target"
            target.mkdir()
            (root / name).rmdir()
            try:
                (root / name).symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with self.assertRaises(RuntimeError):
                preflight_start_experiment(root)

    def test_registered_reference_transient_is_rejected_byte_preserving(self):
        self._capture_reference()
        transient = self.root / "reference" / "orphan.pending.json"
        transient.write_bytes(b"opaque pending artifact")
        before = {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with self.assertRaises(RuntimeError):
            preflight_start_experiment(self.root)
        after = {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(after, before)

@unittest.skipIf(lumix_acquire is None, "tools not available")
class AcqBCliTests(unittest.TestCase):
    def _camera_factory(self):
        factory = mock.MagicMock()
        camera = mock.MagicMock()
        factory.return_value.__enter__.return_value = camera
        return factory, camera

    def test_start_dispatches_default_and_custom_options(self):
        factory, camera = self._camera_factory()
        with mock.patch.object(lumix_acquire, "LumixCamera", factory), mock.patch.object(lumix_acquire, "run_start") as start, mock.patch.object(lumix_acquire, "resume_series") as resume, mock.patch.object(lumix_acquire, "series_status_summary") as status:
            self.assertEqual(lumix_acquire.main(["start", "C:/experiment", "--acquisition-minutes", "180", "--step-minutes", "10"]), 0)
            start.assert_called_once_with(camera, root=Path("C:/experiment"), acquisition_minutes=180.0, step_minutes=10.0, start_delay_minutes=0.0)
            factory.assert_called_once_with("192.168.54.1")
            factory.return_value.__enter__.assert_called_once_with()
            factory.return_value.__exit__.assert_called_once()
            resume.assert_not_called(); status.assert_not_called()

        factory, camera = self._camera_factory()
        with mock.patch.object(lumix_acquire, "LumixCamera", factory), mock.patch.object(lumix_acquire, "run_start") as start:
            self.assertEqual(lumix_acquire.main(["start", "C:/experiment", "--acquisition-minutes", "180", "--step-minutes", "10", "--host", "192.168.1.25", "--start-delay-minutes", "2.5"]), 0)
        factory.assert_called_once_with("192.168.1.25")
        self.assertEqual(start.call_args.kwargs["start_delay_minutes"], 2.5)

    def test_start_required_options_fail_before_camera(self):
        for argv in (("start", "C:/experiment", "--step-minutes", "10"), ("start", "C:/experiment", "--acquisition-minutes", "180")):
            factory, _ = self._camera_factory()
            with mock.patch.object(lumix_acquire, "LumixCamera", factory):
                with self.assertRaises(SystemExit):
                    lumix_acquire.main(list(argv))
            factory.assert_not_called()

    def test_resume_dispatch_and_rejects_timing(self):
        factory, camera = self._camera_factory()
        with mock.patch.object(lumix_acquire, "LumixCamera", factory), mock.patch.object(lumix_acquire, "resume_series") as resume, mock.patch.object(lumix_acquire, "run_start") as start:
            self.assertEqual(lumix_acquire.main(["resume", "C:/experiment"]), 0)
            resume.assert_called_once_with(camera, root=Path("C:/experiment"))
            start.assert_not_called()
            factory.assert_called_once_with("192.168.54.1")
        factory, camera = self._camera_factory()
        with mock.patch.object(lumix_acquire, "LumixCamera", factory), mock.patch.object(lumix_acquire, "resume_series") as resume:
            self.assertEqual(lumix_acquire.main(["resume", "C:/experiment", "--host", "192.168.1.25"]), 0)
        factory.assert_called_once_with("192.168.1.25")
        resume.assert_called_once_with(camera, root=Path("C:/experiment"))
        factory, _ = self._camera_factory()
        with mock.patch.object(lumix_acquire, "LumixCamera", factory):
            with self.assertRaises(SystemExit):
                lumix_acquire.main(["resume", "C:/experiment", "--step-minutes", "10"])
        factory.assert_not_called()

    def test_status_is_offline_and_preserves_summary_order(self):
        summary = {
            "total": 2,
            "counts": {"COMPLETE": 1, "MISSED": 0, "UNRESOLVED": 0, "FUTURE": 1},
            "slots": [
                {"series_index": 3, "planned_time": T0, "status": "COMPLETE", "raw_path": "series/three.RW2"},
                {"series_index": 7, "planned_time": T0 + timedelta(minutes=1), "status": "FUTURE", "raw_path": None},
            ],
        }
        with mock.patch.object(lumix_acquire, "LumixCamera", side_effect=AssertionError("status must stay offline")) as factory, mock.patch.object(lumix_acquire, "series_status_summary", return_value=summary) as status, mock.patch.object(lumix_acquire, "run_start") as start, mock.patch.object(lumix_acquire, "resume_series") as resume, mock.patch.object(lumix_acquire, "acquire_reference") as reference, mock.patch("builtins.print") as output:
            self.assertEqual(lumix_acquire.main(["status", "C:/experiment"]), 0)
        status.assert_called_once_with(Path("C:/experiment"))
        factory.assert_not_called(); start.assert_not_called(); resume.assert_not_called(); reference.assert_not_called()
        lines = [call.args[0] for call in output.call_args_list]
        self.assertIn("total=2 complete=1 missed=0 unresolved=0 future=1", lines[0])
        self.assertTrue(lines[1].startswith("3  "))
        self.assertTrue(lines[2].startswith("7  "))
        self.assertIn(T0.isoformat(), lines[1])
        self.assertTrue(lines[2].endswith("-"))

    def test_reference_command_is_not_available(self):
        with mock.patch.object(lumix_acquire, "LumixCamera") as factory, mock.patch.object(lumix_acquire, "acquire_reference") as reference:
            with self.assertRaises(SystemExit):
                lumix_acquire.main(["reference", "C:/experiment"])
        factory.assert_not_called()
        reference.assert_not_called()

    def test_dispatch_exceptions_propagate(self):
        factory, _ = self._camera_factory()
        start_error = RuntimeError("start sentinel")
        with mock.patch.object(lumix_acquire, "LumixCamera", factory), mock.patch.object(lumix_acquire, "run_start", side_effect=start_error):
            with self.assertRaises(RuntimeError) as caught:
                lumix_acquire.main(["start", "C:/experiment", "--acquisition-minutes", "1", "--step-minutes", "1"])
        self.assertIs(caught.exception, start_error)
        factory, _ = self._camera_factory()
        resume_error = RuntimeError("resume sentinel")
        with mock.patch.object(lumix_acquire, "LumixCamera", factory), mock.patch.object(lumix_acquire, "resume_series", side_effect=resume_error):
            with self.assertRaises(RuntimeError) as caught:
                lumix_acquire.main(["resume", "C:/experiment"])
        self.assertIs(caught.exception, resume_error)
        status_error = RuntimeError("status sentinel")
        with mock.patch.object(lumix_acquire, "LumixCamera", side_effect=AssertionError("no camera")) as factory, mock.patch.object(lumix_acquire, "series_status_summary", side_effect=status_error):
            with self.assertRaises(RuntimeError) as caught:
                lumix_acquire.main(["status", "C:/experiment"])
        self.assertIs(caught.exception, status_error)
        factory.assert_not_called()

    def test_source_order_and_only_three_commands(self):
        source = (TOOLS_DIR / "lumix_acquire.py").read_text(encoding="utf-8")
        self.assertLess(source.index("def main("), source.index('if __name__ == "__main__":'))
        self.assertEqual(sum(line.strip() == 'if __name__ == "__main__":' for line in source.splitlines()), 1)
        self.assertNotIn('add_parser("reference")', source)
        test_source = Path(__file__).read_text(encoding="utf-8")
        self.assertLess(test_source.index("class AcqBCliTests"), test_source.index("if __name__ == '__main__':"))
        self.assertEqual(sum(line.strip() == "if __name__ == '__main__':" for line in test_source.splitlines()), 1)


if __name__ == '__main__':
    unittest.main()
