"""
Lumix G7 Vision — Acquisition recovery

Provides conservative recovery for interrupted RAW acquisitions. Recovery works
from durable provenance already written to disk and never repeats a physical
capture whose outcome may be uncertain.

The module distinguishes three transient states: an unresolved capture journal,
a pending RAW download, and the crash window in which both coexist. Recovery
either identifies the already captured media, resumes or validates its download,
and finalizes the RAW sidecar, or stops when provenance is ambiguous rather than
guessing.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import LumixCamera
from .acquisition import CAM_RAW, download_with_retries
from .analysis.raw import load_raw_frame
from .roi import AnalysisRoi, map_roi
from .sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    delete_capture_journal,
    delete_pending_provenance,
    read_capture_journal,
    read_pending_provenance,
    read_raw_sidecar,
    write_pending_provenance,
    write_raw_sidecar,
)


def _expected_roi(pending, frame) -> AnalysisRoi:
    """Reconstruct the RAW-mosaic ROI expected from pending provenance.

    A stored source ROI is mapped onto the decoded RAW dimensions in the same
    way as normal acquisition finalization. When no source ROI was specified,
    the full visible RAW area is the expected analysis region.
    """
    width = frame.metadata.visible_width
    height = frame.metadata.visible_height
    source_roi = pending["source_roi"]
    if source_roi is None:
        return AnalysisRoi(
            0,
            0,
            width,
            height,
            image_width=width,
            image_height=height,
        )
    return map_roi(AnalysisRoi.from_dict(source_roi), width, height)


def _final_pending_mismatch(final, pending, frame, expected_roi) -> str | None:
    """Return the first disagreement between final and pending provenance.

    Recovery requires exact agreement before deleting redundant transient
    provenance. Returning the first mismatch keeps the caller's error message
    specific without silently reconciling conflicting records.
    """
    if final["raw_filename"] != pending["raw_filename"]:
        return (
            f"raw_filename final={final['raw_filename']!r} "
            f"pending={pending['raw_filename']!r}"
        )
    if final["host_timestamp"] != pending["host_timestamp"]:
        return (
            f"host_timestamp final={final['host_timestamp']!r} "
            f"pending={pending['host_timestamp']!r}"
        )
    if final["host_unix_ms"] != pending["host_unix_ms"]:
        return (
            f"host_unix_ms final={final['host_unix_ms']!r} "
            f"pending={pending['host_unix_ms']!r}"
        )
    if final["requested"] != pending["requested"]:
        return (
            f"requested final={final['requested']!r} "
            f"pending={pending['requested']!r}"
        )
    final_id, final_sample = final.get("measurement_id"), final.get("snr_esample")
    pending_id, pending_sample = (
        pending.get("measurement_id"),
        pending.get("snr_esample"),
    )
    if (final_id, final_sample) != (pending_id, pending_sample):
        return (
            f"measurement pair final=({final_id!r}, {final_sample!r}) "
            f"pending=({pending_id!r}, {pending_sample!r})"
        )
    if final.get("series_index") != pending.get("series_index"):
        return (
            f"series_index final={final.get('series_index')!r} "
            f"pending={pending.get('series_index')!r}"
        )
    if final["roi"] != expected_roi.to_dict():
        return (
            f"roi final={final['roi']!r} expected={expected_roi.to_dict()!r}"
        )
    if final["focal_length_mm"] != frame.metadata.focal_length_mm:
        return (
            f"focal_length_mm final={final['focal_length_mm']!r} "
            f"raw={frame.metadata.focal_length_mm!r}"
        )
    return None


def _existing_real_file(path: Path, label: str) -> bool:
    """Check for a real regular file without accepting symlink indirection."""
    if path.is_symlink():
        raise RuntimeError(f"refusing a symlinked {label}: {path}")
    if not path.exists():
        return False
    if not path.is_file():
        raise RuntimeError(f"{label} is not a regular file: {path}")
    return True


def recover_pending(
    camera: LumixCamera,
    *,
    output_dir: Path,
    pending_path: Path,
    download_attempts: int = 3,
) -> tuple[str, Path, int]:
    """Recover one RAW whose capture is known but whose finalization is pending.

    The pending sidecar is authoritative for media identity. Its camera
    ``item_id`` and RAW filename must match exactly; recovery never infers a
    different file and never calls ``capture()``.

    Three local states are supported safely: a missing RAW is downloaded from
    the identified camera item, an existing RAW is finalized without another
    transfer, and an existing RAW plus final sidecar is accepted only after the
    final provenance is verified against both the pending record and the decoded
    RAW.

    Pending provenance is removed only after a valid final sidecar exists. If a
    capture journal is still present, reconciliation must resolve that earlier
    provenance boundary first.
    """
    output_dir = _require_real_output_dir(output_dir)
    pending_path = _require_real_pending(output_dir, pending_path)
    pending = read_pending_provenance(pending_path)
    raw_filename = pending["raw_filename"]
    destination = output_dir / raw_filename
    final_path = destination.with_suffix(".json")
    destination_exists = _existing_real_file(destination, "RAW destination")
    final_exists = _existing_real_file(final_path, "final sidecar")

    if (output_dir / CAPTURE_JOURNAL_FILENAME).exists():
        raise RuntimeError(
            f"capture journal unresolved at {output_dir / CAPTURE_JOURNAL_FILENAME}: "
            f"stop, preserve journal and pending; reconcile journal + "
            f"pending before direct pending recovery"
        )
    if final_exists:
        if not destination_exists:
            raise RuntimeError(
                f"final sidecar exists at {final_path} but its RAW "
                f"{destination} is missing: the final ROI/focal cannot "
                f"be validated; stop, preserve both, never download "
                f"under an existing final sidecar"
            )
        final = read_raw_sidecar(final_path)
        frame = load_raw_frame(destination)
        mismatch = _final_pending_mismatch(
            final, pending, frame, _expected_roi(pending, frame)
        )
        if mismatch is not None:
            raise RuntimeError(
                f"pending/final provenance mismatch on {mismatch}: "
                f"stop, preserve RAW, final sidecar and pending "
                f"byte-for-byte, no camera work"
            )
        delete_pending_provenance(pending_path)
        return pending["item_id"], destination, destination.stat().st_size

    if destination_exists:
        size = destination.stat().st_size
    else:
        with camera.media_mode():
            listing = camera.get_media_list()
        candidates = []
        for item in listing:
            for resource in item.resources:
                if item.item_id != pending["item_id"]:
                    continue
                if not any(
                    part.strip() == CAM_RAW
                    for part in resource.protocol_info.split(";")
                ):
                    continue
                candidates.append((item, resource))
        if len(candidates) != 1:
            raise RuntimeError(
                f"expected exactly one CAM_RAW for pending item_id="
                f"{pending['item_id']!r}, found {len(candidates)}"
            )
        _, resource = candidates[0]
        filename = Path(unquote(urlparse(resource.uri).path)).name
        if filename != pending["raw_filename"]:
            raise RuntimeError(
                f"camera CAM_RAW filename {filename!r} does not match "
                f"pending raw_filename {pending['raw_filename']!r}: "
                f"pending remains, no download"
            )
        size = download_with_retries(
            camera, resource, destination, download_attempts
        )

    frame = load_raw_frame(destination)
    write_raw_sidecar(
        final_path,
        raw_filename=pending["raw_filename"],
        host_timestamp=datetime.fromisoformat(pending["host_timestamp"]),
        roi=_expected_roi(pending, frame),
        focal_length_mm=frame.metadata.focal_length_mm,
        requested_iso=pending["requested"]["iso"],
        requested_aperture=pending["requested"]["aperture"],
        requested_shutter_seconds=pending["requested"]["shutter_seconds"],
        measurement_id=pending.get("measurement_id"),
        snr_esample=pending.get("snr_esample"),
        series_index=pending.get("series_index"),
    )
    delete_pending_provenance(pending_path)
    return pending["item_id"], destination, size


def reconcile_journal_and_pending(
    camera: LumixCamera,
    *,
    output_dir: Path,
    pending_path: Path,
    download_attempts: int = 3,
) -> tuple[str, Path, int]:
    """Reconcile the crash window in which journal and pending both exist.

    Once pending provenance exists, media discovery has already established the
    captured item's identity. The earlier journal is therefore redundant, but it
    is deleted only after all provenance fields shared by the two records agree
    exactly.

    A mismatch stops recovery rather than choosing one record heuristically.
    After successful reconciliation, normal pending recovery continues without
    any new physical capture.
    """
    if not output_dir.is_dir():
        raise RuntimeError(f"output directory missing: {output_dir}")
    journal_path = output_dir / CAPTURE_JOURNAL_FILENAME
    if not journal_path.exists():
        raise RuntimeError(f"capture journal missing: {journal_path}")
    journal = read_capture_journal(journal_path)
    pending = read_pending_provenance(pending_path)
    pendings = sorted(output_dir.glob("*.pending.json"))
    if len(pendings) != 1 or (
        Path(pendings[0]).resolve() != Path(pending_path).resolve()
    ):
        raise RuntimeError(
            f"expected exactly one pending with the journal, found "
            f"{len(pendings)}: stop, preserve journal and pending(s), "
            f"no heuristic selection"
        )
    for name in ("host_timestamp", "host_unix_ms", "requested", "source_roi"):
        if journal[name] != pending[name]:
            raise RuntimeError(
                f"journal/pending provenance mismatch on {name}: "
                f"journal={journal[name]!r} pending={pending[name]!r}: "
                f"stop, preserve both, no camera work"
            )
    journal_id, journal_sample = (
        journal.get("measurement_id"),
        journal.get("snr_esample"),
    )
    pending_id, pending_sample = (
        pending.get("measurement_id"),
        pending.get("snr_esample"),
    )
    if (journal_id, journal_sample) != (pending_id, pending_sample):
        raise RuntimeError(
            f"journal/pending measurement mismatch: "
            f"journal=({journal_id!r}, {journal_sample!r}) "
            f"pending=({pending_id!r}, {pending_sample!r}): "
            f"stop, preserve both, no camera work"
        )
    if journal.get("series_index") != pending.get("series_index"):
        raise RuntimeError(
            f"journal/pending series_index mismatch: "
            f"journal={journal.get('series_index')!r} "
            f"pending={pending.get('series_index')!r}: "
            f"stop, preserve both, no camera work"
        )
    delete_capture_journal(journal_path)
    return recover_pending(
        camera,
        output_dir=output_dir,
        pending_path=pending_path,
        download_attempts=download_attempts,
    )


def recover_capture_journal(
    camera: LumixCamera,
    *,
    output_dir: Path,
    download_attempts: int = 3,
) -> tuple[str, Path, int]:
    """Resolve a capture journal left before media discovery completed.

    The journal records the ContentDirectory identities that existed before the
    uncertain capture. Recovery compares that baseline with the current camera
    listing and proceeds only when exactly one new ``CAM_RAW`` resource can be
    identified.

    The original journal provenance is then promoted to normal pending
    provenance and recovery continues through ``recover_pending()``. No capture
    is repeated. While a journal remains unresolved, additional software or
    manual captures must be avoided because they would make media identity
    ambiguous.

    If pending provenance already exists, this function stops before camera work
    and leaves reconciliation to ``reconcile_journal_and_pending()``.
    """
    if not output_dir.is_dir():
        raise RuntimeError(f"output directory missing: {output_dir}")
    journal_path = output_dir / CAPTURE_JOURNAL_FILENAME
    journal = read_capture_journal(journal_path)

    pendings = sorted(output_dir.glob("*.pending.json"))
    if pendings:
        raise RuntimeError(
            f"pending provenance already exists in {output_dir}: "
            f"{', '.join(path.name for path in pendings)}; "
            f"stop, preserve journal and pending; reconcile journal + "
            f"pending before journal-only recovery"
        )

    baseline = set(journal["baseline_item_ids"])
    with camera.media_mode():
        listing = camera.get_media_list()
    candidates = [
        (item, resource)
        for item in listing
        for resource in item.resources
        if item.item_id not in baseline
        and any(
            part.strip() == CAM_RAW
            for part in resource.protocol_info.split(";")
        )
    ]
    if len(candidates) != 1:
        raise RuntimeError(
            f"expected exactly one new CAM_RAW outside the journal "
            f"baseline, found {len(candidates)}: "
            f"journal remains unresolved, no pending created"
        )
    item, resource = candidates[0]
    raw_filename = Path(unquote(urlparse(resource.uri).path)).name
    if not raw_filename.lower().endswith(".rw2"):
        raise RuntimeError(
            f"candidate CAM_RAW URI is not a plain .RW2 filename: "
            f"{raw_filename!r}"
        )
    destination = output_dir / raw_filename
    pending_path = output_dir / f"{Path(raw_filename).stem}.pending.json"
    final_path = output_dir / f"{Path(raw_filename).stem}.json"
    for path, label in (
        (destination, "RAW"),
        (pending_path, "pending"),
        (final_path, "final sidecar"),
    ):
        if path.exists():
            raise RuntimeError(
                f"promotion collision: {label} already exists at {path}: "
                f"stop, leave journal unresolved, overwrite nothing"
            )

    source_roi = journal["source_roi"]
    if source_roi is not None:
        source_roi = AnalysisRoi.from_dict(source_roi)
    write_pending_provenance(
        pending_path,
        item_id=item.item_id,
        raw_filename=raw_filename,
        host_timestamp=datetime.fromisoformat(journal["host_timestamp"]),
        source_roi=source_roi,
        requested_iso=journal["requested"]["iso"],
        requested_aperture=journal["requested"]["aperture"],
        requested_shutter_seconds=journal["requested"]["shutter_seconds"],
        measurement_id=journal.get("measurement_id"),
        snr_esample=journal.get("snr_esample"),
        series_index=journal.get("series_index"),
    )
    delete_capture_journal(journal_path)
    return recover_pending(
        camera,
        output_dir=output_dir,
        pending_path=pending_path,
        download_attempts=download_attempts,
    )


def _require_real_output_dir(output_dir: Path) -> Path:
    output_dir = Path(output_dir)
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise RuntimeError(
            f"output directory missing or a symlink: {output_dir}"
        )
    return output_dir


def _require_real_journal(output_dir: Path) -> Path:
    path = output_dir / CAPTURE_JOURNAL_FILENAME
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(
            f"capture journal missing, non-file, or a symlink: {path}"
        )
    return path


def _require_real_pending(output_dir: Path, pending_path) -> Path:
    try:
        path = Path(pending_path)
    except TypeError as exc:
        raise RuntimeError(f"invalid pending path: {pending_path!r}") from exc
    if not path.name.endswith(".pending.json"):
        raise RuntimeError(f"pending path has invalid filename: {path}")
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"pending missing, non-file, or a symlink: {path}")
    if path.resolve().parent != output_dir.resolve():
        raise RuntimeError(
            f"pending must be directly inside {output_dir}: {path}"
        )
    return path


def inspect_recovery_directory(
    output_dir: Path,
) -> tuple[str, Path | None] | None:
    """Inspect a directory and classify its recoverable transient state.

    The function is read-only. It accepts at most one pending sidecar because
    multiple pending acquisitions would make automatic selection ambiguous.
    """
    output_dir = _require_real_output_dir(output_dir)
    journal_path = output_dir / CAPTURE_JOURNAL_FILENAME
    if journal_path.is_symlink():
        raise RuntimeError(
            f"capture journal missing, non-file, or a symlink: {journal_path}"
        )
    journal_exists = journal_path.exists()
    if journal_exists:
        _require_real_journal(output_dir)
    pendings = sorted(output_dir.glob("*.pending.json"))
    for path in pendings:
        _require_real_pending(output_dir, path)
    if len(pendings) > 1:
        raise RuntimeError(
            f"ambiguous: {len(pendings)} *.pending.json files in "
            f"{output_dir}; stop, preserve all artifacts"
        )
    if journal_exists:
        if pendings:
            return "reconcile", pendings[0]
        return "journal", None
    if pendings:
        return "pending", pendings[0]
    return None


def recover_directory(
    camera,
    *,
    output_dir: Path,
    selection: tuple[str, Path | None] | None = None,
    download_attempts: int = 3,
) -> tuple[str, Path, int] | None:
    """Dispatch one unambiguous transient state to the appropriate recovery path.

    Callers may provide a previously inspected selection or let this function
    inspect the directory itself. The dispatcher does not introduce additional
    recovery logic; it routes to the journal, pending, or reconciliation
    primitive that owns that state.
    """
    output_dir = _require_real_output_dir(output_dir)
    if selection is None:
        selection = inspect_recovery_directory(output_dir)
    if selection is None:
        return None
    if not isinstance(selection, tuple) or len(selection) != 2:
        raise RuntimeError(f"invalid recovery selection: {selection!r}")
    kind, pending_path = selection
    if kind == "journal" and pending_path is None:
        _require_real_journal(output_dir)
        return recover_capture_journal(
            camera,
            output_dir=output_dir,
            download_attempts=download_attempts,
        )
    if kind == "pending" and pending_path is not None:
        pending_path = _require_real_pending(output_dir, pending_path)
        return recover_pending(
            camera,
            output_dir=output_dir,
            pending_path=pending_path,
            download_attempts=download_attempts,
        )
    if kind == "reconcile" and pending_path is not None:
        _require_real_journal(output_dir)
        pending_path = _require_real_pending(output_dir, pending_path)
        return reconcile_journal_and_pending(
            camera,
            output_dir=output_dir,
            pending_path=pending_path,
            download_attempts=download_attempts,
        )
    raise RuntimeError(f"invalid recovery selection: {selection!r}")
