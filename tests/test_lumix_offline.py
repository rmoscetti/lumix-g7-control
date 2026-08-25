"""
Lumix G7 Vision — Offline service tests

Exercises the final offline service tool, including experiment recovery,
standalone recovery, manifest validation and rebuilding, and regeneration of
analysis CSV files. Camera access is mocked unless a recovery path genuinely
requires the camera media interface.

The suite emphasizes conservative behavior around existing experiment data:
recovery state must be rechecked before mutation, ambiguous provenance must stop
processing, filesystem containment must be enforced, and failed analysis writes
must preserve any previously valid output.

Author: Roberto Moscetti
Version: 0.2.0
"""

import csv
import shutil
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir():
    import sys

    sys.path.insert(0, str(TOOLS_DIR))

try:
    import lumix_offline
except ImportError:
    lumix_offline = None

from lumix_g7.experiment import create_experiment, plan_series, read_manifest, register_frame, validate_experiment, write_manifest
from lumix_g7.roi import AnalysisRoi
from lumix_g7.sidecar import CAPTURE_JOURNAL_FILENAME, write_pending_provenance, write_raw_sidecar

ACQUISITION = {"iso": 320, "aperture": 8.0, "shutter_seconds": 0.00025}
T0 = datetime(2026, 8, 21, 11, 0, tzinfo=timezone.utc)
ROI = AnalysisRoi(0, 0, 100, 80, image_width=100, image_height=80)
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
RAW_SAMPLE = FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2"


def _write_pair(directory: Path, name: str, *, series_index=None) -> Path:
    raw = directory / name
    raw.write_bytes(b"offline raw")
    write_raw_sidecar(
        raw.with_suffix(".json"),
        raw_filename=name,
        host_timestamp=T0,
        roi=ROI,
        focal_length_mm=18.0,
        requested_iso=320,
        requested_aperture=8.0,
        requested_shutter_seconds=0.00025,
        series_index=series_index,
    )
    return raw


def _write_pending(directory: Path, *, series_index=None) -> Path:
    path = directory / "pending.pending.json"
    write_pending_provenance(
        path,
        item_id="item-1",
        raw_filename="pending.RW2",
        host_timestamp=T0,
        source_roi=None,
        requested_iso=320,
        requested_aperture=8.0,
        requested_shutter_seconds=0.00025,
        series_index=series_index,
    )
    return path


