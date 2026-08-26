"""
Lumix G7 Vision — Acquisition workflows

Provides the package-level primitives used to perform one reliable camera
acquisition. The module coordinates setting verification, physical capture,
media discovery, RAW download, provenance staging/finalization, and the
temporary JPEG acquisition used to read focal length from EXIF metadata.

A central design rule is that an uncertain or already successful physical
capture is never repeated automatically. Network retries are limited to the
download stage, where retrying cannot create a second image.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import LumixCamera, PICTURE_QUALITY_VALUES, shutter_seconds as display_to_seconds
from .analysis.raw import RawFrame
from .errors import LumixCaptureUncertainError, LumixConnectionError, LumixError
from .roi import AnalysisRoi
from .sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    SidecarError,
    delete_capture_journal,
    delete_pending_provenance,
    write_capture_journal,
    write_pending_provenance,
    write_raw_sidecar,
)

CAM_RAW = "PANASONIC.COM_PN=CAM_RAW"


def current_settings(camera: LumixCamera) -> dict[str, object]:
    """Read the camera settings needed to verify an acquisition configuration.

    Returning one normalized dictionary keeps protocol-specific setting objects
    out of the higher-level workflow and makes requested-versus-observed checks
    explicit.
    """
    iso = camera.get_iso()
    aperture = camera.get_aperture()
    shutter = camera.get_shutter_speed()
    quality = camera.get_picture_quality()
    return {
        "iso": iso.iso,
        "iso_automatic": iso.automatic,
        "aperture": aperture.f_number,
        "shutter_display": shutter.display_value,
        "shutter_raw": shutter.raw_value,
        "shutter_seconds": shutter.seconds,
        "quality": quality.raw_value,
        "includes_raw": quality.includes_raw,
        "includes_jpeg": quality.includes_jpeg,
    }


def apply_settings(camera: LumixCamera, iso: int, aperture: str, shutter: str):
    """Apply exposure settings and verify them from the camera readback.

    Writing a setting is not treated as proof that the camera accepted it.
    Reading the values back immediately provides an independent confirmation
    before any scientific image is acquired.
    """
    camera.set_iso(iso)
    camera.set_aperture(aperture)
    camera.set_shutter_speed(shutter)
    applied = current_settings(camera)
    if applied["iso"] != iso or applied["iso_automatic"]:
        raise RuntimeError(f"ISO readback mismatch: {applied!r}")
    if applied["aperture"] != float(aperture):
        raise RuntimeError(f"aperture readback mismatch: {applied!r}")
    if applied["shutter_display"] != shutter:
        raise RuntimeError(f"shutter readback mismatch: {applied!r}")
    if not applied["includes_raw"] or not applied["includes_jpeg"]:
        raise RuntimeError(f"RAW+JPEG is not enabled: {applied!r}")
    return applied


def select_cam_raw(items, frame_number: int):
    """Return the single Panasonic ``CAM_RAW`` resource for a new frame.

    Media discovery can expose more than one resource for an item. Requiring
    exactly one RAW resource avoids silently choosing an ambiguous file.
    """
    candidates = [
        (item, resource)
        for item in items
        for resource in item.resources
        if any(
            part.strip() == CAM_RAW
            for part in resource.protocol_info.split(";")
        )
    ]
    if len(candidates) != 1:
        raise RuntimeError(
            f"FRAME {frame_number}: expected one CAM_RAW, found {len(candidates)}"
        )
    return candidates[0]


@dataclass(frozen=True)
class PendingDownload:
    """A captured item whose download failed after discovery.

    The capture already happened; only the transfer is missing. The
    identity is the real ContentDirectory one (``item_id``, CAM_RAW
    ``uri``) plus the expected local ``destination`` and the requested
    settings of that specific evaluation.
    """

    item_id: str
    uri: str
    destination: Path
    requested_iso: int
    requested_aperture: str
    requested_shutter: str

    def summary(self) -> str:
        return (
            f"CAPTURE SUCCEEDED iso={self.requested_iso} "
            f"aperture={self.requested_aperture} shutter={self.requested_shutter} "
            f"| DOWNLOAD FAILED | PENDING item_id={self.item_id} "
            f"uri={self.uri} destination={self.destination}"
        )


class PendingDownloadError(LumixConnectionError):
    """Report a failed download after the captured media was identified.

    This is deliberately different from an uncertain capture. Here the camera
    has already confirmed the capture and the corresponding media item has been
    discovered, so recovery must retry only the transfer and must never create
    another physical image.
    """

    def __init__(self, pending: PendingDownload, cause: LumixConnectionError):
        super().__init__("download_media", pending.summary(), cause=cause)
        self.pending = pending


def download_with_retries(
    camera: LumixCamera,
    resource,
    destination: Path,
    attempts: int,
) -> int:
    """Download a ``CAM_RAW`` resource, retrying only transfer failures.

    Retrying the HTTP transfer is safe because it does not trigger another
    camera exposure. A successful transfer is also checked against the number
    of bytes reported by the media client before it is accepted.
    """
    if attempts < 1:
        raise ValueError(
            f"download attempts must be at least 1, got {attempts}"
        )
    for attempt in range(1, attempts + 1):
        try:
            result = camera.download_media(resource.uri, destination)
        except LumixConnectionError as exc:
            print(
                f"DOWNLOAD_RETRY attempt={attempt}/{attempts} error={exc}",
                flush=True,
            )
            if attempt == attempts:
                raise
            time.sleep(2.0)
            continue
        size = destination.stat().st_size if destination.is_file() else 0
        if size <= 0 or size != result.bytes_transferred:
            raise RuntimeError(
                f"invalid download size file={size} transferred={result.bytes_transferred}"
            )
        return size


def download_pending_with_retries(
    camera: LumixCamera,
    resource,
    destination: Path,
    *,
    item_id: str,
    requested_iso: int,
    requested_aperture: str,
    requested_shutter: str,
    attempts: int = 3,
) -> int:
    """Download a known captured item and preserve recovery information on failure.

    After the final transfer attempt fails, the error carries a
    ``PendingDownload`` object containing enough identity and requested-setting
    information for later recovery without repeating the capture.
    """

    try:
        return download_with_retries(camera, resource, destination, attempts)
    except LumixConnectionError as exc:
        raise PendingDownloadError(
            PendingDownload(
                item_id=item_id,
                uri=resource.uri,
                destination=destination,
                requested_iso=requested_iso,
                requested_aperture=requested_aperture,
                requested_shutter=requested_shutter,
            ),
            exc,
        ) from exc


def capture_and_stage_download(
    camera: LumixCamera,
    *,
    output_dir: Path,
    baseline,
    host_timestamp: datetime,
    requested_iso: int,
    requested_aperture: str,
    requested_shutter: str,
    settle_seconds: float,
    source_roi: AnalysisRoi | None = None,
    measurement_id: str | None = None,
    snr_esample: int | None = None,
    series_index: int | None = None,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
    download_attempts: int = 3,
    frame_number: int = 1,
):
    """Perform one journal-protected capture and stage its RAW download.

    The capture journal is written before the physical exposure so an
    interruption cannot erase the fact that a capture may already have
    occurred. Once the new media item is identified, pending provenance replaces
    that early journal state and records the exact RAW that still needs to be
    transferred.

    Capture and download deliberately have different retry semantics. An
    uncertain capture leaves its journal in place and is never repeated
    automatically, because the camera may already have produced an image.
    Download failures may be retried safely because they operate on an already
    identified media resource.

    When present, ``series_index`` is durable provenance for the planned
    time-series slot and is carried from the journal into the pending record.
    """

    journal_path = Path(output_dir) / CAPTURE_JOURNAL_FILENAME
    requested_shutter_seconds = display_to_seconds(requested_shutter)
    if requested_shutter_seconds is None:
        raise RuntimeError(
            f"unsupported shutter display: {requested_shutter!r}"
        )
    write_capture_journal(
        journal_path,
        host_timestamp=host_timestamp,
        baseline_item_ids=[
            item.item_id for item in baseline if item.item_id is not None
        ],
        source_roi=source_roi,
        requested_iso=requested_iso,
        requested_aperture=float(requested_aperture),
        requested_shutter_seconds=requested_shutter_seconds,
        measurement_id=measurement_id,
        snr_esample=snr_esample,
        series_index=series_index,
    )
    try:
        camera.capture()
    except LumixCaptureUncertainError:
        raise
    except LumixError as exc:
        try:
            delete_capture_journal(journal_path)
        except SidecarError as cleanup_error:
            exc.add_note(f"capture journal cleanup failed: {cleanup_error}")
        raise
    time.sleep(settle_seconds)
    with camera.media_mode():
        new_items = camera.discover_new_media(
            baseline,
            poll_interval=poll_interval,
            discovery_timeout=discovery_timeout,
        )
        item, resource = select_cam_raw(new_items, frame_number)
        filename = Path(unquote(urlparse(resource.uri).path)).name
        if not filename.lower().endswith(".rw2"):
            raise RuntimeError(f"CAM_RAW URI is not RW2: {resource.uri}")
        destination = Path(output_dir) / filename
        pending_path = Path(output_dir) / f"{Path(filename).stem}.pending.json"
        sidecar_path = Path(output_dir) / f"{Path(filename).stem}.json"
        for existing in (destination, pending_path, sidecar_path):
            if existing.exists():
                raise RuntimeError(
                    f"refusing to overwrite existing file: {existing}"
                )
        write_pending_provenance(
            pending_path,
            item_id=item.item_id,
            raw_filename=filename,
            host_timestamp=host_timestamp,
            source_roi=source_roi,
            requested_iso=requested_iso,
            requested_aperture=float(requested_aperture),
            requested_shutter_seconds=requested_shutter_seconds,
            measurement_id=measurement_id,
            snr_esample=snr_esample,
            series_index=series_index,
        )
        delete_capture_journal(journal_path)
        size = download_pending_with_retries(
            camera,
            resource,
            destination,
            item_id=item.item_id,
            requested_iso=requested_iso,
            requested_aperture=requested_aperture,
            requested_shutter=requested_shutter,
            attempts=download_attempts,
        )
    return (
        item,
        resource,
        filename,
        destination,
        size,
        requested_shutter_seconds,
        new_items,
    )


def finalize_download_with_sidecar(
    frame: RawFrame,
    *,
    destination: Path,
    host_timestamp: datetime,
    roi: AnalysisRoi,
    requested_iso: int,
    requested_aperture: str,
    requested_shutter_seconds: float,
    measurement_id: str | None = None,
    snr_esample: int | None = None,
    series_index: int | None = None,
) -> None:
    """Finalize one downloaded RAW by writing its sidecar and clearing pending state.

    The sidecar is created before pending provenance is removed. This ordering
    is intentional: if sidecar creation fails, the RAW and its pending record
    remain together and can still be repaired safely later.
    """

    destination = Path(destination)
    write_raw_sidecar(
        destination.with_suffix(".json"),
        raw_filename=destination.name,
        host_timestamp=host_timestamp,
        roi=roi,
        focal_length_mm=frame.metadata.focal_length_mm,
        requested_iso=requested_iso,
        requested_aperture=float(requested_aperture),
        requested_shutter_seconds=requested_shutter_seconds,
        measurement_id=measurement_id,
        snr_esample=snr_esample,
        series_index=series_index,
    )
    delete_pending_provenance(destination.with_suffix(".pending.json"))


CAM_ORG = "PANASONIC.COM_PN=CAM_ORG"

# The focal-length probe needs only a JPEG because focal length is read from
# EXIF metadata. ``fine`` is the highest JPEG-only quality supported by the
# tested G7 and avoids creating an unnecessary RAW file for this temporary shot.
JPEG_ONLY_QUALITY = "fine"

_TEMP_PREFIX = "lumix_focal_probe_"


def _restore_picture_quality(
    camera: LumixCamera,
    raw_value: str,
    failing: BaseException | None = None,
) -> None:
    """Restore picture quality without hiding an earlier failure.

    If the probe itself succeeded, a restore failure is allowed to propagate.
    If another exception is already being handled, ``BaseException.add_note()``
    records the restore problem on that original exception instead. This keeps
    the primary cause visible while preserving useful diagnostic context.
    """
    try:
        camera.set_picture_quality(raw_value)
    except BaseException as restore_error:
        if failing is not None:
            failing.add_note(
                f"picture-quality restore to {raw_value!r} also failed: "
                f"{restore_error!r}"
            )
            return
        raise


@dataclass(frozen=True)
class FocalLengthMeasurement:
    """Describe the result of one focal-length probe.

    ``item_id`` identifies the exact JPEG created on the camera card. The probe
    does not delete remote media automatically, so a later, explicitly verified
    operation can decide whether that item should be removed.

    ``local_path`` is ``None`` when the JPEG was downloaded only to temporary
    storage. When the caller supplies a destination, it contains that retained
    path after a completely successful probe.
    """

    focal_length_mm: float
    item_id: str | None
    local_path: Path | None = None


def select_cam_jpeg(items):
    """Return the single Panasonic ``CAM_ORG`` JPEG among newly discovered media.

    Requiring exactly one matching resource prevents a missing or ambiguous JPEG
    from being silently accepted as the focal-length probe image.
    """
    candidates = [
        (item, resource)
        for item in items
        for resource in item.resources
        if any(
            part.strip() == CAM_ORG
            for part in resource.protocol_info.split(";")
        )
    ]
    if len(candidates) != 1:
        raise RuntimeError(
            f"FOCAL: expected one CAM_ORG JPEG among the new media, "
            f"found {len(candidates)}"
        )
    return candidates[0]


def measure_focal_length(
    camera: LumixCamera,
    *,
    destination: Path | None = None,
    download_attempts: int = 3,
    poll_interval: float = 2.0,
    discovery_timeout: float = 30.0,
) -> FocalLengthMeasurement:
    """Capture one temporary JPEG and read its EXIF focal length in millimetres.

    By default the JPEG is downloaded into temporary local storage and removed
    before the function returns. Supplying ``destination`` instead retains the
    JPEG at that exact caller-owned path, but only when the complete probe
    succeeds.

    The camera's previous picture quality is validated before any state change,
    temporarily switched to JPEG-only, and restored afterward even when the
    probe fails. The physical capture is performed exactly once. As elsewhere in
    this module, transfer retries are permitted but capture retries are not.

    The probe never deletes media from the camera card. The returned ``item_id``
    records which remote JPEG was created so deletion, if desired, can remain a
    separate and explicitly verified operation.
    """
    from lumix_g7.analysis.exif import focal_length_mm_from_jpeg

    # Validate the caller-owned path before changing camera state. If this
    # check fails, the camera remains completely untouched.
    if destination is not None:
        if not isinstance(destination, Path):
            raise TypeError("destination must be a Path or None")
        if destination.is_symlink():
            raise RuntimeError(f"refusing a symlinked destination: {destination}")
        if destination.exists():
            raise RuntimeError(f"refusing to overwrite existing destination: {destination}")
        if not destination.parent.is_dir():
            raise RuntimeError(
                f"destination parent missing or not a directory: {destination.parent}"
            )

    previous_quality = camera.get_picture_quality()
    if previous_quality.raw_value not in PICTURE_QUALITY_VALUES:
        raise RuntimeError(
            "previous picture quality is not restorable through "
            "set_picture_quality(); refusing to change the camera "
            f"(raw_value={previous_quality.raw_value!r}, supported="
            f"{sorted(PICTURE_QUALITY_VALUES)})"
        )
    temp_dir: str | None = None
    try:
        camera.set_picture_quality(JPEG_ONLY_QUALITY)

        with camera.media_mode():
            baseline = list(camera.get_media_list())

        capture = camera.capture()
        print(f"CAPTURE_ACCEPTED result={capture.result!r}", flush=True)
        time.sleep(3.0)

        with camera.media_mode():
            new_items = camera.discover_new_media(
                baseline,
                poll_interval=poll_interval,
                discovery_timeout=discovery_timeout,
            )
            item, resource = select_cam_jpeg(new_items)
            filename = Path(unquote(urlparse(resource.uri).path)).name
            if not filename.lower().endswith((".jpg", ".jpeg")):
                raise RuntimeError(f"CAM_ORG URI is not a JPEG: {resource.uri}")
            if destination is not None:
                download_destination = destination
            else:
                temp_dir = tempfile.mkdtemp(prefix=_TEMP_PREFIX)
                download_destination = Path(temp_dir) / filename
            download_with_retries(camera, resource, download_destination, download_attempts)

            focal_length_mm = focal_length_mm_from_jpeg(download_destination)
            if focal_length_mm is None:
                raise RuntimeError(
                    f"JPEG {download_destination} has no EXIF FocalLength; cannot "
                    f"measure the focal length"
                )
        measurement = FocalLengthMeasurement(
            focal_length_mm=focal_length_mm,
            item_id=item.item_id,
            local_path=destination if destination is not None else None,
        )
    except BaseException as body_error:
        # Local cleanup is best-effort: failure to remove a partial retained JPEG
        # must not hide the exception that actually caused the probe to fail.
        if destination is not None:
            try:
                Path(destination).unlink(missing_ok=True)
            except Exception:
                pass
        _restore_picture_quality(
            camera, previous_quality.raw_value, failing=body_error
        )
        raise
    else:
        try:
            _restore_picture_quality(camera, previous_quality.raw_value)
        except BaseException:
            # A retained JPEG is meaningful only when the whole probe, including
            # restoration of camera state, completes successfully.
            if destination is not None:
                try:
                    Path(destination).unlink(missing_ok=True)
                except Exception:
                    pass
            raise
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
    return measurement
