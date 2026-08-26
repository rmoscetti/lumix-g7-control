"""
Lumix G7 Vision — Recovery tests

Exercises RAW recovery and transient-provenance reconciliation entirely offline.
The suite covers pending downloads, uncertain captures, journal promotion,
journal/pending overlap, final-sidecar reconciliation, measurement-group
provenance, series-slot identity, and recovery-directory dispatch.

Recovery is intentionally conservative: it binds only to persisted provenance,
never infers ownership from filenames or neighboring files, never repeats a
physical capture, and leaves ambiguous or unverifiable states untouched. Local
RAW data and final sidecars are reused only after strict consistency checks.

Author: Roberto Moscetti
Version: 0.2.1
"""

import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
if TOOLS_DIR.is_dir():
    sys.path.insert(0, str(TOOLS_DIR))

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
RAW_294 = FIXTURES_DIR / "g7_sample_18mm_iso320_1s_f8.RW2"

try:
    import rawpy  # noqa: F401 - analysis extra

    import lumix_g7.recovery as recovery_module
    from lumix_g7.acquisition import (
        PendingDownloadError,
        capture_and_stage_download,
        download_pending_with_retries,
        finalize_download_with_sidecar,
    )
    from lumix_g7.analysis.raw import load_raw_frame
    from lumix_g7.recovery import (
        inspect_recovery_directory,
        recover_directory,
        recover_capture_journal,
        recover_pending,
        reconcile_journal_and_pending,
    )
except ImportError:
    rawpy = None
    recovery_module = None
    PendingDownloadError = None
    capture_and_stage_download = None
    download_pending_with_retries = None
    finalize_download_with_sidecar = None
    load_raw_frame = None
    recover_capture_journal = None
    recover_pending = None
    reconcile_journal_and_pending = None
    inspect_recovery_directory = None
    recover_directory = None

from lumix_g7.errors import LumixCaptureUncertainError, LumixConnectionError
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    SidecarError,
    read_capture_journal,
    read_pending_provenance,
    read_raw_sidecar,
    write_capture_journal,
    write_pending_provenance,
    write_raw_sidecar,
)

CAM_RAW = "PANASONIC.COM_PN=CAM_RAW"
HOST_STAMP = datetime(2026, 8, 16, 14, 0, 0, tzinfo=timezone.utc)
HOST_STAMP_OTHER = datetime(2026, 8, 16, 14, 0, 2, tzinfo=timezone.utc)
HOST_STAMP_LATER = datetime(2026, 8, 16, 14, 0, 4, tzinfo=timezone.utc)
GROUP_A = dict(measurement_id="measurement-1", snr_esample=3)
GROUP_B = dict(measurement_id="measurement-2", snr_esample=3)
REQUESTED = dict(
    requested_iso=400,
    requested_aperture=8.0,
    requested_shutter_seconds=1 / 20,
)
JPEG_ROI = AnalysisRoi(1148, 862, 3444, 2586, image_width=4592, image_height=3448)
FULL_RAW_ROI = AnalysisRoi(0, 0, 4608, 3464, image_width=4608, image_height=3464)


class _Stub:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Resource:
    def __init__(self, name):
        self.uri = f"http://192.168.54.1:50001/{name}"
        self.protocol_info = f"http-get:*:image/x-raw:;{CAM_RAW}"


class _JpegResource:
    def __init__(self, name):
        self.uri = f"http://192.168.54.1:50001/{name}"
        self.protocol_info = "http-get:*:image/jpeg:;PANASONIC.COM_PN=CAM_RAW_JPG"


def _item(item_id: str) -> _Stub:
    return _Stub(
        item_id=item_id,
        resources=(
            _Resource(f"DO{item_id}.RW2"),
            _JpegResource(f"DO{item_id}.JPG"),
        ),
    )


def _renamed_item(item_id: str) -> _Stub:
    """item_id matches the pending but the CAM_RAW URI name does not."""
    return _Stub(item_id=item_id, resources=(_Resource("DIFFERENT.RW2"),))


class FakeCamera:
    """Minimal camera surface for recovery paths that must never recapture.

    The stub deliberately exposes no ``capture()`` method. Recovery may inspect
    camera media and retry transfer, but a new physical exposure is never part
    of a valid recovery action.
    """

    def __init__(self, items, fail_download=False):
        self.items = list(items)
        self.fail_download = fail_download
        self.download_calls = 0

    @contextmanager
    def media_mode(self):
        yield self

    def get_media_list(self):
        return list(self.items)

    def download_media(self, uri, destination):
        self.download_calls += 1
        if self.fail_download:
            raise LumixConnectionError(
                operation="download_media", message="Read timed out."
            )
        shutil.copy2(RAW_294, destination)
        return _Stub(bytes_transferred=destination.stat().st_size)


class _CaptureCamera(FakeCamera):
    """Capture-capable fixture used only to create authentic transient provenance."""

    def __init__(self):
        super().__init__([_item("1000298")])
        self.capture_calls = 0
        self.capture_error = None

    def capture(self):
        self.capture_calls += 1
        self.items.append(_item("1000309"))
        if self.capture_error is not None:
            raise self.capture_error
        return _Stub(result="ok", duration_seconds=0.01)

    def discover_new_media(self, baseline, **kwargs):
        baseline_ids = {item.item_id for item in baseline}
        return [item for item in self.items if item.item_id not in baseline_ids]


def _write_pending(
    output_dir,
    *,
    item_id="1000309",
    raw_filename="DO1000309.RW2",
    host_timestamp=HOST_STAMP,
    source_roi=None,
    measurement_id=None,
    snr_esample=None,
    series_index=None,
    requested_iso=REQUESTED["requested_iso"],
    requested_aperture=REQUESTED["requested_aperture"],
    requested_shutter_seconds=REQUESTED["requested_shutter_seconds"],
):
    path = output_dir / f"{Path(raw_filename).stem}.pending.json"
    write_pending_provenance(
        path,
        item_id=item_id,
        raw_filename=raw_filename,
        host_timestamp=host_timestamp,
        source_roi=source_roi,
        measurement_id=measurement_id,
        snr_esample=snr_esample,
        series_index=series_index,
        requested_iso=requested_iso,
        requested_aperture=requested_aperture,
        requested_shutter_seconds=requested_shutter_seconds,
    )
    return path


def _write_journal(
    output_dir,
    *,
    baseline_item_ids=(),
    host_timestamp=HOST_STAMP,
    source_roi=None,
    measurement_id=None,
    snr_esample=None,
    series_index=None,
    requested_iso=REQUESTED["requested_iso"],
    requested_aperture=REQUESTED["requested_aperture"],
    requested_shutter_seconds=REQUESTED["requested_shutter_seconds"],
):
    path = output_dir / CAPTURE_JOURNAL_FILENAME
    write_capture_journal(
        path,
        host_timestamp=host_timestamp,
        baseline_item_ids=baseline_item_ids,
        source_roi=source_roi,
        measurement_id=measurement_id,
        snr_esample=snr_esample,
        series_index=series_index,
        requested_iso=requested_iso,
        requested_aperture=requested_aperture,
        requested_shutter_seconds=requested_shutter_seconds,
    )
    return path


