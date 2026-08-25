"""
Lumix G7 Vision — Measurement tests

Exercises ``lumix_g7.measurement`` with synthetic RAW frames for the core
software-only checks and, when available, a real RAW sample for smoke coverage.
The suite verifies construction of analysis records, acquisition-setting
readback, CSV serialization, compact metrics export, temporal SNR composition,
and strict input validation.

No camera or physical capture is involved. Optional analysis dependencies are
detected at runtime so unsupported tests skip cleanly rather than turning the
measurement layer into a mandatory dependency of the core package.

Author: Roberto Moscetti
Version: 0.2.0
"""

import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

from lumix_g7.measurement import (
    ANALYSIS_CSV_COLUMNS,
    METRICS_CSV_COLUMNS,
    RawAnalysisRecord,
    TestMetricsResult,
    analysis_record_to_row,
    analyze_raw_record,
    analyze_test_metrics,
    append_analysis_csv,
    append_metrics_csv,
    build_analysis_record,
    metrics_record_to_row,
    verify_acquisition,
)
from lumix_g7.optimizer import SiteMetrics, raw_exposure_offset_ev
from lumix_g7.roi import AnalysisRoi

try:
    import numpy as np

    from lumix_g7.analysis.metrics import SiteTemporalSnr
except ImportError:  # The analysis stack is optional for the core package.
    np = None
    SiteTemporalSnr = None


def _column_index(name):
    return ANALYSIS_CSV_COLUMNS.index(name)

SITES = (
    SiteMetrics(label="R", mean_signal=0.1, p99_9=0.3, p99_99=0.4, clipped_fraction=0.0),
    SiteMetrics(label="G1", mean_signal=0.2, p99_9=0.6, p99_99=0.8, clipped_fraction=0.0),
    SiteMetrics(label="G2", mean_signal=0.21, p99_9=0.61, p99_99=0.79, clipped_fraction=0.0001),
    SiteMetrics(label="B", mean_signal=0.15, p99_9=0.4, p99_99=0.5, clipped_fraction=0.0),
)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class RawAnalysisRecordTests(unittest.TestCase):
    """Verify construction of complete analysis records from decoded RAW frames."""
    HOST_STAMP = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
    CAMERA_STAMP = datetime(2026, 8, 16, 11, 14, 26)

    def _gradient_frame(self, width=12, height=8):
        mosaic = np.asarray(
            [[100 + c for c in range(width)] for _ in range(height)],
            dtype=np.uint16,
        )
        return _raw_frame(mosaic)

    def _record(self, frame, roi):
        return build_analysis_record(frame, roi, self.HOST_STAMP)

    def _roi(self, left, top, right, bottom):
        return AnalysisRoi(left, top, right, bottom, image_width=12, image_height=8)

    def test_complete_record_from_synthetic_frame(self):
        frame = self._gradient_frame()
        record = self._record(frame, self._roi(0, 0, 12, 8))
        self.assertIsInstance(record, RawAnalysisRecord)
        self.assertEqual(record.raw_filename, "DO1000294.RW2")
        self.assertEqual(record.raw_iso, 320.0)
        self.assertEqual(record.raw_shutter_seconds, 1.3)
        self.assertEqual(record.raw_aperture, 8.0)
        self.assertEqual(record.focal_length_mm, 18.0)
        self.assertEqual(record.camera_timestamp, self.CAMERA_STAMP)
        self.assertEqual(record.host_timestamp, self.HOST_STAMP)
        self.assertEqual(
            (record.roi_left, record.roi_top, record.roi_right, record.roi_bottom),
            (0, 0, 12, 8),
        )
        self.assertEqual(len(record.roi_metrics), 4)
        self.assertEqual(len(record.full_metrics), 4)
        self.assertEqual(record.exposure_state_roi, "SAFE")
        self.assertEqual(record.exposure_state_full, "SAFE")

    def test_sharpness_present_in_record(self):
        record = self._record(self._gradient_frame(), self._roi(0, 0, 12, 8))
        self.assertGreater(record.sharpness_g1, 0.0)
        self.assertGreater(record.sharpness_g2, 0.0)
        self.assertAlmostEqual(
            record.sharpness_mean,
            (record.sharpness_g1 + record.sharpness_g2) / 2.0,
        )

    def test_roi_safe_while_full_frame_over(self):
        mosaic = np.asarray(
            [[(100 + c if c < 6 else 1023) for c in range(12)] for _ in range(8)],
            dtype=np.uint16,
        )
        frame = _raw_frame(mosaic)
        record = self._record(frame, self._roi(0, 0, 6, 8))
        self.assertEqual(record.exposure_state_roi, "SAFE")
        self.assertEqual(record.exposure_state_full, "OVER")
        roi_r = next(m for m in record.roi_metrics if m.label == "R")
        full_r = next(m for m in record.full_metrics if m.label == "R")
        self.assertLess(roi_r.p99_9, 1.0)
        self.assertGreaterEqual(full_r.p99_9, 1.0)

    def test_missing_raw_metadata_becomes_none(self):
        frame = _raw_frame(
            self._gradient_frame().mosaic,
            iso=None, shutter=None, aperture=None, focal=None,
            camera_timestamp=None,
        )
        record = self._record(frame, self._roi(0, 0, 12, 8))
        self.assertIsNone(record.raw_iso)
        self.assertIsNone(record.raw_shutter_seconds)
        self.assertIsNone(record.raw_aperture)
        self.assertIsNone(record.focal_length_mm)
        self.assertIsNone(record.camera_timestamp)

    def test_camera_and_host_timestamps_stay_distinct(self):
        record = self._record(self._gradient_frame(), self._roi(0, 0, 12, 8))
        self.assertEqual(record.camera_timestamp, self.CAMERA_STAMP)
        self.assertEqual(record.host_timestamp, self.HOST_STAMP)
        self.assertNotEqual(record.camera_timestamp, record.host_timestamp)
        self.assertIsNotNone(record.host_timestamp.tzinfo)

    def test_requested_settings_land_in_record(self):
        record = build_analysis_record(
            self._gradient_frame(),
            self._roi(0, 0, 12, 8),
            self.HOST_STAMP,
            requested_iso=320,
            requested_shutter_seconds=1.3,
            requested_aperture=8.0,
        )
        self.assertEqual(record.requested_iso, 320)
        self.assertEqual(record.requested_shutter_seconds, 1.3)
        self.assertEqual(record.requested_aperture, 8.0)
        self.assertTrue(record.iso_matches)
        self.assertTrue(record.shutter_matches)
        self.assertTrue(record.aperture_matches)
        self.assertTrue(record.acquisition_settings_match)

    def test_missing_raw_metadata_gives_none_matches(self):
        frame = _raw_frame(
            self._gradient_frame().mosaic,
            iso=None, shutter=None, aperture=None, focal=None,
            camera_timestamp=None,
        )
        record = build_analysis_record(
            frame,
            self._roi(0, 0, 12, 8),
            self.HOST_STAMP,
            requested_iso=320,
            requested_shutter_seconds=1.3,
            requested_aperture=8.0,
        )
        self.assertIsNone(record.iso_matches)
        self.assertIsNone(record.shutter_matches)
        self.assertIsNone(record.aperture_matches)
        self.assertIsNone(record.acquisition_settings_match)


