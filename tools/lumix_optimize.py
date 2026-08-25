"""
Lumix G7 Vision — Exposure optimization tool

Provides the operator-facing workflow that combines a completed setup with
measured RAW exposure search, optional temporal-SNR replicas, and creation of a
new experiment configured with the selected acquisition settings.

ISO and aperture remain operator choices; only shutter is searched
automatically. Every optimization decision is grounded in acquired RAW data,
and the selected SAFE measurement is reused as the first member of any temporal
SNR group rather than captured again.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import argparse
import csv
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence
from uuid import uuid4

from lumix_g7 import SHUTTER_DISPLAY_BY_RAW, SHUTTER_SPEED_UNSUPPORTED, LumixCamera, shutter_seconds
from lumix_g7.acquisition import (
    PendingDownloadError,
    apply_settings,
    capture_and_stage_download,
    finalize_download_with_sidecar,
)
from lumix_g7.analysis.metrics import SiteTemporalSnr, frame_temporal_snr, site_metrics_from_frame
from lumix_g7.analysis.raw import load_raw_frame
from lumix_g7.experiment import create_experiment
from lumix_g7.measurement import (
    ANALYSIS_CSV_COLUMNS,
    METRICS_CSV_COLUMNS,
    RawAnalysisRecord,
    analyze_raw_record,
    append_analysis_csv,
    append_metrics_csv,
)
from lumix_g7.optimizer import (
    SAFE,
    ShutterEntry,
    SiteMetrics,
    _start_shutter_for_aperture,
    _start_shutter_for_iso,
    build_shutter_table,
    classify_exposure,
    find_target_shutter,
    raw_exposure_offset_ev,
)
from lumix_g7.roi import AnalysisRoi, map_roi
from lumix_g7.sidecar import set_sidecar_measurement
from lumix_setup import SETUP_FILENAME, SETUP_JPEG_FILENAME, SETUP_ROI_JPEG_FILENAME, read_setup_json

OPTIMIZE_RAW_DIRNAME = "raws"
ANALYSIS_CSV_FILENAME = "analysis.csv"
METRICS_CSV_FILENAME = "metrics.csv"


@dataclass(frozen=True)
class ExposureEvaluation:
    """Measured result of one real RAW exposure evaluation.
    
    The record keeps the requested camera configuration together with the downloaded
    RAW path, per-site metrics, exposure state, optional RAW_EV, acquisition time,
    and the RAW-space analysis ROI.
    """

    iso: int
    aperture: str
    shutter: str
    raw_path: Path
    site_metrics: tuple[SiteMetrics, ...]
    exposure_state: str
    raw_ev: float | None
    host_timestamp: datetime | None = None
    analysis_roi: AnalysisRoi | None = None


def evaluate_real_raw_exposure(
    camera: LumixCamera,
    *,
    iso: int,
    aperture: str,
    shutter: str,
    output_dir: Path,
    roi: AnalysisRoi | None = None,
    host_clock: Callable[[], datetime] | None = None,
    measurement_id: str | None = None,
    snr_esample: int | None = None,
) -> ExposureEvaluation:
    """Acquire and evaluate one real RAW at an explicit camera configuration.
    
    The requested ISO, aperture, and shutter are applied before a single physical
    capture. The downloaded RAW is finalized with provenance, mapped into the setup
    ROI when present, converted into per-site exposure metrics, and classified.
    
    ``RAW_EV`` is reported only when the measured data support it. A non-SAFE frame
    may therefore carry ``raw_ev=None`` rather than an invented numeric value.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    applied = apply_settings(camera, iso, aperture, shutter)

    with camera.media_mode():
        baseline = list(camera.get_media_list())

    if host_clock is None:
        host_clock = lambda: datetime.now().astimezone()
    host_timestamp = host_clock()
    if host_timestamp.tzinfo is None:
        raise ValueError(
            "host_timestamp must be timezone-aware; the clock returned a "
            "naive datetime"
        )

    _item, _resource, _filename, destination, _size, shutter_seconds_val, _new = (
        capture_and_stage_download(
            camera,
            output_dir=output_dir,
            baseline=baseline,
            host_timestamp=host_timestamp,
            requested_iso=iso,
            requested_aperture=aperture,
            requested_shutter=shutter,
            source_roi=roi,
            measurement_id=measurement_id,
            snr_esample=snr_esample,
            settle_seconds=(applied["shutter_seconds"] or 0.0) + 3.0,
        )
    )

    frame = load_raw_frame(destination)
    analysis_roi = None
    if roi is not None:
        analysis_roi = map_roi(
            roi,
            frame.metadata.visible_width,
            frame.metadata.visible_height,
        )
    if analysis_roi is None:
        sidecar_roi = AnalysisRoi(
            0,
            0,
            frame.metadata.visible_width,
            frame.metadata.visible_height,
            image_width=frame.metadata.visible_width,
            image_height=frame.metadata.visible_height,
        )
    else:
        sidecar_roi = analysis_roi
    finalize_download_with_sidecar(
        frame,
        destination=destination,
        host_timestamp=host_timestamp,
        roi=sidecar_roi,
        requested_iso=iso,
        requested_aperture=aperture,
        requested_shutter_seconds=shutter_seconds_val,
        measurement_id=measurement_id,
        snr_esample=snr_esample,
    )
    sites = site_metrics_from_frame(frame, roi=analysis_roi)
    exposure_state = classify_exposure(sites)
    try:
        raw_ev = raw_exposure_offset_ev(sites)
    except ValueError:
        if exposure_state == SAFE:
            raise
        raw_ev = None
    return ExposureEvaluation(
        iso=iso,
        aperture=aperture,
        shutter=shutter,
        raw_path=destination,
        site_metrics=sites,
        exposure_state=exposure_state,
        raw_ev=raw_ev,
        host_timestamp=host_timestamp,
        analysis_roi=analysis_roi,
    )


