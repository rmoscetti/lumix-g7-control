"""
Lumix G7 Vision — Measurement analysis and result serialization

Builds the scientific measurement records derived from already acquired RAW
images. The module combines exposure metrics, requested-versus-recorded setting
verification, sharpness, temporal SNR, and CSV serialization without performing
camera control or acquisition.

The first RAW of a measurement remains the authoritative frame for exposure,
sharpness, metadata, and provenance. Additional RAWs are used only when a
deliberate repeated-acquisition set is available for temporal SNR estimation.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import csv
import importlib
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

from lumix_g7.optimizer import (
    SiteMetrics,
    classify_exposure,
    raw_exposure_offset_ev,
)
from lumix_g7.roi import AnalysisRoi

if TYPE_CHECKING:
    from lumix_g7.analysis.metrics import SiteTemporalSnr
    from lumix_g7.analysis.raw import RawFrame

SITE_LABELS = ("R", "G1", "G2", "B")
METRIC_COLUMNS = (
    ("mean", "mean_signal"),
    ("p99_9", "p99_9"),
    ("p99_99", "p99_99"),
    ("clipped_fraction", "clipped_fraction"),
)


def _fmt(value: float | int | None) -> str:
    return "" if value is None else f"{value:g}"


def _fmt_bool(value: bool | None) -> str:
    return "" if value is None else str(value)


SHUTTER_MATCH_REL_TOL = 1e-6
APERTURE_MATCH_ABS_TOL = 0.01


def _match(
    observed: float | None,
    requested: float | int | None,
    *,
    rel_tol: float = 0.0,
    abs_tol: float = 0.0,
) -> bool | None:
    """Compare one requested value with the value recorded in RAW metadata.

    ``None`` means that the comparison cannot be verified because one of the
    two values is unavailable. Small tolerances are supported for quantities
    whose binary floating-point representation may differ slightly despite
    representing the same physical setting.
    """
    if observed is None or requested is None:
        return None
    if rel_tol == 0.0 and abs_tol == 0.0:
        return float(observed) == float(requested)
    return math.isclose(
        float(observed), float(requested), rel_tol=rel_tol, abs_tol=abs_tol
    )


def verify_acquisition(
    raw_iso: float | None,
    raw_shutter_seconds: float | None,
    raw_aperture: float | None,
    requested_iso: int | None,
    requested_shutter_seconds: float | None,
    requested_aperture: float | None,
) -> tuple[bool | None, bool | None, bool | None, bool | None]:
    """Verify requested exposure settings against RAW metadata.

    The returned tuple contains the ISO, shutter, aperture, and overall match
    states. ``True`` means verified and consistent, ``False`` means verified
    and different, and ``None`` means the RAW metadata is insufficient to make
    the comparison.

    Shutter and aperture use small numerical tolerances because metadata can be
    represented as floating-point values that are physically equivalent but
    not bit-for-bit identical to the requested value.
    """
    iso_matches = _match(raw_iso, requested_iso)
    shutter_matches = _match(
        raw_shutter_seconds,
        requested_shutter_seconds,
        rel_tol=SHUTTER_MATCH_REL_TOL,
    )
    aperture_matches = _match(
        raw_aperture, requested_aperture, abs_tol=APERTURE_MATCH_ABS_TOL
    )
    matches = (iso_matches, shutter_matches, aperture_matches)
    if any(value is False for value in matches):
        overall = False
    elif all(value is True for value in matches):
        overall = True
    else:
        overall = None
    return iso_matches, shutter_matches, aperture_matches, overall


ROI_METRIC_COLUMNS = tuple(
    f"roi_{label}_{column}"
    for label in SITE_LABELS
    for column, _ in METRIC_COLUMNS
)
FULL_METRIC_COLUMNS = tuple(
    f"full_{label}_{column}"
    for label in SITE_LABELS
    for column, _ in METRIC_COLUMNS
)

ANALYSIS_CSV_COLUMNS = (
    "raw_filename",
    "raw_path",
    "requested_iso",
    "requested_shutter_seconds",
    "requested_aperture",
    "raw_iso",
    "raw_shutter_seconds",
    "raw_aperture",
    "focal_length_mm",
    "camera_timestamp",
    "host_timestamp",
    "host_unix_ms",
    "iso_matches",
    "shutter_matches",
    "aperture_matches",
    "acquisition_settings_match",
    "roi_left",
    "roi_top",
    "roi_right",
    "roi_bottom",
    "exposure_state_roi",
) + ROI_METRIC_COLUMNS + (
    "exposure_state_full",
) + FULL_METRIC_COLUMNS + (
    "sharpness_g1",
    "sharpness_g2",
    "sharpness_mean",
)

METRICS_CSV_COLUMNS = (
    "raw_filename",
    "ISO",
    "aperture",
    "shutter_s",
    "RAW_EV",
    "G1_p99_9",
    "G2_p99_9",
    "G1_p99_99",
    "G2_p99_99",
    "G1_clip",
    "G2_clip",
    "sharpness",
    "focal_mm",
    "snr_esample",
    "R_signal_mean",
    "R_temporal_noise",
    "R_SNR",
    "R_SNR_dB",
    "R_valid_count",
    "R_excluded_clipped_count",
    "G1_signal_mean",
    "G1_temporal_noise",
    "G1_SNR",
    "G1_SNR_dB",
    "G1_valid_count",
    "G1_excluded_clipped_count",
    "G2_signal_mean",
    "G2_temporal_noise",
    "G2_SNR",
    "G2_SNR_dB",
    "G2_valid_count",
    "G2_excluded_clipped_count",
    "B_signal_mean",
    "B_temporal_noise",
    "B_SNR",
    "B_SNR_dB",
    "B_valid_count",
    "B_excluded_clipped_count",
)


@dataclass(frozen=True)
class RawAnalysisRecord:
    """Collect all measurements and provenance associated with one RAW.

    Requested settings and values recovered from RAW metadata are deliberately
    stored separately. The ``*_matches`` fields report whether they agree but
    never alter or correct either source.

    Exposure is retained both for the selected ROI and for the full frame. This
    provides useful diagnostic context when the scientific region is acceptable
    even though another part of the image is over- or underexposed.

    ``host_timestamp`` refers to the original capture time supplied by the
    caller, not the later analysis time. It is never compared with the camera
    timestamp because the two clocks are not assumed to be synchronized.
    """

    raw_path: str
    raw_filename: str
    host_timestamp: datetime
    roi_left: int
    roi_top: int
    roi_right: int
    roi_bottom: int
    exposure_state_roi: str
    roi_metrics: tuple[SiteMetrics, ...]
    exposure_state_full: str
    full_metrics: tuple[SiteMetrics, ...]
    sharpness_g1: float
    sharpness_g2: float
    sharpness_mean: float
    raw_iso: float | None = None
    raw_shutter_seconds: float | None = None
    raw_aperture: float | None = None
    focal_length_mm: float | None = None
    camera_timestamp: datetime | None = None
    requested_iso: int | None = None
    requested_shutter_seconds: float | None = None
    requested_aperture: float | None = None
    iso_matches: bool | None = None
    shutter_matches: bool | None = None
    aperture_matches: bool | None = None
    acquisition_settings_match: bool | None = None


@dataclass(frozen=True)
class TestMetricsResult:
    """Scientific measurements for one already acquired camera configuration.

    The first RAW is the main frame and supplies exposure, sharpness, metadata,
    and provenance through ``analysis``. When additional RAWs were deliberately
    captured with the same settings, they contribute only to temporal SNR.

    The result contains measurements only: it does not rank configurations or
    derive an automatic quality score.
    """

    analysis: RawAnalysisRecord
    raw_ev: float
    frame_count: int
    temporal_snr: tuple[SiteTemporalSnr, ...] | None = None


def _fmt_iso(value: datetime | None) -> str:
    """ISO 8601; an absent timestamp exports as an empty cell."""
    return "" if value is None else value.isoformat()


def _unix_ms(value: datetime) -> int:
    """Convert an aware host timestamp to whole milliseconds since Unix epoch.

    Requiring timezone information avoids silently interpreting a naive
    ``datetime`` according to the local machine configuration.
    """
    if value.tzinfo is None:
        raise ValueError(
            "host_timestamp must be timezone-aware; a naive datetime "
            "cannot be converted to a Unix timestamp"
        )
    return int(value.timestamp() * 1000)


def _fmt_host_iso(value: datetime) -> str:
    """Serialize an aware host timestamp as ISO 8601 with millisecond precision.

    The same ``datetime`` also feeds ``host_unix_ms``, keeping the two exported
    timestamp representations consistent with each other and with sidecars.
    """
    if value.tzinfo is None:
        raise ValueError(
            "host_timestamp must be timezone-aware; a naive datetime "
            "cannot be serialized with a timezone offset"
        )
    return value.isoformat(timespec="milliseconds")


def analysis_record_to_row(record: RawAnalysisRecord) -> list[str]:
    """Serialize one analysis record into the stable analysis-CSV column order.

    Missing measurements are exported as empty cells rather than invented
    values, preserving the distinction between zero and unavailable data.
    """
    def site_cells(metrics: Sequence[SiteMetrics]) -> list[str]:
        by_label = {site.label: site for site in metrics}
        cells = []
        for label in SITE_LABELS:
            site = by_label.get(label)
            for _, field in METRIC_COLUMNS:
                cells.append("" if site is None else _fmt(getattr(site, field)))
        return cells

    return [
        record.raw_filename,
        record.raw_path,
        _fmt(record.requested_iso),
        _fmt(record.requested_shutter_seconds),
        _fmt(record.requested_aperture),
        _fmt(record.raw_iso),
        _fmt(record.raw_shutter_seconds),
        _fmt(record.raw_aperture),
        _fmt(record.focal_length_mm),
        _fmt_iso(record.camera_timestamp),
        _fmt_host_iso(record.host_timestamp),
        str(_unix_ms(record.host_timestamp)),
        _fmt_bool(record.iso_matches),
        _fmt_bool(record.shutter_matches),
        _fmt_bool(record.aperture_matches),
        _fmt_bool(record.acquisition_settings_match),
        str(record.roi_left),
        str(record.roi_top),
        str(record.roi_right),
        str(record.roi_bottom),
        record.exposure_state_roi,
        *site_cells(record.roi_metrics),
        record.exposure_state_full,
        *site_cells(record.full_metrics),
        _fmt(record.sharpness_g1),
        _fmt(record.sharpness_g2),
        _fmt(record.sharpness_mean),
    ]


def _existing_header(path: Path, expected: tuple[str, ...]) -> bool:
    """Check that an existing CSV uses the exact expected schema.

    New or empty files return ``False`` so the caller can write the header.
    Incompatible non-empty files raise ``ValueError`` before any append occurs;
    existing data are never silently rewritten to fit a newer schema.
    """
    if not path.is_file() or path.stat().st_size == 0:
        return False
    with path.open("r", newline="", encoding="utf-8") as handle:
        first = next(csv.reader(handle), None)
    if first != list(expected):
        raise ValueError(
            f"{path} already contains a CSV whose first row is not the "
            f"expected {len(expected)}-column header"
        )
    return True


def append_analysis_csv(path: Path, record: RawAnalysisRecord) -> None:
    """Append one analyzed RAW while preserving a stable CSV schema.

    Each measured quantity has its own explicit column. Existing files must use
    exactly ``ANALYSIS_CSV_COLUMNS`` so results from different runs cannot be
    mixed under incompatible headers.
    """
    row = analysis_record_to_row(record)
    write_header = not _existing_header(path, ANALYSIS_CSV_COLUMNS)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(ANALYSIS_CSV_COLUMNS)
        writer.writerow(row)


def _validate_snr_block(snr_esample: Any, snr_metrics: Any) -> None:
    """Require temporal-SNR results to be either complete or absent.

    A valid SNR measurement contains exactly one result for each Bayer site
    (R, G1, G2, B), and every result must refer to the configured number of
    repeated frames. Partial SNR data are rejected rather than written as if
    they represented a complete measurement.
    """
    if not isinstance(snr_esample, int) or isinstance(snr_esample, bool):
        raise ValueError("snr_esample must be an integer")
    if snr_esample < 2:
        raise ValueError("snr_esample must be at least 2")
    if snr_metrics is None:
        return
    if not isinstance(snr_metrics, (tuple, list)):
        raise ValueError(
            "snr_metrics must be None or a sequence of SiteTemporalSnr"
        )
    if len(snr_metrics) != len(SITE_LABELS):
        raise ValueError(
            f"snr_metrics must contain exactly {len(SITE_LABELS)} "
            f"SiteTemporalSnr entries (R, G1, G2, B), got {len(snr_metrics)}"
        )
    labels = [metric.label for metric in snr_metrics]
    if sorted(labels) != sorted(SITE_LABELS):
        raise ValueError(
            f"snr_metrics must contain exactly one entry per site "
            f"R/G1/G2/B, got labels {labels!r}"
        )
    for metric in snr_metrics:
        if metric.frame_count != snr_esample:
            raise ValueError(
                f"snr_metrics.frame_count ({metric.frame_count}) must equal "
                f"snr_esample ({snr_esample}) for site {metric.label!r}"
            )


def metrics_record_to_row(
    record: RawAnalysisRecord,
    snr_esample: int,
    snr_metrics: tuple[SiteTemporalSnr, ...] | None,
) -> list[str]:
    """Serialize the compact scientific metrics used for configuration tests.

    Exposure, clipping, sharpness, focal length, and temporal SNR are taken from
    measurements that already exist; nothing is recomputed here except the
    derived RAW exposure offset. When RAW metadata omit ISO, aperture, or
    shutter, the requested value is used as an explicit fallback.

    Temporal SNR is written only when a complete four-site measurement is
    available. Otherwise all SNR cells remain empty.
    """
    _validate_snr_block(snr_esample, snr_metrics)
    by_label = {site.label: site for site in record.roi_metrics}
    g1 = by_label.get("G1")
    g2 = by_label.get("G2")
    try:
        raw_ev = f"{raw_exposure_offset_ev(record.roi_metrics):.4f}"
    except ValueError:
        raw_ev = ""
    iso = record.raw_iso if record.raw_iso is not None else record.requested_iso
    aperture = (
        record.raw_aperture
        if record.raw_aperture is not None
        else record.requested_aperture
    )
    shutter_seconds = (
        record.raw_shutter_seconds
        if record.raw_shutter_seconds is not None
        else record.requested_shutter_seconds
    )
    snr_by_label = (
        {} if snr_metrics is None else {metric.label: metric for metric in snr_metrics}
    )

    def snr_float_cell(label: str, name: str) -> str:
        metric = snr_by_label.get(label)
        return "" if metric is None else _fmt(getattr(metric, name))

    def snr_int_cell(label: str, name: str) -> str:
        metric = snr_by_label.get(label)
        return "" if metric is None else str(getattr(metric, name))

    row = [
        record.raw_filename,
        _fmt(iso),
        _fmt(aperture),
        _fmt(shutter_seconds),
        raw_ev,
        _fmt(None if g1 is None else g1.p99_9),
        _fmt(None if g2 is None else g2.p99_9),
        _fmt(None if g1 is None else g1.p99_99),
        _fmt(None if g2 is None else g2.p99_99),
        _fmt(None if g1 is None else g1.clipped_fraction),
        _fmt(None if g2 is None else g2.clipped_fraction),
        _fmt(record.sharpness_mean),
        _fmt(record.focal_length_mm),
        str(snr_esample),
    ]
    for label in ("R", "G1", "G2", "B"):
        row.extend(
            (
                snr_float_cell(label, "signal_mean"),
                snr_float_cell(label, "temporal_noise"),
                snr_float_cell(label, "snr_linear"),
                snr_float_cell(label, "snr_db"),
                snr_int_cell(label, "valid_count"),
                snr_int_cell(label, "excluded_clipped_count"),
            )
        )
    return row


def append_metrics_csv(
    path: Path,
    record: RawAnalysisRecord,
    snr_esample: int,
    snr_metrics: tuple[SiteTemporalSnr, ...] | None,
) -> None:
    """Append one compact measurement row without altering previous results.

    The CSV is append-only and its header must match ``METRICS_CSV_COLUMNS``
    exactly. Validation happens before opening the file for append, so malformed
    SNR input or a schema mismatch cannot create a partially written row.
    """
    row = metrics_record_to_row(record, snr_esample, snr_metrics)
    write_header = not _existing_header(path, METRICS_CSV_COLUMNS)
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(METRICS_CSV_COLUMNS)
        writer.writerow(row)


def _analysis_module(name: str):
    """Import an optional analysis module only when a measurement needs it.

    Lazy imports keep lightweight package operations independent of the
    scientific-analysis dependencies until RAW processing is actually requested.
    """
    try:
        return importlib.import_module(f"lumix_g7.analysis.{name}")
    except ImportError as exc:
        raise ImportError(
            "analysis layer not available: install the 'analysis' extra"
        ) from exc


def build_analysis_record(
    frame: RawFrame,
    roi: AnalysisRoi,
    host_timestamp: datetime,
    requested_iso: int | None = None,
    requested_shutter_seconds: float | None = None,
    requested_aperture: float | None = None,
) -> RawAnalysisRecord:
    """Build the complete measurement record for an already loaded RAW frame.

    The ROI must already be expressed in the visible RAW mosaic coordinates.
    Exposure metrics are computed both inside that ROI and over the full frame,
    while sharpness is evaluated on the ROI.

    Requested exposure settings are optional and are kept separate from values
    reported by RAW metadata. This function performs analysis only: it never
    controls the camera, selects settings, or ranks results.
    """
    metrics = _analysis_module("metrics")
    sharpness = _analysis_module("sharpness")
    full_metrics = metrics.site_metrics_from_frame(frame)
    roi_metrics = metrics.site_metrics_from_frame(frame, roi=roi)
    sharp = sharpness.sharpness_from_frame(frame, roi=roi)
    metadata = frame.metadata
    iso_matches, shutter_matches, aperture_matches, overall = verify_acquisition(
        metadata.iso_speed,
        metadata.shutter_speed,
        metadata.aperture,
        requested_iso,
        requested_shutter_seconds,
        requested_aperture,
    )
    return RawAnalysisRecord(
        raw_path=metadata.path,
        raw_filename=Path(metadata.path).name,
        host_timestamp=host_timestamp,
        roi_left=roi.left,
        roi_top=roi.top,
        roi_right=roi.right,
        roi_bottom=roi.bottom,
        exposure_state_roi=classify_exposure(roi_metrics),
        roi_metrics=roi_metrics,
        exposure_state_full=classify_exposure(full_metrics),
        full_metrics=full_metrics,
        sharpness_g1=sharp.sharpness_G1,
        sharpness_g2=sharp.sharpness_G2,
        sharpness_mean=sharp.sharpness_mean,
        raw_iso=metadata.iso_speed,
        raw_shutter_seconds=metadata.shutter_speed,
        raw_aperture=metadata.aperture,
        focal_length_mm=metadata.focal_length_mm,
        camera_timestamp=metadata.camera_timestamp,
        requested_iso=requested_iso,
        requested_shutter_seconds=requested_shutter_seconds,
        requested_aperture=requested_aperture,
        iso_matches=iso_matches,
        shutter_matches=shutter_matches,
        aperture_matches=aperture_matches,
        acquisition_settings_match=overall,
    )


def analyze_raw_record(
    raw_path: str | Path,
    roi: AnalysisRoi,
    host_timestamp: datetime,
    requested_iso: int | None = None,
    requested_shutter_seconds: float | None = None,
    requested_aperture: float | None = None,
) -> RawAnalysisRecord:
    """Load one RAW file and build its complete analysis record.

    ``host_timestamp`` remains the timestamp of the original capture rather than
    the time at which this analysis happens. The function is a convenience
    wrapper around ``build_analysis_record()`` and performs no acquisition or
    optimization.
    """
    raw = _analysis_module("raw")
    return build_analysis_record(
        raw.load_raw_frame(raw_path),
        roi,
        host_timestamp,
        requested_iso=requested_iso,
        requested_shutter_seconds=requested_shutter_seconds,
        requested_aperture=requested_aperture,
    )


def analyze_test_metrics(
    raw_paths: Sequence[str | Path],
    roi: AnalysisRoi,
    host_timestamp: datetime,
    requested_iso: int | None = None,
    requested_shutter_seconds: float | None = None,
    requested_aperture: float | None = None,
) -> TestMetricsResult:
    """Measure one already acquired configuration from one or more RAW files.

    The first RAW is always the main scientific frame. All supplied frames are
    loaded once and reused, so the main-frame analysis and temporal SNR refer to
    the same decoded data.

    A single RAW yields exposure and sharpness measurements without temporal
    SNR. Two or more deliberately repeated RAWs enable temporal SNR across the
    repeated set. The function performs no camera control, CSV writing, ranking,
    or automatic configuration choice.
    """
    if not raw_paths:
        raise ValueError("at least one RAW path is required")
    raw = _analysis_module("raw")
    frames = [raw.load_raw_frame(path) for path in raw_paths]
    analysis = build_analysis_record(
        frames[0],
        roi,
        host_timestamp,
        requested_iso=requested_iso,
        requested_shutter_seconds=requested_shutter_seconds,
        requested_aperture=requested_aperture,
    )
    raw_ev = raw_exposure_offset_ev(analysis.roi_metrics)
    temporal_snr = None
    if len(frames) >= 2:
        metrics = _analysis_module("metrics")
        temporal_snr = metrics.frame_temporal_snr(frames, roi=roi)
    return TestMetricsResult(
        analysis=analysis,
        raw_ev=raw_ev,
        frame_count=len(frames),
        temporal_snr=temporal_snr,
    )