class RequestedVsRawTests(unittest.TestCase):
    """Verify comparison between requested settings and RAW-reported acquisition data."""
    def test_all_matching_parameters(self):
        self.assertEqual(
            verify_acquisition(320.0, 1.3, 8.0, 320, 1.3, 8.0),
            (True, True, True, True),
        )

    def test_shutter_float32_tolerance(self):
        self.assertEqual(
            verify_acquisition(320.0, 1.2999999523162842, 8.0, 320, 1.3, 8.0),
            (True, True, True, True),
        )

    def test_long_shutter_float32_tolerance(self):
        self.assertEqual(
            verify_acquisition(320.0, 1.600000023841858, 8.0, 320, 1.6, 8.0),
            (True, True, True, True),
        )

    def test_aperture_small_tolerance(self):
        self.assertEqual(
            verify_acquisition(320.0, 1.3, 8.005, 320, 1.3, 8.0),
            (True, True, True, True),
        )
        self.assertEqual(
            verify_acquisition(320.0, 1.3, 8.1, 320, 1.3, 8.0),
            (True, True, False, False),
        )

    def test_one_mismatch_makes_overall_false(self):
        self.assertEqual(
            verify_acquisition(320.0, 1.0, 8.0, 320, 1.6, 8.0),
            (True, False, True, False),
        )

    def test_missing_raw_metadata_is_not_verifiable(self):
        self.assertEqual(
            verify_acquisition(None, 1.3, 8.0, 320, 1.3, 8.0),
            (None, True, True, None),
        )

    def test_overall_none_when_partially_unverifiable(self):
        self.assertEqual(
            verify_acquisition(320.0, None, 8.0, 320, 1.3, 8.0),
            (True, None, True, None),
        )


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class RawAnalysisCsvTests(unittest.TestCase):
    """Verify stable serialization of analysis records into the full CSV schema."""
    HOST_STAMP = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
    CAMERA_STAMP = datetime(2026, 8, 16, 11, 14, 26)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.csv_path = Path(self.tmp.name) / "analysis.csv"

    def _record(self, camera_stamp=CAMERA_STAMP, host_stamp=HOST_STAMP, requested=True):
        mosaic = np.asarray(
            [[(100 + c if c < 6 else 1023) for c in range(12)] for _ in range(8)],
            dtype=np.uint16,
        )
        frame = _raw_frame(mosaic)
        roi = AnalysisRoi(0, 0, 6, 8, image_width=12, image_height=8)
        record = build_analysis_record(
            frame,
            roi,
            host_stamp,
            requested_iso=320 if requested else None,
            requested_shutter_seconds=1.3 if requested else None,
            requested_aperture=8.0 if requested else None,
        )
        return RawAnalysisRecord(
            **{
                **record.__dict__,
                "camera_timestamp": camera_stamp,
            }
        )

    def test_csv_round_trip_with_core_columns(self):
        append_analysis_csv(self.csv_path, self._record())
        with self.csv_path.open("r", newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["raw_filename"], "DO1000294.RW2")
        self.assertEqual(row["requested_iso"], "320")
        self.assertEqual(row["requested_shutter_seconds"], "1.3")
        self.assertEqual(row["requested_aperture"], "8")
        self.assertEqual(row["raw_iso"], "320")
        self.assertEqual(row["raw_shutter_seconds"], "1.3")
        self.assertEqual(row["raw_aperture"], "8")
        self.assertEqual(row["focal_length_mm"], "18")
        self.assertEqual(row["camera_timestamp"], "2026-08-16T11:14:26")
        self.assertEqual(row["host_timestamp"], "2026-08-16T14:00:00.000+00:00")
        self.assertEqual(row["host_unix_ms"], "1786888800000")
        self.assertEqual(row["iso_matches"], "True")
        self.assertEqual(row["shutter_matches"], "True")
        self.assertEqual(row["aperture_matches"], "True")
        self.assertEqual(row["acquisition_settings_match"], "True")
        self.assertEqual(row["roi_left"], "0")
        self.assertEqual(row["roi_top"], "0")
        self.assertEqual(row["roi_right"], "6")
        self.assertEqual(row["roi_bottom"], "8")
        self.assertEqual(row["exposure_state_roi"], "SAFE")
        self.assertEqual(row["exposure_state_full"], "OVER")
        self.assertNotEqual(row["camera_timestamp"], row["host_timestamp"])
        for column in ("sharpness_g1", "sharpness_g2", "sharpness_mean"):
            self.assertTrue(row[column], column)
        self.assertNotEqual(row["roi_R_mean"], "")
        self.assertNotEqual(row["full_R_p99_9"], "")

    def test_host_unix_ms_is_whole_integer_from_host_timestamp(self):
        row = analysis_record_to_row(self._record())
        self.assertEqual(row[_column_index("host_unix_ms")], "1786888800000")
        self.assertEqual(int(row[_column_index("host_unix_ms")]) * 1.0 % 1, 0.0)

    def test_naive_host_timestamp_is_rejected(self):
        with self.assertRaises(ValueError) as context:
            analysis_record_to_row(
                self._record(host_stamp=datetime(2026, 8, 16, 14, 0, 0))
            )
        self.assertIn("timezone-aware", str(context.exception))

    def test_host_unix_ms_interval_matches_known_gap(self):
        later = self.HOST_STAMP + timedelta(milliseconds=1500)
        row_a = analysis_record_to_row(self._record(host_stamp=self.HOST_STAMP))
        row_b = analysis_record_to_row(self._record(host_stamp=later))
        unix = _column_index("host_unix_ms")
        self.assertEqual(int(row_b[unix]) - int(row_a[unix]), 1500)

    def test_host_unix_ms_not_derived_from_camera_timestamp(self):
        row = analysis_record_to_row(
            self._record(camera_stamp=datetime(2026, 8, 16, 11, 14, 26))
        )
        self.assertEqual(row[_column_index("host_unix_ms")], "1786888800000")
        self.assertNotEqual(
            row[_column_index("camera_timestamp")],
            row[_column_index("host_timestamp")],
        )

    def test_none_timestamp_exports_as_empty_cell(self):
        row = analysis_record_to_row(self._record(camera_stamp=None))
        self.assertEqual(row[_column_index("camera_timestamp")], "")
        self.assertNotEqual(row[_column_index("host_timestamp")], "")

    def test_append_writes_header_once(self):
        append_analysis_csv(self.csv_path, self._record())
        append_analysis_csv(self.csv_path, self._record())
        with self.csv_path.open("r", newline="", encoding="utf-8") as handle:
            lines = handle.readlines()
        self.assertEqual(lines[0].rstrip("\r\n"), ",".join(ANALYSIS_CSV_COLUMNS))
        self.assertEqual(len(lines), 3)

    def test_requested_and_match_columns_empty_without_request(self):
        row = analysis_record_to_row(self._record(requested=False))
        for name in (
            "requested_iso",
            "requested_shutter_seconds",
            "requested_aperture",
            "iso_matches",
            "shutter_matches",
            "aperture_matches",
            "acquisition_settings_match",
        ):
            self.assertEqual(row[_column_index(name)], "", name)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class RawAnalysisSmokeTests(unittest.TestCase):
    """Exercise the complete analysis path on a real RAW sample when available."""
    RAW = FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2"

    def test_analyze_real_raw(self):
        if not self.RAW.is_file():
            self.skipTest(f"sample RAW not available: {self.RAW}")
        try:
            import rawpy  # noqa: F401
        except ImportError:
            self.skipTest("analysis extra not installed")
        roi = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)
        host = datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)
        record = analyze_raw_record(self.RAW, roi, host)
        self.assertEqual(record.raw_iso, 320.0)
        self.assertAlmostEqual(record.raw_shutter_seconds, 1.0, places=6)
        self.assertEqual(record.raw_aperture, 8.0)
        self.assertEqual(record.focal_length_mm, 18.0)
        self.assertIsInstance(record.camera_timestamp, datetime)
        self.assertEqual(record.host_timestamp, host)
        self.assertIn(
            record.exposure_state_roi,
            ("SAFE", "OVER", "NEAR_WHITE", "BLACK_LIMITED"),
        )
        self.assertGreater(record.sharpness_mean, 0.0)
        self.assertEqual(len(record.roi_metrics), 4)
        self.assertEqual(len(record.full_metrics), 4)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class AnalyzeTestMetricsTests(unittest.TestCase):
    """Verify composition of one measurement from its primary RAW and replicas.

    The first RAW remains the authoritative analysis record. Additional frames
    contribute only to temporal SNR and never replace the primary measurement.
    """

    RAW = FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2"

    def _skip_unless_sample(self):
        if not self.RAW.is_file():
            self.skipTest(f"sample RAW not available: {self.RAW}")
        try:
            import rawpy  # noqa: F401
        except ImportError:
            self.skipTest("analysis extra not installed")

    def test_single_raw_has_no_temporal_snr(self):
        self._skip_unless_sample()
        roi = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)
        host = datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)
        result = analyze_test_metrics((self.RAW,), roi, host)
        self.assertIsInstance(result, TestMetricsResult)
        self.assertEqual(result.frame_count, 1)
        self.assertIsInstance(result.analysis, RawAnalysisRecord)
        self.assertEqual(result.analysis.raw_filename, self.RAW.name)
        self.assertEqual(result.analysis.host_timestamp, host)
        self.assertAlmostEqual(
            result.raw_ev,
            raw_exposure_offset_ev(result.analysis.roi_metrics),
            places=6,
        )
        self.assertIsNone(result.temporal_snr)

    def test_three_raws_compose_temporal_snr_over_the_same_frames(self):
        # Repeating the same RAW offline checks composition only: the first
        # frame remains the primary record and the same loaded frames feed temporal
        # SNR. This is not a measurement of photographic noise.
        self._skip_unless_sample()
        roi = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)
        host = datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)
        result = analyze_test_metrics((self.RAW, self.RAW, self.RAW), roi, host)
        self.assertEqual(result.frame_count, 3)
        self.assertIsInstance(result.analysis, RawAnalysisRecord)
        self.assertEqual(
            [snr.label for snr in result.temporal_snr], ["R", "G1", "G2", "B"]
        )
        for snr in result.temporal_snr:
            self.assertEqual(snr.frame_count, 3)

    def test_empty_sequence_raises_value_error(self):
        roi = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)
        host = datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):
            analyze_test_metrics((), roi, host)

    def test_requested_parameters_reach_record_and_verification(self):
        self._skip_unless_sample()
        roi = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)
        host = datetime(2026, 8, 16, 12, 0, 0, tzinfo=timezone.utc)
        result = analyze_test_metrics(
            (self.RAW,),
            roi,
            host,
            requested_iso=320,
            requested_shutter_seconds=1.0,
            requested_aperture=8.0,
        )
        record = result.analysis
        self.assertEqual(record.requested_iso, 320)
        self.assertAlmostEqual(record.requested_shutter_seconds, 1.0, places=6)
        self.assertEqual(record.requested_aperture, 8.0)
        self.assertIs(record.iso_matches, True)
        self.assertIs(record.shutter_matches, True)
        self.assertIs(record.aperture_matches, True)
        self.assertIs(record.acquisition_settings_match, True)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class ModuleImportTests(unittest.TestCase):
    """Protect the measurement module's public analysis-facing API."""
    def test_public_api_exposed(self):
        import lumix_g7.measurement as measurement

        for name in (
            "METRICS_CSV_COLUMNS",
            "TestMetricsResult",
            "analyze_test_metrics",
            "append_metrics_csv",
            "metrics_record_to_row",
        ):
            self.assertTrue(hasattr(measurement, name))