def _write_final(
    output_dir,
    *,
    raw_filename="DO1000309.RW2",
    host_timestamp=HOST_STAMP,
    roi=FULL_RAW_ROI,
    focal_length_mm=18.0,
    measurement_id=None,
    snr_esample=None,
    series_index=None,
    requested_iso=REQUESTED["requested_iso"],
    requested_aperture=REQUESTED["requested_aperture"],
    requested_shutter_seconds=REQUESTED["requested_shutter_seconds"],
):
    path = output_dir / f"{Path(raw_filename).stem}.json"
    write_raw_sidecar(
        path,
        raw_filename=raw_filename,
        host_timestamp=host_timestamp,
        roi=roi,
        focal_length_mm=focal_length_mm,
        measurement_id=measurement_id,
        snr_esample=snr_esample,
        series_index=series_index,
        requested_iso=requested_iso,
        requested_aperture=requested_aperture,
        requested_shutter_seconds=requested_shutter_seconds,
    )
    return path


def _stage_raw(output_dir, name="DO1000309.RW2"):
    raw = output_dir / name
    shutil.copy2(RAW_294, raw)
    return raw


@unittest.skipIf(recover_pending is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class PendingRecoveryTests(unittest.TestCase):
    """Verify recovery from persisted pending-download provenance.

    Pending recovery is bound to the exact persisted ``item_id`` and RAW
    filename. Existing local RAW/final artifacts are reused only when their
    provenance can be validated without ambiguity.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def _symlink_or_skip(self, link, target, *, target_is_directory=False):
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")

    def _assert_unsafe_recovery_stops(
        self,
        *,
        output_dir,
        pending_path,
        before_pending_read=False,
    ):
        camera = mock.MagicMock()
        with contextlib.ExitStack() as stack:
            download = stack.enter_context(
                mock.patch.object(recovery_module, "download_with_retries")
            )
            load = stack.enter_context(
                mock.patch.object(recovery_module, "load_raw_frame")
            )
            read_final = stack.enter_context(
                mock.patch.object(recovery_module, "read_raw_sidecar")
            )
            write_final = stack.enter_context(
                mock.patch.object(recovery_module, "write_raw_sidecar")
            )
            delete_pending = stack.enter_context(
                mock.patch.object(recovery_module, "delete_pending_provenance")
            )
            if before_pending_read:
                read_pending = stack.enter_context(
                    mock.patch.object(recovery_module, "read_pending_provenance")
                )
            else:
                read_pending = None
            with self.assertRaises(RuntimeError):
                recover_pending(
                    camera,
                    output_dir=output_dir,
                    pending_path=pending_path,
                )
        camera.media_mode.assert_not_called()
        camera.get_media_list.assert_not_called()
        camera.download_media.assert_not_called()
        download.assert_not_called()
        load.assert_not_called()
        read_final.assert_not_called()
        write_final.assert_not_called()
        delete_pending.assert_not_called()
        if read_pending is not None:
            read_pending.assert_not_called()

    def test_no_capture_method_required(self):
        self.assertFalse(hasattr(FakeCamera([]), "capture"))

    def test_exact_pending_identity_recovers_only_that_item(self):
        # Other camera media must not weaken the exact persisted item binding.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, self.output_dir / "DO1000309.RW2")
        self.assertEqual(size, (self.output_dir / "DO1000309.RW2").stat().st_size)
        self.assertEqual(camera.download_calls, 1)
        self.assertTrue((self.output_dir / "DO1000309.RW2").is_file())
        self.assertTrue((self.output_dir / "DO1000309.json").is_file())
        self.assertFalse(pending_path.exists())

    def test_pending_item_missing_raises_without_download(self):
        # B: the camera does not expose the pending item_id.
        pending_path = _write_pending(self.output_dir, item_id="1000999")
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "expected exactly one"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(camera.download_calls, 0)
        self.assertTrue(pending_path.exists())
        self.assertFalse((self.output_dir / "DO1000309.RW2").exists())
        self.assertFalse((self.output_dir / "DO1000309.json").exists())

    def test_uri_filename_mismatch_raises_without_download(self):
        # Matching item identity is insufficient if the CAM_RAW filename
        # contradicts persisted provenance.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_renamed_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(camera.download_calls, 0)
        self.assertTrue(pending_path.exists())
        self.assertFalse((self.output_dir / "DO1000309.json").exists())

    def test_successful_download_finalizes_with_original_provenance(self):
        # Final provenance must preserve the original capture request and time;
        # recovery time is never substituted.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        pending = read_pending_provenance(pending_path)
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(camera.download_calls, 1)
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["raw_filename"], "DO1000309.RW2")
        self.assertEqual(final["host_timestamp"], pending["host_timestamp"])
        self.assertEqual(final["host_unix_ms"], pending["host_unix_ms"])
        self.assertEqual(final["requested"], pending["requested"])
        self.assertEqual(final["focal_length_mm"], 18.0)

    def test_source_roi_is_mapped_to_raw_dimensions(self):
        # Source-space ROI is mapped through the canonical geometry primitive
        # before being persisted as RAW-space provenance.
        pending_path = _write_pending(
            self.output_dir, item_id="1000309", source_roi=JPEG_ROI
        )
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        expected = map_roi(JPEG_ROI, 4608, 3464)
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(AnalysisRoi.from_dict(final["roi"]), expected)

    def test_source_roi_none_yields_full_visible_roi(self):
        # F: no source ROI -> concrete full-visible RAW ROI.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(AnalysisRoi.from_dict(final["roi"]), FULL_RAW_ROI)

    def test_measurement_pair_preserved(self):
        # G: an interrupted SNR replica keeps its exact group pair.
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            measurement_id="measurement-1",
            snr_esample=3,
        )
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["measurement_id"], "measurement-1")
        self.assertEqual(final["snr_esample"], 3)

    def test_bare_pending_stays_bare(self):
        # H: no measurement fields in the pending -> none in the final.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertNotIn("measurement_id", final)
        self.assertNotIn("snr_esample", final)

    def test_raw_already_local_finalizes_without_download(self):
        # A locally complete RAW can be finalized after a crash without another
        # camera transfer.
        raw = self.output_dir / "DO1000309.RW2"
        shutil.copy2(RAW_294, raw)
        before = raw.read_bytes()
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(camera.download_calls, 0)
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, raw)
        self.assertEqual(size, raw.stat().st_size)
        self.assertEqual(raw.read_bytes(), before)
        self.assertTrue((self.output_dir / "DO1000309.json").is_file())
        self.assertFalse(pending_path.exists())

    def test_raw_symlink_to_external_file_stops_before_any_work(self):
        pending_path = _write_pending(self.output_dir)
        pending_before = pending_path.read_bytes()
        external_dir = self.output_dir / "external"
        external_dir.mkdir()
        external = external_dir / "outside.RW2"
        external.write_bytes(b"external RAW truth")
        destination = self.output_dir / "DO1000309.RW2"
        self._symlink_or_skip(destination, external)

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_path,
        )

        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertTrue(destination.is_symlink())
        self.assertEqual(external.read_bytes(), b"external RAW truth")

    def test_dangling_raw_symlink_stops_before_any_work(self):
        pending_path = _write_pending(self.output_dir)
        pending_before = pending_path.read_bytes()
        destination = self.output_dir / "DO1000309.RW2"
        missing = self.output_dir / "missing" / "outside.RW2"
        self._symlink_or_skip(destination, missing)

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_path,
        )

        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertTrue(destination.is_symlink())
        self.assertFalse(missing.exists())

    def test_raw_directory_stops_before_any_work(self):
        pending_path = _write_pending(self.output_dir)
        pending_before = pending_path.read_bytes()
        destination = self.output_dir / "DO1000309.RW2"
        destination.mkdir()

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_path,
        )

        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertTrue(destination.is_dir())

    def test_final_symlink_to_external_file_stops_before_reconciliation(self):
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        pending_path = _write_pending(self.output_dir)
        pending_before = pending_path.read_bytes()
        external_dir = self.output_dir / "external"
        external_dir.mkdir()
        external = external_dir / "outside.json"
        external.write_bytes(b"external sidecar truth")
        final_path = self.output_dir / "DO1000309.json"
        self._symlink_or_skip(final_path, external)

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_path,
        )

        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertTrue(final_path.is_symlink())
        self.assertEqual(external.read_bytes(), b"external sidecar truth")

    def test_dangling_final_symlink_stops_before_reconciliation(self):
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        pending_path = _write_pending(self.output_dir)
        pending_before = pending_path.read_bytes()
        final_path = self.output_dir / "DO1000309.json"
        missing = self.output_dir / "missing" / "outside.json"
        self._symlink_or_skip(final_path, missing)

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_path,
        )

        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertTrue(final_path.is_symlink())
        self.assertFalse(missing.exists())

    def test_final_directory_stops_before_reconciliation(self):
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        pending_path = _write_pending(self.output_dir)
        pending_before = pending_path.read_bytes()
        final_path = self.output_dir / "DO1000309.json"
        final_path.mkdir()

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_path,
        )

        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(pending_path.read_bytes(), pending_before)
        self.assertTrue(final_path.is_dir())

    def test_direct_symlinked_pending_stops_before_read_or_camera(self):
        external_dir = self.output_dir / "external"
        external_dir.mkdir()
        external = _write_pending(external_dir)
        external_before = external.read_bytes()
        pending_link = self.output_dir / external.name
        self._symlink_or_skip(pending_link, external)

        self._assert_unsafe_recovery_stops(
            output_dir=self.output_dir,
            pending_path=pending_link,
            before_pending_read=True,
        )

        self.assertTrue(pending_link.is_symlink())
        self.assertEqual(external.read_bytes(), external_before)

    def test_direct_symlinked_output_dir_stops_before_read_or_camera(self):
        real_output = self.output_dir / "real-output"
        real_output.mkdir()
        pending = _write_pending(real_output)
        pending_before = pending.read_bytes()
        output_link = self.output_dir / "output-link"
        self._symlink_or_skip(
            output_link,
            real_output,
            target_is_directory=True,
        )

        self._assert_unsafe_recovery_stops(
            output_dir=output_link,
            pending_path=output_link / pending.name,
            before_pending_read=True,
        )

        self.assertTrue(output_link.is_symlink())
        self.assertEqual(pending.read_bytes(), pending_before)

    def test_final_without_raw_stops_without_download(self):
        # A final sidecar without its local RAW cannot be validated; recovery
        # stops rather than downloading a replacement beneath existing final truth.
        final_path = _write_final(self.output_dir)
        final_before = final_path.read_bytes()
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, r"RAW .* is missing"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(camera.download_calls, 0)
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertTrue(pending_path.exists())

    def test_journal_overlap_stops_without_download(self):
        # K: journal + pending is 5B-3D-4 territory: stop, preserve both.
        journal_path = self.output_dir / CAPTURE_JOURNAL_FILENAME
        write_capture_journal(
            journal_path,
            host_timestamp=HOST_STAMP,
            baseline_item_ids=[],
            **REQUESTED,
        )
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "capture journal unresolved"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(camera.download_calls, 0)
        self.assertTrue(journal_path.is_file())
        self.assertTrue(pending_path.exists())
        self.assertFalse((self.output_dir / "DO1000309.RW2").exists())

    def test_final_sidecar_write_failure_keeps_raw_and_pending(self):
        # If final-sidecar persistence fails after download, RAW and pending
        # remain as recoverable truth and no capture is repeated.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        with mock.patch.object(
            recovery_module,
            "write_raw_sidecar",
            side_effect=SidecarError("boom"),
        ):
            with self.assertRaises(SidecarError):
                recover_pending(
                    camera,
                    output_dir=self.output_dir,
                    pending_path=pending_path,
                )
        self.assertEqual(camera.download_calls, 1)
        self.assertTrue((self.output_dir / "DO1000309.RW2").is_file())
        self.assertTrue(pending_path.exists())
        self.assertFalse((self.output_dir / "DO1000309.json").exists())

    def test_pending_delete_failure_keeps_final_and_propagates(self):
        # M: final exists and is valid, pending remains, error propagates.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000309")])
        with mock.patch.object(
            recovery_module,
            "delete_pending_provenance",
            side_effect=SidecarError("boom"),
        ):
            with self.assertRaises(SidecarError):
                recover_pending(
                    camera,
                    output_dir=self.output_dir,
                    pending_path=pending_path,
                )
        self.assertTrue((self.output_dir / "DO1000309.RW2").is_file())
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["raw_filename"], "DO1000309.RW2")
        self.assertTrue(pending_path.exists())


@unittest.skipIf(recover_capture_journal is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class JournalRecoveryTests(unittest.TestCase):
    """Verify recovery from a capture journal after an uncertain capture.

    A journal identifies the pre-capture media baseline. Recovery may promote it
    only when exactly one new CAM_RAW item exists outside that baseline.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def test_zero_candidates_unresolved(self):
        # A: the baseline covers every current CAM_RAW item.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000309",)
        )
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "expected exactly one new CAM_RAW"):
            recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertTrue(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertFalse(list(self.output_dir.glob("*.RW2")))
        self.assertEqual(camera.download_calls, 0)

    def test_single_candidate_full_chain(self):
        # Exactly one media item outside the persisted baseline gives an
        # unambiguous capture identity.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, size = recover_capture_journal(
            camera, output_dir=self.output_dir
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, self.output_dir / "DO1000309.RW2")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertTrue((self.output_dir / "DO1000309.RW2").is_file())
        self.assertTrue((self.output_dir / "DO1000309.json").is_file())

    def test_multiple_candidates_ambiguous(self):
        # C: two new CAM_RAW items outside the baseline.
        journal_path = _write_journal(self.output_dir, baseline_item_ids=())
        camera = FakeCamera([_item("1000309"), _item("1000306")])
        with self.assertRaisesRegex(RuntimeError, "found 2"):
            recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertTrue(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertFalse(list(self.output_dir.glob("*.RW2")))
        self.assertEqual(camera.download_calls, 0)

    def test_baseline_filtering_picks_only_new_item(self):
        # Candidate identity comes solely from baseline exclusion; numeric order,
        # filename order, or "newest" heuristics are deliberately irrelevant.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000400", "1000500")
        )
        camera = FakeCamera(
            [_item("1000400"), _item("1000500"), _item("1000100")]
        )
        item_id, _, _ = recover_capture_journal(
            camera, output_dir=self.output_dir
        )
        self.assertEqual(item_id, "1000100")
        self.assertFalse(journal_path.exists())
        self.assertTrue((self.output_dir / "DO1000100.json").is_file())
        self.assertEqual(camera.download_calls, 1)

    def test_original_provenance_survives_promotion(self):
        # Promotion from journal to final must preserve original acquisition
        # provenance while adding only RAW-derived metadata such as focal length.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            source_roi=JPEG_ROI,
        )
        journal = read_capture_journal(journal_path)
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        recover_capture_journal(camera, output_dir=self.output_dir)
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["host_timestamp"], journal["host_timestamp"])
        self.assertEqual(final["host_unix_ms"], journal["host_unix_ms"])
        self.assertEqual(final["requested"], journal["requested"])
        self.assertEqual(final["focal_length_mm"], 18.0)
        self.assertEqual(
            AnalysisRoi.from_dict(final["roi"]),
            map_roi(JPEG_ROI, 4608, 3464),
        )

    def test_grouped_journal_pair_preserved(self):
        # F: an interrupted capture-uncertain SNR replica keeps its
        # exact group pair journal -> pending -> final.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            measurement_id="measurement-1",
            snr_esample=3,
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        recover_capture_journal(camera, output_dir=self.output_dir)
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["measurement_id"], "measurement-1")
        self.assertEqual(final["snr_esample"], 3)

    def test_bare_journal_stays_bare(self):
        # G: no pair in the journal -> no measurement keys in the final.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        recover_capture_journal(camera, output_dir=self.output_dir)
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertNotIn("measurement_id", final)
        self.assertNotIn("snr_esample", final)

    def test_promotion_collision_raw(self):
        # H: journal + RAW without pending is abnormal; 3D-3 stops.
        raw = self.output_dir / "DO1000309.RW2"
        shutil.copy2(RAW_294, raw)
        before = raw.read_bytes()
        journal_path = _write_journal(self.output_dir, baseline_item_ids=())
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "promotion collision"):
            recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertEqual(raw.read_bytes(), before)
        self.assertTrue(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertFalse((self.output_dir / "DO1000309.json").exists())
        self.assertEqual(camera.download_calls, 0)

    def test_promotion_collision_pending(self):
        # I: any existing pending provenance stops journal recovery
        # before camera work; bytes and journal are preserved.
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        before = pending_path.read_bytes()
        journal_path = _write_journal(self.output_dir, baseline_item_ids=())
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "pending provenance already exists"):
            recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertEqual(pending_path.read_bytes(), before)
        self.assertTrue(journal_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_promotion_collision_final(self):
        # J: existing final sidecar stops the promotion untouched.
        write_raw_sidecar(
            self.output_dir / "DO1000309.json",
            raw_filename="DO1000309.RW2",
            host_timestamp=HOST_STAMP,
            roi=FULL_RAW_ROI,
            focal_length_mm=18.0,
            **REQUESTED,
        )
        final_before = (self.output_dir / "DO1000309.json").read_bytes()
        journal_path = _write_journal(self.output_dir, baseline_item_ids=())
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "promotion collision"):
            recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertEqual(
            (self.output_dir / "DO1000309.json").read_bytes(), final_before
        )
        self.assertTrue(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertFalse((self.output_dir / "DO1000309.RW2").exists())
        self.assertEqual(camera.download_calls, 0)

    def test_pending_write_failure_keeps_journal(self):
        # K: pending write fails -> journal remains, no pending, no
        # download, no journal deletion.
        journal_path = _write_journal(self.output_dir, baseline_item_ids=())
        camera = FakeCamera([_item("1000309")])
        with mock.patch.object(
            recovery_module,
            "write_pending_provenance",
            side_effect=SidecarError("boom"),
        ):
            with self.assertRaises(SidecarError):
                recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertTrue(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertEqual(camera.download_calls, 0)

    def test_journal_delete_failure_keeps_promoted_pending(self):
        # L: pending written, journal delete fails -> both remain, the
        # pending carries the ORIGINAL journal provenance, and no RAW
        # download or finalization happened.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            source_roi=JPEG_ROI,
        )
        journal = read_capture_journal(journal_path)
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with mock.patch.object(
            recovery_module,
            "delete_capture_journal",
            side_effect=SidecarError("boom"),
        ):
            with self.assertRaises(SidecarError):
                recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertTrue(journal_path.exists())
        pending = read_pending_provenance(
            self.output_dir / "DO1000309.pending.json"
        )
        self.assertEqual(pending["item_id"], "1000309")
        self.assertEqual(pending["raw_filename"], "DO1000309.RW2")
        self.assertEqual(pending["host_timestamp"], journal["host_timestamp"])
        self.assertEqual(pending["host_unix_ms"], journal["host_unix_ms"])
        self.assertEqual(pending["requested"], journal["requested"])
        self.assertEqual(pending["source_roi"], journal["source_roi"])
        self.assertEqual(camera.download_calls, 0)
        self.assertFalse((self.output_dir / "DO1000309.RW2").exists())
        self.assertFalse((self.output_dir / "DO1000309.json").exists())


@unittest.skipIf(reconcile_journal_and_pending is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class JournalPendingReconciliationTests(unittest.TestCase):
    """Verify reconciliation of the journal→pending crash window.

    The pending record is authoritative only when all provenance shared with the
    journal matches exactly. Any mismatch or multiplicity remains unresolved.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def test_consistent_journal_pending_reconciles_and_recovers(self):
        # A: identical shared provenance -> journal deleted, recovery
        # continues through the normal pending path.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, size = reconcile_journal_and_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, self.output_dir / "DO1000309.RW2")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(journal_path.exists())
        self.assertFalse(pending_path.exists())
        self.assertTrue((self.output_dir / "DO1000309.RW2").is_file())
        self.assertTrue((self.output_dir / "DO1000309.json").is_file())

    def test_inconsistent_timestamp_keeps_both(self):
        # B: host_timestamp mismatch -> both remain, no download.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            host_timestamp=HOST_STAMP,
        )
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            host_timestamp=HOST_STAMP_OTHER,
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "host_timestamp"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(journal_path.exists())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_inconsistent_requested_keeps_both(self):
        # C: requested settings mismatch -> both remain, no download.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            requested_iso=400,
        )
        pending_path = _write_pending(
            self.output_dir, item_id="1000309", requested_iso=800
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "requested"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(journal_path.exists())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_inconsistent_source_roi_keeps_both(self):
        # D: source ROI mismatch -> both remain, no download.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            source_roi=JPEG_ROI,
        )
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "source_roi"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(journal_path.exists())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_grouped_mismatch_journal_grouped_pending_bare(self):
        # E: journal grouped / pending bare -> both remain, no download.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            measurement_id="measurement-1",
            snr_esample=3,
        )
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "measurement"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(journal_path.exists())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_grouped_mismatch_different_ids(self):
        # E: different measurement_id -> both remain, no download.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            measurement_id="measurement-1",
            snr_esample=3,
        )
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            measurement_id="measurement-2",
            snr_esample=3,
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "measurement"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(journal_path.exists())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_consistent_grouped_pair_survives_to_final(self):
        # F: the identical pair passes reconciliation and reaches the
        # final recovered sidecar untouched.
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            measurement_id="measurement-1",
            snr_esample=3,
        )
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            measurement_id="measurement-1",
            snr_esample=3,
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        reconcile_journal_and_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["measurement_id"], "measurement-1")
        self.assertEqual(final["snr_esample"], 3)

    def test_journal_delete_failure_keeps_both_no_download(self):
        # G: pending validated, journal delete fails -> both remain,
        # no download, error propagates.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with mock.patch.object(
            recovery_module,
            "delete_capture_journal",
            side_effect=SidecarError("boom"),
        ):
            with self.assertRaises(SidecarError):
                reconcile_journal_and_pending(
                    camera,
                    output_dir=self.output_dir,
                    pending_path=pending_path,
                )
        self.assertTrue(journal_path.exists())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)

    def test_journal_with_multiple_pendings_ambiguous(self):
        # Multiple pending records are ambiguous; recovery never chooses one heuristically.
        journal_path = _write_journal(self.output_dir, baseline_item_ids=())
        first = _write_pending(self.output_dir, item_id="1000309")
        _write_pending(
            self.output_dir, item_id="1000306", raw_filename="DO1000306.RW2"
        )
        camera = FakeCamera([_item("1000309"), _item("1000306")])
        with self.assertRaisesRegex(RuntimeError, "expected exactly one pending"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=first,
            )
        self.assertTrue(journal_path.exists())
        self.assertEqual(len(list(self.output_dir.glob("*.pending.json"))), 2)
        self.assertEqual(camera.download_calls, 0)

    def test_combined_journal_pending_raw_final_all_consistent(self):
        # Q: failures at BOTH cleanup boundaries; everything is already
        # complete locally: zero downloads, artifacts byte-identical.
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        final_path = _write_final(self.output_dir)
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, size = reconcile_journal_and_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, raw)
        self.assertEqual(size, raw.stat().st_size)
        self.assertEqual(camera.download_calls, 0)
        self.assertFalse(journal_path.exists())
        self.assertFalse(pending_path.exists())
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertFalse(hasattr(camera, "capture"))


@unittest.skipIf(recover_pending is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class FinalPendingReconciliationTests(unittest.TestCase):
    """Verify idempotent cleanup of consistent pending + RAW + final states.

    A redundant pending record may be removed only after the existing RAW and
    final sidecar have been validated against its persisted provenance.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def test_consistent_final_reconciles_idempotently(self):
        # When local RAW and final provenance already agree, recovery is cleanup
        # only: no transfer and no rewrite.
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        final_path = _write_final(self.output_dir)
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000309")])
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, raw)
        self.assertEqual(size, raw.stat().st_size)
        self.assertEqual(camera.download_calls, 0)
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertFalse(pending_path.exists())

    def test_inconsistent_timestamp_keeps_all(self):
        # J: final timestamp differs -> stop, preserve pending + final.
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        final_path = _write_final(self.output_dir, host_timestamp=HOST_STAMP_OTHER)
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "host_timestamp"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(pending_path.exists())
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(camera.download_calls, 0)

    def test_inconsistent_requested_keeps_all(self):
        # K: requested settings differ -> stop, preserve all.
        _stage_raw(self.output_dir)
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        final_path = _write_final(self.output_dir, requested_iso=800)
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "requested"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(pending_path.exists())
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertEqual(camera.download_calls, 0)

    def test_inconsistent_measurement_pair_keeps_all(self):
        # L: final grouped / pending bare -> stop, preserve all.
        _stage_raw(self.output_dir)
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        final_path = _write_final(
            self.output_dir, measurement_id="measurement-1", snr_esample=3
        )
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "measurement pair"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(pending_path.exists())
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertEqual(camera.download_calls, 0)

    def test_inconsistent_roi_keeps_all(self):
        # M: final ROI differs from map_roi(source_roi, RAW dims).
        _stage_raw(self.output_dir)
        pending_path = _write_pending(
            self.output_dir, item_id="1000309", source_roi=JPEG_ROI
        )
        final_path = _write_final(self.output_dir, roi=FULL_RAW_ROI)
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "roi"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(pending_path.exists())
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertEqual(camera.download_calls, 0)

    def test_inconsistent_focal_keeps_all(self):
        # N: final focal differs from the loaded RAW metadata.
        _stage_raw(self.output_dir)
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        final_path = _write_final(self.output_dir, focal_length_mm=20.0)
        final_before = final_path.read_bytes()
        camera = FakeCamera([_item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "focal_length_mm"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertTrue(pending_path.exists())
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertEqual(camera.download_calls, 0)

    def test_pending_delete_failure_keeps_all_after_consistency(self):
        # P: consistency passed, pending delete fails -> RAW + final +
        # pending remain, error propagates (idempotent retry).
        _stage_raw(self.output_dir)
        pending_path = _write_pending(self.output_dir, item_id="1000309")
        final_path = _write_final(self.output_dir)
        camera = FakeCamera([_item("1000309")])
        with mock.patch.object(
            recovery_module,
            "delete_pending_provenance",
            side_effect=SidecarError("boom"),
        ):
            with self.assertRaises(SidecarError):
                recover_pending(
                    camera,
                    output_dir=self.output_dir,
                    pending_path=pending_path,
                )
        self.assertTrue((self.output_dir / "DO1000309.RW2").is_file())
        self.assertTrue(final_path.is_file())
        self.assertTrue(pending_path.exists())
        self.assertEqual(camera.download_calls, 0)


@unittest.skipIf(recover_pending is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class MeasurementGroupRecoveryTests(unittest.TestCase):
    """Verify preservation of temporal-SNR measurement-group provenance.

    Recovery restores only the interrupted persisted acquisition. It never
    creates missing replicas, recomputes SNR, edits scientific CSV files, or
    infers group membership from neighboring artifacts. Group identity is the
    explicit ``measurement_id`` plus ``snr_esample`` pair.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def _group_members(self, measurement_id):
        members = []
        for path in sorted(self.output_dir.glob("*.json")):
            sidecar = read_raw_sidecar(path)
            if sidecar.get("measurement_id") == measurement_id:
                members.append((sidecar["host_unix_ms"], path.name, sidecar))
        members.sort(key=lambda row: row[0])
        return members

    def test_interrupted_replica_pending_preserves_group(self):
        # Recovering an interrupted replica restores exactly that persisted member;
        # it does not complete the configured replica count automatically.
        selected = _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        selected_before = selected.read_bytes()
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        camera = FakeCamera([_item("1000309")])
        item_id, raw_path, _ = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, self.output_dir / "DO1000309.RW2")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(hasattr(camera, "capture"))
        self.assertEqual(selected.read_bytes(), selected_before)
        replica = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(replica["measurement_id"], "measurement-1")
        self.assertEqual(replica["snr_esample"], 3)
        selected_sidecar = read_raw_sidecar(selected)
        self.assertGreater(replica["host_unix_ms"], selected_sidecar["host_unix_ms"])
        members = self._group_members("measurement-1")
        self.assertEqual([name for _, name, _ in members], ["DO1000298.json", "DO1000309.json"])
        self.assertLess(members[0][2]["host_unix_ms"], members[1][2]["host_unix_ms"])

    def test_interrupted_replica_journal_preserves_group(self):
        # B: selected A/3 final + journal A/3 with one unique new
        # CAM_RAW -> two-member group, no third replica.
        selected = _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        selected_before = selected.read_bytes()
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, _ = recover_capture_journal(
            camera, output_dir=self.output_dir
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, self.output_dir / "DO1000309.RW2")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(journal_path.exists())
        self.assertEqual(selected.read_bytes(), selected_before)
        replica = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(replica["measurement_id"], "measurement-1")
        self.assertEqual(replica["snr_esample"], 3)
        members = self._group_members("measurement-1")
        self.assertEqual([name for _, name, _ in members], ["DO1000298.json", "DO1000309.json"])

    def test_last_replica_recovery_completes_group_provenance(self):
        # Completing persisted group provenance does not trigger SNR computation
        # or scientific CSV regeneration as a recovery side effect.
        _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        _write_final(
            self.output_dir,
            raw_filename="DO1000306.RW2",
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            raw_filename="DO1000309.RW2",
            host_timestamp=HOST_STAMP_LATER,
            **GROUP_A,
        )
        analysis_csv = self.output_dir / "analysis.csv"
        metrics_csv = self.output_dir / "metrics.csv"
        analysis_csv.write_bytes(b"SENTINEL analysis.csv\n")
        metrics_csv.write_bytes(b"SENTINEL metrics.csv\n")
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        members = self._group_members("measurement-1")
        self.assertEqual(
            [name for _, name, _ in members],
            ["DO1000298.json", "DO1000306.json", "DO1000309.json"],
        )
        for _, _, sidecar in members:
            self.assertEqual(sidecar["measurement_id"], "measurement-1")
            self.assertEqual(sidecar["snr_esample"], 3)
        self.assertEqual(analysis_csv.read_bytes(), b"SENTINEL analysis.csv\n")
        self.assertEqual(metrics_csv.read_bytes(), b"SENTINEL metrics.csv\n")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(hasattr(camera, "capture"))

    def test_journal_pending_grouped_crash_window(self):
        # D: selected A/3 + journal A/3 + pending A/3 (identical shared
        # provenance, later than selected) -> redundant journal removed,
        # interrupted member finalized, group identity survives.
        selected = _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        selected_before = selected.read_bytes()
        journal_path = _write_journal(
            self.output_dir,
            baseline_item_ids=("1000298",),
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        reconcile_journal_and_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertFalse(journal_path.exists())
        self.assertFalse(pending_path.exists())
        self.assertEqual(selected.read_bytes(), selected_before)
        replica = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(replica["measurement_id"], "measurement-1")
        self.assertEqual(replica["snr_esample"], 3)
        members = self._group_members("measurement-1")
        self.assertEqual(
            [name for _, name, _ in members], ["DO1000298.json", "DO1000309.json"]
        )
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(hasattr(camera, "capture"))

    def test_final_pending_grouped_crash_window(self):
        # E: selected A/3 + replica RAW/final/pending A/3 -> cleanup
        # only: zero download, artifacts byte-identical, pending removed.
        selected = _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        selected_before = selected.read_bytes()
        raw = _stage_raw(self.output_dir)
        raw_before = raw.read_bytes()
        final_path = _write_final(
            self.output_dir,
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        final_before = final_path.read_bytes()
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        camera = FakeCamera([_item("1000309")])
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, raw)
        self.assertEqual(size, raw.stat().st_size)
        self.assertEqual(camera.download_calls, 0)
        self.assertFalse(pending_path.exists())
        self.assertEqual(raw.read_bytes(), raw_before)
        self.assertEqual(final_path.read_bytes(), final_before)
        self.assertEqual(selected.read_bytes(), selected_before)
        final = read_raw_sidecar(final_path)
        self.assertEqual(final["measurement_id"], "measurement-1")
        self.assertEqual(final["snr_esample"], 3)
        members = self._group_members("measurement-1")
        self.assertLess(members[0][2]["host_unix_ms"], members[1][2]["host_unix_ms"])
        self.assertFalse(hasattr(camera, "capture"))

    def test_bare_interrupted_acquisition_stays_bare(self):
        # Group membership is never inferred from neighboring grouped artifacts.
        grouped = _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        grouped_before = grouped.read_bytes()
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            host_timestamp=HOST_STAMP_OTHER,
        )
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        recovered = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertNotIn("measurement_id", recovered)
        self.assertNotIn("snr_esample", recovered)
        self.assertEqual(grouped.read_bytes(), grouped_before)

    def test_group_a_recovery_does_not_touch_group_b(self):
        # Recovery acts on one persisted acquisition and must not rewrite unrelated
        # measurement groups.
        _write_final(
            self.output_dir,
            raw_filename="DO1000298.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_A,
        )
        _write_final(
            self.output_dir,
            raw_filename="DO1000306.RW2",
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_A,
        )
        pending_path = _write_pending(
            self.output_dir,
            item_id="1000309",
            host_timestamp=HOST_STAMP_LATER,
            **GROUP_A,
        )
        b_one = _write_final(
            self.output_dir,
            raw_filename="DO1000400.RW2",
            host_timestamp=HOST_STAMP,
            **GROUP_B,
        )
        b_two = _write_final(
            self.output_dir,
            raw_filename="DO1000401.RW2",
            host_timestamp=HOST_STAMP_OTHER,
            **GROUP_B,
        )
        b_one_before = b_one.read_bytes()
        b_two_before = b_two.read_bytes()
        camera = FakeCamera([_item("1000309")])
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(b_one.read_bytes(), b_one_before)
        self.assertEqual(b_two.read_bytes(), b_two_before)
        recovered = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(recovered["measurement_id"], "measurement-1")
        self.assertEqual(recovered["snr_esample"], 3)
        self.assertEqual(
            [name for _, name, _ in self._group_members("measurement-1")],
            ["DO1000298.json", "DO1000306.json", "DO1000309.json"],
        )
        self.assertEqual(
            [name for _, name, _ in self._group_members("measurement-2")],
            ["DO1000400.json", "DO1000401.json"],
        )
        self.assertEqual(camera.download_calls, 1)


@contextmanager
def _entered(camera):
    yield camera


@unittest.skipIf(download_pending_with_retries is None, "tools not available")
class PendingDownloadHelperTests(unittest.TestCase):
    """Verify that exhausted transfer retries retain exact pending identity."""
    def test_final_failure_carries_exact_identity(self):
        camera = FakeCamera([_item("1000309")], fail_download=True)
        resource = _Resource("DO1000309.RW2")
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "DO1000309.RW2"
            with self.assertRaises(PendingDownloadError) as caught:
                download_pending_with_retries(
                    camera,
                    resource,
                    destination,
                    item_id="1000309",
                    requested_iso=400,
                    requested_aperture="8",
                    requested_shutter="1/20",
                )
            pending = caught.exception.pending
            self.assertEqual(pending.item_id, "1000309")
            self.assertEqual(pending.uri, resource.uri)
            self.assertEqual(pending.destination, destination)
            self.assertEqual(pending.requested_iso, 400)
            self.assertEqual(pending.requested_aperture, "8")
            self.assertEqual(pending.requested_shutter, "1/20")
            self.assertEqual(camera.download_calls, 3)
            self.assertIn("CAPTURE SUCCEEDED", caught.exception.args[0])
            self.assertIn("DOWNLOAD FAILED", caught.exception.args[0])
            self.assertIn("PENDING item_id=1000309", caught.exception.args[0])


@unittest.skipIf(capture_and_stage_download is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class SeriesIndexCapturePlumbingTests(unittest.TestCase):
    """Verify explicit series-slot identity from capture through final recovery."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name) / "raws"
        self.output_dir.mkdir()
        self.camera = _CaptureCamera()

    def _stage(self, **kwargs):
        overrides = dict(
            camera=self.camera,
            output_dir=self.output_dir,
            baseline=list(self.camera.items),
            host_timestamp=HOST_STAMP,
            requested_iso=320,
            requested_aperture="8",
            requested_shutter="20",
            settle_seconds=0,
            source_roi=None,
        )
        overrides.update(kwargs)
        return capture_and_stage_download(**overrides)

    def test_capture_plumbing_propagates_index(self):
        seen_journal = {}
        original_capture = self.camera.capture

        def capture_spy():
            seen_journal.update(
                read_capture_journal(
                    self.output_dir / CAPTURE_JOURNAL_FILENAME
                )
            )
            return original_capture()

        self.camera.capture = capture_spy
        (
            item,
            resource,
            filename,
            destination,
            size,
            shutter_seconds,
            new_items,
        ) = self._stage(series_index=7)
        self.assertEqual(self.camera.capture_calls, 1)
        self.assertEqual(seen_journal["series_index"], 7)
        self.assertEqual(seen_journal["baseline_item_ids"], ["1000298"])
        self.assertEqual(filename, "DO1000309.RW2")
        self.assertEqual(size, destination.stat().st_size)
        self.assertGreater(size, 0)
        self.assertTrue(destination.is_file())
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        self.assertEqual(len(list(self.output_dir.glob("*.pending.json"))), 1)

        frame = load_raw_frame(destination)
        finalize_download_with_sidecar(
            frame,
            destination=destination,
            host_timestamp=HOST_STAMP,
            roi=FULL_RAW_ROI,
            requested_iso=320,
            requested_aperture="8",
            requested_shutter_seconds=0.05,
            series_index=7,
        )
        final = read_raw_sidecar(destination.with_suffix(".json"))
        self.assertEqual(final["series_index"], 7)
        self.assertEqual(final["raw_filename"], "DO1000309.RW2")
        self.assertNotIn("measurement_id", final)
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])

    def test_uncertain_capture_journal_carries_index(self):
        self.camera.capture_error = LumixCaptureUncertainError(
            "capture",
            "shutter result uncertain",
            url="http://offline.local/cam.cgi?mode=camcmd&value=1",
        )
        with self.assertRaises(LumixCaptureUncertainError):
            self._stage(series_index=7)
        self.assertEqual(self.camera.capture_calls, 1)
        self.assertEqual(self.camera.download_calls, 0)
        journal = read_capture_journal(
            self.output_dir / CAPTURE_JOURNAL_FILENAME
        )
        self.assertEqual(journal["series_index"], 7)
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])
        self.assertEqual(list(self.output_dir.glob("*.RW2")), [])
        self.assertEqual(list(self.output_dir.glob("*.json")), [])

        self.camera.capture_error = None
        item_id, raw_path, size = recover_capture_journal(
            self.camera,
            output_dir=self.output_dir,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path.name, "DO1000309.RW2")
        self.assertGreater(size, 0)
        self.assertEqual(self.camera.capture_calls, 1)
        self.assertEqual(self.camera.download_calls, 1)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["series_index"], 7)

    def test_download_failure_pending_carries_index(self):
        self.camera.fail_download = True
        with self.assertRaises(PendingDownloadError):
            self._stage(series_index=7, download_attempts=1)
        self.assertEqual(self.camera.capture_calls, 1)
        self.assertFalse(
            (self.output_dir / CAPTURE_JOURNAL_FILENAME).exists()
        )
        pendings = sorted(self.output_dir.glob("*.pending.json"))
        self.assertEqual(len(pendings), 1)
        pending = read_pending_provenance(pendings[0])
        self.assertEqual(pending["series_index"], 7)
        self.assertEqual(pending["item_id"], "1000309")
        self.assertEqual(pending["raw_filename"], "DO1000309.RW2")
        self.assertEqual(list(self.output_dir.glob("*.RW2")), [])

        self.camera.fail_download = False
        item_id, raw_path, size = recover_pending(
            self.camera,
            output_dir=self.output_dir,
            pending_path=pendings[0],
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path.name, "DO1000309.RW2")
        self.assertEqual(self.camera.capture_calls, 1)
        final = read_raw_sidecar(self.output_dir / "DO1000309.json")
        self.assertEqual(final["series_index"], 7)
        self.assertEqual(list(self.output_dir.glob("*.pending.json")), [])