def default_shutter_table() -> tuple[ShutterEntry, ...]:
    """Return the complete supported G7 shutter table without applying a cap."""
    entries = [
        ShutterEntry(display=display, seconds=seconds)
        for raw, display in SHUTTER_DISPLAY_BY_RAW.items()
        if raw not in SHUTTER_SPEED_UNSUPPORTED
        and (seconds := shutter_seconds(display)) is not None
    ]
    return build_shutter_table(entries)


@dataclass(frozen=True)
class RealTargetShutterResult:
    """Result of a measured shutter-target search.
    
    ``evaluations`` contains the actual acquired candidate records considered by the
    search, while the selected shutter is restricted to the optimizer's measured
    SAFE choice.
    """

    selected_shutter: str | None
    selected_raw_ev: float | None
    termination: str
    target_unbracketed: bool
    evaluations: tuple[ExposureEvaluation, ...]


def find_real_target_shutter(
    camera: LumixCamera,
    *,
    iso: int,
    aperture: str,
    output_dir: Path,
    shutter_table: Sequence[ShutterEntry] | None = None,
    start_shutter: str | None = None,
    max_shutter_seconds: float | None = 4.0,
    evaluate_exposure: Callable[..., ExposureEvaluation] | None = None,
    roi: AnalysisRoi | None = None,
) -> RealTargetShutterResult:
    """Search supported shutters using measured exposure states and RAW_EV values.
    
    Each candidate evaluation corresponds to a real acquisition supplied by
    ``evaluate_exposure``. Selection is delegated to the pure optimizer and is
    therefore restricted to measured SAFE candidates; no photographic response is
    simulated or interpolated here.
    """
    table = (
        tuple(shutter_table) if shutter_table is not None else default_shutter_table()
    )
    start_index: int | None = None
    if start_shutter is not None:
        matches = [
            index
            for index, entry in enumerate(table)
            if entry.display == start_shutter
        ]
        if not matches:
            raise ValueError(
                f"start shutter {start_shutter!r} is not in the shutter table"
            )
        start_index = matches[0]

    if evaluate_exposure is None:
        evaluate_exposure = evaluate_real_raw_exposure

    records: list[ExposureEvaluation] = []

    def evaluate(index: int) -> tuple[str, float | None]:
        result = evaluate_exposure(
            camera,
            iso=iso,
            aperture=aperture,
            shutter=table[index].display,
            output_dir=output_dir,
            roi=roi,
        )
        records.append(result)
        return result.exposure_state, result.raw_ev

    search = find_target_shutter(
        evaluate,
        table,
        start_index=start_index,
        max_shutter_seconds=max_shutter_seconds,
    )

    selected_shutter = (
        None
        if search.selected_index is None
        else table[search.selected_index].display
    )
    return RealTargetShutterResult(
        selected_shutter=selected_shutter,
        selected_raw_ev=search.selected_raw_ev,
        termination=search.termination,
        target_unbracketed=search.target_unbracketed,
        evaluations=tuple(records),
    )


SHARPNESS_HELP = (
    "sharpness is a comparative metric: meaningful comparisons need the "
    "same ROI/scene/geometry/focus and reasonably comparable exposures; "
    "ISO noise can affect it"
)


