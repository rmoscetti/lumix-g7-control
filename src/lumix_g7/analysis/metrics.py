"""
Lumix G7 Vision — RAW signal and exposure metrics

Computes per-site statistics and scientific signal metrics from an already
decoded ``RawFrame``. The module works directly on the RAW mosaic and its CFA
metadata, without reopening files or relying on hardcoded assumptions about
channel order.

Raw values can be inspected directly, black-subtracted, or normalized against
the appropriate white level. Normalized signals are deliberately left
unclamped so under-black values, saturation, and headroom remain measurable.
The same primitives support both single-frame exposure analysis and temporal
SNR over deliberate repeated acquisitions.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from lumix_g7.analysis.raw import RawFrame
from lumix_g7.optimizer import SiteMetrics
from lumix_g7.roi import AnalysisRoi

if TYPE_CHECKING:
    import numpy as np

_SITE_LABELS = ("R", "G1", "G2", "B")


def _validate_roi_for_frame(frame: RawFrame, roi: AnalysisRoi | None) -> None:
    """Require a ROI to already match the visible RAW-mosaic geometry.

    ROI mapping is an explicit earlier step. Metric functions never rescale a
    region silently, which prevents scientific measurements from being taken
    over a different area than the one recorded in provenance.
    """
    if roi is None:
        return
    if (
        roi.image_width != frame.metadata.visible_width
        or roi.image_height != frame.metadata.visible_height
    ):
        raise ValueError(
            f"ROI image size {roi.image_width}x{roi.image_height} does not "
            f"match the visible RAW mosaic "
            f"{frame.metadata.visible_width}x{frame.metadata.visible_height}"
        )


def _site_roi_view(frame: RawFrame, label: str, roi: AnalysisRoi) -> np.ndarray:
    """Return one CFA site's samples inside a ROI without changing CFA phase.

    Site identity is defined in the coordinates of the full RAW mosaic. Even
    when a ROI starts on an odd row or column, the selected samples therefore
    remain tied to the original R/G1/G2/B positions rather than being
    reinterpreted relative to the ROI origin.
    """
    site = _find_site(frame, label)
    row_start = 0 if roi.top % 2 == site.row_offset else 1
    col_start = 0 if roi.left % 2 == site.col_offset else 1
    first_row = (roi.top + row_start - site.row_offset) // 2
    first_col = (roi.left + col_start - site.col_offset) // 2
    rows = (roi.bottom - roi.top - row_start + 1) // 2
    cols = (roi.right - roi.left - col_start + 1) // 2
    view = frame.mosaic[site.row_offset::2, site.col_offset::2]
    return view[first_row : first_row + rows, first_col : first_col + cols]


def cfa_site_view(
    frame: RawFrame,
    label: str,
    roi: AnalysisRoi | None = None,
) -> np.ndarray:
    """Return a view of mosaic samples belonging to one CFA site.

    Site position comes from ``metadata.cfa_sites`` rather than from an assumed
    Bayer label order. The returned array is a NumPy view over the decoded
    mosaic, so the RAW data are neither copied unnecessarily nor modified.

    When a ROI is supplied, only samples inside that region are exposed while
    preserving their original sensor-site identity.
    """
    _validate_roi_for_frame(frame, roi)
    site = _find_site(frame, label)
    if roi is not None:
        return _site_roi_view(frame, label, roi)
    return frame.mosaic[site.row_offset::2, site.col_offset::2]


def black_level_for_site(frame: RawFrame, label: str) -> int:
    """Return the backend black level associated with one CFA site.

    The lookup uses ``backend_color_index`` from the decoded metadata. This
    avoids assuming that backend channel order necessarily matches the
    human-readable R/G1/G2/B labels.
    """
    site = _find_site(frame, label)
    return _level_by_index(
        frame.metadata.black_level_per_channel, site, "black_level_per_channel"
    )


def camera_white_level_for_site(frame: RawFrame, label: str) -> int | None:
    """Return the backend per-channel white level when one was provided.

    ``None`` is preserved when the backend exposes no channel-specific value;
    this function does not silently substitute the global white level.
    """
    site = _find_site(frame, label)
    levels = frame.metadata.camera_white_level_per_channel
    if levels is None:
        return None
    return _level_by_index(levels, site, "camera_white_level_per_channel")


def _level_by_index(levels: tuple[int, ...], site, name: str) -> int:
    index = site.backend_color_index
    if index < 0 or index >= len(levels):
        raise ValueError(
            f"CFA site {site.label!r} has backend color index {index} "
            f"outside the {name} tuple of length {len(levels)}"
        )
    return int(levels[index])


@dataclass(frozen=True)
class SiteStatistics:
    """Descriptive statistics of the raw mosaic values for one CFA site.

    These values describe the decoder output exactly as stored in the mosaic:
    no black subtraction, normalization, masking, or clipping is applied.
    """

    label: str
    count: int
    minimum: int
    maximum: int
    mean: float


def black_subtracted_site(
    frame: RawFrame,
    label: str,
    roi: AnalysisRoi | None = None,
) -> np.ndarray:
    """Return the black-subtracted signal for one CFA site as ``float64``.

    Conversion to floating point happens before subtraction because RAW mosaics
    are unsigned. Otherwise values below the black level would wrap around to a
    large positive integer. Negative post-subtraction values are therefore kept
    as valid diagnostic information rather than clamped to zero.
    """
    raw_site = cfa_site_view(frame, label, roi=roi)
    black = black_level_for_site(frame, label)
    return raw_site.astype("float64") - black


def site_statistics(frame: RawFrame, label: str) -> SiteStatistics:
    """Descriptive statistics of one site over its raw mosaic values."""
    view = cfa_site_view(frame, label)
    return SiteStatistics(
        label=label,
        count=view.size,
        minimum=int(view.min()),
        maximum=int(view.max()),
        mean=float(view.mean()),
    )


def frame_statistics(frame: RawFrame) -> tuple[SiteStatistics, ...]:
    """Statistics of the four sites in the deterministic order R, G1, G2, B."""
    return tuple(site_statistics(frame, label) for label in _SITE_LABELS)


@dataclass(frozen=True)
class SiteSignalStatistics:
    """Descriptive statistics after black subtraction but before normalization."""

    label: str
    black_level: int
    count: int
    minimum: float
    maximum: float
    mean: float


def site_signal_statistics(frame: RawFrame, label: str) -> SiteSignalStatistics:
    """Statistics of the black-subtracted signal of one site."""
    signal = black_subtracted_site(frame, label)
    return SiteSignalStatistics(
        label=label,
        black_level=black_level_for_site(frame, label),
        count=signal.size,
        minimum=float(signal.min()),
        maximum=float(signal.max()),
        mean=float(signal.mean()),
    )


def frame_signal_statistics(frame: RawFrame) -> tuple[SiteSignalStatistics, ...]:
    """Black-subtracted statistics of the four sites in the deterministic
    order R, G1, G2, B."""
    return tuple(
        site_signal_statistics(frame, label) for label in _SITE_LABELS
    )


def normalization_white_level_for_site(frame: RawFrame, label: str) -> int:
    """Select the white level used to normalize one CFA site's signal.

    A channel-specific white level is preferred when the RAW backend provides
    one. The global white level is used only when per-channel values are absent,
    not when their structure is invalid; malformed metadata should remain
    visible as an error instead of being hidden by fallback behavior.
    """
    if frame.metadata.camera_white_level_per_channel is not None:
        return camera_white_level_for_site(frame, label)
    return int(frame.metadata.white_level)


def normalized_site(
    frame: RawFrame,
    label: str,
    roi: AnalysisRoi | None = None,
) -> np.ndarray:
    """Normalize one site's signal as ``(raw - black) / (white - black)``.

    The result is deliberately unclamped. Black maps to 0, white maps to 1,
    under-black samples remain negative, and values above white remain greater
    than 1. Preserving that range is essential for later saturation and
    headroom measurements.
    """
    black = black_level_for_site(frame, label)
    white = normalization_white_level_for_site(frame, label)
    span = white - black
    if span <= 0:
        raise ValueError(
            f"CFA site {label!r} has non-positive normalization span "
            f"white - black = {span} (white={white}, black={black})"
        )
    return black_subtracted_site(frame, label, roi=roi) / float(span)


@dataclass(frozen=True)
class SiteExposureMetrics:
    """Single-frame exposure descriptors derived from unclamped normalized data.

    Clipping is defined relative to the selected white level, while high
    percentiles describe how close the upper signal distribution approaches or
    exceeds that limit. Headroom is retained numerically even when negative.
    """

    label: str
    count: int
    clipped_count: int
    clipped_fraction: float
    p99: float
    p99_9: float
    p99_99: float
    headroom_p99_9: float


def site_exposure_metrics(
    frame: RawFrame,
    label: str,
    roi: AnalysisRoi | None = None,
) -> SiteExposureMetrics:
    """Measure clipping, upper percentiles, and headroom for one CFA site.

    A normalized value at or above 1 is considered clipped. Percentiles are
    computed from the complete unclamped signal, including negative values, so
    the statistics remain faithful to the decoded RAW data rather than to a
    display-oriented transformation.
    """
    normalized = normalized_site(frame, label, roi=roi)
    import numpy

    clipped = normalized >= 1.0
    clipped_count = int(numpy.count_nonzero(clipped))
    count = normalized.size
    p99, p99_9, p99_99 = (
        float(value) for value in numpy.percentile(normalized, (99.0, 99.9, 99.99))
    )
    return SiteExposureMetrics(
        label=label,
        count=count,
        clipped_count=clipped_count,
        clipped_fraction=clipped_count / count,
        p99=p99,
        p99_9=p99_9,
        p99_99=p99_99,
        headroom_p99_9=1.0 - p99_9,
    )


def frame_exposure_metrics(frame: RawFrame) -> tuple[SiteExposureMetrics, ...]:
    """Exposure metrics of the four sites in the deterministic order
    R, G1, G2, B."""
    return tuple(
        site_exposure_metrics(frame, label) for label in _SITE_LABELS
    )


def site_metrics_from_frame(
    frame: RawFrame,
    roi: AnalysisRoi | None = None,
) -> tuple[SiteMetrics, ...]:
    """Build the normalized four-site metrics consumed by the optimizer.

    Mean signal, high percentiles, and clipping fraction all refer to the same
    unclamped normalized space. Keeping this conversion here prevents the
    optimizer from depending on RAW-decoder details.
    """
    _validate_roi_for_frame(frame, roi)
    return tuple(_site_metrics(frame, label, roi) for label in _SITE_LABELS)


def _site_metrics(
    frame: RawFrame,
    label: str,
    roi: AnalysisRoi | None = None,
) -> SiteMetrics:
    exposure = site_exposure_metrics(frame, label, roi=roi)
    return SiteMetrics(
        label=label,
        mean_signal=float(normalized_site(frame, label, roi=roi).mean()),
        p99_9=exposure.p99_9,
        p99_99=exposure.p99_99,
        clipped_fraction=exposure.clipped_fraction,
    )


@dataclass(frozen=True)
class SiteTemporalSnr:
    """Temporal SNR for one CFA site across repeated acquisitions.

    The same sensor coordinates are compared across frames, so static spatial
    texture does not contribute to the noise estimate. Any real scene change
    between repeated frames, however, remains part of the measured temporal
    variation.

    Pixels that reach the white level in any frame are excluded from the SNR
    calculation because clipping can suppress apparent variance. Zero measured
    temporal noise yields infinite SNR rather than an arbitrary finite value.
    """

    label: str
    frame_count: int
    signal_mean: float
    temporal_noise: float
    snr_linear: float
    snr_db: float
    valid_count: int
    excluded_clipped_count: int


def site_temporal_snr(
    frames: Sequence[RawFrame],
    label: str,
    roi: AnalysisRoi | None = None,
) -> SiteTemporalSnr:
    """Measure temporal SNR for one CFA site from repeated RAW frames.

    Frames must describe the same mosaic geometry, CFA position, black level,
    and normalization white level. These constraints ensure that differences
    across the stack represent temporal variation rather than incompatible
    decoding or normalization.

    At least two frames are required because temporal noise is estimated from
    sample variance. Clipped coordinates are removed consistently across the
    whole stack, and invalid cases such as no remaining pixels or non-positive
    mean signal are rejected instead of producing a misleading finite SNR.
    """
    frames = list(frames)
    if len(frames) < 2:
        raise ValueError("temporal SNR requires at least 2 frames")
    mosaic_shape = frames[0].mosaic.shape
    site = _find_site(frames[0], label)
    position = (site.row_offset, site.col_offset)
    for frame in frames:
        if frame.mosaic.shape != mosaic_shape:
            raise ValueError("all frames must share the same mosaic shape")
        _validate_roi_for_frame(frame, roi)
        other = _find_site(frame, label)
        if (other.row_offset, other.col_offset) != position:
            raise ValueError(
                f"CFA site {label!r} must have the same position in every frame"
            )
    black = black_level_for_site(frames[0], label)
    white = normalization_white_level_for_site(frames[0], label)
    for frame in frames[1:]:
        if black_level_for_site(frame, label) != black:
            raise ValueError(
                f"black level of CFA site {label!r} must be the same in "
                f"every frame (got {black} and "
                f"{black_level_for_site(frame, label)})"
            )
        if normalization_white_level_for_site(frame, label) != white:
            raise ValueError(
                f"normalization white level of CFA site {label!r} must be "
                f"the same in every frame (got {white} and "
                f"{normalization_white_level_for_site(frame, label)})"
            )
    import numpy

    stack = numpy.stack([normalized_site(frame, label, roi=roi) for frame in frames])
    clipped_any = (stack >= 1.0).any(axis=0)
    excluded_clipped_count = int(numpy.count_nonzero(clipped_any))
    valid = ~clipped_any
    if not valid.any():
        raise ValueError(
            f"temporal SNR for site {label!r} has no valid pixels "
            "(every pixel is clipped in at least one frame)"
        )
    mu = stack[:, valid].mean(axis=0)
    signal_mean = float(mu.mean())
    if signal_mean <= 0:
        raise ValueError(
            f"temporal SNR for site {label!r} requires a positive signal "
            f"mean, got {signal_mean}"
        )
    var_p = stack[:, valid].var(axis=0, ddof=1)
    temporal_noise = float(numpy.sqrt(var_p.mean()))
    if temporal_noise == 0.0:
        snr_linear = float("inf")
        snr_db = float("inf")
    else:
        snr_linear = signal_mean / temporal_noise
        snr_db = 20.0 * float(numpy.log10(snr_linear))
    return SiteTemporalSnr(
        label=label,
        frame_count=len(frames),
        signal_mean=signal_mean,
        temporal_noise=temporal_noise,
        snr_linear=snr_linear,
        snr_db=snr_db,
        valid_count=int(valid.sum()),
        excluded_clipped_count=excluded_clipped_count,
    )


def frame_temporal_snr(
    frames: Sequence[RawFrame],
    roi: AnalysisRoi | None = None,
) -> tuple[SiteTemporalSnr, ...]:
    """Measure temporal SNR for R, G1, G2, and B in deterministic order."""
    return tuple(
        site_temporal_snr(frames, label, roi=roi) for label in _SITE_LABELS
    )


def _find_site(frame: RawFrame, label: str):
    if label not in _SITE_LABELS:
        raise ValueError(
            f"unknown CFA site label {label!r} "
            f"(expected one of {', '.join(_SITE_LABELS)})"
        )
    for site in frame.metadata.cfa_sites:
        if site.label == label:
            return site
    raise ValueError(f"CFA site {label!r} not present in frame.metadata.cfa_sites")
