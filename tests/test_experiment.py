"""
Lumix G7 Vision — Experiment and manifest tests

Exercises the persistent experiment model, including manifest creation and
validation, reference and series registration, index rebuilding, absolute
time-series planning, experiment validation, and per-slot status derivation.

The suite emphasizes conservative filesystem behavior. Refused or failed
operations must preserve existing artifacts byte-for-byte, writes must remain
atomic, path containment must reject symlink escapes, and transient recovery
artifacts must never be interpreted heuristically.

Author: Roberto Moscetti
Version: 0.2.0
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from lumix_g7 import experiment as experiment_module
from lumix_g7.experiment import (
    MANIFEST_FILENAME,
    MANIFEST_VERSION,
    ExperimentError,
    create_experiment,
    plan_series,
    read_manifest,
    rebuild_manifest_index,
    register_frame,
    register_reference,
    series_slot_status,
    validate_experiment,
    write_manifest,
)
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    write_capture_journal,
    write_pending_provenance,
    write_raw_sidecar,
)

ROI = AnalysisRoi(1148, 862, 3444, 2586, image_width=4592, image_height=3448)
FULL_ROI = AnalysisRoi(0, 0, 4592, 3448, image_width=4592, image_height=3448)
ACQUISITION = {"iso": 320, "aperture": 8.0, "shutter_seconds": 0.00025}
FIXED_ID = "0123456789abcdef0123456789abcdef"
FIXED_NOW = datetime(2026, 8, 19, 11, 41, 0, tzinfo=timezone(timedelta(hours=2)))
FIXED_ISO = "2026-08-19T11:41:00.000+02:00"


def _payload(**overrides):
    payload = {
        "manifest_version": MANIFEST_VERSION,
        "experiment_id": FIXED_ID,
        "created_at": FIXED_ISO,
        "setup": {
            "focal_length_mm": None,
            "white_balance_kelvin": None,
            "roi": None,
        },
        "acquisition": dict(ACQUISITION),
        "reference": None,
        "series_plan": {
            "interval_seconds": None,
            "requested_count": None,
            "planned_start": None,
        },
        "inventory": [],
    }
    payload.update(overrides)
    return payload


class ExperimentTestBase(unittest.TestCase):
    """Shared deterministic filesystem and clock fixtures for experiment tests."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        patchers = (
            mock.patch.object(
                experiment_module, "_new_experiment_id", return_value=FIXED_ID
            ),
            mock.patch.object(experiment_module, "_now", return_value=FIXED_NOW),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    @property
    def manifest_path(self):
        return self.root / MANIFEST_FILENAME

    def write_manifest_file(self, payload, allow_nan=True):
        self.manifest_path.write_text(
            json.dumps(payload, allow_nan=allow_nan), encoding="utf-8"
        )

    def read_manifest_bytes(self):
        return self.manifest_path.read_bytes()