def _numeric_cell(value) -> str:
    return "" if value is None else f"{value:g}"


def _table_line(cells) -> str:
    return "  ".join(f"{cell:>12}" for cell in cells)


def _report_pending(display: Callable[[str], None], output_dir: Path, exc: PendingDownloadError) -> None:
    display(exc.pending.summary())
    display(f"recover with: lumix_offline.py recover {output_dir}")


def _show_measurement(
    display: Callable[[str], None],
    record: RawAnalysisRecord,
    shutter: str,
    requested_iso: int,
    measured_shutter_seconds: float,
) -> None:
    # Keep a compact single-line record before the detailed measurement table.
    states = (record.exposure_state_roi, record.exposure_state_full)
    states_text = ""
    if any(state != "SAFE" for state in states):
        states_text = (
            f"exposure_state_roi={record.exposure_state_roi} "
            f"exposure_state_full={record.exposure_state_full} "
        )
    try:
        raw_ev_cell = f"{raw_exposure_offset_ev(record.roi_metrics):.4f}"
    except ValueError:
        raw_ev_cell = "-"
    display(
        f"MEASURED iso={record.requested_iso} "
        f"aperture={record.requested_aperture} "
        f"shutter={shutter} "
        f"RAW_EV={raw_ev_cell} "
        f"{states_text}"
        f"sharpness_mean={record.sharpness_mean:.4f} "
        f"focal_length_mm={record.focal_length_mm} "
        f"acquisition_settings_match={record.acquisition_settings_match} "
        f"raw_filename={record.raw_filename}"
    )
    # Prefer RAW readback values when available, with requested values only as fallback.
    by_label = {site.label: site for site in record.roi_metrics}
    g1 = by_label.get("G1")
    g2 = by_label.get("G2")
    iso = record.raw_iso if record.raw_iso is not None else float(requested_iso)
    aperture = (
        record.raw_aperture
        if record.raw_aperture is not None
        else (
            float(record.requested_aperture)
            if record.requested_aperture is not None
            else None
        )
    )
    shutter_seconds_val = (
        record.raw_shutter_seconds
        if record.raw_shutter_seconds is not None
        else measured_shutter_seconds
    )
    display("CURRENT — MEASURED")
    display(
        _table_line(
            (
                "ISO",
                "aperture",
                "shutter_s",
                "RAW_EV",
                "G1_p99.9",
                "G2_p99.9",
                "G1_p99.99",
                "G2_p99.99",
                "G1_clip",
                "G2_clip",
                "sharpness",
                "focal_mm",
            )
        )
    )
    display(
        _table_line(
            (
                _numeric_cell(iso),
                _numeric_cell(aperture),
                _numeric_cell(shutter_seconds_val),
                f"{raw_exposure_offset_ev(record.roi_metrics):.4f}",
                _numeric_cell(None if g1 is None else g1.p99_9),
                _numeric_cell(None if g2 is None else g2.p99_9),
                _numeric_cell(None if g1 is None else g1.p99_99),
                _numeric_cell(None if g2 is None else g2.p99_99),
                _numeric_cell(None if g1 is None else g1.clipped_fraction),
                _numeric_cell(None if g2 is None else g2.clipped_fraction),
                _numeric_cell(record.sharpness_mean),
                _numeric_cell(record.focal_length_mm),
            )
        )
    )


def _show_snr(display, metrics) -> None:
    """Display measured temporal-SNR metrics for the four CFA sites."""
    display("SNR — MEASURED")
    display(
        _table_line(
            (
                "site",
                "frames",
                "signal_mean",
                "temporal_noise",
                "SNR",
                "SNR_dB",
                "valid_count",
                "excluded_clipped_count",
            )
        )
    )
    for metric in metrics:
        display(
            _table_line(
                (
                    metric.label,
                    str(metric.frame_count),
                    f"{metric.signal_mean:g}",
                    f"{metric.temporal_noise:g}",
                    f"{metric.snr_linear:g}",
                    f"{metric.snr_db:g}",
                    str(metric.valid_count),
                    str(metric.excluded_clipped_count),
                )
            )
        )


