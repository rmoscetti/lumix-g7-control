"""
Lumix G7 Vision — Experiment structure and manifest management

Defines the persistent structure of a Lumix G7 Vision experiment. An experiment
groups one reference RAW, a definitive time series of RAW images, and a
portable ``manifest.json`` that records experiment-level configuration and
indexes completed artifacts.

The manifest is intentionally a redundant index rather than the sole source of
truth. Per-image provenance remains stored beside each RAW in its final sidecar,
which allows the manifest index to be rebuilt safely from completed artifacts.

This module also validates the experiment schema, registers completed RAWs,
freezes the absolute time-series plan, derives slot states
(``COMPLETE``, ``UNRESOLVED``, ``FUTURE``, ``MISSED``), and checks consistency
between the manifest, sidecars, and decoded RAW metadata. It contains no camera
control logic.

Artifact paths stored in the manifest are portable relative paths, and manifest
writes are atomic so an interrupted write cannot leave a partially written
``manifest.json``.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import json
import math
import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from lumix_g7.measurement import verify_acquisition
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import (
    CAPTURE_JOURNAL_FILENAME,
    SidecarError,
    read_capture_journal,
    read_pending_provenance,
    read_raw_sidecar,
)

MANIFEST_VERSION = 1
MANIFEST_FILENAME = "manifest.json"

_EXPERIMENT_SUBDIRS = ("reference", "series")

_ISO_MS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}(?:[+-]\d{2}:\d{2}|Z)$"
)
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")

_ROI_KEYS = frozenset(
    (
        "image_width",
        "image_height",
        "left",
        "top",
        "right",
        "bottom",
        "left_norm",
        "top_norm",
        "right_norm",
        "bottom_norm",
    )
)


class ExperimentError(RuntimeError):
    """Report an invalid or inconsistent experiment structure.

    The same exception type is used for schema errors, unsafe filesystem
    layouts, stale manifest indexes, and contradictions between experiment
    metadata and completed artifacts.
    """


def _now() -> datetime:
    return datetime.now().astimezone()


def _new_experiment_id() -> str:
    return uuid.uuid4().hex


def _number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _iso_ms(value: datetime) -> str:
    if not isinstance(value, datetime):
        raise ExperimentError("created_at must be a datetime")
    if value.tzinfo is None:
        raise ExperimentError("created_at must be timezone-aware")
    return value.isoformat(timespec="milliseconds")


def _parse_timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ExperimentError(f"{name} must be an ISO 8601 string")
    if _ISO_MS_RE.match(value) is None:
        raise ExperimentError(
            f"{name} must be ISO 8601 with exactly 3 fractional digits "
            f"and a timezone offset: {value!r}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ExperimentError(
            f"{name} is not a valid ISO 8601 timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        raise ExperimentError(f"{name} must be timezone-aware")
    if parsed.microsecond % 1000 != 0:
        raise ExperimentError(f"{name} must use millisecond precision")
    return parsed


def _reject_unknown(payload: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ExperimentError(f"{label} contains unexpected keys: {unknown}")


def _require_keys(payload: dict[str, Any], required: set[str], label: str) -> None:
    missing = sorted(required - set(payload))
    if missing:
        raise ExperimentError(f"{label} is missing keys: {missing}")


def _validate_roi_block(block: Any, label: str) -> AnalysisRoi:
    """Validate a serialized ROI and reconstruct its ``AnalysisRoi``.

    Both pixel coordinates and normalized coordinates are stored in the
    manifest. Checking that they agree prevents two different geometries from
    being represented by the same ROI record.
    """
    if not isinstance(block, dict):
        raise ExperimentError(f"{label} must be an object or null")
    _require_keys(
        block,
        {
            "image_width",
            "image_height",
            "left",
            "top",
            "right",
            "bottom",
            "left_norm",
            "top_norm",
            "right_norm",
            "bottom_norm",
        },
        label,
    )
    _reject_unknown(block, _ROI_KEYS, label)
    for name in ("image_width", "image_height", "left", "top", "right", "bottom"):
        value = block[name]
        if not isinstance(value, int) or isinstance(value, bool):
            raise ExperimentError(f"{label}.{name} must be an integer")
    for name in ("left_norm", "top_norm", "right_norm", "bottom_norm"):
        if not _number(block[name]):
            raise ExperimentError(f"{label}.{name} must be a finite number")
    try:
        roi = AnalysisRoi.from_dict(block)
    except (KeyError, TypeError, ValueError) as exc:
        raise ExperimentError(f"{label} cannot be reconstructed: {exc}") from exc
    checks = (
        ("left_norm", roi.left_norm, roi.left, roi.image_width),
        ("top_norm", roi.top_norm, roi.top, roi.image_height),
        ("right_norm", roi.right_norm, roi.right, roi.image_width),
        ("bottom_norm", roi.bottom_norm, roi.bottom, roi.image_height),
    )
    for name, norm, pixel, dimension in checks:
        expected = pixel / dimension
        if abs(float(block[name]) - expected) > 1e-9:
            raise ExperimentError(
                f"{label}.{name} is inconsistent with the pixel geometry "
                f"({block[name]} != {expected})"
            )
    return roi


def _validate_setup(setup: Any) -> dict[str, Any]:
    if not isinstance(setup, dict):
        raise ExperimentError("setup must be an object")
    allowed = {"focal_length_mm", "white_balance_kelvin", "roi"}
    _require_keys(setup, allowed, "setup")
    _reject_unknown(setup, allowed, "setup")
    focal = setup["focal_length_mm"]
    if focal is not None and not (_number(focal) and focal > 0):
        raise ExperimentError(
            "setup.focal_length_mm must be null or a finite positive number"
        )
    kelvin = setup["white_balance_kelvin"]
    if kelvin is not None and (
        not isinstance(kelvin, int) or isinstance(kelvin, bool) or kelvin <= 0
    ):
        raise ExperimentError(
            "setup.white_balance_kelvin must be null or a positive integer"
        )
    roi = setup["roi"]
    if roi is not None:
        roi = _validate_roi_block(roi, "setup.roi").to_dict()
    return {
        "focal_length_mm": None if focal is None else float(focal),
        "white_balance_kelvin": kelvin,
        "roi": roi,
    }


def _validate_acquisition(acquisition: Any) -> dict[str, Any]:
    if not isinstance(acquisition, dict):
        raise ExperimentError("acquisition must be an object")
    allowed = {"iso", "aperture", "shutter_seconds"}
    _require_keys(acquisition, allowed, "acquisition")
    _reject_unknown(acquisition, allowed, "acquisition")
    iso = acquisition["iso"]
    if not isinstance(iso, int) or isinstance(iso, bool) or iso <= 0:
        raise ExperimentError("acquisition.iso must be a positive integer")
    aperture = acquisition["aperture"]
    if not _number(aperture) or aperture <= 0:
        raise ExperimentError(
            "acquisition.aperture must be a finite positive number"
        )
    shutter = acquisition["shutter_seconds"]
    if not _number(shutter) or shutter <= 0:
        raise ExperimentError(
            "acquisition.shutter_seconds must be a finite positive number"
        )
    return {
        "iso": iso,
        "aperture": float(aperture),
        "shutter_seconds": float(shutter),
    }


def _validate_series_plan(plan: Any) -> dict[str, Any]:
    """Validate the all-or-nothing state of a time-series plan.

    A series is either completely unplanned, with all planning fields set to
    ``None``, or completely planned, with interval, acquisition count, and
    absolute start time all present. Rejecting partial states keeps the manifest
    unambiguous after interruptions or manual edits.
    """
    if not isinstance(plan, dict):
        raise ExperimentError("series_plan must be an object")
    allowed = {"interval_seconds", "requested_count", "planned_start"}
    _require_keys(plan, allowed, "series_plan")
    _reject_unknown(plan, allowed, "series_plan")
    interval = plan["interval_seconds"]
    count = plan["requested_count"]
    planned_start = plan["planned_start"]
    if interval is None and count is None and planned_start is None:
        return {
            "interval_seconds": None,
            "requested_count": None,
            "planned_start": None,
        }
    if interval is None or count is None or planned_start is None:
        raise ExperimentError(
            "series_plan must be either fully unplanned (all null) or "
            "fully materialized (interval_seconds, requested_count and "
            "planned_start all set)"
        )
    if not (_number(interval) and interval > 0):
        raise ExperimentError(
            "series_plan.interval_seconds must be a finite positive number"
        )
    if not isinstance(count, int) or isinstance(count, bool) or count < 2:
        raise ExperimentError(
            "series_plan.requested_count must be an integer >= 2"
        )
    _parse_timestamp(planned_start, "series_plan.planned_start")
    return {
        "interval_seconds": float(interval),
        "requested_count": count,
        "planned_start": planned_start,
    }


def _validate_reference(reference: Any) -> Any:
    """Validate the optional reference as a portable relative RAW path."""
    if reference is None:
        return None
    if not isinstance(reference, str) or not reference:
        raise ExperimentError(
            "reference must be null or a portable relative RAW path"
        )
    _validate_artifact_path(reference, "reference", "reference")
    return reference


def _validate_artifact_path(path: str, label: str, subdir: str) -> None:
    """Validate a portable ``<subdir>/<file>.RW2`` artifact path.

    Stored paths deliberately avoid absolute locations, backslashes, drive
    prefixes, and nested traversal so an experiment directory can be moved
    between machines without changing the manifest.
    """
    if "\\" in path or ":" in path:
        raise ExperimentError(
            f"{label} must use forward slashes and no colon: {path!r}"
        )
    parts = path.split("/")
    if len(parts) != 2 or parts[0] != subdir:
        raise ExperimentError(
            f"{label} must be exactly {subdir}/<file>.RW2 with no nested "
            f"directories: {path!r}"
        )
    filename = parts[1]
    if filename in (".", ".."):
        raise ExperimentError(f"{label} has an unsafe filename: {path!r}")
    if not filename.lower().endswith(".rw2"):
        raise ExperimentError(f"{label} must end in .RW2: {path!r}")
    if not filename[:-4]:
        raise ExperimentError(f"{label} must have a non-empty stem: {path!r}")


def _validate_inventory(inventory: Any) -> list[dict[str, Any]]:
    """Validate the rebuildable index of completed series RAW files.

    The reference image is intentionally kept outside this list in the
    dedicated ``reference`` field.
    """
    if not isinstance(inventory, list):
        raise ExperimentError("inventory must be a list")
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    for index, entry in enumerate(inventory):
        label = f"inventory[{index}]"
        if not isinstance(entry, dict):
            raise ExperimentError(f"{label} must be an object")
        allowed = {"path", "host_unix_ms"}
        _require_keys(entry, allowed, label)
        _reject_unknown(entry, allowed, label)
        path = entry["path"]
        if not isinstance(path, str):
            raise ExperimentError(f"{label}.path must be a string")
        parts = path.split("/")
        if "\\" in path or ":" in path or len(parts) != 2 or parts[0] != "series":
            raise ExperimentError(
                f"{label}.path must be exactly series/<file>.RW2 with no "
                f"nested directories: {path!r}"
            )
        filename = parts[1]
        if filename in (".", ".."):
            raise ExperimentError(f"{label}.path has an unsafe filename: {path!r}")
        if not filename.lower().endswith(".rw2") or not filename[:-4]:
            raise ExperimentError(f"{label}.path must end in .RW2: {path!r}")
        unix_ms = entry["host_unix_ms"]
        if not isinstance(unix_ms, int) or isinstance(unix_ms, bool):
            raise ExperimentError(
                f"{label}.host_unix_ms must be an integer"
            )
        if path in seen:
            raise ExperimentError(
                f"{label}.path duplicates an earlier inventory path: {path!r}"
            )
        seen.add(path)
        entries.append({"path": path, "host_unix_ms": unix_ms})
    return entries


def _validate_manifest(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ExperimentError("manifest must be a JSON object")
    top_level = {
        "manifest_version",
        "experiment_id",
        "created_at",
        "setup",
        "acquisition",
        "reference",
        "series_plan",
        "inventory",
    }
    _require_keys(payload, top_level, "manifest")
    _reject_unknown(payload, top_level, "manifest")
    version = payload["manifest_version"]
    if not isinstance(version, int) or isinstance(version, bool):
        raise ExperimentError("manifest_version must be an integer")
    if version != MANIFEST_VERSION:
        raise ExperimentError(
            f"unsupported manifest_version: {version!r}"
        )
    experiment_id = payload["experiment_id"]
    if not isinstance(experiment_id, str) or _HEX32_RE.fullmatch(experiment_id) is None:
        raise ExperimentError(
            "experiment_id must be exactly 32 lowercase hexadecimal "
            f"characters: {experiment_id!r}"
        )
    _parse_timestamp(payload["created_at"], "created_at")
    setup = _validate_setup(payload["setup"])
    acquisition = _validate_acquisition(payload["acquisition"])
    series_plan = _validate_series_plan(payload["series_plan"])
    reference = _validate_reference(payload["reference"])
    inventory = _validate_inventory(payload["inventory"])
    return {
        "manifest_version": version,
        "experiment_id": experiment_id,
        "created_at": payload["created_at"],
        "setup": setup,
        "acquisition": acquisition,
        "reference": reference,
        "series_plan": series_plan,
        "inventory": inventory,
    }


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON through a temporary sibling and replace the target atomically.

    Writing in the same directory allows ``os.replace()`` to promote a complete
    temporary file in one filesystem operation, reducing the risk of leaving a
    truncated manifest after interruption.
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
        raise ExperimentError(f"failed to write {path}: {exc}") from exc


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExperimentError(f"failed to read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExperimentError(f"{path} does not contain a JSON object")
    return payload


def create_experiment(
    root: Path,
    *,
    acquisition: dict,
    setup: dict | None = None,
    series_plan: dict | None = None,
) -> dict:
    """Create a new experiment directory and its initial manifest.

    A new experiment contains ``manifest.json``, ``reference/``, and
    ``series/``. Existing non-empty directories are never reused implicitly,
    because doing so could mix artifacts from unrelated experiments.

    ``experiment_id`` and ``created_at`` are generated internally. Optional
    setup and series-plan values are validated before the initial manifest is
    accepted.
    """
    root = Path(root)
    root_created = False
    created_dirs: list[Path] = []
    if not root.exists():
        try:
            root.mkdir()
        except OSError as exc:
            raise ExperimentError(f"failed to create experiment root {root}: {exc}") from exc
        root_created = True
    elif not root.is_dir():
        raise ExperimentError(
            f"experiment root is not a directory: {root}"
        )
    else:
        contents = list(root.iterdir())
        if contents:
            manifest_path = root / MANIFEST_FILENAME
            if manifest_path.exists():
                read_manifest(root)
                raise ExperimentError(f"experiment already exists at {root}")
            raise ExperimentError(
                f"refusing to create an experiment in a non-empty directory "
                f"without a manifest: {root}"
            )
    try:
        for name in _EXPERIMENT_SUBDIRS:
            directory = root / name
            try:
                directory.mkdir()
            except OSError as exc:
                raise ExperimentError(
                    f"failed to create experiment subdirectory {directory}: {exc}"
                ) from exc
            created_dirs.append(directory)
        payload = _initial_manifest(acquisition, setup, series_plan)
        write_manifest(root, payload)
    except BaseException:
        for directory in reversed(created_dirs):
            try:
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
            except OSError:
                pass
        if root_created:
            try:
                if root.is_dir() and not any(root.iterdir()):
                    root.rmdir()
            except OSError:
                pass
        raise
    return payload


def _initial_manifest(
    acquisition: dict,
    setup: dict | None,
    series_plan: dict | None,
) -> dict:
    if setup is None:
        setup = {
            "focal_length_mm": None,
            "white_balance_kelvin": None,
            "roi": None,
        }
    if series_plan is None:
        series_plan = {
            "interval_seconds": None,
            "requested_count": None,
            "planned_start": None,
        }
    payload = {
        "manifest_version": MANIFEST_VERSION,
        "experiment_id": _new_experiment_id(),
        "created_at": _iso_ms(_now()),
        "setup": _validate_setup(setup),
        "acquisition": _validate_acquisition(acquisition),
        "reference": None,
        "series_plan": _validate_series_plan(series_plan),
        "inventory": [],
    }
    return _validate_manifest(payload)


def read_manifest(root: Path) -> dict:
    """Read and validate ``root/manifest.json`` as a Manifest V1 document.

    This operation validates only the manifest itself. It does not inspect RAW
    files or sidecars; full experiment consistency is the responsibility of
    ``validate_experiment()``.
    """
    root = Path(root)
    if not root.is_dir():
        raise ExperimentError(
            f"experiment root missing or not a directory: {root}"
        )
    manifest_path = root / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ExperimentError(f"manifest missing: {manifest_path}")
    return _validate_manifest(_load_json(manifest_path))


def write_manifest(root: Path, payload: dict) -> None:
    """Validate and atomically write the experiment manifest.

    Existing manifests are validated before replacement, and identity fields
    such as ``experiment_id`` and ``created_at`` are immutable. This prevents a
    routine update from silently turning one experiment into another.
    """
    root = Path(root)
    validated = _validate_manifest(payload)
    if not root.is_dir():
        raise ExperimentError(
            f"experiment root missing or not a directory: {root}"
        )
    for name in _EXPERIMENT_SUBDIRS:
        sub = root / name
        if not sub.is_dir():
            raise ExperimentError(
                f"experiment subdirectory missing: {sub}"
            )
    manifest_path = root / MANIFEST_FILENAME
    if manifest_path.exists():
        existing = read_manifest(root)
        for name in ("manifest_version", "experiment_id", "created_at"):
            if existing[name] != validated[name]:
                raise ExperimentError(
                    f"refusing to change immutable manifest field "
                    f"{name!r}: existing={existing[name]!r} "
                    f"new={validated[name]!r}"
                )
    _atomic_write(manifest_path, validated)


def _resolve_experiment_subdir(root: Path, subdir: str) -> Path:
    """Resolve an experiment subdirectory without allowing path escape.

    ``reference/`` and ``series/`` must be real direct children of the
    experiment root, not symlinks to another location. This keeps validation
    and recovery confined to the experiment directory the caller selected.
    """
    subdir_path = root / subdir
    resolved_root = root.resolve()
    resolved_subdir = subdir_path.resolve()
    if resolved_subdir.parent != resolved_root:
        raise ExperimentError(
            f"{subdir}/ must resolve to a direct child of the experiment "
            f"root: {subdir_path}"
        )
    if subdir_path.is_symlink():
        raise ExperimentError(
            f"refusing a symlinked {subdir}/ directory: {subdir_path}"
        )
    if not subdir_path.is_dir():
        raise ExperimentError(
            f"experiment subdirectory missing or not a directory: "
            f"{subdir_path}"
        )
    return resolved_subdir


def _validated_artifact(
    root: Path,
    raw_path: Path,
    subdir: str,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Preflight one completed RAW and its final sidecar.

    Registration accepts only a non-empty RAW that is a direct child of the
    expected experiment directory, has a valid matching final sidecar, and has
    no same-stem pending provenance. The function is read-only and returns the
    validated information needed by registration or index rebuilding.
    """
    manifest = read_manifest(root)
    label = f"{subdir} RAW"
    resolved_subdir = _resolve_experiment_subdir(root, subdir)
    raw_input = Path(raw_path)
    if raw_input.is_symlink():
        raise ExperimentError(
            f"refusing a symlinked {label}: {raw_input}"
        )
    raw = raw_input.resolve()
    if raw.parent != resolved_subdir:
        raise ExperimentError(
            f"{label} must be a direct child of {subdir}/: {raw_path}"
        )
    relative = f"{subdir}/{raw.name}"
    _validate_artifact_path(relative, label, subdir)
    try:
        if not raw.is_file():
            raise ExperimentError(
                f"{label} missing or not a regular file: {raw_path}"
            )
        if raw.stat().st_size <= 0:
            raise ExperimentError(f"{label} is empty: {raw_path}")
    except OSError as exc:
        raise ExperimentError(f"failed to stat {raw_path}: {exc}") from exc
    sidecar_path = Path(raw_path).with_suffix(".json")
    if sidecar_path.is_symlink():
        raise ExperimentError(
            f"refusing a symlinked final sidecar: {sidecar_path}"
        )
    resolved_sidecar = sidecar_path.resolve()
    if resolved_sidecar.parent != resolved_subdir:
        raise ExperimentError(
            f"final sidecar must resolve to a direct child of {subdir}/: "
            f"{sidecar_path}"
        )
    if not resolved_sidecar.is_file():
        raise ExperimentError(
            f"final sidecar missing for {raw_path}: {resolved_sidecar}"
        )
    try:
        sidecar = read_raw_sidecar(resolved_sidecar)
    except SidecarError as exc:
        raise ExperimentError(
            f"invalid final sidecar for {raw_path}: {exc}"
        ) from exc
    if sidecar["raw_filename"] != raw.name:
        raise ExperimentError(
            f"final sidecar identity mismatch for {raw_path}: "
            f"sidecar declares {sidecar['raw_filename']!r}"
        )
    pending_path = Path(raw_path).with_suffix(".pending.json")
    if pending_path.exists():
        raise ExperimentError(
            f"refusing to register {raw_path}: pending provenance still "
            f"present at {pending_path}"
        )
    return manifest, relative, sidecar


