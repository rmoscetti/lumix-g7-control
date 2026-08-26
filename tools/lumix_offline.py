"""
Lumix G7 Vision — Offline recovery and analysis tool

Provides camera-free experiment validation, manifest rebuilding, and analysis,
plus conservative recovery for experiment and standalone acquisition
directories. Recovery is allowed to use the camera only to resolve persisted
transient provenance; validation, rebuilding, and analysis remain strictly
offline.

The tool treats RAW files and final sidecars as primary local truth, while the
manifest inventory is a redundant index that may be rebuilt. Recovery never
bypasses experiment structure, follows symlinks, or chooses among ambiguous
artifacts heuristically.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import tempfile

from lumix_g7 import LumixCamera
from lumix_g7.experiment import (
    read_manifest,
    rebuild_manifest_index,
    series_slot_status,
    validate_experiment,
)
from lumix_g7.sidecar import CAPTURE_JOURNAL_FILENAME, read_pending_provenance
from lumix_g7.sidecar import read_raw_sidecar
from lumix_g7.roi import AnalysisRoi
from lumix_g7.measurement import (
    ANALYSIS_CSV_COLUMNS,
    analyze_raw_record,
    analysis_record_to_row,
)
from lumix_g7.optimizer import raw_exposure_offset_ev
from lumix_g7.recovery import (
    inspect_recovery_directory,
    recover_directory,
)


EXPERIMENT_ANALYSIS_CSV_COLUMNS = (
    "series_index",
    "planned_time",
    "RAW_EV",
    *ANALYSIS_CSV_COLUMNS,
)


def _experiment_subdir(root: Path, name: str) -> Path:
    """Return one real direct-child experiment artifact directory.
    
    The directory must exist, must not be a symlink, and must resolve directly
    inside the experiment root. This containment check prevents offline services
    from following artifact paths outside the experiment.
    """
    root = Path(root)
    if root.is_symlink():
        raise RuntimeError(f"refusing symlinked experiment root: {root}")
    directory = root / name
    if directory.is_symlink() or not directory.is_dir():
        raise RuntimeError(f"{name}/ missing or a symlink: {directory}")
    if directory.resolve().parent != root.resolve():
        raise RuntimeError(f"{name}/ escapes experiment root: {directory}")
    return directory


def _experiment_layout(root: Path) -> tuple[Path, Path]:
    """Validate and return the experiment's ``reference`` and ``series`` directories.
    
    The manifest itself must not be a symlink, and both artifact directories are
    validated through the same direct-child containment rule.
    """
    root = Path(root)
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink():
        raise RuntimeError(f"refusing symlinked experiment manifest: {manifest_path}")
    return (
        _experiment_subdir(root, "reference"),
        _experiment_subdir(root, "series"),
    )


def _validate_reference_recovery_context(
    manifest: dict,
    reference_dir: Path,
    selection: tuple[str, Path | None] | None,
) -> None:
    """Reject ambiguous recovery state inside the definitive reference directory.
    
    When transient provenance exists, only artifacts belonging to that exact
    reference recovery state may coexist locally. A registered reference and
    transient provenance are mutually exclusive.
    """
    if selection is None:
        return
    if manifest["reference"] is not None:
        raise RuntimeError("registered reference cannot have transient provenance")
    kind, pending_path = selection
    journal_name = CAPTURE_JOURNAL_FILENAME
    if kind == "journal" and pending_path is None:
        allowed = {journal_name}
    elif kind in ("pending", "reconcile") and pending_path is not None:
        pending = read_pending_provenance(pending_path)
        raw_name = pending["raw_filename"]
        raw_path = Path(raw_name)
        if (
            raw_path.name != raw_name
            or not raw_name.endswith(".RW2")
            or pending_path.name[: -len(".pending.json")] != raw_path.stem
        ):
            raise RuntimeError(
                f"pending reference identity is not a direct matching RAW: {pending_path}"
            )
        allowed = {pending_path.name, raw_name, raw_path.with_suffix(".json").name}
        if kind == "reconcile":
            allowed.add(journal_name)
    else:
        raise RuntimeError(f"invalid reference recovery selection: {selection!r}")
    resolved_dir = reference_dir.resolve()
    for artifact in reference_dir.iterdir():
        if artifact.name not in allowed:
            raise RuntimeError(
                f"reference transient coexists with unrelated artifact: "
                f"{artifact.name}"
            )
        if artifact.is_symlink() or not artifact.is_file():
            raise RuntimeError(
                f"reference recovery artifact is non-file or symlink: {artifact}"
            )
        if artifact.resolve().parent != resolved_dir:
            raise RuntimeError(
                f"reference recovery artifact escapes reference/: {artifact}"
            )


def _require_unchanged_selection(
    output_dir: Path,
    expected: tuple[str, Path | None] | None,
) -> tuple[str, Path | None] | None:
    """Re-inspect transient recovery state and reject a stale preflight decision.
    
    Recovery selection is intentionally checked again immediately before mutation
    so a concurrent or intervening filesystem change cannot be acted on blindly.
    """
    current = inspect_recovery_directory(output_dir)
    if current != expected:
        raise RuntimeError(
            f"recovery state changed during preflight for {output_dir}"
        )
    return current


def _is_experiment_like(target: Path) -> bool:
    """Return whether a path exposes signals of an experiment root."""
    target = Path(target)
    for name in ("manifest.json", "reference", "series"):
        candidate = target / name
        if candidate.exists() or candidate.is_symlink():
            return True
    return False


def _check_artifact_bypass(target: Path) -> None:
    """Prevent direct recovery of ``reference/`` or ``series/`` inside an experiment.
    
    Experiment artifact directories must be recovered through the experiment root
    so structural and manifest-level ownership checks cannot be bypassed.
    """
    target = Path(target)
    if target.name not in ("reference", "series"):
        return
    parent = target.parent
    # Artifact-level recovery must not bypass experiment-level ownership checks.
    if _is_experiment_like(parent):
        # Resolve the relationship conservatively before rejecting the bypass.
        try:
            if target.resolve().parent == parent.resolve():
                raise RuntimeError(
                    f"refusing to recover experiment artifact directory directly: {target}; pass the experiment root {parent} instead"
                )
        except OSError:
            raise RuntimeError(
                f"refusing to recover experiment artifact directory directly: {target}; pass the experiment root {parent} instead"
            )


def recover_standalone_directory(
    target: Path,
    *,
    host: str = "192.168.54.1",
    download_attempts: int = 3,
) -> tuple[str, Path, int]:
    """Recover one non-experiment acquisition directory conservatively.
    
    The directory is inspected before the camera is opened, then inspected again
    before recovery. Exactly one unambiguous persisted recovery state is required;
    otherwise the operation stops without mutation.
    """
    if isinstance(download_attempts, bool) or not isinstance(download_attempts, int) or download_attempts < 1:
        raise ValueError("download_attempts must be an integer >= 1")
    target = Path(target)
    _check_artifact_bypass(target)
    # Detect and validate recovery state before creating any camera session.
    selection = inspect_recovery_directory(target)
    if selection is None:
        raise RuntimeError(f"no *.pending.json and no capture journal found in {target}")
    with LumixCamera(host) as camera:
        current = _require_unchanged_selection(target, selection)
        result = recover_directory(
            camera,
            output_dir=target,
            selection=current,
            download_attempts=download_attempts,
        )
    if result is None:
        raise RuntimeError(f"no recovery selection in {target}")
    return result


def inspect_experiment_recovery(
    root: Path,
) -> tuple[dict, tuple[str, Path | None] | None, tuple[str, Path | None] | None]:
    """Perform a read-only recovery preflight across experiment artifact directories.
    
    The function validates experiment layout, reads the manifest, inspects
    ``reference/`` and ``series/`` independently, and verifies that any reference
    transient is compatible with the current manifest state.
    """
    root = Path(root)
    if root.is_symlink():
        raise RuntimeError(f"refusing symlinked experiment root: {root}")
    reference_dir, series_dir = _experiment_layout(root)
    manifest = read_manifest(root)
    reference_selection = inspect_recovery_directory(reference_dir)
    series_selection = inspect_recovery_directory(series_dir)
    _validate_reference_recovery_context(
        manifest, reference_dir, reference_selection
    )
    return (
        manifest,
        reference_selection,
        series_selection,
    )


def recover_experiment(
    root: Path,
    *,
    host: str = "192.168.54.1",
    download_attempts: int = 3,
) -> dict:
    """Recover unambiguous experiment provenance and rebuild redundant indexes.
    
    Reference and series recovery are handled only through their validated
    transient states. Series ownership is checked against the authoritative slot
    model before mutation. After recovery, the manifest index is rebuilt from
    durable local truth; acquisition does not continue here.
    """
    if isinstance(download_attempts, bool) or not isinstance(download_attempts, int) or download_attempts < 1:
        raise ValueError("download_attempts must be an integer >= 1")
    root = Path(root)
    manifest, reference_selection, series_selection = inspect_experiment_recovery(root)
    reference_dir, series_dir = _experiment_layout(root)
    if series_selection is not None:
        # Validate series-slot ownership before any reference recovery mutates local truth.
        series_slot_status(root)
    if reference_selection is None and series_selection is None:
        _require_unchanged_selection(reference_dir, None)
        _require_unchanged_selection(series_dir, None)
        return rebuild_manifest_index(root)
    with LumixCamera(host) as camera:
        if reference_selection is not None:
            current_reference_selection = _require_unchanged_selection(
                reference_dir, reference_selection
            )
            _validate_reference_recovery_context(
                manifest,
                reference_dir,
                current_reference_selection,
            )
            recover_directory(
                camera,
                output_dir=reference_dir,
                selection=current_reference_selection,
                download_attempts=download_attempts,
            )
        if series_selection is not None:
            current_series_selection = _require_unchanged_selection(
                series_dir, series_selection
            )
            series_slot_status(root)
            recover_directory(
                camera,
                output_dir=series_dir,
                selection=current_series_selection,
                download_attempts=download_attempts,
            )
            series_slot_status(root)
    return rebuild_manifest_index(root)


def validate_service(root: Path) -> dict:
    """Validate an experiment entirely offline and without mutation."""
    _experiment_layout(root)
    return validate_experiment(root)


def rebuild_manifest_service(root: Path) -> dict:
    """Rebuild reference and inventory indexes of an existing experiment.
    
    The manifest remains the same experiment definition; only redundant indexes are
    reconciled from durable local artifacts.
    """
    _experiment_layout(root)
    return rebuild_manifest_index(root)


def analyze_experiment(root: Path) -> dict:
    """Regenerate ``analysis.csv`` from completed series RAWs and sidecars.
    
    Only slots currently classified ``COMPLETE`` are analyzed, in explicit
    ``series_index`` order. Requested settings and ROI come from each final sidecar,
    while RAW-derived metrics are recomputed from the local RAW file. Output is
    written atomically and uses portable experiment-relative RAW paths.
    """
    root = Path(root)
    _experiment_layout(root)
    manifest = validate_experiment(root)
    output = root / "analysis.csv"
    if output.is_symlink() or (output.exists() and not output.is_file()):
        raise RuntimeError(f"analysis output is non-file or symlink: {output}")
    if output.resolve().parent != root.resolve():
        raise RuntimeError(f"analysis output escapes experiment root: {output}")

    plan = manifest["series_plan"]
    rows: list[list[str]] = []
    if all(plan[name] is not None for name in ("planned_start", "interval_seconds", "requested_count")):
        slots = series_slot_status(root)
        for slot in sorted(
            (entry for entry in slots if entry["status"] == "COMPLETE"),
            key=lambda entry: entry["series_index"],
        ):
            raw_path = root / slot["raw_path"]
            sidecar = read_raw_sidecar(raw_path.with_suffix(".json"))
            host_timestamp = datetime.fromisoformat(sidecar["host_timestamp"])
            if host_timestamp.tzinfo is None:
                raise RuntimeError(f"sidecar host timestamp is naive: {raw_path}")
            record = analyze_raw_record(
                raw_path,
                AnalysisRoi.from_dict(sidecar["roi"]),
                host_timestamp,
                requested_iso=sidecar["requested"]["iso"],
                requested_shutter_seconds=sidecar["requested"]["shutter_seconds"],
                requested_aperture=sidecar["requested"]["aperture"],
            )
            portable_record = replace(record, raw_path=slot["raw_path"])
            rows.append(
                [
                    str(slot["series_index"]),
                    slot["planned_time"].isoformat(),
                    f"{raw_exposure_offset_ev(record.roi_metrics):.4f}",
                    *analysis_record_to_row(portable_record),
                ]
            )

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=root,
            prefix=".analysis-",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            writer = csv.writer(temporary)
            writer.writerow(EXPERIMENT_ANALYSIS_CSV_COLUMNS)
            writer.writerows(rows)
        temporary_path.replace(output)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
    return {
        "experiment_id": manifest["experiment_id"],
        "output_path": output,
        "series_frames": len(rows),
    }


def _summary_line(prefix: str, manifest: dict) -> str:
    return (
        f"{prefix} experiment_id={manifest['experiment_id']} "
        f"reference={manifest['reference'] or '-'} "
        f"series_frames={len(manifest['inventory'])}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    recover = subparsers.add_parser("recover")
    recover.add_argument("target", type=Path)
    recover.add_argument("--host", default="192.168.54.1")

    validate = subparsers.add_parser("validate")
    validate.add_argument("experiment_root", type=Path)

    rebuild = subparsers.add_parser(
        "rebuild-manifest",
        help="rebuild reference and inventory indexes of an existing Manifest V1; never recreates a missing manifest",
    )
    rebuild.add_argument("experiment_root", type=Path)

    analyze = subparsers.add_parser("analyze")
    analyze.add_argument("experiment_root", type=Path)

    args = parser.parse_args(argv)
    if args.command == "recover":
        target = Path(args.target)
        _check_artifact_bypass(target)
        if _is_experiment_like(target):
            manifest = recover_experiment(
                target,
                host=args.host,
            )
            print(_summary_line("RECOVERED", manifest))
        else:
            item_id, raw_path, size = recover_standalone_directory(
                target,
                host=args.host,
            )
            print(f"RECOVERED item_id={item_id!r} filename={raw_path.name!r} bytes={size}")
    elif args.command == "validate":
        print(_summary_line("VALID", validate_service(args.experiment_root)))
    elif args.command == "rebuild-manifest":
        print(_summary_line("REBUILT", rebuild_manifest_service(args.experiment_root)))
    else:
        result = analyze_experiment(args.experiment_root)
        print(
            f"ANALYZED experiment_id={result['experiment_id']} "
            f"series_frames={result['series_frames']} output=analysis.csv"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
