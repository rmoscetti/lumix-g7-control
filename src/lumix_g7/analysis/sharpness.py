"""
Lumix G7 Vision — RAW sharpness metric

Computes a comparative sharpness measure from the two green CFA sites of an
already decoded RAW frame. The metric operates directly on normalized sensor
samples inside a selected ROI, without demosaicing, JPEG conversion, or any
attempt to assign an absolute image-quality score.

Sharpness is derived from local horizontal and vertical differences and then
normalized by the mean absolute signal level. This makes comparisons less
sensitive to simple multiplicative changes in signal level, while preserving
the influence of focus, local contrast, clipping, and noise.

The metric is intended for controlled comparisons of the same scene and ROI
under comparable acquisition conditions. It is not an MTF measurement and
should not be interpreted as an absolute measure of photographic quality.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

from dataclasses import dataclass

from lumix_g7.analysis.metrics import normalized_site
from lumix_g7.analysis.raw import RawFrame
from lumix_g7.roi import AnalysisRoi

_GREEN_LABELS = ("G1", "G2")


@dataclass(frozen=True)
class SharpnessMetrics:
    """Comparative sharpness for G1 and G2 together with their arithmetic mean.

    Keeping the two green-site results separate makes asymmetries visible,
    while ``sharpness_mean`` provides one convenient summary value for the
    frame or ROI.
    """

    sharpness_G1: float
    sharpness_G2: float
    sharpness_mean: float


def _site_sharpness(view, label: str) -> float:
    """Measure normalized local contrast for one CFA-site view.

    The numerator is the mean absolute difference between neighbouring samples
    in the horizontal and vertical directions. Dividing by the mean absolute
    signal reduces sensitivity to simple exposure-like scaling.

    A view must contain at least one neighbouring sample pair, and a zero mean
    absolute signal is rejected because the normalization would be undefined.
    """
    import numpy

    horizontal = numpy.abs(numpy.diff(view, axis=1))
    vertical = numpy.abs(numpy.diff(view, axis=0))
    count = horizontal.size + vertical.size
    if count == 0:
        raise ValueError(
            f"ROI too small for a spatial difference: the CFA site view "
            f"is {view.shape[1]}x{view.shape[0]} samples (need at least "
            f"2 samples in one direction)"
        )
    gradient = (float(horizontal.sum()) + float(vertical.sum())) / count
    mean_abs = float(numpy.mean(numpy.abs(view)))
    if mean_abs == 0.0:
        raise ValueError(
            f"site {label} has zero mean absolute signal inside the ROI; "
            f"cannot normalize sharpness (sharpness_S = gradient / "
            f"mean(|V|))"
        )
    return gradient / mean_abs


def sharpness_from_frame(
    frame: RawFrame,
    roi: AnalysisRoi | None = None,
) -> SharpnessMetrics:
    """Measure comparative RAW sharpness on the two green CFA sites.

    The ROI must already be expressed in visible RAW-mosaic coordinates; this
    function never rescales it implicitly. With no ROI, the full visible frame
    is analyzed.

    Green-site identity remains tied to the original CFA geometry after
    cropping, because ``normalized_site()`` preserves the sensor mosaic phase.
    The final summary is the arithmetic mean of the independently measured G1
    and G2 values.
    """
    values = {
        label: _site_sharpness(normalized_site(frame, label, roi=roi), label)
        for label in _GREEN_LABELS
    }
    return SharpnessMetrics(
        sharpness_G1=values["G1"],
        sharpness_G2=values["G2"],
        sharpness_mean=(values["G1"] + values["G2"]) / 2.0,
    )