def _measure_temporal_snr(
    display,
    evaluate_exposure,
    camera,
    *,
    iso: int,
    aperture: str,
    shutter: str,
    output_dir: Path,
    roi: AnalysisRoi,
    safe_raw_path,
    analysis_roi,
    measurement_id: str,
    snr_esample: int,
) -> tuple[SiteTemporalSnr, ...] | None:
    """Acquire deliberate same-setting replicas and compute temporal SNR.
    
    The already selected SAFE RAW is the first member of the measurement group.
    Only the additional replicas are captured here. If any replica is not SAFE, or
    if the frames cannot form a valid temporal-SNR stack, no replacement exposure is
    invented and the SNR result remains unavailable.
    """
    replicas = []
    for index in range(1, snr_esample):
        try:
            evaluation = evaluate_exposure(
                camera,
                iso=iso,
                aperture=aperture,
                shutter=shutter,
                output_dir=output_dir,
                roi=roi,
                measurement_id=measurement_id,
                snr_esample=snr_esample,
            )
        except PendingDownloadError as exc:
            _report_pending(display, output_dir, exc)
            raise
        if evaluation.exposure_state != "SAFE":
            display(
                f"SNR replica {index} not SAFE "
                f"(state: {evaluation.exposure_state}): no valid temporal "
                "SNR measurement, no further replicas captured"
            )
            return None
        replicas.append(evaluation)
    try:
        frames = [
            load_raw_frame(path)
            for path in (
                safe_raw_path,
                *(evaluation.raw_path for evaluation in replicas),
            )
        ]
        metrics = frame_temporal_snr(frames, roi=analysis_roi)
    except ValueError as exc:
        display(f"SNR unavailable: {exc}")
        return None
    _show_snr(display, metrics)
    return metrics


def _run_guided_session(
    camera: LumixCamera,
    *,
    output_dir: Path,
    csv_path: Path,
    metrics_csv: Path,
    roi: AnalysisRoi,
    start_iso: int,
    start_aperture: str,
    start_shutter: str,
    max_shutter_seconds: float | None = 4.0,
    snr_esample: int = 3,
    prompt: Callable[[str], str] = input,
    display: Callable[[str], None] = print,
    evaluate_exposure: Callable[..., ExposureEvaluation] | None = None,
) -> RawAnalysisRecord | None:
    """Run the operator-guided optimization loop.
    
    For the current operator-selected ISO and aperture, shutter is searched from
    real RAW measurements. The operator may then change ISO or aperture, repeat the
    measurement, accept the selected configuration, or stop without selection.
    
    A selected SAFE RAW becomes the authoritative measurement for that decision and
    is reused as the first temporal-SNR frame. ISO and aperture are never optimized
    automatically.
    """
    if snr_esample < 2:
        raise ValueError("snr_esample must be at least 2")
    if evaluate_exposure is None:
        evaluate_exposure = evaluate_real_raw_exposure
    if not output_dir.is_dir():
        raise RuntimeError(f"output directory missing: {output_dir}")

    table = default_shutter_table()
    display(SHARPNESS_HELP)
    iso = start_iso
    aperture = start_aperture
    shutter = start_shutter
    last_shutter = start_shutter
    measured_seconds: float | None = None
    last_raw_iso: int | None = None
    last_raw_aperture: float | None = None

    while True:
        try:
            search = find_real_target_shutter(
                camera,
                iso=iso,
                aperture=aperture,
                output_dir=output_dir,
                shutter_table=table,
                start_shutter=shutter,
                max_shutter_seconds=max_shutter_seconds,
                roi=roi,
                evaluate_exposure=evaluate_exposure,
            )
        except PendingDownloadError as exc:
            _report_pending(display, output_dir, exc)
            raise
        if search.selected_shutter is None:
            display(
                f"NO_SAFE iso={iso} aperture={aperture}: "
                f"no SAFE shutter below the cap"
            )
            choice = prompt("next (iso N, f X, q=quit): ").strip().lower()
        else:
            matched = next(
                evaluation
                for evaluation in search.evaluations
                if evaluation.shutter == search.selected_shutter
            )
            selected_seconds = next(entry.seconds for entry in table if entry.display == matched.shutter)
            record = analyze_raw_record(
                matched.raw_path,
                matched.analysis_roi,
                matched.host_timestamp,
                requested_iso=iso,
                requested_shutter_seconds=selected_seconds,
                requested_aperture=float(aperture),
            )
            selected_sidecar = matched.raw_path.with_suffix(".json")
            measurement_id = uuid4().hex
            set_sidecar_measurement(
                selected_sidecar, measurement_id, snr_esample
            )
            append_analysis_csv(csv_path, record)
            last_shutter = matched.shutter
            measured_seconds = record.raw_shutter_seconds or selected_seconds
            last_raw_iso = (
                None if record.raw_iso is None else int(record.raw_iso)
            )
            last_raw_aperture = record.raw_aperture
            _show_measurement(display, record, matched.shutter, iso, measured_seconds)
            if search.target_unbracketed:
                display(
                    f"TARGET_UNBRACKETED RAW_EV={search.selected_raw_ev:.4f}"
                )
            snr_metrics = _measure_temporal_snr(
                display,
                evaluate_exposure,
                camera,
                iso=iso,
                aperture=aperture,
                shutter=matched.shutter,
                output_dir=output_dir,
                roi=roi,
                safe_raw_path=matched.raw_path,
                analysis_roi=matched.analysis_roi,
                measurement_id=measurement_id,
                snr_esample=snr_esample,
            )
            append_metrics_csv(metrics_csv, record, snr_esample, snr_metrics)
            choice = prompt("next: iso N=manual ISO, f X=aperture, r=repeat, use=select, q=quit: ").strip().lower()
            if choice == "use":
                return record

        if choice in ("", "q", "quit"):
            return None
        if choice == "r":
            shutter = last_shutter
            continue
        if choice.startswith("f "):
            try:
                new_aperture = float(choice[2:].strip())
            except ValueError:
                display("invalid aperture: expected a number")
                continue
            if new_aperture <= 0:
                display("invalid aperture: expected a positive number")
                continue
            if measured_seconds is None:
                display("cannot derive a start shutter without a measured one")
                continue
            from_aperture = (
                last_raw_aperture
                if last_raw_aperture is not None
                else float(aperture)
            )
            shutter = _start_shutter_for_aperture(
                table,
                measured_seconds,
                from_aperture,
                new_aperture,
                max_shutter_seconds,
            )
            aperture = f"{new_aperture:g}"
            continue
        if choice.startswith("iso "):
            try:
                new_iso = int(choice[4:].strip())
            except ValueError:
                display("invalid ISO: expected an integer")
                continue
            if new_iso <= 0:
                display("invalid ISO: expected a positive integer")
                continue
            if measured_seconds is None:
                display("cannot derive a start shutter without a measured one")
                continue
            from_iso = last_raw_iso if last_raw_iso is not None else iso
            shutter = _start_shutter_for_iso(
                table, measured_seconds, from_iso, new_iso, max_shutter_seconds
            )
            iso = new_iso
            continue
        display("unrecognized choice")