@unittest.skipIf(lumix_offline is None, "tools not available")
class OfflineServiceTests(unittest.TestCase):
    """Verify experiment-oriented recovery and maintenance services.

    Recovery may use the camera only when transient acquisition provenance
    requires it. Validation, manifest rebuilding, and clean no-transient paths
    must remain camera-free.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)

    def test_no_transient_rebuilds_stale_reference_and_inventory_without_camera(self):
        reference = _write_pair(self.root / "reference", "REF.RW2")
        series = _write_pair(self.root / "series", "S1.RW2", series_index=0)
        with mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("offline")) as camera:
            manifest = lumix_offline.recover_experiment(self.root)
        camera.assert_not_called()
        self.assertEqual(manifest["reference"], f"reference/{reference.name}")
        self.assertEqual(manifest["inventory"], [{"path": f"series/{series.name}", "host_unix_ms": int(T0.timestamp() * 1000)}])
        self.assertEqual(reference.read_bytes(), b"offline raw")
        self.assertEqual(series.read_bytes(), b"offline raw")

    def test_recovery_preflights_series_before_reference_then_uses_one_camera(self):
        plan_series(self.root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=1)
        reference_pending = _write_pending(self.root / "reference")
        series_pending = _write_pending(self.root / "series", series_index=0)
        factory = mock.MagicMock()
        camera = mock.MagicMock()
        factory.return_value.__enter__.return_value = camera
        events = []
        selections = {
            "reference": ("pending", reference_pending),
            "series": ("pending", series_pending),
        }
        def inspect(directory):
            events.append(f"inspect-{directory.name}")
            return selections[directory.name]
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "inspect_recovery_directory", side_effect=inspect), mock.patch.object(lumix_offline, "series_slot_status", side_effect=lambda root: events.append("status") or []), mock.patch.object(lumix_offline, "recover_directory", side_effect=lambda *a, **k: events.append(k["output_dir"].name)), mock.patch.object(lumix_offline, "rebuild_manifest_index", side_effect=lambda root: events.append("rebuild") or read_manifest(root)):
            lumix_offline.recover_experiment(self.root, host="offline.host", download_attempts=4)
        self.assertTrue(reference_pending.exists()); self.assertTrue(series_pending.exists())
        self.assertEqual(events, ["inspect-reference", "inspect-series", "status", "inspect-reference", "reference", "inspect-series", "status", "series", "status", "rebuild"])
        factory.assert_called_once_with("offline.host")
        self.assertEqual(factory.return_value.__enter__.call_count, 1)

    def test_changed_series_selection_stops_before_dispatch_or_rebuild(self):
        plan_series(self.root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=1)
        pending = _write_pending(self.root / "series", series_index=0)
        pending_before = pending.read_bytes()
        initial = ("pending", pending)
        inspections = iter((None, initial, None))
        factory = mock.MagicMock()
        with mock.patch.object(lumix_offline, "inspect_recovery_directory", side_effect=lambda directory: next(inspections)), mock.patch.object(lumix_offline, "series_slot_status", return_value=[]) as status, mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "recover_directory") as recover, mock.patch.object(lumix_offline, "rebuild_manifest_index") as rebuild:
            with self.assertRaisesRegex(RuntimeError, "recovery state changed"):
                lumix_offline.recover_experiment(self.root)
        status.assert_called_once_with(self.root)
        recover.assert_not_called()
        rebuild.assert_not_called()
        self.assertEqual(pending.read_bytes(), pending_before)

    def test_changed_reference_selection_stops_before_dispatch_or_rebuild(self):
        pending = _write_pending(self.root / "reference")
        pending_before = pending.read_bytes()
        initial = ("pending", pending)
        inspections = iter((initial, None, None))
        factory = mock.MagicMock()
        with mock.patch.object(lumix_offline, "inspect_recovery_directory", side_effect=lambda directory: next(inspections)), mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "recover_directory") as recover, mock.patch.object(lumix_offline, "rebuild_manifest_index") as rebuild:
            with self.assertRaisesRegex(RuntimeError, "recovery state changed"):
                lumix_offline.recover_experiment(self.root)
        recover.assert_not_called()
        rebuild.assert_not_called()
        self.assertEqual(pending.read_bytes(), pending_before)

    def test_no_transient_state_change_stops_without_camera_or_rebuild(self):
        changed = ("pending", self.root / "reference" / "late.pending.json")
        inspections = iter((None, None, changed))
        with mock.patch.object(lumix_offline, "inspect_recovery_directory", side_effect=lambda directory: next(inspections)), mock.patch.object(lumix_offline, "LumixCamera") as camera, mock.patch.object(lumix_offline, "rebuild_manifest_index") as rebuild:
            with self.assertRaisesRegex(RuntimeError, "recovery state changed"):
                lumix_offline.recover_experiment(self.root)
        camera.assert_not_called()
        rebuild.assert_not_called()

    def test_ambiguity_and_invalid_series_ownership_stop_before_camera_or_reference(self):
        plan_series(self.root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=1)
        _write_pending(self.root / "reference")
        _write_pending(self.root / "series", series_index=99)
        factory = mock.MagicMock()
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "recover_directory") as reference:
            with self.assertRaises(Exception):
                lumix_offline.recover_experiment(self.root)
        factory.assert_not_called(); reference.assert_not_called()

        root = Path(self.tmp.name) / "ambiguous"
        create_experiment(root, acquisition=ACQUISITION)
        _write_pending(root / "reference")
        second = root / "reference" / "second.pending.json"
        second.write_bytes((root / "reference" / "pending.pending.json").read_bytes())
        before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
        with mock.patch.object(lumix_offline, "LumixCamera", factory):
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_experiment(root)
        self.assertEqual({path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}, before)
        factory.assert_not_called()

    def test_partial_series_failure_does_not_rebuild_or_rollback_reference(self):
        plan_series(self.root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=1)
        _write_pending(self.root / "reference")
        _write_pending(self.root / "series", series_index=0)
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = mock.MagicMock()
        recovered = self.root / "reference" / "recovered.RW2"
        def recover_reference(*args, **kwargs):
            recovered.write_bytes(b"truth")
            return "item", recovered, 5
        def recover(*args, **kwargs):
            if kwargs["output_dir"].name == "series":
                raise RuntimeError("series failed")
            return recover_reference(*args, **kwargs)
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "series_slot_status", return_value=[]), mock.patch.object(lumix_offline, "recover_directory", side_effect=recover), mock.patch.object(lumix_offline, "rebuild_manifest_index") as rebuild:
            with self.assertRaisesRegex(RuntimeError, "series failed"):
                lumix_offline.recover_experiment(self.root)
        self.assertTrue(recovered.exists())
        rebuild.assert_not_called()

    def test_reference_journal_and_local_pending_recover_without_acquisition(self):
        frame = mock.Mock(metadata=mock.Mock(visible_width=100, visible_height=80, focal_length_mm=18.0))
        journal = self.root / "reference" / CAPTURE_JOURNAL_FILENAME
        from lumix_g7.sidecar import write_capture_journal
        write_capture_journal(journal, host_timestamp=T0, baseline_item_ids=(), source_roi=None, requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=0.00025)
        resource = mock.Mock(uri="http://offline/REFJ.RW2", protocol_info="http-get:*:image/x-raw:;PANASONIC.COM_PN=CAM_RAW")
        camera = mock.MagicMock()
        camera.media_mode.return_value.__enter__.return_value = camera
        camera.get_media_list.return_value = [mock.Mock(item_id="new", resources=(resource,))]
        camera.download_media.side_effect = lambda uri, destination: (destination.write_bytes(b"raw"), mock.Mock(bytes_transferred=3))[1]
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = camera
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch("lumix_g7.recovery.load_raw_frame", return_value=frame):
            manifest = lumix_offline.recover_experiment(self.root)
        self.assertEqual(manifest["reference"], "reference/REFJ.RW2")
        self.assertFalse(journal.exists())
        self.assertTrue((self.root / "reference" / "REFJ.json").exists())
        camera.assert_not_called()

        root = Path(self.tmp.name) / "local-pending"
        create_experiment(root, acquisition=ACQUISITION)
        pending = _write_pending(root / "reference")
        (root / "reference" / "pending.RW2").write_bytes(b"raw")
        local_camera = mock.MagicMock()
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = local_camera
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch("lumix_g7.recovery.load_raw_frame", return_value=frame):
            manifest = lumix_offline.recover_experiment(root)
        self.assertEqual(manifest["reference"], "reference/pending.RW2")
        self.assertFalse(pending.exists())
        local_camera.media_mode.assert_not_called()

    def test_reference_context_rejects_registered_or_unrelated_artifacts_before_camera(self):
        registered = _write_pair(self.root / "reference", "REF1.RW2")
        manifest = read_manifest(self.root)
        manifest["reference"] = f"reference/{registered.name}"
        write_manifest(self.root, manifest)
        pending = _write_pending(self.root / "reference")
        before = {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with mock.patch.object(lumix_offline, "LumixCamera") as camera, mock.patch.object(lumix_offline, "recover_directory") as recover:
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_experiment(self.root)
        camera.assert_not_called(); recover.assert_not_called()
        self.assertEqual({path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
        self.assertTrue(pending.exists())

        root = Path(self.tmp.name) / "unrelated"
        create_experiment(root, acquisition=ACQUISITION)
        _write_pair(root / "reference", "REF1.RW2")
        _write_pending(root / "reference")
        with mock.patch.object(lumix_offline, "LumixCamera") as camera:
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_experiment(root)
        camera.assert_not_called()

        journal_root = Path(self.tmp.name) / "journal-unrelated"
        create_experiment(journal_root, acquisition=ACQUISITION)
        _write_pair(journal_root / "reference", "REF1.RW2")
        from lumix_g7.sidecar import write_capture_journal
        write_capture_journal(journal_root / "reference" / CAPTURE_JOURNAL_FILENAME, host_timestamp=T0, baseline_item_ids=(), source_roi=None, requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=0.00025)
        with mock.patch.object(lumix_offline, "LumixCamera") as camera:
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_experiment(journal_root)
        camera.assert_not_called()

    def test_matching_pending_raw_final_and_unsafe_series_preflight(self):
        pending = _write_pending(self.root / "reference")
        _write_pair(self.root / "reference", "pending.RW2")
        frame = mock.Mock(metadata=mock.Mock(visible_width=100, visible_height=80, focal_length_mm=18.0))
        factory = mock.MagicMock()
        camera = mock.MagicMock()
        factory.return_value.__enter__.return_value = camera
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch("lumix_g7.recovery.load_raw_frame", return_value=frame):
            manifest = lumix_offline.recover_experiment(self.root)
        self.assertFalse(pending.exists())
        self.assertEqual(manifest["reference"], "reference/pending.RW2")
        camera.media_mode.assert_not_called()

        root = Path(self.tmp.name) / "cross-directory"
        create_experiment(root, acquisition=ACQUISITION)
        plan_series(root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=1)
        _write_pending(root / "reference")
        external = Path(self.tmp.name) / "external.pending.json"
        external.write_bytes(b"external")
        link = root / "series" / "unsafe.pending.json"
        try:
            link.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        reference_before = (root / "reference" / "pending.pending.json").read_bytes()
        with mock.patch.object(lumix_offline, "LumixCamera") as factory, mock.patch.object(lumix_offline, "recover_directory") as recover:
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_experiment(root)
        factory.assert_not_called(); recover.assert_not_called()
        self.assertEqual((root / "reference" / "pending.pending.json").read_bytes(), reference_before)

    def test_matching_reference_artifact_symlinks_and_non_files_stop_before_camera(self):
        external = Path(self.tmp.name) / "external.bin"
        external.write_bytes(b"external truth")
        cases = (("raw-link", "pending.RW2", "symlink"), ("final-link", "pending.json", "symlink"), ("raw-dangling", "pending.RW2", "dangling"), ("raw-directory", "pending.RW2", "directory"))
        for label, name, kind in cases:
            root = Path(self.tmp.name) / label
            create_experiment(root, acquisition=ACQUISITION)
            pending = _write_pending(root / "reference")
            artifact = root / "reference" / name
            if name.endswith(".json"):
                (root / "reference" / "pending.RW2").write_bytes(b"raw")
            if kind == "symlink":
                try:
                    artifact.symlink_to(external)
                except (OSError, NotImplementedError):
                    self.skipTest("symlink not supported")
            elif kind == "dangling":
                try:
                    artifact.symlink_to(Path(self.tmp.name) / "missing.RW2")
                except (OSError, NotImplementedError):
                    self.skipTest("symlink not supported")
            else:
                artifact.mkdir()
            manifest_before = (root / "manifest.json").read_bytes()
            pending_before = pending.read_bytes()
            with mock.patch.object(lumix_offline, "LumixCamera") as camera, mock.patch.object(lumix_offline, "recover_directory") as recover:
                with self.assertRaises(RuntimeError):
                    lumix_offline.recover_experiment(root)
            camera.assert_not_called(); recover.assert_not_called()
            self.assertEqual((root / "manifest.json").read_bytes(), manifest_before)
            self.assertEqual(pending.read_bytes(), pending_before)
            if kind == "symlink":
                self.assertEqual(external.read_bytes(), b"external truth")

    def test_validate_and_rebuild_services_are_camera_free(self):
        with mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("offline")), mock.patch("builtins.print") as output:
            self.assertEqual(lumix_offline.main(["validate", str(self.root)]), 0)
            self.assertEqual(lumix_offline.main(["rebuild-manifest", str(self.root)]), 0)
        self.assertTrue(output.call_args_list[0].args[0].startswith("VALID experiment_id="))
        self.assertTrue(output.call_args_list[1].args[0].startswith("REBUILT experiment_id="))
        self.assertEqual(lumix_offline.validate_service(self.root), validate_experiment(self.root))
        pending = _write_pending(self.root / "reference")
        before = pending.read_bytes()
        with self.assertRaises(Exception):
            lumix_offline.validate_service(self.root)
        self.assertEqual(pending.read_bytes(), before)

    def test_validate_and_rebuild_reject_symlinked_experiment_layout(self):
        external = Path(self.tmp.name) / "external"
        external.mkdir()
        root_link = Path(self.tmp.name) / "experiment-link"
        try:
            root_link.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        manifest_before = (self.root / "manifest.json").read_bytes()
        with mock.patch.object(lumix_offline, "LumixCamera") as camera:
            for service in (lumix_offline.validate_service, lumix_offline.rebuild_manifest_service):
                with self.assertRaises(RuntimeError):
                    service(root_link)
        camera.assert_not_called()
        self.assertEqual((self.root / "manifest.json").read_bytes(), manifest_before)

        manifest_link_root = Path(self.tmp.name) / "manifest-link"
        create_experiment(manifest_link_root, acquisition=ACQUISITION)
        manifest_external = Path(self.tmp.name) / "external-manifest.json"
        manifest_external.write_bytes(
            (manifest_link_root / "manifest.json").read_bytes()
        )
        manifest_external_before = manifest_external.read_bytes()
        (manifest_link_root / "manifest.json").unlink()
        (manifest_link_root / "manifest.json").symlink_to(manifest_external)
        with mock.patch.object(lumix_offline, "LumixCamera") as camera:
            for service in (lumix_offline.validate_service, lumix_offline.rebuild_manifest_service):
                with self.assertRaises(RuntimeError):
                    service(manifest_link_root)
        camera.assert_not_called()
        self.assertTrue((manifest_link_root / "manifest.json").is_symlink())
        self.assertEqual(manifest_external.read_bytes(), manifest_external_before)

        shutil.rmtree(self.root / "series")
        (external / "marker.txt").write_bytes(b"external truth")
        (self.root / "series").symlink_to(external, target_is_directory=True)
        with mock.patch.object(lumix_offline, "LumixCamera") as camera:
            for service in (lumix_offline.validate_service, lumix_offline.rebuild_manifest_service):
                with self.assertRaises(RuntimeError):
                    service(self.root)
        camera.assert_not_called()
        self.assertEqual((external / "marker.txt").read_bytes(), b"external truth")

    def test_missing_manifest_and_invalid_attempts_fail_before_camera(self):
        missing = Path(self.tmp.name) / "missing"
        factory = mock.MagicMock()
        with mock.patch.object(lumix_offline, "LumixCamera", factory):
            for attempts in (0, True):
                with self.assertRaises(ValueError):
                    lumix_offline.recover_experiment(self.root, download_attempts=attempts)
            with self.assertRaises(Exception):
                lumix_offline.recover_experiment(missing)
        factory.assert_not_called()

    def test_clean_unplanned_and_planned_experiments_validate(self):
        self.assertEqual(lumix_offline.validate_service(self.root)["series_plan"]["planned_start"], None)
        with mock.patch("lumix_g7.experiment._now", return_value=T0):
            plan_series(self.root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=0)
        self.assertEqual(lumix_offline.validate_service(self.root)["series_plan"]["requested_count"], 2)

    def test_cli_dispatch_errors_and_source_contract(self):
        with mock.patch.object(lumix_offline, "recover_experiment", return_value=read_manifest(self.root)) as recover, mock.patch("builtins.print"):
            self.assertEqual(lumix_offline.main(["recover", str(self.root)]), 0)
        recover.assert_called_once_with(self.root, host="192.168.54.1")
        analyzed = {"experiment_id": "id", "series_frames": 0, "output_path": self.root / "analysis.csv"}
        with mock.patch.object(lumix_offline, "analyze_experiment", return_value=analyzed) as analyze, mock.patch("builtins.print") as output:
            self.assertEqual(lumix_offline.main(["analyze", str(self.root)]), 0)
        analyze.assert_called_once_with(self.root)
        self.assertTrue(output.call_args.args[0].startswith("ANALYZED experiment_id=id series_frames=0"))
        for argv in (("recover", str(self.root), "--download-attempts", "3"), ("validate", str(self.root), "--host", "x"), ("rebuild-manifest", str(self.root), "--host", "x"), ("analyze", str(self.root), "--host", "x"), ("analyze", str(self.root), "--download-attempts", "3"), ("unknown", str(self.root)), ("rebuild-csv", str(self.root))):
            with self.assertRaises(SystemExit):
                lumix_offline.main(list(argv))
        source = (TOOLS_DIR / "lumix_offline.py").read_text(encoding="utf-8")
        self.assertLess(source.index("def main("), source.index('if __name__ == "__main__":'))
        self.assertEqual(sum(line.strip() == 'if __name__ == "__main__":' for line in source.splitlines()), 1)
        for forbidden in ('add_parser("reference")', 'add_parser("resume")', 'add_parser("status")'):
            self.assertNotIn(forbidden, source)
        test_source = Path(__file__).read_text(encoding="utf-8")
        self.assertLess(test_source.index("class OfflineServiceTests"), test_source.index('if __name__ == "__main__":'))
        self.assertEqual(sum(line.strip() == 'if __name__ == "__main__":' for line in test_source.splitlines()), 1)

@unittest.skipIf(lumix_offline is None, "tools not available")
class StandaloneRecoveryTests(unittest.TestCase):
    """Verify recovery for directories that are not managed experiments.

    Standalone recovery handles pending or journal provenance directly but must
    not bypass the stricter experiment-level workflow for ``reference`` or
    ``series`` directories belonging to an experiment.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.standalone = Path(self.tmp.name) / "raws"
        self.standalone.mkdir()
        self.experiment_root = Path(self.tmp.name) / "experiment"
        create_experiment(self.experiment_root, acquisition=ACQUISITION)

    def _write_standalone_pending(self, directory=None):
        directory = directory or self.standalone
        return _write_pending(directory)

    def test_standalone_pending_recovery_dispatch(self):
        pending = self._write_standalone_pending()
        expected = ("pending", pending)
        factory = mock.MagicMock()
        camera = mock.MagicMock()
        factory.return_value.__enter__.return_value = camera
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "inspect_recovery_directory", return_value=expected) as inspect, mock.patch.object(lumix_offline, "recover_directory", return_value=("item-1", self.standalone / "pending.RW2", 123)) as recover, mock.patch.object(lumix_offline, "rebuild_manifest_index") as rebuild:
            item_id, raw_path, size = lumix_offline.recover_standalone_directory(self.standalone)
        self.assertEqual(item_id, "item-1")
        self.assertEqual(size, 123)
        factory.assert_called_once_with("192.168.54.1")
        # Recovery state is inspected before camera use and checked again before
        # dispatch so stale selections cannot be acted upon.
        self.assertGreaterEqual(inspect.call_count, 1)
        recover.assert_called_once()
        self.assertEqual(recover.call_args.kwargs["output_dir"], self.standalone)
        self.assertEqual(recover.call_args.kwargs["selection"], expected)
        rebuild.assert_not_called()

    def test_standalone_journal_recovery_dispatch(self):
        journal = self.standalone / CAPTURE_JOURNAL_FILENAME
        from lumix_g7.sidecar import write_capture_journal
        write_capture_journal(journal, host_timestamp=T0, baseline_item_ids=(), source_roi=None, requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=0.00025)
        expected = ("journal", None)
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "inspect_recovery_directory", return_value=expected), mock.patch.object(lumix_offline, "recover_directory", return_value=("item-2", self.standalone / "JOUR.RW2", 10)) as recover:
            result = lumix_offline.recover_standalone_directory(self.standalone)
        self.assertEqual(result[0], "item-2")
        recover.assert_called_once()
        self.assertEqual(recover.call_args.kwargs["selection"], expected)

    def test_standalone_reconcile_dispatch(self):
        journal = self.standalone / CAPTURE_JOURNAL_FILENAME
        from lumix_g7.sidecar import write_capture_journal
        write_capture_journal(journal, host_timestamp=T0, baseline_item_ids=(), source_roi=None, requested_iso=320, requested_aperture=8.0, requested_shutter_seconds=0.00025)
        pending = _write_pending(self.standalone)
        expected = ("reconcile", pending)
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "inspect_recovery_directory", return_value=expected), mock.patch.object(lumix_offline, "recover_directory", return_value=("item-3", self.standalone / "REC.RW2", 5)) as recover:
            result = lumix_offline.recover_standalone_directory(self.standalone)
        self.assertEqual(result[0], "item-3")
        recover.assert_called_once()

    def test_standalone_no_transient_fails_before_camera(self):
        with mock.patch.object(lumix_offline, "inspect_recovery_directory", return_value=None), mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("camera must not open")) as camera:
            with self.assertRaisesRegex(RuntimeError, "no .*pending.*journal"):
                lumix_offline.recover_standalone_directory(self.standalone)
        camera.assert_not_called()

    def test_standalone_ambiguous_fails_before_camera(self):
        with mock.patch.object(lumix_offline, "inspect_recovery_directory", side_effect=RuntimeError("ambiguous")), mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("camera must not open")) as camera:
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_standalone_directory(self.standalone)
        camera.assert_not_called()

    def test_standalone_stale_selection_fails_before_mutation(self):
        pending = self._write_standalone_pending()
        first = ("pending", pending)
        second = None
        calls = iter([first, second])
        with mock.patch.object(lumix_offline, "inspect_recovery_directory", side_effect=lambda d: next(calls)), mock.patch.object(lumix_offline, "LumixCamera") as factory, mock.patch.object(lumix_offline, "recover_directory", side_effect=AssertionError("must not recover")):
            factory.return_value.__enter__.return_value = mock.MagicMock()
            with self.assertRaisesRegex(RuntimeError, "recovery state changed"):
                lumix_offline.recover_standalone_directory(self.standalone)

    def test_standalone_symlinked_directory_fails_before_camera(self):
        external = Path(self.tmp.name) / "external"
        external.mkdir()
        link = Path(self.tmp.name) / "link"
        try:
            link.symlink_to(external, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        with mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("camera must not open")) as camera:
            with self.assertRaises(RuntimeError):
                lumix_offline.recover_standalone_directory(link)
        camera.assert_not_called()

    def test_experiment_artifact_bypass_reference_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "experiment artifact"):
            lumix_offline.recover_standalone_directory(self.experiment_root / "reference")
        with self.assertRaisesRegex(RuntimeError, "experiment artifact"):
            lumix_offline.main(["recover", str(self.experiment_root / "reference")])

    def test_experiment_artifact_bypass_series_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "experiment artifact"):
            lumix_offline.recover_standalone_directory(self.experiment_root / "series")
        with self.assertRaisesRegex(RuntimeError, "experiment artifact"):
            lumix_offline.main(["recover", str(self.experiment_root / "series")])

    def test_experiment_root_uses_experiment_path(self):
        # Experiment roots must use the experiment-aware recovery path rather
        # than being treated as arbitrary standalone directories.
        with mock.patch.object(lumix_offline, "recover_experiment", return_value=read_manifest(self.experiment_root)) as exp, mock.patch.object(lumix_offline, "recover_standalone_directory", side_effect=AssertionError("should not be standalone")) as stand, mock.patch("builtins.print"):
            lumix_offline.main(["recover", str(self.experiment_root)])
        exp.assert_called_once()
        stand.assert_not_called()

    def test_standalone_no_manifest_rebuild(self):
        pending = self._write_standalone_pending()
        expected = ("pending", pending)
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "inspect_recovery_directory", return_value=expected), mock.patch.object(lumix_offline, "recover_directory", return_value=("item-1", self.standalone / "X.RW2", 1)), mock.patch.object(lumix_offline, "rebuild_manifest_index", side_effect=AssertionError("no rebuild for standalone")):
            lumix_offline.recover_standalone_directory(self.standalone)

    def test_cli_standalone_output_identifies_item(self):
        pending = self._write_standalone_pending()
        expected = ("pending", pending)
        factory = mock.MagicMock()
        factory.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch.object(lumix_offline, "LumixCamera", factory), mock.patch.object(lumix_offline, "inspect_recovery_directory", return_value=expected), mock.patch.object(lumix_offline, "recover_directory", return_value=("my-id", self.standalone / "MY.RW2", 999)), mock.patch("builtins.print") as output:
            self.assertEqual(lumix_offline.main(["recover", str(self.standalone)]), 0)
        printed = output.call_args.args[0]
        self.assertIn("my-id", printed)
        self.assertIn("MY.RW2", printed)
        self.assertIn("999", printed)