class CreateExperimentTests(ExperimentTestBase):
    """Verify safe creation of a new experiment skeleton and initial manifest."""
    def test_create_in_absent_root(self):
        payload = create_experiment(self.root, acquisition=ACQUISITION)
        self.assertIsInstance(payload, dict)
        self.assertTrue(self.root.is_dir())
        self.assertTrue(self.manifest_path.is_file())
        self.assertTrue((self.root / "reference").is_dir())
        self.assertTrue((self.root / "series").is_dir())
        self.assertEqual(
            sorted(path.name for path in self.root.iterdir()),
            ["manifest.json", "reference", "series"],
        )

    def test_create_in_existing_empty_root(self):
        self.root.mkdir()
        create_experiment(self.root, acquisition=ACQUISITION)
        self.assertTrue(self.manifest_path.is_file())
        self.assertTrue((self.root / "reference").is_dir())
        self.assertTrue((self.root / "series").is_dir())

    def test_exact_initial_manifest_schema(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        expected = _payload()
        self.assertEqual(read_manifest(self.root), expected)
        self.assertEqual(set(read_manifest(self.root)), set(_payload()))
        for key in ("manifest_version", "experiment_id", "created_at"):
            self.assertIn(key, read_manifest(self.root))

    def test_deterministic_uuid_and_clock(self):
        payload = create_experiment(self.root, acquisition=ACQUISITION)
        self.assertEqual(payload["experiment_id"], FIXED_ID)
        self.assertEqual(payload["created_at"], FIXED_ISO)
        self.assertEqual(payload["manifest_version"], MANIFEST_VERSION)

    def test_defaults_when_setup_and_plan_omitted(self):
        payload = create_experiment(self.root, acquisition=ACQUISITION)
        self.assertEqual(
            payload["setup"],
            {"focal_length_mm": None, "white_balance_kelvin": None, "roi": None},
        )
        self.assertEqual(
            payload["series_plan"],
            {"interval_seconds": None, "requested_count": None, "planned_start": None},
        )
        self.assertIsNone(payload["reference"])
        self.assertEqual(payload["inventory"], [])

    def test_non_empty_unrelated_root_refused_byte_identical(self):
        self.root.mkdir()
        note = self.root / "notes.txt"
        note.write_bytes(b"operator notes")
        with self.assertRaises(ExperimentError):
            create_experiment(self.root, acquisition=ACQUISITION)
        self.assertEqual(note.read_bytes(), b"operator notes")
        self.assertEqual(list(self.root.iterdir()), [note])
        self.assertFalse(self.manifest_path.exists())

    def test_existing_valid_experiment_refused_byte_identical(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            create_experiment(self.root, acquisition=ACQUISITION)
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_malformed_existing_manifest_refused_byte_identical(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        self.manifest_path.write_text("{not json", encoding="utf-8")
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            create_experiment(self.root, acquisition=ACQUISITION)
        with self.assertRaises(ExperimentError):
            write_manifest(self.root, _payload())
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_root_is_file_refused(self):
        self.root.write_bytes(b"x")
        with self.assertRaises(ExperimentError):
            create_experiment(self.root, acquisition=ACQUISITION)

    def test_partial_setup_rejected(self):
        self.root.mkdir()
        with self.assertRaises(ExperimentError):
            create_experiment(
                self.root,
                acquisition=ACQUISITION,
                setup={"white_balance_kelvin": 5500},
            )

    def test_partial_series_plan_rejected(self):
        self.root.mkdir()
        with self.assertRaises(ExperimentError):
            create_experiment(
                self.root,
                acquisition=ACQUISITION,
                series_plan={"interval_seconds": 30.0},
            )

    def test_create_normalizes_numeric_fields(self):
        payload = create_experiment(
            self.root,
            acquisition={"iso": 320, "aperture": 8, "shutter_seconds": 1 / 4000},
            setup={"focal_length_mm": 18, "white_balance_kelvin": 5500, "roi": None},
            series_plan={
                "interval_seconds": 30,
                "requested_count": 120,
                "planned_start": FIXED_ISO,
            },
        )
        self.assertEqual(payload["acquisition"]["aperture"], 8.0)
        self.assertAlmostEqual(payload["acquisition"]["shutter_seconds"], 0.00025)
        self.assertEqual(payload["setup"]["focal_length_mm"], 18.0)
        self.assertEqual(payload["series_plan"]["interval_seconds"], 30.0)

    def test_create_rollback_removes_newly_created_root(self):
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                create_experiment(self.root, acquisition=ACQUISITION)
        self.assertFalse(self.root.exists())

    def test_create_rollback_leaves_preexisting_empty_root(self):
        self.root.mkdir()
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                create_experiment(self.root, acquisition=ACQUISITION)
        self.assertTrue(self.root.is_dir())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(self.manifest_path.exists())


class ManifestValidationTests(ExperimentTestBase):
    """Validate the manifest schema, numeric domains, timestamps, and safe paths."""
    def test_unknown_keys_rejected(self):
        self.root.mkdir()
        cases = (
            _payload(extra=1),
            _payload(setup={"focal_length_mm": None, "white_balance_kelvin": None, "roi": None, "extra": 1}),
            _payload(acquisition={"iso": 320, "aperture": 8.0, "shutter_seconds": 0.00025, "extra": 1}),
            _payload(series_plan={"interval_seconds": None, "requested_count": None, "planned_start": None, "extra": 1}),
            _payload(inventory=[{"path": "series/DO.RW2", "host_unix_ms": 1, "extra": 1}]),
        )
        for index, payload in enumerate(cases):
            with self.subTest(index=index):
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_missing_required_keys_rejected(self):
        self.root.mkdir()
        for key in ("manifest_version", "experiment_id", "created_at", "setup",
                    "acquisition", "reference", "series_plan", "inventory"):
            with self.subTest(key=key):
                payload = _payload()
                del payload[key]
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_wrong_manifest_version_rejected(self):
        self.root.mkdir()
        for version in (2, 1.0, True, "1"):
            with self.subTest(version=version):
                self.write_manifest_file(_payload(manifest_version=version))
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_manifest_not_an_object_rejected(self):
        self.root.mkdir()
        self.manifest_path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        with self.assertRaises(ExperimentError):
            read_manifest(self.root)

    def test_missing_manifest_file_rejected(self):
        self.root.mkdir()
        with self.assertRaises(ExperimentError):
            read_manifest(self.root)

    def test_experiment_id_validation(self):
        self.root.mkdir()
        for value in (
            "0123456789abcdef0123456789abcde",  # 31 chars
            "0123456789ABCDEF0123456789ABCDEF",  # uppercase
            "g123456789abcdef0123456789abcdef",  # non-hex
            "",
            123,
            None,
        ):
            with self.subTest(value=value):
                self.write_manifest_file(_payload(experiment_id=value))
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_created_at_formatting(self):
        self.root.mkdir()
        valid = (
            FIXED_ISO,  # aware .000
            "2026-08-19T11:41:00.123+02:00",  # aware nonzero ms
            "2026-08-19T11:41:00.000Z",  # Z form
        )
        for value in valid:
            with self.subTest(value=value):
                self.write_manifest_file(_payload(created_at=value))
                read_manifest(self.root)
        invalid = (
            "2026-08-19T11:41:00.000",  # naive
            "2026-08-19T11:41:00+02:00",  # no fractional component
            "2026-08-19T11:41:00.000000+02:00",  # six fractional digits
            "2026-08-19T11:41:00.000+0200",  # bad offset
            123,  # not a string
        )
        for value in invalid:
            with self.subTest(value=value):
                self.write_manifest_file(_payload(created_at=value))
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_setup_focal_length(self):
        self.root.mkdir()
        for value in (None, 18, 18.0):
            with self.subTest(value=value):
                payload = _payload()
                payload["setup"]["focal_length_mm"] = value
                self.write_manifest_file(payload)
                read_manifest(self.root)
        for value in (0, -1, "18", True, float("nan"), float("inf")):
            with self.subTest(value=value):
                payload = _payload()
                payload["setup"]["focal_length_mm"] = value
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_white_balance_kelvin(self):
        self.root.mkdir()
        for value in (None, 5500, 10000):
            with self.subTest(value=value):
                payload = _payload()
                payload["setup"]["white_balance_kelvin"] = value
                self.write_manifest_file(payload)
                read_manifest(self.root)
        for value in (0, -1, 5500.0, True, "5500", float("nan")):
            with self.subTest(value=value):
                payload = _payload()
                payload["setup"]["white_balance_kelvin"] = value
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_roi_round_trip(self):
        self.root.mkdir()
        payload = _payload()
        payload["setup"]["roi"] = ROI.to_dict()
        self.write_manifest_file(payload)
        self.assertEqual(read_manifest(self.root)["setup"]["roi"], ROI.to_dict())

    def test_roi_from_create_round_trip(self):
        create_experiment(
            self.root,
            acquisition=ACQUISITION,
            setup={"focal_length_mm": 18.0, "white_balance_kelvin": None, "roi": ROI.to_dict()},
        )
        self.assertEqual(read_manifest(self.root)["setup"]["roi"], ROI.to_dict())

    def test_inconsistent_normalized_roi_rejected(self):
        self.root.mkdir()
        cases = (
            "left_norm",
            "top_norm",
            "right_norm",
            "bottom_norm",
        )
        for name in cases:
            with self.subTest(name=name):
                payload = _payload()
                block = ROI.to_dict()
                block[name] = 0.5
                payload["setup"]["roi"] = block
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)
        with self.subTest(name="missing-norm"):
            payload = _payload()
            block = ROI.to_dict()
            del block["left_norm"]
            payload["setup"]["roi"] = block
            self.write_manifest_file(payload)
            with self.assertRaises(ExperimentError):
                read_manifest(self.root)
        with self.subTest(name="float-pixel"):
            payload = _payload()
            block = ROI.to_dict()
            block["left"] = 1148.0
            payload["setup"]["roi"] = block
            self.write_manifest_file(payload)
            with self.assertRaises(ExperimentError):
                read_manifest(self.root)
        with self.subTest(name="bool-pixel"):
            payload = _payload()
            block = ROI.to_dict()
            block["top"] = True
            payload["setup"]["roi"] = block
            self.write_manifest_file(payload)
            with self.assertRaises(ExperimentError):
                read_manifest(self.root)

    def test_acquisition_validation(self):
        self.root.mkdir()
        for value in ("iso", "aperture", "shutter_seconds"):
            with self.subTest(name=value, kind="missing"):
                payload = _payload()
                del payload["acquisition"][value]
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)
        for field, value in (
            ("iso", True),
            ("iso", 0),
            ("iso", 320.0),
            ("iso", "320"),
            ("aperture", 0),
            ("aperture", -1.0),
            ("aperture", True),
            ("aperture", "8"),
            ("aperture", float("nan")),
            ("aperture", float("inf")),
            ("shutter_seconds", 0),
            ("shutter_seconds", -1.0),
            ("shutter_seconds", True),
            ("shutter_seconds", "1/4000"),
            ("shutter_seconds", float("nan")),
        ):
            with self.subTest(field=field, value=value):
                payload = _payload()
                payload["acquisition"][field] = value
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_series_plan_validation(self):
        self.root.mkdir()
        payload = _payload()
        payload["series_plan"] = {
            "interval_seconds": 30.0,
            "requested_count": 120,
            "planned_start": FIXED_ISO,
        }
        self.write_manifest_file(payload)
        read_manifest(self.root)
        for field, value in (
            ("interval_seconds", 0),
            ("interval_seconds", -1.0),
            ("interval_seconds", True),
            ("interval_seconds", float("nan")),
            ("requested_count", 0),
            ("requested_count", 1),
            ("requested_count", -1),
            ("requested_count", 120.0),
            ("requested_count", True),
            ("planned_start", "2026-08-19T11:41:00.000"),
            ("planned_start", 123),
            ("planned_start", "not-a-date"),
        ):
            with self.subTest(field=field, value=value):
                payload = _payload()
                payload["series_plan"][field] = value
                self.write_manifest_file(payload)
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_reference_path_safety(self):
        self.root.mkdir()
        for value in (None, "reference/DO1000294.RW2", "reference/do1000294.rw2"):
            with self.subTest(value=value):
                self.write_manifest_file(_payload(reference=value))
                read_manifest(self.root)
        for value in (
            "C:/x/DO1000294.RW2",
            "C:\\x\\DO1000294.RW2",
            "reference\\DO1000294.RW2",
            "/reference/DO1000294.RW2",
            "reference/nested/DO1000294.RW2",
            "reference/DO1000294.RW2/extra",
            "reference/../DO1000294.RW2",
            "series/DO1000294.RW2",
            "reference/DO1000294.RW2.jpg",
            "reference/DO1000294.JPG",
            "reference/.RW2",
            "reference/.",
            "reference/..",
            "reference/",
            "",
            "reference",
            "reference/C:foo.RW2",
            "series/C:foo.RW2",
            True,
            42,
        ):
            with self.subTest(value=value):
                self.write_manifest_file(_payload(reference=value))
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_inventory_path_safety(self):
        self.root.mkdir()
        valid = [
            {"path": "series/DO1000294.RW2", "host_unix_ms": 1786888800000},
            {"path": "series/do1000294.rw2", "host_unix_ms": 1786888800001},
        ]
        for entry in valid:
            with self.subTest(path=entry["path"]):
                self.write_manifest_file(_payload(inventory=[entry]))
                read_manifest(self.root)
        invalid = (
            {"path": "C:/series/DO.RW2", "host_unix_ms": 1},
            {"path": "C:\\series\\DO.RW2", "host_unix_ms": 1},
            {"path": "series\\DO.RW2", "host_unix_ms": 1},
            {"path": "series/../DO.RW2", "host_unix_ms": 1},
            {"path": "series/nested/DO.RW2", "host_unix_ms": 1},
            {"path": "reference/DO.RW2", "host_unix_ms": 1},
            {"path": "DO.RW2", "host_unix_ms": 1},
            {"path": "series/DO.RW2.jpg", "host_unix_ms": 1},
            {"path": "series/.RW2", "host_unix_ms": 1},
            {"path": "series/.", "host_unix_ms": 1},
            {"path": "series/..", "host_unix_ms": 1},
            {"path": "series/C:foo.RW2", "host_unix_ms": 1},
            {"path": "series/DO.RW2", "host_unix_ms": True},
            {"path": "series/C:foo.RW2", "host_unix_ms": True},
            {"path": "series/DO.RW2", "host_unix_ms": 1.0},
            {"path": "series/DO.RW2", "host_unix_ms": "1"},
            {"path": "series/DO.RW2"},
            {"host_unix_ms": 1},
            {"path": "series/DO.RW2", "host_unix_ms": 1, "extra": 1},
            "series/DO.RW2",
            42,
        )
        for entry in invalid:
            with self.subTest(entry=entry):
                self.write_manifest_file(_payload(inventory=[entry]))
                with self.assertRaises(ExperimentError):
                    read_manifest(self.root)

    def test_duplicate_inventory_path_rejected(self):
        self.root.mkdir()
        self.write_manifest_file(
            _payload(
                inventory=[
                    {"path": "series/DO1000294.RW2", "host_unix_ms": 1},
                    {"path": "series/DO1000294.RW2", "host_unix_ms": 2},
                ]
            )
        )
        with self.assertRaises(ExperimentError):
            read_manifest(self.root)

    def test_read_does_not_require_or_create_files(self):
        self.root.mkdir()
        self.write_manifest_file(
            _payload(
                reference="reference/DO1000294.RW2",
                inventory=[{"path": "series/DO1000294.RW2", "host_unix_ms": 1}],
            )
        )
        payload = read_manifest(self.root)
        self.assertEqual(
            payload["reference"], "reference/DO1000294.RW2"
        )
        self.assertFalse((self.root / "reference" / "DO1000294.RW2").exists())
        self.assertFalse((self.root / "series" / "DO1000294.RW2").exists())
        self.assertEqual(
            list(self.root.iterdir()), [self.manifest_path]
        )

    def test_nan_and_inf_rejected_everywhere(self):
        self.root.mkdir()
        for field, kind in (
            ("setup.focal_length_mm", "focal"),
            ("setup.white_balance_kelvin", "wb"),
            ("acquisition.aperture", "aperture"),
            ("acquisition.shutter_seconds", "shutter"),
            ("series_plan.interval_seconds", "interval"),
        ):
            for literal in ("NaN", "Infinity", "-Infinity"):
                with self.subTest(field=field, literal=literal):
                    raw = (
                        '{"manifest_version": 1, '
                        f'"experiment_id": "{FIXED_ID}", '
                        f'"created_at": "{FIXED_ISO}", '
                        '"setup": {"focal_length_mm": null, '
                        '"white_balance_kelvin": null, "roi": null}, '
                        '"acquisition": {"iso": 320, "aperture": 8.0, '
                        '"shutter_seconds": 0.00025}, '
                        '"reference": null, '
                        '"series_plan": {"interval_seconds": null, '
                        '"requested_count": null, "planned_start": null}, '
                        '"inventory": []}'
                    )
                    if kind == "focal":
                        raw = raw.replace(
                            '"focal_length_mm": null',
                            f'"focal_length_mm": {literal}',
                        )
                    elif kind == "wb":
                        raw = raw.replace(
                            '"white_balance_kelvin": null',
                            f'"white_balance_kelvin": {literal}',
                        )
                    elif kind == "aperture":
                        raw = raw.replace(
                            '"aperture": 8.0', f'"aperture": {literal}'
                        )
                    elif kind == "shutter":
                        raw = raw.replace(
                            '"shutter_seconds": 0.00025',
                            f'"shutter_seconds": {literal}',
                        )
                    else:
                        raw = raw.replace(
                            '"interval_seconds": null',
                            f'"interval_seconds": {literal}',
                        )
                    self.manifest_path.write_text(raw, encoding="utf-8")
                    with self.assertRaises(ExperimentError):
                        read_manifest(self.root)


class WriteManifestTests(ExperimentTestBase):
    """Verify controlled manifest updates, immutable identity, and atomic writes."""
    def test_update_preserves_immutable_fields_and_updates_allowed(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        payload = read_manifest(self.root)
        payload["setup"]["white_balance_kelvin"] = 5500
        payload["inventory"] = [
            {"path": "series/DO1000294.RW2", "host_unix_ms": 1786888800000}
        ]
        write_manifest(self.root, payload)
        updated = read_manifest(self.root)
        self.assertEqual(updated["experiment_id"], FIXED_ID)
        self.assertEqual(updated["created_at"], FIXED_ISO)
        self.assertEqual(updated["manifest_version"], MANIFEST_VERSION)
        self.assertEqual(updated["setup"]["white_balance_kelvin"], 5500)
        self.assertEqual(len(updated["inventory"]), 1)

    def test_rejects_different_experiment_id_bytes_unchanged(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.read_manifest_bytes()
        payload = _payload(
            experiment_id="ffffffffffffffffffffffffffffffff"
        )
        with self.assertRaises(ExperimentError):
            write_manifest(self.root, payload)
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_rejects_changed_created_at_bytes_unchanged(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.read_manifest_bytes()
        payload = _payload(created_at="2026-08-19T12:00:00.000+02:00")
        with self.assertRaises(ExperimentError):
            write_manifest(self.root, payload)
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_rejects_changed_manifest_version_bytes_unchanged(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            write_manifest(self.root, _payload(manifest_version=2))
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_rejects_invalid_new_payload_before_touching_manifest(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.read_manifest_bytes()
        payload = _payload()
        payload["acquisition"]["iso"] = 0
        with self.assertRaises(ExperimentError):
            write_manifest(self.root, payload)
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_requires_experiment_skeleton(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        shutil.rmtree(self.root / "reference")
        with self.assertRaises(ExperimentError):
            write_manifest(self.root, _payload())

    def test_atomic_failure_preserves_existing_no_tmp(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.read_manifest_bytes()
        payload = read_manifest(self.root)
        payload["setup"]["white_balance_kelvin"] = 5500
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                write_manifest(self.root, payload)
        self.assertEqual(self.read_manifest_bytes(), before)
        self.assertEqual(
            sorted(path.name for path in self.root.iterdir()),
            ["manifest.json", "reference", "series"],
        )

    def test_success_leaves_no_tmp(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        payload = read_manifest(self.root)
        payload["inventory"] = [
            {"path": "series/DO1000294.RW2", "host_unix_ms": 1786888800000}
        ]
        write_manifest(self.root, payload)
        self.assertEqual(
            sorted(path.name for path in self.root.iterdir()),
            ["manifest.json", "reference", "series"],
        )

    def test_rename_move_preserves_experiment_id(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        experiment_id = read_manifest(self.root)["experiment_id"]
        moved = Path(self.tmp.name) / "moved_experiment"
        shutil.move(str(self.root), str(moved))
        self.assertEqual(read_manifest(moved)["experiment_id"], experiment_id)
        self.assertTrue((moved / "reference").is_dir())
        self.assertTrue((moved / "series").is_dir())
        self.assertTrue((moved / MANIFEST_FILENAME).is_file())

    def test_round_trip_update_preserves_identity(self):
        payload = create_experiment(self.root, acquisition=ACQUISITION)
        for _ in range(2):
            current = read_manifest(self.root)
            current["inventory"] = current["inventory"] + [
                {"path": f"series/DO{1000000 + len(current['inventory']):07d}.RW2",
                 "host_unix_ms": 1786888800000 + len(current["inventory"])}
            ]
            write_manifest(self.root, current)
        final = read_manifest(self.root)
        self.assertEqual(final["experiment_id"], payload["experiment_id"])
        self.assertEqual(final["created_at"], payload["created_at"])
        self.assertEqual(len(final["inventory"]), 2)


class RegistrationTests(ExperimentTestBase):
    """Verify registration of completed reference and time-series RAW artifacts.

    Registration is intentionally conservative: the RAW and its final sidecar
    must already form a valid local pair, pending provenance blocks promotion,
    and failures must not alter either the artifacts or the manifest.
    """

    def make_experiment(self):
        return create_experiment(self.root, acquisition=ACQUISITION)

    def stage_file(self, subdir, name, raw_bytes=b"LUMIX-SENTINEL\n",
                   host_offset_ms=0, timestamp=None):
        directory = self.root / subdir
        directory.mkdir(exist_ok=True)
        raw_path = directory / name
        raw_path.write_bytes(raw_bytes)
        ts = timestamp if timestamp is not None else FIXED_NOW + timedelta(milliseconds=host_offset_ms)
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename=name,
            host_timestamp=ts,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        return raw_path, ts

    def host_unix_ms(self, ts):
        return int(ts.timestamp() * 1000)

    def test_reference_normal_registration(self):
        self.make_experiment()
        raw, ts = self.stage_file("reference", "REF0001.RW2", host_offset_ms=100)
        raw_bytes = raw.read_bytes()
        side_bytes = raw.with_suffix(".json").read_bytes()
        payload = register_reference(self.root, raw)
        manifest = read_manifest(self.root)
        self.assertEqual(manifest["reference"], "reference/REF0001.RW2")
        self.assertEqual(manifest["inventory"], [])
        self.assertEqual(raw.read_bytes(), raw_bytes)
        self.assertEqual(raw.with_suffix(".json").read_bytes(), side_bytes)
        self.assertEqual(payload["reference"], "reference/REF0001.RW2")

    def test_reference_registered_twice_idempotent(self):
        self.make_experiment()
        raw, _ = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, raw)
        manifest_bytes = self.read_manifest_bytes()
        payload = register_reference(self.root, raw)
        self.assertEqual(payload["reference"], "reference/REF0001.RW2")
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_conflicting_second_reference(self):
        self.make_experiment()
        raw1, _ = self.stage_file("reference", "REF0001.RW2")
        raw2, _ = self.stage_file("reference", "REF0002.RW2")
        register_reference(self.root, raw1)
        manifest_bytes = self.read_manifest_bytes()
        raw1_bytes = raw1.read_bytes()
        raw2_bytes = raw2.read_bytes()
        side2_bytes = raw2.with_suffix(".json").read_bytes()
        with self.assertRaises(ExperimentError):
            register_reference(self.root, raw2)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(read_manifest(self.root)["reference"], "reference/REF0001.RW2")
        self.assertEqual(raw1.read_bytes(), raw1_bytes)
        self.assertEqual(raw2.read_bytes(), raw2_bytes)
        self.assertEqual(raw2.with_suffix(".json").read_bytes(), side2_bytes)

    def test_reference_rejects_wrong_directory(self):
        self.make_experiment()
        raw, _ = self.stage_file("series", "FRAME0001.RW2")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_reference(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_series_normal_registration(self):
        self.make_experiment()
        raw, ts = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=200)
        payload = register_frame(self.root, raw)
        manifest = read_manifest(self.root)
        expected = [
            {
                "path": "series/FRAME0001.RW2",
                "host_unix_ms": self.host_unix_ms(ts),
            }
        ]
        self.assertEqual(manifest["inventory"], expected)
        self.assertIsNone(manifest["reference"])
        self.assertEqual(payload["inventory"], expected)

    def test_two_frames_append_order(self):
        self.make_experiment()
        raw1, ts1 = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=300)
        raw2, ts2 = self.stage_file("series", "FRAME0002.RW2", host_offset_ms=400)
        register_frame(self.root, raw1)
        register_frame(self.root, raw2)
        inventory = read_manifest(self.root)["inventory"]
        self.assertEqual(len(inventory), 2)
        self.assertEqual(
            [entry["path"] for entry in inventory],
            ["series/FRAME0001.RW2", "series/FRAME0002.RW2"],
        )
        self.assertEqual(inventory[0]["host_unix_ms"], self.host_unix_ms(ts1))
        self.assertEqual(inventory[1]["host_unix_ms"], self.host_unix_ms(ts2))

    def test_same_frame_registered_twice_idempotent(self):
        self.make_experiment()
        raw, _ = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        manifest_bytes = self.read_manifest_bytes()
        payload = register_frame(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(len(payload["inventory"]), 1)

    def test_conflicting_inventory_timestamp(self):
        self.make_experiment()
        raw, ts = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=500)
        conflicting = self.host_unix_ms(ts) + 1
        self.write_manifest_file(
            _payload(
                inventory=[{"path": "series/FRAME0001.RW2",
                            "host_unix_ms": conflicting}]
            )
        )
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw.read_bytes()
        side_bytes = raw.with_suffix(".json").read_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw.read_bytes(), raw_bytes)
        self.assertEqual(raw.with_suffix(".json").read_bytes(), side_bytes)

    def test_frame_rejects_wrong_directory(self):
        self.make_experiment()
        raw, _ = self.stage_file("reference", "REF0001.RW2")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_raw_missing(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename="FRAME0001.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw_path)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_empty_raw(self):
        self.make_experiment()
        raw, _ = self.stage_file("series", "FRAME0001.RW2", raw_bytes=b"")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_sidecar_missing(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw_path)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_malformed_final_sidecar(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        sidecar_path = raw_path.with_suffix(".json")
        sidecar_path.write_text("{not valid json", encoding="utf-8")
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw_path.read_bytes()
        side_bytes = sidecar_path.read_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw_path)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw_path.read_bytes(), raw_bytes)
        self.assertEqual(sidecar_path.read_bytes(), side_bytes)

    def test_sidecar_raw_filename_mismatch(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        other = self.root / "series" / "OTHER.RW2"
        write_raw_sidecar(
            other.with_suffix(".json"),
            raw_filename="OTHER.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        shutil.move(str(other.with_suffix(".json")), str(raw_path.with_suffix(".json")))
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw_path)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_pending_blocks_registration(self):
        self.make_experiment()
        for subdir, func in (
            ("series", register_frame),
            ("reference", register_reference),
        ):
            with self.subTest(func=func.__name__):
                raw, ts = self.stage_file(subdir, "BLOCKED0001.RW2")
                pending = raw.with_suffix(".pending.json")
                write_pending_provenance(
                    pending,
                    item_id="item-123",
                    raw_filename="BLOCKED0001.RW2",
                    host_timestamp=ts,
                    source_roi=ROI,
                    requested_iso=ACQUISITION["iso"],
                    requested_aperture=ACQUISITION["aperture"],
                    requested_shutter_seconds=ACQUISITION["shutter_seconds"],
                )
                pending_bytes = pending.read_bytes()
                manifest_bytes = self.read_manifest_bytes()
                with self.assertRaises(ExperimentError):
                    func(self.root, raw)
                self.assertEqual(pending.read_bytes(), pending_bytes)
                self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_raw_outside_experiment_root(self):
        self.make_experiment()
        outside = Path(self.tmp.name) / "outside.RW2"
        outside.write_bytes(b"LUMIX-SENTINEL\n")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, outside)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_nested_raw_rejected(self):
        self.make_experiment()
        nested = self.root / "series" / "nested"
        nested.mkdir()
        raw_path = nested / "FRAME.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw_path)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_non_rw2_path_rejected(self):
        self.make_experiment()
        bad = self.root / "series" / "notes.txt"
        bad.write_bytes(b"hello")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, bad)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_reference_atomic_failure(self):
        self.make_experiment()
        raw, _ = self.stage_file("reference", "REF0001.RW2")
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw.read_bytes()
        side_bytes = raw.with_suffix(".json").read_bytes()
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                register_reference(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw.read_bytes(), raw_bytes)
        self.assertEqual(raw.with_suffix(".json").read_bytes(), side_bytes)
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def test_frame_atomic_failure(self):
        self.make_experiment()
        raw, _ = self.stage_file("series", "FRAME0001.RW2")
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw.read_bytes()
        side_bytes = raw.with_suffix(".json").read_bytes()
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                register_frame(self.root, raw)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw.read_bytes(), raw_bytes)
        self.assertEqual(raw.with_suffix(".json").read_bytes(), side_bytes)
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def _assert_symlink_escape_rejected(self, subdir, func, name):
        self.make_experiment()
        link = self.root / subdir
        link.rmdir()
        external = Path(self.tmp.name) / f"external-{subdir}"
        external.mkdir()
        try:
            os.symlink(str(external), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        raw_path = link / name
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename=name,
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw_path.read_bytes()
        side_bytes = raw_path.with_suffix(".json").read_bytes()
        with self.assertRaises(ExperimentError):
            func(self.root, raw_path)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw_path.read_bytes(), raw_bytes)
        self.assertEqual(raw_path.with_suffix(".json").read_bytes(), side_bytes)
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        self.assertIsNone(read_manifest(self.root)["reference"])

    def _assert_sidecar_symlink_escape_rejected(self, subdir, func, name):
        self.make_experiment()
        raw_path = self.root / subdir / name
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        external = Path(self.tmp.name) / f"external-sidecar-{subdir}"
        external.mkdir()
        external_sidecar = external / (Path(name).stem + ".json")
        write_raw_sidecar(
            external_sidecar,
            raw_filename=name,
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        link = self.root / subdir / (Path(name).stem + ".json")
        try:
            os.symlink(str(external_sidecar), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw_path.read_bytes()
        external_bytes = external_sidecar.read_bytes()
        with mock.patch.object(
            experiment_module, "read_raw_sidecar",
            wraps=experiment_module.read_raw_sidecar,
        ) as reader:
            with self.assertRaises(ExperimentError):
                func(self.root, raw_path)
            reader.assert_not_called()
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw_path.read_bytes(), raw_bytes)
        self.assertEqual(external_sidecar.read_bytes(), external_bytes)
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        self.assertIsNone(read_manifest(self.root)["reference"])

    def test_sidecar_symlink_escape_rejected(self):
        self._assert_sidecar_symlink_escape_rejected(
            "series", register_frame, "FRAME0001.RW2"
        )

    def test_reference_sidecar_symlink_escape_rejected(self):
        self._assert_sidecar_symlink_escape_rejected(
            "reference", register_reference, "REF0001.RW2"
        )

    def test_raw_symlink_rejected(self):
        self.make_experiment()
        real = self.root / "series" / "REAL.RW2"
        real.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            real.with_suffix(".json"),
            raw_filename="REAL.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        alias = self.root / "series" / "ALIAS.RW2"
        try:
            os.symlink(str(real), str(alias))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        write_raw_sidecar(
            alias.with_suffix(".json"),
            raw_filename="ALIAS.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        manifest_bytes = self.read_manifest_bytes()
        real_bytes = real.read_bytes()
        real_side = real.with_suffix(".json").read_bytes()
        alias_side = alias.with_suffix(".json").read_bytes()
        with mock.patch.object(
            experiment_module, "read_raw_sidecar",
            wraps=experiment_module.read_raw_sidecar,
        ) as reader:
            with self.assertRaises(ExperimentError):
                register_frame(self.root, alias)
            reader.assert_not_called()
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(real.read_bytes(), real_bytes)
        self.assertEqual(real.with_suffix(".json").read_bytes(), real_side)
        self.assertEqual(alias.with_suffix(".json").read_bytes(), alias_side)

    def test_symlinked_series_escape_rejected(self):
        self._assert_symlink_escape_rejected(
            "series", register_frame, "FRAME0001.RW2"
        )

    def test_symlinked_reference_escape_rejected(self):
        self._assert_symlink_escape_rejected(
            "reference", register_reference, "REF0001.RW2"
        )

    def test_missing_manifest_after_staging(self):
        self.make_experiment()
        raw, _ = self.stage_file("series", "FRAME0001.RW2")
        self.manifest_path.unlink()
        raw_bytes = raw.read_bytes()
        side_bytes = raw.with_suffix(".json").read_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw)
        self.assertFalse(self.manifest_path.exists())
        self.assertEqual(raw.read_bytes(), raw_bytes)
        self.assertEqual(raw.with_suffix(".json").read_bytes(), side_bytes)

    def test_malformed_manifest(self):
        self.make_experiment()
        raw, _ = self.stage_file("series", "FRAME0001.RW2")
        malformed = b"{ this is not json"
        self.manifest_path.write_bytes(malformed)
        raw_bytes = raw.read_bytes()
        side_bytes = raw.with_suffix(".json").read_bytes()
        with self.assertRaises(ExperimentError):
            register_frame(self.root, raw)
        self.assertEqual(self.manifest_path.read_bytes(), malformed)
        self.assertEqual(raw.read_bytes(), raw_bytes)
        self.assertEqual(raw.with_suffix(".json").read_bytes(), side_bytes)


class RebuildIndexTests(ExperimentTestBase):
    """Verify reconstruction of the redundant manifest index from final artifacts.

    Rebuilding may repair stale reference or inventory fields, but only from
    unambiguous completed RAW/sidecar pairs contained inside the experiment.
    """

    def make_experiment(self):
        return create_experiment(self.root, acquisition=ACQUISITION)

    def stage_file(self, subdir, name, raw_bytes=b"LUMIX-SENTINEL\n",
                   host_offset_ms=0):
        directory = self.root / subdir
        directory.mkdir(exist_ok=True)
        raw_path = directory / name
        raw_path.write_bytes(raw_bytes)
        ts = FIXED_NOW + timedelta(milliseconds=host_offset_ms)
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename=name,
            host_timestamp=ts,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        return raw_path

    def host_unix_ms(self, name):
        sidecar = json.loads(
            (self.root / "series" / name).with_suffix(".json").read_text(
                encoding="utf-8"
            )
        )
        return sidecar["host_unix_ms"]

    def test_empty_experiment_idempotent(self):
        self.make_experiment()
        manifest_bytes = self.read_manifest_bytes()
        payload = rebuild_manifest_index(self.root)
        self.assertIsNone(payload["reference"])
        self.assertEqual(payload["inventory"], [])
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_unregistered_reference_rebuilt(self):
        self.make_experiment()
        raw = self.stage_file("reference", "REF0001.RW2", host_offset_ms=100)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(payload["reference"], "reference/REF0001.RW2")
        self.assertEqual(read_manifest(self.root)["reference"],
                         "reference/REF0001.RW2")
        self.assertEqual(raw.read_bytes(), b"LUMIX-SENTINEL\n")

    def test_registered_reference_idempotent(self):
        self.make_experiment()
        raw = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, raw)
        manifest_bytes = self.read_manifest_bytes()
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(payload["reference"], "reference/REF0001.RW2")
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_two_references_ambiguous(self):
        self.make_experiment()
        self.stage_file("reference", "REF0001.RW2")
        self.stage_file("reference", "REF0002.RW2")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_registered_reference_missing_from_disk(self):
        self.make_experiment()
        raw = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, raw)
        raw.unlink()
        raw.with_suffix(".json").unlink()
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(read_manifest(self.root)["reference"],
                         "reference/REF0001.RW2")

    def test_multiple_frames_rebuilt(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        self.stage_file("series", "FRAME0002.RW2", host_offset_ms=200)
        self.stage_file("series", "FRAME0003.RW2", host_offset_ms=300)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            [
                "series/FRAME0001.RW2",
                "series/FRAME0002.RW2",
                "series/FRAME0003.RW2",
            ],
        )

    def test_inventory_ordered_by_host_unix_ms(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0001.RW2", host_offset_ms=300)
        self.stage_file("series", "FRAME0002.RW2", host_offset_ms=100)
        self.stage_file("series", "FRAME0003.RW2", host_offset_ms=200)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            [
                "series/FRAME0002.RW2",
                "series/FRAME0003.RW2",
                "series/FRAME0001.RW2",
            ],
        )
        ms_values = [entry["host_unix_ms"] for entry in payload["inventory"]]
        self.assertEqual(ms_values, sorted(ms_values))

    def test_equal_timestamp_tie_sorted_by_path(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0010.RW2", host_offset_ms=100)
        self.stage_file("series", "FRAME0002.RW2", host_offset_ms=100)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            ["series/FRAME0002.RW2", "series/FRAME0010.RW2"],
        )

    def test_stale_inventory_missing_frame_repaired(self):
        self.make_experiment()
        raw1 = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        register_frame(self.root, raw1)
        self.stage_file("series", "FRAME0002.RW2", host_offset_ms=200)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            ["series/FRAME0001.RW2", "series/FRAME0002.RW2"],
        )

    def test_stale_extra_inventory_entry_removed(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        register_frame(self.root, raw)
        manifest = read_manifest(self.root)
        manifest["inventory"] = manifest["inventory"] + [
            {"path": "series/GHOST.RW2", "host_unix_ms": 123456789}
        ]
        write_manifest(self.root, manifest)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            ["series/FRAME0001.RW2"],
        )

    def test_stale_wrong_host_unix_ms_corrected(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=150)
        expected = self.host_unix_ms("FRAME0001.RW2")
        manifest = read_manifest(self.root)
        manifest["inventory"] = [
            {"path": "series/FRAME0001.RW2", "host_unix_ms": expected + 1}
        ]
        write_manifest(self.root, manifest)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(payload["inventory"][0]["host_unix_ms"], expected)
        self.assertEqual(raw.read_bytes(), b"LUMIX-SENTINEL\n")

    def test_stale_order_canonicalized(self):
        self.make_experiment()
        raw1 = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        raw2 = self.stage_file("series", "FRAME0002.RW2", host_offset_ms=200)
        register_frame(self.root, raw1)
        register_frame(self.root, raw2)
        manifest = read_manifest(self.root)
        manifest["inventory"] = list(reversed(manifest["inventory"]))
        write_manifest(self.root, manifest)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            ["series/FRAME0001.RW2", "series/FRAME0002.RW2"],
        )

    def test_reference_never_enters_inventory(self):
        self.make_experiment()
        self.stage_file("reference", "REF0001.RW2")
        self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        payload = rebuild_manifest_index(self.root)
        self.assertEqual(payload["reference"], "reference/REF0001.RW2")
        self.assertEqual(
            [entry["path"] for entry in payload["inventory"]],
            ["series/FRAME0001.RW2"],
        )

    def test_malformed_sidecar_fails_rebuild(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        raw_path.with_suffix(".json").write_text("{bad json", encoding="utf-8")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_missing_sidecar_fails_rebuild(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_empty_raw_fails_rebuild(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0001.RW2", raw_bytes=b"")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_pending_candidate_fails_rebuild(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        pending = raw.with_suffix(".pending.json")
        write_pending_provenance(
            pending,
            item_id="item-123",
            raw_filename="FRAME0001.RW2",
            host_timestamp=FIXED_NOW,
            source_roi=ROI,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        pending_bytes = pending.read_bytes()
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(pending.read_bytes(), pending_bytes)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_symlinked_series_escape_rejected(self):
        self.make_experiment()
        link = self.root / "series"
        link.rmdir()
        external = Path(self.tmp.name) / "external-series"
        external.mkdir()
        try:
            os.symlink(str(external), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_raw_symlink_candidate_rejected(self):
        self.make_experiment()
        real = self.root / "series" / "REAL.RW2"
        real.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            real.with_suffix(".json"),
            raw_filename="REAL.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        alias = self.root / "series" / "ALIAS.RW2"
        try:
            os.symlink(str(real), str(alias))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        real_bytes = real.read_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(real.read_bytes(), real_bytes)

    def test_missing_series_directory(self):
        self.make_experiment()
        shutil.rmtree(self.root / "series")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_missing_reference_directory(self):
        self.make_experiment()
        shutil.rmtree(self.root / "reference")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_subdirectory_is_a_file(self):
        self.make_experiment()
        shutil.rmtree(self.root / "series")
        (self.root / "series").write_bytes(b"not a directory")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_sidecar_symlink_escape_rejected(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        external = Path(self.tmp.name) / "external-sidecar-rebuild"
        external.mkdir()
        external_sidecar = external / "FRAME0001.json"
        write_raw_sidecar(
            external_sidecar,
            raw_filename="FRAME0001.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        try:
            os.symlink(str(external_sidecar),
                       str(raw_path.with_suffix(".json")))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        with mock.patch.object(
            experiment_module, "read_raw_sidecar",
            wraps=experiment_module.read_raw_sidecar,
        ) as reader:
            with self.assertRaises(ExperimentError):
                rebuild_manifest_index(self.root)
            reader.assert_not_called()
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_missing_manifest_rejected(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0001.RW2")
        self.manifest_path.unlink()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertFalse(self.manifest_path.exists())

    def test_malformed_manifest_rejected(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0001.RW2")
        malformed = b"{ not json"
        self.manifest_path.write_bytes(malformed)
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.manifest_path.read_bytes(), malformed)

    def test_atomic_write_failure(self):
        self.make_experiment()
        raw_path = self.root / "series" / "FRAME0001.RW2"
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename="FRAME0001.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        manifest_bytes = self.read_manifest_bytes()
        raw_bytes = raw_path.read_bytes()
        side_bytes = raw_path.with_suffix(".json").read_bytes()
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertEqual(raw_path.read_bytes(), raw_bytes)
        self.assertEqual(raw_path.with_suffix(".json").read_bytes(), side_bytes)
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def test_rebuild_twice_idempotent(self):
        self.make_experiment()
        self.stage_file("reference", "REF0001.RW2")
        self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        self.stage_file("series", "FRAME0002.RW2", host_offset_ms=200)
        first = rebuild_manifest_index(self.root)
        manifest_bytes = self.read_manifest_bytes()
        second = rebuild_manifest_index(self.root)
        self.assertEqual(second, first)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_dangling_raw_symlink_rejected_by_rebuild(self):
        self.make_experiment()
        target = Path(self.tmp.name) / "missing-rebuild-target.RW2"
        link = self.root / "series" / "ALIAS.RW2"
        try:
            os.symlink(str(target), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            rebuild_manifest_index(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))


class PlanSeriesTests(ExperimentTestBase):
    """Verify one-time materialization of the frozen absolute series timeline.

    Planning derives every slot from one start time and fixed interval, rejects
    ambiguous pre-existing series state, and changes only the manifest.
    """

    def make_experiment(self):
        return create_experiment(self.root, acquisition=ACQUISITION)

    def stage_file(self, subdir, name, host_offset_ms=0):
        directory = self.root / subdir
        directory.mkdir(exist_ok=True)
        raw_path = directory / name
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename=name,
            host_timestamp=FIXED_NOW + timedelta(milliseconds=host_offset_ms),
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        return raw_path

    def snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def assert_unplanned(self):
        payload = read_manifest(self.root)
        self.assertEqual(
            payload["series_plan"],
            {"interval_seconds": None, "requested_count": None, "planned_start": None},
        )

    def test_a_normal_plan_materialization(self):
        self.make_experiment()
        result = plan_series(
            self.root,
            acquisition_minutes=180,
            step_minutes=10,
            start_delay_minutes=0,
        )
        plan = result["series_plan"]
        self.assertEqual(plan["requested_count"], 19)
        self.assertEqual(plan["interval_seconds"], 600.0)
        self.assertEqual(plan["planned_start"], FIXED_ISO)
        self.assertEqual(read_manifest(self.root)["series_plan"], plan)

    def test_b_ten_minute_steps_seven_frames(self):
        self.make_experiment()
        result = plan_series(
            self.root, acquisition_minutes=60, step_minutes=10
        )
        self.assertEqual(result["series_plan"]["requested_count"], 7)
        self.assertEqual(result["series_plan"]["interval_seconds"], 600.0)

    def test_c_decimal_minutes_step_interval(self):
        self.make_experiment()
        result = plan_series(
            self.root,
            acquisition_minutes=1.15,
            step_minutes=0.2875,
            start_delay_minutes=0,
        )
        self.assertEqual(result["series_plan"]["requested_count"], 5)
        self.assertEqual(result["series_plan"]["interval_seconds"], 17.25)

    def test_d_step_equals_duration_two_frames(self):
        self.make_experiment()
        result = plan_series(
            self.root, acquisition_minutes=10, step_minutes=10
        )
        self.assertEqual(result["series_plan"]["requested_count"], 2)
        self.assertEqual(result["series_plan"]["interval_seconds"], 600.0)

    def test_e_delay_changes_only_planned_start(self):
        self.make_experiment()
        first = plan_series(
            self.root, acquisition_minutes=180, step_minutes=10
        )
        other = Path(self.tmp.name) / "experiment-other"
        create_experiment(other, acquisition=ACQUISITION)
        second = plan_series(
            other,
            acquisition_minutes=180,
            step_minutes=10,
            start_delay_minutes=5,
        )
        self.assertEqual(
            second["series_plan"]["interval_seconds"],
            first["series_plan"]["interval_seconds"],
        )
        self.assertEqual(
            second["series_plan"]["requested_count"],
            first["series_plan"]["requested_count"],
        )
        self.assertNotEqual(
            second["series_plan"]["planned_start"],
            first["series_plan"]["planned_start"],
        )

    def test_f_decimal_minutes_delay(self):
        self.make_experiment()
        result = plan_series(
            self.root,
            acquisition_minutes=180,
            step_minutes=10,
            start_delay_minutes=1.15,
        )
        self.assertEqual(
            result["series_plan"]["planned_start"], "2026-08-19T11:42:09.000+02:00"
        )

    def test_g_non_divisible_schedule_rejected(self):
        self.make_experiment()
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            plan_series(
                self.root, acquisition_minutes=180, step_minutes=13
            )
        self.assertIn("integer number of step intervals", str(ctx.exception))
        self.assertEqual(self.read_manifest_bytes(), before)
        self.assert_unplanned()
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def test_h_decimal_divisibility_not_rejected(self):
        self.make_experiment()
        result = plan_series(
            self.root, acquisition_minutes=0.3, step_minutes=0.1
        )
        self.assertEqual(result["series_plan"]["requested_count"], 4)
        self.assertEqual(result["series_plan"]["interval_seconds"], 6.0)

    def test_h2_large_non_integer_ratio_rejected(self):
        self.make_experiment()
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            plan_series(
                self.root,
                acquisition_minutes=1_000_000_000.4,
                step_minutes=1.0,
            )
        self.assertIn("integer number of step intervals", str(ctx.exception))
        self.assertEqual(self.read_manifest_bytes(), before)
        self.assert_unplanned()
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def test_i_invalid_step_minutes_rejected(self):
        self.make_experiment()
        before = self.read_manifest_bytes()
        for value in (0, -1.0, True, float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ExperimentError):
                    plan_series(
                        self.root,
                        acquisition_minutes=60,
                        step_minutes=value,
                        start_delay_minutes=0,
                    )
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_j_invalid_acquisition_and_delay_rejected(self):
        self.make_experiment()
        before = self.read_manifest_bytes()
        for value in (0, -1.0, True, float("nan"), float("inf"), float("-inf")):
            with self.subTest(field="acquisition", value=value):
                with self.assertRaises(ExperimentError):
                    plan_series(
                        self.root,
                        acquisition_minutes=value,
                        step_minutes=10,
                        start_delay_minutes=0,
                    )
        for value in (-1.0, True, float("nan"), float("inf"), float("-inf")):
            with self.subTest(field="delay", value=value):
                with self.assertRaises(ExperimentError):
                    plan_series(
                        self.root,
                        acquisition_minutes=60,
                        step_minutes=10,
                        start_delay_minutes=value,
                    )
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_k_existing_reference_does_not_block(self):
        self.make_experiment()
        raw = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, raw)
        result = plan_series(
            self.root, acquisition_minutes=180, step_minutes=10
        )
        self.assertEqual(result["reference"], "reference/REF0001.RW2")
        self.assertEqual(result["series_plan"]["requested_count"], 19)

    def test_l_existing_series_artifacts_block(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        self.assertEqual(self.read_manifest_bytes(), before)
        self.assert_unplanned()

    def test_l2_unregistered_completed_series_raw_blocks(self):
        self.make_experiment()
        self.stage_file("series", "FRAME0001.RW2")
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        self.assertIn("stale", str(ctx.exception))
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_m_pending_and_journal_block(self):
        self.make_experiment()
        pending = self.root / "series" / "BLOCKED.pending.json"
        write_pending_provenance(
            pending,
            item_id="100",
            raw_filename="BLOCKED.RW2",
            host_timestamp=FIXED_NOW,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        pending_bytes = pending.read_bytes()
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        self.assertEqual(pending.read_bytes(), pending_bytes)
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_m2_capture_journal_blocks(self):
        self.make_experiment()
        journal = self.root / "capture_journal.journal"
        write_capture_journal(
            journal,
            host_timestamp=FIXED_NOW,
            baseline_item_ids=["1"],
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        journal_bytes = journal.read_bytes()
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        self.assertEqual(journal.read_bytes(), journal_bytes)
        self.assertEqual(self.read_manifest_bytes(), before)

    def test_n_replanning_blocked_and_planned_start_frozen(self):
        self.make_experiment()
        plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        before = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            plan_series(
                self.root, acquisition_minutes=180, step_minutes=10
            )
        self.assertIn("already materialized", str(ctx.exception))
        self.assertEqual(self.read_manifest_bytes(), before)
        self.assertEqual(
            read_manifest(self.root)["series_plan"]["planned_start"], FIXED_ISO
        )

    def test_o_atomic_failure_preserves_manifest(self):
        self.make_experiment()
        before = self.read_manifest_bytes()
        with mock.patch.object(
            experiment_module.os, "replace", side_effect=OSError("simulated")
        ):
            with self.assertRaises(ExperimentError):
                plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        self.assertEqual(self.read_manifest_bytes(), before)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_p_no_sleep_no_decode_no_validate_no_rebuild(self):
        self.make_experiment()
        sys.modules.pop("lumix_g7.analysis.raw", None)
        with mock.patch("time.sleep") as sleeper, mock.patch.dict(
            sys.modules, {"lumix_g7.analysis.raw": None}
        ), mock.patch.object(experiment_module, "validate_experiment") as validator, mock.patch.object(
            experiment_module, "rebuild_manifest_index"
        ) as rebuilder:
            plan_series(
                self.root,
                acquisition_minutes=180,
                step_minutes=10,
                start_delay_minutes=30,
            )
        sleeper.assert_not_called()
        validator.assert_not_called()
        rebuilder.assert_not_called()

    def test_success_modifies_only_manifest(self):
        self.make_experiment()
        before = self.snapshot_bytes()
        plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        after = self.snapshot_bytes()
        self.assertEqual(set(after) - set(before), set())
        changed = [p for p in after if after[p] != before.get(p)]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0], self.manifest_path)
        self.assertFalse(list(self.root.rglob("*.tmp")))

def _fake_frame(path, *, width, height, focal, iso, shutter, aperture, camera_ts):
    """Build decoder-like RAW metadata without opening an actual RAW file."""
    from lumix_g7.analysis.raw import RawCfaSite, RawFrame, RawMetadata

    sites = (
        RawCfaSite(0, 0, 0, "R", "R"),
        RawCfaSite(0, 1, 1, "G", "G1"),
        RawCfaSite(1, 0, 1, "G", "G2"),
        RawCfaSite(1, 1, 2, "B", "B"),
    )
    metadata = RawMetadata(
        path=str(path),
        raw_width=width,
        raw_height=height,
        visible_width=width,
        visible_height=height,
        top_margin=0,
        left_margin=0,
        cfa_sites=sites,
        black_level_per_channel=(63, 63, 63, 63),
        white_level=16383,
        camera_white_level_per_channel=None,
        backend_name="fake",
        backend_version=None,
        focal_length_mm=focal,
        iso_speed=iso,
        shutter_speed=shutter,
        aperture=aperture,
        camera_timestamp=camera_ts,
    )
    return RawFrame(metadata=metadata, mosaic=object())


class ValidateExperimentTests(ExperimentTestBase):
    """Verify read-only consistency checks across manifest, sidecars, and RAW data.

    Validation must detect stale indexes, unresolved transients, provenance
    mismatches, and incompatible decoded RAW metadata without repairing or
    rewriting the experiment.
    """

    def make_experiment(self, setup=None):
        if setup is None:
            setup = {
                "focal_length_mm": None,
                "white_balance_kelvin": None,
                "roi": None,
            }
        return create_experiment(self.root, acquisition=ACQUISITION, setup=setup)

    def stage_file(self, subdir, name, *, host_offset_ms=0, roi=FULL_ROI, focal=18.0):
        directory = self.root / subdir
        directory.mkdir(exist_ok=True)
        raw_path = directory / name
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename=name,
            host_timestamp=FIXED_NOW + timedelta(milliseconds=host_offset_ms),
            roi=roi,
            focal_length_mm=focal,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        return raw_path

    def patch_loader(self, **overrides):
        kwargs = dict(
            width=4592,
            height=3448,
            focal=18.0,
            iso=320.0,
            shutter=1 / 4000,
            aperture=8.0,
            camera_ts=None,
        )
        kwargs.update(overrides)
        return mock.patch(
            "lumix_g7.analysis.raw.load_raw_frame",
            side_effect=lambda path: _fake_frame(path, **kwargs),
        )

    def test_empty_experiment_validates_read_only(self):
        self.make_experiment()
        manifest_bytes = self.read_manifest_bytes()
        result = validate_experiment(self.root)
        self.assertEqual(result["reference"], None)
        self.assertEqual(result["inventory"], [])
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_valid_reference_validates(self):
        self.make_experiment()
        raw = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, raw)
        with self.patch_loader() as loader:
            result = validate_experiment(self.root)
        self.assertEqual(result["reference"], "reference/REF0001.RW2")
        self.assertEqual(result["inventory"], [])
        loader.assert_called_once()

    def test_valid_multiple_series_validates(self):
        self.make_experiment()
        for index in (1, 2, 3):
            raw = self.stage_file("series", f"FRAME{index:04d}.RW2",
                                  host_offset_ms=100 * index)
            register_frame(self.root, raw)
        with self.patch_loader() as loader:
            result = validate_experiment(self.root)
        self.assertEqual(len(result["inventory"]), 3)
        loader.assert_called()

    def test_valid_reference_and_series(self):
        self.make_experiment()
        ref = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, ref)
        for index in (1, 2):
            raw = self.stage_file("series", f"FRAME{index:04d}.RW2",
                                  host_offset_ms=100 * index)
            register_frame(self.root, raw)
        with self.patch_loader() as loader:
            result = validate_experiment(self.root)
        self.assertEqual(result["reference"], "reference/REF0001.RW2")
        self.assertEqual(len(result["inventory"]), 2)
        self.assertEqual(loader.call_count, 3)

    def test_stale_reference_fails_not_rebuilt(self):
        self.make_experiment()
        self.stage_file("reference", "REF0001.RW2")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_stale_missing_inventory_entry_fails(self):
        self.make_experiment()
        raw1 = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw1)
        self.stage_file("series", "FRAME0002.RW2")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)

    def test_stale_extra_inventory_entry_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        payload = read_manifest(self.root)
        payload["inventory"] = payload["inventory"] + [
            {"path": "series/GHOST.RW2", "host_unix_ms": 123456789}
        ]
        self.write_manifest_file(payload)
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)

    def test_wrong_inventory_host_unix_ms_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        register_frame(self.root, raw)
        payload = read_manifest(self.root)
        payload["inventory"] = [
            {"path": "series/FRAME0001.RW2",
             "host_unix_ms": payload["inventory"][0]["host_unix_ms"] + 1}
        ]
        self.write_manifest_file(payload)
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)

    def test_non_canonical_inventory_order_fails(self):
        self.make_experiment()
        raw1 = self.stage_file("series", "FRAME0001.RW2", host_offset_ms=100)
        raw2 = self.stage_file("series", "FRAME0002.RW2", host_offset_ms=200)
        register_frame(self.root, raw1)
        register_frame(self.root, raw2)
        payload = read_manifest(self.root)
        payload["inventory"] = list(reversed(payload["inventory"]))
        self.write_manifest_file(payload)
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)

    def test_orphan_final_sidecar_series_fails(self):
        self.make_experiment()
        write_raw_sidecar(
            self.root / "series" / "ORPHAN.json",
            raw_filename="ORPHAN.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)

    def test_orphan_final_sidecar_reference_fails(self):
        self.make_experiment()
        write_raw_sidecar(
            self.root / "reference" / "ORPHAN.json",
            raw_filename="ORPHAN.RW2",
            host_timestamp=FIXED_NOW,
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)

    def test_orphan_pending_without_raw_fails(self):
        self.make_experiment()
        write_pending_provenance(
            self.root / "series" / "LONELY.pending.json",
            item_id="item-1",
            raw_filename="LONELY.RW2",
            host_timestamp=FIXED_NOW,
            source_roi=None,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)

    def test_capture_journal_fails_and_is_untouched(self):
        self.make_experiment()
        journal = self.root / "series" / "capture_journal.journal"
        write_capture_journal(
            journal,
            host_timestamp=FIXED_NOW,
            baseline_item_ids=["100"],
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        journal_bytes = journal.read_bytes()
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)
        self.assertEqual(journal.read_bytes(), journal_bytes)

    def test_manifest_iso_mismatch_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        payload = read_manifest(self.root)
        payload["acquisition"]["iso"] = 640
        self.write_manifest_file(payload)
        with self.patch_loader() as loader:
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)
        loader.assert_not_called()

    def test_manifest_aperture_mismatch_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        payload = read_manifest(self.root)
        payload["acquisition"]["aperture"] = 11.0
        self.write_manifest_file(payload)
        with self.patch_loader() as loader:
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)
        loader.assert_not_called()

    def test_manifest_shutter_mismatch_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        payload = read_manifest(self.root)
        payload["acquisition"]["shutter_seconds"] = 0.001
        self.write_manifest_file(payload)
        with self.patch_loader() as loader:
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)
        loader.assert_not_called()

    def _consistent_single_frame(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)

    def test_raw_iso_mismatch_fails(self):
        self._consistent_single_frame()
        with self.patch_loader(iso=640.0):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_raw_shutter_mismatch_fails(self):
        self._consistent_single_frame()
        with self.patch_loader(shutter=0.001):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_raw_aperture_mismatch_fails(self):
        self._consistent_single_frame()
        with self.patch_loader(aperture=11.0):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_missing_raw_acquisition_metadata_unverifiable(self):
        self._consistent_single_frame()
        with self.patch_loader(iso=None, shutter=None, aperture=None):
            with self.assertRaises(ExperimentError) as ctx:
                validate_experiment(self.root)
        self.assertIn("cannot be fully verified", str(ctx.exception))

    def test_sidecar_focal_mismatch_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", focal=18.0)
        register_frame(self.root, raw)
        with self.patch_loader(focal=20.0):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_sidecar_focal_none_raw_numeric_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", focal=None)
        register_frame(self.root, raw)
        with self.patch_loader(focal=18.0):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_sidecar_focal_numeric_raw_none_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", focal=18.0)
        register_frame(self.root, raw)
        with self.patch_loader(focal=None):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_setup_focal_matches_every_raw(self):
        setup = {
            "focal_length_mm": 18.0,
            "white_balance_kelvin": None,
            "roi": None,
        }
        self.make_experiment(setup=setup)
        for index in (1, 2):
            raw = self.stage_file("series", f"FRAME{index:04d}.RW2",
                                  focal=18.0, host_offset_ms=100 * index)
            register_frame(self.root, raw)
        with self.patch_loader(focal=18.0):
            result = validate_experiment(self.root)
        self.assertEqual(len(result["inventory"]), 2)

    def test_setup_focal_mismatch_fails(self):
        setup = {
            "focal_length_mm": 18.0,
            "white_balance_kelvin": None,
            "roi": None,
        }
        self.make_experiment(setup=setup)
        raw = self.stage_file("series", "FRAME0001.RW2", focal=18.0)
        register_frame(self.root, raw)
        with self.patch_loader(focal=20.0):
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_setup_focal_numeric_missing_raw_focal_unverifiable(self):
        setup = {
            "focal_length_mm": 18.0,
            "white_balance_kelvin": None,
            "roi": None,
        }
        self.make_experiment(setup=setup)
        raw = self.stage_file("series", "FRAME0001.RW2", focal=None)
        register_frame(self.root, raw)
        with self.patch_loader(focal=None):
            with self.assertRaises(ExperimentError) as ctx:
                validate_experiment(self.root)
        self.assertIn("cannot be verified", str(ctx.exception))

    def test_setup_roi_maps_to_raw_dimensions(self):
        jpeg_roi = AnalysisRoi(100, 50, 500, 300,
                               image_width=640, image_height=480)
        setup = {
            "focal_length_mm": None,
            "white_balance_kelvin": None,
            "roi": jpeg_roi.to_dict(),
        }
        self.make_experiment(setup=setup)
        expected = map_roi(jpeg_roi, 4592, 3448)
        raw = self.stage_file("series", "FRAME0001.RW2", roi=expected)
        register_frame(self.root, raw)
        with self.patch_loader():
            result = validate_experiment(self.root)
        self.assertEqual(len(result["inventory"]), 1)

    def test_sidecar_roi_mismatch_after_mapping_fails(self):
        jpeg_roi = AnalysisRoi(100, 50, 500, 300,
                               image_width=640, image_height=480)
        setup = {
            "focal_length_mm": None,
            "white_balance_kelvin": None,
            "roi": jpeg_roi.to_dict(),
        }
        self.make_experiment(setup=setup)
        raw = self.stage_file("series", "FRAME0001.RW2", roi=ROI)
        register_frame(self.root, raw)
        with self.patch_loader():
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_setup_roi_none_requires_full_visible_roi(self):
        self.make_experiment()
        full = AnalysisRoi(0, 0, 4592, 3448,
                           image_width=4592, image_height=3448)
        raw = self.stage_file("series", "FRAME0001.RW2", roi=full)
        register_frame(self.root, raw)
        with self.patch_loader():
            result = validate_experiment(self.root)
        self.assertEqual(len(result["inventory"]), 1)

    def test_setup_roi_none_mismatch_fails(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2", roi=ROI)
        register_frame(self.root, raw)
        with self.patch_loader():
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)

    def test_camera_timestamp_not_compared_to_host(self):
        self._consistent_single_frame()
        with self.patch_loader(camera_ts=FIXED_NOW - timedelta(minutes=5)):
            result = validate_experiment(self.root)
        self.assertEqual(len(result["inventory"]), 1)

    def test_white_balance_not_falsely_checked(self):
        setup = {
            "focal_length_mm": None,
            "white_balance_kelvin": 5500,
            "roi": None,
        }
        self.make_experiment(setup=setup)
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        with self.patch_loader():
            result = validate_experiment(self.root)
        self.assertEqual(result["setup"]["white_balance_kelvin"], 5500)

    def test_decode_failure_wrapped_with_cause(self):
        self._consistent_single_frame()
        with mock.patch(
            "lumix_g7.analysis.raw.load_raw_frame",
            side_effect=ValueError("corrupt file"),
        ):
            with self.assertRaises(ExperimentError) as ctx:
                validate_experiment(self.root)
        self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_missing_analysis_dependency_import_error(self):
        self._consistent_single_frame()
        with mock.patch(
            "lumix_g7.analysis.raw.load_raw_frame",
            side_effect=ImportError(
                "reading RAW files requires the optional 'analysis' extra"
            ),
        ):
            with self.assertRaises(ImportError):
                validate_experiment(self.root)

    def test_subdir_escape_rejected_before_external_scan(self):
        self.make_experiment()
        link = self.root / "series"
        link.rmdir()
        external = Path(self.tmp.name) / "external-escape"
        external.mkdir()
        external_journal = external / "capture_journal.journal"
        write_capture_journal(
            external_journal,
            host_timestamp=FIXED_NOW,
            baseline_item_ids=["1"],
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
        )
        try:
            os.symlink(str(external), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            validate_experiment(self.root)
        message = str(ctx.exception)
        self.assertNotIn("capture journal", message)
        self.assertTrue(
            "must resolve" in message or "symlinked" in message,
            f"expected a containment rejection, got: {message}",
        )
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def test_dangling_pending_symlink_rejected_by_name(self):
        self.make_experiment()
        target = Path(self.tmp.name) / "missing-pending-target.json"
        link = self.root / "series" / "LOST.pending.json"
        try:
            os.symlink(str(target), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        with self.assertRaises(ExperimentError) as ctx:
            validate_experiment(self.root)
        self.assertIn("pending", str(ctx.exception))

    def test_dangling_raw_symlink_rejected(self):
        self.make_experiment()
        target = Path(self.tmp.name) / "missing-raw-target.RW2"
        link = self.root / "series" / "ALIAS.RW2"
        try:
            os.symlink(str(target), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        manifest_bytes = self.read_manifest_bytes()
        with self.assertRaises(ExperimentError):
            validate_experiment(self.root)
        self.assertEqual(self.read_manifest_bytes(), manifest_bytes)
        self.assertFalse(list(self.root.glob("manifest.json.tmp")))

    def test_dangling_journal_symlink_rejected_by_name(self):
        self.make_experiment()
        target = Path(self.tmp.name) / "missing-journal-target"
        link = self.root / "series" / "capture_journal.journal"
        try:
            os.symlink(str(target), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not available")
        with self.assertRaises(ExperimentError) as ctx:
            validate_experiment(self.root)
        self.assertIn("journal", str(ctx.exception))

    def test_mixed_case_raw_extension_pair_validates(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME.Rw2")
        register_frame(self.root, raw)
        with self.patch_loader():
            result = validate_experiment(self.root)
        self.assertEqual(result["inventory"][0]["path"], "series/FRAME.Rw2")

    def _snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def test_success_leaves_every_file_byte_identical(self):
        self.make_experiment()
        ref = self.stage_file("reference", "REF0001.RW2")
        register_reference(self.root, ref)
        for index in (1, 2):
            raw = self.stage_file("series", f"FRAME{index:04d}.RW2",
                                  host_offset_ms=100 * index)
            register_frame(self.root, raw)
        before = self._snapshot_bytes()
        with self.patch_loader():
            validate_experiment(self.root)
        self.assertEqual(self._snapshot_bytes(), before)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_failure_leaves_every_file_byte_identical(self):
        self.make_experiment()
        raw = self.stage_file("series", "FRAME0001.RW2")
        register_frame(self.root, raw)
        payload = read_manifest(self.root)
        payload["acquisition"]["iso"] = 640
        self.write_manifest_file(payload)
        before = self._snapshot_bytes()
        with self.patch_loader():
            with self.assertRaises(ExperimentError):
                validate_experiment(self.root)
        self.assertEqual(self._snapshot_bytes(), before)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def test_never_calls_write_manifest(self):
        self._consistent_single_frame()
        with self.patch_loader():
            with mock.patch.object(experiment_module, "write_manifest") as writer:
                validate_experiment(self.root)
        writer.assert_not_called()

    def test_never_calls_rebuild_manifest_index(self):
        self._consistent_single_frame()
        with self.patch_loader():
            with mock.patch.object(
                experiment_module, "rebuild_manifest_index"
            ) as rebuilder:
                validate_experiment(self.root)
        rebuilder.assert_not_called()


class SeriesSlotStatusTests(ExperimentTestBase):
    """Verify read-only status derivation for every slot in a frozen series plan.

    The shared fixture uses a 180-minute acquisition with 10-minute spacing,
    producing 19 slots from ``FIXED_NOW``. Slot ownership comes exclusively from
    explicit ``series_index`` provenance; timestamps and filenames are never
    used to infer identity.
    """

    def make_planned(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        plan_series(self.root, acquisition_minutes=180, step_minutes=10)
        return read_manifest(self.root)

    def planned_at(self, index):
        return FIXED_NOW + timedelta(minutes=10 * index)

    def stage_raw(self, name, series_index=None, host_offset_ms=0):
        raw_path = self.root / "series" / name
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        write_raw_sidecar(
            raw_path.with_suffix(".json"),
            raw_filename=name,
            host_timestamp=FIXED_NOW + timedelta(milliseconds=host_offset_ms),
            roi=ROI,
            focal_length_mm=18.0,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
            series_index=series_index,
        )
        return raw_path

    def stage_raw_bytes(self, name):
        raw_path = self.root / "series" / name
        raw_path.write_bytes(b"LUMIX-SENTINEL\n")
        return raw_path

    def stage_pending(self, name, series_index=None):
        write_pending_provenance(
            self.root / "series" / name,
            item_id="12345678",
            raw_filename=name[: -len(".pending.json")] + ".RW2",
            host_timestamp=FIXED_NOW,
            source_roi=None,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
            series_index=series_index,
        )

    def stage_journal(self, series_index=None):
        write_capture_journal(
            self.root / "series" / CAPTURE_JOURNAL_FILENAME,
            host_timestamp=FIXED_NOW,
            baseline_item_ids=["DO1000002", "DO1000001"],
            source_roi=None,
            requested_iso=ACQUISITION["iso"],
            requested_aperture=ACQUISITION["aperture"],
            requested_shutter_seconds=ACQUISITION["shutter_seconds"],
            series_index=series_index,
        )

    def snapshot_bytes(self):
        return {
            path: path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def assert_unchanged(self, before):
        self.assertEqual(self.snapshot_bytes(), before)
        self.assertFalse(list(self.root.rglob("*.tmp")))

    def _assert_entry(self, entry, index, status, raw_path=None):
        self.assertEqual(
            set(entry.keys()),
            {"series_index", "planned_time", "status", "raw_path"},
        )
        self.assertEqual(entry["series_index"], index)
        self.assertEqual(entry["planned_time"], self.planned_at(index))
        self.assertEqual(entry["status"], status)
        self.assertEqual(entry["raw_path"], raw_path)

    # An experiment without a materialized plan has no slot state to report.
    def test_a_unplanned_experiment_rejected_read_only(self):
        create_experiment(self.root, acquisition=ACQUISITION)
        before = self.snapshot_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root)
        self.assertIn("materialized series_plan", str(ctx.exception))
        self.assert_unchanged(before)

    # Before the frozen start time, every unresolved slot is still future.
    def test_b_all_slots_future(self):
        self.make_planned()
        entries = series_slot_status(
            self.root, now=FIXED_NOW - timedelta(seconds=1)
        )
        self.assertEqual(len(entries), 19)
        for index, entry in enumerate(entries):
            self._assert_entry(entry, index, "FUTURE")

    # Once a planned time has passed, an empty slot is derived as missed.
    def test_c_passed_empty_slots_missed(self):
        self.make_planned()
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=25)
        )
        expected = ["MISSED"] * 3 + ["FUTURE"] * 16
        self.assertEqual([entry["status"] for entry in entries], expected)

    # The planned instant itself belongs to the passed side of the boundary.
    def test_d_boundary_planned_time_equal_now_missed(self):
        self.make_planned()
        entries = series_slot_status(self.root, now=FIXED_NOW)
        self.assertEqual(entries[0]["status"], "MISSED")
        self.assertEqual(entries[1]["status"], "FUTURE")

    # A completed RAW with explicit slot identity owns that slot.
    def test_e_completed_raw_complete_with_raw_path(self):
        self.make_planned()
        self.stage_raw("FRAME0001.RW2", series_index=0)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[0], 0, "COMPLETE", "series/FRAME0001.RW2")
        self.assertEqual(entries[1]["status"], "FUTURE")

    # Completion is durable and does not change when the timeline advances.
    def test_f_completed_past_slot_stays_complete(self):
        self.make_planned()
        self.stage_raw("FRAME0006.RW2", series_index=5)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(hours=5)
        )
        self._assert_entry(entries[5], 5, "COMPLETE", "series/FRAME0006.RW2")
        self.assertEqual(
            [entry["status"] for entry in entries],
            ["MISSED"] * 5 + ["COMPLETE"] + ["MISSED"] * 13,
        )

    # Explicit slot identity takes precedence over temporal proximity.
    def test_g_explicit_index_beats_host_timestamp(self):
        self.make_planned()
        self.stage_raw(
            "FRAME0002.RW2",
            series_index=2,
            host_offset_ms=100 * 60 * 1000,
        )
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=90)
        )
        self._assert_entry(entries[2], 2, "COMPLETE", "series/FRAME0002.RW2")
        self.assertEqual(entries[10]["status"], "FUTURE")

    # Planned experiments require explicit slot identity on completed RAWs.
    def test_h_completed_raw_missing_index_fails(self):
        self.make_planned()
        self.stage_raw("FRAME0001.RW2")
        before = self.snapshot_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("lacks a series_index", str(ctx.exception))
        self.assert_unchanged(before)

    # A completed artifact cannot claim a slot outside the frozen plan.
    def test_i_completed_index_equal_count_fails(self):
        self.make_planned()
        self.stage_raw("FRAME0020.RW2", series_index=19)
        before = self.snapshot_bytes()
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("out of range", str(ctx.exception))
        self.assert_unchanged(before)

    # Two completed RAWs cannot own the same planned slot.
    def test_j_duplicate_completed_index_fails(self):
        self.make_planned()
        self.stage_raw("FRAME0001.RW2", series_index=1)
        self.stage_raw("FRAME0002.RW2", series_index=1)
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("duplicate completed RAW ownership", str(ctx.exception))

    # Pending provenance means the slot has activity that is not finalized.
    def test_k_pending_only_unresolved(self):
        self.make_planned()
        self.stage_pending("FRAME0004.pending.json", series_index=3)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[3], 3, "UNRESOLVED")

    # A downloaded RAW remains unresolved until final provenance is complete.
    def test_l_pending_plus_raw_no_final_unresolved(self):
        self.make_planned()
        self.stage_raw_bytes("FRAME0002.RW2")
        self.stage_pending("FRAME0002.pending.json", series_index=2)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[2], 2, "UNRESOLVED")

    # Remaining pending provenance keeps the slot unresolved even if a final exists.
    def test_m_pending_plus_raw_plus_final_unresolved(self):
        self.make_planned()
        self.stage_raw("FRAME0002.RW2", series_index=2)
        self.stage_pending("FRAME0002.pending.json", series_index=2)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[2], 2, "UNRESOLVED")

    # A capture journal records an attempted slot whose media identity is unresolved.
    def test_n_journal_only_unresolved(self):
        self.make_planned()
        self.stage_journal(series_index=5)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[5], 5, "UNRESOLVED")

    # Matching journal and pending provenance still represent unfinished recovery.
    def test_o_journal_plus_pending_same_index_unresolved(self):
        self.make_planned()
        self.stage_journal(series_index=4)
        self.stage_pending("FRAME0005.pending.json", series_index=4)
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[4], 4, "UNRESOLVED")

    # Multiple pending claims for one slot are ambiguous and must be rejected.
    def test_p_two_pending_same_index_fails(self):
        self.make_planned()
        self.stage_pending("FRAME0001.pending.json", series_index=1)
        self.stage_pending("FRAME0002.pending.json", series_index=1)
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("duplicate pending provenance", str(ctx.exception))

    # Transient provenance is subject to the same slot-range constraints.
    def test_q_transient_index_out_of_range_fails(self):
        self.make_planned()
        self.stage_pending("FRAME0020.pending.json", series_index=19)
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("out of range", str(ctx.exception))
        (self.root / "series" / "FRAME0020.pending.json").unlink()
        self.stage_journal(series_index=19)
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("out of range", str(ctx.exception))

    # Pending provenance cannot claim a slot already owned by a different final RAW.
    def test_r_pending_collides_with_completed_fails(self):
        self.make_planned()
        self.stage_raw("FRAME0002.RW2", series_index=2)
        self.stage_pending("FRAME0009.pending.json", series_index=2)
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("conflicting provenance", str(ctx.exception))

    # Journal provenance cannot claim a slot already owned by a completed RAW.
    def test_r2_journal_collides_with_completed_fails(self):
        self.make_planned()
        self.stage_raw("FRAME0002.RW2", series_index=2)
        self.stage_journal(series_index=2)
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        self.assertIn("conflicting provenance", str(ctx.exception))

    # Slot status is derived from per-RAW provenance, not the redundant inventory.
    def test_s_inventory_lag_still_complete(self):
        self.make_planned()
        self.stage_raw("FRAME0001.RW2", series_index=0)
        self.assertEqual(read_manifest(self.root)["inventory"], [])
        before = self.snapshot_bytes()
        entries = series_slot_status(
            self.root, now=FIXED_NOW + timedelta(minutes=5)
        )
        self._assert_entry(entries[0], 0, "COMPLETE", "series/FRAME0001.RW2")
        self.assert_unchanged(before)

    # Status evaluation requires an explicit timezone-aware reference time.
    def test_t_invalid_now_rejected(self):
        self.make_planned()
        for bad in (
            "2026-08-19T11:41:00.000+02:00",
            datetime(2026, 8, 19, 11, 41),
            123,
        ):
            with self.assertRaises(ExperimentError):
                series_slot_status(self.root, now=bad)
        series_slot_status(self.root, now=FIXED_NOW + timedelta(minutes=1))

    # Status inspection is strictly read-only.
    def test_u_status_leaves_files_byte_identical(self):
        self.make_planned()
        self.stage_raw("FRAME0001.RW2", series_index=0)
        self.stage_pending("FRAME0004.pending.json", series_index=3)
        self.stage_journal(series_index=6)
        before = self.snapshot_bytes()
        series_slot_status(self.root, now=FIXED_NOW + timedelta(minutes=5))
        self.assert_unchanged(before)

    # Slot status uses durable provenance only; no decode or repair is needed.
    def test_v_no_decode_no_rebuild_no_manifest_write(self):
        self.make_planned()
        self.stage_raw("FRAME0001.RW2", series_index=0)
        with mock.patch.object(experiment_module, "write_manifest") as writer:
            with mock.patch.object(
                experiment_module, "rebuild_manifest_index"
            ) as rebuilder:
                with mock.patch.object(
                    experiment_module,
                    "_load_raw_frame_for_validation",
                ) as decoder:
                    entries = series_slot_status(
                        self.root, now=FIXED_NOW + timedelta(minutes=5)
                    )
        writer.assert_not_called()
        rebuilder.assert_not_called()
        decoder.assert_not_called()
        self.assertEqual(entries[0]["status"], "COMPLETE")

    # Symlinked transient artifacts are rejected before external content is read.
    def test_w_transient_symlink_escape_rejected(self):
        self.make_planned()
        external = Path(self.tmp.name) / "external"
        external.mkdir()
        (external / "EVIL.pending.json").write_text(
            "{not json", encoding="utf-8"
        )
        link = self.root / "series" / "EVIL.pending.json"
        try:
            os.symlink(str(external / "EVIL.pending.json"), str(link))
        except OSError:
            self.skipTest("symlink creation not available")
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        message = str(ctx.exception)
        self.assertTrue(
            "must resolve" in message or "symlinked" in message,
            message,
        )
        link.unlink()
        journal_link = self.root / "series" / CAPTURE_JOURNAL_FILENAME
        os.symlink(str(external / "EVIL.pending.json"), str(journal_link))
        with self.assertRaises(ExperimentError) as ctx:
            series_slot_status(self.root, now=FIXED_NOW)
        message = str(ctx.exception)
        self.assertTrue(
            "must resolve" in message or "symlinked" in message,
            message,
        )


if __name__ == "__main__":
    unittest.main()