def _require_path(p, name="path"):
    if not isinstance(p, Path):
        raise TypeError(f"{name} must be a Path")


def _is_symlink(p: Path) -> bool:
    try:
        return p.is_symlink()
    except OSError:
        return False


def load_completed_setup(setup_workspace: Path) -> tuple[dict, AnalysisRoi]:
    _require_path(setup_workspace, "setup_workspace")
    if _is_symlink(setup_workspace):
        raise RuntimeError(f"refusing symlinked setup_workspace: {setup_workspace}")
    if not setup_workspace.is_dir():
        raise RuntimeError(f"setup_workspace missing or not a directory: {setup_workspace}")
    # A completed setup workspace has one exact top-level artifact set.
    expected = {SETUP_JPEG_FILENAME, SETUP_ROI_JPEG_FILENAME, SETUP_FILENAME}
    try:
        entries = [e.name for e in setup_workspace.iterdir()]
    except OSError as exc:
        raise RuntimeError(f"failed to scan setup_workspace: {exc}") from exc
    entry_set = set(entries)
    if entry_set != expected:
        missing = sorted(expected - entry_set)
        extra = sorted(entry_set - expected)
        if missing:
            raise RuntimeError(f"setup_workspace missing {missing}")
        if extra:
            raise RuntimeError(f"setup_workspace contains unexpected {extra}")
    for fname in expected:
        p = setup_workspace / fname
        if _is_symlink(p):
            raise RuntimeError(f"refusing symlinked {fname}: {p}")
        if not p.is_file():
            raise RuntimeError(f"{fname} missing or not a regular file: {p}")
    payload = read_setup_json(setup_workspace)
    roi = AnalysisRoi.from_dict(payload["roi"])
    return payload, roi


