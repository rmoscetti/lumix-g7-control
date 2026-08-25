"""
Lumix G7 Vision — Region-of-interest geometry

Defines the rectangular analysis region used throughout the image-analysis
workflow. A ROI is stored both in image pixels and, implicitly, through
normalized coordinates so the same geometric region can be mapped safely
between images with different dimensions.

This module contains geometry only. It performs no camera access and depends on
no image-processing library.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class AnalysisRoi:
    """Rectangular region of interest expressed in image-pixel coordinates.

    Bounds follow Python's usual half-open interval convention:
    ``left <= x < right`` and ``top <= y < bottom``. This matches array
    slicing semantics and avoids ambiguity at the right and bottom edges.

    The normalized properties provide a resolution-independent description of
    the same rectangle. They are used when a ROI selected on one image must be
    transferred to another geometry, such as from a JPEG preview to the visible
    RAW mosaic, where a 1:1 pixel correspondence cannot be assumed.
    """

    left: int
    top: int
    right: int
    bottom: int
    image_width: int
    image_height: int

    def __post_init__(self) -> None:
        if self.image_width <= 0 or self.image_height <= 0:
            raise ValueError(
                f"image dimensions must be positive "
                f"({self.image_width} x {self.image_height})"
            )
        if not 0 <= self.left < self.right <= self.image_width:
            raise ValueError(
                f"ROI columns must satisfy 0 <= left < right <= width: "
                f"left={self.left}, right={self.right}, width={self.image_width}"
            )
        if not 0 <= self.top < self.bottom <= self.image_height:
            raise ValueError(
                f"ROI rows must satisfy 0 <= top < bottom <= height: "
                f"top={self.top}, bottom={self.bottom}, height={self.image_height}"
            )

    @property
    def left_norm(self) -> float:
        return self.left / self.image_width

    @property
    def top_norm(self) -> float:
        return self.top / self.image_height

    @property
    def right_norm(self) -> float:
        return self.right / self.image_width

    @property
    def bottom_norm(self) -> float:
        return self.bottom / self.image_height

    def to_dict(self) -> dict:
        """Return a JSON-ready representation of pixel and normalized geometry.

        Storing both forms makes the saved provenance human-readable while also
        preserving the normalized coordinates needed for later remapping.
        """
        return {
            "image_width": self.image_width,
            "image_height": self.image_height,
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "left_norm": self.left_norm,
            "top_norm": self.top_norm,
            "right_norm": self.right_norm,
            "bottom_norm": self.bottom_norm,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AnalysisRoi":
        """Reconstruct a ROI from the pixel geometry stored by :meth:`to_dict`.

        Normalized values are derived again from the pixel bounds and image
        dimensions, keeping one geometric definition authoritative.
        """
        return cls(
            left=data["left"],
            top=data["top"],
            right=data["right"],
            bottom=data["bottom"],
            image_width=data["image_width"],
            image_height=data["image_height"],
        )


def map_roi(
    roi: AnalysisRoi,
    target_width: int,
    target_height: int,
) -> AnalysisRoi:
    """Map a ROI onto a different image geometry using normalized coordinates.

    The left and top bounds are rounded outward with ``floor`` and the right and
    bottom bounds with ``ceil``. This preserves the intended region instead of
    accidentally shrinking it during conversion to integer pixel coordinates.

    Bounds are then constrained to the target image. The source ROI remains
    unchanged, and an empty mapped region is rejected explicitly.
    """
    if target_width <= 0 or target_height <= 0:
        raise ValueError(
            f"target dimensions must be positive ({target_width}x{target_height})"
        )
    left = max(0, min(math.floor(roi.left_norm * target_width), target_width))
    right = max(0, min(math.ceil(roi.right_norm * target_width), target_width))
    top = max(0, min(math.floor(roi.top_norm * target_height), target_height))
    bottom = max(0, min(math.ceil(roi.bottom_norm * target_height), target_height))
    if left >= right or top >= bottom:
        raise ValueError("mapped ROI is empty after quantization")
    return AnalysisRoi(
        left=left,
        top=top,
        right=right,
        bottom=bottom,
        image_width=target_width,
        image_height=target_height,
    )