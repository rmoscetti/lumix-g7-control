"""
Lumix G7 Vision — Per-RAW provenance sidecars

Defines the JSON provenance written around each RAW acquisition. Three related
artifacts are used at different stages of the workflow: a capture journal before
media discovery, pending provenance after a captured media item has been
identified, and a final sidecar once the RAW is available locally.

These files record acquisition provenance rather than scientific results.
Exposure metrics, sharpness, SNR, and other analysis outputs are intentionally
kept elsewhere. Each provenance stage stores only information that is known
authoritatively at that point in the acquisition.

Path validation and atomic writes are enforced here because provenance must
never overwrite the RAW it describes or leave a partially written JSON file.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from lumix_g7.roi import AnalysisRoi

SIDECAR_SCHEMA_VERSION = 1
PENDING_SCHEMA_VERSION = 1
CAPTURE_JOURNAL_VERSION = 1

# The capture journal has a unique fixed name and deliberately does not look
# like a RAW, final sidecar, or pending sidecar. This keeps its pre-discovery
# meaning unambiguous during recovery.
CAPTURE_JOURNAL_FILENAME = "capture_journal.journal"

_ISO_MS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}(?:[+-]\d{2}:\d{2}|Z)$"
)


class SidecarError(RuntimeError):
    """Report malformed, unsafe, or internally inconsistent provenance."""


def _iso_ms(value: datetime) -> str:
    if value.tzinfo is None:
        raise SidecarError("host_timestamp must be timezone-aware")
    return value.isoformat(timespec="milliseconds")


def _unix_ms(value: datetime) -> int:
    if value.tzinfo is None:
        raise SidecarError("host_timestamp must be timezone-aware")
    return int(value.timestamp() * 1000)


def _number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _check_raw_filename(raw_filename: Any) -> None:
    """Require a plain ``.RW2`` filename rather than an arbitrary path.

    Provenance stores file identity, not filesystem navigation. Rejecting path
    separators here prevents a malformed filename from escaping the directory
    chosen by the caller.
    """
    if not isinstance(raw_filename, str) or not raw_filename:
        raise SidecarError("raw_filename must be a non-empty string")
    if (
        "/" in raw_filename
        or "\\" in raw_filename
        or raw_filename in (".", "..")
    ):
        raise SidecarError(
            f"raw_filename must be a plain filename, got {raw_filename!r}"
        )
    if not raw_filename.lower().endswith(".rw2"):
        raise SidecarError(
            f"raw_filename must be a .RW2 filename, got {raw_filename!r}"
        )
    if not raw_filename[:-4]:
        raise SidecarError(
            f"raw_filename must have a non-empty stem, got {raw_filename!r}"
        )


def _check_final_path(path: Path, raw_filename: str) -> None:
    expected = Path(raw_filename).stem + ".json"
    if Path(path).name != expected:
        raise SidecarError(
            f"final sidecar path must be {expected!r}, got {Path(path).name!r}"
        )


def _check_pending_path(path: Path, raw_filename: str) -> None:
    expected = Path(raw_filename).stem + ".pending.json"
    if Path(path).name != expected:
        raise SidecarError(
            f"pending path must be {expected!r}, got {Path(path).name!r}"
        )


def _precheck_final_path(path: Path) -> None:
    name = Path(path).name
    if not name.endswith(".json") or name.endswith(".pending.json"):
        raise SidecarError(
            f"final sidecar path must match <raw_stem>.json: {name!r}"
        )
    if len(name) <= len(".json"):
        raise SidecarError(
            f"final sidecar path must have a non-empty stem: {name!r}"
        )


def _precheck_pending_path(path: Path) -> None:
    name = Path(path).name
    if not name.endswith(".pending.json"):
        raise SidecarError(
            f"pending path must match <raw_stem>.pending.json: {name!r}"
        )
    if len(name) <= len(".pending.json"):
        raise SidecarError(
            f"pending path must have a non-empty stem: {name!r}"
        )


def _timestamp_block(host_timestamp: Any) -> dict[str, Any]:
    if not isinstance(host_timestamp, datetime):
        raise SidecarError("host_timestamp must be a datetime")
    if host_timestamp.tzinfo is None:
        raise SidecarError("host_timestamp must be timezone-aware")
    return {
        "host_timestamp": _iso_ms(host_timestamp),
        "host_unix_ms": _unix_ms(host_timestamp),
    }


def _requested_block(iso: Any, aperture: Any, shutter_seconds: Any) -> dict[str, Any]:
    if not isinstance(iso, int) or isinstance(iso, bool) or iso <= 0:
        raise SidecarError("requested iso must be a positive integer")
    if not _number(aperture) or aperture <= 0:
        raise SidecarError("requested aperture must be a finite positive number")
    if not _number(shutter_seconds) or shutter_seconds <= 0:
        raise SidecarError(
            "requested shutter_seconds must be a finite positive number"
        )
    return {
        "iso": iso,
        "aperture": float(aperture),
        "shutter_seconds": float(shutter_seconds),
    }


def _measurement_pair(
    measurement_id: Any, snr_esample: Any
) -> dict[str, Any]:
    """Serialize measurement identity only when both required fields are valid.

    ``measurement_id`` and ``snr_esample`` form one provenance unit: storing
    only one of them would describe an incomplete measurement group.
    """
    if measurement_id is None and snr_esample is None:
        return {}
    if measurement_id is None or snr_esample is None:
        raise SidecarError(
            "measurement_id and snr_esample must be provided together"
        )
    if not isinstance(measurement_id, str) or not measurement_id:
        raise SidecarError("measurement_id must be a non-empty string")
    if not isinstance(snr_esample, int) or isinstance(snr_esample, bool):
        raise SidecarError("snr_esample must be an integer")
    if snr_esample < 2:
        raise SidecarError("snr_esample must be at least 2")
    return {
        "measurement_id": measurement_id,
        "snr_esample": snr_esample,
    }


def _check_series_index(value: Any) -> int:
    """Validate an explicit non-negative time-series slot index."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SidecarError("series_index must be an integer >= 0")
    return value