def register_reference(root: Path, raw_path: Path) -> dict:
    """Register one completed reference RAW in the manifest.

    The RAW and sidecar must already be complete inside ``reference/``.
    Registering the same reference again is harmless, while replacing an
    existing reference with a different file is deliberately refused.
    """
    root = Path(root)
    manifest, relative, _ = _validated_artifact(root, raw_path, "reference")
    current = manifest["reference"]
    if current is None:
        updated = dict(manifest)
        updated["reference"] = relative
        write_manifest(root, updated)
        return updated
    if current == relative:
        return manifest
    raise ExperimentError(
        f"experiment already has a different reference ({current!r}); "
        f"cannot register {relative!r}"
    )


def register_frame(root: Path, raw_path: Path) -> dict:
    """Register one completed series RAW in the manifest inventory.

    The artifact must already be complete inside ``series/``. Re-registering
    the same frame is idempotent, but conflicting provenance for an existing
    path is rejected rather than silently overwritten.
    """
    root = Path(root)
    manifest, relative, sidecar = _validated_artifact(root, raw_path, "series")
    host_unix_ms = sidecar["host_unix_ms"]
    for entry in manifest["inventory"]:
        if entry["path"] == relative:
            if entry["host_unix_ms"] == host_unix_ms:
                return manifest
            raise ExperimentError(
                f"inventory already contains {relative!r} with conflicting "
                f"host_unix_ms (existing={entry['host_unix_ms']!r}, "
                f"sidecar={host_unix_ms!r})"
            )
    updated = dict(manifest)
    updated["inventory"] = manifest["inventory"] + [
        {"path": relative, "host_unix_ms": host_unix_ms}
    ]
    write_manifest(root, updated)
    return updated