def _read_csv(path):
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class MetricsCsvTests(unittest.TestCase):
    """Verify the compact metrics CSV used for operator-facing measurements.

    The compact export combines acquisition settings, RAW_EV, selected ROI
    metrics, sharpness, focal length, and an optional complete four-site temporal
    SNR block.
    """

    HOST_STAMP = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
    ROI = AnalysisRoi(1152, 866, 3456, 2598, image_width=4608, image_height=3464)

    def _record(
        self,
        *,
        raw_iso=320.0,
        raw_shutter=1.3,
        raw_aperture=8.0,
        requested_iso=400,
        requested_shutter=0.5,
        requested_aperture=5.6,
        sharpness=0.42,
        focal=18.0,
    ):
        return RawAnalysisRecord(
            raw_path="dummy.RW2",
            raw_filename="DO1000001.RW2",
            host_timestamp=self.HOST_STAMP,
            roi_left=self.ROI.left,
            roi_top=self.ROI.top,
            roi_right=self.ROI.right,
            roi_bottom=self.ROI.bottom,
            exposure_state_roi="SAFE",
            roi_metrics=SITES,
            exposure_state_full="SAFE",
            full_metrics=SITES,
            sharpness_g1=0.0,
            sharpness_g2=0.0,
            sharpness_mean=sharpness,
            raw_iso=raw_iso,
            raw_shutter_seconds=raw_shutter,
            raw_aperture=raw_aperture,
            focal_length_mm=focal,
            requested_iso=requested_iso,
            requested_shutter_seconds=requested_shutter,
            requested_aperture=requested_aperture,
        )

    def _snr_metrics(self):
        return (
            SiteTemporalSnr("R", 3, 0.1, 0.02, 5.0, 13.9794, 100, 2),
            SiteTemporalSnr("G1", 3, 0.5, 0.05, 10.0, 20.0, 200, 0),
            SiteTemporalSnr("G2", 3, 0.4, 0.04, 10.0, 20.0, 190, 10),
            SiteTemporalSnr("B", 3, 0.2, 0.1, 2.0, 6.0206, 90, 15),
        )

    def _row(self, record, snr_esample, snr_metrics):
        return dict(
            zip(METRICS_CSV_COLUMNS, metrics_record_to_row(record, snr_esample, snr_metrics))
        )

    def test_exact_38_columns_header_and_order(self):
        # The compact CSV schema is fixed in both width and column order.
        self.assertEqual(len(METRICS_CSV_COLUMNS), 38)
        self.assertEqual(METRICS_CSV_COLUMNS[0], "raw_filename")
        self.assertEqual(METRICS_CSV_COLUMNS[-1], "B_excluded_clipped_count")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.csv"
            append_metrics_csv(path, self._record(), 3, None)
            rows = _read_csv(path)
            self.assertEqual(list(rows[0].keys()), list(METRICS_CSV_COLUMNS))

    def test_raw_metadata_preferred_over_requested(self):
        # RAW-reported acquisition settings take precedence over requested
        # values when the decoder provides them.
        row = self._row(self._record(), 3, None)
        self.assertEqual(row["ISO"], "320")
        self.assertEqual(row["aperture"], "8")
        self.assertEqual(row["shutter_s"], "1.3")

    def test_requested_fallback_when_raw_absent(self):
        # Requested settings are a fallback only when RAW metadata is absent.
        # Missing temporal SNR leaves the complete SNR block empty while retaining
        # the configured replica count.
        record = RawAnalysisRecord(
            raw_path="dummy.RW2",
            raw_filename="DO1000001.RW2",
            host_timestamp=self.HOST_STAMP,
            roi_left=self.ROI.left,
            roi_top=self.ROI.top,
            roi_right=self.ROI.right,
            roi_bottom=self.ROI.bottom,
            exposure_state_roi="SAFE",
            roi_metrics=SITES,
            exposure_state_full="SAFE",
            full_metrics=SITES,
            sharpness_g1=0.0,
            sharpness_g2=0.0,
            sharpness_mean=0.42,
            requested_iso=400,
            requested_shutter_seconds=0.5,
            requested_aperture=5.6,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.csv"
            append_metrics_csv(path, record, 3, None)
            rows = _read_csv(path)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["ISO"], "400")
            self.assertEqual(row["aperture"], "5.6")
            self.assertEqual(row["shutter_s"], "0.5")
            self.assertEqual(row["sharpness"], "0.42")
            self.assertEqual(
                row["RAW_EV"], f"{raw_exposure_offset_ev(SITES):.4f}"
            )
            self.assertEqual(row["snr_esample"], "3")
            for column in METRICS_CSV_COLUMNS[14:]:
                self.assertEqual(row[column], "")

    def test_scientific_values_from_roi_metrics(self):
        # Scientific summary fields are serialized from the measured ROI record.
        row = self._row(self._record(), 3, None)
        self.assertEqual(row["raw_filename"], "DO1000001.RW2")
        self.assertEqual(row["RAW_EV"], f"{raw_exposure_offset_ev(SITES):.4f}")
        self.assertEqual(row["G1_p99_9"], "0.6")
        self.assertEqual(row["G2_p99_9"], "0.61")
        self.assertEqual(row["G1_p99_99"], "0.8")
        self.assertEqual(row["G2_p99_99"], "0.79")
        self.assertEqual(row["G1_clip"], "0")
        self.assertEqual(row["G2_clip"], "0.0001")
        self.assertEqual(row["sharpness"], "0.42")
        self.assertEqual(row["focal_mm"], "18")

    def test_complete_temporal_snr_block(self):
        # Temporal SNR is persisted only as a complete four-site result.
        metrics = self._snr_metrics()
        row = self._row(self._record(), 3, metrics)
        self.assertEqual(row["snr_esample"], "3")
        for metric in metrics:
            self.assertEqual(row[f"{metric.label}_signal_mean"], f"{metric.signal_mean:g}")
            self.assertEqual(
                row[f"{metric.label}_temporal_noise"], f"{metric.temporal_noise:g}"
            )
            self.assertEqual(row[f"{metric.label}_SNR"], f"{metric.snr_linear:g}")
            self.assertEqual(row[f"{metric.label}_SNR_dB"], f"{metric.snr_db:g}")
            self.assertEqual(row[f"{metric.label}_valid_count"], str(metric.valid_count))
            self.assertEqual(
                row[f"{metric.label}_excluded_clipped_count"],
                str(metric.excluded_clipped_count),
            )

    def test_no_snr_metrics_all_snr_cells_empty(self):
        # Absence of an SNR result produces an entirely empty SNR block rather
        # than a partially populated measurement.
        row = self._row(self._record(), 3, None)
        self.assertEqual(row["snr_esample"], "3")
        for column in METRICS_CSV_COLUMNS[14:]:
            self.assertEqual(row[column], "")

    def test_header_written_once_and_previous_rows_preserved(self):
        # Appending preserves previous measurements and writes the header only once.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.csv"
            append_metrics_csv(path, self._record(), 3, None)
            append_metrics_csv(
                path,
                self._record(raw_iso=640.0, raw_shutter=0.25),
                3,
                None,
            )
            with path.open("r", newline="", encoding="utf-8") as handle:
                lines = [line for line in handle if line.strip()]
            self.assertEqual(len(lines), 3)
            rows = _read_csv(path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["ISO"], "320")
            self.assertEqual(rows[1]["ISO"], "640")


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class HostTimestampFormattingTests(unittest.TestCase):
    """Verify exact millisecond serialization of the timezone-aware host clock."""

    def _record(self, host, camera_stamp=None):
        return RawAnalysisRecord(
            raw_path="dummy.RW2",
            raw_filename="DO1000001.RW2",
            host_timestamp=host,
            camera_timestamp=camera_stamp,
            roi_left=0,
            roi_top=0,
            roi_right=6,
            roi_bottom=8,
            exposure_state_roi="SAFE",
            roi_metrics=SITES,
            exposure_state_full="SAFE",
            full_metrics=SITES,
            sharpness_g1=0.0,
            sharpness_g2=0.0,
            sharpness_mean=0.42,
        )

    # Host timestamps always expose explicit millisecond precision.
    def test_a_host_timestamp_zero_microsecond_exact_ms(self):
        host = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
        row = analysis_record_to_row(self._record(host))
        self.assertEqual(
            row[_column_index("host_timestamp")],
            "2026-08-16T14:00:00.000+00:00",
        )

    # Text and Unix-millisecond representations must describe the same instant.
    def test_b_host_timestamp_truncated_to_ms(self):
        host = datetime(2026, 8, 16, 14, 0, 0, 125678, tzinfo=timezone.utc)
        row = analysis_record_to_row(self._record(host))
        self.assertEqual(
            row[_column_index("host_timestamp")],
            "2026-08-16T14:00:00.125+00:00",
        )
        self.assertEqual(
            row[_column_index("host_unix_ms")],
            str(int(host.timestamp() * 1000)),
        )

    # Camera timestamps retain their independent native ISO representation.
    def test_c_camera_timestamp_formatting_unchanged(self):
        host = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
        camera = datetime(2026, 8, 16, 11, 14, 26, 125678)
        row = analysis_record_to_row(self._record(host, camera_stamp=camera))
        self.assertEqual(
            row[_column_index("camera_timestamp")],
            "2026-08-16T11:14:26.125678",
        )
        self.assertEqual(
            row[_column_index("host_timestamp")],
            "2026-08-16T14:00:00.000+00:00",
        )


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class CsvHeaderValidationTests(unittest.TestCase):
    """Verify existing CSV schemas before append so incompatible files are preserved."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.analysis_path = self.dir / "analysis.csv"
        self.metrics_path = self.dir / "metrics.csv"

    def _record(self):
        return RawAnalysisRecord(
            raw_path="dummy.RW2",
            raw_filename="DO1000001.RW2",
            host_timestamp=datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc),
            roi_left=0,
            roi_top=0,
            roi_right=6,
            roi_bottom=8,
            exposure_state_roi="SAFE",
            roi_metrics=SITES,
            exposure_state_full="SAFE",
            full_metrics=SITES,
            sharpness_g1=0.0,
            sharpness_g2=0.0,
            sharpness_mean=0.42,
        )

    def _write(self, path, header, row):
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            writer.writerow(row)

    # A compatible analysis CSV can be safely extended.
    def test_d_analysis_accepts_correct_existing_header(self):
        self._write(
            self.analysis_path,
            ANALYSIS_CSV_COLUMNS,
            ["a"] * len(ANALYSIS_CSV_COLUMNS),
        )
        append_analysis_csv(self.analysis_path, self._record())
        rows = _read_csv(self.analysis_path)
        self.assertEqual(len(rows), 2)

    # An incompatible analysis schema is rejected without modifying the file.
    def test_e_analysis_rejects_wrong_header_and_leaves_file_unchanged(self):
        self._write(self.analysis_path, ("wrong", "header"), ("x", "y"))
        before = self.analysis_path.read_bytes()
        with self.assertRaises(ValueError):
            append_analysis_csv(self.analysis_path, self._record())
        self.assertEqual(self.analysis_path.read_bytes(), before)

    # A compatible compact-metrics CSV can be safely extended.
    def test_f_metrics_accepts_correct_existing_header(self):
        self._write(self.metrics_path, METRICS_CSV_COLUMNS, ["a"] * 38)
        append_metrics_csv(self.metrics_path, self._record(), 3, None)
        rows = _read_csv(self.metrics_path)
        self.assertEqual(len(rows), 2)

    # An incompatible metrics schema is rejected without modifying the file.
    def test_g_metrics_rejects_wrong_header_and_leaves_file_unchanged(self):
        self._write(self.metrics_path, ("nope",), ("x",))
        before = self.metrics_path.read_bytes()
        with self.assertRaises(ValueError):
            append_metrics_csv(self.metrics_path, self._record(), 3, None)
        self.assertEqual(self.metrics_path.read_bytes(), before)

    def test_empty_file_writes_header_then_row(self):
        self.analysis_path.write_bytes(b"")
        append_analysis_csv(self.analysis_path, self._record())
        rows = _read_csv(self.analysis_path)
        self.assertEqual(len(rows), 1)


@unittest.skipUnless(np is not None, "numpy required (analysis extra not installed)")
class SnrInputValidationTests(unittest.TestCase):
    """Verify strict validation of compact temporal-SNR input before persistence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.metrics_path = Path(self.tmp.name) / "metrics.csv"

    def _record(self):
        return RawAnalysisRecord(
            raw_path="dummy.RW2",
            raw_filename="DO1000001.RW2",
            host_timestamp=datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc),
            roi_left=0,
            roi_top=0,
            roi_right=6,
            roi_bottom=8,
            exposure_state_roi="SAFE",
            roi_metrics=SITES,
            exposure_state_full="SAFE",
            full_metrics=SITES,
            sharpness_g1=0.0,
            sharpness_g2=0.0,
            sharpness_mean=0.42,
        )

    def _snr(self, label, frame_count=3):
        return SiteTemporalSnr(
            label, frame_count, 0.1, 0.02, 5.0, 13.9794, 100, 2
        )

    def _full(self, frame_count=3):
        return tuple(self._snr(label, frame_count) for label in ("R", "G1", "G2", "B"))

    # Temporal SNR requires at least the primary frame plus one repeat.
    def test_h_snr_esample_one_rejected(self):
        with self.assertRaises(ValueError):
            metrics_record_to_row(self._record(), 1, None)

    # Boolean values are not accepted as replica counts despite ``bool`` being an int subclass.
    def test_i_snr_esample_bool_rejected(self):
        with self.assertRaises(ValueError):
            metrics_record_to_row(self._record(), True, None)

    # A configured replica count may exist even when no valid SNR result was produced.
    def test_j_snr_metrics_none_valid_all_snr_cells_empty(self):
        row = metrics_record_to_row(self._record(), 3, None)
        self.assertEqual(row[13], "3")
        for cell in row[14:]:
            self.assertEqual(cell, "")

    # A complete four-site SNR result is accepted.
    def test_k_complete_four_site_result_valid(self):
        row = metrics_record_to_row(self._record(), 3, self._full())
        self.assertEqual(row[14], "0.1")
        self.assertEqual(row[15], "0.02")
        self.assertEqual(row[16], "5")
        self.assertEqual(row[17], "13.9794")

    # Partial four-site SNR results are rejected.
    def test_l_missing_site_rejected(self):
        partial = self._full()[:3]
        with self.assertRaises(ValueError):
            metrics_record_to_row(self._record(), 3, partial)

    # Duplicate CFA-site labels are ambiguous and rejected.
    def test_m_duplicate_site_rejected(self):
        dup = (self._snr("R"), self._snr("R"), self._snr("G2"), self._snr("B"))
        with self.assertRaises(ValueError):
            metrics_record_to_row(self._record(), 3, dup)

    # Only the canonical R/G1/G2/B site labels are valid.
    def test_n_unknown_site_rejected(self):
        bad = (self._snr("R"), self._snr("G1"), self._snr("G2"), self._snr("X"))
        with self.assertRaises(ValueError):
            metrics_record_to_row(self._record(), 3, bad)

    # Every site result must describe the same number of frames requested.
    def test_o_frame_count_mismatch_rejected(self):
        bad = (
            self._snr("R"),
            self._snr("G1"),
            self._snr("G2"),
            self._snr("B", frame_count=4),
        )
        with self.assertRaises(ValueError):
            metrics_record_to_row(self._record(), 3, bad)

    # Validation must complete before persistence so a bad result cannot corrupt
    # an existing metrics CSV.
    def test_p_failed_snr_validation_does_not_append(self):
        append_metrics_csv(self.metrics_path, self._record(), 3, None)
        before = self.metrics_path.read_bytes()
        partial = self._full()[:3]
        with self.assertRaises(ValueError):
            append_metrics_csv(self.metrics_path, self._record(), 3, partial)
        self.assertEqual(self.metrics_path.read_bytes(), before)