def prepare_optimize_workspace(workspace: Path) -> tuple[Path, Path, Path]:
    _require_path(workspace, "workspace")
    if _is_symlink(workspace):
        raise RuntimeError(f"refusing symlinked workspace: {workspace}")
    raw_dir = workspace / OPTIMIZE_RAW_DIRNAME
    analysis_csv = workspace / ANALYSIS_CSV_FILENAME
    metrics_csv = workspace / METRICS_CSV_FILENAME

    if not workspace.exists():
        # Workspace creation is allowed only inside an existing real parent directory.
        parent = workspace.parent
        if not parent.is_dir() or _is_symlink(parent):
            raise RuntimeError(f"workspace parent missing or not a directory: {parent}")
        try:
            workspace.mkdir()
        except OSError as exc:
            raise RuntimeError(f"failed to create workspace: {exc}") from exc
        try:
            raw_dir.mkdir()
        except OSError as exc:
            raise RuntimeError(f"failed to create raws: {exc}") from exc
        return raw_dir, analysis_csv, metrics_csv

    # Existing workspaces are accepted only when their structure is already compatible.
    if not workspace.is_dir():
        raise RuntimeError(f"workspace is not a directory: {workspace}")
    if _is_symlink(workspace):
        raise RuntimeError(f"refusing symlinked workspace: {workspace}")
    allowed = {OPTIMIZE_RAW_DIRNAME, ANALYSIS_CSV_FILENAME, METRICS_CSV_FILENAME}
    try:
        names = [e.name for e in workspace.iterdir()]
    except OSError as exc:
        raise RuntimeError(f"failed to scan workspace: {exc}") from exc
    if not names:
        # An empty workspace can be initialized without discarding existing data.
        try:
            raw_dir.mkdir()
        except OSError as exc:
            raise RuntimeError(f"failed to create raws: {exc}") from exc
        return raw_dir, analysis_csv, metrics_csv
    # Non-empty workspaces may contain only known optimization artifacts.
    unknown = sorted(set(names) - allowed)
    if unknown:
        raise RuntimeError(f"unknown top-level entries: {unknown}")
    # A non-empty optimization workspace must already contain its RAW directory.
    if OPTIMIZE_RAW_DIRNAME not in names:
        raise RuntimeError("raws/ missing in non-empty workspace")
    if _is_symlink(raw_dir):
        raise RuntimeError(f"refusing symlinked raws: {raw_dir}")
    if not raw_dir.is_dir():
        raise RuntimeError(f"raws is not a directory: {raw_dir}")
    for fname in (ANALYSIS_CSV_FILENAME, METRICS_CSV_FILENAME):
        p = workspace / fname
        if _is_symlink(p):
            raise RuntimeError(f"refusing symlinked {fname}: {p}")
        if p.exists() and not p.is_file():
            raise RuntimeError(f"{fname} is not a regular file: {p}")
    return raw_dir, analysis_csv, metrics_csv