def _raw_candidates(directory: Path) -> list[Path]:
    """Direct-child ``.RW2``-named entries of a resolved experiment subdirectory.

    Every direct-child entry whose name ends case-insensitively in
    ``.rw2`` is a candidate, regardless of whether it is a regular file,
    a symlink or a dangling symlink. The later artifact preflight
    ``_validated_artifact()`` remains authoritative for proving the
    candidate is a real, non-symlink, non-empty regular file.
    """
    try:
        children = list(directory.iterdir())
    except OSError as exc:
        raise ExperimentError(
            f"failed to scan experiment subdirectory {directory}: {exc}"
        ) from exc
    return sorted(
        path
        for path in children
        if path.name.lower().endswith(".rw2")
    )


def _canonical_manifest_index(
    root: Path, manifest: dict[str, Any]
) -> tuple[str | None, list[dict[str, Any]]]:
    """Derive the canonical artifact index from completed local files.

    Every candidate must pass the same RAW-plus-sidecar preflight used during
    registration. Series entries are ordered deterministically by acquisition
    timestamp and then path, so rebuilding the same experiment produces the
    same index.
    """
    reference_candidates = _raw_candidates(
        _resolve_experiment_subdir(root, "reference")
    )
    if len(reference_candidates) > 1:
        raise ExperimentError(
            f"more than one completed reference candidate: "
            f"{[path.name for path in reference_candidates]}"
        )
    if reference_candidates:
        _, rebuilt_reference, _ = _validated_artifact(
            root, reference_candidates[0], "reference"
        )
    else:
        if manifest["reference"] is not None:
            raise ExperimentError(
                f"registered reference {manifest['reference']!r} is missing "
                f"from disk; refusing to clear it silently"
            )
        rebuilt_reference = None

    entries: list[dict[str, Any]] = []
    for raw_path in _raw_candidates(_resolve_experiment_subdir(root, "series")):
        _, relative, sidecar = _validated_artifact(root, raw_path, "series")
        entries.append({"path": relative, "host_unix_ms": sidecar["host_unix_ms"]})
    entries.sort(key=lambda entry: (entry["host_unix_ms"], entry["path"]))
    return rebuilt_reference, entries


