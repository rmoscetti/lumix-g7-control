"""
Lumix G7 Vision — RAW decoding and CFA metadata

Loads Panasonic RAW files into a decoder-independent ``RawFrame`` containing
the visible sensor mosaic and the metadata required by the analysis layer. The
module works on the undemosaiced RAW mosaic: no RGB post-processing or image
rendering is performed.

``rawpy`` and ``numpy`` are imported lazily so the core camera-control package
does not depend on the optional analysis stack until RAW decoding is actually
requested. CFA identity is derived from the backend's visible per-pixel color
map rather than from assumptions about channel order or Bayer phase.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

import importlib.metadata
import os
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

_BACKEND_ERROR_MESSAGE = (
    "reading RAW files requires the optional 'analysis' extra; install it "
    'with: pip install "lumix-g7-vision[analysis]" '
    "(or for this project environment: uv sync --extra analysis)"
)


class UnsupportedCfaError(RuntimeError):
    """The visible sensor mosaic is not a supported repeating 2x2 Bayer CFA."""


@dataclass(frozen=True)
class RawCfaSite:
    """Describe one position in the visible 2x2 color-filter-array tile.

    ``backend_color_index`` preserves the decoder's channel identity, while
    ``label`` provides the analysis identity R, G1, G2, or B. The two green
    sites are distinguished by their spatial position even when the backend
    represents both with the same color index.
    """

    row_offset: int
    col_offset: int
    backend_color_index: int
    color_code: str
    label: str


@dataclass(frozen=True)
class RawMetadata:
    """Metadata reported by the RAW decoder without scientific reinterpretation.

    Sensor levels are preserved exactly as exposed by the backend: no bit-depth
    inference, normalization, or substitution with data-type limits is applied.
    Acquisition settings such as ISO, shutter, aperture, and focal length are
    retained only when the backend reports positive values.

    These acquisition fields support provenance verification; they are not used
    to compute exposure metrics. ``camera_timestamp`` comes from the camera
    clock and is therefore not assumed to share an absolute time base with the
    host computer.
    """

    path: str
    raw_width: int
    raw_height: int
    visible_width: int
    visible_height: int
    top_margin: int
    left_margin: int
    cfa_sites: tuple[RawCfaSite, ...]
    black_level_per_channel: tuple[int, ...]
    white_level: int
    camera_white_level_per_channel: tuple[int, ...] | None
    backend_name: str
    backend_version: str | None
    focal_length_mm: float | None = None
    iso_speed: float | None = None
    shutter_speed: float | None = None
    aperture: float | None = None
    camera_timestamp: datetime | None = None


@dataclass(frozen=True)
class RawFrame:
    """Decoded visible RAW mosaic together with its immutable metadata.

    ``mosaic`` is an owned copy of the decoder's visible sensor data, so the
    frame remains valid after the rawpy object is closed. Per-site arrays are
    not stored separately; R/G1/G2/B views can be derived later from the single
    mosaic using ``metadata.cfa_sites``.
    """

    metadata: RawMetadata
    mosaic: np.ndarray


def load_raw_frame(path: str | os.PathLike[str]) -> RawFrame:
    """Decode one RAW file into an owned ``RawFrame``.

    ``rawpy`` is imported only when decoding is requested. The decoder object is
    always closed before this function returns, which is why ``RawFrame`` owns
    its own copy of the visible mosaic rather than exposing rawpy-managed
    memory.
    """
    rawpy = _import_rawpy()
    backend = rawpy.imread(str(path))
    try:
        return _build_frame(
            path,
            backend,
            backend_name="rawpy",
            backend_version=_backend_version(),
        )
    finally:
        backend.close()


def _import_rawpy():
    try:
        import rawpy  # noqa: F401
    except ImportError:
        raise ImportError(_BACKEND_ERROR_MESSAGE) from None
    return rawpy


def _import_numpy():
    try:
        import numpy
    except ImportError:
        raise ImportError(_BACKEND_ERROR_MESSAGE) from None
    return numpy


def _backend_version() -> str | None:
    """Return the installed rawpy package version when distribution metadata exists.

    Package metadata is preferred over undocumented instance attributes so the
    recorded backend version does not depend on an unstable implementation
    detail.
    """
    try:
        return importlib.metadata.version("rawpy")
    except importlib.metadata.PackageNotFoundError:
        return None


def _build_frame(
    path,
    backend,
    *,
    backend_name: str = "rawpy",
    backend_version: str | None = None,
) -> RawFrame:
    np = _import_numpy()

    visible_width = _size(backend, "width")
    visible_height = _size(backend, "height")

    mosaic_source = getattr(backend, "raw_image_visible", None)
    if mosaic_source is None:
        raise ValueError("backend returned no visible mosaic")

    # rawpy owns the original buffer and is closed before ``RawFrame`` is
    # returned. An explicit copy therefore makes the decoded mosaic independent
    # of the decoder object's lifetime.
    mosaic = np.array(mosaic_source, copy=True)
    if mosaic.ndim != 2:
        raise ValueError(
            f"visible mosaic is not 2D (got {mosaic.ndim} dimension(s))"
        )
    if (mosaic.shape[0], mosaic.shape[1]) != (visible_height, visible_width):
        raise ValueError(
            f"visible mosaic shape {mosaic.shape} does not match the "
            f"declared visible size {visible_width}x{visible_height}"
        )

    tile = _visible_cfa_tile(np, backend, mosaic.shape)
    sites = _cfa_sites(tile, backend)

    camera_white = getattr(backend, "camera_white_level_per_channel", None)
    white_level = getattr(backend, "white_level", None)
    if white_level is None:
        raise ValueError("backend returned no white level")
    metadata = RawMetadata(
        path=str(path),
        raw_width=_size(backend, "raw_width"),
        raw_height=_size(backend, "raw_height"),
        visible_width=visible_width,
        visible_height=visible_height,
        top_margin=_size(backend, "top_margin"),
        left_margin=_size(backend, "left_margin"),
        cfa_sites=sites,
        black_level_per_channel=tuple(
            int(value) for value in getattr(backend, "black_level_per_channel", ())
        ),
        white_level=int(white_level),
        camera_white_level_per_channel=(
            tuple(int(value) for value in camera_white)
            if camera_white is not None
            else None
        ),
        backend_name=backend_name,
        backend_version=backend_version,
        focal_length_mm=_other_float(backend, "focal_length"),
        iso_speed=_other_float(backend, "iso_speed"),
        shutter_speed=_other_float(backend, "shutter_speed"),
        aperture=_other_float(backend, "aperture"),
        camera_timestamp=_other_timestamp(backend),
    )
    return RawFrame(metadata=metadata, mosaic=mosaic)


def _other_float(backend, name: str) -> float | None:
    """Read a positive numeric acquisition field from LibRaw metadata.

    Missing, non-numeric, or non-positive values become ``None`` rather than
    being guessed. Callers comparing floating-point metadata such as shutter
    duration should use an appropriate numerical tolerance.
    """
    other = getattr(backend, "other", None)
    if other is None:
        return None
    value = getattr(other, name, None)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 0:
        return number
    return None


def _other_timestamp(backend) -> datetime | None:
    """Return the capture timestamp reported by the camera clock, when present.

    The value is useful for RAW-to-RAW ordering and diagnostics but is not
    treated as absolute host-session time.
    """
    other = getattr(backend, "other", None)
    if other is None:
        return None
    value = getattr(other, "timestamp", None)
    if isinstance(value, datetime):
        return value
    return None


def _size(backend, name: str) -> int:
    sizes = getattr(backend, "sizes", None)
    value = getattr(sizes, name, None) if sizes is not None else None
    if value is None:
        raise ValueError(f"backend returned no {name} in size metadata")
    return int(value)


def _visible_cfa_tile(np, backend, mosaic_shape: tuple[int, int]) -> np.ndarray:
    """Derive the repeating 2x2 CFA tile from the visible RAW crop.

    The visible sensor area can begin at a different Bayer phase from the full
    uncropped RAW. Using the backend's per-pixel visible color map therefore
    avoids assuming that the visible mosaic starts with the same phase as
    ``raw_pattern``.
    """
    colors_raw = getattr(backend, "raw_colors_visible", None)
    if colors_raw is None:
        raise UnsupportedCfaError(
            "backend returned no per-pixel visible CFA color map"
        )
    colors = np.asarray(colors_raw)
    if colors.ndim != 2:
        raise ValueError(
            f"visible CFA color map is not 2D (got {colors.ndim} dimension(s))"
        )
    if colors.shape != mosaic_shape:
        raise ValueError(
            f"visible CFA color map shape {colors.shape} does not match the "
            f"visible mosaic shape {mosaic_shape}"
        )
    if colors.shape[0] < 2 or colors.shape[1] < 2:
        raise UnsupportedCfaError(
            f"visible CFA color map is too small for a 2x2 Bayer tile "
            f"(shape {colors.shape})"
        )
    for row in range(2):
        for col in range(2):
            phase = colors[row::2, col::2]
            if not bool(np.all(phase == phase.flat[0])):
                raise UnsupportedCfaError(
                    "visible CFA is not a repeating 2x2 Bayer tile"
                )
    return colors[:2, :2]


def _cfa_sites(tile, backend) -> tuple[RawCfaSite, ...]:
    """Translate backend CFA indices into the analysis labels R, G1, G2, and B.

    Color identity comes from ``color_desc`` rather than numeric index order.
    The two green sites are then distinguished geometrically, which also works
    when the decoder exposes only three backend color indices and both greens
    share the same one.
    """
    desc = backend.color_desc
    if isinstance(desc, bytes):
        desc = desc.decode("latin-1")
    if not desc:
        raise UnsupportedCfaError("backend returned no CFA color description")

    sites = []
    for row in range(2):
        for col in range(2):
            index = int(tile[row, col])
            if index < 0 or index >= len(desc):
                raise UnsupportedCfaError(
                    f"CFA site ({row},{col}) has backend color index {index} "
                    f"outside the declared description {desc!r}"
                )
            sites.append(RawCfaSite(row, col, index, desc[index], ""))

    reds = [site for site in sites if site.color_code == "R"]
    greens = [site for site in sites if site.color_code == "G"]
    blues = [site for site in sites if site.color_code == "B"]
    if len(reds) != 1 or len(greens) != 2 or len(blues) != 1:
        codes = [site.color_code for site in sites]
        raise UnsupportedCfaError(
            "visible CFA is not a Bayer tile with exactly one R, two G "
            f"and one B site (site colors: {codes})"
        )
    # Having one R, two G, and one B is not sufficient to prove a Bayer
    # layout. The spatial arrangement must also match one of the four standard
    # 2x2 Bayer patterns.
    pattern = "".join(site.color_code for site in sites)
    if pattern not in ("RGGB", "BGGR", "GRBG", "GBRG"):
        raise UnsupportedCfaError(
            f"visible CFA has 1R/2G/1B but is not a standard Bayer 2x2 "
            f"tile (row-major pattern {pattern!r})"
        )
    greens_sorted = sorted(greens, key=lambda s: (s.row_offset, s.col_offset))

    labels = {
        (reds[0].row_offset, reds[0].col_offset): "R",
        (greens_sorted[0].row_offset, greens_sorted[0].col_offset): "G1",
        (greens_sorted[1].row_offset, greens_sorted[1].col_offset): "G2",
        (blues[0].row_offset, blues[0].col_offset): "B",
    }
    labelled = [
        RawCfaSite(
            site.row_offset,
            site.col_offset,
            site.backend_color_index,
            site.color_code,
            labels[(site.row_offset, site.col_offset)],
        )
        for site in sites
    ]
    return tuple(sorted(labelled, key=lambda s: (s.row_offset, s.col_offset)))