def _validate_csv_header(path: Path, expected):
    if _is_symlink(path):
        raise RuntimeError(f"refusing symlinked csv: {path}")
    if not path.is_file():
        return
    if path.stat().st_size == 0:
        return
    try:
        with path.open("r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            first = next(reader, None)
    except OSError as exc:
        raise RuntimeError(f"failed to read {path}: {exc}") from exc
    if first is None:
        return
    if tuple(first) != tuple(expected):
        raise RuntimeError(f"{path.name} header mismatch: {first!r} != {list(expected)!r}")


def preflight_experiment_root(root: Path) -> Path:
    _require_path(root, "root")
    if _is_symlink(root):
        raise RuntimeError(f"refusing symlinked root: {root}")
    if not root.exists():
        parent = root.parent
        if not parent.is_dir() or _is_symlink(parent):
            raise RuntimeError(f"root parent missing or not a directory: {parent}")
        return root
    if not root.is_dir():
        raise RuntimeError(f"root is not a directory: {root}")
    if _is_symlink(root):
        raise RuntimeError(f"refusing symlinked root: {root}")
    try:
        contents = list(root.iterdir())
    except OSError as exc:
        raise RuntimeError(f"failed to scan root: {exc}") from exc
    if contents:
        raise RuntimeError(f"refusing non-empty root: {root}")
    return root


def _check_separation(setup_ws: Path, optimize_ws: Path, experiment_root: Path):
    # The three workflow locations must represent distinct filesystem roots.
    if setup_ws.resolve() == optimize_ws.resolve():
        raise RuntimeError("optimize_workspace == setup_workspace")
    if experiment_root.resolve() == setup_ws.resolve():
        raise RuntimeError("experiment_root == setup_workspace")
    if experiment_root.resolve() == optimize_ws.resolve():
        raise RuntimeError("experiment_root == optimize_workspace")
    # Nesting is also forbidden because intermediate and definitive artifacts differ in role.
    try:
        # Use the native containment check when available.
        if optimize_ws.resolve().is_relative_to(setup_ws.resolve()):
            raise RuntimeError("optimize_workspace inside setup_workspace")
        if setup_ws.resolve().is_relative_to(optimize_ws.resolve()):
            raise RuntimeError("setup_workspace inside optimize_workspace")
        if experiment_root.resolve().is_relative_to(setup_ws.resolve()):
            raise RuntimeError("experiment_root inside setup_workspace")
        if experiment_root.resolve().is_relative_to(optimize_ws.resolve()):
            raise RuntimeError("experiment_root inside optimize_workspace")
        if setup_ws.resolve().is_relative_to(experiment_root.resolve()):
            raise RuntimeError("setup_workspace inside experiment_root")
        if optimize_ws.resolve().is_relative_to(experiment_root.resolve()):
            raise RuntimeError("optimize_workspace inside experiment_root")
    except AttributeError:
        # Preserve the same containment rule on older Python versions.
        def _is_sub(child: Path, parent: Path) -> bool:
            try:
                child.relative_to(parent)
                return True
            except ValueError:
                return False
        if _is_sub(optimize_ws.resolve(), setup_ws.resolve()) or _is_sub(setup_ws.resolve(), optimize_ws.resolve()):
            raise RuntimeError("workspace nesting not allowed")
        if _is_sub(experiment_root.resolve(), setup_ws.resolve()) or _is_sub(setup_ws.resolve(), experiment_root.resolve()):
            raise RuntimeError("experiment nesting not allowed")
        if _is_sub(experiment_root.resolve(), optimize_ws.resolve()) or _is_sub(optimize_ws.resolve(), experiment_root.resolve()):
            raise RuntimeError("experiment nesting not allowed")


def _validate_scalars(start_iso, start_aperture, start_shutter, max_shutter_seconds, snr_esample):
    # Validate all scalar inputs before any camera or workspace side effect.
    if isinstance(start_iso, bool) or not isinstance(start_iso, int):
        raise TypeError("start_iso must be int")
    if start_iso <= 0:
        raise ValueError("start_iso must be >0")
    if isinstance(start_aperture, bool):
        raise TypeError("start_aperture must be numeric string")
    try:
        ap_val = float(start_aperture)  # type: ignore[arg-type]
    except Exception:
        raise ValueError("start_aperture must be numeric")
    if not math.isfinite(ap_val) or ap_val <= 0:
        raise ValueError("start_aperture must be finite >0")
    normalized_aperture = f"{ap_val:g}"
    if isinstance(snr_esample, bool) or not isinstance(snr_esample, int):
        raise TypeError("snr_esample must be int")
    if snr_esample < 2:
        raise ValueError("snr_esample must be >=2")
    if max_shutter_seconds is not None:
        if isinstance(max_shutter_seconds, bool) or not isinstance(max_shutter_seconds, (int, float)):
            raise TypeError("max_shutter_seconds must be numeric or None")
        if not math.isfinite(float(max_shutter_seconds)) or float(max_shutter_seconds) <= 0:
            raise ValueError("max_shutter_seconds must be finite >0")
        max_val = float(max_shutter_seconds)
    else:
        max_val = None
    if not isinstance(start_shutter, str):
        raise TypeError("start_shutter must be str")
    table = default_shutter_table()
    displays = {e.display for e in table}
    if start_shutter not in displays:
        raise ValueError(f"start_shutter {start_shutter!r} not in shutter table")
    if max_val is not None:
        # The initial shutter itself must belong to the permitted search domain.
        secs = next(e.seconds for e in table if e.display == start_shutter)
        if not secs < max_val:
            raise ValueError(f"start_shutter {start_shutter!r} not below max_shutter_seconds")
    return normalized_aperture


def run_optimize(
    camera,
    setup_workspace: Path,
    optimize_workspace: Path,
    experiment_root: Path,
    *,
    start_iso: int,
    start_aperture: str,
    start_shutter: str = "1",
    max_shutter_seconds: float | None = 4.0,
    snr_esample: int = 3,
    prompt=input,
    display=print,
) -> dict | None:
    # Fail on invalid operator inputs before touching camera or filesystem state.
    normalized_aperture = _validate_scalars(start_iso, start_aperture, start_shutter, max_shutter_seconds, snr_esample)
    # The finalized setup provides the fixed geometry and acquisition context.
    setup_payload, setup_roi = load_completed_setup(setup_workspace)
    # Intermediate and definitive workspaces must remain physically separate.
    _check_separation(setup_workspace, optimize_workspace, experiment_root)
    # Experiment creation is allowed only in a fresh destination.
    preflight_experiment_root(experiment_root)
    # Optimization artifacts stay in their dedicated reusable workspace.
    raw_dir, analysis_csv, metrics_csv = prepare_optimize_workspace(optimize_workspace)
    # Existing result files must match the current schema before appending.
    _validate_csv_header(analysis_csv, ANALYSIS_CSV_COLUMNS)
    _validate_csv_header(metrics_csv, METRICS_CSV_COLUMNS)

    # Surface the fixed setup context before the operator starts measurements.
    display(f"setup focal_length_mm: {setup_payload['focal_length_mm']}")
    display(f"setup white_balance_kelvin: {setup_payload['white_balance_kelvin']}")
    display(f"setup ROI: {setup_roi}")
    display("keep focus selector on MF; do not move zoom; ISO/aperture manual; shutter auto")

    selected = _run_guided_session(
        camera,
        output_dir=raw_dir,
        csv_path=analysis_csv,
        metrics_csv=metrics_csv,
        roi=setup_roi,
        start_iso=start_iso,
        start_aperture=normalized_aperture,
        start_shutter=start_shutter,
        max_shutter_seconds=max_shutter_seconds,
        snr_esample=snr_esample,
        prompt=prompt,
        display=display,
    )

    if selected is None:
        display("OPTIMIZATION ENDED WITHOUT SELECTION")
        return None

    # The definitive experiment configuration comes from the selected request.
    req_iso = selected.requested_iso
    req_ap = selected.requested_aperture
    req_sh = selected.requested_shutter_seconds

    if isinstance(req_iso, bool) or not isinstance(req_iso, int) or req_iso <= 0:
        raise RuntimeError(f"selected requested_iso invalid: {req_iso!r}")
    if isinstance(req_ap, bool) or not isinstance(req_ap, (int, float)) or not math.isfinite(float(req_ap)) or float(req_ap) <= 0:
        raise RuntimeError(f"selected requested_aperture invalid: {req_ap!r}")
    if isinstance(req_sh, bool) or not isinstance(req_sh, (int, float)) or not math.isfinite(float(req_sh)) or float(req_sh) <= 0:
        raise RuntimeError(f"selected requested_shutter_seconds invalid: {req_sh!r}")

    acquisition = {
        "iso": int(req_iso),
        "aperture": float(req_ap),
        "shutter_seconds": float(req_sh),
    }

    manifest = create_experiment(
        experiment_root,
        acquisition=acquisition,
        setup=setup_payload,
    )
    display(f"SELECTED CONFIGURATION ISO={acquisition['iso']} aperture={acquisition['aperture']} shutter_seconds={acquisition['shutter_seconds']}")
    display(f"experiment root: {experiment_root}")
    display(f"experiment_id: {manifest['experiment_id']}")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optimize shutter for lumix experiment")
    parser.add_argument("setup_workspace", type=Path, help="completed setup workspace")
    parser.add_argument("optimize_workspace", type=Path, help="optimization workspace")
    parser.add_argument("experiment_root", type=Path, help="final experiment root")
    parser.add_argument("--host", default="192.168.54.1", help="camera host")
    parser.add_argument("--iso", dest="start_iso", type=int, required=True, help="initial ISO")
    parser.add_argument("--aperture", dest="start_aperture", required=True, help="initial aperture")
    parser.add_argument("--start-shutter", default="1", dest="start_shutter", help="search seed shutter")
    parser.add_argument("--max-shutter-seconds", default="4.0", dest="max_shutter_seconds", help='max shutter seconds or "none"')
    parser.add_argument("--snr-esample", type=int, default=3, dest="snr_esample", help="snr esample")
    args = parser.parse_args(argv)

    # Accept an explicit ``none`` to remove the search cap; scalar validation remains authoritative.
    mss_raw = args.max_shutter_seconds
    if isinstance(mss_raw, str) and mss_raw.strip().lower() == "none":
        max_shutter_seconds = None
    else:
        try:
            max_shutter_seconds = float(mss_raw)  # type: ignore
        except Exception:
            max_shutter_seconds = mss_raw

    with LumixCamera(args.host) as camera:
        run_optimize(
            camera,
            Path(args.setup_workspace),
            Path(args.optimize_workspace),
            Path(args.experiment_root),
            start_iso=args.start_iso,
            start_aperture=args.start_aperture,
            start_shutter=args.start_shutter,
            max_shutter_seconds=max_shutter_seconds,  # type: ignore
            snr_esample=args.snr_esample,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