def rebuild_manifest_index(root: Path) -> dict:
    """Rebuild only the manifest fields that are redundant with local artifacts.

    ``reference`` and ``inventory`` can be reconstructed from completed RAW
    files and their final sidecars. Experiment identity, setup, acquisition
    settings, and the frozen series plan are never invented or replaced.

    A malformed or incomplete artifact aborts the rebuild before the manifest
    is changed. If the existing index is already canonical, no write occurs.
    """
    root = Path(root)
    manifest = read_manifest(root)
    rebuilt_reference, entries = _canonical_manifest_index(root, manifest)
    if manifest["reference"] == rebuilt_reference and manifest["inventory"] == entries:
        return manifest
    updated = dict(manifest)
    updated["reference"] = rebuilt_reference
    updated["inventory"] = entries
    write_manifest(root, updated)
    return updated


def _reject_unresolved_provenance(root: Path) -> None:
    """Reject transient or orphan provenance without modifying the experiment.

    A fully settled experiment must contain neither capture journals nor
    ``*.pending.json`` files, and every final sidecar must have a matching RAW.
    Validation reports these states but deliberately leaves recovery and cleanup
    to the dedicated recovery workflow.
    """
    root_journal = root / CAPTURE_JOURNAL_FILENAME
    if root_journal.exists():
        raise ExperimentError(
            f"unresolved capture journal present: {root_journal}"
        )
    for subdir in ("reference", "series"):
        directory = _resolve_experiment_subdir(root, subdir)
        try:
            names = sorted(entry.name for entry in directory.iterdir())
        except OSError as exc:
            raise ExperimentError(
                f"failed to scan {directory}: {exc}"
            ) from exc
        lower_names = {name.lower() for name in names}
        if CAPTURE_JOURNAL_FILENAME in names:
            raise ExperimentError(
                f"unresolved capture journal present: "
                f"{directory / CAPTURE_JOURNAL_FILENAME}"
            )
        for name in names:
            if name.endswith(".pending.json"):
                raise ExperimentError(
                    f"unresolved pending provenance present: {subdir}/{name}"
                )
            if name.endswith(".json"):
                stem = name[: -len(".json")]
                if (stem + ".rw2").lower() not in lower_names:
                    raise ExperimentError(
                        f"orphan final sidecar without matching RAW: "
                        f"{subdir}/{name}"
                    )