@dataclass(frozen=True)
class _AnalysisRecord:
    """Minimal analysis-record stand-in used to test CSV composition."""
    raw_path: str
    roi_metrics: tuple = ()


@unittest.skipIf(lumix_offline is None, "tools not available")
class OfflineAnalysisTests(unittest.TestCase):
    """Verify read-only experiment analysis and atomic ``analysis.csv`` output.

    Only completed series slots are analyzed. Slot order and timing come from
    the frozen experiment plan, while RAW provenance supplies the ROI and
    acquisition metadata used by the analysis layer.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "experiment"
        create_experiment(self.root, acquisition=ACQUISITION)

    def _row(self, record):
        row = [""] * len(lumix_offline.ANALYSIS_CSV_COLUMNS)
        row[0] = Path(record.raw_path).name
        row[1] = record.raw_path
        return row

    def _slots(self, *entries):
        return [
            {"series_index": index, "planned_time": T0 + timedelta(minutes=index), "status": "COMPLETE", "raw_path": f"series/{name}"}
            for index, name in entries
        ]

    def _planned_manifest(self):
        manifest = dict(read_manifest(self.root))
        manifest["series_plan"] = {
            "planned_start": T0.isoformat(),
            "interval_seconds": 60.0,
            "requested_count": 3,
        }
        return manifest

    def test_unplanned_writes_header_only_without_camera_or_source_mutation(self):
        manifest_before = (self.root / "manifest.json").read_bytes()
        with mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("offline")):
            result = lumix_offline.analyze_experiment(self.root)
        self.assertEqual(result["series_frames"], 0)
        with (self.root / "analysis.csv").open(newline="", encoding="utf-8") as handle:
            self.assertEqual(list(csv.reader(handle)), [list(lumix_offline.EXPERIMENT_ANALYSIS_CSV_COLUMNS)])
        self.assertEqual((self.root / "manifest.json").read_bytes(), manifest_before)
        self.assertFalse(list((self.root / "series").iterdir()))

    def test_completed_slots_use_sidecar_provenance_portable_path_and_index_order(self):
        raw_two = _write_pair(self.root / "series", "A-name.RW2", series_index=2)
        raw_zero = _write_pair(self.root / "series", "Z-name.RW2", series_index=0)
        manifest = self._planned_manifest()
        slots = self._slots((2, raw_two.name), (0, raw_zero.name))
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", side_effect=lambda path, roi, timestamp, **kwargs: _AnalysisRecord(str(path))) as analyze, mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=1.23456):
            result = lumix_offline.analyze_experiment(self.root)
        self.assertEqual(result["series_frames"], 2)
        with (self.root / "analysis.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual([row[0] for row in rows[1:]], ["0", "2"])
        self.assertEqual([row[1] for row in rows[1:]], [(T0).isoformat(), (T0 + timedelta(minutes=2)).isoformat()])
        self.assertEqual([row[2] for row in rows[1:]], ["1.2346", "1.2346"])
        self.assertEqual([row[4] for row in rows[1:]], [f"series/{raw_zero.name}", f"series/{raw_two.name}"])
        self.assertEqual(analyze.call_args_list[0].args[1], ROI)
        self.assertEqual(analyze.call_args_list[0].args[2], T0)
        self.assertEqual(analyze.call_args_list[0].kwargs, {"requested_iso": 320, "requested_shutter_seconds": 0.00025, "requested_aperture": 8.0})

    def test_gaps_reference_and_temporal_snr_are_excluded(self):
        _write_pair(self.root / "reference", "REF.RW2")
        raw_zero = _write_pair(self.root / "series", "zero.RW2", series_index=0)
        raw_two = _write_pair(self.root / "series", "two.RW2", series_index=2)
        manifest = self._planned_manifest()
        slots = self._slots((0, raw_zero.name), (2, raw_two.name)) + [{"series_index": 1, "planned_time": T0 + timedelta(minutes=1), "status": "MISSED", "raw_path": None}]
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", side_effect=lambda path, *args, **kwargs: _AnalysisRecord(str(path))) as analyze, mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.0):
            lumix_offline.analyze_experiment(self.root)
        self.assertEqual([call.args[0].name for call in analyze.call_args_list], [raw_zero.name, raw_two.name])
        with (self.root / "analysis.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual([row[0] for row in rows[1:]], ["0", "2"])
        self.assertNotIn("status", rows[0])

    def test_validation_first_atomic_failure_and_output_safety(self):
        output = self.root / "analysis.csv"
        output.write_bytes(b"old analysis")
        sentinel = RuntimeError("invalid experiment")
        with mock.patch.object(lumix_offline, "validate_experiment", side_effect=sentinel), mock.patch.object(lumix_offline, "series_slot_status") as status, mock.patch.object(lumix_offline, "analyze_raw_record") as analyze:
            with self.assertRaisesRegex(RuntimeError, "invalid experiment"):
                lumix_offline.analyze_experiment(self.root)
        status.assert_not_called(); analyze.assert_not_called()
        self.assertEqual(output.read_bytes(), b"old analysis")

        external = Path(self.tmp.name) / "external.csv"
        external.write_bytes(b"external")
        output.unlink()
        try:
            output.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        with self.assertRaises(RuntimeError):
            lumix_offline.analyze_experiment(self.root)
        self.assertEqual(external.read_bytes(), b"external")
        output.unlink()
        output.mkdir()
        with self.assertRaises(RuntimeError):
            lumix_offline.analyze_experiment(self.root)

    def test_atomic_regeneration_preserves_existing_output_on_raw_failure(self):
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        second = _write_pair(self.root / "series", "second.RW2", series_index=1)
        output = self.root / "analysis.csv"
        output.write_bytes(b"sentinel")
        manifest = self._planned_manifest()
        slots = self._slots((0, first.name), (1, second.name))
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", side_effect=[_AnalysisRecord(str(first)), RuntimeError("raw failed")]), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.0):
            with self.assertRaisesRegex(RuntimeError, "raw failed"):
                lumix_offline.analyze_experiment(self.root)
        self.assertEqual(output.read_bytes(), b"sentinel")
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))

    def test_successful_replacement_rewrites_existing_csv_atomically(self):
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        second = _write_pair(self.root / "series", "second.RW2", series_index=1)
        output = self.root / "analysis.csv"
        output.write_bytes(b"old analysis")
        manifest = self._planned_manifest()
        slots = self._slots((0, first.name), (1, second.name))
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", side_effect=lambda path, *args, **kwargs: _AnalysisRecord(str(path))), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.0):
            result = lumix_offline.analyze_experiment(self.root)
        self.assertEqual(result["series_frames"], 2)
        with output.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[0], list(lumix_offline.EXPERIMENT_ANALYSIS_CSV_COLUMNS))
        self.assertEqual(len(rows), 3)
        self.assertEqual([row[0] for row in rows[1:]], ["0", "1"])
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))
        self.assertNotEqual(output.read_bytes(), b"old analysis")

    def test_raw_ev_failure_preserves_existing_output(self):
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        output = self.root / "analysis.csv"
        output.write_bytes(b"sentinel")
        manifest = self._planned_manifest()
        slots = self._slots((0, first.name))
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", return_value=_AnalysisRecord(str(first))), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", side_effect=RuntimeError("ev failed")):
            with self.assertRaisesRegex(RuntimeError, "ev failed"):
                lumix_offline.analyze_experiment(self.root)
        self.assertEqual(output.read_bytes(), b"sentinel")
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))

    def test_replace_failure_preserves_existing_output_and_cleans_temp(self):
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        output = self.root / "analysis.csv"
        output.write_bytes(b"sentinel")
        manifest = self._planned_manifest()
        slots = self._slots((0, first.name))
        original_replace = Path.replace

        def failing_replace(self, target):
            if self.name.startswith(".analysis-"):
                raise RuntimeError("replace failed")
            return original_replace(self, target)

        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", return_value=_AnalysisRecord(str(first))), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.0), mock.patch.object(Path, "replace", failing_replace):
            with self.assertRaisesRegex(RuntimeError, "replace failed"):
                lumix_offline.analyze_experiment(self.root)
        self.assertEqual(output.read_bytes(), b"sentinel")
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))

    def test_planned_analysis_is_camera_free(self):
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        manifest = self._planned_manifest()
        slots = self._slots((0, first.name))
        with mock.patch.object(lumix_offline, "LumixCamera", side_effect=AssertionError("camera must not be constructed")), mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", return_value=_AnalysisRecord(str(first))), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.0):
            result = lumix_offline.analyze_experiment(self.root)
        self.assertEqual(result["series_frames"], 1)

    def test_experiment_analysis_csv_schema_is_60_columns(self):
        from lumix_g7.measurement import ANALYSIS_CSV_COLUMNS

        self.assertEqual(len(lumix_offline.EXPERIMENT_ANALYSIS_CSV_COLUMNS), 60)
        self.assertEqual(lumix_offline.EXPERIMENT_ANALYSIS_CSV_COLUMNS[:3], ("series_index", "planned_time", "RAW_EV"))
        self.assertEqual(lumix_offline.EXPERIMENT_ANALYSIS_CSV_COLUMNS[3:], ANALYSIS_CSV_COLUMNS)
        # Every emitted data row must remain structurally aligned with the
        # public CSV schema.
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        manifest = self._planned_manifest()
        slots = self._slots((0, first.name))
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", return_value=_AnalysisRecord(str(first))), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=1.0):
            lumix_offline.analyze_experiment(self.root)
        with (self.root / "analysis.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(len(rows[0]), 60)
        self.assertEqual(len(rows[1]), 60)

    def test_fractional_interval_planned_time_is_chronologically_correct(self):
        first = _write_pair(self.root / "series", "first.RW2", series_index=0)
        second = _write_pair(self.root / "series", "second.RW2", series_index=2)
        manifest = dict(read_manifest(self.root))
        manifest["series_plan"] = {
            "planned_start": T0.isoformat(),
            "interval_seconds": 60.5,
            "requested_count": 3,
        }
        expected = [
            T0,
            T0 + timedelta(seconds=60.5 * 2),
        ]
        slots = [
            {"series_index": 0, "planned_time": expected[0], "status": "COMPLETE", "raw_path": f"series/{first.name}"},
            {"series_index": 2, "planned_time": expected[1], "status": "COMPLETE", "raw_path": f"series/{second.name}"},
        ]
        with mock.patch.object(lumix_offline, "validate_experiment", return_value=manifest), mock.patch.object(lumix_offline, "series_slot_status", return_value=slots), mock.patch.object(lumix_offline, "analyze_raw_record", side_effect=lambda path, *args, **kwargs: _AnalysisRecord(str(path))), mock.patch.object(lumix_offline, "analysis_record_to_row", side_effect=self._row), mock.patch.object(lumix_offline, "raw_exposure_offset_ev", return_value=0.0):
            lumix_offline.analyze_experiment(self.root)
        with (self.root / "analysis.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[1][0], "0")
        self.assertEqual(rows[2][0], "2")
        self.assertEqual(rows[1][1], expected[0].isoformat())
        self.assertEqual(rows[2][1], expected[1].isoformat())
        self.assertLess(datetime.fromisoformat(rows[1][1]), datetime.fromisoformat(rows[2][1]))

    @unittest.skipUnless(RAW_SAMPLE.is_file(), "sample RAW not available")
    def test_real_raw_composition_when_analysis_backend_is_available(self):
        try:
            from lumix_g7.analysis.raw import load_raw_frame
            frame = load_raw_frame(RAW_SAMPLE)
        except ImportError:
            self.skipTest("analysis backend not available")
        metadata = frame.metadata
        if None in (metadata.iso_speed, metadata.shutter_speed, metadata.aperture):
            self.skipTest("sample RAW acquisition metadata incomplete")
        root = Path(self.tmp.name) / "real"
        acquisition = {"iso": int(metadata.iso_speed), "aperture": float(metadata.aperture), "shutter_seconds": float(metadata.shutter_speed)}
        setup = {"focal_length_mm": metadata.focal_length_mm, "white_balance_kelvin": None, "roi": None}
        create_experiment(root, acquisition=acquisition, setup=setup)
        with mock.patch("lumix_g7.experiment._now", return_value=T0):
            plan_series(root, acquisition_minutes=1, step_minutes=1, start_delay_minutes=0)
        raw = root / "series" / RAW_SAMPLE.name
        shutil.copy2(RAW_SAMPLE, raw)
        roi = AnalysisRoi(0, 0, metadata.visible_width, metadata.visible_height, image_width=metadata.visible_width, image_height=metadata.visible_height)
        write_raw_sidecar(raw.with_suffix(".json"), raw_filename=raw.name, host_timestamp=T0, roi=roi, focal_length_mm=metadata.focal_length_mm, requested_iso=acquisition["iso"], requested_aperture=acquisition["aperture"], requested_shutter_seconds=acquisition["shutter_seconds"], series_index=0)
        register_frame(root, raw)
        result = lumix_offline.analyze_experiment(root)
        with (root / "analysis.csv").open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(result["series_frames"], 1)
        self.assertEqual(rows[1][0], "0")
        self.assertEqual(rows[1][4], f"series/{raw.name}")
        self.assertTrue(float(rows[1][2]) == float(rows[1][2]))
        self.assertTrue(float(rows[1][-1]) == float(rows[1][-1]))


if __name__ == "__main__":
    unittest.main()