def _raw_frame(
    mosaic,
    *,
    path="DO1000294.RW2",
    iso=320.0,
    shutter=1.3,
    aperture=8.0,
    focal=18.0,
    camera_timestamp=RawAnalysisRecordTests.CAMERA_STAMP,
):
    from lumix_g7.analysis.raw import RawCfaSite, RawFrame, RawMetadata

    height, width = mosaic.shape
    metadata = RawMetadata(
        path=path,
        raw_width=width,
        raw_height=height,
        visible_width=width,
        visible_height=height,
        top_margin=0,
        left_margin=0,
        cfa_sites=(
            RawCfaSite(0, 0, 0, "R", "R"),
            RawCfaSite(0, 1, 1, "G", "G1"),
            RawCfaSite(1, 0, 1, "G", "G2"),
            RawCfaSite(1, 1, 2, "B", "B"),
        ),
        black_level_per_channel=(15, 16, 16, 15),
        white_level=1023,
        camera_white_level_per_channel=None,
        backend_name="fake",
        backend_version=None,
        iso_speed=iso,
        shutter_speed=shutter,
        aperture=aperture,
        focal_length_mm=focal,
        camera_timestamp=camera_timestamp,
    )
    return RawFrame(metadata=metadata, mosaic=np.asarray(mosaic, dtype=np.uint16))


if __name__ == "__main__":
    unittest.main()