@unittest.skipIf(recover_pending is None, "tools not available")
@unittest.skipUnless(RAW_294.is_file(), "sample RAW not available")
class SeriesIndexRecoveryTests(unittest.TestCase):
    """Verify exact ``series_index`` propagation through every recovery state.

    Slot identity must remain explicit and byte-stable across journal, pending,
    RAW, and final sidecar transitions; mismatches are never repaired
    heuristically.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name)

    def _final(self):
        return read_raw_sidecar(self.output_dir / "DO1000309.json")

    def _camera(self):
        return FakeCamera([_item("1000309")])

    # Slot zero is a valid explicit identity and must survive recovery unchanged.
    def test_a_pending_index_zero_recovers_to_final(self):
        pending_path = _write_pending(self.output_dir, series_index=0)
        camera = self._camera()
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(raw_path, self.output_dir / "DO1000309.RW2")
        self.assertEqual(camera.download_calls, 1)
        self.assertEqual(self._final()["series_index"], 0)

    # B: pending with positive series_index recovers to final unchanged
    def test_b_pending_positive_index_recovers_unchanged(self):
        pending_path = _write_pending(self.output_dir, series_index=7)
        camera = self._camera()
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(self._final()["series_index"], 7)

    # C: bare pending still produces bare final
    def test_c_bare_pending_produces_bare_final(self):
        pending_path = _write_pending(self.output_dir)
        camera = self._camera()
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertNotIn("series_index", self._final())

    # D: journal with series_index promotes through pending to final
    # preserving the exact index
    def test_d_journal_index_promotes_through_pending_to_final(self):
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",), series_index=4
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, size = recover_capture_journal(
            camera,
            output_dir=self.output_dir,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(journal_path.exists())
        self.assertFalse(list(self.output_dir.glob("*.pending.json")))
        self.assertEqual(self._final()["series_index"], 4)

    # E: bare journal still stays bare through recovery
    def test_e_bare_journal_stays_bare(self):
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        recover_capture_journal(camera, output_dir=self.output_dir)
        self.assertFalse(journal_path.exists())
        self.assertNotIn("series_index", self._final())

    # Matching explicit slot identity allows journal/pending reconciliation.
    def test_fg_journal_pending_same_index_reconciles(self):
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",), series_index=5
        )
        pending_path = _write_pending(self.output_dir, series_index=5)
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        item_id, raw_path, size = reconcile_journal_and_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertEqual(camera.download_calls, 1)
        self.assertFalse(journal_path.exists())
        self.assertFalse(pending_path.exists())
        self.assertEqual(self._final()["series_index"], 5)

    # Conflicting slot identities are rejected before camera or transfer work.
    def test_h_journal_pending_different_index_fails(self):
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",), series_index=1
        )
        pending_path = _write_pending(self.output_dir, series_index=2)
        before_journal = journal_path.read_bytes()
        before_pending = pending_path.read_bytes()
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "series_index"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(journal_path.read_bytes(), before_journal)
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(camera.download_calls, 0)

    # I: journal has series_index but pending lacks it -> mismatch
    def test_i_journal_index_pending_bare_fails(self):
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",), series_index=3
        )
        pending_path = _write_pending(self.output_dir)
        before_journal = journal_path.read_bytes()
        before_pending = pending_path.read_bytes()
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "series_index"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(journal_path.read_bytes(), before_journal)
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(camera.download_calls, 0)

    # J: pending has series_index but journal lacks it -> mismatch
    def test_j_pending_index_journal_bare_fails(self):
        journal_path = _write_journal(
            self.output_dir, baseline_item_ids=("1000298",)
        )
        pending_path = _write_pending(self.output_dir, series_index=3)
        before_journal = journal_path.read_bytes()
        before_pending = pending_path.read_bytes()
        camera = FakeCamera([_item("1000298"), _item("1000309")])
        with self.assertRaisesRegex(RuntimeError, "series_index"):
            reconcile_journal_and_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(journal_path.read_bytes(), before_journal)
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(camera.download_calls, 0)

    # Matching slot identity in pending and final allows idempotent cleanup only.
    def test_k_final_cleanup_same_index(self):
        _stage_raw(self.output_dir)
        final_path = _write_final(self.output_dir, series_index=6)
        pending_path = _write_pending(self.output_dir, series_index=6)
        before = final_path.read_bytes()
        camera = self._camera()
        item_id, raw_path, size = recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        self.assertEqual(item_id, "1000309")
        self.assertFalse(pending_path.exists())
        self.assertEqual(final_path.read_bytes(), before)
        self.assertEqual(camera.download_calls, 0)

    # L: pending + RAW + final different series_index: mismatch, preserve
    # RAW/final/pending, zero download
    def test_l_final_cleanup_different_index_fails(self):
        raw_path = _stage_raw(self.output_dir)
        final_path = _write_final(self.output_dir, series_index=6)
        pending_path = _write_pending(self.output_dir, series_index=7)
        before_raw = raw_path.read_bytes()
        before_final = final_path.read_bytes()
        before_pending = pending_path.read_bytes()
        camera = self._camera()
        with self.assertRaisesRegex(RuntimeError, "series_index"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(raw_path.read_bytes(), before_raw)
        self.assertEqual(final_path.read_bytes(), before_final)
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(camera.download_calls, 0)

    # M: final lacks series_index while pending has it -> mismatch
    def test_m_final_bare_pending_index_fails(self):
        raw_path = _stage_raw(self.output_dir)
        final_path = _write_final(self.output_dir)
        pending_path = _write_pending(self.output_dir, series_index=2)
        before_raw = raw_path.read_bytes()
        before_final = final_path.read_bytes()
        before_pending = pending_path.read_bytes()
        camera = self._camera()
        with self.assertRaisesRegex(RuntimeError, "series_index"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(raw_path.read_bytes(), before_raw)
        self.assertEqual(final_path.read_bytes(), before_final)
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(camera.download_calls, 0)

    # N: final has series_index while pending lacks it -> mismatch
    def test_n_final_index_pending_bare_fails(self):
        raw_path = _stage_raw(self.output_dir)
        final_path = _write_final(self.output_dir, series_index=2)
        pending_path = _write_pending(self.output_dir)
        before_raw = raw_path.read_bytes()
        before_final = final_path.read_bytes()
        before_pending = pending_path.read_bytes()
        camera = self._camera()
        with self.assertRaisesRegex(RuntimeError, "series_index"):
            recover_pending(
                camera,
                output_dir=self.output_dir,
                pending_path=pending_path,
            )
        self.assertEqual(raw_path.read_bytes(), before_raw)
        self.assertEqual(final_path.read_bytes(), before_final)
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(camera.download_calls, 0)

    # Series-slot identity and temporal-SNR group identity are independent
    # provenance dimensions and must both survive unchanged.
    def test_o_index_coexists_with_measurement_pair(self):
        pending_path = _write_pending(
            self.output_dir,
            measurement_id="measurement-1",
            snr_esample=3,
            series_index=9,
        )
        camera = self._camera()
        recover_pending(
            camera,
            output_dir=self.output_dir,
            pending_path=pending_path,
        )
        final = self._final()
        self.assertEqual(final["series_index"], 9)
        self.assertEqual(final["measurement_id"], "measurement-1")
        self.assertEqual(final["snr_esample"], 3)


@unittest.skipIf(inspect_recovery_directory is None, "tools not available")
class RecoveryDirectoryDispatchTests(unittest.TestCase):
    """Verify camera-free inspection and exact dispatch of recovery state."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output_dir = Path(self.tmp.name) / "output"
        self.output_dir.mkdir()

    def test_inspection_states_are_camera_free(self):
        self.assertIsNone(inspect_recovery_directory(self.output_dir))
        _write_journal(self.output_dir)
        self.assertEqual(inspect_recovery_directory(self.output_dir), ("journal", None))
        (self.output_dir / CAPTURE_JOURNAL_FILENAME).unlink()
        pending = _write_pending(self.output_dir)
        self.assertEqual(inspect_recovery_directory(self.output_dir), ("pending", pending))
        _write_journal(self.output_dir)
        self.assertEqual(inspect_recovery_directory(self.output_dir), ("reconcile", pending))

    def test_ambiguous_and_symlink_directories_are_rejected_unchanged(self):
        first = _write_pending(self.output_dir, raw_filename="A.RW2")
        second = _write_pending(self.output_dir, raw_filename="B.RW2")
        before = {path.name: path.read_bytes() for path in self.output_dir.iterdir()}
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(self.output_dir)
        self.assertEqual({path.name: path.read_bytes() for path in self.output_dir.iterdir()}, before)
        self.assertTrue(first.exists()); self.assertTrue(second.exists())
        _write_journal(self.output_dir)
        before = {path.name: path.read_bytes() for path in self.output_dir.iterdir()}
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(self.output_dir)
        self.assertEqual({path.name: path.read_bytes() for path in self.output_dir.iterdir()}, before)
        link = Path(self.tmp.name) / "link"
        try:
            link.symlink_to(self.output_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(link)

    def test_dispatches_exactly_one_delegate(self):
        camera = object()
        pending = self.output_dir / "frame.pending.json"
        cases = (("journal", None, "recover_capture_journal"), ("pending", pending, "recover_pending"), ("reconcile", pending, "reconcile_journal_and_pending"))
        for kind, path, target in cases:
            if kind in ("journal", "reconcile"):
                (self.output_dir / CAPTURE_JOURNAL_FILENAME).write_bytes(b"journal")
            if path is not None:
                path.write_bytes(b"pending")
            with mock.patch.object(recovery_module, "recover_capture_journal") as journal, mock.patch.object(recovery_module, "recover_pending") as pending_call, mock.patch.object(recovery_module, "reconcile_journal_and_pending") as reconcile:
                selected = {"recover_capture_journal": journal, "recover_pending": pending_call, "reconcile_journal_and_pending": reconcile}[target]
                selected.return_value = ("item", self.output_dir / "frame.RW2", 1)
                self.assertEqual(recover_directory(camera, output_dir=self.output_dir, selection=(kind, path), download_attempts=7), selected.return_value)
                selected.assert_called_once()
                self.assertEqual(selected.call_args.kwargs["download_attempts"], 7)
            for artifact in self.output_dir.iterdir():
                artifact.unlink()
        with mock.patch.object(recovery_module, "recover_pending") as delegate:
            self.assertIsNone(recover_directory(camera, output_dir=self.output_dir))
        delegate.assert_not_called()

    def test_transient_symlinks_are_rejected_without_reading_targets(self):
        external = Path(self.tmp.name) / "external.pending.json"
        external.write_bytes(b"external pending")
        pending_link = self.output_dir / "frame.pending.json"
        journal_external = Path(self.tmp.name) / "external.journal"
        journal_external.write_bytes(b"external journal")
        journal_link = self.output_dir / CAPTURE_JOURNAL_FILENAME
        try:
            pending_link.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        before = external.read_bytes()
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(self.output_dir)
        self.assertEqual(external.read_bytes(), before)
        pending_link.unlink()
        pending_link.symlink_to(Path(self.tmp.name) / "dangling.pending.json")
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(self.output_dir)
        pending_link.unlink()
        journal_link.symlink_to(journal_external)
        before = journal_external.read_bytes()
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(self.output_dir)
        self.assertEqual(journal_external.read_bytes(), before)
        journal_link.unlink()
        journal_link.symlink_to(Path(self.tmp.name) / "dangling.journal")
        with self.assertRaises(RuntimeError):
            inspect_recovery_directory(self.output_dir)

    def test_explicit_symlink_selection_stop_before_camera(self):
        external = Path(self.tmp.name) / "external.pending.json"
        external.write_bytes(b"external")
        link = self.output_dir / "frame.pending.json"
        try:
            link.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        with mock.patch.object(recovery_module, "recover_pending") as pending_call:
            with self.assertRaises(RuntimeError):
                recover_directory(object(), output_dir=self.output_dir, selection=("pending", link))
        pending_call.assert_not_called()
        _write_journal(self.output_dir)
        with mock.patch.object(recovery_module, "reconcile_journal_and_pending") as reconcile:
            with self.assertRaises(RuntimeError):
                recover_directory(object(), output_dir=self.output_dir, selection=("reconcile", link))
        reconcile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