def _load_raw_frame_for_validation(path: Path) -> Any:
    """Load one RAW only when experiment validation actually needs it.

    The analysis backend is imported lazily so basic manifest operations remain
    usable without optional RAW-analysis dependencies.
    """
    from lumix_g7.analysis.raw import load_raw_frame

    try:
        return load_raw_frame(path)
    except ImportError:
        raise
    except Exception as exc:
        raise ExperimentError(f"failed to decode RAW {path}: {exc}") from exc


def _validate_raw_consistency(
    root: Path, manifest: dict[str, Any], subdir: str, relative: str
) -> None:
    """Check that one completed RAW agrees with manifest and sidecar provenance.

    The comparison covers requested exposure settings, focal length, and the ROI
    expected after mapping the experiment setup to the RAW geometry. This is a
    consistency check only; no scientific image metrics are computed.
    """
    _, _, sidecar = _validated_artifact(root, root / relative, subdir)
    acquisition = manifest["acquisition"]
    requested = sidecar["requested"]
    for name in ("iso", "aperture", "shutter_seconds"):
        if requested[name] != acquisition[name]:
            raise ExperimentError(
                f"manifest acquisition {name} contradicts sidecar requested "
                f"for {relative}: manifest={acquisition[name]!r} "
                f"sidecar={requested[name]!r}"
            )
    frame = _load_raw_frame_for_validation(root / relative)
    metadata = frame.metadata
    iso_matches, shutter_matches, aperture_matches, overall = verify_acquisition(
        metadata.iso_speed,
        metadata.shutter_speed,
        metadata.aperture,
        requested["iso"],
        requested["shutter_seconds"],
        requested["aperture"],
    )
    if overall is False:
        raise ExperimentError(
            f"RAW metadata contradicts requested acquisition for {relative}: "
            f"iso={iso_matches} shutter={shutter_matches} "
            f"aperture={aperture_matches}"
        )
    if overall is None:
        raise ExperimentError(
            f"acquisition cannot be fully verified for {relative}: required "
            f"RAW metadata is absent"
        )
    if sidecar["focal_length_mm"] != metadata.focal_length_mm:
        raise ExperimentError(
            f"sidecar focal_length_mm contradicts RAW metadata for "
            f"{relative}: sidecar={sidecar['focal_length_mm']!r} "
            f"raw={metadata.focal_length_mm!r}"
        )
    setup_focal = manifest["setup"]["focal_length_mm"]
    if setup_focal is not None:
        if metadata.focal_length_mm is None:
            raise ExperimentError(
                f"expected focal length cannot be verified for {relative}: "
                f"RAW focal metadata absent"
            )
        if metadata.focal_length_mm != setup_focal:
            raise ExperimentError(
                f"RAW focal length contradicts experiment setup for "
                f"{relative}: raw={metadata.focal_length_mm!r} "
                f"setup={setup_focal!r}"
            )
    width = metadata.visible_width
    height = metadata.visible_height
    setup_roi_block = manifest["setup"]["roi"]
    if setup_roi_block is None:
        expected_roi = AnalysisRoi(
            0, 0, width, height, image_width=width, image_height=height
        )
    else:
        try:
            expected_roi = map_roi(
                AnalysisRoi.from_dict(setup_roi_block), width, height
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ExperimentError(
                f"cannot map setup ROI onto {relative}: {exc}"
            ) from exc
    if sidecar["roi"] != expected_roi.to_dict():
        raise ExperimentError(
            f"sidecar ROI is inconsistent with the experiment setup for "
            f"{relative}: sidecar={sidecar['roi']!r} expected="
            f"{expected_roi.to_dict()!r}"
        )


def plan_series(
    root: Path,
    *,
    acquisition_minutes: float,
    step_minutes: float,
    start_delay_minutes: float = 0.0,
) -> dict:
    """Freeze the absolute timeline for a definitive time series.

    The operator specifies total duration, interval, and an optional start
    delay. The number of acquisitions is derived from those values rather than
    entered separately, preventing contradictory planning inputs.

    The resulting ``planned_start`` and interval define every future slot by
    index. Slots are therefore anchored to one absolute timeline instead of
    being scheduled relative to the completion time of the previous capture,
    which avoids cumulative temporal drift.

    Planning is allowed only once, before any series RAW exists and while no
    unresolved capture provenance remains.
    """
    root = Path(root)
    manifest = read_manifest(root)
    plan = manifest["series_plan"]
    if not (
        plan["interval_seconds"] is None
        and plan["requested_count"] is None
        and plan["planned_start"] is None
    ):
        raise ExperimentError(
            "series timeline is already materialized; refusing to replan "
            "a frozen series_plan"
        )
    if not (_number(acquisition_minutes) and acquisition_minutes > 0):
        raise ExperimentError(
            "acquisition_minutes must be a finite number > 0"
        )
    if not (_number(step_minutes) and step_minutes > 0):
        raise ExperimentError(
            "step_minutes must be a finite number > 0"
        )
    if not (_number(start_delay_minutes) and start_delay_minutes >= 0):
        raise ExperimentError(
            "start_delay_minutes must be a finite number >= 0"
        )
    acquisition_seconds = float(acquisition_minutes) * 60.0
    interval_seconds = float(step_minutes) * 60.0
    start_delay_seconds = float(start_delay_minutes) * 60.0
    ratio = acquisition_seconds / interval_seconds
    nearest = round(ratio)
    if not math.isclose(ratio, nearest, rel_tol=0.0, abs_tol=1e-9):
        raise ExperimentError(
            "acquisition duration must contain an integer number of step "
            f"intervals: {acquisition_minutes} min / {step_minutes} min "
            f"= {ratio} intervals"
        )
    interval_count = int(nearest)
    if interval_count < 1:
        raise ExperimentError(
            "acquisition duration must span at least one step interval"
        )
    requested_count = interval_count + 1

    _reject_unresolved_provenance(root)
    canonical_reference, canonical_inventory = _canonical_manifest_index(
        root, manifest
    )
    if (
        manifest["reference"] != canonical_reference
        or manifest["inventory"] != canonical_inventory
    ):
        raise ExperimentError(
            "experiment artifact index is stale; run "
            "rebuild_manifest_index() first"
        )
    if canonical_inventory:
        raise ExperimentError(
            "series RAW artifacts already exist; refusing to plan a new "
            "timeline"
        )
    planned_start = _iso_ms(_now() + timedelta(seconds=start_delay_seconds))
    updated = dict(manifest)
    updated["series_plan"] = {
        "interval_seconds": interval_seconds,
        "requested_count": requested_count,
        "planned_start": planned_start,
    }
    write_manifest(root, updated)
    return updated


def validate_experiment(root: Path) -> dict:
    """Validate a complete experiment without modifying it.

    Validation follows the full consistency chain from manifest to completed
    RAW and sidecar pairs and finally to metadata decoded from each RAW. A stale
    manifest index, unresolved provenance, orphan sidecar, or contradictory
    metadata is reported rather than repaired automatically.
    """
    root = Path(root)
    manifest = read_manifest(root)
    _reject_unresolved_provenance(root)
    canonical_reference, canonical_inventory = _canonical_manifest_index(
        root, manifest
    )
    if (
        manifest["reference"] != canonical_reference
        or manifest["inventory"] != canonical_inventory
    ):
        raise ExperimentError(
            "experiment artifact index is stale; run "
            "rebuild_manifest_index() first"
        )
    if canonical_reference is not None:
        _validate_raw_consistency(
            root, manifest, "reference", canonical_reference
        )
    for entry in canonical_inventory:
        _validate_raw_consistency(root, manifest, "series", entry["path"])
    return manifest


def _reject_transient_symlink(artifact_path: Path, label: str) -> None:
    """Reject transient provenance that could resolve outside ``series/``.

    Pending files and capture journals are trusted only when they are real
    direct children of the experiment directory, never symlinks.
    """
    if artifact_path.is_symlink():
        raise ExperimentError(f"refusing a symlinked {label}: {artifact_path}")
    resolved = artifact_path.resolve()
    if resolved.parent != artifact_path.parent.resolve():
        raise ExperimentError(
            f"{label} must be a direct child of series/: {artifact_path}"
        )


def _require_series_index(
    payload: dict[str, Any], artifact_path: Path, requested_count: int
) -> int:
    """Require explicit slot identity within the bounds of the frozen plan.

    A definitive series artifact must identify its own ``series_index``;
    timestamps or filename order are never used to guess which slot it belongs
    to.
    """
    if "series_index" not in payload:
        raise ExperimentError(
            f"{artifact_path.name} lacks a series_index; a completed or "
            "unresolved artifact inside a planned definitive series must "
            "declare explicit slot identity"
        )
    index = payload["series_index"]
    if index >= requested_count:
        raise ExperimentError(
            f"series_index {index} in {artifact_path.name} is out of range "
            f"for a plan of {requested_count} slots"
        )
    return index


def series_slot_status(
    root: Path,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Derive the current state of every slot in the frozen time-series plan.

    Slot identity comes only from the explicit ``series_index`` stored in final
    sidecars, pending provenance, and the capture journal. Timestamps, filenames,
    inventory order, and nearest-neighbour guesses are deliberately ignored.

    The function is read-only and returns one entry per planned slot with status
    ``COMPLETE``, ``UNRESOLVED``, ``FUTURE``, or ``MISSED``. A completed RAW
    takes precedence over time, unresolved provenance marks a capture whose
    outcome still needs resolution, future slots have not reached their planned
    time, and elapsed slots with no provenance are ``MISSED``.

    Conflicting ownership of a slot raises ``ExperimentError`` rather than
    choosing one artifact heuristically.
    """
    root = Path(root)
    manifest = read_manifest(root)
    plan = manifest["series_plan"]
    if (
        plan["interval_seconds"] is None
        or plan["requested_count"] is None
        or plan["planned_start"] is None
    ):
        raise ExperimentError(
            "series_slot_status requires a materialized series_plan; "
            "run plan_series() first"
        )
    if now is None:
        snapshot = _now()
    else:
        if not isinstance(now, datetime):
            raise ExperimentError("now must be a timezone-aware datetime")
        if now.tzinfo is None:
            raise ExperimentError("now must be timezone-aware")
        snapshot = now
    requested_count = plan["requested_count"]
    interval_seconds = plan["interval_seconds"]
    planned_start = _parse_timestamp(
        plan["planned_start"], "series_plan.planned_start"
    )
    planned_time = [
        planned_start + timedelta(seconds=index * interval_seconds)
        for index in range(requested_count)
    ]

    series_dir = _resolve_experiment_subdir(root, "series")
    try:
        names = sorted(entry.name for entry in series_dir.iterdir())
    except OSError as exc:
        raise ExperimentError(
            f"failed to scan series directory {series_dir}: {exc}"
        ) from exc
    lower_names = {name.lower() for name in names}

    pending_owner: dict[int, Path] = {}
    journal_index: int | None = None

    journal_path = series_dir / CAPTURE_JOURNAL_FILENAME
    if journal_path.name in names:
        _reject_transient_symlink(journal_path, "capture journal")
        try:
            journal = read_capture_journal(journal_path)
        except SidecarError as exc:
            raise ExperimentError(
                f"invalid capture journal for series slot status: {exc}"
            ) from exc
        journal_index = _require_series_index(
            journal, journal_path, requested_count
        )

    for name in names:
        if name.endswith(".pending.json"):
            pending_path = series_dir / name
            _reject_transient_symlink(pending_path, "pending provenance")
            try:
                pending = read_pending_provenance(pending_path)
            except SidecarError as exc:
                raise ExperimentError(
                    f"invalid pending provenance for series slot status: "
                    f"{exc}"
                ) from exc
            index = _require_series_index(
                pending, pending_path, requested_count
            )
            if index in pending_owner:
                raise ExperimentError(
                    f"duplicate pending provenance claims series_index "
                    f"{index}: {pending_owner[index].name} and "
                    f"{pending_path.name}"
                )
            pending_owner[index] = pending_path
        elif name.endswith(".json"):
            stem = name[: -len(".json")]
            if (stem + ".rw2").lower() not in lower_names:
                raise ExperimentError(
                    f"orphan final sidecar without matching RAW: "
                    f"series/{name}"
                )

    completed_owner: dict[int, Path] = {}
    for raw_path in _raw_candidates(series_dir):
        if (raw_path.stem + ".pending.json").lower() in lower_names:
            continue
        _, _, sidecar = _validated_artifact(root, raw_path, "series")
        index = _require_series_index(sidecar, raw_path, requested_count)
        if index in completed_owner:
            raise ExperimentError(
                f"duplicate completed RAW ownership of series_index "
                f"{index}: {completed_owner[index].name} and {raw_path.name}"
            )
        completed_owner[index] = raw_path

    transient_indices: set[int] = set(pending_owner)
    if journal_index is not None:
        transient_indices.add(journal_index)
    conflicting = sorted(
        transient_indices & set(completed_owner)
    )
    if conflicting:
        raise ExperimentError(
            "conflicting provenance: an unresolved journal/pending and a "
            "completed RAW both claim series_index "
            f"{conflicting[0]}"
        )

    entries: list[dict[str, Any]] = []
    for index in range(requested_count):
        if index in completed_owner:
            entries.append(
                {
                    "series_index": index,
                    "planned_time": planned_time[index],
                    "status": "COMPLETE",
                    "raw_path": f"series/{completed_owner[index].name}",
                }
            )
        elif index in transient_indices:
            entries.append(
                {
                    "series_index": index,
                    "planned_time": planned_time[index],
                    "status": "UNRESOLVED",
                    "raw_path": None,
                }
            )
        elif planned_time[index] > snapshot:
            entries.append(
                {
                    "series_index": index,
                    "planned_time": planned_time[index],
                    "status": "FUTURE",
                    "raw_path": None,
                }
            )
        else:
            entries.append(
                {
                    "series_index": index,
                    "planned_time": planned_time[index],
                    "status": "MISSED",
                    "raw_path": None,
                }
            )
    return entries