"""
Lumix G7 Vision — JPEG EXIF metadata

Provides the small EXIF-reading utility needed to recover focal length from a
JPEG produced by the camera. The module intentionally reads only the metadata
required by the acquisition workflow and does not attempt to parse RAW files or
Panasonic MakerNotes.

Pillow is imported only when the reader is called, so importing the analysis
package does not require the optional image-reading dependency in advance.

Author: Roberto Moscetti
Version: 0.2.1
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image

_EXIF_IFD = 0x8769
_FOCAL_LENGTH_TAG = 37386


def focal_length_mm_from_jpeg(path: str | os.PathLike[str]) -> float | None:
    """Read focal length, in millimetres, from the JPEG EXIF metadata.

    The value comes from the standard EXIF ``FocalLength`` tag inside the Exif
    IFD. JPEGs without that metadata return ``None`` rather than an invented
    value.

    Pillow may expose EXIF rational numbers as numerator/denominator objects.
    When present, that representation is converted explicitly to a floating-
    point value before returning the focal length.
    """
    from PIL import Image

    with Image.open(str(path)) as image:
        exif = image.getexif()
    value = exif.get_ifd(_EXIF_IFD).get(_FOCAL_LENGTH_TAG)
    if value is None:
        return None
    if getattr(value, "denominator", None) not in (None, 0):
        value = value.numerator / value.denominator
    return float(value)