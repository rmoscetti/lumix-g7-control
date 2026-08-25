"""
Lumix G7 Vision — Sidecar provenance tests

Exercises the persistent provenance formats managed by ``lumix_g7.sidecar``:
final RAW sidecars, pending-download records, and capture journals. The suite
verifies exact schemas, timestamp precision, ROI and acquisition metadata,
measurement-group fields, series-slot identity, atomic writes, and strict
cross-schema validation.

These files are treated as durable recovery truth. Writers must never overwrite
unrelated artifacts, readers must reject malformed or ambiguous provenance, and
optional fields are either valid and explicit or absent rather than silently
repaired.

Author: Roberto Moscetti
Version: 0.2.0
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lumix_g7.roi import AnalysisRoi
from lumix_g7.sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    CAPTURE_JOURNAL_VERSION,
    PENDING_SCHEMA_VERSION,
    SIDECAR_SCHEMA_VERSION,
    SidecarError,
    delete_capture_journal,
    delete_pending_provenance,
    read_capture_journal,
    read_pending_provenance,
    read_raw_sidecar,
    set_sidecar_measurement,
    write_capture_journal,
    write_pending_provenance,
    write_raw_sidecar,
)

TZ = timezone(timedelta(hours=2))

ROI = AnalysisRoi(
    left=1152,
    top=866,
    right=3456,
    bottom=2598,
    image_width=4608,
    image_height=3464,
)

TS_MS = datetime(2026, 8, 18, 14, 3, 27, 125000, tzinfo=TZ)
TS_ZERO_MS = datetime(2026, 8, 18, 14, 3, 27, 0, tzinfo=TZ)
RAW_FILENAME = "P1000301.RW2"


def bare_kwargs():
    return dict(
        raw_filename=RAW_FILENAME,
        host_timestamp=TS_MS,
        roi=ROI,
        focal_length_mm=18.0,
        requested_iso=200,
        requested_aperture=5.6,
        requested_shutter_seconds=0.005,
    )


def pending_kwargs():
    return dict(
        item_id="12345678",
        raw_filename=RAW_FILENAME,
        host_timestamp=TS_MS,
        source_roi=ROI,
        requested_iso=200,
        requested_aperture=5.6,
        requested_shutter_seconds=0.005,
    )


def journal_kwargs():
    return dict(
        host_timestamp=TS_MS,
        baseline_item_ids=["DO1000002", "DO1000001"],
        source_roi=None,
        requested_iso=200,
        requested_aperture=5.6,
        requested_shutter_seconds=0.005,
    )


def dump(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


class SidecarTests(unittest.TestCase):
    """Verify final and pending provenance schemas, validation, and atomic safety."""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.sidecar_path = self.dir / "P1000301.json"
        self.pending_path = self.dir / "P1000301.pending.json"

    def write_bare(self, path=None, **overrides):
        kwargs = bare_kwargs()
        kwargs.update(overrides)
        write_raw_sidecar(path or self.sidecar_path, **kwargs)

    def write_pending(self, path=None, **overrides):
        kwargs = pending_kwargs()
        kwargs.update(overrides)
        write_pending_provenance(path or self.pending_path, **kwargs)

    def raw_json(self, path=None):
        return json.loads((path or self.sidecar_path).read_text(encoding="utf-8"))

    # A bare final sidecar has one exact canonical schema.
    def test_a_final_bare_sidecar_exact_schema(self):
        self.write_bare()
        payload = self.raw_json()
        self.assertEqual(
            set(payload.keys()),
            {
                "schema_version",
                "raw_filename",
                "host_timestamp",
                "host_unix_ms",
                "focal_length_mm",
                "roi",
                "requested",
            },
        )
        self.assertEqual(payload["schema_version"], SIDECAR_SCHEMA_VERSION)
        self.assertEqual(payload["raw_filename"], RAW_FILENAME)
        self.assertEqual(payload["focal_length_mm"], 18.0)
        self.assertEqual(
            set(payload["roi"].keys()),
            {
                "left",
                "top",
                "right",
                "bottom",
                "image_width",
                "image_height",
                "left_norm",
                "top_norm",
                "right_norm",
                "bottom_norm",
            },
        )
        self.assertEqual(
            set(payload["requested"].keys()),
            {"iso", "aperture", "shutter_seconds"},
        )
        self.assertEqual(payload["requested"]["iso"], 200)
        self.assertEqual(payload["requested"]["aperture"], 5.6)
        self.assertEqual(payload["requested"]["shutter_seconds"], 0.005)
        for forbidden in ("measurement_id", "snr_esample", "role", "path", "jpeg"):
            self.assertNotIn(forbidden, payload)

    # Host timestamps always serialize at exact millisecond precision.
    def test_b_timestamp_zero_milliseconds_formats_000(self):
        self.write_bare(host_timestamp=TS_ZERO_MS)
        self.assertEqual(
            self.raw_json()["host_timestamp"],
            "2026-08-18T14:03:27.000+02:00",
        )

    # C: non-zero milliseconds preserved
    def test_c_timestamp_nonzero_milliseconds(self):
        self.write_bare(host_timestamp=TS_MS)
        self.assertEqual(
            self.raw_json()["host_timestamp"],
            "2026-08-18T14:03:27.125+02:00",
        )

    # Text and Unix-millisecond timestamps must identify the same instant.
    def test_d_host_unix_ms_consistency(self):
        self.write_bare()
        self.assertEqual(
            self.raw_json()["host_unix_ms"], int(TS_MS.timestamp() * 1000)
        )

    # E: naive datetime rejected
    def test_e_naive_timestamp_rejected(self):
        with self.assertRaises(SidecarError):
            self.write_bare(host_timestamp=datetime(2026, 8, 18, 14, 3, 27, 125000))
        self.assertFalse(self.sidecar_path.exists())

    # F: focal value and null
    def test_f_focal_value_and_null(self):
        self.write_bare(focal_length_mm=18.0)
        self.assertEqual(read_raw_sidecar(self.sidecar_path)["focal_length_mm"], 18.0)
        self.write_bare(focal_length_mm=None)
        self.assertIsNone(self.raw_json()["focal_length_mm"])
        self.assertIsNone(read_raw_sidecar(self.sidecar_path)["focal_length_mm"])

    # ROI provenance round-trips with both pixel and normalized coordinates intact.
    def test_g_roi_complete_round_trip(self):
        self.write_bare()
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(AnalysisRoi.from_dict(payload["roi"]), ROI)
        self.assertEqual(payload["roi"]["left_norm"], 1152 / 4608)
        self.assertEqual(payload["roi"]["top_norm"], 866 / 3464)
        self.assertEqual(payload["roi"]["right_norm"], 3456 / 4608)
        self.assertEqual(payload["roi"]["bottom_norm"], 2598 / 3464)

    # H: bare sidecar has no measurement fields
    def test_h_bare_sidecar_no_measurement_fields(self):
        self.write_bare()
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertNotIn("measurement_id", payload)
        self.assertNotIn("snr_esample", payload)

    # Adding measurement-group identity must preserve all pre-existing provenance.
    def test_i_measurement_update_preserves_all_other_data(self):
        self.write_bare()
        set_sidecar_measurement(self.sidecar_path, "measurement-1", 3)
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(payload["measurement_id"], "measurement-1")
        self.assertEqual(payload["snr_esample"], 3)
        self.assertEqual(payload["raw_filename"], RAW_FILENAME)
        self.assertEqual(payload["host_timestamp"], "2026-08-18T14:03:27.125+02:00")
        self.assertEqual(payload["focal_length_mm"], 18.0)
        self.assertEqual(payload["roi"], ROI.to_dict())
        self.assertEqual(payload["requested"]["iso"], 200)
        self.assertEqual(
            set(payload.keys()),
            {
                "schema_version",
                "raw_filename",
                "host_timestamp",
                "host_unix_ms",
                "focal_length_mm",
                "measurement_id",
                "snr_esample",
                "roi",
                "requested",
            },
        )

    # Reapplying the same measurement identity is idempotent and byte-stable.
    def test_j_measurement_update_idempotent(self):
        self.write_bare()
        set_sidecar_measurement(self.sidecar_path, "measurement-1", 3)
        before = (self.sidecar_path).read_bytes()
        set_sidecar_measurement(self.sidecar_path, "measurement-1", 3)
        after = (self.sidecar_path).read_bytes()
        self.assertEqual(before, after)
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(payload["measurement_id"], "measurement-1")
        self.assertEqual(payload["snr_esample"], 3)

    # Existing measurement identity is immutable once persisted.
    def test_k_conflicting_measurement_update_rejected(self):
        self.write_bare()
        set_sidecar_measurement(self.sidecar_path, "measurement-1", 3)
        with self.assertRaises(SidecarError):
            set_sidecar_measurement(self.sidecar_path, "measurement-2", 3)
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(payload["measurement_id"], "measurement-1")
        self.assertEqual(payload["snr_esample"], 3)

    # ``measurement_id`` and ``snr_esample`` form one inseparable optional pair.
    def test_l_measurement_pairing_on_write(self):
        with self.assertRaises(SidecarError):
            self.write_bare(measurement_id="m1", snr_esample=None)
        with self.assertRaises(SidecarError):
            self.write_bare(measurement_id=None, snr_esample=3)
        with self.assertRaises(SidecarError):
            self.write_bare(measurement_id="m1", snr_esample=1)
        self.assertFalse(self.sidecar_path.exists())
        self.write_bare(measurement_id="m1", snr_esample=2)
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(payload["measurement_id"], "m1")
        self.assertEqual(payload["snr_esample"], 2)

    # Pending provenance records source-space ROI but no RAW-derived focal length.
    def test_m_pending_schema(self):
        self.write_pending()
        payload = self.raw_json(self.pending_path)
        self.assertEqual(
            set(payload.keys()),
            {
                "pending_version",
                "item_id",
                "raw_filename",
                "host_timestamp",
                "host_unix_ms",
                "source_roi",
                "requested",
            },
        )
        self.assertEqual(payload["pending_version"], PENDING_SCHEMA_VERSION)
        self.assertEqual(payload["item_id"], "12345678")
        self.assertNotIn("focal_length_mm", payload)
        self.assertNotIn("roi", payload)
        self.assertNotIn("schema_version", payload)
        self.assertEqual(payload["source_roi"], ROI.to_dict())
        self.assertEqual(payload["raw_filename"], RAW_FILENAME)

    # N: pending measurement fields optional, paired
    def test_n_pending_measurement_pairing(self):
        with self.assertRaises(SidecarError):
            self.write_pending(measurement_id="m1")
            self.write_pending(measurement_id="m1", snr_esample=None)
        with self.assertRaises(SidecarError):
            self.write_pending(measurement_id=None, snr_esample=3)
        self.write_pending(measurement_id="m1", snr_esample=3)
        payload = read_pending_provenance(self.pending_path)
        self.assertEqual(payload["measurement_id"], "m1")
        self.assertEqual(payload["snr_esample"], 3)

    # Atomic persistence must leave neither partial JSON nor stray temporary files.
    def test_o_atomic_write_no_partial_on_failure(self):
        missing_dir = self.dir / "missing" / "P1000301.json"
        with self.assertRaises(SidecarError):
            self.write_bare(path=missing_dir)
        self.assertFalse(missing_dir.exists())
        self.assertFalse((self.dir / "missing" / "P1000301.json.tmp").exists())
        self.write_bare()
        self.assertFalse((self.dir / "P1000301.json.tmp").exists())
        self.assertTrue(self.sidecar_path.exists())

    # Malformed or internally inconsistent persisted provenance is rejected.
    def test_p_wrong_schema_version_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["schema_version"] = 2
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_missing_required_key_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        del payload["raw_filename"]
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_pathlike_raw_filename_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        for bad in ("sub/P1000301.RW2", "sub\\P1000301.RW2", "P1000301.RW2/.."):
            payload["raw_filename"] = bad
            dump(self.sidecar_path, payload)
            with self.assertRaises(SidecarError):
                read_raw_sidecar(self.sidecar_path)

    def test_p_naive_timestamp_in_file_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["host_timestamp"] = "2026-08-18T14:03:27.125"
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_inconsistent_host_unix_ms_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["host_unix_ms"] = payload["host_unix_ms"] + 1
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_unreconstructible_roi_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        del payload["roi"]["left"]
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_inconsistent_roi_norm_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["roi"]["left_norm"] = 0.99
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_filename_mismatch_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["raw_filename"] = "DO1000001.RW2"
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_unpaired_measurement_in_file_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["snr_esample"] = 3
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_malformed_json_rejected(self):
        self.sidecar_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    def test_p_pending_file_not_mistaken_for_final(self):
        self.write_pending()
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.pending_path)

    def test_p_final_file_not_mistaken_for_pending(self):
        self.write_bare()
        with self.assertRaises(SidecarError):
            read_pending_provenance(self.sidecar_path)

    def test_p_pending_filename_mismatch_rejected(self):
        self.write_pending()
        payload = self.raw_json(self.pending_path)
        payload["raw_filename"] = "DO1000001.RW2"
        dump(self.pending_path, payload)
        with self.assertRaises(SidecarError):
            read_pending_provenance(self.pending_path)

    def test_p_pending_source_roi_mismatch_rejected(self):
        self.write_pending()
        payload = self.raw_json(self.pending_path)
        del payload["source_roi"]["top"]
        dump(self.pending_path, payload)
        with self.assertRaises(SidecarError):
            read_pending_provenance(self.pending_path)

    def test_delete_pending_provenance(self):
        self.write_pending()
        delete_pending_provenance(self.pending_path)
        self.assertFalse(self.pending_path.exists())
        delete_pending_provenance(self.pending_path)

    # Filesystem-safety and strict-schema regression coverage.

    # Sidecar writers must never be able to overwrite RAW data.
    def test_f1_a_raw_path_cannot_be_overwritten(self):
        raw = self.dir / "A.RW2"
        raw.write_bytes(b"RW2-SENTINEL")
        with self.assertRaises(SidecarError):
            write_raw_sidecar(
                raw,
                raw_filename="A.RW2",
                host_timestamp=TS_MS,
                roi=ROI,
                focal_length_mm=18.0,
                requested_iso=200,
                requested_aperture=5.6,
                requested_shutter_seconds=0.005,
            )
        self.assertEqual(raw.read_bytes(), b"RW2-SENTINEL")
        self.assertFalse((self.dir / "A.json").exists())
        self.assertFalse((self.dir / "A.RW2.tmp").exists())

    # Final sidecar basename must match the persisted RAW filename before writing.
    def test_f1_b_mismatched_final_basename_rejected_before_write(self):
        wrong = self.dir / "wrong.json"
        with self.assertRaises(SidecarError):
            write_raw_sidecar(
                wrong,
                raw_filename="A.RW2",
                host_timestamp=TS_MS,
                roi=ROI,
                focal_length_mm=18.0,
                requested_iso=200,
                requested_aperture=5.6,
                requested_shutter_seconds=0.005,
            )
        self.assertFalse(wrong.exists())
        self.assertFalse((self.dir / "wrong.json.tmp").exists())

    # Pending provenance is restricted to its dedicated filename convention.
    def test_f1_c_pending_writer_rejects_wrong_suffix(self):
        for name in ("A.json", "A.pending", "A.pending.txt"):
            wrong = self.dir / name
            with self.assertRaises(SidecarError):
                write_pending_provenance(
                    wrong,
                    item_id="12345678",
                    raw_filename="A.RW2",
                    host_timestamp=TS_MS,
                    source_roi=ROI,
                    requested_iso=200,
                    requested_aperture=5.6,
                    requested_shutter_seconds=0.005,
                )
            self.assertFalse(wrong.exists())

    # Pending cleanup must refuse unrelated files and preserve their bytes.
    def test_f1_d_delete_rejects_non_pending_paths(self):
        for name, content in (
            ("A.RW2", b"RAW-SENTINEL"),
            ("anything.txt", b"TXT-SENTINEL"),
            ("A.json", b"JSON-SENTINEL"),
            ("A.pending", b"PEND-SENTINEL"),
        ):
            path = self.dir / name
            path.write_bytes(content)
            with self.assertRaises(SidecarError):
                delete_pending_provenance(path)
            self.assertEqual(path.read_bytes(), content)

    # Persisted RAW identity is a filename only, never an arbitrary path.
    def test_f1_e_raw_filename_requires_rw2_and_no_components(self):
        for bad in (
            "foo.jpg",
            "foo.json",
            "../foo.RW2",
            "dir/foo.RW2",
            "C:\\dir\\foo.RW2",
            ".RW2",
        ):
            with self.assertRaises(SidecarError):
                write_raw_sidecar(
                    self.dir / "foo.json",
                    raw_filename=bad,
                    host_timestamp=TS_MS,
                    roi=ROI,
                    focal_length_mm=18.0,
                    requested_iso=200,
                    requested_aperture=5.6,
                    requested_shutter_seconds=0.005,
                )
            with self.assertRaises(SidecarError):
                write_pending_provenance(
                    self.dir / "foo.pending.json",
                    item_id="12345678",
                    raw_filename=bad,
                    host_timestamp=TS_MS,
                    source_roi=ROI,
                    requested_iso=200,
                    requested_aperture=5.6,
                    requested_shutter_seconds=0.005,
                )
        self.assertFalse((self.dir / "foo.json").exists())
        self.assertFalse((self.dir / "foo.pending.json").exists())

    # F: pending source_roi=None round-trip
    def test_f1_f_pending_source_roi_none_roundtrip(self):
        self.write_pending(source_roi=None)
        payload = self.raw_json(self.pending_path)
        self.assertIsNone(payload["source_roi"])
        read = read_pending_provenance(self.pending_path)
        self.assertIsNone(read["source_roi"])
        self.assertEqual(read["item_id"], "12345678")

    # A final sidecar requires a concrete RAW-space ROI.
    def test_f1_g_final_roi_none_invalid(self):
        with self.assertRaises(SidecarError):
            self.write_bare(roi=None)
        self.assertFalse(self.sidecar_path.exists())
        self.write_bare()
        payload = self.raw_json()
        payload["roi"] = None
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    # H: exact ".000" timestamp accepted (read-side)
    def test_f1_h_exact_000_timestamp_accepted(self):
        self.write_bare(host_timestamp=TS_ZERO_MS)
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(payload["host_timestamp"], "2026-08-18T14:03:27.000+02:00")

    # I: exact ".125" timestamp accepted (read-side)
    def test_f1_i_exact_125_timestamp_accepted(self):
        self.write_bare(host_timestamp=TS_MS)
        payload = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(payload["host_timestamp"], "2026-08-18T14:03:27.125+02:00")

    # Persisted timestamps require an explicit three-digit millisecond field.
    def test_f1_j_timestamp_without_fraction_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["host_timestamp"] = "2026-08-18T14:03:27+02:00"
        payload["host_unix_ms"] = int(
            datetime.fromisoformat("2026-08-18T14:03:27+02:00").timestamp() * 1000
        )
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    # K: six fractional digits rejected even if millisecond-aligned
    def test_f1_k_six_fraction_digits_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["host_timestamp"] = "2026-08-18T14:03:27.125400+02:00"
        payload["host_unix_ms"] = int(
            datetime.fromisoformat("2026-08-18T14:03:27.125400+02:00")
            .timestamp()
            * 1000
        )
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    # Scientific numeric provenance must be finite.
    def test_f1_l_nan_inf_rejected(self):
        self.write_bare()
        for mutate in (
            lambda p: p.update(focal_length_mm=float("nan")),
            lambda p: p.update(focal_length_mm=float("inf")),
            lambda p: p["requested"].update(aperture=float("nan")),
            lambda p: p["requested"].update(shutter_seconds=float("inf")),
            lambda p: p["roi"].update(left_norm=float("nan")),
            lambda p: p["roi"].update(top_norm=float("inf")),
        ):
            payload = self.raw_json()
            mutate(payload)
            dump(self.sidecar_path, payload)
            with self.assertRaises(SidecarError):
                read_raw_sidecar(self.sidecar_path)
        with self.assertRaises(SidecarError):
            self.write_bare(focal_length_mm=float("nan"))
        with self.assertRaises(SidecarError):
            self.write_bare(requested_aperture=float("inf"))

    # M: non-positive focal rejected, null focal accepted
    def test_f1_m_nonpositive_focal_rejected_null_accepted(self):
        for bad in (0, -5.0):
            with self.assertRaises(SidecarError):
                self.write_bare(focal_length_mm=bad)
        self.assertFalse(self.sidecar_path.exists())
        self.write_bare(focal_length_mm=None)
        self.assertIsNone(read_raw_sidecar(self.sidecar_path)["focal_length_mm"])
        self.write_bare()
        payload = self.raw_json()
        payload["focal_length_mm"] = 0
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    # N: float ROI pixel coordinates/dimensions rejected
    def test_f1_n_float_roi_pixel_coords_rejected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["roi"]["left"] = 1.5
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)
        self.write_bare()
        payload = self.raw_json()
        payload["roi"]["image_width"] = 4608.0
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    # Boolean values are not accepted as integers in provenance fields.
    def test_f1_o_bool_rejected_where_int_expected(self):
        self.write_bare()
        payload = self.raw_json()
        payload["roi"]["left"] = True
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)
        self.write_bare()
        payload = self.raw_json()
        payload["requested"]["iso"] = True
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)
        with self.assertRaises(SidecarError):
            self.write_bare(requested_iso=True)

    # P: missing ROI/nested keys raise SidecarError, not KeyError
    def test_f1_p_missing_roi_keys_raise_sidecar_error(self):
        for missing in ("image_height", "left_norm"):
            self.write_bare()
            payload = self.raw_json()
            del payload["roi"][missing]
            dump(self.sidecar_path, payload)
            with self.assertRaises(SidecarError):
                read_raw_sidecar(self.sidecar_path)

    # Q: measurement_id empty string rejected
    def test_f1_q_empty_measurement_id_rejected(self):
        with self.assertRaises(SidecarError):
            self.write_bare(measurement_id="", snr_esample=3)
        self.assertFalse(self.sidecar_path.exists())
        self.write_bare()
        payload = self.raw_json()
        payload["measurement_id"] = ""
        payload["snr_esample"] = 3
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

    # R: all JSON output rejects NaN
    def test_f1_r_json_output_rejects_nan(self):
        for bad in (float("nan"), float("inf")):
            with self.assertRaises(SidecarError):
                self.write_bare(focal_length_mm=bad)
            self.assertFalse(self.sidecar_path.exists())
        self.write_bare()
        text = self.sidecar_path.read_text(encoding="utf-8")
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)

    # Failed updates must leave an existing valid sidecar byte-identical.
    def test_f1_s_sidecar_unchanged_after_failed_attempts(self):
        self.write_bare()
        before = self.sidecar_path.read_bytes()
        with self.assertRaises(SidecarError):
            set_sidecar_measurement(self.sidecar_path, "m1", 1)
        self.assertEqual(self.sidecar_path.read_bytes(), before)
        set_sidecar_measurement(self.sidecar_path, "m1", 3)
        after_set = self.sidecar_path.read_bytes()
        with self.assertRaises(SidecarError):
            set_sidecar_measurement(self.sidecar_path, "m2", 3)
        self.assertEqual(self.sidecar_path.read_bytes(), after_set)

    # Optional measurement fields are either both present and valid or both absent;
    # explicit ``null`` values are not a third state.
    def test_f1_t_explicit_null_pair_rejected_by_all_readers(self):
        self.write_bare()
        payload = self.raw_json()
        payload["measurement_id"] = None
        payload["snr_esample"] = None
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)
        self.write_bare()
        read = read_raw_sidecar(self.sidecar_path)
        self.assertNotIn("measurement_id", read)
        self.assertNotIn("snr_esample", read)

        self.write_pending()
        payload = self.raw_json(self.pending_path)
        payload["measurement_id"] = None
        payload["snr_esample"] = None
        dump(self.pending_path, payload)
        with self.assertRaises(SidecarError):
            read_pending_provenance(self.pending_path)
        self.write_pending()
        read = read_pending_provenance(self.pending_path)
        self.assertNotIn("measurement_id", read)
        self.assertNotIn("snr_esample", read)

        journal_path = self.dir / CAPTURE_JOURNAL_FILENAME
        write_capture_journal(journal_path, **journal_kwargs())
        payload = json.loads(journal_path.read_text(encoding="utf-8"))
        payload["measurement_id"] = None
        payload["snr_esample"] = None
        dump(journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(journal_path)
        delete_capture_journal(journal_path)
        write_capture_journal(journal_path, **journal_kwargs())
        read = read_capture_journal(journal_path)
        self.assertNotIn("measurement_id", read)
        self.assertNotIn("snr_esample", read)


class CaptureJournalTests(unittest.TestCase):
    """Verify capture-journal schema and conservative pre-capture provenance."""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.journal_path = self.dir / CAPTURE_JOURNAL_FILENAME

    def write_journal(self, path=None, **overrides):
        kwargs = journal_kwargs()
        kwargs.update(overrides)
        write_capture_journal(path or self.journal_path, **kwargs)

    def journal_json(self, path=None):
        return json.loads((path or self.journal_path).read_text(encoding="utf-8"))

    # The minimal capture journal has one exact canonical schema.
    def test_a_minimal_journal_exact_schema(self):
        self.write_journal()
        payload = self.journal_json()
        self.assertEqual(
            set(payload.keys()),
            {
                "capture_version",
                "host_timestamp",
                "host_unix_ms",
                "source_roi",
                "baseline_item_ids",
                "requested",
            },
        )
        self.assertEqual(payload["capture_version"], CAPTURE_JOURNAL_VERSION)
        self.assertEqual(payload["host_timestamp"], "2026-08-18T14:03:27.125+02:00")
        self.assertEqual(payload["host_unix_ms"], int(TS_MS.timestamp() * 1000))
        self.assertIsNone(payload["source_roi"])
        self.assertEqual(
            payload["baseline_item_ids"], ["DO1000001", "DO1000002"]
        )
        self.assertEqual(
            set(payload["requested"].keys()),
            {"iso", "aperture", "shutter_seconds"},
        )
        self.assertEqual(payload["requested"]["iso"], 200)
        self.assertEqual(payload["requested"]["aperture"], 5.6)
        self.assertEqual(payload["requested"]["shutter_seconds"], 0.005)

    # Ungrouped captures omit measurement fields rather than serializing nulls.
    def test_b_measurement_fields_absent_not_null(self):
        self.write_journal()
        payload = self.journal_json()
        self.assertNotIn("measurement_id", payload)
        self.assertNotIn("snr_esample", payload)
        read = read_capture_journal(self.journal_path)
        self.assertNotIn("measurement_id", read)
        self.assertNotIn("snr_esample", read)

    # A valid temporal-SNR group pair round-trips unchanged.
    def test_c_measurement_pair_roundtrip(self):
        self.write_journal(measurement_id="measurement-1", snr_esample=3)
        payload = self.journal_json()
        self.assertEqual(payload["measurement_id"], "measurement-1")
        self.assertEqual(payload["snr_esample"], 3)
        read = read_capture_journal(self.journal_path)
        self.assertEqual(read["measurement_id"], "measurement-1")
        self.assertEqual(read["snr_esample"], 3)

    # D: partial/null measurement pair rejected, write and read
    def test_d_partial_or_null_measurement_rejected(self):
        for bad in (
            dict(measurement_id="m1"),
            dict(measurement_id="m1", snr_esample=None),
            dict(measurement_id=None, snr_esample=3),
            dict(measurement_id="", snr_esample=3),
            dict(measurement_id="m1", snr_esample=1),
            dict(measurement_id="m1", snr_esample=True),
        ):
            with self.assertRaises(SidecarError):
                self.write_journal(**bad)
            self.assertFalse(self.journal_path.exists())
        self.write_journal()
        for mutate in (
            lambda p: p.update(measurement_id=None, snr_esample=3),
            lambda p: p.update(measurement_id="m1", snr_esample=None),
            lambda p: p.update(measurement_id=None, snr_esample=None),
            lambda p: p.update(measurement_id="m1"),
            lambda p: (p.pop("measurement_id", None), p.update(snr_esample=3)),
        ):
            delete_capture_journal(self.journal_path)
            self.write_journal()
            payload = self.journal_json()
            mutate(payload)
            dump(self.journal_path, payload)
            with self.assertRaises(SidecarError):
                read_capture_journal(self.journal_path)

    # D2: explicit both-null pair rejected from an independent fresh payload
    def test_d2_explicit_both_null_pair_rejected(self):
        payload = {
            "capture_version": CAPTURE_JOURNAL_VERSION,
            "host_timestamp": "2026-08-18T14:03:27.125+02:00",
            "host_unix_ms": int(TS_MS.timestamp() * 1000),
            "source_roi": None,
            "baseline_item_ids": ["DO1000001", "DO1000002"],
            "requested": {"iso": 200, "aperture": 5.6, "shutter_seconds": 0.005},
            "measurement_id": None,
            "snr_esample": None,
        }
        dump(self.journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)

    # D3: invalid source_roi types rejected before any file is created
    def test_d3_source_roi_invalid_types_rejected(self):
        for bad in ({}, "roi", object()):
            with self.assertRaises(SidecarError):
                self.write_journal(source_roi=bad)
            self.assertFalse(self.journal_path.exists())
            self.assertFalse(
                (self.dir / (CAPTURE_JOURNAL_FILENAME + ".tmp")).exists()
            )

    # E: source_roi=None round-trip
    def test_e_source_roi_none_roundtrip(self):
        self.write_journal(source_roi=None)
        self.assertIsNone(self.journal_json()["source_roi"])
        self.assertIsNone(read_capture_journal(self.journal_path)["source_roi"])

    # F: concrete source_roi round-trip
    def test_f_concrete_source_roi_roundtrip(self):
        self.write_journal(source_roi=ROI)
        payload = self.journal_json()
        self.assertEqual(payload["source_roi"], ROI.to_dict())
        read = read_capture_journal(self.journal_path)
        self.assertEqual(AnalysisRoi.from_dict(read["source_roi"]), ROI)

    # Baseline media identity is persisted deterministically as a sorted unique set.
    def test_g_baseline_ids_sorted_unique(self):
        self.write_journal(
            baseline_item_ids=[
                "DO1000002",
                "DO1000001",
                "DO1000002",
                "DO1000003",
            ]
        )
        self.assertEqual(
            self.journal_json()["baseline_item_ids"],
            ["DO1000001", "DO1000002", "DO1000003"],
        )
        delete_capture_journal(self.journal_path)
        self.write_journal(baseline_item_ids=("DO1000009", "DO1000008"))
        self.assertEqual(
            read_capture_journal(self.journal_path)["baseline_item_ids"],
            ["DO1000008", "DO1000009"],
        )

    # H: empty baseline valid
    def test_h_empty_baseline_valid(self):
        self.write_journal(baseline_item_ids=[])
        self.assertEqual(self.journal_json()["baseline_item_ids"], [])
        self.assertEqual(
            read_capture_journal(self.journal_path)["baseline_item_ids"], []
        )

    # I: malformed baseline type rejected
    def test_i_malformed_baseline_type_rejected(self):
        for bad in ("DO1000001", 123, {"a": "b"}, None):
            with self.assertRaises(SidecarError):
                self.write_journal(baseline_item_ids=bad)
            self.assertFalse(self.journal_path.exists())
        self.write_journal()
        for bad in ("DO1000001", 123, {"a": "b"}, None):
            payload = self.journal_json()
            payload["baseline_item_ids"] = bad
            dump(self.journal_path, payload)
            with self.assertRaises(SidecarError):
                read_capture_journal(self.journal_path)

    # J: empty/non-string baseline item rejected
    def test_j_empty_or_non_string_baseline_item_rejected(self):
        for bad in ([""], ["DO1000001", ""], [123], [True], [None]):
            with self.assertRaises(SidecarError):
                self.write_journal(baseline_item_ids=bad)
            self.assertFalse(self.journal_path.exists())
        self.write_journal()
        for bad in ([""], [123], [None]):
            payload = self.journal_json()
            payload["baseline_item_ids"] = bad
            dump(self.journal_path, payload)
            with self.assertRaises(SidecarError):
                read_capture_journal(self.journal_path)

    # Journal timestamps obey the same exact millisecond contract as final sidecars.
    def test_k_timestamp_rules_inherited(self):
        with self.assertRaises(SidecarError):
            self.write_journal(
                host_timestamp=datetime(2026, 8, 18, 14, 3, 27, 125000)
            )
        self.assertFalse(self.journal_path.exists())
        self.write_journal(host_timestamp=TS_ZERO_MS)
        self.assertEqual(
            self.journal_json()["host_timestamp"],
            "2026-08-18T14:03:27.000+02:00",
        )
        delete_capture_journal(self.journal_path)
        self.write_journal()
        payload = self.journal_json()
        payload["host_unix_ms"] += 1
        dump(self.journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)
        payload = self.journal_json()
        payload["host_timestamp"] = "2026-08-18T14:03:27.125"
        dump(self.journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)

    # L: requested-setting validation inherited
    def test_l_requested_validation_inherited(self):
        for bad in (
            dict(requested_iso=True),
            dict(requested_iso=0),
            dict(requested_iso="200"),
            dict(requested_aperture="8"),
            dict(requested_aperture=0.0),
            dict(requested_shutter_seconds=-1.0),
            dict(requested_shutter_seconds=float("nan")),
        ):
            with self.assertRaises(SidecarError):
                self.write_journal(**bad)
            self.assertFalse(self.journal_path.exists())
        self.write_journal()
        payload = self.journal_json()
        payload["requested"]["iso"] = True
        dump(self.journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)

    # Capture journals are restricted to the single dedicated journal filename.
    def test_m_wrong_filename_rejected_before_write(self):
        for name in (
            "A.RW2",
            "A.json",
            "A.pending.json",
            "capture_journal.json",
            "other.journal",
        ):
            wrong = self.dir / name
            wrong.write_bytes(b"sentinel")
            with self.assertRaises(SidecarError):
                self.write_journal(path=wrong)
            self.assertEqual(wrong.read_bytes(), b"sentinel")
            self.assertFalse(self.journal_path.exists())
            self.assertFalse(wrong.with_name(wrong.name + ".tmp").exists())

    # N: delete refuses RAW/json/pending/arbitrary paths, bytes unchanged
    def test_n_delete_refuses_arbitrary_paths(self):
        for name, content in (
            ("A.RW2", b"RAW-SENTINEL"),
            ("A.json", b"JSON-SENTINEL"),
            ("A.pending.json", b"PEND-SENTINEL"),
            ("capture_journal.json", b"J-SENTINEL"),
            ("other.journal", b"O-SENTINEL"),
            ("anything.txt", b"TXT-SENTINEL"),
        ):
            path = self.dir / name
            path.write_bytes(content)
            with self.assertRaises(SidecarError):
                delete_capture_journal(path)
            self.assertEqual(path.read_bytes(), content)
        self.assertFalse(self.journal_path.exists())

    # O: delete missing valid journal is a no-op
    def test_o_delete_missing_journal_noop(self):
        delete_capture_journal(self.journal_path)
        self.assertFalse(self.journal_path.exists())

    # An unresolved journal is durable truth and cannot be overwritten in place.
    def test_p_second_write_refuses_overwrite_valid_journal(self):
        self.write_journal()
        before = self.journal_path.read_bytes()
        with self.assertRaises(SidecarError):
            self.write_journal(requested_iso=400)
        self.assertEqual(self.journal_path.read_bytes(), before)

    # Even malformed existing journal bytes are preserved for explicit recovery.
    def test_q_second_write_refuses_overwrite_malformed_journal(self):
        self.journal_path.write_text("{not json", encoding="utf-8")
        before = self.journal_path.read_bytes()
        with self.assertRaises(SidecarError):
            self.write_journal()
        self.assertEqual(self.journal_path.read_bytes(), before)
        self.assertFalse(
            (self.dir / (CAPTURE_JOURNAL_FILENAME + ".tmp")).exists()
        )

    # R: journal cannot be read as final or pending sidecar
    def test_r_journal_not_readable_as_final_or_pending(self):
        self.write_journal()
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.journal_path)
        with self.assertRaises(SidecarError):
            read_pending_provenance(self.journal_path)

    # S: final/pending files cannot be read as the journal
    def test_s_final_and_pending_not_readable_as_journal(self):
        write_raw_sidecar(self.dir / "P1000301.json", **bare_kwargs())
        write_pending_provenance(self.dir / "P1000301.pending.json", **pending_kwargs())
        with self.assertRaises(SidecarError):
            read_capture_journal(self.dir / "P1000301.json")
        with self.assertRaises(SidecarError):
            read_capture_journal(self.dir / "P1000301.pending.json")

    # Cross-schema fields are never accepted as a compatibility shortcut.
    def test_t_forbidden_cross_schema_fields_rejected(self):
        self.write_journal()
        for key, value in (
            ("schema_version", 1),
            ("pending_version", 1),
            ("raw_filename", "P1000301.RW2"),
            ("item_id", "12345678"),
            ("focal_length_mm", 18.0),
            ("roi", ROI.to_dict()),
            ("role", "replica"),
            ("state", "confirmed"),
        ):
            payload = self.journal_json()
            payload[key] = value
            dump(self.journal_path, payload)
            with self.assertRaises(SidecarError):
                read_capture_journal(self.journal_path)

    def test_t_missing_required_key_rejected(self):
        self.write_journal()
        for key in (
            "capture_version",
            "host_timestamp",
            "host_unix_ms",
            "source_roi",
            "baseline_item_ids",
            "requested",
        ):
            payload = self.journal_json()
            del payload[key]
            dump(self.journal_path, payload)
            with self.assertRaises(SidecarError):
                read_capture_journal(self.journal_path)

    # U: malformed JSON and non-object payloads rejected
    def test_u_malformed_json_rejected(self):
        self.journal_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)
        self.journal_path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)

    # V: NaN/inf cannot be written
    def test_v_nan_inf_cannot_be_written(self):
        for bad in (
            dict(requested_aperture=float("nan")),
            dict(requested_shutter_seconds=float("inf")),
        ):
            with self.assertRaises(SidecarError):
                self.write_journal(**bad)
            self.assertFalse(self.journal_path.exists())
        self.write_journal()
        text = self.journal_path.read_text(encoding="utf-8")
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        payload = self.journal_json()
        payload["requested"]["aperture"] = float("nan")
        dump(self.journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)

    # W: parent directory must exist for a write
    def test_w_parent_directory_required(self):
        missing = self.dir / "missing" / CAPTURE_JOURNAL_FILENAME
        with self.assertRaises(SidecarError):
            self.write_journal(path=missing)
        self.assertFalse(missing.exists())
        self.assertFalse((self.dir / "missing").exists())


class SeriesIndexTests(unittest.TestCase):
    """Verify optional durable ``series_index`` across all three provenance formats.

    Series identity is explicit, non-negative, and independent of temporal-SNR
    measurement grouping. When absent it is omitted from the serialized schema
    rather than represented as ``null``.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.sidecar_path = self.dir / "P1000301.json"
        self.pending_path = self.dir / "P1000301.pending.json"
        self.journal_path = self.dir / CAPTURE_JOURNAL_FILENAME

    def write_raw(self, **overrides):
        kwargs = bare_kwargs()
        kwargs.update(overrides)
        write_raw_sidecar(self.sidecar_path, **kwargs)

    def write_pending(self, **overrides):
        kwargs = pending_kwargs()
        kwargs.update(overrides)
        write_pending_provenance(self.pending_path, **kwargs)

    def write_journal(self, **overrides):
        kwargs = journal_kwargs()
        kwargs.update(overrides)
        write_capture_journal(self.journal_path, **kwargs)

    def raw_json(self):
        return json.loads(self.sidecar_path.read_text(encoding="utf-8"))

    def pending_json(self):
        return json.loads(self.pending_path.read_text(encoding="utf-8"))

    def journal_json(self):
        return json.loads(self.journal_path.read_text(encoding="utf-8"))

    # Optional slot identity is omitted entirely when not applicable.
    def test_a_omitted_series_index_absent_in_all_artifacts(self):
        self.write_raw()
        self.write_pending()
        self.write_journal()
        for payload in (
            self.raw_json(),
            self.pending_json(),
            self.journal_json(),
        ):
            self.assertNotIn("series_index", payload)
        for payload in (
            read_raw_sidecar(self.sidecar_path),
            read_pending_provenance(self.pending_path),
            read_capture_journal(self.journal_path),
        ):
            self.assertNotIn("series_index", payload)

    # B: final sidecar round-trip
    def test_b_final_roundtrip(self):
        self.write_raw(series_index=3)
        payload = self.raw_json()
        self.assertEqual(payload["series_index"], 3)
        read = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(read["series_index"], 3)

    # C: pending provenance round-trip
    def test_c_pending_roundtrip(self):
        self.write_pending(series_index=3)
        payload = self.pending_json()
        self.assertEqual(payload["series_index"], 3)
        read = read_pending_provenance(self.pending_path)
        self.assertEqual(read["series_index"], 3)

    # D: capture journal round-trip
    def test_d_journal_roundtrip(self):
        self.write_journal(series_index=3)
        payload = self.journal_json()
        self.assertEqual(payload["series_index"], 3)
        read = read_capture_journal(self.journal_path)
        self.assertEqual(read["series_index"], 3)

    # Series-slot indices are non-negative integers in every provenance format.
    def test_e_negative_rejected_by_all_writers(self):
        with self.assertRaises(SidecarError):
            self.write_raw(series_index=-1)
        self.assertFalse(self.sidecar_path.exists())
        with self.assertRaises(SidecarError):
            self.write_pending(series_index=-1)
        self.assertFalse(self.pending_path.exists())
        with self.assertRaises(SidecarError):
            self.write_journal(series_index=-1)
        self.assertFalse(self.journal_path.exists())

    # Boolean values cannot masquerade as integer slot indices.
    def test_f_bool_rejected_by_all_writers(self):
        for bad in (True, False):
            with self.assertRaises(SidecarError):
                self.write_raw(series_index=bad)
            self.assertFalse(self.sidecar_path.exists())
            with self.assertRaises(SidecarError):
                self.write_pending(series_index=bad)
            self.assertFalse(self.pending_path.exists())
            with self.assertRaises(SidecarError):
                self.write_journal(series_index=bad)
            self.assertFalse(self.journal_path.exists())

    # G: writer rejects float and string on all three
    def test_g_float_and_string_rejected_by_all_writers(self):
        for bad in (3.0, "3"):
            with self.assertRaises(SidecarError):
                self.write_raw(series_index=bad)
            self.assertFalse(self.sidecar_path.exists())
            with self.assertRaises(SidecarError):
                self.write_pending(series_index=bad)
            self.assertFalse(self.pending_path.exists())
            with self.assertRaises(SidecarError):
                self.write_journal(series_index=bad)
            self.assertFalse(self.journal_path.exists())

    # Explicit null is invalid; absence and a concrete index are the only states.
    def test_h_explicit_null_rejected_by_all_readers(self):
        self.write_raw()
        payload = self.raw_json()
        payload["series_index"] = None
        dump(self.sidecar_path, payload)
        with self.assertRaises(SidecarError):
            read_raw_sidecar(self.sidecar_path)

        self.write_pending()
        payload = self.pending_json()
        payload["series_index"] = None
        dump(self.pending_path, payload)
        with self.assertRaises(SidecarError):
            read_pending_provenance(self.pending_path)

        self.write_journal()
        payload = self.journal_json()
        payload["series_index"] = None
        dump(self.journal_path, payload)
        with self.assertRaises(SidecarError):
            read_capture_journal(self.journal_path)

    # I: read-side invalid values rejected by all three readers
    def test_i_invalid_read_values_rejected(self):
        for bad in (-1, True, 3.0, "3"):
            self.write_raw()
            payload = self.raw_json()
            payload["series_index"] = bad
            dump(self.sidecar_path, payload)
            with self.assertRaises(SidecarError):
                read_raw_sidecar(self.sidecar_path)

            self.write_pending()
            payload = self.pending_json()
            payload["series_index"] = bad
            dump(self.pending_path, payload)
            with self.assertRaises(SidecarError):
                read_pending_provenance(self.pending_path)

            self.write_journal()
            payload = self.journal_json()
            payload["series_index"] = bad
            dump(self.journal_path, payload)
            with self.assertRaises(SidecarError):
                read_capture_journal(self.journal_path)
            delete_capture_journal(self.journal_path)

    # Series identity and temporal-SNR group identity coexist independently.
    def test_j_coexists_with_measurement_pairing(self):
        self.write_raw(measurement_id="m1", snr_esample=3, series_index=4)
        read = read_raw_sidecar(self.sidecar_path)
        self.assertEqual(read["series_index"], 4)
        self.assertEqual(read["measurement_id"], "m1")
        self.assertEqual(read["snr_esample"], 3)

        self.write_pending(measurement_id="m1", snr_esample=3, series_index=4)
        read = read_pending_provenance(self.pending_path)
        self.assertEqual(read["series_index"], 4)
        self.assertEqual(read["measurement_id"], "m1")
        self.assertEqual(read["snr_esample"], 3)

        self.write_journal(measurement_id="m1", snr_esample=3, series_index=4)
        read = read_capture_journal(self.journal_path)
        self.assertEqual(read["series_index"], 4)
        self.assertEqual(read["measurement_id"], "m1")
        self.assertEqual(read["snr_esample"], 3)

    # Adding measurement metadata must not alter persisted series-slot identity.
    def test_k_measurement_update_preserves_series_index(self):
        self.write_raw(series_index=4)
        set_sidecar_measurement(self.sidecar_path, "m1", 3)
        payload = self.raw_json()
        self.assertEqual(payload["series_index"], 4)
        self.assertEqual(payload["measurement_id"], "m1")
        self.assertEqual(payload["snr_esample"], 3)

    # Adding the optional slot key does not change the schema-version contract.
    def test_l_optional_key_and_versions_unchanged(self):
        self.write_raw()
        self.assertNotIn("series_index", self.raw_json())
        self.write_raw(series_index=0)
        self.assertEqual(
            set(self.raw_json().keys()),
            {
                "schema_version",
                "raw_filename",
                "host_timestamp",
                "host_unix_ms",
                "focal_length_mm",
                "roi",
                "requested",
                "series_index",
            },
        )
        self.assertEqual(SIDECAR_SCHEMA_VERSION, 1)
        self.assertEqual(PENDING_SCHEMA_VERSION, 1)
        self.assertEqual(CAPTURE_JOURNAL_VERSION, 1)

    # Slot zero is a valid explicit series identity.
    def test_m_zero_is_valid_index(self):
        self.write_raw(series_index=0)
        self.assertEqual(read_raw_sidecar(self.sidecar_path)["series_index"], 0)
        self.write_pending(series_index=0)
        self.assertEqual(
            read_pending_provenance(self.pending_path)["series_index"], 0
        )
        self.write_journal(series_index=0)
        self.assertEqual(read_capture_journal(self.journal_path)["series_index"], 0)


if __name__ == "__main__":
    unittest.main()