def _series_index_block(value: Any) -> dict[str, int]:
    """Omit optional slot identity entirely when no series index exists.

    An absent key means "this artifact is not assigned to a definitive series
    slot"; JSON ``null`` is deliberately not used as a second representation of
    the same state.
    """
    if value is None:
        return {}
    return {"series_index": _check_series_index(value)}


def _validate_series_index(payload: dict[str, Any]) -> None:
    """Validate optional series-slot identity using the same absent/present rule.

    An explicit JSON ``null`` is invalid because omission already has a precise
    meaning in the provenance schema.
    """
    if "series_index" not in payload:
        return
    _check_series_index(payload["series_index"])


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON through a sibling temporary file and replace atomically.

    The target is replaced only after a complete JSON document has been written,
    reducing the chance that interruption leaves a truncated provenance file.
    ``allow_nan=False`` also prevents non-standard JSON numeric values from
    entering durable metadata.
    """
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.flush()
        os.replace(tmp, path)
    except (OSError, ValueError) as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise SidecarError(f"failed to write {path}: {exc}") from exc


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SidecarError(f"failed to read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SidecarError(f"{path} does not contain a JSON object")
    return payload


def _parse_timestamp(payload: dict[str, Any], name: str) -> datetime:
    value = payload.get(name)
    if not isinstance(value, str):
        raise SidecarError(f"{name} must be an ISO 8601 string")
    if _ISO_MS_RE.match(value) is None:
        raise SidecarError(
            f"{name} must be ISO 8601 with exactly 3 fractional digits "
            f"and a timezone offset: {value!r}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise SidecarError(f"{name} is not a valid ISO 8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise SidecarError(f"{name} must be timezone-aware")
    if parsed.microsecond % 1000 != 0:
        raise SidecarError(f"{name} must use millisecond precision")
    return parsed


def _validate_timestamp_block(payload: dict[str, Any]) -> None:
    parsed = _parse_timestamp(payload, "host_timestamp")
    unix_ms = payload.get("host_unix_ms")
    if not isinstance(unix_ms, int) or isinstance(unix_ms, bool):
        raise SidecarError("host_unix_ms must be an integer")
    if _unix_ms(parsed) != unix_ms:
        raise SidecarError(
            "host_unix_ms is inconsistent with host_timestamp "
            f"({_unix_ms(parsed)} != {unix_ms})"
        )


def _validate_requested(payload: dict[str, Any]) -> None:
    requested = payload.get("requested")
    if not isinstance(requested, dict):
        raise SidecarError("requested must be an object")
    for name in ("iso", "aperture", "shutter_seconds"):
        if name not in requested:
            raise SidecarError(f"requested.{name} is missing")
    iso = requested["iso"]
    if not isinstance(iso, int) or isinstance(iso, bool) or iso <= 0:
        raise SidecarError("requested.iso must be a positive integer")
    aperture = requested["aperture"]
    if not _number(aperture) or aperture <= 0:
        raise SidecarError("requested.aperture must be a finite positive number")
    shutter_seconds = requested["shutter_seconds"]
    if not _number(shutter_seconds) or shutter_seconds <= 0:
        raise SidecarError(
            "requested.shutter_seconds must be a finite positive number"
        )


def _validate_measurement(payload: dict[str, Any]) -> None:
    """Require measurement provenance to be either complete or absent."""
    has_id = "measurement_id" in payload
    has_sample = "snr_esample" in payload
    if not has_id and not has_sample:
        return
    if has_id != has_sample:
        raise SidecarError(
            "measurement_id and snr_esample must be present together"
        )
    if payload["measurement_id"] is None or payload["snr_esample"] is None:
        raise SidecarError(
            "measurement_id and snr_esample must be non-null when present"
        )
    _measurement_pair(payload["measurement_id"], payload["snr_esample"])


def _validate_roi_block(roi_block: Any, label: str) -> None:
    """Validate a serialized ROI against its own pixel geometry.

    Sidecars store both pixel and normalized coordinates. Reconstructing the ROI
    and checking both representations agree prevents contradictory geometry
    from being accepted as valid provenance.
    """
    if not isinstance(roi_block, dict):
        raise SidecarError(f"{label} must be an object or null")
    for name in (
        "image_width",
        "image_height",
        "left",
        "top",
        "right",
        "bottom",
    ):
        if name not in roi_block:
            raise SidecarError(f"{label}.{name} is missing")
        value = roi_block[name]
        if not isinstance(value, int) or isinstance(value, bool):
            raise SidecarError(f"{label}.{name} must be an integer")
    for name in ("left_norm", "top_norm", "right_norm", "bottom_norm"):
        if name not in roi_block:
            raise SidecarError(f"{label}.{name} is missing")
        if not _number(roi_block[name]):
            raise SidecarError(f"{label}.{name} must be a finite number")
    try:
        roi = AnalysisRoi.from_dict(roi_block)
    except (KeyError, TypeError, ValueError) as exc:
        raise SidecarError(
            f"{label} cannot be reconstructed: {exc}"
        ) from exc
    checks = (
        ("left_norm", roi.left_norm, roi.left, roi.image_width),
        ("top_norm", roi.top_norm, roi.top, roi.image_height),
        ("right_norm", roi.right_norm, roi.right, roi.image_width),
        ("bottom_norm", roi.bottom_norm, roi.bottom, roi.image_height),
    )
    for name, norm, pixel, dimension in checks:
        expected = pixel / dimension
        if abs(float(roi_block[name]) - expected) > 1e-9:
            raise SidecarError(
                f"{label}.{name} is inconsistent with the pixel geometry "
                f"({roi_block[name]} != {expected})"
            )


def write_raw_sidecar(
    path: Path,
    *,
    raw_filename: str,
    host_timestamp: datetime,
    roi: AnalysisRoi,
    focal_length_mm: float | None,
    requested_iso: int,
    requested_aperture: float,
    requested_shutter_seconds: float,
    measurement_id: str | None = None,
    snr_esample: int | None = None,
    series_index: int | None = None,
) -> None:
    """Write the final provenance sidecar for one locally available RAW.

    The final sidecar records the original capture time, requested exposure
    settings, concrete RAW-mosaic ROI, focal length read from the RAW, and
    optional measurement or series identity. Scientific measurements are not
    stored here.

    The sidecar filename must correspond exactly to ``raw_filename`` and is
    validated before any filesystem write. Optional fields are omitted when
    they do not apply rather than serialized as ambiguous null values.
    """
    _check_raw_filename(raw_filename)
    _check_final_path(path, raw_filename)
    if not isinstance(roi, AnalysisRoi):
        raise SidecarError("roi must be an AnalysisRoi")
    if focal_length_mm is not None and (
        not _number(focal_length_mm) or focal_length_mm <= 0
    ):
        raise SidecarError(
            "focal_length_mm must be null or a finite positive number"
        )
    payload: dict[str, Any] = {
        "schema_version": SIDECAR_SCHEMA_VERSION,
        "raw_filename": raw_filename,
    }
    payload.update(_timestamp_block(host_timestamp))
    payload["focal_length_mm"] = (
        None if focal_length_mm is None else float(focal_length_mm)
    )
    payload.update(_measurement_pair(measurement_id, snr_esample))
    payload.update(_series_index_block(series_index))
    payload["roi"] = roi.to_dict()
    payload["requested"] = _requested_block(
        requested_iso, requested_aperture, requested_shutter_seconds
    )
    _atomic_write(path, payload)


def read_raw_sidecar(path: Path) -> dict[str, Any]:
    """Read a final sidecar and validate its schema and internal consistency."""
    _precheck_final_path(path)
    payload = _load_json(path)
    if payload.get("schema_version") != SIDECAR_SCHEMA_VERSION:
        raise SidecarError(
            f"unsupported schema_version: {payload.get('schema_version')!r}"
        )
    for name in ("raw_filename", "host_timestamp", "host_unix_ms", "roi"):
        if name not in payload:
            raise SidecarError(f"sidecar is missing {name}")
    if "focal_length_mm" not in payload:
        raise SidecarError("sidecar is missing focal_length_mm")
    raw_filename = payload["raw_filename"]
    _check_raw_filename(raw_filename)
    _check_final_path(path, raw_filename)
    _validate_timestamp_block(payload)
    focal = payload["focal_length_mm"]
    if focal is not None and (not _number(focal) or focal <= 0):
        raise SidecarError(
            "focal_length_mm must be null or a finite positive number"
        )
    _validate_roi_block(payload["roi"], "roi")
    _validate_requested(payload)
    _validate_measurement(payload)
    _validate_series_index(payload)
    return payload


def set_sidecar_measurement(
    path: Path, measurement_id: str, snr_esample: int
) -> None:
    """Assign measurement-group provenance without altering other sidecar data.

    Repeating the same assignment is idempotent. A different existing
    measurement identity is never replaced silently, and series-slot identity
    remains independent of measurement grouping.
    """
    _measurement_pair(measurement_id, snr_esample)
    payload = read_raw_sidecar(path)
    existing_id = payload.get("measurement_id")
    existing_sample = payload.get("snr_esample")
    if existing_id is not None or existing_sample is not None:
        if (existing_id, existing_sample) != (measurement_id, snr_esample):
            raise SidecarError(
                "sidecar already carries a different measurement "
                f"({existing_id!r}, {existing_sample!r})"
            )
        return
    payload["measurement_id"] = measurement_id
    payload["snr_esample"] = snr_esample
    _atomic_write(path, payload)


def write_pending_provenance(
    path: Path,
    *,
    item_id: str,
    raw_filename: str,
    host_timestamp: datetime,
    source_roi: AnalysisRoi | None = None,
    requested_iso: int,
    requested_aperture: float,
    requested_shutter_seconds: float,
    measurement_id: str | None = None,
    snr_esample: int | None = None,
    series_index: int | None = None,
) -> None:
    """Write provenance for a captured RAW that has not been fully finalized.

    Pending provenance is created after media discovery has established the
    camera ``item_id`` and RAW filename but before the RAW is guaranteed to
    exist locally. It therefore stores only information already known at that
    stage.

    ``source_roi`` may still need to be mapped onto the decoded RAW geometry,
    and focal length is intentionally absent because RAW metadata are not yet
    authoritative. The pending filename is validated before any write occurs.
    """
    _check_raw_filename(raw_filename)
    _check_pending_path(path, raw_filename)
    if not isinstance(item_id, str) or not item_id:
        raise SidecarError("item_id must be a non-empty string")
    if source_roi is not None and not isinstance(source_roi, AnalysisRoi):
        raise SidecarError("source_roi must be an AnalysisRoi or None")
    payload: dict[str, Any] = {
        "pending_version": PENDING_SCHEMA_VERSION,
        "item_id": item_id,
        "raw_filename": raw_filename,
    }
    payload.update(_timestamp_block(host_timestamp))
    payload["source_roi"] = (
        None if source_roi is None else source_roi.to_dict()
    )
    payload["requested"] = _requested_block(
        requested_iso, requested_aperture, requested_shutter_seconds
    )
    payload.update(_measurement_pair(measurement_id, snr_esample))
    payload.update(_series_index_block(series_index))
    _atomic_write(path, payload)


def read_pending_provenance(path: Path) -> dict[str, Any]:
    """Read and validate pending provenance without treating it as final state."""
    _precheck_pending_path(path)
    payload = _load_json(path)
    if payload.get("pending_version") != PENDING_SCHEMA_VERSION:
        raise SidecarError(
            f"unsupported pending_version: {payload.get('pending_version')!r}"
        )
    for forbidden in ("schema_version", "roi", "focal_length_mm"):
        if forbidden in payload:
            raise SidecarError(
                f"pending provenance must not contain {forbidden!r}"
            )
    for name in ("item_id", "raw_filename", "host_timestamp", "host_unix_ms"):
        if name not in payload:
            raise SidecarError(f"pending provenance is missing {name}")
    if "source_roi" not in payload:
        raise SidecarError("pending provenance is missing source_roi")
    item_id = payload["item_id"]
    if not isinstance(item_id, str) or not item_id:
        raise SidecarError("item_id must be a non-empty string")
    raw_filename = payload["raw_filename"]
    _check_raw_filename(raw_filename)
    _check_pending_path(path, raw_filename)
    _validate_timestamp_block(payload)
    source_roi = payload["source_roi"]
    if source_roi is not None:
        _validate_roi_block(source_roi, "source_roi")
    _validate_requested(payload)
    _validate_measurement(payload)
    _validate_series_index(payload)
    return payload


def delete_pending_provenance(path: Path) -> None:
    """Remove a pending sidecar after validating that the path is safe.

    A missing file is harmless. Path validation happens before ``unlink()`` so
    an accidental RAW or unrelated file path can never be deleted through this
    function.
    """
    _precheck_pending_path(path)
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SidecarError(f"failed to delete {path}: {exc}") from exc


def _precheck_journal_path(path: Path) -> None:
    """Require the single fixed filename reserved for capture journals."""
    if Path(path).name != CAPTURE_JOURNAL_FILENAME:
        raise SidecarError(
            f"capture journal path must be exactly "
            f"{CAPTURE_JOURNAL_FILENAME!r}, got {Path(path).name!r}"
        )


def _baseline_ids(values: Any) -> list[str]:
    """Normalize pre-capture media identities into a deterministic baseline.

    The baseline contains camera item IDs only. Sorting and removing duplicates
    gives the journal a stable representation without deriving identity from
    filenames or numbering conventions.
    """
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise SidecarError(
            "baseline_item_ids must be a list of non-empty strings"
        )
    unique: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value:
            raise SidecarError(
                "baseline_item_ids entries must be non-empty strings"
            )
        unique.add(value)
    return sorted(unique)


def _validate_baseline_ids(value: Any) -> None:
    if not isinstance(value, list):
        raise SidecarError("baseline_item_ids must be a JSON list")
    for entry in value:
        if not isinstance(entry, str) or not entry:
            raise SidecarError(
                "baseline_item_ids entries must be non-empty strings"
            )


def write_capture_journal(
    path: Path,
    *,
    host_timestamp: datetime,
    baseline_item_ids,
    source_roi: AnalysisRoi | None = None,
    requested_iso: int,
    requested_aperture: float,
    requested_shutter_seconds: float,
    measurement_id: str | None = None,
    snr_esample: int | None = None,
    series_index: int | None = None,
) -> None:
    """Write pre-discovery provenance immediately before a physical capture.

    The journal records what is known before media identity exists: capture
    timestamp, requested settings, source ROI, the pre-capture media baseline,
    and optional measurement or series identity.

    An existing journal is never overwritten. Its presence means a previous
    capture attempt has not yet been resolved, so replacing it would destroy the
    evidence needed to determine whether that physical capture already happened.
    """
    _precheck_journal_path(path)
    parent = Path(path).parent
    if not parent.is_dir():
        raise SidecarError(
            f"capture journal directory missing or not a directory: {parent}"
        )
    if Path(path).exists():
        raise SidecarError(
            f"refusing to overwrite an unresolved capture journal: {path}"
        )
    if source_roi is not None and not isinstance(source_roi, AnalysisRoi):
        raise SidecarError("source_roi must be an AnalysisRoi or None")
    payload: dict[str, Any] = {
        "capture_version": CAPTURE_JOURNAL_VERSION,
    }
    payload.update(_timestamp_block(host_timestamp))
    payload["source_roi"] = None if source_roi is None else source_roi.to_dict()
    payload["baseline_item_ids"] = _baseline_ids(baseline_item_ids)
    payload["requested"] = _requested_block(
        requested_iso, requested_aperture, requested_shutter_seconds
    )
    payload.update(_measurement_pair(measurement_id, snr_esample))
    payload.update(_series_index_block(series_index))
    _atomic_write(path, payload)


def read_capture_journal(path: Path) -> dict[str, Any]:
    """Read and validate the unresolved pre-discovery capture journal."""
    _precheck_journal_path(path)
    payload = _load_json(path)
    if payload.get("capture_version") != CAPTURE_JOURNAL_VERSION:
        raise SidecarError(
            f"unsupported capture_version: {payload.get('capture_version')!r}"
        )
    required = (
        "capture_version",
        "host_timestamp",
        "host_unix_ms",
        "source_roi",
        "baseline_item_ids",
        "requested",
    )
    for name in required:
        if name not in payload:
            raise SidecarError(f"capture journal is missing {name}")
    allowed = set(required) | {
        "measurement_id",
        "snr_esample",
        "series_index",
    }
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise SidecarError(
            f"capture journal contains unexpected keys: {unknown}"
        )
    _validate_timestamp_block(payload)
    source_roi = payload["source_roi"]
    if source_roi is not None:
        _validate_roi_block(source_roi, "source_roi")
    _validate_baseline_ids(payload["baseline_item_ids"])
    _validate_requested(payload)
    _validate_measurement(payload)
    _validate_series_index(payload)
    return payload


def delete_capture_journal(path: Path) -> None:
    """Remove the capture journal after validating its reserved filename.

    A missing journal is harmless. Restricting deletion to the fixed journal
    name prevents this cleanup primitive from unlinking arbitrary files.
    """
    _precheck_journal_path(path)
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SidecarError(f"failed to delete {path}: {exc}") from exc